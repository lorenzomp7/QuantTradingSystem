"""
Lente sulle barre ambigue (voce 37 del Piano, opzione «lente»).

Una barra è ambigua quando, senza gap all'apertura, tocca nella stessa candela lo stop (fisso o
trailing) e il target: senza altre informazioni vale la regola prudente (stop). Con `lens` (candele più
fini, per esempio a 5 minuti) si guardano le sottocandele con indice in [inizio barra t, inizio barra
t+1), controllate e in ordine: la prima che tocca un livello decide; se ne tocca due vale lo stop.
Sottocandele mancanti o incoerenti -> regola prudente, e la barra si conta in `unresolved`.
Livelli e picco del trailing restano quelli d'inizio barra; il gap all'apertura resta all'open.
"""

import numpy as np
import pandas as pd
import pytest

from strategy.quant_model import MovingAverageCrossover, StrategyParams, position_path
from tests.conftest import FixedSignal
from tests.test_exits import BASE, _frame, _run, _trades, _with
from utils.data_fetcher import generate_mock_ohlcv

DAY = pd.Timestamp("2024-01-04")          # barra 3 delle candele di base (ingresso all'open della barra 2)
AMBIGUOUS = (101.0, 106.0, 94.0, 100.0)    # stop 5% (95) e target 5% (105) toccati entrambi


def _lens(rows) -> pd.DataFrame:
    """Sottocandele (ora, high, low) del giorno della barra 3, o (Timestamp, high, low)."""
    idx = [r[0] if isinstance(r[0], pd.Timestamp) else DAY + pd.Timedelta(r[0]) for r in rows]
    return pd.DataFrame({"high": [float(r[1]) for r in rows], "low": [float(r[2]) for r in rows]}, index=idx)


def _run_lens(lens, rows=None, **params):
    params.setdefault("fee_bps", 0)
    strat = FixedSignal(StrategyParams(short_window=1, long_window=2, **params))
    return strat.backtest(_frame(rows or _with(3, AMBIGUOUS)), bars_per_year=252, lens=lens)


TARGET_FIRST = [("0min", 103, 100), ("5min", 106, 101), ("10min", 102, 94)]
STOP_FIRST = [("0min", 103, 94), ("5min", 106, 101)]


# ------------------------------------------------------- Regole sulle candele costruite
def test_without_lens_the_ambiguous_bar_takes_the_stop():
    res = _run(_with(3, AMBIGUOUS), stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res)[-1] == (3, "SELL", 95.0, "stop_loss")
    assert "lens" not in res.metrics                     # senza lente nessuna chiave nuova


def test_lens_with_target_first_takes_the_target():
    res = _run_lens(_lens(TARGET_FIRST), stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res) == [(2, "BUY", 100.0, "signal"), (3, "SELL", 105.0, "take_profit")]
    assert res.metrics["lens"] == {"used": True, "ambiguous_bars": 1, "resolved": 1, "unresolved": 0}
    assert res.metrics["exit_reasons"]["take_profit"] == 1
    np.testing.assert_allclose(res.equity_curve.to_numpy(), [10_000, 10_000, 10_100, 10_500, 10_500, 10_500])


def test_lens_with_stop_first_takes_the_stop():
    res = _run_lens(_lens(STOP_FIRST), stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res)[-1] == (3, "SELL", 95.0, "stop_loss")
    assert res.metrics["lens"] == {"used": True, "ambiguous_bars": 1, "resolved": 1, "unresolved": 0}


def test_subcandle_touching_both_takes_the_stop():
    res = _run_lens(_lens([("0min", 103, 100), ("5min", 106, 94)]), stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res)[-1] == (3, "SELL", 95.0, "stop_loss")
    assert res.metrics["lens"]["resolved"] == 1


