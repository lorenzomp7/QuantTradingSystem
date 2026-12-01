"""Salute delle fonti dati: provenienza, blocco degli ordini e controlli (integrazione QTS 2)."""

import json
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

import utils.data_fetcher as df_mod
from config import Settings
from core.engine import TradingEngine
from execution.broker import PaperBroker
from utils import data_health
from utils.data_fetcher import MarketDataFetcher, generate_mock_ohlcv


def _yahoo_down(*_args, **_kwargs):
    raise df_mod.DataFetchError("Yahoo bloccato nel test")


def _engine(source: str) -> TradingEngine:
    cfg = replace(Settings(), data_source=source, symbol="BTC-USD", data_interval="5m", data_period="5d")
    return TradingEngine(cfg, fetcher=MarketDataFetcher(source=source),
                         broker=PaperBroker(initial_cash=10_000, fee_bps=5))


# ------------------------------------------------------------ Provenienza
def test_fetcher_reports_fallback(monkeypatch):
    monkeypatch.setattr(df_mod, "fetch_yahoo", _yahoo_down)
    f = MarketDataFetcher(source="yahoo")
    data, info = f.get_ohlcv_with_info("BTC-USD", "5d", "5m")
    assert len(data) > 0
    assert info.source == "mock" and info.requested_source == "yahoo"
    assert info.fallback is True
    assert any("Yahoo" in w for w in info.warnings)
    assert info.last_bar == data.index[-1].isoformat()
    assert f.last_info is info
    # Dalla cache arriva la stessa provenienza.
    _, cached = f.get_ohlcv_with_info("BTC-USD", "5d", "5m")
    assert cached.fallback is True


def test_fetcher_reports_explicit_mock_without_fallback():
    _, info = MarketDataFetcher(source="mock").get_ohlcv_with_info("SPY", "1y", "1d")
    assert info.source == "mock" and info.fallback is False


# ------------------------------------------------ Bot: nessun ordine
def test_bot_sends_no_orders_on_mock_fallback(monkeypatch):
    monkeypatch.setattr(df_mod, "fetch_yahoo", _yahoo_down)
    eng = _engine("yahoo")
    for _ in range(3):
        eng.fetcher.clear_cache()
        sig = eng.run_cycle()
        assert sig["action"] == "HOLD" and sig["order"] is None
        assert "mock" in sig["orders_blocked"]
    assert eng.broker.orders == []
    assert eng.status()["data"]["fallback"] is True


def test_bot_sends_no_orders_on_stale_data(monkeypatch):
    old = generate_mock_ohlcv("BTC-USD", "5d", "5m")
    old.index = old.index - pd.Timedelta(days=3)
    monkeypatch.setattr(df_mod, "fetch_yahoo", lambda *a, **k: old.copy())
    eng = _engine("yahoo")
    sig = eng.run_cycle()
    assert sig["order"] is None and "vecchi" in sig["orders_blocked"]
    assert eng.broker.orders == []


def test_bot_trades_with_explicit_mock():
    eng = _engine("mock")
    sig = eng.run_cycle()
    assert sig["orders_blocked"] is None


# --------------------------------------------------------- Controllo frame
def _frame(n=30, end=None, freq="D"):
    idx = pd.date_range(end=end or pd.Timestamp.now().normalize(), periods=n, freq=freq)
    close = np.linspace(100, 110, n)
    return pd.DataFrame({"open": close, "high": close + 1, "low": close - 1,
                         "close": close, "volume": 1.0}, index=idx)


def test_check_frame_reasons():
    now = pd.Timestamp.now()
    assert data_health.check_frame(_frame(), "1d", now)["status"] == "healthy"
    assert data_health.check_frame(pd.DataFrame(), "1d", now)["reason"] == "empty_frame"
    bad = _frame()
    bad.iloc[3, bad.columns.get_loc("high")] = 0.5
    assert data_health.check_frame(bad, "1d", now)["reason"] in {"invalid_prices_or_volume", "ohlc_order"}
    nan = _frame()
    nan.iloc[2, 0] = np.nan
    assert data_health.check_frame(nan, "1d", now)["reason"] == "nonfinite_values"
    stale = _frame(end=now.normalize() - pd.Timedelta(days=30))
    assert data_health.check_frame(stale, "1d", now)["status"] == "stale"
    future = _frame(end=now.normalize() + pd.Timedelta(days=5))
    assert data_health.check_frame(future, "1d", now)["reason"] == "future_bar"


