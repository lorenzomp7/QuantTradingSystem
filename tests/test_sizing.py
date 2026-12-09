"""Dimensionamento parziale della posizione nel backtest, come `_buy_quantity` del bot (punto 13 del Piano)."""

import math
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

import utils.data_fetcher as df_mod
from config import Settings
from core.engine import TradingEngine
from execution.broker import PaperBroker
from strategy.optimization import grid_search, sma_grid_vectorized
from strategy.quant_model import (
    MovingAverageCrossover,
    StrategyParams,
    position_returns,
    scale_exposure,
)
from strategy.research import window_returns
from strategy.rsi_macd import RsiMacdParams
from tests.conftest import CLOSE, OPEN, SIGNAL, FixedSignal
from utils.data_fetcher import MarketDataFetcher, generate_mock_ohlcv


def _frame(open_=OPEN, close=CLOSE, signal=SIGNAL) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(close), freq="D")
    return pd.DataFrame({"open": np.asarray(open_, dtype=float), "close": np.asarray(close, dtype=float),
                         "sig": signal}, index=idx)


def _run(data=None, **params):
    params.setdefault("fee_bps", 0)
    data = _frame() if data is None else data
    return FixedSignal(StrategyParams(short_window=1, long_window=2, **params)).backtest(data, bars_per_year=252)


def _mock(period="2y"):
    return generate_mock_ohlcv("SPY", period, "1d")


# ------------------------------------------------------------ Controllo a mano
def test_half_size_halves_entry_bar_return_and_trade_pnl():
    full, half = _run(), _run(position_size_pct=50)
    r_full = full.equity_curve.pct_change()
    r_half = half.equity_curve.pct_change()
    # Barra d'ingresso (3): tutta la cassa contro metà della cassa.
    assert r_full.iloc[3] == pytest.approx(12 / 11 - 1)
    assert r_half.iloc[3] == pytest.approx((12 / 11 - 1) / 2)
    # Primo trade: stesso rendimento sul capitale investito, metà quantità, metà PnL.
    a, b = full.round_trips.iloc[0], half.round_trips.iloc[0]
    assert b["net_pct"] == a["net_pct"] and b["gross_pct"] == a["gross_pct"]
    assert b["quantity"] == pytest.approx(a["quantity"] / 2)
    assert b["pnl"] == pytest.approx(a["pnl"] / 2)
    assert b["fees"] == pytest.approx(a["fees"] / 2)


def test_partial_size_matches_hand_computed_equity():
    res = _run(position_size_pct=50)
    # Trade 1: ingresso a 11 (barra 3), uscita a 12 (barra 5). Trade 2: ingresso a 9,5 (barra 7).
    after_first = 10_000 * (0.5 + 0.5 * 12 / 11)
    expected = [10_000, 10_000, 10_000,
                10_000 * (0.5 + 0.5 * 12 / 11),
                10_000 * (0.5 + 0.5 * 12.5 / 11),
                after_first, after_first,
                after_first * (0.5 + 0.5 * 10 / 9.5)]
    np.testing.assert_allclose(res.equity_curve.to_numpy(), expected, rtol=1e-12)
    # Nessun ribilanciamento: sulla seconda barra del trade la quota investita non è più il 50%.
    r = res.equity_curve.pct_change()
    assert r.iloc[4] != pytest.approx(0.5 * (12.5 / 12 - 1))
    assert res.metrics["params"]["position_size_pct"] == 50
    # Il Buy & Hold resta al 100% del capitale.
    np.testing.assert_array_equal(res.benchmark_curve.to_numpy(), _run().benchmark_curve.to_numpy())


def test_scale_exposure_by_hand():
    r = np.array([0.0, 0.10, -0.05, 0.0, 0.20, 0.0])
    entry = np.array([False, True, False, False, True, False])
    out = scale_exposure(r, entry, 0.25)
    level = np.cumprod(1 + out)
    first = 0.75 + 0.25 * 1.10 * 0.95
    np.testing.assert_allclose(level, [1, 0.75 + 0.25 * 1.10, first, first, first * (0.75 + 0.25 * 1.20),
                                       first * (0.75 + 0.25 * 1.20)], rtol=1e-12)
    np.testing.assert_allclose(scale_exposure(r, entry, 1.0), r, rtol=1e-12)
    for bad in (0.0, -0.1, 1.5, float("nan")):
        with pytest.raises(ValueError):
            scale_exposure(r, entry, bad)


