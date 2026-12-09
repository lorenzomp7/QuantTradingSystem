"""Stop loss, take profit e trailing stop nel backtest (punto 37 del Piano), su candele costruite a mano."""

import math
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

import utils.data_fetcher as df_mod
from strategy.optimization import grid_search, sma_grid_vectorized
from strategy.quant_model import (
    MovingAverageCrossover,
    StrategyParams,
    position_path,
    position_returns,
)
from strategy.research import (
    _window_metrics,
    _window_trades,
    cost_sensitivity,
    window_returns,
)
from strategy.rsi_macd import RsiMacdFuzzy, RsiMacdParams
from tests.conftest import FixedSignal
from utils.data_fetcher import generate_mock_ohlcv

REASONS = ("signal", "stop_loss", "take_profit", "trailing_stop")

# Candele di base: segnale alla barra 1, ingresso all'open della barra 2 (100), segnale fino alla 3.
#          open   high   low   close  sig
BASE = [(100.0, 101.0, 99.0, 100.0, 0),
        (100.0, 101.0, 99.0, 100.0, 1),
        (100.0, 102.0, 99.0, 101.0, 1),
        (101.0, 101.5, 99.5, 100.5, 1),
        (100.5, 101.0, 99.5, 100.0, 0),
        (100.0, 100.5, 99.5, 100.0, 0)]


def _frame(rows) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(rows), freq="D")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close", "sig"], index=idx)


def _with(bar: int, candle, rows=BASE):
    """Le candele di base con la barra `bar` sostituita (il segnale resta quello della base)."""
    rows = [list(r) for r in rows]
    rows[bar][:4] = candle
    return [tuple(r) for r in rows]


def _run(rows=BASE, **params):
    params.setdefault("fee_bps", 0)
    return FixedSignal(StrategyParams(short_window=1, long_window=2, **params)).backtest(_frame(rows),
                                                                                         bars_per_year=252)


def _trades(res) -> list[tuple]:
    return [(res.equity_curve.index.get_loc(ts) if ts in res.equity_curve.index else ts, side, round(price, 6),
             reason) for ts, side, price, reason in zip(res.trades.index, res.trades["side"], res.trades["price"],
                                                        res.trades["reason"])]


def _mock(period="2y"):
    return generate_mock_ohlcv("SPY", period, "1d")


# ------------------------------------------------------------- Stop e target
def test_stop_hit_exits_at_stop_price():
    res = _run(_with(3, (101.0, 101.0, 94.0, 96.0)), stop_loss_pct=5)
    assert _trades(res) == [(2, "BUY", 100.0, "signal"), (3, "SELL", 95.0, "stop_loss")]
    np.testing.assert_allclose(res.equity_curve.to_numpy(), [10_000, 10_000, 10_100, 9_500, 9_500, 9_500])
    assert list(res.signals["in_market"]) == [0, 0, 1, 0, 0, 0]
    rt = res.round_trips
    assert list(rt["exit_reason"]) == ["stop_loss"] and rt["net_pct"].iloc[0] == pytest.approx(-5.0)
    assert res.metrics["pending_order"] is None
    assert res.metrics["exit_reasons"] == {"signal": 0, "stop_loss": 1, "take_profit": 0, "trailing_stop": 0}


def test_gap_below_stop_exits_at_open():
    res = _run(_with(3, (90.0, 91.0, 89.0, 90.5)), stop_loss_pct=5)
    assert _trades(res)[1] == (3, "SELL", 90.0, "stop_loss")
    assert res.equity_curve.iloc[3] == pytest.approx(9_000)
    assert res.round_trips["mae_pct"].iloc[0] == pytest.approx(-10.0)   # il minimo dopo l'uscita non conta


def test_bar_touching_stop_and_target_takes_the_stop():
    res = _run(_with(3, (101.0, 106.0, 94.0, 100.0)), stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res)[1] == (3, "SELL", 95.0, "stop_loss")


def test_target_hit_exits_at_target():
    res = _run(_with(3, (101.0, 105.0, 100.0, 104.5)), take_profit_pct=4, stop_loss_pct=5)
    assert _trades(res)[1] == (3, "SELL", 104.0, "take_profit")
    assert res.equity_curve.iloc[-1] == pytest.approx(10_400)


def test_gap_above_target_exits_at_open():
    res = _run(_with(3, (107.0, 108.0, 106.0, 107.5)), take_profit_pct=4)
    assert _trades(res)[1] == (3, "SELL", 107.0, "take_profit")


