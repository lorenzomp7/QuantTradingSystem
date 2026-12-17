"""
Limiti giornalieri di perdita e di guadagno (voce 86) e budget di perdita del giorno (voce 98).

`ProtectionRisk` (`core/pipeline.py`) nel bot (`TradingEngine`) e nel backtest a eventi, su candele orarie costruite
a mano (con candele giornaliere ogni candela è un giorno nuovo e i limiti non scattano mai). Nessuna rete.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from backtest.event_driven import run_event_backtest
from config import Settings
from core.engine import TradingEngine
from core.pipeline import NoRisk, ProtectionRisk
from execution.broker import PaperBroker
from strategy.quant_model import StrategyParams
from tests.conftest import FixedSignal
from tests.test_event_driven import _ReplayFetcher

SYMBOL = "BTC-USD"
HOUR = pd.Timedelta(hours=1)


def _hourly(closes, sigs, start="2024-01-01 00:00") -> pd.DataFrame:
    """Candele orarie (open = close precedente, massimi e minimi stretti) con la colonna `sig`."""
    idx = pd.date_range(start, periods=len(closes), freq="h")
    close = np.asarray(closes, dtype=float)
    open_ = np.concatenate(([close[0]], close[:-1]))
    df = pd.DataFrame({"open": open_, "high": np.maximum(open_, close) * 1.0005,
                       "low": np.minimum(open_, close) * 0.9995, "close": close, "volume": 1_000.0}, index=idx)
    df["sig"] = np.asarray(sigs, dtype=int)
    return df


def _params(**kw) -> StrategyParams:
    return StrategyParams(**{**dict(short_window=1, long_window=2, fee_bps=0.0, slippage_bps=0.0,
                                    execution="close"), **kw})


def _cfg(**changes) -> Settings:
    base = dict(symbol=SYMBOL, data_source="mock", data_interval="1h", data_period="30d", initial_capital=10_000.0,
                fee_bps=0.0, slippage_bps=0.0, position_size_pct=100.0, trade_quantity=0.0,
                risk_max_drawdown_pct=0.0, risk_cooldown_bars=0, risk_stop_loss_pct=0.0,
                risk_daily_loss_pct=0.0, risk_daily_profit_pct=0.0, stop_loss_pct=None, take_profit_pct=None,
                trailing_pct=None, sizer="auto")
    return replace(Settings(), **{**base, **changes})


class Bot:
    """Motore su candele orarie: `cycle(t)` = ciclo subito dopo la chiusura della candela t."""

    def __init__(self, data, params=None, **cfg_changes):
        self.data = data
        self.now = {"t": data.index[0]}
        self.fetcher = _ReplayFetcher(data, clock=lambda: self.now["t"])
        self.cfg = _cfg(**cfg_changes)
        self.broker = PaperBroker(initial_cash=self.cfg.initial_capital, fee_bps=self.cfg.fee_bps,
                                  slippage_bps=self.cfg.slippage_bps)
        self.engine = TradingEngine(self.cfg, strategy=FixedSignal(params or _params()), fetcher=self.fetcher,
                                    broker=self.broker, clock=lambda: self.now["t"])

    def cycle(self, t):
        self.fetcher.t = t
        self.now["t"] = self.data.index[t] + HOUR + pd.Timedelta(minutes=2)
        return self.engine.run_cycle()


def _bot_run(data, **cfg_changes):
    bot = Bot(data, **cfg_changes)
    return bot, [bot.cycle(t) for t in range(len(data))]


# ------------------------------------------------------------------ bot (voce 86, test b e c)
def _drop_day():
    """Giorno 1: 100 per 5 ore, poi 97 (-3%); giorno 2: 97 con il segnale ancora a 1."""
    return _hourly([100.0] * 5 + [97.0] * 19 + [97.0] * 6, [1] * 30)


def test_bot_daily_loss_sells_on_that_cycle_and_blocks_buys_until_the_next_day():
    bot, sigs = _bot_run(_drop_day(), risk_daily_loss_pct=2.0)
    assert [s["action"] for s in sigs[:5]] == ["BUY"] + ["HOLD"] * 4
    sell = sigs[5]
    assert sell["action"] == "SELL" and sell["order"]["reason"] == "risk_daily_loss"
    assert "giornaliero" in sell["risk_note"] and sell["orders_blocked"] is None
    for s in sigs[6:24]:                                    # resto della giornata: BUY fermi con la nota
        assert s["action"] == "HOLD" and s["order"] is None
        assert "giornaliero" in (s["skipped"] or "")
    assert sigs[24]["action"] == "BUY"                      # prima candela della giornata dopo
    st = bot.engine.status()["risk"]
    assert st["daily_hit"] is None and st["daily_loss_pct"] == 2.0 and st["day"] == "2024-01-02"


def test_bot_daily_profit_uses_its_own_reason():
    data = _hourly([100.0] * 5 + [105.0] * 19 + [105.0] * 3, [1] * 27)
    _, sigs = _bot_run(data, risk_daily_profit_pct=4.0)
    assert sigs[5]["action"] == "SELL" and sigs[5]["order"]["reason"] == "risk_daily_profit"
    assert all(s["action"] == "HOLD" for s in sigs[6:24]) and sigs[24]["action"] == "BUY"


def test_bot_limits_off_are_identical_and_add_nothing_to_the_signal():
    data = _drop_day()
    _, off = _bot_run(data)
    _, zero = _bot_run(data, risk_daily_loss_pct=0.0, risk_daily_profit_pct=0.0)
    assert [s["action"] for s in off] == [s["action"] for s in zero] == ["BUY"] + ["HOLD"] * 29
    assert all("risk_note" not in s for s in off)
    bot = Bot(data)
    assert bot.engine.protection is None and bot.engine.status()["risk"] is None


def test_bot_daily_state_survives_a_restart():
    data = _drop_day()
    bot, _ = _bot_run(data.iloc[:7], risk_daily_loss_pct=2.0)
    state = bot.engine.protection.to_state()
    assert state["daily_hit"] == "loss" and state["day"] == "2024-01-01"
    again = Bot(data, risk_daily_loss_pct=2.0)
    again.engine.protection.load_state(state)
    assert again.engine.protection.status()["daily_hit"] == "loss"


# ------------------------------------------------------------------ backtest a eventi (voce 86, test a, b, e)
def _event(data, risk=None, **kw):
    return run_event_backtest(FixedSignal(_params(**kw.pop("params", {}))), data, symbol=SYMBOL, risk=risk,
                              bars_per_year=8760, strict=False, **kw)


def test_event_backtest_daily_loss_matches_the_bot_story():
    ev = _event(_drop_day(), ProtectionRisk(daily_loss_pct=2.0, calendar="24/7"))
    assert ev.trades["side"].tolist()[:3] == ["BUY", "SELL", "BUY"]
    assert ev.trades["reason"].tolist()[1] == "risk_daily_loss"
    assert ev.trades.index[1] == _drop_day().index[5] and ev.trades.index[2] == _drop_day().index[24]
    assert ev.metrics["skipped_buys"] == 18 and ev.skipped["reason"].str.contains("giornaliero").all()
    assert ev.metrics["exit_reasons"]["risk_daily_loss"] == 1 and ev.metrics["exit_reasons"]["risk_daily_profit"] == 0


def test_event_backtest_limits_off_are_identical_to_before():
    data = _drop_day()
    plain = _event(data)
    for risk in (None, NoRisk()):
        other = _event(data, risk)
        assert other.metrics.keys() == plain.metrics.keys() and "exit_reasons" not in other.metrics
        assert other.trades.drop(columns="order_id").equals(plain.trades.drop(columns="order_id"))
        assert other.equity_curve.equals(plain.equity_curve)
    # Protezioni diverse dai limiti: le chiavi dei motivi giornalieri non compaiono.
    stop = _event(data, ProtectionRisk(stop_loss_pct=50.0, calendar="24/7"))
    assert "risk_daily_loss" not in stop.metrics.get("exit_reasons", {})


def _walk(n=700, seed=7, sigma=0.006):
    rng = np.random.default_rng(seed)
    closes = 100 * np.exp(np.cumsum(rng.normal(0, sigma, n)))
    sigs = [1 if (t % 55) < 38 else 0 for t in range(n)]
    return _hourly(closes, sigs)


def _parity(data, make_risk, cfg_changes, params=None, event_kw=None):
    """Un ciclo per candela con `execution="close"`: stessi ordini (lato, prezzo, quantità, motivo) di bot e backtest."""
    params = params or _params()
    bot = Bot(data, params, fee_bps=params.fee_bps, slippage_bps=params.slippage_bps, **cfg_changes)
    ev = run_event_backtest(FixedSignal(params), data, symbol=SYMBOL, risk=make_risk(), bars_per_year=8760,
                            strict=False, **(event_kw or {}))
    t0 = data.index.get_loc(ev.equity_curve.index[0])
    for t in range(t0, len(data)):
        bot.cycle(t)
    orders = list(bot.broker.orders)[:len(ev.trades)]
    assert len(orders) == len(ev.trades) > 0
    assert [o.side for o in orders] == ev.trades["side"].tolist()
    assert [o.price for o in orders] == ev.trades["price"].tolist()
    assert [o.quantity for o in orders] == ev.trades["quantity"].tolist()
    assert [o.reason or "signal" for o in orders] == ev.trades["reason"].tolist()
    return ev, bot


def test_bot_and_event_backtest_place_identical_orders_with_daily_limits():
    data = _walk()
    ev, _ = _parity(data, lambda: ProtectionRisk(daily_loss_pct=1.5, daily_profit_pct=2.0, calendar="24/7"),
                    dict(risk_daily_loss_pct=1.5, risk_daily_profit_pct=2.0),
                    _params(fee_bps=5.0, slippage_bps=5.0))
    reasons = ev.metrics["exit_reasons"]
    assert reasons["risk_daily_loss"] > 0 and reasons["risk_daily_profit"] > 0, reasons


# ------------------------------------------------------------------ API e sito senza server (voci 86 e 98)
from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
from tests.test_backtest_api import frozen_now  # noqa: E402,F401  (ora ferma per la serie mock intraday)
from web import report, static_api  # noqa: E402

HOURLY_Q = {"symbol": "BTC-USD", "interval": "1h", "period": "1mo", "short_window": "5", "long_window": "20"}


def test_check_sizing_daily_limits_force_the_event_engine():
    assert report.check_sizing("auto", 0.0)[1]["daily"] is None
    used, spec = report.check_sizing("auto", 0.0, daily_loss_pct=2.0)
    assert used == "events" and spec["daily"] == {"daily_loss_pct": 2.0, "daily_profit_pct": 0.0}
    assert report.check_sizing("events", 0.0, daily_profit_pct=4)[1]["daily"]["daily_profit_pct"] == 4.0
    # Zero e None = spento: engine=vectorized resta valido.
    assert report.check_sizing("vectorized", 0.0, daily_loss_pct=0.0, daily_profit_pct=None)[0] == "vectorized"
    with pytest.raises(ValueError) as err:
        report.check_sizing("vectorized", 0.0, daily_loss_pct=2.0)
    assert str(err.value) == report.DAILY_VECTORIZED_TEXT
    for bad in (-1, 100, float("nan"), float("inf"), True, "2"):
        with pytest.raises(ValueError, match="daily_loss_pct"):
            report.check_sizing("auto", 0.0, daily_loss_pct=bad)
        with pytest.raises(ValueError, match="daily_profit_pct"):
            report.check_sizing("events", 0.0, daily_profit_pct=bad)


def test_api_and_static_site_agree_on_the_daily_limits(frozen_now):
    q = {**HOURLY_Q, "daily_loss_pct": "0.5", "daily_profit_pct": "0.8"}
    with TestClient(main.app) as client:
        api = client.get("/api/backtest", params=q)
        plain = client.get("/api/backtest", params=HOURLY_Q)
    assert api.status_code == 200, api.text
    body = api.json()
    assert body["assumptions"]["engine"] == "events"            # engine=auto -> backtest a eventi
    reasons = body["metrics"]["exit_reasons"]
    assert reasons["risk_daily_loss"] + reasons["risk_daily_profit"] > 0, reasons
    assert {t["exit_reason"] for t in body["round_trips"] if t["status"] == "closed"} <= set(reasons)
    mine = static_api.backtest(q, None)
    assert mine == body                                         # stesso risultato nel sito senza server
    # Senza i parametri la risposta è quella di prima (vettorizzato, nessuna chiave nuova).
    assert plain.json()["assumptions"]["engine"] == "vectorized" and "exit_reasons" not in plain.json()["metrics"]
    assert static_api.backtest(HOURLY_Q, None) == plain.json()


@pytest.mark.parametrize("q", [{"daily_loss_pct": "2"}, {"daily_profit_pct": "4"}])
def test_api_and_static_site_reject_daily_limits_with_the_vectorized_engine(q):
    params = {**HOURLY_Q, "engine": "vectorized", **q}
    with TestClient(main.app) as client:
        r = client.get("/api/backtest", params=params)
    assert r.status_code == 422 and r.json()["detail"] == report.DAILY_VECTORIZED_TEXT
    with pytest.raises(ValueError, match="engine=events"):
        static_api.backtest(params, None)


@pytest.mark.parametrize("q", [{"daily_loss_pct": "100"}, {"daily_profit_pct": "-1"}, {"daily_loss_pct": "nan"},
                               {"daily_loss_pct": "due"}])
def test_api_and_static_site_reject_bad_daily_values(q):
    params = {**HOURLY_Q, **q}
    with TestClient(main.app) as client:
        assert client.get("/api/backtest", params=params).status_code == 422
    with pytest.raises(ValueError):
        static_api.backtest(params, None)


def test_daily_limits_with_costs_breakdown_use_the_same_limits(frozen_now):
    q = {**HOURLY_Q, "daily_loss_pct": "0.5", "costs_breakdown": "true"}
    with TestClient(main.app) as client:
        body = client.get("/api/backtest", params=q).json()
    cb = body["costs_breakdown"]
    assert abs(cb["gross_pnl"] - cb["fees"] - cb["slippage"] - cb["net_pnl"]) < 1e-6
    assert static_api.backtest(q, None) == body


def test_daily_limits_are_accepted_by_jobs_like_the_get(monkeypatch):
    bt = main._backtest_extras("events", None, None, daily_loss_pct="2", daily_profit_pct="4")
    assert bt["daily_loss_pct"] == 2.0 and bt["daily_profit_pct"] == 4.0
    assert main._backtest_extras(None, None, None)["daily_loss_pct"] is None
    with pytest.raises(Exception):
        main._backtest_extras(None, None, None, daily_loss_pct="x")
