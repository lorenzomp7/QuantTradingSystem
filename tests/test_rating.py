"""
Consenso tecnico (voce 42 del Piano, contratto I20): `strategy/rating.py` (21 votanti, etichette,
pivot, candele chiuse), `web/rating.py` (parametri e risposta) e GET /api/rating uguale al sito
statico (`web/static_api.rating`). Solo dati costruiti o mock: nessuna chiamata di rete.
"""

from __future__ import annotations

import json
import math
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from strategy import indicators as ind
from strategy import rating
from strategy.rating import (
    LABELS,
    MIN_VOTES,
    TIMEFRAME_PERIODS,
    TIMEFRAMES,
    VOTERS,
    last_closed,
    pivots,
    rating_votes,
    summarize,
    technical_rating,
)
from utils.data_fetcher import generate_mock_ohlcv
from web import static_api
from web.rating import (
    STATIC_INTRADAY_REASON,
    SYMBOL_ERROR,
    TIMEFRAMES_ERROR,
    parse_rating_query,
    rating_response,
)

NAMES = [name for name, _ in VOTERS]
FREQ = {"15m": "15min", "1h": "h", "1d": "D"}
FAR = pd.Timestamp("2035-01-01")
TREND_VOTERS = ["sma10", "sma20", "sma50", "sma100", "sma200", "ema10", "ema20", "ema50", "ema100", "ema200",
                "adx14", "psar", "ichimoku9_26_52_26", "atr_stop14_3"]


def _frame(close, interval="1d", spread=0.5, volume=1000.0, start="2026-01-01"):
    close = np.asarray(close, dtype=float)
    idx = pd.date_range(start, periods=len(close), freq=FREQ[interval], name="date")
    return pd.DataFrame({"open": close, "high": close + spread, "low": close - spread, "close": close,
                         "volume": np.full(len(close), float(volume))}, index=idx)


def _vote(entry, name):
    return next(v["vote"] for v in entry["votes"] if v["name"] == name)


# ------------------------------------------------------------- 1. Trend lineare
@pytest.mark.parametrize("up", [True, False])
def test_linear_trend_is_strong_on_every_timeframe(up):
    t = np.arange(300, dtype=float)
    close = 100 + t if up else 400 - t
    frames = {tf: (_frame(close, tf), "mock", TIMEFRAME_PERIODS[tf], FAR) for tf in TIMEFRAMES}
    out = rating_response("spy", frames, FAR)
    assert out["symbol"] == "SPY" and list(out["timeframes"]) == list(TIMEFRAMES)
    sign = 1 if up else -1
    for tf in TIMEFRAMES:
        entry = out["timeframes"][tf]
        assert entry["available"] is True and entry["interval"] == tf and entry["period"] == TIMEFRAME_PERIODS[tf]
        assert entry["label"] == ("strong_buy" if up else "strong_sell")
        assert entry["label_text"] == ("acquisto forte" if up else "vendita forte")
        for name in TREND_VOTERS:
            assert _vote(entry, name) == sign, (tf, name)
        against = entry["sell"] if up else entry["buy"]
        towards = entry["buy"] if up else entry["sell"]
        assert against == 0 and towards >= 14 and entry["total"] == 21 and entry["missing"] == 0
        assert sign * entry["score"] > 0.5
        assert entry["data_source"] == "mock" and entry["data_warning"] is True
        assert entry["bar"] == frames[tf][0].index[-1].isoformat() and entry["close"] == float(close[-1])
        assert [v["name"] for v in entry["votes"]] == NAMES
    assert out["pivots"] is not None and out["pivots"]["based_on"] == frames["1d"][0].index[-1].date().isoformat()


# ------------------------------------------------------------- 2. Serie piatta
@pytest.mark.parametrize("price", [100.0, 1.1])
def test_flat_series_is_neutral_and_zero_volume_drops_mfi(price):
    data = _frame(np.full(300, price), spread=0.0)
    out = technical_rating(data)
    assert out["label"] == "neutral" and out["label_text"] == "neutro" and out["score"] == 0.0
    assert [v["vote"] for v in out["votes"]] == [0] * 21 and out["total"] == 21 and out["neutral"] == 21
    still = technical_rating(data.assign(volume=0.0))
    assert still["total"] == 20 and still["missing"] == 1 and _vote(still, "mfi14") is None
    assert still["label"] == "neutral"