def test_stop_on_entry_bar_is_a_same_bar_round_trip():
    rows = _with(2, (100.0, 100.5, 94.0, 96.0))
    res = _run(rows, stop_loss_pct=5)
    # BUY e SELL sulla stessa barra, BUY prima; poi fuori finché il segnale non si azzera.
    assert _trades(res) == [(2, "BUY", 100.0, "signal"), (2, "SELL", 95.0, "stop_loss")]
    np.testing.assert_allclose(res.equity_curve.to_numpy(), [10_000, 10_000, 9_500, 9_500, 9_500, 9_500])
    assert list(res.signals["in_market"]) == [0, 0, 0, 0, 0, 0]
    rt = res.round_trips.iloc[0]
    assert rt["bars"] == 0 and rt["exit_reason"] == "stop_loss" and rt["status"] == "closed"
    out = res.to_dict()
    assert [t["date"] for t in out["trades"]] == ["2024-01-03", "2024-01-03"]
    assert [t["side"] for t in out["trades"]] == ["BUY", "SELL"]
    # Due commissioni sulla stessa barra; turnover 2.
    paid = _run(rows, stop_loss_pct=5, fee_bps=10)
    assert paid.equity_curve.iloc[2] == pytest.approx(10_000 * 0.95 * (1 - 0.001) ** 2)
    data = _frame(rows)
    sig = data["sig"].shift(1).fillna(0).astype(float)
    path = position_path(data["close"], data["open"], sig, 10, high=data["high"], low=data["low"], stop_loss_pct=5)
    assert path.turnover.iloc[2] == 2 and path.same_bar == {2: 100.0} and path.exit_reason == {2: "stop_loss"}


def test_trailing_uses_highs_up_to_previous_bar():
    # Barra d'ingresso: massimo 110 e minimo 99. Se il suo massimo contasse già, lo stop al 10% (99)
    # scatterebbe sulla barra stessa: invece il picco entra solo dalla barra dopo.
    rows = _with(2, (100.0, 110.0, 99.0, 108.0))
    rows = _with(3, (108.0, 109.0, 98.5, 100.0), rows)
    res = _run(rows, trailing_pct=10)
    assert _trades(res) == [(2, "BUY", 100.0, "signal"), (3, "SELL", 99.0, "trailing_stop")]
    # Senza la barra 3 il trade è ancora aperto: la barra d'ingresso non ha fatto scattare nulla.
    early = _run(rows[:3], trailing_pct=10)
    assert [r[1] for r in _trades(early)] == ["BUY"]


def test_trailing_and_fixed_stop_use_the_tighter_level():
    rows = _with(2, (100.0, 120.0, 99.0, 118.0))
    rows = _with(3, (115.0, 116.0, 107.0, 110.0), rows)
    res = _run(rows, stop_loss_pct=5, trailing_pct=10)          # 108 contro 95: vince il trailing
    assert _trades(res)[1] == (3, "SELL", 108.0, "trailing_stop")
    rows = _with(2, (100.0, 104.0, 99.0, 103.0))
    rows = _with(3, (103.0, 103.5, 97.0, 98.0), rows)
    res = _run(rows, stop_loss_pct=2, trailing_pct=10)          # 98 contro 93,6: vince lo stop fisso
    assert _trades(res)[1] == (3, "SELL", 98.0, "stop_loss")


def test_no_reentry_until_signal_resets():
    rows = [(100, 101, 99, 100, 0), (100, 101, 99, 100, 1), (100, 102, 99, 101, 1), (101, 101, 94, 96, 1),
            (96, 99, 95, 98, 1), (98, 99, 97, 98, 0), (98, 99, 97, 98, 1), (98, 100, 97, 99, 1),
            (99, 100, 98, 99.5, 1)]
    res = _run(rows, stop_loss_pct=5)
    assert _trades(res) == [(2, "BUY", 100.0, "signal"), (3, "SELL", 95.0, "stop_loss"),
                            (7, "BUY", 98.0, "signal")]
    assert list(res.signals["in_market"]) == [0, 0, 1, 0, 0, 0, 0, 1, 1]
    assert list(res.round_trips["exit_reason"].fillna("-")) == ["stop_loss", "-"]
    assert list(res.round_trips["status"]) == ["closed", "open"]


def test_blocked_position_is_not_a_pending_buy():
    rows = [(100, 101, 99, 100, 0), (100, 101, 99, 100, 1), (100, 102, 99, 101, 1), (101, 101, 94, 96, 1),
            (96, 99, 95, 98, 1)]
    res = _run(rows, stop_loss_pct=5)
    assert res.signals["signal"].iloc[-1] == 1 and res.signals["in_market"].iloc[-1] == 0
    assert res.metrics["pending_order"] is None
    data = _frame(rows)
    held = data["sig"].shift(1).fillna(0).astype(float)
    path = position_path(data["close"], data["open"], held, 0, high=data["high"], low=data["low"], stop_loss_pct=5)
    assert path.blocked_at_end
    # Il segnale si azzera e torna a 1 sull'ultima barra: quello sì è un BUY in attesa.
    again = rows[:4] + [(96, 99, 95, 98, 0), (98, 99, 97, 98, 1)]
    assert _run(again, stop_loss_pct=5).metrics["pending_order"] == "BUY"
    # Senza stop il segnale ancora a 1 non è un ordine (la posizione c'è).
    assert _run(rows).metrics["pending_order"] is None


