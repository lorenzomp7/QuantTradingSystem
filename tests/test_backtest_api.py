"""Backtest con la configurazione del bot, anche intraday (punto 7 del Piano, parte server/API)."""

from dataclasses import replace

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import main
import utils.data_fetcher as df_mod
from config import Settings
from core.engine import TradingEngine
from strategy.metrics import bars_per_year
from utils.data_fetcher import (
    BACKTEST_INTERVALS,
    BACKTEST_PERIODS,
    MAX_BACKTEST_BARS,
    MarketDataFetcher,
    check_backtest_range,
    check_bar_count,
    generate_mock_ohlcv,
)
from web import static_api

BOT_ENV = ("SYMBOL", "DATA_INTERVAL", "DATA_PERIOD", "INITIAL_CAPITAL", "FEE_BPS", "SLIPPAGE_BPS",
           "SHORT_WINDOW", "LONG_WINDOW")


@pytest.fixture
def frozen_now(monkeypatch):
    """Ora ferma: la serie mock intraday finisce «adesso», e API e sito statico la generano in due momenti."""
    monkeypatch.setattr(df_mod, "utc_now", lambda: pd.Timestamp("2026-11-27 13:37:11"))
    main.engine.fetcher.clear_cache()
    yield
    main.engine.fetcher.clear_cache()


# ------------------------------------------------------------------ Intraday
def test_intraday_labels_are_unique(frozen_now):
    q = {"symbol": "BTC-USD", "interval": "5m", "period": "5d", "short_window": 10, "long_window": 30}
    with TestClient(main.app) as client:
        r = client.get("/api/backtest", params=q)
    assert r.status_code == 200, r.text
    body = r.json()
    labels = [p["date"] for p in body["equity_curve"]]
    assert len(labels) == 5 * 288 - 29                       # 1440 barre da 5 minuti meno il riscaldamento
    assert len(set(labels)) == len(labels)
    assert all("T" in d for d in labels) and labels == sorted(labels)
    assert labels[-1] == "2026-11-27T13:35:00"
    trade_dates = [t["date"] for t in body["trades"]]
    assert len(trade_dates) > 5 and len(set(trade_dates)) == len(trade_dates)
    assert set(trade_dates) <= set(labels)
    for rt in body["round_trips"]:
        assert "T" in rt["entry_time"]
    assert body["interval"] == "5m" and body["period"] == "5d"
    assert body["metrics"]["bars_per_year"] == 365 * 288     # crypto 24/7 a 5 minuti


@pytest.mark.parametrize("symbol,interval,expected", [
    ("BTC-USD", "1h", 365 * 24), ("SPY", "1h", 252 * 7), ("SPY", "1wk", 52), ("BTC-USD", "1d", 365),
])
def test_annualization_follows_interval_and_market(symbol, interval, expected):
    q = {"symbol": symbol, "interval": interval, "period": "1y", "short_window": 5, "long_window": 20}
    with TestClient(main.app) as client:
        body = client.get("/api/backtest", params=q).json()
        costs = client.get("/api/backtest/costs", params=q).json()
    assert body["metrics"]["bars_per_year"] == expected == bars_per_year(interval, main.infer_market(symbol))
    assert costs["rows"][0]["bars_per_year"] == expected
    assert static_api.backtest(q, None)["metrics"]["bars_per_year"] == expected


# ------------------------------------------------------- Predefiniti del bot
def test_defaults_follow_bot_config(monkeypatch):
    # Senza parametri: simbolo, intervallo, periodo, capitale, commissioni e slippage del bot.
    with TestClient(main.app) as client:
        body = client.get("/api/backtest").json()
        costs = client.get("/api/backtest/costs").json()
        cfg = main.settings
        assert body["symbol"] == costs["symbol"] == cfg.symbol.upper()
        assert body["interval"] == costs["interval"] == cfg.data_interval
        assert body["period"] == costs["period"] == cfg.data_period
        p = body["metrics"]["params"]
        assert (p["initial_capital"], p["fee_bps"], p["slippage_bps"]) == (cfg.initial_capital, cfg.fee_bps, cfg.slippage_bps)
        assert (p["short_window"], p["long_window"]) == (cfg.short_window, cfg.long_window)
        assert body["metrics"]["initial_capital"] == cfg.initial_capital

        # Un'altra configurazione del bot cambia i predefiniti, senza toccare la richiesta.
        other = replace(cfg, symbol="ETH-USD", data_interval="1h", data_period="1mo", initial_capital=2_500.0,
                        fee_bps=7.0, slippage_bps=3.0, short_window=5, long_window=15)
        monkeypatch.setattr(main, "settings", other)
        body = client.get("/api/backtest").json()
        costs = client.get("/api/backtest/costs").json()
        assert (body["symbol"], body["interval"], body["period"]) == ("ETH-USD", "1h", "1mo")
        assert (costs["symbol"], costs["interval"], costs["period"]) == ("ETH-USD", "1h", "1mo")
        p = body["metrics"]["params"]
        assert (p["initial_capital"], p["fee_bps"], p["slippage_bps"]) == (2_500.0, 7.0, 3.0)
        assert (p["short_window"], p["long_window"]) == (5, 15)
        assert body["metrics"]["bars_per_year"] == 365 * 24
        assert costs["rows"][0]["effective_cost_bps"] == 10.0 and costs["rows"][0]["total_slippage_bps"] == 3.0
        # I parametri espliciti vincono sempre sui predefiniti.
        mine = client.get("/api/backtest", params={"symbol": "SPY", "interval": "1d", "period": "2y",
                                                   "initial_capital": 500, "slippage_bps": 0}).json()
        assert (mine["symbol"], mine["interval"], mine["period"]) == ("SPY", "1d", "2y")
        assert mine["metrics"]["params"]["initial_capital"] == 500 and mine["metrics"]["params"]["slippage_bps"] == 0


