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


K = 200          # candele scaricate; il segnale (incrocio 20/50) usa le ultime 50 chiuse


def _engine(monkeypatch, full, block=False, symbol="BTC-USD", signals=None):
    cfg = replace(Settings(), data_source="mock", symbol=symbol, data_interval="1h", data_period="60d",
                  broker="paper", state_db_path="", data_quality_block=block)
    fetcher = _Reveal(full, K)
    eng = TradingEngine(cfg, fetcher=fetcher, clock=fetcher.now)
    seq = list(signals or [1])
    monkeypatch.setattr(eng.strategy, "latest_signal", lambda data: {
        "timestamp": data.index[-1].isoformat(), "close": float(data["close"].iloc[-1]),
        "signal": seq[min(eng.cycles, len(seq) - 1)], "action": "HOLD"})
    return eng, fetcher


def _broken(at=K - 5):
    """Serie con high < low sulla candela `at` (di base recente: dentro le ultime 50 chiuse)."""
    full = generate_mock_ohlcv("BTC-USD", "60d", "1h").copy()
    full.iloc[at, full.columns.get_loc("high")] = full["low"].iloc[at] - 1.0
    return full


def _recent_gap(at=K - 2, full=None):
    """Serie senza la candela `at`: con k = K il buco arriva un'ora prima dell'ultima candela scaricata."""
    full = generate_mock_ohlcv("BTC-USD", "60d", "1h") if full is None else full
    return full.drop(full.index[at]).copy()


def test_quality_in_status_and_off_by_default(monkeypatch):
    eng, _ = _engine(monkeypatch, generate_mock_ohlcv("BTC-USD", "60d", "1h"))
    assert eng.cfg.data_quality_block is False
    eng.run_cycle()
    q = eng.status()["data"]["quality"]
    assert q["ok"] is True and q["market"] == "crypto" and q["interval"] == "1h" and q["block"] is False
    # finestra del blocco: le 50 candele chiuse del segnale più la barra del prezzo del ciclo
    assert q["window"]["bars"] == 51 and q["window"]["ok"] is True and q["window"]["errors"] == []
    # giro 7 (I18): calendario, buchi dell'ultima ora, motivi del blocco
    assert q["calendar"] == {"name": "24/7", "label": "Crypto 24/7", "holidays_through": None}
    assert q["window"]["recent_gaps"]["gaps"] == 0 and q["window"]["recent_gaps"]["window_minutes"] == 60
    assert q["block_reasons"] == [] and q["blocked_since"] is None


def test_bad_candles_are_reported_but_do_not_block_by_default(monkeypatch):
    eng, _ = _engine(monkeypatch, _broken())
    sig = eng.run_cycle()
    assert sig["action"] == "BUY" and sig["orders_blocked"] is None
    q = eng.status()["data"]["quality"]
    assert q["ok"] is False and q["high_below_low"] == 1 and q["block"] is False
    assert eng.status()["data"]["orders_blocked"] is None


def test_recent_bad_candle_blocks_the_buy(monkeypatch):
    eng, _ = _engine(monkeypatch, _broken(), block=True)
    sig = eng.run_cycle()
    assert sig["action"] == "HOLD" and sig["order"] is None
    assert "candele non valide" in sig["orders_blocked"] and "high < low" in sig["orders_blocked"]
    st = eng.status()["data"]
    assert st["quality"]["block"] is True and "candele non valide" in st["orders_blocked"]
    assert st["quality"]["window"]["ok"] is False


def test_old_bad_candle_does_not_block_but_is_reported(monkeypatch, caplog):
    eng, _ = _engine(monkeypatch, _broken(at=30), block=True)
    caplog.set_level("WARNING")
    sig = eng.run_cycle()
    assert sig["action"] == "BUY" and sig["orders_blocked"] is None
    q = eng.status()["data"]["quality"]
    assert q["ok"] is False and q["high_below_low"] == 1          # informazione sull'intera serie
    assert q["window"]["ok"] is True                               # ma non nelle candele del segnale
    assert "high < low" in caplog.text                             # l'avviso nei log resta