def test_signal_exit_bar_is_not_checked_for_stops():
    # Uscita da segnale all'open della barra 5 (99); il minimo della barra (80) viene dopo la vendita.
    res = _run(_with(5, (99.0, 99.5, 80.0, 81.0)), stop_loss_pct=5)
    assert _trades(res) == [(2, "BUY", 100.0, "signal"), (5, "SELL", 99.0, "signal")]
    assert res.metrics["exit_reasons"]["signal"] == 1


def test_close_execution_checks_the_whole_entry_bar():
    # Con execution="close" si compra al close della barra 1 (100): la barra 2 è tutta in posizione,
    # gap d'apertura compreso. Uscita sulla barra 2: un round trip nella stessa barra di rendimento.
    gap = _run(_with(2, (94.0, 95.0, 93.0, 94.5)), stop_loss_pct=5, execution="close")
    assert _trades(gap) == [(1, "BUY", 100.0, "signal"), (2, "SELL", 94.0, "stop_loss")]
    assert gap.equity_curve.iloc[2] == pytest.approx(9_400) and gap.equity_curve.iloc[-1] == pytest.approx(9_400)
    touch = _run(_with(2, (100.0, 100.5, 94.0, 96.0)), stop_loss_pct=5, execution="close")
    assert _trades(touch)[1] == (2, "SELL", 95.0, "stop_loss")
    assert touch.round_trips["bars"].iloc[0] == 1 and touch.round_trips["exit_reason"].iloc[0] == "stop_loss"
    # Con next_open la stessa barra 2 apre all'open e il gap non c'è: si controllano solo minimo e massimo.
    nxt = _run(_with(2, (94.0, 95.0, 93.0, 94.5)), stop_loss_pct=5)
    assert _trades(nxt) == [(2, "BUY", 94.0, "signal"), (5, "SELL", 100.0, "signal")]


# ------------------------------------------------------------ Look-ahead
@pytest.mark.parametrize("execution", ["next_open", "close"])
def test_stops_are_prefix_invariant(execution):
    data = _mock()
    p = StrategyParams(short_window=5, long_window=20, fee_bps=5, slippage_bps=2, execution=execution,
                       stop_loss_pct=3, take_profit_pct=6, trailing_pct=5)
    full = MovingAverageCrossover(p).backtest(data)
    reasons = set(full.trades["reason"])
    assert {"stop_loss", "take_profit", "trailing_stop", "signal"} <= reasons, reasons
    for t in (40, 97, 160, 233, 301, 377, len(data) - 2):
        part = MovingAverageCrossover(p).backtest(data.iloc[: t + 1])
        np.testing.assert_allclose(part.equity_curve.to_numpy(), full.equity_curve.iloc[: len(part.equity_curve)]
                                   .to_numpy(), rtol=1e-12)
        last = data.index[t]
        expected = full.trades[full.trades.index <= last]
        pd.testing.assert_frame_equal(part.trades, expected)
        np.testing.assert_array_equal(part.signals["in_market"].to_numpy(),
                                      full.signals["in_market"].iloc[: t + 1].to_numpy())


# ------------------------------------------------------------------- Costi
def test_fee_and_slippage_apply_to_stop_exits():
    res = _run(_with(3, (101.0, 101.0, 94.0, 96.0)), stop_loss_pct=5, fee_bps=10, slippage_bps=20)
    c, s = 0.001, 0.002
    p_in = 100 * (1 + s)
    level = p_in * 0.95                                # la percentuale si misura dal prezzo eseguito
    fill = level * (1 - s)
    assert res.trades["price"].iloc[1] == pytest.approx(fill)
    assert res.equity_curve.iloc[3] == pytest.approx(10_000 * fill / p_in * (1 - c) ** 2)
    assert res.round_trips["net_pct"].iloc[0] == pytest.approx((fill / p_in * (1 - c) ** 2 - 1) * 100)
    assert res.round_trips["pnl"].iloc[0] == pytest.approx(res.equity_curve.iloc[-1] - 10_000)
    # Anche il target paga slippage e commissione.
    tgt = _run(_with(3, (101.0, 105.0, 100.0, 104.5)), take_profit_pct=4, fee_bps=10, slippage_bps=20)
    assert tgt.trades["price"].iloc[1] == pytest.approx(p_in * 1.04 * (1 - s))


