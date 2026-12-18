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
      "suspicious_bars": int | None,       # voce 100: candele anomale (None: 1d o più lunghe, non controllate)
      "last_suspicious_bar": str | None,   # ultima candela anomala (ISO)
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
  sospensione delle contrattazioni, Yahoo che dà volume 0 sull'ultima candela crypto). Nel bot
  sospendono i nuovi BUY solo i buchi *recenti* (`recent_gaps`) e solo con `DATA_QUALITY_BLOCK=true`.

Buchi con il calendario della borsa (`symbol` dato, `utils.market_calendar`; date dentro le tabelle):

* intraday: buco se i minuti di mercato aperto fra due candele superano 1,5 volte l'intervallo. Una
  candela fuori seduta conta zero minuti (le candele in più, come il mock 24/7 o le aste, non sono mai
  buchi); pause pranzo, notti, fine settimana, festività e mezze giornate non sono buchi, una seduta
  intera mancante o un buco dentro la seduta sì.
* giornaliere: buco se manca almeno una seduta prevista fra due candele (più severo della regola generica).
* settimanali e mensili: regola generica.
* fuori dagli anni delle tabelle, dopo e prima (Tokyo e Hong Kong prima del 2024, New York dal 2007 al 2023):
  intraday sedute feriali con la pausa pranzo e buchi solo dentro lo stesso giorno di borsa (festività e mezze
  giornate sconosciute non sono buchi, ma nemmeno una seduta intera mancante si vede); giornaliere con la
  regola generica.

Regola generica (nessun simbolo, simbolo senza calendario, futures, giornaliere fuori dalle tabelle), per
mercato (`market` come `strategy.metrics.infer_market`):

* `crypto` (24/7): ogni distanza fra due candele oltre 1,5 volte l'intervallo.
* `forex` (24/5): come crypto, ma la pausa del fine settimana (da venerdì, al massimo 3 giorni) no.
* `stocks`: intraday solo dentro lo stesso giorno (la notte e il fine settimana sono normali);
  giornaliere oltre 4 giorni di calendario (fine settimana più un festivo); settimanali oltre 10.
* `1mo` e `3mo`: buchi non controllati (`gaps` = None).

