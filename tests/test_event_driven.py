"""
Backtest a eventi con lo stesso PaperBroker del bot (punti 8 e 13 del Piano).

Parità con il vettorizzato (`BaseStrategy.backtest`): stesse date e lati dei trade, stessi prezzi,
equity uguale dopo aver tolto il fattore noto delle commissioni (il broker paga la commissione sul
controvalore w·E/(1 + c), il vettorizzato su w·E: dentro ogni trade il broker vale
(1 − w) + w·G/(1 − c²) invece di (1 − w) + w·G). Quantità fissa su candele costruite a mano,
rifiuti per cassa insufficiente, prefissi contro il look-ahead e coerenza con `TradingEngine.run_cycle`.

La modalità `strict` (la strategia riceve solo data[:t+1]) è O(n²): qui gira una volta per insieme
di dati; il resto usa `strict=False`, che il test strict == fast rende equivalente.
"""

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from backtest.event_driven import EventBacktestResult, expected_event_equity, parity_report, run_event_backtest
from config import Settings
from core.engine import TradingEngine
from core.pipeline import DataGuard, NoRisk, RiskDecision
from execution.broker import PaperBroker
from strategy.quant_model import BaseStrategy, MovingAverageCrossover, StrategyParams
from strategy.rsi_macd import RsiMacdFuzzy, RsiMacdParams
from tests.conftest import CLOSE, OPEN, SIGNAL, FixedSignal
from utils.data_fetcher import DataInfo, generate_mock_ohlcv

DATASETS = {"spy_2y_1d": ("SPY", "2y", "1d"), "btc_5d_5m": ("BTC-USD", "5d", "5m")}
_CACHE: dict[str, pd.DataFrame] = {}


def _data(name: str) -> pd.DataFrame:
    if name not in _CACHE:
        _CACHE[name] = generate_mock_ohlcv(*DATASETS[name])
    return _CACHE[name].copy()


def _ma(**params) -> MovingAverageCrossover:
    return MovingAverageCrossover(StrategyParams(**params))


def _hand(open_=OPEN, close=CLOSE, signal=SIGNAL) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(close), freq="D")
    return pd.DataFrame({"open": np.asarray(open_, dtype=float), "close": np.asarray(close, dtype=float),
                         "sig": signal}, index=idx)


def _fixed(**params) -> FixedSignal:
    params.setdefault("fee_bps", 0)
    return FixedSignal(StrategyParams(short_window=1, long_window=2, **params))


def _entries_so_far(vec) -> np.ndarray:
    """Ingressi eseguiti fino a ogni barra della curva (dal vettorizzato, indipendente dal modulo)."""
    held = vec.signals["in_market"].to_numpy()[-len(vec.equity_curve):]
    prev = np.concatenate(([0], held[:-1]))
    return np.cumsum((held > 0) & (prev == 0))


def _without_ids(trades: pd.DataFrame) -> pd.DataFrame:
    return trades.drop(columns=["order_id"])


# --------------------------------------------------------------- Parità
@pytest.mark.parametrize("slip", [0.0, 5.0])
@pytest.mark.parametrize("fee", [0.0, 5.0])
@pytest.mark.parametrize("execution", ["next_open", "close"])
@pytest.mark.parametrize("name", list(DATASETS))
def test_parity_with_vectorized(name, execution, fee, slip):
    data = _data(name)
    strat = _ma(fee_bps=fee, slippage_bps=slip, execution=execution)
    vec = strat.backtest(data)
    ev = run_event_backtest(strat, data, strict=False)
    assert isinstance(ev, EventBacktestResult)

    # Stessi trade: date, lati e prezzi eseguiti.
    assert len(vec.trades) >= 4
    assert list(ev.trades.index) == list(vec.trades.index)
    assert list(ev.trades["side"]) == list(vec.trades["side"])
    np.testing.assert_allclose(ev.trades["price"].to_numpy(), vec.trades["price"].to_numpy(), rtol=0, atol=1e-9)
    assert ev.metrics["pending_order"] == vec.metrics["pending_order"]
    assert list(ev.equity_curve.index) == list(vec.equity_curve.index)

    # Equity: il rapporto è esattamente il fattore noto (1 − c²)^−ingressi (w = 1), a meno
    # dell'arrotondamento della quantità a 6 decimali. Fattore calcolato qui, non dal modulo.
    c = fee / 10_000
    ratio = ev.equity_curve.to_numpy() / vec.equity_curve.to_numpy()
    factor = (1 - c * c) ** (-_entries_so_far(vec).astype(float))
    np.testing.assert_allclose(ratio / factor - 1, 0.0, rtol=0, atol=1e-7)
    if fee:
        # Il fattore non è rumore: senza toglierlo lo scarto supera la tolleranza.
        assert np.abs(ratio - 1).max() > 1e-7
    else:
        np.testing.assert_allclose(ratio - 1, 0.0, rtol=0, atol=1e-7)

    rep = parity_report(strat, data, strict=False)
    assert rep["same_trades"] and rep["same_pending"]
    assert rep["max_price_diff"] <= 1e-9
    assert rep["max_equity_rel_diff"] <= 1e-9
    assert rep["entries"] == int(_entries_so_far(vec)[-1])
    assert rep["fee_factor_final"] == pytest.approx((1 - c * c) ** -rep["entries"], rel=1e-12)