def test_default_period_is_the_one_the_bot_really_uses(monkeypatch):
    # DATA_PERIOD troppo lungo per l'intervallo: il bot lo riduce (clamp_period), e così il predefinito.
    monkeypatch.setattr(main, "settings", replace(main.settings, data_interval="5m", data_period="2y"))
    with TestClient(main.app) as client:
        body = client.get("/api/backtest", params={"symbol": "BTC-USD"})
        assert body.status_code == 200, body.text
        assert body.json()["period"] == "60d"
        # Chiesto in modo esplicito, lo stesso periodo è un errore.
        assert client.get("/api/backtest", params={"period": "2y"}).status_code == 422


def test_static_defaults_match_settings(monkeypatch):
    for name in BOT_ENV:
        monkeypatch.delenv(name, raising=False)
    cfg = Settings()
    assert static_api.DEFAULT_SYMBOL == cfg.symbol
    assert static_api.DEFAULT_INTERVAL == cfg.data_interval
    assert static_api.DEFAULT_PERIOD == cfg.data_period
    assert static_api.INITIAL_CAPITAL == cfg.initial_capital
    assert static_api.DEFAULT_FEE_BPS == cfg.fee_bps
    assert static_api.DEFAULT_SLIPPAGE_BPS == cfg.slippage_bps
    assert (static_api.DEFAULT_SHORT_WINDOW, static_api.DEFAULT_LONG_WINDOW) == (cfg.short_window, cfg.long_window)
    # E parse_params li usa davvero.
    symbol, period, interval, strat = static_api.parse_params({})
    assert (symbol, period, interval) == (cfg.symbol, cfg.data_period, cfg.data_interval)
    assert (strat.initial_capital, strat.fee_bps, strat.slippage_bps) == (cfg.initial_capital, cfg.fee_bps, cfg.slippage_bps)
    assert (strat.short_window, strat.long_window) == (cfg.short_window, cfg.long_window)


def test_api_and_static_accept_the_same_intervals_and_periods():
    assert BACKTEST_INTERVALS == ("1m", "5m", "15m", "30m", "60m", "1h", "1d", "1wk", "1mo")
    assert {"1d", "5d", "7d", "60d", "1mo", "2y", "ytd", "max"} <= set(BACKTEST_PERIODS)
    assert static_api.PERIODS == set(BACKTEST_PERIODS)
    assert set(static_api._OFFSETS) == set(BACKTEST_PERIODS) - {"ytd", "max"}


# ------------------------------------------------ Sito statico uguale all'API
@pytest.mark.parametrize("q", [
    {"symbol": "BTC-USD", "interval": "5m", "period": "5d", "short_window": "10", "long_window": "30",
     "initial_capital": "2500", "slippage_bps": "5", "fee_bps": "8"},
    {"symbol": "SPY", "interval": "1h", "period": "1mo", "short_window": "5", "long_window": "20"},
    {"symbol": "ETH-USD", "interval": "1m", "period": "1d", "short_window": "20", "long_window": "50",
     "execution": "close"},
    {"symbol": "QQQ", "interval": "1wk", "period": "2y", "short_window": "4", "long_window": "12"},
    {},                                                        # tutti i predefiniti
])
def test_static_matches_api_intraday_mock(frozen_now, monkeypatch, q):
    for name in BOT_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "settings", Settings())          # predefiniti di Settings, come il sito statico
    with TestClient(main.app) as client:
        r = client.get("/api/backtest", params=q)
        rc = client.get("/api/backtest/costs", params=q)
    assert r.status_code == 200 and rc.status_code == 200, (r.text, rc.text)
    api, api_costs = r.json(), rc.json()
    mine, mine_costs = static_api.backtest(q, None), static_api.costs(q, None)
    assert mine == api
    assert mine_costs == api_costs
    assert api["data_source"] == "mock" and api_costs["data_source"] == "mock"
    assert api["interval"] == q.get("interval", "5m") and api["period"] == q.get("period", "5d")
    assert api["metrics"]["params"]["initial_capital"] == float(q.get("initial_capital", 10_000))
    assert len(api["equity_curve"]) > 20