# ---------------------------------------------------------- Predefiniti
def test_defaults_leave_results_bit_identical(monkeypatch):
    # La serie mock finisce «adesso»: orologio fermo, così i valori di riferimento non dipendono dal giorno.
    monkeypatch.setattr(df_mod, "utc_now", lambda: pd.Timestamp("2026-11-27 13:37:11"))
    data = _mock()
    for execution in ("next_open", "close"):
        base = StrategyParams(short_window=10, long_window=30, fee_bps=5, slippage_bps=3, execution=execution)
        a = MovingAverageCrossover(base).backtest(data)
        b = MovingAverageCrossover(replace(base, stop_loss_pct=None, take_profit_pct=None,
                                           trailing_pct=None)).backtest(data)
        assert (a.equity_curve.to_numpy() == b.equity_curve.to_numpy()).all() and a.metrics == b.metrics
        assert "exit_reasons" not in a.metrics
        assert set(a.trades["reason"]) == {"signal"}
    # Valore di riferimento del commit 8ce7446 (prima dei punti 13 e 37). Scritto a mano, quindi non
    # bit per bit: l'ultima cifra dipende dalla macchina (CPU e somme NumPy; in CI una esecuzione su
    # 3.10 ha dato ...713 invece di ...7135). 1e-12 relativo vuol dire meno di 1e-8 su ~11 000: un
    # cambio vero del backtest resta ben fuori. Il confronto a contro b qui sopra resta esatto.
    ref = MovingAverageCrossover(StrategyParams(short_window=10, long_window=30)).backtest(data)
    assert math.isclose(float(ref.equity_curve.iloc[-1]), 10982.278173597135, rel_tol=1e-12, abs_tol=0.0)
    # Senza stop high e low non servono, e position_returns resta quello di prima.
    no_hl = data[["open", "close"]]
    assert MovingAverageCrossover(StrategyParams(short_window=10, long_window=30)).backtest(no_hl).metrics[
        "final_equity"] == ref.metrics["final_equity"]
    held = pd.Series((np.arange(len(data)) % 7 > 2).astype(float), index=data.index)
    held.iloc[0] = 0
    r1, t1, p1 = position_returns(data["close"], data["open"], held, 5, "next_open", 3)
    path = position_path(data["close"], data["open"], held, 5, "next_open", 3)
    assert (r1.to_numpy() == path.returns.to_numpy()).all() and (p1.to_numpy() == path.price.to_numpy()).all()
    assert (t1.to_numpy() == path.turnover.to_numpy()).all() and (path.held.to_numpy() == held.to_numpy()).all()
    assert path.exit_reason == {} and path.same_bar == {} and not path.blocked_at_end


def test_stops_need_high_and_low():
    data = _frame(BASE)[["open", "close", "sig"]]
    with pytest.raises(ValueError, match="high"):
        FixedSignal(StrategyParams(short_window=1, long_window=2, stop_loss_pct=5)).backtest(data)
    held = data["sig"].shift(1).fillna(0).astype(float)
    with pytest.raises(ValueError):
        position_path(data["close"], data["open"], held, 0, trailing_pct=5)


@pytest.mark.parametrize("name,bad", [
    ("stop_loss_pct", 0), ("stop_loss_pct", -1), ("stop_loss_pct", 100), ("stop_loss_pct", float("nan")),
    ("take_profit_pct", 0), ("take_profit_pct", 1000.5), ("take_profit_pct", float("inf")),
    ("trailing_pct", 0), ("trailing_pct", 100), ("trailing_pct", -3), ("trailing_pct", float("nan")),
])
def test_invalid_stop_values_raise(name, bad):
    with pytest.raises(ValueError, match=name):
        StrategyParams(**{name: bad})
    with pytest.raises(ValueError, match=name):
        RsiMacdParams(**{name: bad})


def test_valid_stop_values_are_accepted():
    p = StrategyParams(stop_loss_pct=99.9, take_profit_pct=1000, trailing_pct=0.1)
    assert (p.stop_loss_pct, p.take_profit_pct, p.trailing_pct) == (99.9, 1000, 0.1)
    d = StrategyParams()
    assert d.stop_loss_pct is None and d.take_profit_pct is None and d.trailing_pct is None


def test_nan_high_low_fall_back_to_open_close():
    # Massimo e minimo mancanti: si usano max(open, close) e min(open, close).
    res = _run(_with(3, (101.0, float("nan"), float("nan"), 94.0)), stop_loss_pct=5)
    assert _trades(res)[1] == (3, "SELL", 95.0, "stop_loss")
    calm = _run(_with(3, (101.0, float("nan"), float("nan"), 100.0)), stop_loss_pct=5)
    assert [t[3] for t in _trades(calm)] == ["signal", "signal"]