@pytest.mark.parametrize("execution", ["next_open", "close"])
@pytest.mark.parametrize("name", list(DATASETS))
def test_parity_with_half_position_size(name, execution):
    data = _data(name)
    fee, slip, w = 5.0, 5.0, 0.5
    strat = _ma(fee_bps=fee, slippage_bps=slip, execution=execution, position_size_pct=50)
    vec = strat.backtest(data)
    ev = run_event_backtest(strat, data, strict=False)
    assert list(ev.trades.index) == list(vec.trades.index)
    assert list(ev.trades["side"]) == list(vec.trades["side"])
    # Con w < 1 il fattore sta tra 1 e (1 − c²)^−ingressi (media pesata di 1 e 1/(1 − c²)).
    c = fee / 10_000
    ratio = ev.equity_curve.to_numpy() / vec.equity_curve.to_numpy()
    upper = (1 - c * c) ** (-_entries_so_far(vec).astype(float))
    assert (ratio >= 1 - 1e-7).all() and (ratio <= upper * (1 + 1e-7)).all()
    # Valore esatto: dentro ogni trade (1 − w) + w·G/(1 − c²) al posto di (1 − w) + w·G.
    expected = expected_event_equity(vec.equity_curve, vec.signals["in_market"].to_numpy()[-len(ratio):],
                                     position_size_pct=50, fee_bps=fee, initial_capital=10_000.0)
    np.testing.assert_allclose(ev.equity_curve.to_numpy() / expected.to_numpy() - 1, 0.0, rtol=0, atol=1e-7)
    # parity_report con la quota passata come argomento (la strategia resta al 100%).
    rep = parity_report(_ma(fee_bps=fee, slippage_bps=slip, execution=execution), data,
                        position_size_pct=50, strict=False)
    assert rep["position_size_pct"] == 50
    assert rep["same_trades"] and rep["same_pending"] and rep["max_price_diff"] <= 1e-9
    assert rep["max_equity_rel_diff"] <= 1e-9
    assert ev.metrics["sizing"] == "percent" and ev.metrics["position_size_pct"] == 50


def test_expected_equity_by_hand():
    # Un trade: ingresso sulla barra 1, uscita sulla barra 3. E0 = 1000, w = 0,5, c = 0,01.
    idx = pd.date_range("2024-01-01", periods=5, freq="D")
    eq = pd.Series([1000.0, 1100.0, 1200.0, 1150.0, 1150.0], index=idx)
    held = np.array([0, 1, 1, 0, 0])
    out = expected_event_equity(eq, held, position_size_pct=50, fee_bps=100, initial_capital=1000.0)
    k = 1 - 0.01 ** 2
    v = eq.to_numpy() / 1000.0                       # V = (1 − w) + w·G  ->  G = (V − 0,5) / 0,5
    vb = 0.5 + (v - 0.5) / k
    np.testing.assert_allclose(out.to_numpy(), [1000.0, *(1000.0 * vb[1:4]), 1000.0 * vb[3]], rtol=1e-15)
    # Con la quantità vera q = ρ·q* (q* = w·E/(P·(1 + c)), qui P = 20): V_b = 1 − wρ + wρ·G/(1 − c²).
    q_star = 0.5 * 1000.0 / (20.0 * 1.01)
    rho = 24.75 / q_star
    out = expected_event_equity(eq, held, position_size_pct=50, fee_bps=100, initial_capital=1000.0,
                                entry_prices=[20.0], quantities=[24.75])
    g = (v - 0.5) / 0.5
    vb = 1 - 0.5 * rho + 0.5 * rho * g / k
    np.testing.assert_allclose(out.to_numpy(), [1000.0, *(1000.0 * vb[1:4]), 1000.0 * vb[3]], rtol=1e-15)


# ------------------------------------------------- Quantità fissa (punto 13)
def test_fixed_quantity_by_hand():
    # OPEN, CLOSE, SIGNAL di conftest: BUY all'open 11 (barra 3), SELL all'open 12 (barra 5),
    # BUY all'open 9,5 (barra 7). 2 unità, commissione 10 bps, capitale 1000.
    data = _hand()
    ev = run_event_backtest(_fixed(fee_bps=10, initial_capital=1000.0), data, trade_quantity=2,
                            bars_per_year=252, strict=True)
    idx = data.index
    # Cassa: 1000 − 2·11·1,001 = 977,978; + 2·12·0,999 = 1001,954; − 2·9,5·1,001 = 982,935.
    expected = [1000, 1000, 1000, 977.978 + 24, 977.978 + 25, 1001.954, 1001.954, 982.935 + 20]
    np.testing.assert_allclose(ev.equity_curve.to_numpy(), expected, rtol=0, atol=1e-9)
    assert list(ev.trades.index) == [idx[3], idx[5], idx[7]]
    assert list(ev.trades["side"]) == ["BUY", "SELL", "BUY"]
    assert list(ev.trades["quantity"]) == [2.0, 2.0, 2.0]
    np.testing.assert_allclose(ev.trades["fee"].to_numpy(), [0.022, 0.024, 0.019], rtol=0, atol=1e-12)
    assert ev.broker_state["cash"] == pytest.approx(982.935, abs=1e-9)
    assert ev.broker_state["positions"] == {"ASSET": 2.0}
    assert ev.metrics["sizing"] == "fixed" and ev.metrics["trade_quantity"] == 2.0
    assert ev.metrics["engine"] == "events" and ev.metrics["pending_order"] is None
    assert list(ev.positions.astype(int)) == [0, 0, 0, 1, 1, 0, 0, 1]
    # Round-trip dagli ordini veri: 23,976 − 22,022 = 1,954 chiuso; 2·10 − 19,019 = 0,981 aperto.
    rt = ev.round_trips
    assert list(rt["status"]) == ["closed", "open"]
    np.testing.assert_allclose(rt["pnl"].to_numpy(), [1.954, 0.981], rtol=0, atol=1e-9)
    np.testing.assert_allclose(rt["fees"].to_numpy(), [0.046, 0.019], rtol=0, atol=1e-12)
    assert rt["pnl"].sum() == pytest.approx(ev.equity_curve.iloc[-1] - 1000.0, abs=1e-9)