def test_sum_of_pnl_equals_equity_change_with_partial_size():
    data = _mock()
    for size, fee, slip in ((40, 7, 0), (65, 5, 5), (100, 5, 5)):
        p = StrategyParams(short_window=5, long_window=20, fee_bps=fee, slippage_bps=slip, position_size_pct=size)
        res = MovingAverageCrossover(p).backtest(data)
        rt = res.round_trips
        assert len(rt) >= 5
        assert rt["pnl"].sum() == pytest.approx(res.equity_curve.iloc[-1] - p.initial_capital, rel=1e-9)
        # Quantità × prezzo d'ingresso + commissione = quota investita della cassa prima dell'ingresso.
        cash = p.initial_capital + rt["pnl"].cumsum().shift(1, fill_value=0.0)
        c = fee / 10_000
        np.testing.assert_allclose(rt["quantity"] * rt["entry_price"] / (1 - c), cash * size / 100, rtol=1e-9)


def test_full_size_is_bit_identical(monkeypatch):
    # La serie mock finisce «adesso»: orologio fermo, così i valori di riferimento non dipendono dal giorno.
    monkeypatch.setattr(df_mod, "utc_now", lambda: pd.Timestamp("2026-11-27 13:37:11"))
    data = _mock()
    for execution in ("next_open", "close"):
        base = StrategyParams(short_window=10, long_window=30, fee_bps=5, slippage_bps=3, execution=execution)
        a = MovingAverageCrossover(base).backtest(data)
        b = MovingAverageCrossover(replace(base, position_size_pct=100.0)).backtest(data)
        assert (a.equity_curve.to_numpy() == b.equity_curve.to_numpy()).all()
        assert a.metrics == b.metrics
        assert a.round_trips.equals(b.round_trips) and a.trades.equals(b.trades)
    # Valori di riferimento presi prima della modifica (commit 8ce7446). Bit per bit vale solo il
    # confronto a contro b qui sopra, nello stesso processo; questi numeri scritti a mano vanno
    # confrontati entro 1e-12 relativo, perché l'ultima cifra dipende dalla macchina (CPU e somme
    # NumPy: in CI una esecuzione su 3.10 ha dato ...713 invece di ...7135). Un cambio vero del
    # backtest sposta l'equity ben più di 1e-8 su ~11 000.
    ref = MovingAverageCrossover(StrategyParams(short_window=10, long_window=30)).backtest(data)
    assert ref.metrics["params"]["position_size_pct"] == 100.0
    assert math.isclose(float(ref.equity_curve.iloc[-1]), REFERENCE_FINAL_EQUITY, rel_tol=1e-12, abs_tol=0.0)
    assert math.isclose(float(ref.round_trips["pnl"].sum()), REFERENCE_PNL_SUM, rel_tol=1e-12, abs_tol=0.0)


# Calcolati sul commit 8ce7446 (prima del punto 13) con lo stesso codice del test qui sopra.
REFERENCE_FINAL_EQUITY = 10982.278173597135
REFERENCE_PNL_SUM = 982.2781735971325


# ---------------------------------------------------------------- Come il bot
@pytest.mark.parametrize("size,fee,slip", [(50, 5, 0), (40, 10, 5), (100, 25, 10), (12.5, 0, 0)])
def test_partial_size_matches_bot_quantity(size, fee, slip):
    res = _run(position_size_pct=size, fee_bps=fee, slippage_bps=slip, initial_capital=10_000)
    quantity = res.round_trips["quantity"].iloc[0]
    # Il bot compra al prezzo di riferimento della stessa barra (open 11) con la stessa cassa.
    cfg = replace(Settings(), data_source="mock", position_size_pct=float(size), trade_quantity=0.0,
                  fee_bps=float(fee), slippage_bps=float(slip))
    broker = PaperBroker(initial_cash=10_000, fee_bps=fee, slippage_bps=slip)
    engine = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=broker)
    bot = engine._buy_quantity(11.0)
    c = fee / 10_000
    # Il backtest toglie la commissione dal controvalore (1 − c), il bot divide per (1 + c): differenza c².
    assert abs(quantity - bot) <= bot * c ** 2 + 1e-6 + 1e-9
    assert quantity == pytest.approx(10_000 * size / 100 * (1 - c) / (11.0 * (1 + slip / 10_000)))
    broker.submit_order("X", "BUY", bot, 11.0)
    # Cassa rimasta: la quota non investita (più gli spiccioli dell'arrotondamento a 6 decimali).
    assert broker.cash == pytest.approx(10_000 * (1 - size / 100), abs=0.01)


