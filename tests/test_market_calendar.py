"""
Calendari delle borse e buchi recenti (voce 25, giro 7, contratto I18).

`utils/market_calendar.py` dà le sedute di NYSE/Nasdaq, Tokyo, Hong Kong, forex e crypto con tabelle proprie
(niente librerie né tzdata); `utils/candle_checks.py` le usa per i buchi (`validate_ohlcv(..., symbol=)`) e per i
buchi dell'ultima ora (`recent_gaps`). Tutti i dati sono costruiti a mano: niente rete.
"""

from __future__ import annotations

import ast
import datetime as dt
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from strategy.metrics import infer_market
from utils import market_calendar as mc
from utils.candle_checks import gap_positions, recent_gaps, validate_ohlcv
from utils.data_fetcher import generate_mock_ohlcv


def _series(index) -> pd.DataFrame:
    idx = pd.DatetimeIndex(index)
    n = len(idx)
    return pd.DataFrame({"open": np.full(n, 10.0), "high": np.full(n, 11.0), "low": np.full(n, 9.0),
                         "close": np.full(n, 10.0), "volume": np.full(n, 100.0)}, index=idx)


def _spans(day: str, spans, step: str) -> pd.DatetimeIndex:
    """Candele allineate alle sedute di `day`: `spans` = [("00:00", "02:30"), ...] in UTC, inizio ≤ t < fine."""
    out = pd.DatetimeIndex([])
    for a, b in spans:
        start, end = pd.Timestamp(f"{day} {a}"), pd.Timestamp(f"{day} {b}")
        freq = step[:-1] + "min" if step.endswith("m") else step              # "5m" per pandas sono mesi
        rng = pd.date_range(start, end, freq=freq, inclusive="left")
        out = out.append(rng)
    return out


def _days(days, spans, step):
    out = pd.DatetimeIndex([])
    for d in days:
        out = out.append(_spans(d, spans(d) if callable(spans) else spans, step))
    return out


def _gaps(index, interval, symbol, market=None):
    return validate_ohlcv(_series(index), interval, market or infer_market(symbol), symbol=symbol)["gaps"]


# ------------------------------------------------------------------------------ 1. exchange_for
@pytest.mark.parametrize("symbol,expected", [
    ("SPY", "XNYS"), ("aapl", "XNYS"), ("BRK-B", "XNYS"), ("^GSPC", "XNYS"), ("^IXIC", "XNYS"), ("^DJI", "XNYS"),
    ("^RUT", "XNYS"), ("^VIX", "XNYS"),
    ("7203.T", "XTKS"), ("^N225", "XTKS"),
    ("0700.HK", "XHKG"), ("^HSI", "XHKG"),
    ("EURUSD=X", "FX"), ("usdjpy=x", "FX"),
    ("BTC-USD", "24/7"), ("ETH-USDT", "24/7"),
    ("ENI.MI", None), ("VOD.L", None), ("SAP.DE", None), ("^FTSE", None), ("", None), (None, None),
])
def test_exchange_for(symbol, expected):
    assert mc.exchange_for(symbol) == expected


@pytest.mark.parametrize("symbol", ["BTC-USD", "ETH-EUR", "SOL-USDC", "BRK-B", "EURUSD=X", "SPY", "X-YZ"])
def test_exchange_for_agrees_with_infer_market(symbol):
    market = infer_market(symbol)
    assert (mc.exchange_for(symbol) == "24/7") == (market == "crypto")
    assert (mc.exchange_for(symbol) == "FX") == (market == "forex")


# ------------------------------------------------------------------------------ 2. ora legale di New York
@pytest.mark.parametrize("day,utc", [
    ("2026-03-06", "2026-03-06 14:30"),     # venerdì prima dell'8 marzo: EST
    ("2026-03-09", "2026-03-09 13:30"),     # lunedì dopo: EDT
    ("2026-10-30", "2026-10-30 13:30"),     # venerdì prima dell'1 novembre: EDT
    ("2026-11-02", "2026-11-02 14:30"),     # lunedì dopo: EST
])
def test_new_york_daylight_saving(day, utc):
    (start, end), = mc.sessions_utc("XNYS", day)
    assert start == pd.Timestamp(utc) and end - start == pd.Timedelta(hours=6, minutes=30)