def test_subcandles_outside_the_bar_are_ignored():
    # Una riga sul confine della barra 4 (2024-01-05 00:00) e una dell'ultima ora della barra 2: se
    # entrassero, la barra 3 sarebbe incoerente (massimo 200, minimo 50) e varrebbe lo stop.
    rows = [(pd.Timestamp("2024-01-03 23:55"), 101, 50)] + TARGET_FIRST + [(pd.Timestamp("2024-01-05"), 200, 101)]
    res = _run_lens(_lens(rows), stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res)[-1] == (3, "SELL", 105.0, "take_profit")
    assert res.metrics["lens"]["resolved"] == 1 and res.metrics["lens"]["unresolved"] == 0


def test_subcandle_of_the_next_bar_alone_is_not_used():
    # Solo la riga sul confine (inizio della barra 4) e nessuna della barra 3: mancanti -> stop.
    res = _run_lens(_lens([(pd.Timestamp("2024-01-05"), 106, 101)]), stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res)[-1] == (3, "SELL", 95.0, "stop_loss")
    assert res.metrics["lens"] == {"used": True, "ambiguous_bars": 1, "resolved": 0, "unresolved": 1}


@pytest.mark.parametrize("rows", [
    [("0min", 107, 100), ("5min", 102, 94)],          # massimo sopra quello della barra
    [("0min", 106, 93), ("5min", 102, 99)],           # minimo sotto quello della barra
    [("0min", np.nan, 100), ("5min", 106, 94)],       # valore mancante
    [("0min", 104, 96), ("5min", 103, 97)],           # coerenti ma nessuna tocca un livello
])
def test_incoherent_or_useless_subcandles_fall_back_to_the_stop(rows):
    res = _run_lens(_lens(rows), stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res)[-1] == (3, "SELL", 95.0, "stop_loss")
    assert res.metrics["lens"] == {"used": True, "ambiguous_bars": 1, "resolved": 0, "unresolved": 1}


def test_tiny_rounding_differences_are_tolerated():
    rows = [("0min", 106 * (1 + 1e-9), 100), ("5min", 102, 94 * (1 - 1e-9))]
    res = _run_lens(_lens(rows), stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res)[-1] == (3, "SELL", 105.0, "take_profit") and res.metrics["lens"]["resolved"] == 1


def test_gap_at_the_open_stays_at_the_open():
    rows = _with(3, (90.0, 106.0, 89.0, 100.0))
    res = _run_lens(_lens([("0min", 106, 101), ("5min", 102, 89)]), rows=rows, stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res)[-1] == (3, "SELL", 90.0, "stop_loss")
    assert res.metrics["lens"]["ambiguous_bars"] == 0


def test_lens_only_touches_ambiguous_bars():
    # Barra 3 che tocca solo lo stop: la lente (che direbbe «target») non conta.
    rows = _with(3, (101.0, 104.0, 94.0, 100.0))
    res = _run_lens(_lens([("0min", 104, 101), ("5min", 102, 94)]), rows=rows, stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res)[-1] == (3, "SELL", 95.0, "stop_loss")
    assert res.metrics["lens"] == {"used": True, "ambiguous_bars": 0, "resolved": 0, "unresolved": 0}


def test_trailing_level_and_peak_are_those_at_the_start_of_the_bar():
    # Picco d'inizio barra 102 (massimo della barra 2) -> trailing 3% a 98,94; target 5% a 105.
    # La prima sottocandela fa un nuovo massimo (104): se aggiornasse il picco il trailing salirebbe
    # a 100,88 e la seconda (minimo 99,5) uscirebbe lì. Con i livelli d'inizio barra vince il target.
    rows = _with(3, (101.0, 106.0, 98.0, 100.0))
    lens = _lens([("0min", 104, 100.5), ("5min", 101, 99.5), ("10min", 106, 102), ("15min", 103, 98)])
    res = _run_lens(lens, rows=rows, trailing_pct=3, take_profit_pct=5)
    assert _trades(res)[-1] == (3, "SELL", 105.0, "take_profit")
    assert res.metrics["lens"]["resolved"] == 1


