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
    assert "daily" not in report.check_sizing("auto", 0.0)[1]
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


# ------------------------------------------------------------------ Budget di perdita del giorno (voce 98)
from core.pipeline import AccountView, OrderIntent, RiskContext, Target, stop_distance  # noqa: E402


def _budget_risk(day_equity=10_000.0, equity=9_850.0, limit=2.0):
    """`ProtectionRisk` con la giornata già iniziata a `day_equity` e l'equity attuale `equity`, uno stop acceso."""
    risk = ProtectionRisk(daily_loss_pct=limit, calendar="24/7")
    risk.stop_known = True
    for e, bar in ((day_equity, "2024-01-02T00:00:00"), (equity, "2024-01-02T01:00:00")):
        risk.review(Target("X", 1.0), RiskContext(price=100.0, account=AccountView(e, 0.0, 0.0, 0.0), bar=bar,
                                                  equity=e))
    return risk


def _buy(quantity):
    return OrderIntent("X", "BUY", quantity, 100.0, "signal")


def test_stop_distance_is_the_nearest_of_the_three_stops():
    assert stop_distance(100.0) is None
    assert stop_distance(100.0, strategy_stop_pct=5.0) == pytest.approx(5.0)
    assert stop_distance(100.0, strategy_stop_pct=5.0, risk_stop_pct=3.0) == pytest.approx(3.0)
    assert stop_distance(100.0, strategy_stop_pct=5.0, risk_stop_pct=3.0, atr=1.0, atr_mult=2.0) == pytest.approx(2.0)
    assert stop_distance(100.0, atr=0.0, atr_mult=2.0) is None                  # ATR nullo: nessuno stop
    assert stop_distance(100.0, strategy_stop_pct=None, risk_stop_pct=0.0, atr=float("nan"), atr_mult=2.0) is None


def test_budget_halves_the_quantity_when_the_day_is_at_minus_one_and_a_half_percent():
    risk = _budget_risk(equity=9_850.0)
    # Distanza dello stop 100 per unità: 1 unità rischia 100 = 1% di 10 000. Perdita 1,5% + 1% > 2%.
    intent, note, reason = risk.daily_budget(_buy(1.0), 100.0, 100.0)
    assert reason is None and intent.quantity == 0.5 and intent.side == "BUY"
    assert "risk_daily_budget" in note and "0.5" in note
    assert risk.status()["daily_budget"] == note
    # Dentro il budget: nessun cambiamento e nessuna nota.
    intent, note, reason = risk.daily_budget(_buy(0.4), 100.0, 100.0)
    assert intent.quantity == 0.4 and note is None and reason is None


def test_budget_counts_only_the_new_risk_when_the_day_is_in_profit():
    risk = _budget_risk(equity=10_300.0)
    intent, note, reason = risk.daily_budget(_buy(1.5), 100.0, 100.0)       # rischio nuovo 1,5% < 2%
    assert intent.quantity == 1.5 and note is None
    intent, note, reason = risk.daily_budget(_buy(3.0), 100.0, 100.0)       # 3% > 2%: si scende a 2%
    assert intent.quantity == 2.0 and reason is None


def test_budget_skips_the_buy_when_the_day_is_already_at_the_limit_or_the_room_is_below_the_minimum():
    risk = _budget_risk(equity=9_800.0)                                      # -2%: nessuno spazio
    intent, note, reason = risk.daily_budget(_buy(1.0), 100.0, 100.0)
    assert intent is None and reason == "risk_daily_budget" and "risk_daily_budget" in note
    tiny = _budget_risk(equity=9_800.0 + 1e-9)                               # spazio sotto 1e-6 unità
    intent, note, reason = tiny.daily_budget(_buy(1.0), 100.0, 1e6)
    assert intent is None and reason == "risk_daily_budget"


def test_budget_without_a_stop_or_without_the_limit_does_nothing():
    risk = _budget_risk()
    intent, note, reason = risk.daily_budget(_buy(1.0), 100.0, None)
    assert intent.quantity == 1.0 and reason is None
    assert note == "budget del giorno non calcolabile senza stop" and risk.status()["daily_budget"] == note
    off = ProtectionRisk(daily_profit_pct=4.0, calendar="24/7")              # solo il limite di guadagno
    assert off.daily_budget(_buy(1.0), 100.0, 100.0) == (_buy(1.0), None, None)
    assert "daily_budget" not in off.status()