Candele anomale (voce 100, `suspicious_bars`): solo intraday (candele sotto il giorno). Una candela è sospetta se il suo
close dista dalla mediana dei close delle 20 candele precedenti più di 8 volte la MAD di quelle stesse candele (MAD
minima 0,1% della mediana) e dista altrettanto anche dal close precedente: un salto vero che resta segnala solo la
prima candela. Usa solo candele precedenti (niente look-ahead); le prime 20 candele non sono mai sospette. Solo
informazione e avviso: non cambia `ok` né `errors`.
"""

from __future__ import annotations

import re

import numpy as np
import pandas as pd

try:   # calendari delle borse (giro 7); senza il modulo (sito costruito senza) vale la regola generica
    from utils import market_calendar as _mc
except ImportError:      # pragma: no cover - solo in un sito senza server costruito senza il modulo
    _mc = None

MARKETS = ("crypto", "forex", "stocks")
REPORT_KEYS = ("ok", "bars", "interval", "market", "gaps", "nonpositive_prices", "high_below_low", "zero_volume",
               "last_bad_bar", "errors", "warnings", "calendar", "suspicious_bars", "last_suspicious_bar")
GENERIC_CALENDAR = {"name": None, "label": "regola generica", "holidays_through": None}
RECENT_WINDOW_MINUTES = 60
PRICE_COLUMNS = ("open", "high", "low", "close")
GAP_FACTOR = 1.5
# Candela anomala (voce 100): close lontano più di K volte la MAD dalla mediana delle WINDOW candele precedenti.
SUSPICIOUS_WINDOW = 20
SUSPICIOUS_K = 8
SUSPICIOUS_MAD_FLOOR = 0.001      # MAD minima: 0,1% della mediana (serie piatte)
IEX_SOURCE = "alpaca-iex"         # = utils.data_fetcher.ALPACA_SOURCE (un test li confronta): fonte con i buchi di IEX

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


def _generic_gap_mask(index: pd.DatetimeIndex, step: pd.Timedelta, market: str) -> np.ndarray:
    """Regola generica (quella di prima del giro 7): True dove la candela i (i ≥ 1) arriva dopo un buco."""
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


def _calendar_for(symbol, step: pd.Timedelta | None) -> str | None:
    """Calendario della borsa del simbolo per i buchi intraday e giornalieri; None: regola generica."""
    if _mc is None or symbol is None or step is None or step > pd.Timedelta(days=1):
        return None
    return _mc.exchange_for(symbol)


def _calendar_info(exchange: str | None) -> dict:
    return dict(GENERIC_CALENDAR) if exchange is None or _mc is None else _mc.calendar_info(exchange)


def _naive_utc(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    return index.tz_convert("UTC").tz_localize(None) if index.tz is not None else index


def _analyze(idx: pd.DatetimeIndex, step: pd.Timedelta, market: str, exchange: str | None):
    """(buchi, ordinali o None): regola generica e, dove il calendario copre la coppia, quella delle sedute."""
    gaps = _generic_gap_mask(idx, step, market)
    if exchange is None or exchange == "24/7" or len(idx) < 2:
        return gaps, None
    ns = np.asarray(idx, dtype="datetime64[ns]").view("int64")
    step_ns = int(step.value)
    if step < pd.Timedelta(days=1):
        ords = _mc.session_ordinals(ns, exchange, "intraday", step_ns)
        cal = np.diff(ords.values) > int(step_ns * GAP_FACTOR)
        covered = ords.covered[1:] & ords.covered[:-1]
        # Fuori dalle tabelle (sedute feriali senza festività): solo i buchi dentro lo stesso giorno di borsa,
        # così una festività o una mezza giornata sconosciute non diventano buchi (né falsi blocchi).
        known = ords.known[1:] & ords.known[:-1] & ~covered
        same_day = ords.day[1:] == ords.day[:-1]
        gaps[1:] = np.where(covered, cal, np.where(known, cal & same_day, gaps[1:]))
    else:
        ords = _mc.session_ordinals(ns, exchange, "daily")
        cal = ords.missing_sessions() > 0
        covered = ords.covered[1:] & ords.covered[:-1]
        gaps[1:] = np.where(covered, cal, gaps[1:])
    return gaps, ords


def gap_positions(data: pd.DataFrame, interval: str, market: str, symbol=None) -> np.ndarray:
    """Posizioni (indice della candela d'arrivo) dei buchi che conta `validate_ohlcv`."""
    step = _step(interval)
    if step is None or not isinstance(data.index, pd.DatetimeIndex) or len(data) < 2:
        return np.zeros(0, dtype="int64")
    idx = _naive_utc(data.index)
    gaps, _ = _analyze(idx, step, market, _calendar_for(symbol, step))
    return np.flatnonzero(gaps)


def recent_gaps(data: pd.DataFrame, interval: str, market: str, symbol=None,
                window_minutes: int = RECENT_WINDOW_MINUTES) -> dict:
    """
    Buchi la cui candela d'arrivo cade nell'ultima ora (`window_minutes`) prima dell'ultima candela dei dati
    (forma I18 nel docstring di `utils/market_calendar.py`). Con un calendario di borsa (forex compreso) l'ora
    si misura in minuti di mercato aperto: alle 09:35 di New York la finestra prende gli ultimi 55 minuti del
    giorno prima, e la notte non è un buco. Con candele giornaliere o più lunghe la finestra è l'ultima coppia.
    La finestra parte dai dati, non dall'orologio: deterministica e senza look-ahead.
    """
    out = {"window_minutes": int(window_minutes), "since": None, "gaps": None, "last": None}
    step = _step(interval)
    if step is None or not isinstance(data.index, pd.DatetimeIndex):
        return out
    out["gaps"] = 0
    if len(data) < 2:
        return out
    idx = _naive_utc(data.index)
    exchange = _calendar_for(symbol, step)
    gaps, ords = _analyze(idx, step, market, exchange)
    n = len(idx)
    if step >= pd.Timedelta(days=1):
        window = np.zeros(n, dtype=bool)
        window[-1] = True
        out["since"] = _iso(idx[-2])
    elif ords is not None and (bool(ords.covered[-1]) or (len(ords.known) and bool(ords.known[-1]))):
        lo = int(ords.values[-1]) - int(window_minutes) * 60_000_000_000
        window = ords.values >= lo
        since = ords.to_ns(lo)
        out["since"] = _iso(pd.Timestamp(since)) if since is not None else None
    else:
        lo = idx[-1] - pd.Timedelta(minutes=int(window_minutes))
        window = np.asarray(idx >= lo)
        out["since"] = _iso(lo)
    hits = np.flatnonzero(gaps & window)
    out["gaps"] = int(len(hits))
    if len(hits):
        last = int(hits[-1])
        out["last"] = {"from": _iso(idx[last - 1]), "to": _iso(idx[last])}
    return out


def suspicious_bars(data: pd.DataFrame, window: int = SUSPICIOUS_WINDOW, k: float = SUSPICIOUS_K) -> np.ndarray:
    """
    Maschera delle candele anomale (voce 100), usa solo `close`. Per ogni candela i ≥ `window`: `med` è la mediana dei
    close i-window..i-1, `mad` la mediana di |close - med| sugli stessi, soglia = k × max(mad, 0,1% di |med|). Sospetta
    se |close_i - med| e |close_i - close_(i-1)| superano la soglia (la seconda condizione fa segnalare solo la prima
    candela di un salto che resta). Le prime `window` candele e i close non finiti sono False. Solo candele
    precedenti: la maschera di una candela non cambia aggiungendo dati dopo.
    """
    close = pd.to_numeric(data["close"], errors="coerce").to_numpy(dtype="float64", na_value=np.nan)
    n = len(close)
    out = np.zeros(n, dtype=bool)
    if window < 1 or n <= window:
        return out
    prev = np.lib.stride_tricks.sliding_window_view(close, window)[: n - window]   # riga j: close j..j+window-1
    med = np.median(prev, axis=1)
    mad = np.median(np.abs(prev - med[:, None]), axis=1)
    limit = k * np.maximum(mad, SUSPICIOUS_MAD_FLOOR * np.abs(med))
    cur = close[window:]
    with np.errstate(invalid="ignore"):
        hit = (np.abs(cur - med) > limit) & (np.abs(cur - close[window - 1: n - 1]) > limit)
    out[window:] = hit & np.isfinite(cur) & np.isfinite(limit)
    return out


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
            "errors": [], "warnings": [], "calendar": dict(GENERIC_CALENDAR),
            "suspicious_bars": None, "last_suspicious_bar": None}