def test_command_fails_when_yahoo_is_down(monkeypatch, capsys):
    monkeypatch.setattr(df_mod, "fetch_yahoo", _yahoo_down)
    code = data_health.main(["--inline"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["ok"] is False
    assert {r["symbol"] for r in report["sources"]} == set(data_health.CANARY_SYMBOLS)
    assert all(r["status"] == "error" for r in report["sources"])


def test_command_passes_with_healthy_data(monkeypatch, capsys):
    def healthy(symbol, period, interval):
        if interval == "1h":
            return _frame(n=48, end=pd.Timestamp.now(tz="UTC").tz_localize(None).floor("h"), freq="h")
        return _frame()

    monkeypatch.setattr(df_mod, "fetch_yahoo", healthy)
    assert data_health.main(["--inline"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


# ---------------------------------------------------------------- API
def test_api_data_health_reports_mock(monkeypatch):
    import main

    monkeypatch.setattr(df_mod, "fetch_yahoo", _yahoo_down)
    monkeypatch.setattr(main.engine.fetcher, "source", "yahoo")
    main.engine.fetcher.clear_cache()
    try:
        with TestClient(main.app) as client:
            r = client.get("/api/data-health")
            assert r.status_code == 503
            body = r.json()
            assert body["source"] == "mock" and body["fallback"] is True and body["ok"] is False
            run = client.post("/api/bot/run-once", headers={"X-API-Key": "test-key"}).json()
            assert run["order"] is None
    finally:
        main.engine.fetcher.clear_cache()


def test_api_data_health_ok_with_mock_source():
    import main

    with TestClient(main.app) as client:
        r = client.get("/api/data-health")
        assert r.status_code == 200
        assert r.json()["source"] == "mock" and r.json()["ok"] is True


def test_status_keeps_bot_block_after_a_backtest(monkeypatch):
    # Il backtest della dashboard usa lo stesso fetcher (1d): non deve nascondere il blocco del bot.
    monkeypatch.setattr(df_mod, "fetch_yahoo", _yahoo_down)
    eng = _engine("yahoo")
    eng.run_cycle()
    assert eng.status()["data"]["orders_blocked"]
    monkeypatch.setattr(df_mod, "fetch_yahoo", lambda *a, **k: generate_mock_ohlcv("SPY", "2y", "1d"))
    eng.fetcher.get_ohlcv("SPY", "2y", "1d")          # come /api/backtest
    status = eng.status()["data"]
    assert status["symbol"] == "BTC-USD" and status["orders_blocked"]


def test_api_data_health_says_when_the_data_are_not_enough(monkeypatch):
    # Meno di bars_needed candele chiuse (warmup_bars() + 1 della strategia): il bot non valuta né invia ordini, e /api/data-health
    # lo dice con la stessa regola del motore (503, così il controllo con curl -f dopo il deploy fallisce).
    import main

    real = main.engine.fetcher.get_ohlcv_with_info
    need = main.engine.bars_needed

    def few(symbol, period, interval):
        data, info = real(symbol, period, interval)
        return data.iloc[-(need - 1):], info

    monkeypatch.setattr(main.engine.fetcher, "get_ohlcv_with_info", few)
    with TestClient(main.app) as client:
        r = client.get("/api/data-health")
    body = r.json()
    assert r.status_code == 503 and body["ok"] is False
    assert body["orders_blocked"].startswith("dati insufficienti: ") and f"ne servono {need}" in body["orders_blocked"]
    assert body["closed_bars"] < need and body["bars_needed"] == need == main.engine.strategy.warmup_bars() + 1


def test_api_data_health_with_enough_data_is_unchanged():
    import main

    with TestClient(main.app) as client:
        body = client.get("/api/data-health").json()
    need = main.engine.bars_needed
    assert body["ok"] is True and body["orders_blocked"] is None
    assert body["closed_bars"] >= need and body["bars_needed"] == need


@pytest.mark.parametrize("bad", ["empty", "duplicates"])
def test_api_data_health_without_usable_data_is_503_not_an_error(monkeypatch, bad):
    import main

    real = main.engine.fetcher.get_ohlcv_with_info

    def broken(symbol, period, interval):
        data, info = real(symbol, period, interval)
        if bad == "empty":
            return data.iloc[0:0], replace(info, rows=0, last_bar=None)
        return pd.concat([data, data.iloc[-1:]]), info

    monkeypatch.setattr(main.engine.fetcher, "get_ohlcv_with_info", broken)
    with TestClient(main.app) as client:
        r = client.get("/api/data-health")
    assert r.status_code == 503 and r.json()["ok"] is False and r.json()["orders_blocked"], r.json()


# ------------------------------------------- Giro 4: una regola sola per ciclo e /api/data-health
def test_api_data_health_uses_the_engine_data_readiness(monkeypatch):
    import main

    seen = []

    def readiness(data, info):
        seen.append(len(data))
        return data.iloc[:3], "dati insufficienti: 3 candele chiuse, ne servono 99: nessun ordine"

    monkeypatch.setattr(main.engine, "data_readiness", readiness)
    with TestClient(main.app) as client:
        r = client.get("/api/data-health")
    body = r.json()
    assert seen and r.status_code == 503 and body["closed_bars"] == 3
    assert body["orders_blocked"] == "dati insufficienti: 3 candele chiuse, ne servono 99: nessun ordine"


class _Fixed:
    last_source_used = "mock"

    def __init__(self, data, now):
        self.data, self.now = data, now

    def pin(self, *a):
        pass

    def get_ohlcv_with_info(self, symbol, period, interval):
        fetched = (self.now - pd.Timestamp(0)).total_seconds()
        return self.data.copy(), df_mod.DataInfo(symbol=symbol, interval=interval, requested_source="mock",
                                                 source="mock", rows=len(self.data),
                                                 last_bar=self.data.index[-1].isoformat(), fetched_at=fetched)


@pytest.mark.parametrize("extra, code", [(1, 200), (0, 503)])
def test_api_data_health_with_rsi_macd_before_the_first_cycle(monkeypatch, extra, code):
    # Prima di ogni ciclo il minimo è warmup_bars() + 1 candele chiuse (regola del backtest). Con la
    # guardia di RSI/MACD allineata a quel minimo (Coder A, giro 4) il ciclo valuta con gli stessi
    # dati; qui si controlla solo /api/data-health, che non chiama la strategia.
    import main
    from strategy.rsi_macd import RsiMacdFuzzy

    strat = RsiMacdFuzzy()
    closed = strat.warmup_bars() + extra
    data = generate_mock_ohlcv("BTC-USD", "60d", "1h").iloc[-(closed + 1):]     # l'ultima in formazione
    now = data.index[-1] + pd.Timedelta(minutes=30)
    cfg = replace(Settings(), data_source="mock", symbol="BTC-USD", data_interval="1h", data_period="60d")
    eng = TradingEngine(cfg, strategy=strat, fetcher=_Fixed(data, now), broker=PaperBroker(), clock=lambda: now)
    monkeypatch.setattr(main, "engine", eng)
    monkeypatch.setattr(main, "settings", cfg)
    with TestClient(main.app) as client:
        r = client.get("/api/data-health")
    body = r.json()
    assert r.status_code == code and body["closed_bars"] == closed
    assert body["bars_needed"] == strat.warmup_bars() + 1
    if code == 503:
        assert body["orders_blocked"] == (f"dati insufficienti: {closed} candele chiuse, ne servono "
                                          f"{closed + 1}: nessun ordine")
    else:
        assert body["orders_blocked"] is None and body["ok"] is True


def test_api_data_health_is_503_while_the_archive_suspends_the_orders(monkeypatch, tmp_path):
    import main

    monkeypatch.setattr(type(main.engine), "store_block", property(lambda self: "archivio bot.db illeggibile"))
    with TestClient(main.app) as client:
        r = client.get("/api/data-health")
    body = r.json()
    assert r.status_code == 503 and body["ok"] is False and "archivio bot.db" in body["orders_blocked"]