@pytest.mark.parametrize("opens", [[10, 10, 10, 11, 11, 11, 11, 11], [10, 10, 10, 11, 12, 13, 14, 15]])
def test_insufficient_cash_is_rejected_and_not_repeated(opens):
    # 20 unità a 11 costano 220 con 100 di cassa: rifiutato. Come nel bot (`Executor.repeated` di
    # core/pipeline) lo stesso BUY si ripete solo se scende il prezzo, la commissione o lo slippage, o se
    # cambiano lato, quantità o cassa: qui a prezzo costante o crescente, con cassa e costi fermi, non si
    # ripete (il prezzo in discesa è in test_rejected_buy_is_retried_when_the_price_falls_like_the_bot).
    data = _hand(open_=opens, close=opens, signal=[0, 0, 1, 1, 1, 1, 1, 1])
    ev = run_event_backtest(_fixed(initial_capital=100.0), data, trade_quantity=20, bars_per_year=252,
                            strict=False)
    idx = data.index
    assert ev.trades.empty and ev.metrics["num_trades"] == 0
    assert list(ev.rejected.index) == [idx[3]]
    assert ev.rejected["side"].tolist() == ["BUY"] and ev.rejected["quantity"].tolist() == [20.0]
    assert "Liquidità insufficiente" in ev.rejected["reason"].iloc[0]
    assert list(ev.skipped.index) == list(idx[4:8])
    assert all("non ripetuto" in r for r in ev.skipped["reason"])
    assert ev.metrics["rejected_orders"] == 1 and ev.metrics["skipped_buys"] == 4
    assert ev.metrics["skipped_sells"] == 0
    assert ev.broker_state["rejected_count"] == 1
    assert ev.broker_state["rejected_orders"][0]["timestamp"] == idx[3].isoformat()
    np.testing.assert_allclose(ev.equity_curve.to_numpy(), 100.0)
    assert ev.metrics["pending_order"] == "BUY"         # segnale 1, nessuna posizione


def test_sum_of_round_trip_pnl_is_equity_change():
    data = _data("spy_2y_1d")
    for kw in ({}, {"trade_quantity": 7.5}, {"position_size_pct": 40}):
        ev = run_event_backtest(_ma(fee_bps=5, slippage_bps=5), data, strict=False, **kw)
        rt = ev.round_trips
        assert len(rt) >= 2
        assert rt["pnl"].sum() == pytest.approx(ev.equity_curve.iloc[-1] - 10_000.0, abs=1e-6)
        buys = ev.trades[ev.trades["side"] == "BUY"]
        np.testing.assert_array_equal(rt["quantity"].to_numpy(), buys["quantity"].to_numpy())


# ------------------------------------------------------------ Look-ahead
@pytest.mark.parametrize("name, execution", [("spy_2y_1d", "next_open"), ("btc_5d_5m", "close")])
def test_strict_matches_fast(name, execution):
    data = _data(name)
    strat = _ma(fee_bps=5, slippage_bps=5, execution=execution)
    strict = run_event_backtest(strat, data, strict=True)
    fast = run_event_backtest(strat, data, strict=False)
    pd.testing.assert_series_equal(strict.equity_curve, fast.equity_curve, check_exact=True)
    pd.testing.assert_frame_equal(_without_ids(strict.trades), _without_ids(fast.trades), check_exact=True)
    assert strict.metrics["strict"] is True and fast.metrics["strict"] is False
    same = {k: v for k, v in strict.metrics.items() if k != "strict"}
    assert same == {k: v for k, v in fast.metrics.items() if k != "strict"}


@pytest.mark.parametrize("execution", ["next_open", "close"])
def test_prefix_runs_match_start_of_full_run(execution):
    # run(dati[:k]) deve essere l'inizio di run(dati): nessuna barra usa dati che verranno dopo.
    data = _data("spy_2y_1d")
    strat = _ma(fee_bps=5, slippage_bps=5, execution=execution)
    full = run_event_backtest(strat, data, strict=False)
    t0 = strat.warmup_bars()
    for k in (t0 + 1, t0 + 2, 120, 251, 400, len(data) - 1):
        part = run_event_backtest(strat, data.iloc[:k], strict=False)
        pd.testing.assert_series_equal(part.equity_curve, full.equity_curve.iloc[: k - t0], check_exact=True)
        last = data.index[k - 1]
        if execution == "close":
            # Al close dell'ultima barra il prefisso non esegue: quel trade è il suo ordine in attesa.
            cut = full.trades[full.trades.index < last]
            at_pending = full.trades[full.trades.index == last]
        else:
            cut = full.trades[full.trades.index <= last]
            at_pending = full.trades[full.trades.index == data.index[k]]
        pd.testing.assert_frame_equal(_without_ids(part.trades), _without_ids(cut), check_exact=True)
        expected = at_pending["side"].iloc[0] if len(at_pending) else None
        assert part.metrics["pending_order"] == expected