def test_bad_price_bar_blocks(monkeypatch):
    """La barra del prezzo del ciclo (in formazione) è nella finestra del blocco."""
    eng, _ = _engine(monkeypatch, _broken(at=K - 1), block=True)
    sig = eng.run_cycle()
    assert sig["action"] == "HOLD" and "candele non valide" in sig["orders_blocked"]


def test_exits_pass_with_the_block_on(monkeypatch):
    """Scelta: con il blocco acceso i nuovi BUY si sospendono, le uscite (SELL, stop) passano."""
    full = _broken(at=K + 2)                     # rotta solo dopo il BUY
    eng, fetcher = _engine(monkeypatch, full, block=True, signals=[1, 0])
    assert eng.run_cycle()["action"] == "BUY"
    fetcher.k += 3
    sig = eng.run_cycle()
    assert sig["signal"] == 0 and "candele non valide" in sig["orders_blocked"]
    assert sig["action"] == "SELL" and eng.broker.get_position("BTC-USD") == 0


def test_risk_stop_passes_with_the_block_on(monkeypatch):
    full = _broken(at=K + 2)
    cfg = replace(Settings(), data_source="mock", symbol="BTC-USD", data_interval="1h", data_period="60d",
                  broker="paper", state_db_path="", data_quality_block=True, risk_stop_loss_pct=0.0001,
                  slippage_bps=50.0)
    fetcher = _Reveal(full, K)
    eng = TradingEngine(cfg, fetcher=fetcher, clock=fetcher.now)
    monkeypatch.setattr(eng.strategy, "latest_signal", lambda data: {
        "timestamp": data.index[-1].isoformat(), "close": float(data["close"].iloc[-1]), "signal": 1,
        "action": "HOLD"})
    assert eng.run_cycle()["action"] == "BUY"
    fetcher.k += 3
    sig = eng.run_cycle()
    assert "candele non valide" in sig["orders_blocked"]
    assert sig["action"] == "SELL" and sig["order"]["reason"] == "risk_stop_loss"


def test_block_on_with_clean_candles_changes_nothing(monkeypatch):
    eng, _ = _engine(monkeypatch, generate_mock_ohlcv("BTC-USD", "60d", "1h"), block=True)
    assert eng.run_cycle()["action"] == "BUY"


def test_old_gaps_and_warnings_never_block(monkeypatch):
    """Avvisi vecchi (buco fuori dall'ultima ora, volume a zero) o con il blocco spento: nessun blocco."""
    full = generate_mock_ohlcv("BTC-USD", "60d", "1h").copy()
    full.iloc[K - 5, full.columns.get_loc("volume")] = 0
    full = full.drop(full.index[K - 10])
    eng, _ = _engine(monkeypatch, full, block=True)
    assert eng.run_cycle()["action"] == "BUY"
    q = eng.status()["data"]["quality"]
    assert q["ok"] is True and q["gaps"] == 1 and q["zero_volume"] == 1
    assert q["window"]["recent_gaps"]["gaps"] == 0 and q["block_reasons"] == [] and q["blocked_since"] is None
    # buco recente ma blocco spento: solo l'avviso, con i conteggi in window.recent_gaps
    eng, _ = _engine(monkeypatch, _recent_gap(), block=False)
    sig = eng.run_cycle()
    assert sig["action"] == "BUY" and sig["orders_blocked"] is None
    q = eng.status()["data"]["quality"]
    assert q["window"]["recent_gaps"]["gaps"] == 1 and q["block_reasons"] == [] and q["blocked_since"] is None