# ------------------------------------------------------------- Metriche
def test_exit_reasons_counted_in_metrics():
    data = _mock()
    p = StrategyParams(short_window=5, long_window=20, stop_loss_pct=3, take_profit_pct=6, trailing_pct=5)
    res = MovingAverageCrossover(p).backtest(data)
    counts = res.metrics["exit_reasons"]
    assert set(counts) == set(REASONS) and all(isinstance(v, int) for v in counts.values())
    closed = res.round_trips[res.round_trips["status"] == "closed"]
    assert sum(counts.values()) == len(closed) == res.metrics["round_trips"]
    assert counts == {r: int((closed["exit_reason"] == r).sum()) for r in REASONS}
    out = res.to_dict()
    assert out["metrics"]["exit_reasons"] == counts
    assert set(out["trades"][0]) == {"date", "side", "price"}
    assert {r["exit_reason"] for r in out["round_trips"]} <= set(REASONS) | {None}
    assert out["round_trips"][-1]["exit_reason"] is None or out["round_trips"][-1]["status"] == "closed"


def test_cost_sensitivity_keeps_stops():
    data = _mock()
    p = StrategyParams(short_window=5, long_window=20, stop_loss_pct=3, take_profit_pct=6, trailing_pct=5)
    rows = cost_sensitivity(MovingAverageCrossover(p), data)["rows"]
    plain = cost_sensitivity(MovingAverageCrossover(replace(p, stop_loss_pct=None, take_profit_pct=None,
                                                            trailing_pct=None)), data)["rows"]
    m = MovingAverageCrossover(p).backtest(data).metrics
    assert rows[0]["total_return_pct"] == m["total_return_pct"] and rows[0]["num_trades"] == m["num_trades"]
    assert [r["total_return_pct"] for r in rows] != [r["total_return_pct"] for r in plain]


def test_grid_with_stops_matches_loop():
    data = _mock()
    base = StrategyParams(fee_bps=5, slippage_bps=5, stop_loss_pct=4, trailing_pct=6)
    shorts, longs = [5, 10], [20, 50]
    fast = sma_grid_vectorized(data, shorts, longs, base, bars_per_year=252)
    slow = grid_search(MovingAverageCrossover, data, {"short_window": shorts, "long_window": longs}, base,
                       bars_per_year=252)
    assert len(fast) == 4 and fast == slow
    plain = sma_grid_vectorized(data, shorts, longs, replace(base, stop_loss_pct=None, trailing_pct=None),
                                bars_per_year=252)
    assert [r["metrics"] for r in plain] != [r["metrics"] for r in fast]


def test_window_returns_applies_stops():
    data = _mock()
    p = StrategyParams(short_window=5, long_window=20, fee_bps=5, slippage_bps=2,
                       stop_loss_pct=2, take_profit_pct=6, trailing_pct=4)
    start, stop = 100, 400
    w = window_returns(MovingAverageCrossover(p), data, start, stop)
    # Stessi rendimenti del backtest sugli stessi dati e dalla stessa barra, tranne la liquidazione finale.
    bt = MovingAverageCrossover(p).backtest(data.iloc[:stop], start=data.index[start])
    ret = bt.equity_curve.pct_change().fillna(0.0)
    np.testing.assert_allclose(w.returns.to_numpy()[:-1], ret.to_numpy()[:-1], rtol=1e-10, atol=1e-14)
    assert (w.positions.to_numpy() == bt.signals["in_market"].iloc[start:stop].to_numpy()).all()
    # I trade della finestra sono quelli del backtest (più la liquidazione, se la posizione è aperta).
    wt = _window_trades(w)
    n = len(bt.trades)
    assert list(wt["side"])[:n] == list(bt.trades["side"]) and list(wt["reason"])[:n] == list(bt.trades["reason"])
    np.testing.assert_allclose(wt["price"].to_numpy()[:n], bt.trades["price"].to_numpy())
    assert {"stop_loss", "trailing_stop"} <= set(wt["reason"])
    m, _ = _window_metrics(MovingAverageCrossover(p), data, start, stop, 252)
    plain, _ = _window_metrics(MovingAverageCrossover(replace(p, stop_loss_pct=None, take_profit_pct=None,
                                                              trailing_pct=None)), data, start, stop, 252)
    assert m["total_return_pct"] != plain["total_return_pct"]


def test_rsi_macd_accepts_stops():
    data = generate_mock_ohlcv("BTC-USD", "5y", "1d")
    p = RsiMacdParams(stop_loss_pct=4, take_profit_pct=8, trailing_pct=6)
    res = RsiMacdFuzzy(p).backtest(data)
    plain = RsiMacdFuzzy(RsiMacdParams()).backtest(data)
    assert set(res.metrics["exit_reasons"]) == set(REASONS)
    assert sum(v for k, v in res.metrics["exit_reasons"].items() if k != "signal") > 0
    assert res.metrics["total_return_pct"] != plain.metrics["total_return_pct"]
    assert res.metrics["params"]["stop_loss_pct"] == 4