# ---- budget nel bot e nel backtest a eventi (voce 98, test a, b, c, d, e)
def _reduced_day():
    """Compra a 100 (il budget lo limita al 2%: 40 unità con lo stop al 5%), scende a 96,25 (-1,5% del giorno),
    vende con il segnale e ricompra a 96,25."""
    return _hourly([100.0, 96.25, 96.25, 96.25, 96.25], [1, 1, 0, 1, 1])


def _stop5():
    return _params(stop_loss_pct=5.0)


def test_bot_budget_reduces_the_buys_of_a_day_to_the_room_left():
    data = _reduced_day()
    bot = Bot(data, _stop5(), risk_daily_loss_pct=2.0)
    sigs = [bot.cycle(t) for t in range(len(data))]
    assert [s["action"] for s in sigs] == ["BUY", "HOLD", "SELL", "BUY", "HOLD"]
    first, second = bot.broker.orders[0], bot.broker.orders[2]
    # Primo acquisto: tutta la cassa rischierebbe il 5% (stop al 5%), il limite è 2%: 40 unità.
    assert first.quantity == 40.0 and "risk_daily_budget" in sigs[0]["risk_note"]
    # Perdita del giorno 1,5% di 10 000: restano 50 di rischio; stop a 5% di 96,25 = 4,8125 per unità.
    assert second.quantity == pytest.approx(50.0 / (96.25 * 0.05), abs=2e-6)
    assert "risk_daily_budget" in sigs[3]["risk_note"] and "ridotta" in sigs[3]["risk_note"]
    assert bot.engine.status()["risk"]["daily_budget"] == sigs[3]["risk_note"]


def test_bot_budget_skips_the_buy_when_the_day_is_at_the_limit_with_a_stop():
    # Lo stop della strategia vende a 95 (-2% del giorno con 40 unità); il segnale torna a 0 e poi a 1 nella stessa giornata.
    data = _hourly([100.0, 95.0, 95.0, 95.0], [1, 1, 0, 1])
    bot = Bot(data, _stop5(), risk_daily_loss_pct=2.0)
    sigs = [bot.cycle(t) for t in range(len(data))]
    assert sigs[1]["order"]["reason"] == "stop_loss" and bot.engine.status()["risk"]["daily_hit"] == "loss"
    assert sigs[3]["action"] == "HOLD" and "risk_daily_budget" in sigs[3]["skipped"]
    # Senza uno stop il BUY fermato porta la nota propria della voce 86.
    flat = _hourly([100.0, 98.0, 98.0, 98.0], [1, 1, 1, 1])
    other = Bot(flat, _params(), risk_daily_loss_pct=2.0)
    out = [other.cycle(t) for t in range(len(flat))]
    assert out[1]["order"]["reason"] == "risk_daily_loss"
    assert "risk_daily_loss" in out[2]["skipped"] and "risk_daily_budget" not in out[2]["skipped"]


def test_bot_budget_without_a_stop_does_not_change_the_quantity_and_says_so():
    data = _reduced_day()
    with_limit = Bot(data, _params(), risk_daily_loss_pct=10.0)
    sigs = [with_limit.cycle(t) for t in range(len(data))]
    plain = Bot(data, _params())
    for t in range(len(data)):
        plain.cycle(t)
    assert [o.quantity for o in with_limit.broker.orders] == [o.quantity for o in plain.broker.orders]
    assert "budget del giorno non calcolabile senza stop" in sigs[3]["risk_note"]


def test_bot_budget_counts_only_the_new_risk_with_the_day_in_profit():
    data = _hourly([100.0, 101.0, 101.0, 101.0], [1, 1, 0, 1])
    bot = Bot(data, _stop5(), risk_daily_loss_pct=2.0)
    for t in range(len(data)):
        bot.cycle(t)
    # Giornata in utile: la perdita è 0 e il rischio del nuovo acquisto può arrivare al 2% dell'equity di inizio giornata.
    q = bot.broker.orders[2].quantity
    assert q * 101.0 * 0.05 / 10_000.0 == pytest.approx(0.02, rel=1e-3)