def test_check_failure_does_not_stop_the_cycle(monkeypatch):
    import core.engine as ce

    def boom(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(ce, "validate_ohlcv", boom)
    eng, _ = _engine(monkeypatch, generate_mock_ohlcv("BTC-USD", "60d", "1h"), block=True)
    assert eng.run_cycle()["action"] == "BUY"
    q = eng.status()["data"]["quality"]
    # scheletro I14 con ok None, più error, block e window
    from utils.candle_checks import REPORT_KEYS
    assert set(REPORT_KEYS) <= set(q) and q["ok"] is None and "RuntimeError" in q["error"]
    assert q["block"] is True and q["window"]["ok"] is None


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


@pytest.mark.parametrize("n", [1, 2])
def test_messages_singular_and_plural(n):
    idx = pd.date_range("2024-01-01", periods=12, freq="1h")
    df = _series(idx)
    for i in range(n):
        df.iloc[2 + i, df.columns.get_loc("high")] = 1.0          # high < low
        df.iloc[5 + i, df.columns.get_loc("close")] = 0.0         # prezzo ≤ 0
        df.iloc[8 + i, df.columns.get_loc("volume")] = 0.0
    df = df.drop(df.index[[10]] if n == 1 else df.index[[4, 10]])
    q = validate_ohlcv(df, "1h", "crypto")
    text = " | ".join(q["errors"] + q["warnings"])
    if n == 1:
        assert "1 candela con high < low" in text and "1 candela con prezzi" in text
        assert "1 candela con volume 0" in text and "1 buco nella serie" in text
    else:
        assert "2 candele con high < low" in text and "2 candele con prezzi" in text
        assert "2 candele con volume 0" in text and "2 buchi nella serie" in text


# ------------------------------------------------------------- buchi recenti (giro 7, contratto I18)
def test_recent_gap_blocks_new_buys_with_the_block_on(monkeypatch):
    eng, fetcher = _engine(monkeypatch, _recent_gap(), block=True)
    sig = eng.run_cycle()
    assert sig["action"] == "HOLD" and sig["order"] is None
    assert "buchi nelle candele dell'ultima ora (1, ultimo da" in sig["orders_blocked"]
    assert "nessun nuovo BUY (DATA_QUALITY_BLOCK; le uscite passano)" in sig["orders_blocked"]
    assert eng.last_hard_block is None                       # non è una sospensione vera (blocked_cycles)
    st = eng.status()["data"]
    assert st["quality"]["block_reasons"] == ["recent_gaps"]
    # ISO in UTC con «+00:00», come evaluated_at (contratto I18)
    assert st["quality"]["blocked_since"] == fetcher.now().tz_localize("UTC").isoformat()
    assert "buchi nelle candele dell'ultima ora" in st["orders_blocked"]


def test_exits_pass_with_a_recent_gap(monkeypatch):
    eng, fetcher = _engine(monkeypatch, _recent_gap(at=K + 1), block=True, signals=[1, 0])
    assert eng.run_cycle()["action"] == "BUY"
    fetcher.k += 3
    sig = eng.run_cycle()
    assert "buchi nelle candele dell'ultima ora" in sig["orders_blocked"]
    assert sig["action"] == "SELL" and eng.broker.get_position("BTC-USD") == 0


def test_risk_stop_passes_with_a_recent_gap(monkeypatch):
    cfg = replace(Settings(), data_source="mock", symbol="BTC-USD", data_interval="1h", data_period="60d",
                  broker="paper", state_db_path="", data_quality_block=True, risk_stop_loss_pct=0.0001,
                  slippage_bps=50.0)
    fetcher = _Reveal(_recent_gap(at=K + 1), K)
    eng = TradingEngine(cfg, fetcher=fetcher, clock=fetcher.now)
    monkeypatch.setattr(eng.strategy, "latest_signal", lambda data: {
        "timestamp": data.index[-1].isoformat(), "close": float(data["close"].iloc[-1]), "signal": 1,
        "action": "HOLD"})
    assert eng.run_cycle()["action"] == "BUY"
    fetcher.k += 3
    sig = eng.run_cycle()
    assert "buchi nelle candele dell'ultima ora" in sig["orders_blocked"]
    assert sig["action"] == "SELL" and sig["order"]["reason"] == "risk_stop_loss"


def test_errors_and_recent_gaps_give_two_reasons(monkeypatch):
    eng, _ = _engine(monkeypatch, _recent_gap(full=_broken()), block=True)
    sig = eng.run_cycle()
    q = eng.status()["data"]["quality"]
    assert q["block_reasons"] == ["candle_errors", "recent_gaps"]
    assert "candele non valide" in sig["orders_blocked"] and "buchi nelle candele" in sig["orders_blocked"]
    assert sig["action"] == "HOLD"


def test_block_log_warning_once_then_info_and_blocked_since(monkeypatch, caplog):
    eng, fetcher = _engine(monkeypatch, _recent_gap(), block=True)
    t0 = fetcher.now()
    caplog.set_level("INFO")
    eng.run_cycle()
    eng.clock = lambda: t0 + pd.Timedelta(hours=1)
    eng.run_cycle()
    hits = [r for r in caplog.records if "Nuovi BUY sospesi" in r.getMessage()]
    assert [r.levelname for r in hits] == ["WARNING", "INFO"]
    assert not [r for r in caplog.records if r.getMessage().startswith("Ordini sospesi")]
    assert eng.status()["data"]["quality"]["blocked_since"] == t0.tz_localize("UTC").isoformat()  # quello del primo ciclo
    fetcher.k += 3                                        # il buco esce dall'ultima ora: sblocco
    eng.clock = fetcher.now
    sig = eng.run_cycle()
    assert sig["orders_blocked"] is None and sig["action"] == "BUY"
    q = eng.status()["data"]["quality"]
    assert q["block_reasons"] == [] and q["blocked_since"] is None


def test_error_after_two_hours_then_every_two_hours(monkeypatch, caplog):
    eng, fetcher = _engine(monkeypatch, _recent_gap(), block=True)
    t0 = fetcher.now()
    caplog.set_level("INFO")
    alerts = []
    for minutes in (0, 60, 121, 180, 242, 300):
        eng.clock = lambda m=minutes: t0 + pd.Timedelta(minutes=m)
        caplog.clear()
        eng.run_cycle()
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        alerts.append(bool(errors))
        if errors:
            assert "nuovi BUY sospesi da più di 2 ore per la qualità delle candele: buchi nelle candele" in errors[0]
            assert eng.quality_alert == errors[0].split(": ", 1)[1]
        else:
            assert eng.quality_alert is None
    assert alerts == [False, False, True, False, True, False]


def test_data_health_503_with_a_recent_gap_and_the_block_on(monkeypatch):
    from fastapi.testclient import TestClient

    import main
    from utils.data_fetcher import utc_now

    cfg = main.engine.cfg
    data = generate_mock_ohlcv(cfg.symbol, cfg.data_period, cfg.data_interval)
    data = data.drop(data.index[-2])
    info = DataInfo(symbol=cfg.symbol, interval=cfg.data_interval, requested_source="mock", source="mock",
                    rows=len(data), last_bar=data.index[-1].isoformat(),
                    fetched_at=(utc_now() - pd.Timestamp(0)).total_seconds())
    monkeypatch.setattr(main.engine.fetcher, "get_ohlcv_with_info", lambda *a, **k: (data.copy(), info))
    with TestClient(main.app) as client:
        monkeypatch.setattr(main.engine, "cfg", replace(cfg, data_quality_block=False))
        off = client.get("/api/data-health")
        assert off.status_code == 200, off.json()
        assert off.json()["quality"]["block_reasons"] == []
        assert off.json()["quality"]["window"]["recent_gaps"]["gaps"] == 1
        monkeypatch.setattr(main.engine, "cfg", replace(cfg, data_quality_block=True))
        on = client.get("/api/data-health")
        body = on.json()
        assert on.status_code == 503 and body["ok"] is False
        assert "buchi nelle candele dell'ultima ora" in body["orders_blocked"]
        assert body["quality"]["block_reasons"] == ["recent_gaps"] and body["quality"]["blocked_since"]
