"""
Qualità delle candele nel bot (voce 25, D3 del giro 5; contratto I14).

`utils.candle_checks.validate_ohlcv` su ogni download del ciclo: il risultato va in
/api/status["data"]["quality"] e in /api/data-health["quality"]. Gli ordini si sospendono solo con
DATA_QUALITY_BLOCK=true (spento per predefinito) e solo per gli errori (prezzi ≤ 0 o non numerici,
high < low); buchi e volume a zero restano avvisi.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from config import Settings
from core.engine import TradingEngine
from utils.candle_checks import validate_ohlcv
from utils.data_fetcher import DataInfo, generate_mock_ohlcv


class _Reveal:
    last_source_used = "mock"

    def __init__(self, full, k):
        self.full, self.k = full, k

    def pin(self, *a):
        pass

    def now(self):
        return self.full.index[self.k - 1] + pd.Timedelta(minutes=30)

    def get_ohlcv_with_info(self, symbol, period, interval):
        df = self.full.iloc[: self.k].copy()
        fetched = (self.now() - pd.Timestamp(0)).total_seconds()
        return df, DataInfo(symbol=symbol, interval=interval, requested_source="mock", source="mock",
                            rows=len(df), last_bar=df.index[-1].isoformat(), fetched_at=fetched)


def _engine(monkeypatch, full, block=False, symbol="BTC-USD"):
    cfg = replace(Settings(), data_source="mock", symbol=symbol, data_interval="1h", data_period="60d",
                  broker="paper", state_db_path="", data_quality_block=block)
    fetcher = _Reveal(full, 60)
    eng = TradingEngine(cfg, fetcher=fetcher, clock=fetcher.now)
    monkeypatch.setattr(eng.strategy, "latest_signal", lambda data: {
        "timestamp": data.index[-1].isoformat(), "close": float(data["close"].iloc[-1]), "signal": 1,
        "action": "HOLD"})
    return eng


def _broken():
    full = generate_mock_ohlcv("BTC-USD", "60d", "1h").copy()
    full.iloc[30, full.columns.get_loc("high")] = full["low"].iloc[30] - 1.0
    return full


def test_quality_in_status_and_off_by_default(monkeypatch):
    eng = _engine(monkeypatch, generate_mock_ohlcv("BTC-USD", "60d", "1h"))
    assert eng.cfg.data_quality_block is False
    eng.run_cycle()
    q = eng.status()["data"]["quality"]
    assert q["ok"] is True and q["market"] == "crypto" and q["interval"] == "1h" and q["block"] is False


def test_bad_candles_are_reported_but_do_not_block_by_default(monkeypatch):
    eng = _engine(monkeypatch, _broken())
    sig = eng.run_cycle()
    assert sig["action"] == "BUY" and sig["orders_blocked"] is None
    q = eng.status()["data"]["quality"]
    assert q["ok"] is False and q["high_below_low"] == 1 and q["block"] is False
    assert eng.status()["data"]["orders_blocked"] is None


def test_block_on_suspends_the_orders(monkeypatch):
    eng = _engine(monkeypatch, _broken(), block=True)
    sig = eng.run_cycle()
    assert sig["action"] == "HOLD" and sig["order"] is None
    assert "candele non valide" in sig["orders_blocked"] and "high < low" in sig["orders_blocked"]
    st = eng.status()["data"]
    assert st["quality"]["block"] is True and "candele non valide" in st["orders_blocked"]


def test_block_on_with_clean_candles_changes_nothing(monkeypatch):
    eng = _engine(monkeypatch, generate_mock_ohlcv("BTC-USD", "60d", "1h"), block=True)
    assert eng.run_cycle()["action"] == "BUY"


def test_warnings_never_block(monkeypatch):
    full = generate_mock_ohlcv("BTC-USD", "60d", "1h").copy()
    full.iloc[20, full.columns.get_loc("volume")] = 0
    full = full.drop(full.index[25])
    eng = _engine(monkeypatch, full, block=True)
    assert eng.run_cycle()["action"] == "BUY"
    q = eng.status()["data"]["quality"]
    assert q["ok"] is True and q["gaps"] == 1 and q["zero_volume"] == 1


def test_check_failure_does_not_stop_the_cycle(monkeypatch):
    import core.engine as ce

    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(ce, "validate_ohlcv", boom)
    eng = _engine(monkeypatch, generate_mock_ohlcv("BTC-USD", "60d", "1h"), block=True)
    assert eng.run_cycle()["action"] == "BUY"
    q = eng.status()["data"]["quality"]
    assert q["ok"] is None and "RuntimeError" in q["error"]


@pytest.mark.parametrize("raw,expected", [("", False), ("false", False), ("true", True), ("1", True)])
def test_setting_from_env(monkeypatch, raw, expected):
    monkeypatch.setenv("DATA_QUALITY_BLOCK", raw)
    assert Settings().data_quality_block is expected


def test_data_health_reports_quality():
    from fastapi.testclient import TestClient

    import main

    with TestClient(main.app) as client:
        body = client.get("/api/data-health").json()
        assert body["quality"]["bars"] > 0 and "block" in body["quality"]


# ------------------------------------------------------------- regole dei buchi per mercato
def _series(index, **cols):
    n = len(index)
    base = {"open": np.full(n, 10.0), "high": np.full(n, 11.0), "low": np.full(n, 9.0),
            "close": np.full(n, 10.0), "volume": np.full(n, 100.0)}
    base.update(cols)
    return pd.DataFrame(base, index=pd.DatetimeIndex(index))


def test_stocks_daily_weekend_is_not_a_gap():
    idx = pd.bdate_range("2024-01-01", periods=30)       # lunedì-venerdì
    assert validate_ohlcv(_series(idx), "1d", "stocks")["gaps"] == 0
    assert validate_ohlcv(_series(idx), "1d", "crypto")["gaps"] > 0


def test_stocks_intraday_night_is_not_a_gap_but_a_hole_in_the_session_is():
    day1 = pd.date_range("2024-01-02 14:30", "2024-01-02 20:30", freq="1h")
    day2 = pd.date_range("2024-01-03 14:30", "2024-01-03 20:30", freq="1h")
    idx = day1.append(day2)
    assert validate_ohlcv(_series(idx), "1h", "stocks")["gaps"] == 0
    assert validate_ohlcv(_series(idx.delete(3)), "1h", "stocks")["gaps"] == 1


def test_forex_weekend_is_not_a_gap():
    idx = pd.date_range("2024-01-05 18:00", "2024-01-05 21:00", freq="1h").append(
        pd.date_range("2024-01-07 22:00", "2024-01-08 02:00", freq="1h"))
    q = validate_ohlcv(_series(idx, volume=np.zeros(len(idx))), "1h", "forex")
    assert q["gaps"] == 0 and q["zero_volume"] is None and q["ok"] is True


def test_monthly_gaps_not_checked_and_bad_interval_rejected():
    idx = pd.date_range("2024-01-01", periods=5, freq="MS")
    assert validate_ohlcv(_series(idx), "1mo", "stocks")["gaps"] is None
    with pytest.raises(ValueError):
        validate_ohlcv(_series(idx), "1y", "stocks")


def test_timezone_aware_index_and_empty_data():
    idx = pd.date_range("2024-01-01", periods=10, freq="1h", tz="Europe/Rome")
    assert validate_ohlcv(_series(idx), "1h", "crypto")["gaps"] == 0
    empty = validate_ohlcv(_series(idx).iloc[:0], "1h", "crypto")
    assert empty["ok"] is True and empty["bars"] == 0


def test_does_not_modify_the_input():
    df = _series(pd.date_range("2024-01-01", periods=10, freq="1h"))
    before = df.copy()
    validate_ohlcv(df, "1h", "crypto")
    pd.testing.assert_frame_equal(df, before)