def test_stops_with_partial_size_keep_pnl_equal_to_equity_change():
    data = _mock()
    for execution in ("next_open", "close"):
        p = StrategyParams(short_window=5, long_window=20, fee_bps=7, slippage_bps=3, execution=execution,
                           stop_loss_pct=1, take_profit_pct=3, trailing_pct=2, position_size_pct=45)
        res = MovingAverageCrossover(p).backtest(data)
        rt = res.round_trips
        same_bar = rt[(rt["bars"] == (0 if execution == "next_open" else 1)) & (rt["exit_reason"] != "signal")]
        assert len(same_bar) > 0 and res.metrics["exit_reasons"]["stop_loss"] > 0
        assert rt["pnl"].sum() == pytest.approx(res.equity_curve.iloc[-1] - p.initial_capital, rel=1e-9)
        cash = p.initial_capital + rt["pnl"].cumsum().shift(1, fill_value=0.0)
        np.testing.assert_allclose(rt["quantity"] * rt["entry_price"] / (1 - 7e-4), cash * 0.45, rtol=1e-9)


# ------------------------------------------- Correzioni dopo QA e revisione
def _flat(n, o=100.0, h=100.05, l=99.9, c=100.0, sig=(0, 1, 1, 1)):
    return [(o, h, l, c, s) for s in sig[:n]]


@pytest.mark.parametrize("kw", [{"stop_loss_pct": 0.1}, {"trailing_pct": 0.1}])
def test_entry_bar_stop_above_the_open_exits_at_the_open(kw):
    # Candela del QA: slippage 20 bps, stop 0,1% -> livello P_in·(1 − 0,001) = 100,0998 sopra l'open (e il
    # massimo 100,05). Il prezzo di livello non è mai stato scambiato: si esce all'open, come con `close`.
    rows = _flat(4)
    nxt = _run(rows, slippage_bps=20, **kw)
    cls = _run(rows, slippage_bps=20, execution="close", **kw)
    for res in (nxt, cls):
        rt = res.round_trips.iloc[0]
        assert rt["exit_price"] == pytest.approx(100.0 * (1 - 0.002))
        assert rt["exit_price"] <= 100.05 and rt["exit_reason"] in ("stop_loss", "trailing_stop")
    assert nxt.equity_curve.iloc[-1] == pytest.approx(cls.equity_curve.iloc[-1])
    assert nxt.equity_curve.iloc[-1] == pytest.approx(10_000 * 100 * 0.998 / 100.2)


def test_entry_bar_stop_with_large_slippage_reviewer_case():
    # Candela del Reviewer: O=100, H=101, L=99, slippage 500 bps, stop 1% -> livello 103,95 > massimo.
    rows = _flat(4, o=100.0, h=101.0, l=99.0, c=100.0)
    res = _run(rows, slippage_bps=500, stop_loss_pct=1)
    assert _trades(res) == [(2, "BUY", 105.0, "signal"), (2, "SELL", 95.0, "stop_loss")]
    # Livello sotto l'open: resta lo stop al livello (nessun cambio).
    ok = _run(_with(2, (100.0, 100.5, 94.0, 96.0)), slippage_bps=20, stop_loss_pct=5)
    assert ok.trades["price"].iloc[1] == pytest.approx(100.2 * 0.95 * 0.998)


def test_same_bar_exit_with_slippage():
    res = _run(_with(2, (100.0, 100.5, 94.0, 96.0)), stop_loss_pct=5, slippage_bps=20, fee_bps=10)
    p_in, fill = 100 * 1.002, 100 * 1.002 * 0.95 * 0.998
    assert [(t[0], t[1]) for t in _trades(res)] == [(2, "BUY"), (2, "SELL")]
    assert res.trades["price"].tolist() == pytest.approx([p_in, fill])
    assert res.equity_curve.iloc[2] == pytest.approx(10_000 * fill / p_in * (1 - 0.001) ** 2)
    assert res.round_trips["pnl"].iloc[0] == pytest.approx(res.equity_curve.iloc[-1] - 10_000)


def test_close_execution_protective_exit_is_dated_on_its_own_bar():
    # Con `close` gli ordini da segnale hanno la data della barra del segnale; l'uscita protettiva
    # (qui non nella barra d'ingresso) quella della barra in cui avviene.
    res = _run(_with(3, (101.0, 101.0, 94.0, 96.0)), stop_loss_pct=5, execution="close")
    assert _trades(res) == [(1, "BUY", 100.0, "signal"), (3, "SELL", 95.0, "stop_loss")]
    assert res.round_trips["bars"].iloc[0] == 2
    plain = _run(_with(3, (101.0, 101.0, 96.0, 96.0)), stop_loss_pct=5, execution="close")
    # Uscita da segnale eseguita sulla barra 5: con `close` ha la data della barra del segnale (4).
    assert _trades(plain)[1][0] == 4 and _trades(plain)[1][3] == "signal"