# --------------------------------------------------------------- Look-ahead
def test_partial_size_has_no_lookahead():
    data = _mock()
    p = StrategyParams(short_window=5, long_window=20, fee_bps=5, slippage_bps=2, position_size_pct=35)
    full = MovingAverageCrossover(p).backtest(data).equity_curve
    for t in (60, 137, 250, len(data) - 2):
        part = MovingAverageCrossover(p).backtest(data.iloc[: t + 1]).equity_curve
        np.testing.assert_allclose(part.to_numpy(), full.iloc[: len(part)].to_numpy(), rtol=1e-12)
    # Serie sempre crescente: la barra del segnale (prima dell'ingresso) non guadagna nulla.
    up = pd.DataFrame({"open": np.linspace(10, 20, 11), "close": np.linspace(10.5, 20.5, 11),
                       "sig": [0, 0, 1, 1, 1, 1, 1, 1, 1, 1, 1]},
                      index=pd.date_range("2024-01-01", periods=11, freq="D"))
    eq = _run(up, position_size_pct=50).equity_curve
    assert eq.iloc[2] == 10_000 and eq.iloc[3] > 10_000


# -------------------------------------------------------------------- Costi
def test_fee_lowers_return_with_partial_size():
    data = _mock()
    free = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20, fee_bps=0,
                                                 position_size_pct=50)).backtest(data)
    paid = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20, fee_bps=20,
                                                 position_size_pct=50)).backtest(data)
    assert paid.metrics["num_trades"] == free.metrics["num_trades"] > 4
    assert paid.equity_curve.iloc[-1] < free.equity_curve.iloc[-1]
    # La commissione d'ingresso si paga sulla quota investita: w · E · c.
    res = _run(position_size_pct=50, fee_bps=100)
    c = 0.01
    assert res.equity_curve.iloc[3] == pytest.approx(10_000 * (0.5 + 0.5 * 12 / 11 * (1 - c)))
    assert res.round_trips["fees"].iloc[0] == pytest.approx(5_000 * c + 5_000 * (1 - c) / 11 * 12 * c)


# ---------------------------------------------------------------- Parametri
@pytest.mark.parametrize("bad", [0, -1, 101, float("nan"), float("inf")])
def test_invalid_position_size_raises(bad):
    with pytest.raises(ValueError):
        StrategyParams(position_size_pct=bad)
    with pytest.raises(ValueError):
        RsiMacdParams(position_size_pct=bad)


def test_valid_position_sizes_are_accepted():
    for ok in (0.01, 1, 50, 100, 100.0):
        assert StrategyParams(position_size_pct=ok).position_size_pct == ok
        assert RsiMacdParams(position_size_pct=ok).position_size_pct == ok
    assert StrategyParams().position_size_pct == 100.0 and RsiMacdParams().position_size_pct == 100.0


