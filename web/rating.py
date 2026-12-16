"""
web/rating.py
=============
GET /api/rating (voce 42 del Piano, contratto I20): lettura dei parametri e risposta, condivise
dall'API (main.py) e dal sito senza server (`web/static_api.rating`), così le due risposte e i
testi d'errore sono gli stessi. Modulo puro: niente rete, FastAPI né `config` a livello di modulo.

Contratto I20
-------------
`GET /api/rating?symbol=SPY&timeframes=15m,1h,1d` (entrambi facoltativi: simbolo del bot, tutti i
timeframe)::

    {"symbol": "SPY",                          # maiuscolo, come /api/backtest
     "evaluated_at": "2026-12-09T14:35:12",    # ora del calcolo, UTC senza fuso
     "method": METHOD_TEXT,
     "timeframes": {
        "15m": {"available": true, "interval": "15m", "period": "1mo",
                "data_source": "yahoo" | "mock" | "snapshot", "data_warning": bool,   # true = serie simulata
                "bar": "2026-12-09T14:15:00",  # inizio dell'ultima candela chiusa (quella che vota): chiusa
                                               # sia a evaluated_at sia all'ora del download dei dati
                "close": float,                # close di quella candela
                "label": "strong_buy" | "buy" | "neutral" | "sell" | "strong_sell" | null,
                "label_text": "acquisto forte" | … | "dati insufficienti",
                "score": float | null,         # (compra − vende)/totale, 6 decimali; null con dati insufficienti
                "buy": int, "sell": int, "neutral": int, "total": int, "missing": int,   # total + missing = 21
                "reason": str,                 # solo con label null
                "groups": {"moving_averages": {label, label_text, score, buy, sell, neutral, total, missing},
                           "oscillators": {…}},
                "votes": [{"name": "sma10", "group": "moving_averages", "vote": 1 | 0 | -1 | null}, …21]},
        "1h": {…},
        "1d": {…} | {"available": false, "interval": "1d", "reason": str}},
     "pivots": {"based_on": "2026-12-08",      # data dell'ultima candela giornaliera chiusa
                "high": float, "low": float, "close": float,
                "classic": {"P", "R1", "R2", "R3", "S1", "S2", "S3"},
                "fibonacci": {"P", "R1", "R2", "R3", "S1", "S2", "S3"}} | null}

Solo i timeframe chiesti compaiono in `timeframes`, nell'ordine 15m, 1h, 1d. `pivots` si calcola
solo quando 1d è fra i timeframe chiesti e disponibile (nessun download in più); altrimenti null.

Candele chiuse (giro 9, correzione): una candela vota solo se è chiusa sia a `evaluated_at` sia all'ora
del download (`fetched_at`, regola di `TradingEngine._closed_bars`): dati presi dalla cache o scaricati
mentre la candela si formava non la chiudono. Senza ora del download l'ultima candela resta aperta.
Stessa regola per i pivot. `frames[tf]` di `rating_response` = (dati, fonte, periodo, fetched_at | None).
Nel sito senza server `static_api.rating(params, csv_text, now=None, fetched_at=None)`: la pagina passa
come `fetched_at` l'ora dello snapshot (`data/index.json` → `symbols[SIMBOLO].updated_at`, ISO con fuso);
senza (serie mock, indice mancante) l'ultima candela giornaliera resta aperta.

Errori (422 dall'API con lo stesso testo del `ValueError` del sito statico):
`SYMBOL_ERROR`, `TIMEFRAMES_ERROR` (valore ricevuto troncato a `ECHO_MAX` caratteri più «…»). Solo
dall'API: 503 con `Retry-After: 5` e `RATING_BUSY_DETAIL` quando sono già in corso
`RATING_MAX_CONCURRENT` richieste (ognuna può scaricare tre serie). Un timeframe che non si può calcolare non è un errore: resta
`available: false` con il motivo (`DOWNLOAD_REASON`, `STATIC_INTRADAY_REASON`, `NO_CLOSED_REASON`).
"""

from __future__ import annotations

# Testi (contratto I20).
SYMBOL_ERROR = "Il simbolo deve avere da 1 a 20 caratteri."
TIMEFRAMES_ERROR = "timeframes deve contenere solo 15m, 1h e 1d separati da virgola, ricevuto {raw!r}"
ECHO_MAX = 40                   # caratteri del valore ricevuto ripetuti nel testo d'errore (poi «…»)
RATING_MAX_CONCURRENT = 2       # richieste di /api/rating in corso insieme sul server
RATING_BUSY_DETAIL = ("Consenso tecnico occupato: già 2 richieste in corso (ognuna scarica fino a tre serie). "
                      "Riprova tra qualche secondo.")