def test_new_york_dst_weekends_with_real_candles():
    before = _days(["2026-03-05", "2026-03-06"], [("14:30", "21:00")], "1h")
    after = _days(["2026-03-09", "2026-03-10"], [("13:30", "20:00")], "1h")
    assert _gaps(before.append(after), "1h", "SPY") == 0
    # con l'ora sbagliata (EST anche dopo il cambio) l'ultima ora della seduta manca ogni giorno
    wrong = _days(["2026-03-09", "2026-03-10"], [("14:30", "20:00")], "5m")
    assert _gaps(before.append(wrong), "5m", "SPY") >= 1


# ------------------------------------------------------------------------------ 3. intraday senza buchi
TOKYO_OLD = [("00:00", "02:30"), ("03:30", "06:00")]       # 09:00-11:30 e 12:30-15:00 JST
TOKYO_NEW = [("00:00", "02:30"), ("03:30", "06:30")]       # chiusura alle 15:30 dal 5/11/2024
HK = [("01:30", "04:00"), ("05:00", "08:00")]              # 09:30-12:00 e 13:00-16:00 HKT
HK_HALF = [("01:30", "04:00")]


@pytest.mark.parametrize("step", ["5m", "1h"])
def test_tokyo_lunch_and_the_new_close(step):
    old = _days(["2024-10-01", "2024-10-02", "2024-10-03"], TOKYO_OLD, step)
    new = _days(["2024-12-02", "2024-12-03", "2024-12-04"], TOKYO_NEW, step)
    assert _gaps(old, step, "7203.T") == 0
    assert _gaps(new, step, "7203.T") == 0
    # il cambio d'orario: venerdì 1/11 chiusura alle 15:00, lunedì 4/11 festivo, martedì 5/11 alle 15:30
    change = _days(["2024-10-31", "2024-11-01"], TOKYO_OLD, step).append(
        _days(["2024-11-05", "2024-11-06"], TOKYO_NEW, step))
    assert _gaps(change, step, "^N225") == 0
    # dopo il 5/11/2024 una serie che si ferma alle 15:00 perde l'ultima mezz'ora di ogni giorno
    short = _days(["2024-12-02", "2024-12-03", "2024-12-04"], TOKYO_OLD, "5m")
    assert _gaps(short, "5m", "7203.T") == 2


@pytest.mark.parametrize("step", ["5m", "1h"])
def test_hong_kong_lunch_and_half_day(step):
    assert _gaps(_days(["2026-03-10", "2026-03-11"], HK, step), step, "0700.HK") == 0
    # 24/12/2026 mezza giornata, 25/12 festa, 26-27 fine settimana
    idx = _days(["2026-12-23"], HK, step).append(_days(["2026-12-24"], HK_HALF, step)).append(
        _days(["2026-12-28"], HK, step))
    assert _gaps(idx, step, "^HSI") == 0


@pytest.mark.parametrize("step", ["5m", "1h"])
def test_us_early_close_and_holiday(step):
    # 25/11/2026 intera, 26 Thanksgiving, 27 chiusura alle 13:00 ET, 30 intera (EST: UTC-5)
    idx = _days(["2026-11-25"], [("14:30", "21:00")], step).append(
        _days(["2026-11-27"], [("14:30", "18:00")], step)).append(_days(["2026-11-30"], [("14:30", "21:00")], step))
    assert _gaps(idx, step, "SPY") == 0


def test_missing_session_and_hole_in_the_session_are_gaps():
    full = _days(["2026-11-30", "2026-12-02"], [("14:30", "21:00")], "5m")     # manca martedì 1/12
    assert _gaps(full, "5m", "SPY") == 1
    day = _days(["2026-12-02"], [("14:30", "21:00")], "5m")
    hole = day[(day < pd.Timestamp("2026-12-02 15:05")) | (day >= pd.Timestamp("2026-12-02 15:35"))]
    assert len(day) - len(hole) == 6 and _gaps(hole, "5m", "SPY") == 1          # 30 minuti dentro la seduta


def test_candles_outside_the_session_are_never_gaps():
    # aste e pre-mercato: candele in più fuori seduta contano zero minuti
    idx = _days(["2026-03-10", "2026-03-11"], HK, "5m").append(pd.DatetimeIndex(["2026-03-10 08:05",
                                                                                   "2026-03-10 23:55"]))
    assert _gaps(idx.sort_values(), "5m", "0700.HK") == 0