# ------------------------------------------------------------- 3. Soglie
def _row(buy=0, sell=0, nan=0):
    votes = [1.0] * buy + [-1.0] * sell + [math.nan] * nan
    votes += [0.0] * (21 - len(votes))
    return pd.Series(votes, index=NAMES)


@pytest.mark.parametrize("buy,sell,nan,label", [
    (2, 0, 0, "neutral"), (3, 0, 0, "buy"), (11, 0, 0, "strong_buy"), (2, 0, 1, "neutral"),
    (5, 0, 11, "buy"), (0, 5, 11, "sell"), (0, 6, 11, "strong_sell"), (0, 3, 0, "sell"), (0, 11, 0, "strong_sell"),
])
def test_thresholds_use_integers(buy, sell, nan, label):
    out = summarize(_row(buy, sell, nan))
    n = 21 - nan
    assert out["label"] == label and out["label_text"] == LABELS[label]
    assert (out["buy"], out["sell"], out["neutral"], out["total"], out["missing"]) == (buy, sell, n - buy - sell, n, nan)
    assert out["score"] == round((buy - sell) / n, 6)
    assert set(out["groups"]) == {"moving_averages", "oscillators"}
    for g in out["groups"].values():
        assert set(g) == {"label", "label_text", "score", "buy", "sell", "neutral", "total", "missing"}
    assert sum(g["total"] for g in out["groups"].values()) == n
    assert [v["name"] for v in out["votes"]] == NAMES
    assert [v["group"] for v in out["votes"]] == [g for _, g in VOTERS]


def test_too_few_votes_is_insufficient():
    out = summarize(_row(buy=7, nan=14))
    assert out["total"] == 7 < MIN_VOTES and out["label"] is None and out["score"] is None
    assert out["label_text"] == "dati insufficienti"
    assert out["reason"] == "dati insufficienti: 7 indicatori calcolabili su 21, ne servono almeno 8"
    one = summarize(_row(buy=1, nan=20))
    assert one["reason"] == "dati insufficienti: 1 indicatore calcolabile su 21, ne servono almeno 8"
    assert summarize(_row(nan=21))["reason"] == "dati insufficienti: 0 indicatori calcolabili su 21, ne servono almeno 8"
    ok = summarize(_row(buy=8, nan=13))
    assert ok["label"] == "strong_buy" and "reason" not in ok


def test_nan_votes_are_excluded_and_reported_as_null():
    out = summarize(_row(buy=4, sell=1, nan=6))
    assert out["total"] == 15 and out["missing"] == 6
    assert [v["vote"] for v in out["votes"]][:11] == [1, 1, 1, 1, -1, None, None, None, None, None, None]


# ------------------------------------------------------------- 4. Regole a mano
def test_rsi_below_30_and_rising_votes_buy():
    close = np.r_[np.linspace(200, 100, 40), 100.5]
    data = _frame(close)
    r = ind.rsi(data["close"])
    assert r.iloc[-1] < 30 and r.iloc[-1] > r.iloc[-2]
    votes = rating_votes(data)
    assert votes["rsi14"].iloc[-1] == 1 and votes["rsi14"].iloc[-2] == 0          # sotto 30 ma in discesa
    mirror = rating_votes(_frame(np.r_[np.linspace(100, 200, 40), 199.5]))
    assert mirror["rsi14"].iloc[-1] == -1


def test_stochastic_k_over_d_below_20_votes_buy():
    close = np.r_[np.linspace(200, 100, 40), 100.2, 100.6]
    data = _frame(close)
    k = ind.stochastic_k(data["high"], data["low"], data["close"])
    d = k.rolling(3, min_periods=3).mean()
    assert k.iloc[-1] < 20 and d.iloc[-1] < 20 and k.iloc[-1] > d.iloc[-1]
    assert rating_votes(data)["stoch14_3_3"].iloc[-1] == 1