# Download non riuscito sul server (tipo ed errore, 200 caratteri al massimo).
DOWNLOAD_REASON = "dati non disponibili: {kind}: {message}"
# Sito senza server: solo lo snapshot giornaliero.
STATIC_INTRADAY_REASON = "senza server ci sono solo le candele giornaliere: 15m e 1h si calcolano con l'API"
NO_CLOSED_REASON = "dati insufficienti: nessuna candela chiusa"


def parse_rating_query(symbol_raw, timeframes_raw, default_symbol: str) -> tuple[str, list[str]]:
    """
    (simbolo, timeframe) dai parametri di /api/rating. Simbolo: quello del bot se manca; la
    lunghezza (1-20) si conta sul valore ricevuto, poi si tolgono gli spazi ai bordi, come il
    backtest. `timeframes`: vuoto o assente = tutti; valori fra 15m, 1h e 1d separati da virgola
    (spazi ai bordi tollerati), duplicati tolti, nell'ordine di `TIMEFRAMES`. Nel testo d'errore il valore
    ricevuto è troncato a `ECHO_MAX` caratteri.
    """
    from strategy.rating import TIMEFRAMES

    raw_symbol = str(default_symbol if symbol_raw is None else symbol_raw)
    symbol = raw_symbol.strip()
    if not (1 <= len(raw_symbol) <= 20 and symbol):
        raise ValueError(SYMBOL_ERROR)
    raw = "" if timeframes_raw is None else str(timeframes_raw)
    if not raw.strip():
        return symbol, list(TIMEFRAMES)
    wanted = [part.strip() for part in raw.split(",")]
    if any(part not in TIMEFRAMES for part in wanted):
        # Al massimo ECHO_MAX caratteri del valore ricevuto nel testo (422 dell'API e del sito).
        shown = raw if len(raw) <= ECHO_MAX else raw[:ECHO_MAX] + "…"
        raise ValueError(TIMEFRAMES_ERROR.format(raw=shown))
    return symbol, [tf for tf in TIMEFRAMES if tf in wanted]


def download_reason(exc: BaseException) -> str:
    """Motivo di un timeframe il cui download non è riuscito (tipo e messaggio, 200 caratteri)."""
    return DOWNLOAD_REASON.format(kind=type(exc).__name__, message=str(exc)[:200])


def utc_time(value):
    """
    Ora in UTC senza fuso (`pd.Timestamp`) da secondi dal 1970 (`DataInfo.fetched_at`), da un testo ISO
    (con o senza fuso: `updated_at` di data/index.json) o da un `Timestamp`; None se manca, è 0 o non si legge.
    """
    import math

    import pandas as pd

    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            return pd.Timestamp(float(value), unit="s") if math.isfinite(value) and value > 0 else None
        ts = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if ts is pd.NaT:
        return None
    return ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo is not None else ts


def _closed(data, tf: str, now, fetched):
    """Candele chiuse sia a `now` sia all'ora del download; senza ora del download l'ultima resta aperta."""
    from strategy.rating import last_closed

    fetched = utc_time(fetched)
    if fetched is None:
        return data.iloc[:-1]
    return last_closed(data, tf, min(now, fetched))


def _timeframe(tf: str, frame, now) -> tuple[dict, object]:
    """(voce del timeframe, candele chiuse o None) per `frames[tf]` = (dati, fonte, periodo, fetched_at)."""
    from strategy.rating import technical_rating

    if isinstance(frame, str):
        return {"available": False, "interval": tf, "reason": frame}, None
    data, source, period, fetched = frame
    try:
        closed = _closed(data, tf, now, fetched)
        rated = technical_rating(closed)
    except ValueError as exc:            # nessuna candela chiusa, colonne mancanti
        return {"available": False, "interval": tf, "reason": str(exc)}, None
    entry = {"available": True, "interval": tf, "period": period, "data_source": source,
             "data_warning": source == "mock"}
    entry.update(rated)
    return entry, closed


def rating_response(symbol: str, frames: dict, now) -> dict:
    """
    Risposta di /api/rating (contratto I20). `frames[tf]` = (dati, fonte, periodo, ora del download o
    None) oppure il testo del motivo per cui il timeframe non c'è; una candela vota solo se è chiusa sia
    a `now` (UTC senza fuso) sia all'ora del download.
    `pivots` dall'ultima candela giornaliera chiusa, solo se 1d è fra i timeframe calcolati.
    """
    import pandas as pd

    from strategy.rating import METHOD_TEXT, TIMEFRAMES, pivots

    now = pd.Timestamp(now)
    out = {"symbol": symbol.strip().upper(), "evaluated_at": now.isoformat(), "method": METHOD_TEXT,
           "timeframes": {}, "pivots": None}
    for tf in TIMEFRAMES:
        if tf not in frames:
            continue
        entry, closed = _timeframe(tf, frames[tf], now)
        out["timeframes"][tf] = entry
        if tf == "1d" and closed is not None:
            out["pivots"] = pivots(closed)
    return out
