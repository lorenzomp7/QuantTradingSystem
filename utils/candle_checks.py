"""
utils/candle_checks.py
======================
Qualità delle candele OHLCV (voce 25 del Piano, contratto I14): una funzione pura, senza rete,
`config` né FastAPI, così gira uguale nel bot (server) e nel sito senza server (Pyodide, pandas 3).

`validate_ohlcv(data, interval, market)` restituisce un dizionario JSON:

    {
      "ok": bool,                    # False se c'è almeno un errore (non per i soli avvisi)
      "bars": int,                   # candele controllate
      "interval": str, "market": str,
      "gaps": int | None,            # interruzioni inattese fra due candele (None: non controllate)
      "nonpositive_prices": int,     # candele con open/high/low/close ≤ 0 o non numerici
      "high_below_low": int,         # candele con high < low
      "zero_volume": int | None,     # candele con volume 0 (None: colonna assente o forex)
      "last_bad_bar": str | None,    # ultima candela con un errore (ISO)
      "errors": [str],               # prezzi ≤ 0 o non numerici, high < low
      "warnings": [str],             # buchi, volume a zero
      "calendar": {"name", "label", "holidays_through"},   # giro 7, contratto I18 (utils/market_calendar.py)
    }

Giro 7 (contratto I18): `validate_ohlcv(data, interval, market, symbol=None)`; con `symbol` e un calendario
noto (`utils.market_calendar.exchange_for`) i buchi intraday e giornalieri si contano con le sedute della
borsa (pause pranzo, notti, fine settimana, festività e mezze giornate non sono buchi). In più
`recent_gaps(data, interval, market, symbol=None, window_minutes=60)` conta i buchi dell'ultima ora prima
dell'ultima candela (forma nel docstring di `utils/market_calendar.py`).

Errori e avvisi:

* **errori** (`ok` = False): prezzi ≤ 0 o NaN, high < low. Sono dati sbagliati: con
  `DATA_QUALITY_BLOCK=true` il bot sospende gli ordini.
* **avvisi**: buchi nella serie e volume a zero. Non sono per forza dati sbagliati (una
  sospensione delle contrattazioni, Yahoo che dà volume 0 sull'ultima candela crypto) e non
  sospendono mai gli ordini.

Buchi, per mercato (`market` come `strategy.metrics.infer_market`):

* `crypto` (24/7): ogni distanza fra due candele oltre 1,5 volte l'intervallo.
* `forex` (24/5): come crypto, ma la pausa del fine settimana (da venerdì, al massimo 3 giorni) no.
* `stocks`: intraday solo dentro lo stesso giorno (la notte e il fine settimana sono normali);
  giornaliere oltre 4 giorni di calendario (fine settimana più un festivo); settimanali oltre 10.
* `1mo` e `3mo`: buchi non controllati (`gaps` = None).
"""

from __future__ import annotations

import re

import numpy as np
import pandas as pd

MARKETS = ("crypto", "forex", "stocks")
REPORT_KEYS = ("ok", "bars", "interval", "market", "gaps", "nonpositive_prices", "high_below_low", "zero_volume",
               "last_bad_bar", "errors", "warnings")
PRICE_COLUMNS = ("open", "high", "low", "close")
GAP_FACTOR = 1.5

_UNITS = {"m": "min", "h": "h", "d": "D", "wk": "W"}


def _step(interval: str) -> pd.Timedelta | None:
    """Durata di una candela per i buchi; None per mesi e trimestri (durata variabile)."""
    m = re.fullmatch(r"(\d+)(m|h|d|wk|mo)", str(interval or "").strip())
    if m is None:
        raise ValueError(f"Intervallo non valido per il controllo delle candele: {interval!r}")
    n, unit = int(m.group(1)), m.group(2)
    if unit == "mo" or n <= 0:
        return None
    return pd.Timedelta(n * (7 if unit == "wk" else 1), "D" if unit == "wk" else _UNITS[unit])