def test_adx_exactly_20_is_neutral(monkeypatch):
    data = _frame(np.linspace(100, 130, 60))

    def fake_adx(high, low, close, window=14):
        return pd.DataFrame({"plus_di": 30.0, "minus_di": 10.0, "adx": 20.0}, index=high.index)

    monkeypatch.setattr(rating, "adx", fake_adx)
    assert rating_votes(data)["adx14"].iloc[-1] == 0

    def stronger(high, low, close, window=14):
        return pd.DataFrame({"plus_di": 10.0, "minus_di": 30.0, "adx": 20.5}, index=high.index)

    monkeypatch.setattr(rating, "adx", stronger)
    assert rating_votes(data)["adx14"].iloc[-1] == -1


def test_bollinger_outside_the_bands():
    flat = np.full(40, 100.0) + np.tile([0.5, -0.5], 20)
    below = rating_votes(_frame(np.r_[flat, 90.0]))
    above = rating_votes(_frame(np.r_[flat, 110.0]))
    inside = rating_votes(_frame(np.r_[flat, 100.0]))
    assert below["bollinger20_2"].iloc[-1] == 1 and above["bollinger20_2"].iloc[-1] == -1
    assert inside["bollinger20_2"].iloc[-1] == 0


def test_psar_long_with_close_on_the_sar_is_neutral():
    data = _frame(np.full(60, 100.0), spread=0.0)
    ps = ind.parabolic_sar(data["high"], data["low"])
    assert ps["trend"].iloc[-1] == 1 and ps["sar"].iloc[-1] == data["close"].iloc[-1]
    assert rating_votes(data)["psar"].iloc[-1] == 0


def test_missing_columns_raise_a_clear_error():
    data = _frame(np.arange(50.0) + 100).drop(columns=["high"])
    with pytest.raises(ValueError, match="richiede le colonne 'high', 'low' e 'close'"):
        rating_votes(data)
    votes = rating_votes(_frame(np.arange(50.0) + 100).drop(columns=["volume"]))
    assert votes["mfi14"].isna().all()


# ------------------------------------------------------------- 5. Niente look-ahead
def _as_votes(row):
    return [None if pd.isna(v) else int(v) for v in row]