class _PeekTomorrow(BaseStrategy):
    """Look-ahead voluto (close di domani): solo `strict` lo neutralizza."""

    name = "test_peek_tomorrow"

    def generate_signals(self, data: pd.DataFrame) -> pd.DataFrame:
        df = data.copy()
        df["signal"] = (df["close"].shift(-1) > df["close"]).astype(int)
        df["position"] = df["signal"].diff().fillna(0).astype(int)
        return df


def test_strict_mode_hides_the_future():
    data = generate_mock_ohlcv("PEEK", "6mo", "1d")
    strat = _PeekTomorrow(StrategyParams(fee_bps=0))
    strict = run_event_backtest(strat, data, strict=True)
    fast = run_event_backtest(strat, data, strict=False)
    # Con i soli dati fino a t il close di domani non c'è: nessun segnale, nessun trade.
    assert strict.metrics["num_trades"] == 0
    assert fast.metrics["num_trades"] > 10
    assert fast.equity_curve.iloc[-1] > 1.5 * strict.equity_curve.iloc[-1]


def test_test_strategy_is_not_discovered_by_lookahead_suite():
    from tests.test_lookahead import _concrete_strategies

    assert _PeekTomorrow not in _concrete_strategies()


# -------------------------------------------------------- Regole d'ingresso
def test_missing_open_uses_previous_close():
    opens = list(OPEN)
    opens[5] = float("nan")                    # SELL della barra 5: al close della barra 4 (12,5)
    data = _hand(open_=opens)
    strat = _fixed(fee_bps=10)
    ev = run_event_backtest(strat, data, bars_per_year=252, strict=True)
    assert ev.trades["price"].tolist() == [11.0, 12.5, 9.5]
    assert ev.metrics["open_missing_bars"] == 1
    rep = parity_report(strat, data, bars_per_year=252, strict=False)
    assert rep["same_trades"] and rep["max_price_diff"] <= 1e-9 and rep["max_equity_rel_diff"] <= 1e-9


def test_pending_order_on_last_bar():
    data = _hand(signal=[0, 0, 1, 1, 0, 0, 1, 0])
    for execution, expected in (("next_open", "SELL"), ("close", "SELL")):
        strat = _fixed(execution=execution)
        ev = run_event_backtest(strat, data, bars_per_year=252, strict=False)
        assert ev.metrics["pending_order"] == expected == strat.backtest(data, 252).metrics["pending_order"]


def test_active_stops_are_modelled():
    # Gli stop ora sono nel backtest a eventi (tests/test_event_stops.py): nessun ValueError.
    ev = run_event_backtest(_ma(stop_loss_pct=2.0), _data("spy_2y_1d"), strict=False)
    assert ev.metrics["exit_reasons"]["stop_loss"] >= 1


def test_next_open_requires_open_column():
    data = _hand().drop(columns=["open"])
    with pytest.raises(ValueError, match="open"):
        run_event_backtest(_fixed(), data)
    assert run_event_backtest(_fixed(execution="close"), data, strict=False).metrics["num_trades"] == 3


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), True, "2", None])
def test_invalid_trade_quantity_raises(bad):
    with pytest.raises(ValueError, match="trade_quantity"):
        run_event_backtest(_fixed(), _hand(), trade_quantity=bad)


@pytest.mark.parametrize("off", [0, 0.0, -1.0, -5])
def test_non_positive_trade_quantity_means_percent(off):
    # Come sizer_from_settings: TRADE_QUANTITY <= 0 vuol dire «usa la quota della cassa».
    ev = run_event_backtest(_fixed(), _hand(), trade_quantity=off, strict=False)
    assert ev.metrics["sizing"] == "percent" and ev.metrics["trade_quantity"] == 0.0
    assert ev.metrics["position_size_pct"] == 100.0


def test_numpy_numbers_are_accepted():
    ev = run_event_backtest(_fixed(), _hand(), trade_quantity=np.int64(2), strict=False)
    assert ev.metrics["sizing"] == "fixed" and ev.metrics["trade_quantity"] == 2.0
    assert isinstance(ev.metrics["trade_quantity"], float)
    assert ev.trades["quantity"].tolist() == [2.0, 2.0, 2.0]
    ev = run_event_backtest(_fixed(), _hand(), position_size_pct=np.float64(50), strict=False)
    assert ev.metrics["position_size_pct"] == 50.0 and isinstance(ev.metrics["position_size_pct"], float)
    ev = run_event_backtest(_fixed(), _hand(), position_size_pct=np.int64(40), strict=False)
    assert ev.metrics["position_size_pct"] == 40.0


@pytest.mark.parametrize("bad", [0, -5, 150, 100.5, float("nan"), True])
def test_invalid_position_size_raises(bad):
    # Come il vettorizzato e /api/backtest: 0 < quota <= 100. Sopra 100 il bot limiterebbe a 100;
    # qui è un errore chiaro (per la quota del bot: resolve_position_size).
    with pytest.raises(ValueError, match="position_size_pct"):
        run_event_backtest(_fixed(), _hand(), position_size_pct=bad)


def test_start_after_last_bar_raises():
    with pytest.raises(ValueError, match="Nessuna barra da valutare"):
        run_event_backtest(_fixed(), _hand(), start="2030-01-01")