# ------------------------------------------------------------------------------ 4. giornaliero
def _bdays(start, end, skip=()):
    return pd.DatetimeIndex([d for d in pd.bdate_range(start, end) if d.strftime("%Y-%m-%d") not in skip])


def test_daily_golden_week_and_lunar_new_year_and_thanksgiving():
    assert _gaps(_bdays("2026-04-20", "2026-05-15", {"2026-04-29", "2026-05-04", "2026-05-05", "2026-05-06"}),
                 "1d", "7203.T") == 0
    assert _gaps(_bdays("2026-02-09", "2026-02-27", {"2026-02-17", "2026-02-18", "2026-02-19"}), "1d", "^HSI") == 0
    assert _gaps(_bdays("2026-11-16", "2026-12-04", {"2026-11-26"}), "1d", "SPY") == 0


def test_daily_missing_weekday_is_a_gap_and_stricter_than_before():
    idx = _bdays("2026-11-30", "2026-12-11", {"2026-12-02"})                  # manca mercoledì 2/12
    assert _gaps(idx, "1d", "SPY") == 1
    assert validate_ohlcv(_series(idx), "1d", "stocks")["gaps"] == 0           # regola generica: non lo vedeva


def test_daily_tokyo_candles_at_15_utc_use_the_local_date():
    # yfinance mette le giornaliere di Tokyo alle 00:00 JST: dopo normalize_ohlcv sono le 15:00 UTC del giorno prima
    local = _bdays("2026-04-20", "2026-05-15", {"2026-04-29", "2026-05-04", "2026-05-05", "2026-05-06"})
    utc = local - pd.Timedelta(hours=9)
    assert _gaps(utc, "1d", "7203.T") == 0
    assert _gaps(utc.delete(3), "1d", "7203.T") == 1
    q = validate_ohlcv(_series(utc.tz_localize("UTC").tz_convert("Asia/Tokyo")), "1d", "stocks", symbol="7203.T")
    assert q["gaps"] == 0


def test_daily_years_outside_the_tables_use_the_generic_rule():
    idx = _bdays("2031-03-03", "2031-03-14", {"2031-03-05"})
    q = validate_ohlcv(_series(idx), "1d", "stocks", symbol="SPY")
    assert q["gaps"] == 0 and q["calendar"]["name"] == "XNYS" and q["calendar"]["holidays_through"] >= 2027


# ------------------------------------------------------------------------------ 5. forex
def test_fx_weekend_christmas_and_wednesday_hole():
    winter = pd.date_range("2024-01-05 18:00", "2024-01-05 21:00", freq="1h").append(
        pd.date_range("2024-01-07 22:00", "2024-01-08 02:00", freq="1h"))
    assert _gaps(winter, "1h", "EURUSD=X") == 0
    xmas = pd.date_range("2025-12-24 00:00", "2025-12-24 23:00", freq="1h").append(
        pd.date_range("2025-12-26 00:00", "2025-12-26 10:00", freq="1h"))
    assert _gaps(xmas, "1h", "EURUSD=X") == 0
    # le candele presenti nella pausa non contano
    assert _gaps(xmas.append(pd.DatetimeIndex(["2025-12-25 12:00"])).sort_values(), "1h", "EURUSD=X") == 0
    wed = pd.date_range("2026-03-11 00:00", "2026-03-11 23:00", freq="1h")
    assert _gaps(wed.delete([10, 11]), "1h", "EURUSD=X") == 1


@pytest.mark.parametrize("sunday_open", ["2026-06-14 21:00", "2026-06-14 22:00"])
def test_fx_sunday_open_at_21_or_22_utc(sunday_open):
    friday = pd.date_range("2026-06-12 10:00", "2026-06-12 20:00", freq="1h")    # chiude alle 21:00 UTC (EDT)
    sunday = pd.date_range(sunday_open, "2026-06-15 03:00", freq="1h")
    assert _gaps(friday.append(sunday), "1h", "EURUSD=X") == 0