def test_static_intraday_ignores_the_daily_snapshot(frozen_now):
    daily = generate_mock_ohlcv("SPY", "5y", "1d")
    daily.index.name = "date"
    csv = daily.round(6).to_csv()
    q = {"symbol": "SPY", "short_window": "5", "long_window": "20"}
    # Lo snapshot è giornaliero: vale solo per interval=1d; altrimenti serie mock, dichiarata.
    assert static_api.backtest({**q, "interval": "1d", "period": "1y"}, csv)["data_source"] == "snapshot"
    intraday = static_api.backtest({**q, "interval": "15m", "period": "5d"}, csv)
    assert intraday["data_source"] == "mock" and "T" in intraday["equity_curve"][0]["date"]
    assert static_api.costs({**q, "interval": "1wk", "period": "2y"}, csv)["data_source"] == "mock"
    # Periodi corti sullo snapshot giornaliero: restano le ultime barre, troppo poche per la SMA 20.
    with pytest.raises(ValueError, match="Dati insufficienti"):
        static_api.backtest({**q, "interval": "1d", "period": "5d"}, csv)
    short = static_api.backtest({**q, "interval": "1d", "period": "60d"}, csv)
    first, last = pd.Timestamp(short["metrics"]["data_start"]), pd.Timestamp(short["equity_curve"][-1]["date"])
    assert pd.Timedelta(days=55) <= last - first <= pd.Timedelta(days=60)


# -------------------------------------------------------------- Errori: 422
@pytest.mark.parametrize("q,needle", [
    ({"interval": "2m"}, "Intervallo non valido"),
    ({"interval": "5M"}, "Intervallo non valido"),
    ({"interval": ""}, "Intervallo non valido"),
    ({"interval": " 5m"}, "Intervallo non valido"),
    ({"interval": "3mo"}, "Intervallo non valido"),
    ({"period": "3w"}, "Periodo non valido"),
    ({"period": " 5d"}, "Periodo non valido"),
    ({"interval": "1m", "period": "1mo"}, "al massimo 7 giorni"),
    ({"interval": "1m", "period": "60d"}, "al massimo 7 giorni"),
    ({"interval": "5m", "period": "2y"}, "al massimo 60 giorni"),
    ({"interval": "15m", "period": "3mo"}, "al massimo 60 giorni"),
    ({"interval": "1h", "period": "5y"}, "al massimo 2 anni"),
    ({"interval": "60m", "period": "max"}, "al massimo 2 anni"),
    ({"interval": "1d", "period": "1d"}, "Dati insufficienti"),
    ({"interval": "1mo", "period": "1mo"}, "Dati insufficienti"),
])
def test_bad_interval_422(q, needle):
    base = {"symbol": "BTC-USD", "short_window": "20", "long_window": "50", "interval": "5m", "period": "5d", **q}
    with TestClient(main.app) as client:
        for path, fn in (("/api/backtest", static_api.backtest), ("/api/backtest/costs", static_api.costs)):
            r = client.get(path, params=base)
            assert r.status_code == 422, (path, r.status_code, r.text)
            detail = r.json()["detail"]
            assert isinstance(detail, str) and needle in detail, detail
            # Il sito statico rifiuta la stessa richiesta con lo stesso messaggio.
            with pytest.raises(ValueError) as exc:
                fn(base, None)
            assert str(exc.value) == detail


@pytest.mark.parametrize("value", ["0", "-100", "nan", "inf", "abc", "1e13", ""])
def test_bad_initial_capital_422(value):
    q = {"symbol": "SPY", "interval": "1d", "period": "2y", "initial_capital": value}
    with TestClient(main.app) as client:
        assert client.get("/api/backtest", params=q).status_code == 422
        assert client.get("/api/backtest/costs", params=q).status_code == 422
    with pytest.raises(ValueError, match="initial_capital"):
        static_api.backtest(q, None)
    with pytest.raises(ValueError, match="initial_capital"):
        static_api.costs(q, None)