def test_start_is_like_vectorized():
    data = _data("spy_2y_1d")
    strat = _ma(fee_bps=0)
    start = data.index[200]
    vec = strat.backtest(data, start=start)
    ev = run_event_backtest(strat, data, start=start, strict=False)
    assert ev.equity_curve.index[0] == start == vec.equity_curve.index[0]
    assert list(ev.trades.index) == list(vec.trades.index)
    np.testing.assert_allclose(ev.equity_curve.to_numpy(), vec.equity_curve.to_numpy(), rtol=1e-7)


def test_rejected_buy_is_retried_when_the_price_falls_like_the_bot():
    # Cassa 100, quantità 10: a 11 il BUY costa 110 ed è rifiutato; a 8 costa 80 e parte, sia nel
    # backtest a eventi sia con l'Executor del bot (stessa regola: prezzo sceso → si riprova).
    from core.pipeline import Executor, OrderIntent

    opens = [10, 10, 10, 11, 8, 8, 8, 8]
    data = _hand(open_=opens, close=opens, signal=[0, 0, 1, 1, 1, 1, 1, 1])
    ev = run_event_backtest(_fixed(initial_capital=100.0), data, trade_quantity=10, bars_per_year=252,
                            strict=False)
    idx = data.index
    assert list(ev.rejected.index) == [idx[3]] and ev.rejected["price"].tolist() == [11.0]
    assert ev.trades["side"].tolist() == ["BUY"] and list(ev.trades.index) == [idx[4]]
    assert ev.trades["price"].tolist() == [8.0] and ev.trades["quantity"].tolist() == [10.0]
    assert ev.skipped.empty and ev.metrics["skipped_buys"] == 0 and ev.metrics["rejected_orders"] == 1
    assert ev.broker_state["positions"] == {"ASSET": 10.0}

    broker = PaperBroker(initial_cash=100.0, fee_bps=0, slippage_bps=0)
    bot = Executor(broker)
    first = bot.execute(OrderIntent(symbol="ASSET", side="BUY", quantity=10.0, reference_price=11.0))
    same = OrderIntent(symbol="ASSET", side="BUY", quantity=10.0, reference_price=11.0)
    lower = OrderIntent(symbol="ASSET", side="BUY", quantity=10.0, reference_price=8.0)
    assert first.status == "rejected" and bot.repeated(same) is not None and bot.repeated(lower) is None
    assert bot.execute(lower).status == "filled"


def test_fixed_quantity_has_no_vectorized_twin():
    with pytest.raises(ValueError, match="trade_quantity"):
        parity_report(_fixed(), _hand(), trade_quantity=2)


def test_metrics_and_benchmark_like_vectorized():
    data = _data("spy_2y_1d")
    strat = _ma(fee_bps=5, slippage_bps=5)
    vec = strat.backtest(data)
    ev = run_event_backtest(strat, data, strict=False)
    pd.testing.assert_series_equal(ev.benchmark_curve, vec.benchmark_curve)
    for key in ("bars", "bars_per_year", "num_trades", "buy_and_hold_return_pct", "warmup_bars", "data_start",
                "strategy", "params", "win_rate_pct", "exposure_pct"):
        assert ev.metrics[key] == vec.metrics[key], key
    assert ev.metrics["engine"] == "events" and ev.metrics["rejected_orders"] == 0 and ev.metrics["skipped_buys"] == 0
    assert ev.metrics["final_equity"] == pytest.approx(vec.metrics["final_equity"], rel=1e-5)


# ------------------------------------------------------ Coerenza con il bot
class _ReplayFetcher:
    """
    Fetcher finto: dà al motore i dati fino alla barra `t` (dati giornalieri nel passato),
    scaricati «adesso» per l'orologio `clock` del motore (come `_FixedFetcher` di test_pipeline):
    con l'ora del download nota e successiva alla chiusura, l'ultima candela conta come chiusa.
    """

    def __init__(self, data: pd.DataFrame, clock) -> None:
        self.data = data
        self.t = 0
        self.clock = clock
        self.last_source_used = None

    def get_ohlcv_with_info(self, symbol, period, interval):
        df = self.data.iloc[: self.t + 1].copy()
        fetched_at = (self.clock() - pd.Timestamp(0)).total_seconds()
        info = DataInfo(symbol=symbol, interval=interval, requested_source="mock", source="mock",
                        rows=len(df), last_bar=df.index[-1].isoformat(), fetched_at=fetched_at)
        self.last_source_used = "mock"
        return df, info


# (10, 30): segnale 0 sulla prima barra valutata; (5, 20) e (8, 21): segnale 1 già sulla prima barra,
# dove bot e backtest devono comprare insieme (stesso minimo di barre: warmup_bars() + 1).
WINDOWS = {(10, 30): 0, (5, 20): 1, (8, 21): 1}


@pytest.mark.parametrize("windows", list(WINDOWS))
@pytest.mark.parametrize("sizing", [{"position_size_pct": 100.0, "trade_quantity": 0.0},
                                    {"position_size_pct": 60.0, "trade_quantity": 0.0},
                                    {"position_size_pct": 100.0, "trade_quantity": 30.0},
                                    # Rischio fisso per trade (giro 9, voce 39): ATR della candela del segnale,
                                    # con il tetto al 100% e al 30% della cassa.
                                    {"sizer": "volatility", "sizer_risk_pct": 1.0, "sizer_atr_mult": 2.0,
                                     "sizer_atr_window": 14, "position_size_pct": 100.0, "trade_quantity": 0.0},
                                    {"sizer": "volatility", "sizer_risk_pct": 1.0, "sizer_atr_mult": 2.0,
                                     "sizer_atr_window": 14, "position_size_pct": 30.0, "trade_quantity": 0.0}])
