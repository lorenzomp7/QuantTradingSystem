"""
core/bot_months.py
==================
Mesi del conto paper del bot (voce 60, parte del bot; contratto I27 del giro 11).

Funzioni pure (solo `re` e `math`): le usano il motore (`TradingEngine.equity_months`, dalla memoria) e i test;
l'archivio (`StateStore.equity_month_digests`) produce lo stesso riassunto per mese con una query aggregata, e la
pagina del sito senza server ha la stessa regola in JavaScript (`botMonthDigests`, `botMonthly`) sulle righe di
`state/equity.csv`. Fixture condivisa: `tests/fixtures/bot_months.json`.

Regola (una sola, uguale in Python, SQL e JavaScript):
- righe = quelle di /api/bot/equity, nell'ordine in cui sono scritte; contano `timestamp`, `equity`, `price` e
  `data_source`, le altre colonne si ignorano;
- riga valida: `timestamp` testo che soddisfa `STAMP_RE` (UTC con `Z`, `+00:00` o senza fuso; altri fusi si
  scartano, non si convertono: così il mese è sempre `timestamp[:7]`), `equity` numero finito ≥ 0, `price` numero
  finito > 0 (numeri veri: niente booleani né testi). Le altre righe contano in `skipped_rows`;
- per ogni mese prima e ultima riga valida (per posizione), `cycles` (righe valide) e `mock_cycles`
  (`data_source == "mock"`);
- base = prima riga valida; rendimento del mese = (equity all'ultima riga del mese / equity all'ultima riga del
  mese precedente con righe − 1)·100, il primo mese contro la base; `None` se il denominatore è 0. Buy & Hold allo
  stesso modo sui prezzi, senza costi;
- `gap_before`: il mese precedente con righe non è il mese di calendario prima (bot spento); `partial`: primo
  mese, ultimo mese o `gap_before`; `simulated`: `mock_cycles > 0`. Mese intero = non parziale e non simulato;
- medie = somma da sinistra a destra / conteggio sui mesi interi con un rendimento (non `None`); `compounded_pct`
  = (equity ultima riga / equity base − 1)·100, `None` se un mese ha rendimento `None` (catena interrotta da un
  conto a 0: il prodotto dei mesi non esiste); lo stesso per il Buy & Hold;
- numeri non arrotondati, `-0.0` normalizzato a `0.0`;
- un rendimento, una media o un composto non finito (numeri validi ma estremi: equity 1e-320 poi 10 000, prezzo
  1e-308 poi 1e308, somme oltre 1.8e308) diventa `None`, come un mese senza rendimento: il mese non entra nelle
  medie e il composto è `None`. Così il JSON non ha mai `Infinity` né `NaN` (fixture: casi `extreme`).
"""

from __future__ import annotations

import math
import re

BOT_MONTHS_RULE = ("Rendimento di ogni mese del conto paper del bot: equity all'ultimo ciclo del mese contro l'ultimo "
                   "ciclo del mese prima con cicli (il primo mese contro il primo ciclo registrato); Buy & Hold dal "
                   "prezzo, senza costi. Mesi in UTC. Il primo mese, quello in corso e quelli dopo una pausa sono "
                   "parziali; i mesi con cicli su dati simulati sono segnalati. Le medie sono sui soli mesi interi su "
                   "dati veri.")

# Istante UTC come lo scrivono il motore e tools/bot_once.py (`…+00:00`); `Z` e senza fuso = UTC. Solo cifre ASCII
# (come `\d` in JavaScript e `[0-9]` nel GLOB di SQLite). Da usare con `fullmatch`.
STAMP_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|\+00:00)?$", re.ASCII)