def test_initial_capital_scales_the_equity_not_the_returns():
    q = {"symbol": "SPY", "interval": "1d", "period": "2y", "short_window": "10", "long_window": "30"}
    with TestClient(main.app) as client:
        a = client.get("/api/backtest", params={**q, "initial_capital": "10000"}).json()
        b = client.get("/api/backtest", params={**q, "initial_capital": "250"}).json()
    assert a["metrics"]["total_return_pct"] == b["metrics"]["total_return_pct"]
    assert b["metrics"]["initial_capital"] == 250 and a["metrics"]["initial_capital"] == 10_000
    assert b["equity_curve"][-1]["equity"] == pytest.approx(a["equity_curve"][-1]["equity"] / 40, abs=0.01)
    assert b["equity_curve"][-1]["benchmark"] == pytest.approx(a["equity_curve"][-1]["benchmark"] / 40, abs=0.01)


def test_too_many_bars_422(monkeypatch):
    n = MAX_BACKTEST_BARS + 1
    big = generate_mock_ohlcv("OLD", "max", "1d").iloc[:1]
    big = pd.concat([big] * n)
    big.index = pd.date_range("1900-01-01", periods=n, freq="D", name="date")
    monkeypatch.setattr(main.engine.fetcher, "get_ohlcv", lambda *a, **k: big.copy())
    q = {"symbol": "OLD", "interval": "1d", "period": "max", "short_window": "20", "long_window": "50"}
    with TestClient(main.app) as client:
        for path in ("/api/backtest", "/api/backtest/costs"):
            r = client.get(path, params=q)
            assert r.status_code == 422, (path, r.status_code)
            detail = r.json()["detail"]
            assert "Troppe barre" in detail and str(n) in detail and str(MAX_BACKTEST_BARS) in detail
            assert "period=max" in detail and "interval=1d" in detail
    # Stesso limite e stesso messaggio nel sito statico, sullo snapshot pubblicato.
    csv = big.to_csv()
    for fn in (static_api.backtest, static_api.costs):
        with pytest.raises(ValueError) as exc:
            fn(q, csv)
        assert str(exc.value) == detail
    # Il limite è compreso: 20.000 barre passano.
    check_bar_count(MAX_BACKTEST_BARS, "max", "1d")
    with pytest.raises(ValueError, match="Troppe barre"):
        check_bar_count(n, "max", "1d")


def test_every_allowed_combination_answers_200_or_422(frozen_now):
    # Nessuna combinazione di intervallo e periodo deve finire in un 500 o in un 502.
    def in_range(period, interval):
        try:
            check_backtest_range(period, interval)
            return True
        except ValueError:
            return False

    seen = set()
    with TestClient(main.app, raise_server_exceptions=False) as client:
        for interval in BACKTEST_INTERVALS:
            ok = [p for p in BACKTEST_PERIODS if in_range(p, interval)]
            assert ok, interval
            # Tutte le combinazioni fuori limite, più il periodo più corto e il più lungo ammessi.
            for period in [p for p in BACKTEST_PERIODS if p not in ok] + [ok[0], ok[-1]]:
                r = client.get("/api/backtest", params={"symbol": "BTC-USD", "interval": interval, "period": period,
                                                        "short_window": 2, "long_window": 3})
                assert r.status_code in (200, 422), (interval, period, r.status_code, r.text[:200])
                if period not in ok:
                    assert r.status_code == 422, (interval, period)
                elif r.status_code == 200:
                    assert 0 < len(r.json()["equity_curve"]) <= MAX_BACKTEST_BARS
                seen.add(r.status_code)
    assert seen == {200, 422}


# ---------------------------------------------------- Stato per la dashboard
def test_status_params_describe_the_bot_config():
    cfg = replace(Settings(), data_source="mock", symbol="ETH-USD", data_interval="1h", data_period="60d",
                  initial_capital=2_500.0, position_size_pct=40.0, slippage_bps=6.0, fee_bps=9.0,
                  short_window=8, long_window=21)
    params = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock")).status()["params"]
    assert params == {"short_window": 8, "long_window": 21, "fee_bps": 9.0, "slippage_bps": 6.0,
                      "initial_capital": 2_500.0, "position_size_pct": 40.0, "interval": "1h", "period": "60d"}
    # Il periodo è quello che il bot usa davvero (ridotto se troppo lungo per l'intervallo).
    clamped = TradingEngine(replace(cfg, data_interval="5m", data_period="2y"),
                            fetcher=MarketDataFetcher(source="mock")).status()
    assert clamped["params"]["period"] == "60d" and clamped["data_period"] == "2y"


def test_status_params_work_as_backtest_query():
    # «Usa la configurazione del bot»: i params di /api/status, passati tali e quali, sono una richiesta valida.
    with TestClient(main.app) as client:
        status = client.get("/api/status").json()
        q = {"symbol": status["symbol"], **{k: v for k, v in status["params"].items() if k != "position_size_pct"}}
        r = client.get("/api/backtest", params=q)
        assert r.status_code == 200, r.text
        assert r.json()["metrics"] == client.get("/api/backtest").json()["metrics"]
    assert static_api.backtest({k: str(v) for k, v in q.items()}, None)["interval"] == status["params"]["interval"]