def test_event_backtest_budget_matches_the_bot_on_the_same_cases():
    data = _reduced_day()
    ev = _event(data, ProtectionRisk(daily_loss_pct=2.0, calendar="24/7"), params={"stop_loss_pct": 5.0})
    bot = Bot(data, _stop5(), risk_daily_loss_pct=2.0)
    for t in range(len(data)):
        bot.cycle(t)
    qty = ev.trades["quantity"].tolist()
    assert qty[0] == 40.0 and len(qty) == 3
    assert qty[2] == bot.broker.orders[2].quantity
    assert ev.risk_notes["note"].str.contains("risk_daily_budget").any()
    # Giornata a -2% con uno stop acceso: il BUY fermato salta con il motivo del budget (c).
    drop = _hourly([100.0, 95.0, 95.0, 95.0], [1, 1, 0, 1])
    ev = _event(drop, ProtectionRisk(daily_loss_pct=2.0, calendar="24/7"), params={"stop_loss_pct": 5.0})
    assert ev.trades["side"].tolist() == ["BUY", "SELL"] and ev.trades["reason"].tolist()[1] == "stop_loss"
    assert len(ev.skipped) == 1 and "risk_daily_budget" in ev.skipped["reason"].iloc[0]


def test_budget_off_or_without_a_stop_leaves_backtest_and_bot_identical():
    data = _walk()
    base = _event(data, params={"stop_loss_pct": 5.0})
    for risk in (ProtectionRisk(daily_profit_pct=50.0, calendar="24/7"),):      # limite di perdita spento
        other = _event(data, risk, params={"stop_loss_pct": 5.0})
        assert other.trades.drop(columns="order_id").equals(base.trades.drop(columns="order_id"))
    nostop = _event(data)
    with_limit = _event(data, ProtectionRisk(daily_loss_pct=50.0, calendar="24/7"))
    assert with_limit.trades["quantity"].tolist() == nostop.trades["quantity"].tolist()


@pytest.mark.parametrize("kind", ["stop_loss", "volatility"])
def test_bot_and_event_backtest_place_identical_orders_with_the_daily_budget(kind):
    data = _walk()
    if kind == "stop_loss":
        params, cfg, event_kw = _params(fee_bps=5.0, slippage_bps=5.0, stop_loss_pct=4.0), {}, {}
    else:
        params = _params(fee_bps=5.0, slippage_bps=5.0)
        cfg = dict(sizer="volatility", sizer_risk_pct=1.0, sizer_atr_mult=2.0, sizer_atr_window=14)
        event_kw = {"volatility": {"risk_pct": 1.0, "atr_mult": 2.0, "atr_window": 14}}
    ev, _ = _parity(data, lambda: ProtectionRisk(daily_loss_pct=1.2, daily_profit_pct=3.0, calendar="24/7"),
                    dict(risk_daily_loss_pct=1.2, risk_daily_profit_pct=3.0, **cfg), params, event_kw)
    assert ev.risk_notes["note"].str.contains("risk_daily_budget").sum() > 0
    assert (ev.trades["reason"] == "risk_daily_loss").any() or (ev.trades["reason"] == "risk_daily_profit").any() \
        or ev.risk_notes["note"].str.contains("limite giornaliero").any()


@pytest.mark.parametrize("extra", [{"stop_loss_pct": "3"},
                                   {"sizer": "volatility", "risk_pct": "1", "atr_mult": "2", "atr_window": "14"}])
def test_static_site_matches_the_api_with_the_daily_budget(frozen_now, extra):
    q = {**HOURLY_Q, "daily_loss_pct": "1.5", "execution": "close", **extra}
    with TestClient(main.app) as client:
        api = client.get("/api/backtest", params=q)
    assert api.status_code == 200, api.text
    body = api.json()
    assert body["assumptions"]["engine"] == "events"
    # Il budget agisce: con lo stesso motore e senza limite le quantità comprate sono più grandi.
    with TestClient(main.app) as client:
        free = client.get("/api/backtest", params={**q, "daily_loss_pct": "0", "engine": "events"}).json()
    sizes = [t["quantity"] for t in body["trades"] if t["side"] == "BUY"]
    free_sizes = [t["quantity"] for t in free["trades"] if t["side"] == "BUY"]
    assert sizes and free_sizes and sizes != free_sizes, "il budget non è mai intervenuto"
    assert static_api.backtest(q, None) == body
    vec = {**q, "engine": "vectorized"}
    with TestClient(main.app) as client:
        assert client.get("/api/backtest", params=vec).status_code == 422
    with pytest.raises(ValueError):
        static_api.backtest(vec, None)