# ------------------------------------------------------- Griglia e finestre
def test_grid_with_partial_size_matches_loop():
    data = _mock()
    base = StrategyParams(fee_bps=5, slippage_bps=5, position_size_pct=30)
    shorts, longs = [5, 10, 20], [20, 50, 100]
    fast = sma_grid_vectorized(data, shorts, longs, base, bars_per_year=252)
    slow = grid_search(MovingAverageCrossover, data, {"short_window": shorts, "long_window": longs}, base,
                       bars_per_year=252)
    assert len(fast) == len(slow) == 8
    assert [r["parameters"] for r in fast] == [r["parameters"] for r in slow]
    assert [r["metrics"] for r in fast] == [r["metrics"] for r in slow]
    # E il dimensionamento conta davvero: al 100% i risultati sono altri.
    whole = sma_grid_vectorized(data, shorts, longs, replace(base, position_size_pct=100.0), bars_per_year=252)
    by_pair = {tuple(r["parameters"].values()): r["metrics"]["total_return_pct"] for r in whole}
    assert any(by_pair[tuple(r["parameters"].values())] != r["metrics"]["total_return_pct"] for r in fast)
    start = str(data.index[150].date())
    assert sma_grid_vectorized(data, shorts, longs, base, start=start) == grid_search(
        MovingAverageCrossover, data, {"short_window": shorts, "long_window": longs}, base, start=start)


def test_window_returns_scales_with_size():
    data = _mock()
    full_p = StrategyParams(short_window=5, long_window=20, fee_bps=5, slippage_bps=5)
    full = window_returns(MovingAverageCrossover(full_p), data, 100, 300)
    half = window_returns(MovingAverageCrossover(replace(full_p, position_size_pct=50)), data, 100, 300)
    assert (half.positions == full.positions).all() and (half.turnover == full.turnover).all()
    entries = np.flatnonzero((full.positions.diff().fillna(full.positions) > 0).to_numpy())
    assert len(entries) >= 2
    # Stessa formula del backtest: metà della cassa a ogni ingresso, liquidazione finale compresa.
    expected = scale_exposure(full.returns.to_numpy(), (full.positions.diff().fillna(full.positions) > 0).to_numpy(),
                              0.5)
    np.testing.assert_allclose(half.returns.to_numpy(), expected, rtol=1e-12)
    first = entries[0]
    assert half.returns.iloc[first] == pytest.approx(full.returns.iloc[first] / 2)
    assert 0 < abs((1 + half.returns).prod() - 1) < abs((1 + full.returns).prod() - 1)
    # Al 100% la finestra è quella di prima, al bit.
    again = window_returns(MovingAverageCrossover(replace(full_p, position_size_pct=100.0)), data, 100, 300)
    assert (again.returns.to_numpy() == full.returns.to_numpy()).all()


def test_scale_exposure_keeps_precision_with_extreme_costs():
    # Caso del QA: 20.000 barre, SMA 2/3, fee e slippage 500 bps, quota 1%. Il prodotto dei rendimenti al
    # 100% su tutta la serie scende sotto 1e-308; il calcolo per tratto non deve perdere precisione.
    data = generate_mock_ohlcv("UF", period="5y", interval="1h")
    p = StrategyParams(short_window=2, long_window=3, fee_bps=500, slippage_bps=500, position_size_pct=1)
    res = MovingAverageCrossover(p).backtest(data)
    # Rendimenti al 100% dalla formula (non da `pct_change` della curva al 100%, che va sotto 1e-308).
    t0 = len(data) - len(res.equity_curve)
    held = res.signals["in_market"].astype(float).iloc[t0:]
    r = position_returns(data["close"].iloc[t0:], data["open"].iloc[t0:], held, 500, "next_open", 500)[0].to_numpy()
    entries = (held.diff().fillna(held) > 0).to_numpy()
    assert np.sum(np.log10(1 + r)) < -308                    # al 100% il capitale va sotto il minimo dei float
    # Riferimento con un ciclo: a ogni ingresso si investe l'1% della cassa, senza ribilanciare.
    level, before, growth, started, out = 1.0, 1.0, 1.0, False, []
    for ri, e in zip(r, entries):
        if e:                                                # nuovo trade: si riparte dalla cassa attuale
            before, growth, started = level, 1.0, True
        if started:                                          # fuori posizione r = 0: il livello resta fermo
            growth *= 1 + ri
            level = before * (0.99 + 0.01 * growth)
        out.append(level)
    np.testing.assert_allclose(res.equity_curve.to_numpy() / p.initial_capital, out, rtol=1e-9)
    assert res.round_trips["pnl"].sum() == pytest.approx(res.equity_curve.iloc[-1] - p.initial_capital, rel=1e-9)
