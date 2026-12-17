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
(`.MI`, `.L`, `.DE`…), futures, nessun simbolo, intervallo settimanale o mensile. Fuori dagli anni coperti
dalle tabelle `name` resta quello del simbolo e vale la regola descritta sotto.

`recent_gaps(...)` (in `utils/candle_checks.py`)::

    {"window_minutes": 60,            # ampiezza della finestra (minuti di mercato aperto per le borse)
     "since": ISO | None,             # inizio della finestra (None: meno di 2 candele)
     "gaps": int | None,              # buchi la cui candela d'arrivo cade nella finestra (None: non controllati)
     "last": {"from": ISO, "to": ISO} | None}   # ultimo buco della finestra

Una risposta senza queste chiavi (server di prima) vale «nessun calendario, nessun blocco per buchi».
Gli istanti delle candele (`since`, `last.from`, `last.to`) sono ISO senza fuso, in UTC, come l'indice dei dati.

Fuori dalle tabelle, in tutti e due i sensi, le borse note usano le sedute dei giorni feriali, con la pausa
pranzo, senza festività né mezze giornate: dopo `holidays_through` (dal 2028 con le tabelle di oggi) e prima
delle tabelle (Tokyo e Hong Kong prima del 2024, New York dal 2007 al 2023; prima del 2007 New York torna alla
regola generica, perché la regola dell'ora legale è quella del 2007). In quegli anni un buco conta solo dentro
lo stesso giorno di borsa: una festività o una mezza giornata non diventano mai buchi, la pausa pranzo nemmeno,
ma con candele intraday non si vede nemmeno una seduta intera mancante. Le giornaliere tornano alla regola
generica. Solo per i dati oltre `holidays_through` il bot scrive un WARNING, una volta sola: vanno aggiornate
le tabelle.

Calendari
---------

| Simbolo | Calendario |
|---|---|
| `…=X` | `FX`: dalla domenica alle 17:00 di New York al venerdì alle 17:00; pause tollerate il 25/12 e l'1/1 |
| altri simboli con `=` (`GC=F`, `ES=F`: futures) | None: regola generica (sedute diverse da quelle delle borse) |
| crypto (come `strategy.metrics.infer_market`) | `24/7`: nessuna pausa |
| `.T`, `^N225` | `XTKS`: 09:00-11:30 e 12:30-15:00 JST (UTC+9) fino al 4/11/2024; dal 5/11/2024 12:30-15:25 più l'asta di chiusura delle 15:30 (la sua candela conta zero) |
| `.HK`, `^HSI` | `XHKG`: 09:30-12:00 e 13:00-16:00 HKT (UTC+8); mezze giornate 09:30-12:00 |
| senza suffisso (anche le classi di azioni con il trattino, `BRK-B`, `BF-B`), `^GSPC`, `^IXIC`, `^DJI`, `^RUT`, `^VIX` | `XNYS`: 09:30-16:00 di New York; chiusure anticipate alle 13:00 |
| altri suffissi (`.MI`, `.L`, `.DE`…) | None: regola generica |

Fusi senza database: Tokyo e Hong Kong non hanno ora legale (UTC+9 e UTC+8 fissi); New York segue la regola
in vigore dal 2007 (ora legale dalla seconda domenica di marzo alla prima domenica di novembre, cambio alle
02:00 locali, prima e dopo le sedute). HKEX dal 23/09/2024 non chiude più per tifoni o pioggia nera: nessuna
chiusura meteo nelle tabelle (le chiusure meteo di prima, rare, possono comparire come buchi veri).

Forex: la prima ora dopo l'apertura della domenica e l'ultima ora prima della chiusura del venerdì sono
tollerate (le candele ci sono o no a seconda del fornitore: d'estate alcuni aprono alle 22:00 UTC invece che
alle 21:00, d'inverno altri chiudono alle 21:00 UTC invece che alle 22:00). Natale e capodanno sono pause
ammesse dalle 17:00 di New York della vigilia (24/12 e 31/12) fino alla fine della giornata UTC del 25/12 e
dell'1/1, più una candela: le candele presenti in quelle ore non contano. Tolleranze, vigilie e l'asta di
Tokyo sono regole prudenti (meglio un buco non visto che un falso blocco) **non verificate su dati reali di
Yahoo**: da controllare con un download vero.

Fonti delle tabelle (consultate il 09/12/2026; aggiornarle ogni anno: un test promemoria fallisce dal
1/10/2027). Sabati e domeniche non sono sedute e non sono nelle tabelle.

* XNYS, festività e chiusure alle 13:00:
  2026-2027: https://www.nyse.com/markets/hours-calendars («Holidays & Trading Hours»);
  2024-2025: comunicato NYSE Group del 10/11/2023 «NYSE Group Announces 2024, 2025 and 2026 Holiday and Early
  Closings Calendar» (https://ir.theice.com/press/news-details/2023/NYSE-Group-Announces-2024-2025-and-2026-
  Holiday-and-Early-Closings-Calendar/default.aspx) più la chiusura del 9/1/2025 (giornata di lutto per Jimmy
  Carter, comunicato NYSE del 30/12/2024 su ir.theice.com).
* XTKS: 2026-2027: https://www.jpx.co.jp/english/corporate/about-jpx/calendar/index.html («Market Holidays»).
  2024-2025 (la pagina JPX non li mostra più): festività nazionali dal file ufficiale del Cabinet Office
  https://www8.cao.go.jp/chosei/shukujitsu/syukujitsu.csv più i giorni di chiusura del 2 e 3 gennaio e del
  31 dicembre, la stessa regola che la pagina JPX applica nel 2026 e nel 2027 («Market Holiday»).
* XHKG, festività e mezze giornate: circolari della Stock Exchange of Hong Kong «Hong Kong Securities Market
  Holiday Schedule»: CT/079/23 del 09/06/2023 (2024), CT/063/24 del 17/05/2024 (2025), CT/075/25 del
  02/06/2025 (2026), CT/077/26 del 01/06/2026 (2027), su https://www.hkex.com.hk (Services › Circulars and
  Notices › Participant and Members Circulars › SEHK).
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

# Nomi e testi dei calendari (contratto I18): la pagina mostra `label`.
CALENDAR_LABELS: dict = {
    "XNYS": "NYSE/Nasdaq",
    "XTKS": "Borsa di Tokyo (JPX)",
    "XHKG": "Borsa di Hong Kong (HKEX)",
    "FX": "Forex 24/5",
    "24/7": "Crypto 24/7",
}
GENERIC_LABEL = "regola generica"

# ---------------------------------------------------------------------------------- tabelle (vedi le fonti)
HOLIDAYS: dict = {
    "XNYS": {
        2024: ("2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29", "2024-05-27", "2024-06-19", "2024-07-04",
               "2024-09-02", "2024-11-28", "2024-12-25"),
        2025: ("2025-01-01", "2025-01-09", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26", "2025-06-19",
               "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25"),
        2026: ("2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19", "2026-07-03",
               "2026-09-07", "2026-11-26", "2026-12-25"),
        2027: ("2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18", "2027-07-05",
               "2027-09-06", "2027-11-25", "2027-12-24"),
    },
    "XTKS": {
        2024: ("2024-01-01", "2024-01-02", "2024-01-03", "2024-01-08", "2024-02-12", "2024-02-23", "2024-03-20",
               "2024-04-29", "2024-05-03", "2024-05-06", "2024-07-15", "2024-08-12", "2024-09-16", "2024-09-23",
               "2024-10-14", "2024-11-04", "2024-12-31"),
        2025: ("2025-01-01", "2025-01-02", "2025-01-03", "2025-01-13", "2025-02-11", "2025-02-24", "2025-03-20",
               "2025-04-29", "2025-05-05", "2025-05-06", "2025-07-21", "2025-08-11", "2025-09-15", "2025-09-23",
               "2025-10-13", "2025-11-03", "2025-11-24", "2025-12-31"),
        2026: ("2026-01-01", "2026-01-02", "2026-01-12", "2026-02-11", "2026-02-23", "2026-03-20", "2026-04-29",
               "2026-05-04", "2026-05-05", "2026-05-06", "2026-07-20", "2026-08-11", "2026-09-21", "2026-09-22",
               "2026-09-23", "2026-10-12", "2026-11-03", "2026-11-23", "2026-12-31"),
        2027: ("2027-01-01", "2027-01-11", "2027-02-11", "2027-02-23", "2027-03-22", "2027-04-29", "2027-05-03",
               "2027-05-04", "2027-05-05", "2027-07-19", "2027-08-11", "2027-09-20", "2027-09-23", "2027-10-11",
               "2027-11-03", "2027-11-23", "2027-12-31"),
    },
    "XHKG": {
        2024: ("2024-01-01", "2024-02-12", "2024-02-13", "2024-03-29", "2024-04-01", "2024-04-04", "2024-05-01",
               "2024-05-15", "2024-06-10", "2024-07-01", "2024-09-18", "2024-10-01", "2024-10-11", "2024-12-25",
               "2024-12-26"),
        2025: ("2025-01-01", "2025-01-29", "2025-01-30", "2025-01-31", "2025-04-04", "2025-04-18", "2025-04-21",
               "2025-05-01", "2025-05-05", "2025-07-01", "2025-10-01", "2025-10-07", "2025-10-29", "2025-12-25",
               "2025-12-26"),
        2026: ("2026-01-01", "2026-02-17", "2026-02-18", "2026-02-19", "2026-04-03", "2026-04-06", "2026-04-07",
               "2026-05-01", "2026-05-25", "2026-06-19", "2026-07-01", "2026-10-01", "2026-10-19", "2026-12-25"),
        2027: ("2027-01-01", "2027-02-08", "2027-02-09", "2027-03-26", "2027-03-29", "2027-04-05", "2027-05-13",
               "2027-06-09", "2027-07-01", "2027-09-16", "2027-10-01", "2027-10-08", "2027-12-27"),
    },
}
# Mezze giornate: NYSE chiude alle 13:00, HKEX alle 12:00 (niente seduta del pomeriggio); Tokyo non ne ha.
HALF_DAYS: dict = {
    "XNYS": ("2024-07-03", "2024-11-29", "2024-12-24", "2025-07-03", "2025-11-28", "2025-12-24", "2026-11-27",
             "2026-12-24", "2027-11-26"),
    "XTKS": (),
    "XHKG": ("2024-02-09", "2024-12-24", "2024-12-31", "2025-01-28", "2025-12-24", "2025-12-31", "2026-02-16",
             "2026-12-24", "2026-12-31", "2027-02-05", "2027-12-24", "2027-12-31"),
}
HOLIDAYS_FROM: dict = {exch: min(years) for exch, years in HOLIDAYS.items()}
HOLIDAYS_THROUGH: dict = {exch: max(years) for exch, years in HOLIDAYS.items()}

# Sedute in minuti dalla mezzanotte locale; fuso fisso (ore) dove non c'è ora legale.
_TOKYO_NEW_CLOSE = _dt.date(2024, 11, 5)          # dal 5/11/2024 continua fino alle 15:25, asta alle 15:30
_FIXED_OFFSET_H = {"XTKS": 9, "XHKG": 8}
_NY_DST_FROM_YEAR = 2007                          # regola dell'ora legale degli Stati Uniti in vigore dal 2007
_FX_HOLIDAYS = ((12, 25), (1, 1))
_FX_OPEN_TOLERANCE_MIN = 60                       # prima ora dopo l'apertura della domenica
_FX_CLOSE_TOLERANCE_MIN = 60                      # ultima ora prima della chiusura del venerdì

_NS_MIN = 60 * 1_000_000_000
_NS_HOUR = 60 * _NS_MIN
_NS_DAY = 24 * _NS_HOUR
_SPAN_DAYS = 7                                    # sedute costruite per l'arco dei dati ± 7 giorni

_NYSE_INDEXES = {"^GSPC", "^IXIC", "^DJI", "^RUT", "^VIX"}
_CRYPTO_QUOTES = {"USD", "USDT", "USDC", "EUR", "GBP", "JPY", "BTC", "ETH"}   # come strategy.metrics


def exchange_for(symbol) -> str | None:
    """Calendario del simbolo (tabella nel docstring del modulo), o None per la regola generica."""
    s = str(symbol or "").strip().upper()
    if not s:
        return None
    if s.endswith("=X"):
        return "FX"
    if "=" in s:
        return None          # futures (GC=F, ES=F) e altri strumenti di Yahoo con «=»: regola generica
    m = re.fullmatch(r"[A-Z0-9]+-([A-Z]+)", s)
    if m and m.group(1) in _CRYPTO_QUOTES:
        return "24/7"
    if s.endswith(".T") or s == "^N225":
        return "XTKS"
    if s.endswith(".HK") or s == "^HSI":
        return "XHKG"
    if s in _NYSE_INDEXES:
        return "XNYS"
    if "." in s or s.startswith("^"):
        return None
    return "XNYS"            # anche le classi di azioni con il trattino (BRK-B, BF-B): le crypto sono già uscite


def calendar_info(exchange: str | None) -> dict:
    """La chiave `calendar` del contratto I18."""
    if exchange is None:
        return {"name": None, "label": GENERIC_LABEL, "holidays_through": None}
    return {"name": exchange, "label": CALENDAR_LABELS[exchange], "holidays_through": HOLIDAYS_THROUGH.get(exchange)}


# ---------------------------------------------------------------------------------------------- fusi orari
def _nth_sunday(year: int, month: int, n: int) -> _dt.date:
    first = _dt.date(year, month, 1)
    return first + _dt.timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def ny_offset_hours(day) -> int:
    """Ore da sommare all'UTC per l'ora di New York nel giorno `day` (-4 con l'ora legale, -5 senza)."""
    day = pd.Timestamp(day).date()
    if day.year < _NY_DST_FROM_YEAR:
        raise ValueError(f"Regola dell'ora legale di New York nota solo dal {_NY_DST_FROM_YEAR}: {day}")
    return -4 if _nth_sunday(day.year, 3, 2) <= day < _nth_sunday(day.year, 11, 1) else -5


def _offset_ns(exchange: str, day: _dt.date) -> int:
    hours = ny_offset_hours(day) if exchange in ("XNYS", "FX") else _FIXED_OFFSET_H[exchange]
    return hours * _NS_HOUR


# ---------------------------------------------------------------------------------------------- sedute
def _covered(exchange: str, year: int) -> bool:
    if exchange == "FX":
        return year >= _NY_DST_FROM_YEAR
    return HOLIDAYS_FROM[exchange] <= year <= HOLIDAYS_THROUGH[exchange]


def _closed_days(exchange: str) -> np.ndarray:
    return np.array([d for days in HOLIDAYS[exchange].values() for d in days], dtype="datetime64[D]")


def _local_sessions(exchange: str, day: _dt.date) -> list:
    """Sedute del giorno di borsa `day` in minuti dalla mezzanotte locale."""
    half = day.isoformat() in HALF_DAYS[exchange]
    if exchange == "XNYS":
        return [(9 * 60 + 30, 13 * 60)] if half else [(9 * 60 + 30, 16 * 60)]
    if exchange == "XTKS":
        # Dal 5/11/2024 la seduta continua finisce alle 15:25 e alle 15:30 c'è l'asta di chiusura: la sua candela
        # è fuori seduta (conta zero), e se manca non è un buco.
        close = 15 * 60 + 25 if day >= _TOKYO_NEW_CLOSE else 15 * 60
        return [(9 * 60, 11 * 60 + 30), (12 * 60 + 30, close)]
    if exchange == "XHKG":
        return [(9 * 60 + 30, 12 * 60)] if half else [(9 * 60 + 30, 12 * 60), (13 * 60, 16 * 60)]
    raise ValueError(f"Calendario senza sedute giornaliere: {exchange!r}")


def _is_session_day(exchange: str, day: _dt.date) -> bool:
    """Giorno di borsa; fuori dalle tabelle ogni giorno feriale (festività sconosciute)."""
    if not _covered(exchange, day.year):
        return day.weekday() < 5
    return day.weekday() < 5 and day.isoformat() not in _HOLIDAY_SETS[exchange]


def _known(exchange: str, year: int) -> bool:
    """Anni per cui le sedute si costruiscono (con o senza tabelle): per New York serve l'ora legale dal 2007."""
    return year >= _NY_DST_FROM_YEAR if exchange in ("XNYS", "FX") else True


_HOLIDAY_SETS = {exch: {d for days in years.values() for d in days} for exch, years in HOLIDAYS.items()}


def _day_intervals(exchange: str, day: _dt.date) -> list:
    """
    Sedute del giorno locale `day` come (inizio, fine) in ns UTC; [] se non è un giorno di borsa. Fuori dalle
    tabelle: sedute dei giorni feriali con la pausa pranzo, senza festività né mezze giornate.
    """
    if not _known(exchange, day.year) or not _is_session_day(exchange, day):
        return []
    midnight = (np.datetime64(day, "D") - np.datetime64(0, "D")).astype("int64") * _NS_DAY
    off = _offset_ns(exchange, day)
    return [(midnight + a * _NS_MIN - off, midnight + b * _NS_MIN - off) for a, b in _local_sessions(exchange, day)]


def sessions_utc(exchange: str, day) -> list:
    """Sedute del giorno di borsa `day` (data locale) come coppie di `pd.Timestamp` UTC senza fuso."""
    day = pd.Timestamp(day).date()
    if exchange not in HOLIDAYS:
        raise ValueError(f"Calendario senza tabelle: {exchange!r}")
    if not _covered(exchange, day.year):
        raise ValueError(f"{exchange}: anno {day.year} fuori dalle tabelle ({HOLIDAYS_FROM[exchange]}-"
                         f"{HOLIDAYS_THROUGH[exchange]})")
    return [(pd.Timestamp(a), pd.Timestamp(b)) for a, b in _day_intervals(exchange, day)]


def _fx_intervals(lo_day: _dt.date, hi_day: _dt.date, step_ns: int) -> list:
    """Settimane del forex (domenica 17:00 + tolleranza → venerdì 17:00 di New York) meno le pause di 25/12 e 1/1."""
    out = []
    sunday = lo_day - _dt.timedelta(days=(lo_day.weekday() + 1) % 7)
    while sunday <= hi_day:
        friday = sunday + _dt.timedelta(days=5)
        if _covered("FX", sunday.year):
            start = _midnight_ns(sunday) + (17 * 60 + _FX_OPEN_TOLERANCE_MIN) * _NS_MIN - _offset_ns("FX", sunday)
            end = _midnight_ns(friday) + (17 * 60 - _FX_CLOSE_TOLERANCE_MIN) * _NS_MIN - _offset_ns("FX", friday)
            out.append((start, end))
        sunday += _dt.timedelta(days=7)
    for year in range(lo_day.year - 1, hi_day.year + 2):
        for month, dom in _FX_HOLIDAYS:
            holiday = _dt.date(year, month, dom)
            eve = holiday - _dt.timedelta(days=1)
            if not _covered("FX", eve.year):
                continue
            # Dalle 17:00 di New York della vigilia alla fine della giornata UTC della festa, più una candela.
            a = _midnight_ns(eve) + 17 * 60 * _NS_MIN - _offset_ns("FX", eve)
            b = _midnight_ns(holiday) + _NS_DAY + max(int(step_ns), 0)
            cut = []
            for s, e in out:
                if e <= a or s >= b:
                    cut.append((s, e))
                    continue
                if s < a:
                    cut.append((s, a))
                if e > b:
                    cut.append((b, e))
            out = cut
    return out


def _midnight_ns(day: _dt.date) -> int:
    return int((np.datetime64(day, "D") - np.datetime64(0, "D")).astype("int64")) * _NS_DAY


def _ns_date(value_ns: int) -> _dt.date:
    return _dt.date(1970, 1, 1) + _dt.timedelta(days=int(value_ns // _NS_DAY))


# ---------------------------------------------------------------------------------------------- ordinali
@dataclass(frozen=True)
class Ordinals:
    """
    Posizione di ogni candela nel tempo di mercato aperto.

    * `kind="intraday"`: `values` = ns di mercato aperto da un'origine fissa (l'inizio della prima seduta
      costruita); una candela fuori seduta si aggancia al bordo della seduta precedente (conta zero).
    * `kind="daily"`: `values` = 2 × (giorni di borsa prima della data) + 1 se la data è un giorno di borsa:
      le sedute mancanti fra due date si leggono con `missing_sessions`.

    `covered` è False dove la data è fuori dagli anni delle tabelle. `known` (solo intraday) è True dove le sedute
    si sono costruite lo stesso (giorni feriali con la pausa pranzo, senza festività): lì un buco conta solo
    dentro lo stesso giorno di borsa (`day`, data locale in giorni dal 1970). Altrove vale la regola generica.
    """

    kind: str
    values: np.ndarray
    covered: np.ndarray
    known: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=bool))
    day: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype="int64"))
    starts: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype="int64"))
    cum: np.ndarray = field(default_factory=lambda: np.zeros(1, dtype="int64"))

    def to_ns(self, value: int) -> int | None:
        """Istante UTC (ns) che corrisponde all'ordinale intraday `value` (l'inverso di `values`)."""
        if self.kind != "intraday" or not len(self.starts):
            return None
        j = int(np.clip(np.searchsorted(self.cum, value, side="right") - 1, 0, len(self.starts) - 1))
        return int(self.starts[j] + (int(value) - int(self.cum[j])))

    def missing_sessions(self) -> np.ndarray:
        """Per le giornaliere: sedute che mancano fra la candela i-1 e la candela i (lunghezza n-1)."""
        v = self.values
        return v[1:] // 2 - (v[:-1] // 2 + v[:-1] % 2)