def test_close_execution_mae_mfe_stop_at_the_exit_price():
    # Gap a 90 sulla barra 3, poi il minimo va a 85: dopo l'uscita non conta (MAE −10%, non −15%).
    res = _run(_with(3, (90.0, 91.0, 85.0, 86.0)), stop_loss_pct=5, execution="close")
    rt = res.round_trips.iloc[0]
    assert rt["exit_price"] == 90.0
    assert rt["mae_pct"] == pytest.approx(-10.0) and rt["mfe_pct"] == pytest.approx(2.0)   # massimo 102 della barra 2


def test_nan_high_uses_max_of_open_and_close_for_the_trailing_peak():
    # Barra 2 (ingresso) senza massimo e minimo, open 100 > close 99,5 -> massimo = open; barra 3
    # senza massimo, open 108 > close 103 -> massimo 108 (non il close): trailing 5% dalla barra 4 = 102,6.
    rows = [(100, 101, 99, 100, 0), (100, 101, 99, 100, 1), (100, np.nan, np.nan, 99.5, 1),
            (108, np.nan, 102.9, 103, 1), (103, 103.5, 102.0, 102.5, 1), (102.5, 103, 102, 102.5, 0)]
    res = _run(rows, trailing_pct=5)
    assert _trades(res)[1] == (4, "SELL", pytest.approx(102.6), "trailing_stop")
    # Minimo mancante con open < close: vale l'open, e un open sotto lo stop è un gap (uscita all'open).
    gap = _run(_with(3, (94.0, np.nan, np.nan, 101.0)), stop_loss_pct=5)
    assert _trades(gap)[1] == (3, "SELL", 94.0, "stop_loss")
    calm = _run(_with(3, (96.0, np.nan, np.nan, 101.0)), stop_loss_pct=5)
    assert [t[3] for t in _trades(calm)] == ["signal", "signal"]


def test_missing_open_uses_previous_close_in_the_gap_check():
    # Trailing 10% dal massimo 120 della barra 2 -> livello 108 sulla barra 3, che non ha open: vale il
    # close precedente (100), sotto il livello, quindi è un gap e si esce a 100, non a 108.
    rows = _with(2, (100.0, 120.0, 99.0, 100.0))
    rows = _with(3, (np.nan, 101.0, 99.0, 100.5), rows)
    res = _run(rows, trailing_pct=10)
    assert _trades(res)[1] == (3, "SELL", 100.0, "trailing_stop")


def test_trailing_starts_from_the_executed_entry_price():
    # Slippage 1%: P_in = 101 (non l'open 100). Trailing 2% -> 98,98 (da R sarebbe 98,0): il minimo 98,5 lo tocca.
    rows = _with(2, (100.0, 100.5, 99.0, 100.0))
    rows = _with(3, (100.0, 100.2, 98.5, 99.0), rows)
    res = _run(rows, trailing_pct=2, slippage_bps=100)
    assert res.trades["reason"].iloc[1] == "trailing_stop"
    assert res.trades["price"].iloc[1] == pytest.approx(101 * 0.98 * 0.99)


def test_exit_reasons_do_not_count_the_open_trade():
    rows = [(100, 101, 99, 100, 0), (100, 101, 99, 100, 1), (100, 102, 99, 101, 1), (101, 101, 94, 96, 1),
            (96, 99, 95, 98, 1), (98, 99, 97, 98, 0), (98, 99, 97, 98, 1), (98, 100, 97, 99, 1),
            (99, 100, 98, 99.5, 1)]
    res = _run(rows, stop_loss_pct=5)
    assert len(res.round_trips) == 2 and res.round_trips["status"].iloc[-1] == "open"
    assert res.metrics["exit_reasons"] == {"signal": 0, "stop_loss": 1, "take_profit": 0, "trailing_stop": 0}


def test_window_returns_with_stops_size_and_same_bar():
    data = _mock()
    p = StrategyParams(short_window=5, long_window=20, fee_bps=7, slippage_bps=3,
                       stop_loss_pct=1, take_profit_pct=3, trailing_pct=2, position_size_pct=45)
    start, stop = 60, 450
    w = window_returns(MovingAverageCrossover(p), data, start, stop)
    assert len(w.same_bar) > 0
    bt = MovingAverageCrossover(p).backtest(data.iloc[:stop], start=data.index[start])
    ret = bt.equity_curve.pct_change().fillna(0.0)
    np.testing.assert_allclose(w.returns.to_numpy()[:-1], ret.to_numpy()[:-1], rtol=1e-10, atol=1e-14)
    wt = _window_trades(w)
    n = len(bt.trades)
    assert list(wt["side"])[:n] == list(bt.trades["side"]) and list(wt["reason"])[:n] == list(bt.trades["reason"])