def test_entry_bar_with_next_open_keeps_the_open_cap():
    # Barra d'ingresso 2 (open 100) ambigua; la lente dice stop prima: uscita a min(livello, open).
    rows = _with(2, (100.0, 106.0, 94.0, 100.0))
    lens = _lens([(pd.Timestamp("2024-01-03 00:00"), 101, 94), (pd.Timestamp("2024-01-03 00:05"), 106, 100)])
    res = _run_lens(lens, rows=rows, stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res) == [(2, "BUY", 100.0, "signal"), (2, "SELL", 95.0, "stop_loss")]
    lens = _lens([(pd.Timestamp("2024-01-03 00:00"), 106, 100), (pd.Timestamp("2024-01-03 00:05"), 101, 94)])
    res = _run_lens(lens, rows=rows, stop_loss_pct=5, take_profit_pct=5)
    assert _trades(res) == [(2, "BUY", 100.0, "signal"), (2, "SELL", 105.0, "take_profit")]


def test_close_execution_uses_the_lens_on_the_first_held_bar():
    # Con `close` si compra al close della barra 1 (100) e la barra 2 è tutta in posizione.
    rows = _with(2, (100.0, 106.0, 94.0, 100.0))
    lens = _lens([(pd.Timestamp("2024-01-03 00:00"), 106, 100), (pd.Timestamp("2024-01-03 00:05"), 101, 94)])
    res = _run_lens(lens, rows=rows, stop_loss_pct=5, take_profit_pct=5, execution="close")
    assert _trades(res) == [(1, "BUY", 100.0, "signal"), (2, "SELL", 105.0, "take_profit")]


def test_lens_without_stops_changes_nothing():
    plain = _run(_with(3, AMBIGUOUS))
    res = _run_lens(_lens(TARGET_FIRST))
    pd.testing.assert_series_equal(res.equity_curve, plain.equity_curve, check_exact=True)
    assert res.metrics["lens"] == {"used": False, "ambiguous_bars": 0, "resolved": 0, "unresolved": 0}


def test_position_path_reports_lens_counts():
    data = _frame(_with(3, AMBIGUOUS))
    held = data["sig"].shift(1).fillna(0)
    path = position_path(data["close"], data["open"], held, 0, high=data["high"], low=data["low"],
                         stop_loss_pct=5, take_profit_pct=5, lens=_lens(TARGET_FIRST))
    assert path.exit_reason == {3: "take_profit"}
    assert path.lens == {"used": True, "ambiguous_bars": 1, "resolved": 1, "unresolved": 0}
    assert position_path(data["close"], data["open"], held, 0, high=data["high"], low=data["low"],
                         stop_loss_pct=5, take_profit_pct=5).lens is None


@pytest.mark.parametrize("bad, match", [
    (pd.DataFrame({"high": [1.0]}, index=[DAY]), "low"),
    (pd.DataFrame({"high": [1.0, 2.0], "low": [1.0, 1.0]}, index=[DAY + pd.Timedelta("5min"), DAY]), "ordin"),
    (pd.DataFrame({"high": [1.0], "low": [1.0]}, index=[DAY.tz_localize("UTC")]), "lens"),
    ([1, 2, 3], "DataFrame"),
])
def test_invalid_lens_raises(bad, match):
    with pytest.raises(ValueError, match=match):
        _run_lens(bad, stop_loss_pct=5, take_profit_pct=5)


# ---------------------------------------------------------- Dati mock con sottocandele
def _synthetic_lens(data: pd.DataFrame, seed: int = 0) -> tuple[pd.DataFrame, np.ndarray]:
    """
    Quattro sottocandele a 6 ore per barra, coerenti con la barra: O -> H -> L -> C oppure O -> L -> H -> C
    (a caso). Restituisce la lente e, per barra, True se il massimo viene prima del minimo.
    """
    rng = np.random.default_rng(seed)
    high_first = rng.random(len(data)) < 0.5
    offsets = [pd.Timedelta(hours=6 * k) for k in range(4)]
    idx, hs, ls = [], [], []
    for t, (ts, o, h, l, c) in enumerate(zip(data.index, data["open"], data["high"], data["low"], data["close"])):
        path = [o, h, l, c] if high_first[t] else [o, l, h, c]
        for k in range(4):
            a, b = path[k], path[min(k + 1, 3)]
            idx.append(ts + offsets[k])
            hs.append(max(a, b))
            ls.append(min(a, b))
    return pd.DataFrame({"high": hs, "low": ls}, index=idx), high_first


