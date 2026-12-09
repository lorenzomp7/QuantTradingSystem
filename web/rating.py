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
                "bar": "2026-12-09T14:15:00",  # inizio dell'ultima candela chiusa (quella che vota)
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

Errori (422 dall'API con lo stesso testo del `ValueError` del sito statico):
`SYMBOL_ERROR`, `TIMEFRAMES_ERROR`. Un timeframe che non si può calcolare non è un errore: resta
`available: false` con il motivo (`DOWNLOAD_REASON`, `STATIC_INTRADAY_REASON`, `NO_CLOSED_REASON`).
"""

from __future__ import annotations

# Testi (contratto I20).
SYMBOL_ERROR = "Il simbolo deve avere da 1 a 20 caratteri."
TIMEFRAMES_ERROR = "timeframes deve contenere solo 15m, 1h e 1d separati da virgola, ricevuto {raw!r}"
# Download non riuscito sul server (tipo ed errore, 200 caratteri al massimo).
DOWNLOAD_REASON = "dati non disponibili: {kind}: {message}"
# Sito senza server: solo lo snapshot giornaliero.
STATIC_INTRADAY_REASON = "senza server ci sono solo le candele giornaliere: 15m e 1h si calcolano con l'API"
NO_CLOSED_REASON = "dati insufficienti: nessuna candela chiusa"