# ----------------------------------------- Griglia e genetico senza high/low
def test_search_with_stops_needs_high_and_low():
    from strategy.optimization import genetic_search

    data = _mock()[["open", "close"]]
    base = StrategyParams(stop_loss_pct=3)
    grid = {"short_window": [5, 10], "long_window": [20, 50]}
    with pytest.raises(ValueError, match="high"):
        grid_search(MovingAverageCrossover, data, grid, base)
    with pytest.raises(ValueError, match="high"):
        sma_grid_vectorized(data, [5, 10], [20, 50], base)
    with pytest.raises(ValueError, match="high"):
        genetic_search(MovingAverageCrossover, data, {"short_window": (5, 10), "long_window": (20, 50)}, base,
                       population=4, generations=1)
    # Stop solo nello spazio dei parametri.
    with pytest.raises(ValueError, match="high"):
        grid_search(MovingAverageCrossover, data, {**grid, "trailing_pct": [None, 5]}, StrategyParams())
    with pytest.raises(ValueError, match="high"):
        genetic_search(MovingAverageCrossover, data, {"short_window": (5, 10), "take_profit_pct": (2, 8)},
                       StrategyParams(), population=4, generations=1)
    # Senza stop i dati senza high/low vanno bene come prima.
    assert len(grid_search(MovingAverageCrossover, data, grid, StrategyParams())) == 4
    assert len(grid_search(MovingAverageCrossover, data, {**grid, "trailing_pct": [None]}, StrategyParams())) == 4


# ----------------------------------------------- Secondo giro di revisione
def test_entry_bar_take_profit_is_not_capped_at_the_open():
    # Il limite all'open vale solo per stop e trailing: il target sulla barra d'ingresso resta al target.
    res = _run(_with(2, (100.0, 105.0, 99.9, 104.0)), take_profit_pct=4)
    assert _trades(res) == [(2, "BUY", 100.0, "signal"), (2, "SELL", 104.0, "take_profit")]


def test_entry_bar_nan_low_uses_min_of_open_and_close():
    # O=100, C=101, massimo e minimo mancanti -> minimo = 100. Slippage 20 bps, stop 0,1%: livello
    # 100,0998 sopra l'open, toccato dal minimo 100 -> uscita all'open (non al livello).
    res = _run(_with(2, (100.0, np.nan, np.nan, 101.0), _flat(4)), slippage_bps=20, stop_loss_pct=0.1)
    rt = res.round_trips.iloc[0]
    assert rt["exit_reason"] == "stop_loss" and rt["bars"] == 0
    assert rt["exit_price"] == pytest.approx(100.0 * (1 - 0.002))


def test_grid_that_turns_stops_off_does_not_need_high_and_low():
    from strategy.optimization import genetic_search

    data = _mock()[["open", "close"]]
    base = StrategyParams(stop_loss_pct=3)
    grid = {"short_window": [5, 10], "long_window": [20, 50]}
    # La griglia spegne lo stop della base: nessun candidato ha stop, i dati senza high/low vanno bene.
    off = grid_search(MovingAverageCrossover, data, {**grid, "stop_loss_pct": [None]}, base)
    assert len(off) == 4
    plain = grid_search(MovingAverageCrossover, data, grid, StrategyParams())
    assert [(r["score"], r["metrics"]) for r in off] == [(r["score"], r["metrics"]) for r in plain]
    assert all(r["parameters"]["stop_loss_pct"] is None for r in off)
    # Basta un valore attivo nella griglia (o nella base, per le chiavi che la griglia non tocca) per l'errore.
    with pytest.raises(ValueError, match="high"):
        grid_search(MovingAverageCrossover, data, {**grid, "stop_loss_pct": [None, 2]}, base)
    with pytest.raises(ValueError, match="high"):
        grid_search(MovingAverageCrossover, data, {**grid, "stop_loss_pct": [None]},
                    replace(base, trailing_pct=5))
    # Genetico: chiavi dello spazio più quelle della base che lo spazio non sovrascrive.
    with pytest.raises(ValueError, match="high"):
        genetic_search(MovingAverageCrossover, data, {"short_window": (5, 10)}, base, population=4, generations=1)
    ok = genetic_search(MovingAverageCrossover, data, {"short_window": (5, 10)}, StrategyParams(long_window=30),
                        population=4, generations=1)
    assert ok["best"]["parameters"]