def _ma(**kw) -> MovingAverageCrossover:
    return MovingAverageCrossover(StrategyParams(short_window=5, long_window=20, **kw))


@pytest.mark.parametrize("execution", ["next_open", "close"])
def test_lens_on_mock_data_follows_the_order_of_the_extremes(execution):
    data = generate_mock_ohlcv("VOL", "2y", "1d", sigma=1.0, seed=7)
    lens, high_first = _synthetic_lens(data)
    kw = dict(stop_loss_pct=1, take_profit_pct=1, fee_bps=5, slippage_bps=5, execution=execution)
    res = _ma(**kw).backtest(data, bars_per_year=252, lens=lens)
    stats = res.metrics["lens"]
    assert stats["ambiguous_bars"] >= 5 and stats["resolved"] == stats["ambiguous_bars"] and stats["unresolved"] == 0
    # Sottocandele esatte: in una barra ambigua (senza gap) esce al target se il massimo viene prima
    # del minimo, allo stop altrimenti.
    seen = {"take_profit": 0, "stop_loss": 0}
    for row in res.round_trips[res.round_trips["status"] == "closed"].to_dict("records"):
        if row["exit_reason"] not in seen:
            continue
        t = data.index.get_loc(row["exit_time"])
        stop, target = row["entry_price"] * 0.99, row["entry_price"] * 1.01
        o, h, l = data[["open", "high", "low"]].iloc[t]
        same_bar = execution == "next_open" and row["entry_time"] == row["exit_time"]
        if l <= stop and h >= target and (same_bar or stop < o < target):
            seen[row["exit_reason"]] += 1
            assert high_first[t] == (row["exit_reason"] == "take_profit"), row
    assert seen["take_profit"] >= 1 and seen["stop_loss"] >= 1
    assert sum(seen.values()) == stats["ambiguous_bars"]


@pytest.mark.parametrize("execution", ["next_open", "close"])
def test_lens_is_prefix_invariant(execution):
    data = generate_mock_ohlcv("VOL", "2y", "1d", sigma=1.0, seed=7)
    lens, _ = _synthetic_lens(data)
    strat = _ma(stop_loss_pct=1, take_profit_pct=1, trailing_pct=1.5, execution=execution)
    full = strat.backtest(data, bars_per_year=252, lens=lens)
    for k in (40, 41, 120, 300, len(data) - 1):
        part = strat.backtest(data.iloc[:k], bars_per_year=252, lens=lens)
        pd.testing.assert_series_equal(part.equity_curve, full.equity_curve.iloc[: len(part.equity_curve)],
                                       check_exact=True)


def test_empty_lens_gives_the_prudent_result_bit_for_bit():
    data = generate_mock_ohlcv("VOL", "2y", "1d", sigma=1.0, seed=7)
    kw = dict(stop_loss_pct=1, take_profit_pct=1, fee_bps=5)
    plain = _ma(**kw).backtest(data, bars_per_year=252)
    empty = pd.DataFrame({"high": [], "low": []}, index=pd.DatetimeIndex([]))
    res = _ma(**kw).backtest(data, bars_per_year=252, lens=empty)
    pd.testing.assert_series_equal(res.equity_curve, plain.equity_curve, check_exact=True)
    pd.testing.assert_frame_equal(res.trades, plain.trades, check_exact=True)
    assert res.metrics["lens"]["resolved"] == 0
    assert res.metrics["lens"]["unresolved"] == res.metrics["lens"]["ambiguous_bars"] > 0