def _local_dates(index_ns: np.ndarray, exchange: str) -> np.ndarray:
    """Data di ogni candela giornaliera: l'indice com'è se tutte le ore sono 00:00, altrimenti la data locale."""
    if not len(index_ns) or not (index_ns % _NS_DAY).any():
        return index_ns // _NS_DAY
    if exchange == "FX":
        # Le giornaliere del forex sono alla mezzanotte di un fuso vicino (Londra): la mezzanotte UTC più vicina.
        return (index_ns + 12 * _NS_HOUR) // _NS_DAY
    if exchange == "XNYS":
        utc_days = index_ns // _NS_DAY
        offs = np.array([_offset_ns("XNYS", _ns_date(d * _NS_DAY)) if _ns_date(d * _NS_DAY).year >= _NY_DST_FROM_YEAR
                         else -5 * _NS_HOUR for d in utc_days], dtype="int64")
        return (index_ns + offs) // _NS_DAY
    return (index_ns + _FIXED_OFFSET_H[exchange] * _NS_HOUR) // _NS_DAY


def session_day(bar, exchange: str | None) -> str:
    """
    Giornata di una candela (`bar`: testo ISO o Timestamp, in UTC), come data «AAAA-MM-GG» (voce 86, limiti
    giornalieri). Per NYSE/Nasdaq, Tokyo e Hong Kong è la data locale della seduta (New York con l'ora legale,
    come `_local_dates`); per le crypto, il forex e i simboli senza calendario (`exchange` None: «.MI», «=F») la
    data UTC, quindi la giornata cambia a mezzanotte UTC. Una candela alle 00:00 esatte (le giornaliere) tiene
    la sua data. Scalare e senza fusi di sistema: serve a ogni candela del ciclo e gira anche nel browser.
    """
    ts = pd.Timestamp(bar)
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC").tz_localize(None)
    ns = int(ts.value)
    if exchange in ("XNYS", "XTKS", "XHKG") and ns % _NS_DAY:
        if exchange == "XNYS":
            utc_day = _ns_date(ns)
            off = (ny_offset_hours(utc_day) if utc_day.year >= _NY_DST_FROM_YEAR else -5) * _NS_HOUR
        else:
            off = _FIXED_OFFSET_H[exchange] * _NS_HOUR
        ns += off
    return _ns_date(ns).isoformat()