# ------------------------------------------------------------------------------ 6. crypto e serie mock
def test_crypto_unchanged_and_mock_series_have_no_gaps():
    idx = pd.date_range("2026-03-01", periods=48, freq="1h")
    assert _gaps(idx.delete(10), "1h", "BTC-USD") == 1
    q = validate_ohlcv(_series(idx), "1h", "crypto", symbol="BTC-USD")
    assert q["calendar"] == {"name": "24/7", "label": "Crypto 24/7", "holidays_through": None}
    # mock delle azioni: 24/7 intraday e giorni feriali (anche festivi) in giornaliero
    for interval in ("5m", "1h", "1d"):
        data = generate_mock_ohlcv("SPY", "60d" if interval != "1d" else "2y", interval)
        assert validate_ohlcv(data, interval, "stocks", symbol="SPY")["gaps"] == 0, interval
    data = generate_mock_ohlcv("7203.T", "2y", "1d")
    assert validate_ohlcv(data, "1d", "stocks", symbol="7203.T")["gaps"] == 0


def test_calendar_key_and_generic_rule():
    idx = pd.date_range("2026-03-02", periods=10, freq="1h")
    assert validate_ohlcv(_series(idx), "1h", "stocks")["calendar"] == {
        "name": None, "label": "regola generica", "holidays_through": None}
    assert validate_ohlcv(_series(idx), "1h", "stocks", symbol="ENI.MI")["calendar"]["name"] is None
    assert validate_ohlcv(_series(idx), "1h", "stocks", symbol="SPY")["calendar"] == {
        "name": "XNYS", "label": "NYSE/Nasdaq", "holidays_through": 2027}
    weekly = pd.date_range("2026-01-05", periods=10, freq="7D")
    assert validate_ohlcv(_series(weekly), "1wk", "stocks", symbol="SPY")["calendar"]["name"] is None


# ------------------------------------------------------------------------------ 7. recent_gaps
def test_recent_gaps_crypto_window():
    idx = pd.date_range("2026-03-01", periods=24 * 12, freq="5min")
    last = idx[-1]
    near = idx[(idx < last - pd.Timedelta(minutes=45)) | (idx >= last - pd.Timedelta(minutes=30))]
    r = recent_gaps(_series(near), "5m", "crypto", symbol="BTC-USD")
    assert r["gaps"] == 1 and r["window_minutes"] == 60
    assert r["since"] == (last - pd.Timedelta(minutes=60)).isoformat()
    assert r["last"] == {"from": (last - pd.Timedelta(minutes=50)).isoformat(),
                         "to": (last - pd.Timedelta(minutes=30)).isoformat()}
    far = idx[(idx < last - pd.Timedelta(minutes=140)) | (idx >= last - pd.Timedelta(minutes=120))]
    r = recent_gaps(_series(far), "5m", "crypto", symbol="BTC-USD")
    assert r["gaps"] == 0 and r["last"] is None
    assert validate_ohlcv(_series(far), "5m", "crypto", symbol="BTC-USD")["gaps"] == 1


def test_recent_gaps_us_open_after_the_night():
    day1 = _days(["2026-03-10"], [("13:30", "20:00")], "5m")                       # EDT
    open2 = pd.DatetimeIndex(["2026-03-11 13:30", "2026-03-11 13:35"])
    r = recent_gaps(_series(day1.append(open2)), "5m", "stocks", symbol="SPY")
    # alle 09:35 di New York la finestra prende gli ultimi 55 minuti del giorno prima; la notte non è un buco
    assert r["gaps"] == 0 and r["since"] == "2026-03-10T19:05:00"
    holed = day1[(day1 < pd.Timestamp("2026-03-10 19:20")) | (day1 >= pd.Timestamp("2026-03-10 19:40"))]
    r = recent_gaps(_series(holed.append(open2)), "5m", "stocks", symbol="SPY")
    assert r["gaps"] == 1 and r["last"]["to"] == "2026-03-10T19:40:00"


def test_recent_gaps_daily_is_the_last_pair():
    idx = _bdays("2026-11-02", "2026-11-20")
    assert recent_gaps(_series(idx.delete(len(idx) - 2)), "1d", "stocks", symbol="SPY")["gaps"] == 1
    r = recent_gaps(_series(idx.delete(3)), "1d", "stocks", symbol="SPY")
    assert r["gaps"] == 0 and r["since"] == idx[-2].isoformat()


def test_recent_gaps_short_or_unchecked():
    one = _series(pd.DatetimeIndex(["2026-03-02 10:00"]))
    assert recent_gaps(one, "1h", "crypto") == {"window_minutes": 60, "since": None, "gaps": 0, "last": None}
    monthly = _series(pd.date_range("2026-01-01", periods=5, freq="MS"))
    assert recent_gaps(monthly, "1mo", "stocks", symbol="SPY")["gaps"] is None