def _number(value) -> float | None:
    """`value` come float se è un numero finito (non booleano), altrimenti None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except OverflowError:
        return None
    return out if math.isfinite(out) else None


def _point(timestamp: str, equity: float, price: float) -> dict:
    return {"timestamp": timestamp, "equity": equity, "price": price}


def month_digests(rows) -> tuple[list[dict], int]:
    """
    Riassunto per mese delle righe valide, in ordine di mese:
    ([{"month", "cycles", "mock_cycles", "first": {"timestamp", "equity", "price"}, "last": {…}}], skipped_rows).
    """
    by_month: dict[str, dict] = {}
    skipped = 0
    for row in rows:
        get = getattr(row, "get", None)
        if get is None:
            skipped += 1
            continue
        ts, equity, price = get("timestamp"), _number(get("equity")), _number(get("price"))
        if not isinstance(ts, str) or STAMP_RE.fullmatch(ts) is None or equity is None or equity < 0 \
                or price is None or price <= 0:
            skipped += 1
            continue
        point = _point(ts, equity, price)
        month = ts[:7]
        digest = by_month.get(month)
        if digest is None:
            digest = by_month[month] = {"month": month, "cycles": 0, "mock_cycles": 0, "first": point, "last": point}
        digest["cycles"] += 1
        digest["mock_cycles"] += 1 if get("data_source") == "mock" else 0
        digest["last"] = point
    return [by_month[m] for m in sorted(by_month)], skipped


def _finite(value: float) -> float | None:
    """`value` se è finito, altrimenti None (niente Infinity né NaN nel JSON)."""
    return value if math.isfinite(value) else None


def _pct(start: float, end: float) -> float | None:
    if start == 0:
        return None
    return _finite((end / start - 1) * 100 + 0.0)


def _month_before(month: str) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    return f"{year - 1:04d}-12" if mon == 1 else f"{year:04d}-{mon - 1:02d}"


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    total = 0.0
    for v in values:
        total += v
    return _finite(total / len(values) + 0.0)


def monthly_from_digests(digests: list[dict], skipped_rows: int = 0) -> dict:
    """
    Mesi e riepilogo dai riassunti per mese (di `month_digests` o dell'archivio):
    {"first", "last", "cycles", "months": [{"month", "return_pct", "buy_hold_pct", "start", "end", "cycles",
    "mock_cycles", "partial", "gap_before", "simulated"}], "summary": {...}}.
    """
    months: list[dict] = []
    n = len(digests)
    prev_equity = prev_price = None
    prev_month = None
    for i, d in enumerate(digests):
        first, last = d["first"], d["last"]
        if i == 0:
            prev_equity, prev_price = first["equity"], first["price"]
        gap = prev_month is not None and prev_month != _month_before(d["month"])
        months.append({
            "month": d["month"], "return_pct": _pct(prev_equity, last["equity"]),
            "buy_hold_pct": _pct(prev_price, last["price"]), "start": first["timestamp"], "end": last["timestamp"],
            "cycles": d["cycles"], "mock_cycles": d["mock_cycles"], "partial": i == 0 or i == n - 1 or gap,
            "gap_before": gap, "simulated": d["mock_cycles"] > 0,
        })
        prev_equity, prev_price, prev_month = last["equity"], last["price"], d["month"]

    full = [m for m in months if not m["partial"] and not m["simulated"]]
    full_returns = [m["return_pct"] for m in full if m["return_pct"] is not None]
    full_bh = [m["buy_hold_pct"] for m in full if m["buy_hold_pct"] is not None]
    compounded = bh_compounded = None
    if digests:
        base, end = digests[0]["first"], digests[-1]["last"]
        if all(m["return_pct"] is not None for m in months):
            compounded = _pct(base["equity"], end["equity"])
        if all(m["buy_hold_pct"] is not None for m in months):
            bh_compounded = _pct(base["price"], end["price"])
    summary = {
        "months": len(months), "full_months": len(full), "simulated_months": sum(1 for m in months if m["simulated"]),
        "mean_full_pct": _mean(full_returns), "buy_hold_mean_full_pct": _mean(full_bh),
        "positive_full_months": sum(1 for v in full_returns if v > 0),
        "compounded_pct": compounded, "buy_hold_compounded_pct": bh_compounded, "skipped_rows": int(skipped_rows),
    }
    return {"first": digests[0]["first"]["timestamp"] if digests else None,
            "last": digests[-1]["last"]["timestamp"] if digests else None,
            "cycles": sum(d["cycles"] for d in digests), "months": months, "summary": summary}


def bot_monthly(rows) -> dict:
    """Mesi del bot da un elenco di righe di /api/bot/equity (= `monthly_from_digests(*month_digests(rows))`)."""
    return monthly_from_digests(*month_digests(rows))