def test_matches_trading_engine_run_cycle(sizing, windows):
    # Il bot su dati giornalieri esegue al close dell'ultima barra con il segnale fino a lì:
    # è il backtest a eventi con execution="close" e strict=True, barra per barra.
    data = generate_mock_ohlcv("SPY", "1y", "1d")
    short, long = windows
    params = StrategyParams(short_window=short, long_window=long, fee_bps=5, slippage_bps=5, execution="close")
    strat = MovingAverageCrossover(params)
    assert int(strat.generate_signals(data)["signal"].iloc[strat.warmup_bars()]) == WINDOWS[windows]
    cfg = replace(Settings(), symbol="SPY", data_source="mock", data_interval="1d", data_period="1y",
                  initial_capital=10_000.0, fee_bps=5.0, slippage_bps=5.0, **sizing)
    # Orologio del motore: il ciclo t gira subito dopo la chiusura della barra t (giornaliera: inizio
    # + 1 giorno + il margine di un minuto), e i dati sono scaricati in quel momento.
    now = {"t": data.index[0]}
    fetcher = _ReplayFetcher(data, clock=lambda: now["t"])
    broker = PaperBroker(initial_cash=10_000.0, fee_bps=5, slippage_bps=5)
    engine = TradingEngine(cfg, strategy=strat, fetcher=fetcher, broker=broker, risk=NoRisk(),
                           clock=lambda: now["t"])
    volatility = ({"risk_pct": sizing["sizer_risk_pct"], "atr_mult": sizing["sizer_atr_mult"],
                   "atr_window": sizing["sizer_atr_window"]} if sizing.get("sizer") == "volatility" else None)
    ev = run_event_backtest(strat, data, symbol="SPY", strict=True, position_size_pct=sizing["position_size_pct"],
                            trade_quantity=sizing["trade_quantity"], volatility=volatility)
    assert ev.metrics["sizing"] == ("volatility" if volatility else "fixed" if sizing["trade_quantity"] else "percent")
    t0 = strat.warmup_bars()
    assert engine.bars_needed == t0 + 1 == ev.metrics["signal_min_bars"]
    bot_equity, bot_bars = [], []
    for t in range(t0, len(data)):
        # Equity prima del ciclo t: stato dopo il ciclo t−1, valorizzato al close di t.
        bot_equity.append(broker.cash + broker.get_position("SPY") * float(data["close"].iloc[t]))
        fetcher.t = t
        now["t"] = data.index[t] + pd.Timedelta(days=1, minutes=2)
        sent = len(broker.orders)
        signal = engine.run_cycle()
        bot_bars += [data.index[t]] * (len(broker.orders) - sent)
        # Il motore valuta la barra t (chiusa), non quella prima: nessuna barra di ritardo, e già sulla
        # prima barra valutata (t0, con warmup_bars() + 1 candele chiuse) ha un segnale, come il backtest.
        assert signal["timestamp"] == data.index[t].isoformat() and signal["orders_blocked"] is None, signal
        assert signal["signal"] in (0, 1), signal
    np.testing.assert_allclose(ev.equity_curve.to_numpy(), bot_equity, rtol=0, atol=1e-9)
    last = data.index[-1].isoformat()
    bot = [o for o in broker.orders]
    # Il bot esegue anche sull'ultima barra; il backtest lo lascia come ordine in attesa.
    executed_last = len(bot) > len(ev.trades)
    assert ev.metrics["pending_order"] == (bot[-1].side if executed_last else None)
    bot = bot[:len(ev.trades)]
    assert len(bot) >= 4
    # Ordine per ordine, con la barra in cui il bot l'ha inviato: il primo BUY già su t0 quando il
    # segnale parte da 1.
    assert bot_bars[:len(bot)] == list(ev.trades.index), (bot_bars[:4], list(ev.trades.index[:4]))
    assert (bot_bars[0] == data.index[t0]) == bool(WINDOWS[windows])
    assert [o.side for o in bot] == ev.trades["side"].tolist()
    assert [o.price for o in bot] == ev.trades["price"].tolist()
    assert [o.quantity for o in bot] == ev.trades["quantity"].tolist()
    assert all(ts < last for ts in ev.trades.index.map(lambda d: d.isoformat()))


# ------------------------------------------------- Tutte le strategie di strategy/
def _strategies() -> dict:
    """Ogni strategia di `strategy/` (scoperta come in test_lookahead), più RSI/MACD tarata."""
    from tests.test_lookahead import _concrete_strategies

    found = {cls.__name__: cls for cls in _concrete_strategies()}
    assert {"MovingAverageCrossover", "RsiMacdFuzzy"} <= set(found)
    out = {name: (lambda cls=cls, **kw: cls(replace(cls().params, **kw))) for name, cls in found.items()}
    tuned = RsiMacdParams(rsi_window=7, macd_fast=5, macd_slow=13, macd_signal=5, sto_k=9, sto_smooth=2,
                          norm_window=20, sigma=1.3, threshold=0.05)
    out["RsiMacdFuzzy_tarata"] = lambda **kw: RsiMacdFuzzy(replace(tuned, **kw))
    return out


STRATEGIES = _strategies()


