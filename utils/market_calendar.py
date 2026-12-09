"""
utils/market_calendar.py
========================
Calendari delle borse per il controllo dei buchi nelle candele (voce 25 del Piano, contratto I18,
estensione di I14). Modulo puro: solo numpy, pandas, re, dataclasses e datetime; niente rete, `config`,
FastAPI né `zoneinfo` (Pyodide 314.0.8 non ha tzdata). Gira uguale nel bot (pandas 2) e nel sito senza
server (Pyodide, pandas 3): i conti sono su interi in nanosecondi e su `datetime64[D]`.

Contratto I18 (le forme JSON che usano `utils/candle_checks.py`, il motore e la pagina)
-----------------------------------------------------------------------------------------

`validate_ohlcv(...)["calendar"]`::

    {"name": "XNYS" | "XTKS" | "XHKG" | "FX" | "24/7" | None,
     "label": "NYSE/Nasdaq" | "Borsa di Tokyo (JPX)" | "Borsa di Hong Kong (HKEX)" | "Forex 24/5"
              | "Crypto 24/7" | "regola generica",
     "holidays_through": 2027 | None}     # ultimo anno delle tabelle delle festività (None: nessuna tabella)

`name` None vuol dire «regola generica» (quella di prima del giro 7): simbolo senza calendario noto
(`.MI`, `.L`, `.DE`…), nessun simbolo, intervallo settimanale o mensile. Fuori dagli anni coperti dalle
tabelle si torna alla regola generica coppia per coppia, ma `name` resta quello del simbolo.

`recent_gaps(...)` (in `utils/candle_checks.py`)::

    {"window_minutes": 60,            # ampiezza della finestra (minuti di mercato aperto per le borse)
     "since": ISO | None,             # inizio della finestra (None: meno di 2 candele)
     "gaps": int | None,              # buchi la cui candela d'arrivo cade nella finestra (None: non controllati)
     "last": {"from": ISO, "to": ISO} | None}   # ultimo buco della finestra

Una risposta senza queste chiavi (server di prima) vale «nessun calendario, nessun blocco per buchi».
"""

from __future__ import annotations

# Nomi e testi dei calendari (contratto I18): la pagina mostra `label`.
CALENDAR_LABELS: dict = {
    "XNYS": "NYSE/Nasdaq",
    "XTKS": "Borsa di Tokyo (JPX)",
    "XHKG": "Borsa di Hong Kong (HKEX)",
    "FX": "Forex 24/5",
    "24/7": "Crypto 24/7",
}
GENERIC_LABEL = "regola generica"