@pytest.mark.parametrize("symbol,period,interval,step", [("SPY", "2y", "1d", 7), ("BTC-USD", "5d", "5m", 29)])
def test_votes_use_only_past_bars(symbol, period, interval, step):
    data = generate_mock_ohlcv(symbol, period, interval)
    full = rating_votes(data)
    assert list(full.columns) == NAMES and full.index.equals(data.index)
    ts = list(range(0, 221)) + list(range(221, len(data), step))
    for t in ts:
        got = [v["vote"] for v in technical_rating(data.iloc[: t + 1])["votes"]]
        assert got == _as_votes(full.iloc[t]), t
    for t in (60, 230, len(data) // 2):
        for junk in (np.nan, 1e9):
            spoiled = data.copy()
            spoiled.iloc[t + 1:] = junk
            again = rating_votes(spoiled).iloc[: t + 1]
            pd.testing.assert_frame_equal(again, full.iloc[: t + 1])


def test_technical_rating_reports_bar_and_close_of_the_last_row():
    data = generate_mock_ohlcv("SPY", "2y", "1d")
    out = technical_rating(data)
    assert out["bar"] == data.index[-1].isoformat() and out["close"] == float(data["close"].iloc[-1])
    with pytest.raises(ValueError, match="nessuna candela chiusa"):
        technical_rating(data.iloc[:0])


# ------------------------------------------------------------- 6. Pivot
def test_pivots_by_hand_from_the_last_closed_daily_bar():
    idx = pd.date_range("2026-12-07", periods=3, freq="D", name="date")
    daily = pd.DataFrame({"open": [100.0, 104.0, 1e9], "high": [108.0, 110.0, 1e9], "low": [95.0, 100.0, 1.0],
                          "close": [104.0, 105.0, 5e8], "volume": [1.0, 1.0, 1.0]}, index=idx)
    now = idx[-1] + pd.Timedelta(hours=15)                       # l'ultima candela è in formazione
    closed = last_closed(daily, "1d", now)
    assert len(closed) == 2
    p = pivots(closed)
    assert p["based_on"] == "2026-12-08" and (p["high"], p["low"], p["close"]) == (110.0, 100.0, 105.0)
    classic = {"P": 105, "R1": 110, "S1": 100, "R2": 115, "S2": 95, "R3": 120, "S3": 90}
    fib = {"P": 105, "R1": 108.82, "R2": 111.18, "R3": 115, "S1": 101.18, "S2": 98.82, "S3": 95}
    assert set(p["classic"]) == set(classic) and set(p["fibonacci"]) == set(fib)
    for k, v in classic.items():
        assert abs(p["classic"][k] - v) <= 1e-12, k
    for k, v in fib.items():
        assert abs(p["fibonacci"][k] - v) <= 1e-12, k
    assert pivots(daily.iloc[:0]) is None
    nan = daily.iloc[:2].copy()
    nan.iloc[-1, nan.columns.get_loc("low")] = np.nan
    assert pivots(nan) is None


def test_response_pivots_ignore_the_daily_bar_in_formation():
    data = generate_mock_ohlcv("SPY", "2y", "1d")
    now = data.index[-1] + pd.Timedelta(hours=12)
    spoiled = data.copy()
    spoiled.iloc[-1] = [1e9, 1e9, 1.0, 5e8, 1.0]
    a = rating_response("SPY", {"1d": (data, "mock", "2y", now)}, now)
    b = rating_response("SPY", {"1d": (spoiled, "mock", "2y", now)}, now)
    assert a == b and a["pivots"]["based_on"] == data.index[-2].date().isoformat()
    assert a["timeframes"]["1d"]["bar"] == data.index[-2].isoformat()


# ------------------------------------------------------------- 7. Candele chiuse come il bot
@pytest.mark.parametrize("interval", TIMEFRAMES)
@pytest.mark.parametrize("shift", [-1, 1])
def test_last_closed_matches_the_engine_rule(interval, shift):
    from config import Settings
    from core.engine import TradingEngine, _close_margin, candle_duration
    from execution.broker import PaperBroker
    from utils.data_fetcher import DataInfo

    data = _frame(np.arange(40.0) + 100, interval)
    boundary = data.index[-1] + candle_duration(interval) + _close_margin(interval)
    now = boundary + pd.Timedelta(seconds=shift)
    cfg = replace(Settings(), data_source="mock", data_interval=interval)
    eng = TradingEngine(cfg, fetcher=object(), broker=PaperBroker(), clock=lambda: now)
    info = DataInfo(symbol="X", interval=interval, requested_source="mock", source="mock", rows=len(data),
                    last_bar=data.index[-1].isoformat(), fetched_at=(now - pd.Timestamp(0)).total_seconds())
    expected, _ = eng._closed_bars(data, info)
    got = last_closed(data, interval, now)
    assert got.index.equals(expected.index)
    assert len(got) == (len(data) if shift > 0 else len(data) - 1)


# ------------------------------------------------------------- 8. Parametri
def test_parse_rating_query_texts_order_and_duplicates():
    assert parse_rating_query(None, None, "BTC-USD") == ("BTC-USD", list(TIMEFRAMES))
    assert parse_rating_query("  spy ", "", "X") == ("spy", list(TIMEFRAMES))
    assert parse_rating_query("SPY", " 1d , 15m,1d", "X") == ("SPY", ["15m", "1d"])
    assert parse_rating_query("SPY", "1h", "X") == ("SPY", ["1h"])
    for bad in ("", "   ", "A" * 21, " " + "A" * 20):
        with pytest.raises(ValueError) as e:
            parse_rating_query(bad, None, "X")
        assert str(e.value) == SYMBOL_ERROR == "Il simbolo deve avere da 1 a 20 caratteri."
    for bad in ("2h", "1d,,1h", "1D", "1d;1h", ","):
        with pytest.raises(ValueError) as e:
            parse_rating_query("SPY", bad, "X")
        assert str(e.value) == TIMEFRAMES_ERROR.format(raw=bad)
        assert str(e.value).startswith("timeframes deve contenere solo 15m, 1h e 1d separati da virgola, ricevuto ")


def test_unavailable_timeframes_keep_their_reason():
    data = generate_mock_ohlcv("SPY", "2y", "1d")
    later = data.index[-1] + pd.Timedelta(days=2)
    out = rating_response("SPY", {"15m": "dati non disponibili: OSError: rete", "1d": (data, "yahoo", "2y", later)},
                          later)
    assert out["timeframes"]["15m"] == {"available": False, "interval": "15m",
                                        "reason": "dati non disponibili: OSError: rete"}
    assert out["timeframes"]["1d"]["data_warning"] is False and out["pivots"] is not None
    only = rating_response("SPY", {"15m": (generate_mock_ohlcv("SPY", "1mo", "15m"), "mock", "1mo", FAR)}, FAR)
    assert only["pivots"] is None and list(only["timeframes"]) == ["15m"]
    empty = rating_response("SPY", {"1d": (data.iloc[:1], "yahoo", "2y", FAR)}, data.index[0])
    assert empty["timeframes"]["1d"] == {"available": False, "interval": "1d",
                                         "reason": "dati insufficienti: nessuna candela chiusa"}
    assert empty["pivots"] is None
    json.dumps(out, allow_nan=False)


# ------------------------------------------------------------- 9. API e sito statico
def _api(client, params):
    return client.get("/api/rating", params=params)


def test_api_and_static_give_the_same_rating(monkeypatch):
    import main
    import utils.data_fetcher as df_mod

    # Serie mock e ora del download fisse: il sito statico riceve lo stesso fetched_at dell'API.
    fetched = pd.Timestamp("2026-12-09 13:37:11")
    now = fetched + pd.Timedelta(minutes=3)
    monkeypatch.setattr(df_mod, "utc_now", lambda: fetched)
    monkeypatch.setattr(main.engine, "clock", lambda: now)
    main.engine.rating_fetcher.clear_cache()
    with TestClient(main.app) as client:
        api = _api(client, {"symbol": "SPY", "timeframes": "1d"})
        default = _api(client, {"symbol": "spy"})
        bad = _api(client, {"timeframes": "2h"})
        long_symbol = _api(client, {"symbol": "A" * 21})
        bot = _api(client, {"timeframes": "1d"})
    assert api.status_code == 200
    mine = json.loads(json.dumps(static_api.rating({"symbol": "SPY", "timeframes": "1d"}, None, now=now,
                                                   fetched_at=fetched.isoformat() + "+00:00"), allow_nan=False))
    assert mine == api.json()
    assert mine["evaluated_at"] == now.isoformat() and mine["pivots"] is not None
    # Predefinito: tutti i timeframe; nel sito senza server 15m e 1h non ci sono.
    body, static = default.json(), static_api.rating({"symbol": "spy"}, None, now=now, fetched_at=fetched)
    assert list(body["timeframes"]) == list(TIMEFRAMES) and body["timeframes"]["15m"]["available"] is True
    assert body["timeframes"]["1d"] == static["timeframes"]["1d"] and body["pivots"] == static["pivots"]
    for tf in ("15m", "1h"):
        assert static["timeframes"][tf] == {"available": False, "interval": tf, "reason": STATIC_INTRADAY_REASON}
    # 422 con lo stesso testo del ValueError del sito statico.
    for resp, params in ((bad, {"timeframes": "2h"}), (long_symbol, {"symbol": "A" * 21})):
        with pytest.raises(ValueError) as e:
            static_api.rating(params, None, now=now)
        assert resp.status_code == 422 and resp.json()["detail"] == str(e.value)
    assert bot.json()["symbol"] == main.settings.symbol.strip().upper()


def test_static_rating_uses_the_snapshot_for_the_daily_bars():
    d = generate_mock_ohlcv("QQQ", "5y", "1d").round(6)
    d.index.name = "date"
    # Senza l'ora dello snapshot l'ultima candela resta aperta, come nel bot.
    out = static_api.rating({"symbol": "SPY", "timeframes": "1d"}, d.to_csv(), now=FAR)
    day = out["timeframes"]["1d"]
    assert day["data_source"] == "snapshot" and day["data_warning"] is False and day["period"] == "2y"
    assert day["bar"] == d.index[-2].isoformat()
    assert out["pivots"]["based_on"] == d.index[-2].date().isoformat()
    # Snapshot scritto dopo la fine dell'ultima candela (updated_at di data/index.json, con fuso): chiusa.
    after = (d.index[-1] + pd.Timedelta(days=1, minutes=5)).isoformat() + "+00:00"
    day = static_api.rating({"symbol": "SPY", "timeframes": "1d"}, d.to_csv(), now=FAR, fetched_at=after)
    assert day["timeframes"]["1d"]["bar"] == d.index[-1].isoformat()
    # Scritto mentre l'ultima candela si formava: aperta anche se ora è passata.
    during = (d.index[-1] + pd.Timedelta(hours=20)).tz_localize("Europe/Rome").isoformat()
    day = static_api.rating({"symbol": "SPY", "timeframes": "1d"}, d.to_csv(), now=FAR, fetched_at=during)
    assert day["timeframes"]["1d"]["bar"] == d.index[-2].isoformat()
    assert static_api.RATING_DAILY_PERIOD == TIMEFRAME_PERIODS["1d"]


def test_api_download_error_is_unavailable_not_an_error(monkeypatch, caplog):
    import main

    class Broken:
        def get_ohlcv_with_info(self, symbol, period, interval):
            raise OSError("x" * 500)

    monkeypatch.setattr(main.engine, "_rating_fetcher", Broken())
    monkeypatch.setattr(main, "_rating_errors", set())
    with TestClient(main.app) as client:
        r = _api(client, {"symbol": "SPY", "timeframes": "1h,1d"})
    assert r.status_code == 200
    for tf in ("1h", "1d"):
        entry = r.json()["timeframes"][tf]
        assert entry["available"] is False and entry["reason"] == "dati non disponibili: OSError: " + "x" * 200
    assert r.json()["pivots"] is None
    assert any("OSError" in rec.getMessage() and rec.levelname == "WARNING" for rec in caplog.records)


def test_api_rating_uses_its_own_fetcher(monkeypatch):
    import main

    before = main.engine.fetcher.last_source_used
    seen = []
    real = main.engine.rating_fetcher

    class Spy:
        def get_ohlcv_with_info(self, symbol, period, interval):
            seen.append((symbol, period, interval))
            return real.get_ohlcv_with_info(symbol, period, interval)

    monkeypatch.setattr(main.engine, "_rating_fetcher", Spy())
    with TestClient(main.app) as client:
        assert _api(client, {"symbol": "SPY"}).status_code == 200
    assert seen == [("SPY", TIMEFRAME_PERIODS[tf], tf) for tf in TIMEFRAMES]
    assert main.engine.fetcher.last_source_used == before
    assert real is not main.engine.fetcher and real.cache_ttl_seconds == 300


# ------------------------------------------------------------- 12. Sito costruito
def test_built_site_ships_the_rating_modules_and_runs_them_without_config(tmp_path):
    import subprocess
    import sys

    from tools import build_static_site

    assert {"strategy/rating.py", "web/rating.py"} <= set(build_static_site.PY_FILES)
    out = tmp_path / "_site"
    assert build_static_site.main(["--out", str(out)]) == 0
    files = json.loads((out / "py" / "manifest.json").read_text())["files"]
    assert "strategy/rating.py" in files and "web/rating.py" in files
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); sys.modules['config'] = None\n"
        "from web import static_api\n"
        "r = static_api.rating({'symbol': 'SPY'}, None)\n"
        "assert r['timeframes']['1d']['available'] and r['pivots'] is not None, r\n"
        "assert not r['timeframes']['15m']['available']\n"
        "assert all(not f.startswith(sys.argv[2]) for f in (getattr(v, '__file__', '') or '' for v in sys.modules.values()))\n"
        "print('ok')\n"
    )
    work = tmp_path / "vuota"
    work.mkdir()
    r = subprocess.run([sys.executable, "-I", "-c", code, str(out / "py"), str(build_static_site.ROOT)],
                       cwd=work, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr[-2000:]


# ------------------------------------- Correzione: candele chiuse anche all'ora del download
def _quarter_hours(end="2026-12-09 14:15"):
    return _frame(100 + np.arange(300.0), "15m", start=pd.Timestamp(end) - pd.Timedelta(minutes=15 * 299))


def test_api_ignores_a_bar_downloaded_while_it_was_forming(monkeypatch):
    # Candela 14:15-14:30 scaricata alle 14:29 (in cache) e richiesta alle 14:33: non vota.
    import main

    data = _quarter_hours()
    fetched = pd.Timestamp("2026-12-09 14:29")

    class Cached:
        def get_ohlcv_with_info(self, symbol, period, interval):
            from utils.data_fetcher import DataInfo
            return data.copy(), DataInfo(symbol=symbol, interval=interval, requested_source="yahoo",
                                         source="yahoo", rows=len(data), last_bar=data.index[-1].isoformat(),
                                         fetched_at=(fetched - pd.Timestamp(0)).total_seconds())

    monkeypatch.setattr(main.engine, "_rating_fetcher", Cached())
    monkeypatch.setattr(main.engine, "clock", lambda: pd.Timestamp("2026-12-09 14:33"))
    with TestClient(main.app) as client:
        body = _api(client, {"symbol": "SPY", "timeframes": "15m"}).json()
    assert body["timeframes"]["15m"]["bar"] == "2026-12-09T14:00:00"


def test_rating_response_uses_the_download_time_and_keeps_the_last_bar_open_without_it():
    data = _quarter_hours()
    now = pd.Timestamp("2026-12-09 14:33")
    frames = lambda fetched: {"15m": (data, "yahoo", "1mo", fetched)}  # noqa: E731
    assert rating_response("SPY", frames(pd.Timestamp("2026-12-09 14:29")), now)["timeframes"]["15m"]["bar"] \
        == "2026-12-09T14:00:00"
    assert rating_response("SPY", frames(pd.Timestamp("2026-12-09 14:32")), now)["timeframes"]["15m"]["bar"] \
        == "2026-12-09T14:15:00"
    assert rating_response("SPY", frames(None), now)["timeframes"]["15m"]["bar"] == "2026-12-09T14:00:00"
    assert rating_response("SPY", frames(0.0), now)["timeframes"]["15m"]["bar"] == "2026-12-09T14:00:00"
    # Secondi dal 1970 (DataInfo.fetched_at) e testo ISO con fuso danno la stessa ora.
    secs = (pd.Timestamp("2026-12-09 14:32") - pd.Timestamp(0)).total_seconds()
    assert rating_response("SPY", frames(secs), now) == rating_response("SPY", frames("2026-12-09T15:32:00+01:00"), now)


def test_pivots_follow_the_download_time():
    idx = pd.date_range("2026-12-07", periods=3, freq="D", name="date")
    daily = pd.DataFrame({"open": [100.0, 104.0, 104.0], "high": [108.0, 110.0, 111.0],
                          "low": [95.0, 100.0, 101.0], "close": [104.0, 105.0, 106.0], "volume": 1.0}, index=idx)
    now = pd.Timestamp("2026-12-10 09:00")
    fetched_during = pd.Timestamp("2026-12-09 22:00")          # l'ultima giornaliera era ancora in formazione
    out = rating_response("SPY", {"1d": (daily, "yahoo", "2y", fetched_during)}, now)
    assert out["pivots"]["based_on"] == "2026-12-08" and out["pivots"]["high"] == 110.0
    out = rating_response("SPY", {"1d": (daily, "yahoo", "2y", pd.Timestamp("2026-12-10 00:05"))}, now)
    assert out["pivots"]["based_on"] == "2026-12-09"


# ------------------------------------- Correzione: al massimo 2 richieste insieme (503 con Retry-After)
def test_third_concurrent_request_gets_503_and_the_bot_goes_on(monkeypatch):
    import threading

    import main
    from web.rating import RATING_BUSY_DETAIL, RATING_MAX_CONCURRENT

    assert RATING_MAX_CONCURRENT == 2
    inside, release = threading.Semaphore(0), threading.Event()
    real = main.engine.rating_fetcher

    class Slow:
        def get_ohlcv_with_info(self, symbol, period, interval):
            inside.release()
            release.wait(10)
            return real.get_ohlcv_with_info(symbol, period, interval)

    monkeypatch.setattr(main.engine, "_rating_fetcher", Slow())
    results = []
    with TestClient(main.app) as client:
        workers = [threading.Thread(target=lambda: results.append(_api(client, {"symbol": "SPY", "timeframes": "1d"})))
                   for _ in range(2)]
        for w in workers:
            w.start()
        assert inside.acquire(timeout=10) and inside.acquire(timeout=10)      # due richieste in corso
        try:
            third = _api(client, {"symbol": "SPY", "timeframes": "1d"})
            assert third.status_code == 503 and third.headers["Retry-After"] == "5"
            assert third.json()["detail"] == RATING_BUSY_DETAIL
            assert main.engine.run_cycle()["evaluated_at"]                    # il bot non aspetta
        finally:
            release.set()
            for w in workers:
                w.join(10)
        assert [r.status_code for r in results] == [200, 200]
        assert _api(client, {"symbol": "SPY", "timeframes": "1d"}).status_code == 200   # posti liberati


# ------------------------------------- Correzione: log, un WARNING per tipo e simbolo con %r
def test_download_errors_are_logged_once_per_type_without_fake_lines(monkeypatch, caplog):
    import logging

    import main

    errors = {"n": 0}

    class Broken:
        def get_ohlcv_with_info(self, symbol, period, interval):
            errors["n"] += 1
            raise (TimeoutError("lento") if interval == "15m" else OSError("riga\nfinta"))

    monkeypatch.setattr(main.engine, "_rating_fetcher", Broken())
    monkeypatch.setattr(main, "_rating_errors", set())
    caplog.set_level(logging.WARNING)
    with TestClient(main.app) as client:
        for symbol in ("S\nPY", "QQQ", "SPY"):
            assert _api(client, {"symbol": symbol}).status_code == 200
    assert errors["n"] == 9
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "Consenso tecnico" in r.getMessage()]
    assert len(warnings) == 2, warnings                       # OSError e TimeoutError, una volta ciascuno
    assert any("OSError" in w for w in warnings) and any("TimeoutError" in w for w in warnings)
    assert all("\n" not in w for w in warnings), warnings
    assert "'S\\nPY'" in next(w for w in warnings if "TimeoutError" in w)


# ------------------------------------- Correzione: valore ricevuto troncato a 40 caratteri nel 422
def test_timeframes_error_echoes_at_most_40_characters():
    import main
    from web.rating import ECHO_MAX

    assert ECHO_MAX == 40
    exact = "x" * 40
    with pytest.raises(ValueError) as e:
        parse_rating_query("SPY", exact, "X")
    assert str(e.value) == TIMEFRAMES_ERROR.format(raw=exact)
    long = "1d," + "y" * 500
    with pytest.raises(ValueError) as e:
        parse_rating_query("SPY", long, "X")
    assert str(e.value) == TIMEFRAMES_ERROR.format(raw=long[:40] + "…") and len(str(e.value)) < 140
    with TestClient(main.app) as client:
        r = _api(client, {"symbol": "SPY", "timeframes": long})
    with pytest.raises(ValueError) as e:
        static_api.rating({"symbol": "SPY", "timeframes": long}, None)
    assert r.status_code == 422 and r.json()["detail"] == str(e.value)