@pytest.mark.parametrize("name", list(STRATEGIES))
def test_every_strategy_strict_matches_fast_and_vectorized(name):
    # Una sola esecuzione strict per strategia (O(n²)); il resto in modalità fast.
    data = _data("spy_2y_1d")
    strat = STRATEGIES[name](fee_bps=5, slippage_bps=5)
    strict = run_event_backtest(strat, data, strict=True)
    fast = run_event_backtest(strat, data, strict=False)
    pd.testing.assert_series_equal(strict.equity_curve, fast.equity_curve, check_exact=True)
    pd.testing.assert_frame_equal(_without_ids(strict.trades), _without_ids(fast.trades), check_exact=True)
    assert strict.metrics["num_trades"] >= 2
    for execution in ("next_open", "close"):
        for dataset in DATASETS:
            rep = parity_report(STRATEGIES[name](fee_bps=5, slippage_bps=5, execution=execution), _data(dataset),
                                strict=False)
            assert rep["same_trades"] and rep["same_pending"], (execution, dataset)
            assert rep["max_price_diff"] <= 1e-9 and rep["max_equity_rel_diff"] <= 1e-9, (execution, dataset)


@pytest.mark.parametrize("name", list(STRATEGIES))
def test_every_strategy_prefix_runs(name):
    data = _data("spy_2y_1d")
    strat = STRATEGIES[name](fee_bps=5)
    full = run_event_backtest(strat, data, strict=False)
    t0 = data.index.get_loc(full.equity_curve.index[0])
    for k in (t0 + 1, t0 + 2, t0 + 40, 300, len(data) - 1):
        part = run_event_backtest(strat, data.iloc[:k], strict=False)
        pd.testing.assert_series_equal(part.equity_curve, full.equity_curve.iloc[: k - t0], check_exact=True)
        cut = full.trades[full.trades.index <= data.index[k - 1]]
        pd.testing.assert_frame_equal(_without_ids(part.trades), _without_ids(cut), check_exact=True)


def test_rsi_macd_starts_where_the_signal_can_be_computed():
    # RsiMacdFuzzy ha warmup_bars() = 74 e generate_signals accetta 75 barre (warmup_bars() + 1, il
    # contratto di tests/test_strategy_contract.py): con i soli dati fino a t il primo segnale è sulla
    # barra 74, la stessa da cui parte il vettorizzato. Prima la strategia rifiuta i dati.
    data = _data("spy_2y_1d")
    strat = RsiMacdFuzzy(RsiMacdParams(fee_bps=5))
    ev = run_event_backtest(strat, data.iloc[:150], strict=True)      # strict predefinito
    assert strat.warmup_bars() == 74 and ev.metrics["warmup_bars"] == 74
    assert ev.metrics["signal_min_bars"] == 75
    assert ev.equity_curve.index[0] == data.index[74]
    assert strat.backtest(data).equity_curve.index[0] == data.index[74]
    rep = parity_report(strat, data, strict=False)
    assert rep["start"] == data.index[74].isoformat()
    assert rep["same_trades"] and rep["max_equity_rel_diff"] <= 1e-9
    # Con un inizio esplicito più tardo vale quello.
    late = run_event_backtest(strat, data, start=data.index[100], strict=False)
    assert late.equity_curve.index[0] == data.index[100]


# ------------------------------------- Parità a qualunque prezzo e con costi alti
@pytest.mark.parametrize("scale", [1.0, 1e3, 1e5])
@pytest.mark.parametrize("fee, slip", [(5.0, 5.0), (100.0, 20.0), (500.0, 20.0)])
@pytest.mark.parametrize("pct", [100, 50, 30])
def test_parity_at_any_price_and_high_costs(scale, fee, slip, pct):
    # L'equity attesa usa le quantità vere (arrotondate a 6 decimali): la parità resta stretta anche
    # con prezzi alti, dove l'arrotondamento pesa (con ×1e5 e w = 30 senza correzione sarebbe ~1e-3).
    data = _data("btc_5d_5m")
    data[["open", "high", "low", "close"]] *= scale
    execution = "close" if (scale == 1e5 and pct == 30) else "next_open"
    strat = _ma(fee_bps=fee, slippage_bps=slip, execution=execution)
    rep = parity_report(strat, data, position_size_pct=pct, strict=False)
    assert rep["trades"]["vectorized"] >= 20
    assert rep["same_trades"] and rep["same_pending"]
    assert rep["max_price_diff"] <= 1e-12 * scale
    assert rep["max_equity_rel_diff"] <= 1e-9
    # Le quantità sono quelle ideali w·E/(P·(1 + c)) arrotondate per difetto al milionesimo.
    assert 0.0 <= rep["max_quantity_gap"] <= 2e-6
    if fee >= 100:
        # Qui il fattore delle commissioni è grande (4 ordini sopra la tolleranza): la formula per
        # w < 1 non passa per caso.
        assert rep["max_equity_rel_diff_raw"] > 1e-5


# ---------------------------------------------------- Date degli ordini nel broker
@pytest.mark.parametrize("execution, bars", [("next_open", [3, 5, 7]), ("close", [2, 4, 6])])
def test_order_timestamps_are_bar_dates(execution, bars):
    data = _hand()
    ev = run_event_backtest(_fixed(fee_bps=10, execution=execution), data, bars_per_year=252, strict=False)
    stamps = [o["timestamp"] for o in ev.broker_state["orders"]]
    assert stamps == [data.index[b].isoformat() for b in bars]
    assert list(ev.trades.index) == [data.index[b] for b in bars]
    assert [o["id"] for o in ev.broker_state["orders"]] == ev.trades["order_id"].tolist()