def test_no_lookahead_in_gaps_and_recent_gaps():
    """L'esito calcolato alla candela k dipende solo dalle candele fino a k: aggiungerne dopo non lo cambia."""
    days = ["2026-10-29", "2026-10-30", "2026-11-02", "2026-11-03", "2026-11-05", "2026-11-06", "2026-11-25",
            "2026-11-27", "2026-11-30"]
    spans = {"2026-10-29": [("13:30", "20:00")], "2026-10-30": [("13:30", "20:00")],
             "2026-11-27": [("14:30", "18:00")]}
    idx = _days(days, lambda d: spans.get(d, [("14:30", "21:00")]), "5m")
    idx = idx.delete([40, 41, 42, 300, 301])
    data = _series(idx)
    full = gap_positions(data, "5m", "stocks", symbol="SPY")
    assert len(full) >= 3
    other_future = _series(idx[:200].append(pd.date_range("2026-12-01 14:30", periods=50, freq="5min")))
    for k in (2, 41, 120, 200, 300, 320, len(idx)):
        assert list(gap_positions(data.iloc[:k], "5m", "stocks", symbol="SPY")) == [p for p in full if p < k], k
        if k <= 200:
            assert recent_gaps(data.iloc[:k], "5m", "stocks", symbol="SPY") == recent_gaps(
                other_future.iloc[:k], "5m", "stocks", symbol="SPY")


# ------------------------------------------------------------------------------ 8. tabelle
@pytest.mark.parametrize("exch", ["XNYS", "XTKS", "XHKG"])
def test_tables_are_clean(exch):
    first, through = mc.HOLIDAYS_FROM[exch], mc.HOLIDAYS_THROUGH[exch]
    assert through >= 2027 and first <= 2024
    assert sorted(mc.HOLIDAYS[exch]) == list(range(first, through + 1))
    for year, days in mc.HOLIDAYS[exch].items():
        parsed = [dt.date.fromisoformat(d) for d in days]
        assert parsed == sorted(set(parsed)), (exch, year)
        assert all(d.year == year and d.weekday() < 5 for d in parsed), (exch, year)
    half = [dt.date.fromisoformat(d) for d in mc.HALF_DAYS[exch]]
    assert half == sorted(set(half)) and all(d.weekday() < 5 and first <= d.year <= through for d in half)
    every = {d for days in mc.HOLIDAYS[exch].values() for d in days}
    assert not every & set(mc.HALF_DAYS[exch])
    assert mc.calendar_info(exch) == {"name": exch, "label": mc.CALENDAR_LABELS[exch], "holidays_through": through}


def test_tables_match_the_official_pages_spot_checks():
    assert "2025-01-09" in mc.HOLIDAYS["XNYS"][2025]                         # giornata di lutto per Jimmy Carter
    assert "2026-07-03" in mc.HOLIDAYS["XNYS"][2026] and "2027-12-24" in mc.HOLIDAYS["XNYS"][2027]
    assert "2026-11-27" in mc.HALF_DAYS["XNYS"] and "2027-11-26" in mc.HALF_DAYS["XNYS"]
    assert {"2026-01-02", "2026-12-31", "2026-09-22"} <= set(mc.HOLIDAYS["XTKS"][2026])
    assert "2024-04-30" not in mc.HOLIDAYS["XTKS"][2024]                     # giorno di borsa aperto
    assert {"2026-02-17", "2026-02-18", "2026-02-19"} <= set(mc.HOLIDAYS["XHKG"][2026])
    assert {"2027-02-05", "2027-12-24", "2027-12-31"} <= set(mc.HALF_DAYS["XHKG"])
    assert mc.HALF_DAYS["XTKS"] == ()