def _gap_mask(index: pd.DatetimeIndex, step: pd.Timedelta, market: str) -> np.ndarray:
    """True dove la candela i (i ≥ 1) arriva dopo un buco rispetto alla candela i-1."""
    if len(index) < 2:
        return np.zeros(len(index), dtype=bool)
    prev, cur = index[:-1], index[1:]
    diff = cur - prev
    day = pd.Timedelta(days=1)
    if market == "stocks":
        if step < day:
            same_day = np.asarray(prev.normalize() == cur.normalize())
            gap = np.asarray(diff > step * GAP_FACTOR) & same_day
        elif step < pd.Timedelta(days=7):
            gap = np.asarray(diff > pd.Timedelta(days=4) + (step - day))
        else:
            gap = np.asarray(diff > pd.Timedelta(days=10))
    elif market == "forex":
        if step < day:
            weekend = np.asarray(prev.dayofweek >= 4) & np.asarray(diff <= pd.Timedelta(days=3))
            gap = np.asarray(diff > step * GAP_FACTOR) & ~weekend
        elif step < pd.Timedelta(days=7):
            gap = np.asarray(diff > pd.Timedelta(days=4) + (step - day))
        else:
            gap = np.asarray(diff > pd.Timedelta(days=10))
    else:
        gap = np.asarray(diff > step * GAP_FACTOR)
    return np.concatenate([[False], gap])


def _n(count: int, one: str, many: str) -> str:
    """«1 candela», «2 candele»."""
    return f"{count} {one if count == 1 else many}"


def _iso(value) -> str:
    try:
        return pd.Timestamp(value).isoformat()
    except (TypeError, ValueError):
        return str(value)


def report_skeleton(interval: str, market: str) -> dict:
    """Dizionario I14 senza controllo (`ok` None, conteggi None): per chi non è riuscito a controllare."""
    return {"ok": None, "bars": None, "interval": str(interval), "market": str(market), "gaps": None,
            "nonpositive_prices": None, "high_below_low": None, "zero_volume": None, "last_bad_bar": None,
            "errors": [], "warnings": []}


def validate_ohlcv(data: pd.DataFrame, interval: str, market: str) -> dict:
    """Qualità delle candele di `data` (vedi il docstring del modulo). Non modifica `data`."""
    if market not in MARKETS:
        raise ValueError(f"Mercato sconosciuto: {market!r} (attesi: {', '.join(MARKETS)})")
    step = _step(interval)
    n = int(len(data))
    out = {**report_skeleton(interval, market), "ok": True, "bars": n, "nonpositive_prices": 0,
           "high_below_low": 0}
    if n == 0:
        return out
    index = data.index
    bad = np.zeros(n, dtype=bool)

    cols = [c for c in PRICE_COLUMNS if c in data.columns]
    if cols:
        prices = data[cols].apply(pd.to_numeric, errors="coerce").to_numpy(dtype="float64", na_value=np.nan)
        nonpos = ~(np.isfinite(prices) & (prices > 0))
        rows = nonpos.any(axis=1)
        out["nonpositive_prices"] = int(rows.sum())
        bad |= rows
        if out["nonpositive_prices"]:
            first = index[int(np.argmax(rows))]
            out["errors"].append(f"{_n(out['nonpositive_prices'], 'candela', 'candele')} con prezzi ≤ 0 o "
                                 f"non numerici (prima: {_iso(first)})")
    if "high" in data.columns and "low" in data.columns:
        high = pd.to_numeric(data["high"], errors="coerce").to_numpy(dtype="float64", na_value=np.nan)
        low = pd.to_numeric(data["low"], errors="coerce").to_numpy(dtype="float64", na_value=np.nan)
        hl = np.isfinite(high) & np.isfinite(low) & (high < low)
        out["high_below_low"] = int(hl.sum())
        bad |= hl
        if out["high_below_low"]:
            first = index[int(np.argmax(hl))]
            out["errors"].append(f"{_n(out['high_below_low'], 'candela', 'candele')} con high < low "
                                 f"(prima: {_iso(first)})")
    if bad.any():
        out["ok"] = False
        out["last_bad_bar"] = _iso(index[int(np.flatnonzero(bad)[-1])])

    if step is not None and isinstance(index, pd.DatetimeIndex):
        idx = index.tz_convert("UTC").tz_localize(None) if index.tz is not None else index
        gaps = _gap_mask(idx, step, market)
        out["gaps"] = int(gaps.sum())
        if out["gaps"]:
            last = int(np.flatnonzero(gaps)[-1])
            out["warnings"].append(f"{_n(out['gaps'], 'buco', 'buchi')} nella serie (ultimo: da "
                                   f"{_iso(idx[last - 1])} a {_iso(idx[last])})")

    if "volume" in data.columns and market != "forex":
        vol = pd.to_numeric(data["volume"], errors="coerce").to_numpy(dtype="float64", na_value=np.nan)
        zero = np.isfinite(vol) & (vol == 0)
        out["zero_volume"] = int(zero.sum())
        if out["zero_volume"]:
            out["warnings"].append(f"{_n(out['zero_volume'], 'candela', 'candele')} con volume 0")
    return out