# ---- QA: bordi dei limiti e del budget (mutazioni sopravvissute ai test precedenti)
def _day_risk(**kw):
    risk = ProtectionRisk(calendar="24/7", **kw)
    risk.review(Target("X", 1.0), RiskContext(price=100.0, account=AccountView(10_000.0, 1.0, 100.0, 0.0),
                                              bar="2024-01-02T00:00:00", equity=10_000.0))
    return risk


def _review_at(risk, equity, bar="2024-01-02T01:00:00"):
    return risk.review(Target("X", 1.0), RiskContext(price=100.0, account=AccountView(equity, 1.0, 100.0, 0.0),
                                                     bar=bar, equity=equity))


def test_daily_profit_triggers_exactly_at_the_limit_and_not_before():
    below = _review_at(_day_risk(daily_profit_pct=4.0), 10_399.0)           # +3,99%: niente
    assert below.target.weight == 1.0 and below.target.reason != "risk_daily_profit"
    at = _review_at(_day_risk(daily_profit_pct=4.0), 10_400.0)              # +4%: vende
    assert at.target.weight == 0.0 and at.target.reason == "risk_daily_profit"
    loss_below = _review_at(_day_risk(daily_loss_pct=2.0), 9_801.0)         # -1,99%: niente
    assert loss_below.target.weight == 1.0
    loss_at = _review_at(_day_risk(daily_loss_pct=2.0), 9_800.0)
    assert loss_at.target.weight == 0.0 and loss_at.target.reason == "risk_daily_loss"


def test_daily_hit_is_kept_until_the_day_changes_even_if_the_equity_recovers():
    risk = _day_risk(daily_loss_pct=2.0, daily_profit_pct=4.0)
    _review_at(risk, 9_700.0)
    assert risk.daily_hit == "loss"
    _review_at(risk, 10_500.0, bar="2024-01-02T02:00:00")                   # +5% sul riferimento: resta "loss"
    assert risk.daily_hit == "loss"


def test_daily_limits_ignore_a_zero_or_negative_day_start_equity():
    for start in (0.0, -50.0):
        risk = ProtectionRisk(calendar="24/7", daily_loss_pct=2.0, daily_profit_pct=4.0)
        for equity, bar in ((start, "2024-01-02T00:00:00"), (1_000.0, "2024-01-02T01:00:00")):
            d = risk.review(Target("X", 1.0), RiskContext(price=100.0, account=AccountView(equity, 1.0, 100.0, 0.0),
                                                          bar=bar, equity=equity))
            assert d.target.weight == 1.0
        assert risk.daily_hit is None and risk.status()["day_return_pct"] is None


def test_budget_divides_the_new_risk_by_the_day_start_equity_not_by_the_current_one():
    # Giornata a -1%: spazio 1% = 100 su 10 000. Rischio 0,99 unità x 100 = 99 = 0,99% dell'inizio giornata
    # (ci sta); diviso per l'equity attuale 9 900 sarebbe 1,0000%+ e verrebbe tagliato.
    risk = _budget_risk(equity=9_900.0)
    intent, note, reason = risk.daily_budget(_buy(1.0), 100.0, 100.0)
    assert intent.quantity == pytest.approx(1.0) and note is None and reason is None


def test_budget_skips_when_the_reduced_quantity_rounds_to_zero():
    risk = _budget_risk(equity=9_800.0 + 5e-5)            # spazio 5e-5 valuta, distanza 1e6 -> 5e-11 unità
    intent, note, reason = risk.daily_budget(_buy(1.0), 100.0, 1e6)
    assert intent is None and reason == "risk_daily_budget"