def validate_ohlcv(data: pd.DataFrame, interval: str, market: str, symbol=None, source=None) -> dict:
    """
    Qualità delle candele di `data` (vedi il docstring del modulo). Non modifica `data`. Con `symbol` i buchi
    intraday e giornalieri seguono il calendario della borsa (`utils.market_calendar`), dove le tabelle coprono
    le date; altrove, e senza simbolo, la regola generica. Con `source="alpaca-iex"` (voce 105) e candele intraday i
    buchi si contano uguale (`gaps`) ma l'avviso è «N minuti senza scambi su IEX»: IEX è una sola borsa e non ha
    una candela per ogni minuto dei titoli poco scambiati.
    """
    if market not in MARKETS:
        raise ValueError(f"Mercato sconosciuto: {market!r} (attesi: {', '.join(MARKETS)})")
    step = _step(interval)
    n = int(len(data))
    exchange = _calendar_for(symbol, step)
    out = {**report_skeleton(interval, market), "ok": True, "bars": n, "nonpositive_prices": 0,
           "high_below_low": 0, "calendar": _calendar_info(exchange)}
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
        idx = _naive_utc(index)
        gaps, _ = _analyze(idx, step, market, exchange)
        out["gaps"] = int(gaps.sum())
        if out["gaps"]:
            last = int(np.flatnonzero(gaps)[-1])
            if source == IEX_SOURCE and step < pd.Timedelta(days=1):
                missing = int(round(sum((idx[g] - idx[g - 1] - step).total_seconds()
                                        for g in np.flatnonzero(gaps)) / 60))
                out["warnings"].append(f"{_n(missing, 'minuto', 'minuti')} senza scambi su IEX (ultimo da "
                                       f"{_iso(idx[last - 1])} a {_iso(idx[last])})")
            else:
                out["warnings"].append(f"{_n(out['gaps'], 'buco', 'buchi')} nella serie (ultimo: da "
                                       f"{_iso(idx[last - 1])} a {_iso(idx[last])})")

    if step is not None and step < pd.Timedelta(days=1) and "close" in data.columns:
        sus = suspicious_bars(data)
        out["suspicious_bars"] = int(sus.sum())
        if out["suspicious_bars"]:
            out["last_suspicious_bar"] = _iso(index[int(np.flatnonzero(sus)[-1])])
            out["warnings"].append(f"{_n(out['suspicious_bars'], 'candela anomala', 'candele anomale')} (close lontano "
                                   f"dalla mediana delle {SUSPICIOUS_WINDOW} precedenti; ultima: "
                                   f"{out['last_suspicious_bar']})")

    if "volume" in data.columns and market != "forex":
        vol = pd.to_numeric(data["volume"], errors="coerce").to_numpy(dtype="float64", na_value=np.nan)
        zero = np.isfinite(vol) & (vol == 0)
        out["zero_volume"] = int(zero.sum())
        if out["zero_volume"]:
            out["warnings"].append(f"{_n(out['zero_volume'], 'candela', 'candele')} con volume 0")
    return out