def _years(days: np.ndarray) -> np.ndarray:
    return days.astype("datetime64[D]").astype("datetime64[Y]").astype("int64") + 1970


def session_ordinals(index_ns, exchange: str, kind: str, step_ns: int = 0) -> Ordinals:
    """
    Ordinali delle candele `index_ns` (ns UTC, crescenti) nel calendario `exchange` (vedi `Ordinals`).
    `kind` è "intraday" o "daily"; `step_ns` (durata della candela) serve alle pause tollerate del forex.
    Sedute costruite solo per l'arco dei dati ± 7 giorni: l'esito di una coppia di candele non dipende da
    quelle che vengono dopo (niente look-ahead).
    """
    index_ns = np.asarray(index_ns, dtype="int64")
    n = len(index_ns)
    if exchange not in CALENDAR_LABELS:
        raise ValueError(f"Calendario sconosciuto: {exchange!r}")
    if kind not in ("intraday", "daily"):
        raise ValueError(f"Tipo di ordinale sconosciuto: {kind!r}")
    if exchange == "24/7":
        values = index_ns.copy() if kind == "intraday" else 2 * (index_ns // _NS_DAY) + 1
        return Ordinals(kind, values, np.ones(n, dtype=bool))
    if kind == "daily":
        return _daily_ordinals(index_ns, exchange)
    return _intraday_ordinals(index_ns, exchange, step_ns)


def _daily_ordinals(index_ns: np.ndarray, exchange: str) -> Ordinals:
    days = _local_dates(index_ns, exchange)
    if not len(days):
        return Ordinals("daily", np.zeros(0, dtype="int64"), np.zeros(0, dtype=bool))
    years = _years(days)
    if exchange == "FX":
        covered = np.ones(len(days), dtype=bool)
    else:
        covered = (years >= HOLIDAYS_FROM[exchange]) & (years <= HOLIDAYS_THROUGH[exchange])
    grid = np.arange(days.min() - _SPAN_DAYS, days.max() + _SPAN_DAYS + 1, dtype="int64").astype("datetime64[D]")
    if exchange == "FX":
        md = pd.DatetimeIndex(grid)
        closed = np.zeros(len(grid), dtype=bool)
        for month, dom in _FX_HOLIDAYS:
            closed |= np.asarray((md.month == month) & (md.day == dom))
        ok = np.is_busday(grid) & ~closed
    else:
        gy = _years(grid)
        ok = (np.is_busday(grid, holidays=_closed_days(exchange)) & (gy >= HOLIDAYS_FROM[exchange])
              & (gy <= HOLIDAYS_THROUGH[exchange]))
    sessions = grid[ok].astype("int64")
    left = np.searchsorted(sessions, days, side="left")
    on = (left < len(sessions)) & (sessions[np.minimum(left, max(len(sessions) - 1, 0))] == days) \
        if len(sessions) else np.zeros(len(days), dtype=bool)
    return Ordinals("daily", (2 * left + on).astype("int64"), covered)


def _intraday_ordinals(index_ns: np.ndarray, exchange: str, step_ns: int) -> Ordinals:
    n = len(index_ns)
    if not n:
        return Ordinals("intraday", np.zeros(0, dtype="int64"), np.zeros(0, dtype=bool))
    lo_day = _ns_date(int(index_ns.min())) - _dt.timedelta(days=_SPAN_DAYS)
    hi_day = _ns_date(int(index_ns.max())) + _dt.timedelta(days=_SPAN_DAYS)
    if exchange == "FX":
        intervals = _fx_intervals(lo_day, hi_day, step_ns)
        local_day = index_ns // _NS_DAY
        years = _years(local_day)
        covered = years >= _NY_DST_FROM_YEAR
        known = covered.copy()
    else:
        intervals = []
        day = lo_day
        while day <= hi_day:
            intervals += _day_intervals(exchange, day)
            day += _dt.timedelta(days=1)
        # Anno della data locale (al capodanno New York è sempre a UTC-5).
        off = (-5 if exchange == "XNYS" else _FIXED_OFFSET_H[exchange]) * _NS_HOUR
        local_day = (index_ns + off) // _NS_DAY
        years = _years(local_day)
        covered = (years >= HOLIDAYS_FROM[exchange]) & (years <= HOLIDAYS_THROUGH[exchange])
        known = np.array([_known(exchange, int(y)) for y in years], dtype=bool)
    if not intervals:
        return Ordinals("intraday", np.zeros(n, dtype="int64"), np.zeros(n, dtype=bool), np.zeros(n, dtype=bool),
                        local_day.astype("int64"))
    intervals.sort()
    starts = np.array([a for a, _ in intervals], dtype="int64")
    lengths = np.array([b - a for a, b in intervals], dtype="int64")
    cum = np.concatenate([[0], np.cumsum(lengths)]).astype("int64")
    i = np.searchsorted(starts, index_ns, side="right") - 1
    j = np.maximum(i, 0)
    inside = np.clip(index_ns - starts[j], 0, lengths[j])
    values = np.where(i < 0, 0, cum[j] + inside).astype("int64")
    return Ordinals("intraday", values, covered, known, local_day.astype("int64"), starts, cum)