# ------------------------------------------------------------- Segnali e rischio
class _NanAt(BaseStrategy):
    """Segnale NaN sulla barra 5 (poi 1): il bot andrebbe in errore."""

    name = "test_nan_signal"

    def generate_signals(self, data: pd.DataFrame) -> pd.DataFrame:
        df = data.copy()
        sig = pd.Series(1.0, index=df.index)
        sig.iloc[:3] = 0.0
        if len(sig) > 5:
            sig.iloc[5] = np.nan
        df["signal"] = sig
        df["position"] = sig.diff().fillna(0)
        return df


@pytest.mark.parametrize("strict", [True, False])
def test_nan_signal_raises_in_both_modes(strict):
    with pytest.raises(ValueError, match="Segnale non valido alla barra"):
        run_event_backtest(_NanAt(StrategyParams(fee_bps=0)), _hand(), strict=strict)


def test_data_guard_is_refused_clearly():
    with pytest.raises(ValueError, match="DataGuard"):
        run_event_backtest(_fixed(), _hand(), risk=DataGuard(lambda info: None))


class _NoSellWhileLong:
    """Rischio di prova: ferma gli ordini quando c'è una posizione aperta (quindi i SELL)."""

    def review(self, target, context):
        held = context.account is not None and (context.account.position or 0) > 0
        return RiskDecision(target, "vendite sospese" if held else None)


def test_blocked_sells_are_counted():
    # BUY all'open della barra 3; i SELL dovuti dalle decisioni delle barre 4 e 5 sono fermati
    # (una voce per barra), poi il segnale torna a 1 e la posizione resta aperta.
    data = _hand()
    ev = run_event_backtest(_fixed(), data, risk=_NoSellWhileLong(), bars_per_year=252, strict=False)
    assert ev.trades["side"].tolist() == ["BUY"]
    assert list(ev.skipped.index) == [data.index[4], data.index[5]]
    assert ev.skipped["side"].tolist() == ["SELL", "SELL"]
    assert (ev.skipped["reason"] == "vendite sospese").all()
    assert ev.metrics["skipped_sells"] == 2 and ev.metrics["skipped_buys"] == 0


# -------------------------------------- RiskContext completo e note (interfaccia I2)
class _Recorder(NoRisk):
    """Registra i RiskContext ricevuti; con `pause` toglie i BUY e lascia una nota (non un blocco)."""

    def __init__(self, pause: bool = False) -> None:
        self.contexts = []
        self.pause = pause

    def review(self, target, context):
        self.contexts.append(context)
        if self.pause and target is not None and target.weight > 0:
            return RiskDecision(target=None, note="pausa dopo la perdita")
        return RiskDecision(target=target)


@pytest.mark.parametrize("execution", ["next_open", "close"])
def test_risk_context_has_bar_equity_and_entry_price(execution):
    data = _data("spy_2y_1d")
    risk = _Recorder()
    ev = run_event_backtest(_ma(fee_bps=5, slippage_bps=5, execution=execution), data, risk=risk, strict=False)
    eval_index = ev.equity_curve.index
    assert [c.bar for c in risk.contexts] == [ts.isoformat() for ts in eval_index]
    # equity = cassa + posizione × close con i valori esatti del broker: la stessa della curva.
    np.testing.assert_array_equal([c.equity for c in risk.contexts], ev.equity_curve.to_numpy())
    # entry_price: prezzo eseguito dell'ultimo BUY se la posizione è aperta quando si decide, altrimenti None.
    buys = ev.trades[ev.trades["side"] == "BUY"]
    open_entry = None
    trades = list(zip(ev.trades.index, ev.trades["side"], ev.trades["price"]))
    k = 0
    for ts, ctx in zip(eval_index, risk.contexts):
        while k < len(trades) and trades[k][0] <= ts and (execution == "next_open" or trades[k][0] < ts):
            open_entry = trades[k][2] if trades[k][1] == "BUY" else None
            k += 1
        assert ctx.entry_price == open_entry, ts
    assert len(buys) >= 2 and any(c.entry_price is not None for c in risk.contexts)


def test_risk_note_skips_the_due_buy_without_blocking():
    data = _hand()
    risk = _Recorder(pause=True)
    ev = run_event_backtest(_fixed(), data, risk=risk, bars_per_year=252, strict=False)
    assert ev.trades.empty and ev.rejected.empty
    # Un BUY dovuto per ogni barra con segnale 1 e nessuna posizione: una voce con la nota, lato BUY.
    due = [t for t in range(len(data)) if SIGNAL[t] == 1]
    assert list(ev.skipped.index) == [data.index[t] for t in due]
    assert set(ev.skipped["reason"]) == {"pausa dopo la perdita"} and set(ev.skipped["side"]) == {"BUY"}
    assert ev.metrics["skipped_buys"] == len(due) and ev.metrics["skipped_sells"] == 0
    assert ev.metrics["pending_order"] is None


def test_risk_note_with_a_target_is_not_a_skip():
    class NoteOnly(NoRisk):
        def review(self, target, context):
            return RiskDecision(target=target, note="solo informazione")

    ev = run_event_backtest(_fixed(), _hand(), risk=NoteOnly(), bars_per_year=252, strict=False)
    plain = run_event_backtest(_fixed(), _hand(), bars_per_year=252, strict=False)
    pd.testing.assert_frame_equal(_without_ids(ev.trades), _without_ids(plain.trades))
    assert ev.skipped.empty