def test_module_imports_only_pure_packages():
    tree = ast.parse(Path(mc.__file__).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names.add(node.module.split(".")[0])
    assert names <= {"__future__", "numpy", "pandas", "re", "dataclasses", "datetime"}, names


# ------------------------------------------------------------------------------ correzioni dopo QA e revisione
TOKYO_CONT = [("00:00", "02:30"), ("03:30", "06:25")]       # dal 5/11/2024: continua fino alle 15:25 JST


@pytest.mark.parametrize("with_1525", [True, False])
@pytest.mark.parametrize("with_auction", [True, False])
def test_tokyo_continuous_session_ends_at_1525_and_the_auction_counts_zero(with_1525, with_auction):
    """Dal 5/11/2024 la seduta continua finisce alle 15:25; la candela dell'asta delle 15:30 non è buco né assenza."""
    idx = pd.DatetimeIndex([])
    for d in ("2024-12-02", "2024-12-03", "2024-12-04"):
        idx = idx.append(_spans(d, TOKYO_CONT, "5m"))
        extra = ([f"{d} 06:25"] if with_1525 else []) + ([f"{d} 06:30"] if with_auction else [])
        idx = idx.append(pd.DatetimeIndex(extra))
    assert _gaps(idx.sort_values(), "5m", "7203.T") == 0
    r = recent_gaps(_series(idx.sort_values()), "5m", "stocks", symbol="7203.T")
    assert r["gaps"] == 0


def test_after_the_tables_lunch_and_unknown_holidays_are_never_gaps():
    """Oltre holidays_through: sedute feriali con la pausa pranzo, buchi solo dentro lo stesso giorno di borsa."""
    tokyo = _days(["2031-03-04", "2031-03-05"], TOKYO_CONT, "5m")
    assert _gaps(tokyo, "5m", "7203.T") == 0
    hk = _days(["2031-03-04", "2031-03-05"], HK, "1h")
    assert _gaps(hk, "1h", "0700.HK") == 0
    # un giorno feriale mancante (festività che le tabelle non conoscono): non è un buco, né recente
    us = _days(["2031-03-04", "2031-03-06"], [("14:30", "21:00")], "5m")
    assert _gaps(us, "5m", "SPY") == 0
    opening = _days(["2031-03-04"], [("14:30", "21:00")], "5m").append(
        pd.DatetimeIndex(["2031-03-06 14:30", "2031-03-06 14:35"]))
    assert recent_gaps(_series(opening), "5m", "stocks", symbol="SPY")["gaps"] == 0
    # mezza giornata sconosciuta: il pomeriggio mancante non è un buco
    half = _days(["2031-11-28"], [("14:30", "18:00")], "5m").append(_days(["2031-12-01"], [("14:30", "21:00")], "5m"))
    assert _gaps(half, "5m", "SPY") == 0
    # un buco dentro la seduta resta un buco
    day = _days(["2031-03-04"], [("14:30", "21:00")], "5m")
    assert _gaps(day.delete(slice(20, 26)), "5m", "SPY") == 1
    # a cavallo della fine delle tabelle (31/12/2027 → 3/1/2028): nessun buco fra i due giorni
    edge = _days(["2027-12-31"], [("14:30", "21:00")], "5m").append(_days(["2028-01-04"], [("14:30", "21:00")], "5m"))
    assert _gaps(edge, "5m", "SPY") == 0


def test_reminder_update_the_holiday_tables():
    today = dt.datetime.now(dt.timezone.utc).date()
    assert today < dt.date(2027, 10, 1), (
        "Aggiorna HOLIDAYS e HALF_DAYS in utils/market_calendar.py per il 2028 (fonti NYSE, JPX/Cabinet Office, HKEX "
        "nel docstring del modulo), poi sposta la data di questo promemoria di un anno.")
    assert all(through >= today.year for through in mc.HOLIDAYS_THROUGH.values())


def test_fx_friday_close_tolerance_in_winter():
    # d'inverno il venerdì chiude alle 22:00 UTC; serie che si ferma alle 21:00 UTC (ultima candela delle 20:00)
    friday = pd.date_range("2024-01-05 10:00", "2024-01-05 20:00", freq="1h")
    sunday = pd.date_range("2024-01-07 22:00", "2024-01-08 03:00", freq="1h")
    assert _gaps(friday.append(sunday), "1h", "EURUSD=X") == 0
    # ma un buco di due ore prima delle 21:00 resta un buco
    assert _gaps(friday.delete([7, 8]).append(sunday), "1h", "EURUSD=X") == 1


@pytest.mark.parametrize("step,freq", [("5m", "5min"), ("15m", "15min"), ("1h", "1h")])
@pytest.mark.parametrize("eve,resume", [("2025-12-24", "2025-12-26"), ("2025-12-31", "2026-01-02")])
@pytest.mark.parametrize("late", [False, True])
def test_fx_christmas_and_new_year_eve_pause_starts_at_17_new_york(step, freq, eve, resume, late):
    # la vigilia si chiude alle 17:00 di New York (22:00 UTC d'inverno); si riprende il 26/12 o il 2/1 a mezzanotte
    # UTC, o una candela dopo
    before = pd.date_range(f"{eve} 10:00", f"{eve} 22:00", freq=freq, inclusive="left")
    start = pd.Timestamp(f"{resume} 00:00") + (pd.Timedelta(freq) if late else pd.Timedelta(0))
    after = pd.date_range(start, periods=12, freq=freq)
    assert _gaps(before.append(after), step, "EURUSD=X") == 0


@pytest.mark.parametrize("symbol", ["GC=F", "ES=F", "CL=F"])
def test_futures_use_the_generic_rule(symbol):
    assert mc.exchange_for(symbol) is None
    # futures quasi 24 ore: un buco di 3 ore nella notte di New York conta, come prima del giro 7
    idx = pd.date_range("2026-03-10 00:00", "2026-03-10 23:00", freq="1h").delete([3, 4, 5])
    q = validate_ohlcv(_series(idx), "1h", "stocks", symbol=symbol)
    assert q["gaps"] == 1 and q["calendar"]["name"] is None
    assert q == validate_ohlcv(_series(idx), "1h", "stocks")


def test_share_classes_with_a_dash_are_nyse():
    assert mc.exchange_for("BRK-B") == "XNYS" and mc.exchange_for("BF-B") == "XNYS"


# ------------------------------------------------------------------ giornata di mercato (voce 86)
def test_session_day_crypto_uses_the_utc_date():
    ex = mc.exchange_for("BTC-USD")
    assert ex == "24/7"
    assert mc.session_day("2024-01-02T23:00:00", ex) == "2024-01-02"
    assert mc.session_day("2024-01-03T00:00:00", ex) == "2024-01-03"      # mezzanotte UTC: giorno nuovo


def test_session_day_new_york_session_spans_the_utc_midnight():
    ex = mc.exchange_for("SPY")
    assert ex == "XNYS"
    # Inverno (UTC-5): la candela delle 15:00 di New York è a 20:00 UTC, quella delle 20:00 a 01:00 UTC dopo.
    assert mc.session_day("2024-01-02T20:00:00", ex) == mc.session_day("2024-01-03T01:00:00", ex) == "2024-01-02"
    assert mc.session_day("2024-01-03T14:30:00", ex) == "2024-01-03"
    # Estate (UTC-4): la mezzanotte di New York è alle 04:00 UTC.
    assert mc.session_day("2024-07-02T03:30:00", ex) == "2024-07-01"
    assert mc.session_day("2024-07-02T04:00:00", ex) == "2024-07-02"


def test_session_day_tokyo_hong_kong_and_daily_candles():
    assert mc.session_day("2024-01-02T23:30:00", "XTKS") == "2024-01-03"   # 08:30 a Tokyo
    assert mc.session_day("2024-01-02T15:59:00", "XHKG") == "2024-01-02"
    assert mc.session_day("2024-01-02T16:00:00", "XHKG") == "2024-01-03"
    # Candele giornaliere alle 00:00: la data resta, per ogni borsa.
    for ex in ("XNYS", "XTKS", "XHKG", "FX", "24/7", None):
        assert mc.session_day("2024-01-02T00:00:00", ex) == "2024-01-02"


def test_session_day_without_calendar_and_forex_use_the_utc_date():
    # Decisione di Lorenzo (voce 86): senza calendario (.MI, =F) e per il forex vale la data UTC.
    for symbol in ("ENI.MI", "GC=F", "EURUSD=X"):
        ex = mc.exchange_for(symbol)
        assert ex in (None, "FX")
        assert mc.session_day("2024-01-02T22:00:00", ex) == "2024-01-02"
        assert mc.session_day("2024-01-02T23:59:59", ex) == "2024-01-02"
        assert mc.session_day("2024-01-03T00:30:00", ex) == "2024-01-03"


def test_session_day_accepts_timestamps_and_rejects_garbage():
    assert mc.session_day(pd.Timestamp("2024-01-02 20:00"), "XNYS") == "2024-01-02"
    with pytest.raises(ValueError):
        mc.session_day("non una data", "XNYS")
