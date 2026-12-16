"""Griglia SMA per l'API (voce 15, contratto I10): inizio comune e calcolo a blocchi."""

import numpy as np
import pandas as pd
import pytest

from strategy.metrics import MIN_TRADES_FOR_STATS
from strategy.optimization import (
    NOT_ENOUGH_TRADES,
    NotEnoughTrades,
    genetic_search,
    grid_search,
    sma_grid_in_blocks,
    sma_grid_start,
    sma_grid_vectorized,
)
from strategy.quant_model import MovingAverageCrossover, StrategyParams
from utils.data_fetcher import generate_mock_ohlcv


@pytest.fixture
def data() -> pd.DataFrame:
    return generate_mock_ohlcv("GRID", period="2y")


def _key(r):
    return r["parameters"]["short_window"], r["parameters"]["long_window"]


def test_grid_start_is_longest_warmup_that_fits(data):
    assert sma_grid_start(data, [5, 10], [20, 60, 120]) == data.index[119]
    # Una finestra lunga oltre i dati non conta (come sma_grid_vectorized, che la scarta).
    assert sma_grid_start(data, [5], [50, len(data) + 1]) == data.index[49]
    # Uno `start` più tardo vince sul riscaldamento; uno più presto no.
    assert sma_grid_start(data, [5], [50], start=data.index[300]) == data.index[300]
    assert sma_grid_start(data, [5], [50], start=data.index[10]) == data.index[49]
    # Le coppie con corta >= lunga non contano.
    assert sma_grid_start(data, [5, 200], [50, 100]) == data.index[99]


def test_grid_start_without_any_pair_is_a_clear_error(data):
    with pytest.raises(ValueError, match="Nessuna coppia"):
        sma_grid_start(data, [5], [len(data) + 1])
    with pytest.raises(ValueError, match="Nessuna coppia"):
        sma_grid_start(data, [50], [20])


def test_grid_start_matches_the_vectorized_period(data):
    shorts, longs = [5, 10], [20, 60, 120]
    start = sma_grid_start(data, shorts, longs)
    vec = {_key(r): r for r in sma_grid_vectorized(data, shorts, longs, StrategyParams(), bars_per_year=252)}
    direct = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20)).backtest(
        data, bars_per_year=252, start=start).metrics
    assert vec[(5, 20)]["metrics"]["total_return_pct"] == pytest.approx(direct["total_return_pct"], abs=0.011)
    assert direct["bars"] == len(data) - 119


@pytest.mark.parametrize("max_matrix", [1, 700, 5_000, 10**9])
@pytest.mark.parametrize("base", [StrategyParams(fee_bps=7), StrategyParams(fee_bps=3, execution="close"),
                                  StrategyParams(position_size_pct=50)])
def test_blocks_give_the_same_cells_as_one_matrix(data, max_matrix, base):
    shorts, longs = [3, 5, 10, 20], [15, 30, 60, 90, 120]
    one = sma_grid_vectorized(data, shorts, longs, base, bars_per_year=252)
    blocks = sma_grid_in_blocks(data, shorts, longs, base, bars_per_year=252, max_matrix=max_matrix)
    assert {_key(r): r for r in blocks} == {_key(r): r for r in one}
    assert [r["score"] for r in blocks] == sorted((r["score"] for r in blocks), reverse=True)


def test_blocks_with_measured_bars_per_year_and_start(data):
    shorts, longs = [5, 10], [20, 60]
    start = data.index[200]
    one = sma_grid_vectorized(data, shorts, longs, StrategyParams(), start=start)
    blocks = sma_grid_in_blocks(data, shorts, longs, StrategyParams(), start=start, max_matrix=1)
    assert {_key(r): r for r in blocks} == {_key(r): r for r in one}


def test_blocks_reject_bad_budget(data):
    with pytest.raises(ValueError):
        sma_grid_in_blocks(data, [5], [20], StrategyParams(), max_matrix=0)


# ---------------------------------------------------- Voce 88: trade chiusi minimi
GRID = {"short_window": [5, 10, 20], "long_window": [30, 60, 100]}
SPACE = {"short_window": (5, 30), "long_window": (40, 150)}


@pytest.fixture
def research_data() -> pd.DataFrame:
    return generate_mock_ohlcv("RESEARCH", period="5y")


def test_88_1_rows_have_round_trips_and_sample_warning(research_data):
    rows = grid_search(MovingAverageCrossover, research_data, GRID, StrategyParams(fee_bps=5))
    assert rows
    for r in rows:
        rt = r["metrics"]["round_trips"]
        assert isinstance(rt, int) and rt >= 0
        assert r["sample_warning"] is (rt < MIN_TRADES_FOR_STATS)
        assert "excluded" not in r and "excluded_reason" not in r        # opzioni spente: solo le chiavi decise


def test_88_1_vectorized_equals_grid_search_with_round_trips(research_data):
    base = StrategyParams(fee_bps=5)
    shorts, longs = [5, 10, 20], [30, 60, 100]
    vec = sma_grid_vectorized(research_data, shorts, longs, base)
    loop = grid_search(MovingAverageCrossover, research_data, GRID, base)
    assert {_key(r): r for r in vec} == {_key(r): r for r in loop}
    assert all("round_trips" in r["metrics"] and "sample_warning" in r for r in vec)


def _synthetic() -> pd.DataFrame:
    """
    600 barre: salita, discesa, salita, con un'ondina di 9 barre. Le medie lunghe (2,60) fanno 2 trade chiusi e
    prendono quasi tutto il rialzo; le corte (2,4) seguono l'ondina con 59 trade e rendono meno.
    """
    t = np.arange(600)
    trend = np.concatenate([np.linspace(0, np.log(2), 200), np.log(2) + np.linspace(0, np.log(0.6), 100),
                            np.log(2) + np.log(0.6) + np.linspace(0, np.log(2), 300)])
    close = 100 * np.exp(trend) * (1 + 0.02 * np.sin(2 * np.pi * t / 9))
    open_ = np.concatenate([[close[0]], close[:-1]])
    return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) * 1.001,
                         "low": np.minimum(open_, close) * 0.999, "close": close, "volume": 1e6},
                        index=pd.bdate_range("2020-01-01", periods=600))


SYN_GRID = {"short_window": [2, 3], "long_window": [4, 60]}


def test_88_2_few_trades_win_without_the_option_and_lose_with_it():
    data = _synthetic()
    base = StrategyParams()
    plain = grid_search(MovingAverageCrossover, data, SYN_GRID, base, objective="total_return")
    assert plain[0]["parameters"]["long_window"] == 60 and plain[0]["metrics"]["round_trips"] < 5
    rows = grid_search(MovingAverageCrossover, data, SYN_GRID, base, objective="total_return", min_round_trips=30)
    assert rows[0]["parameters"] == {"short_window": 2, "long_window": 4}
    assert rows[0]["metrics"]["round_trips"] >= 30 and rows[0]["excluded"] is False
    assert [r["excluded"] for r in rows] == [False, False, True, True]          # le escluse vanno in fondo
    assert len(rows) == len(plain) == 4                                         # restano nella lista
    few = next(r for r in rows if r["parameters"] == {"short_window": 2, "long_window": 60})
    assert few["excluded_reason"] == "esclusa: 2 trade chiusi" and few["metrics"]["round_trips"] == 2
    assert "excluded_reason" not in rows[0]
    # La riga esclusa ha lo stesso punteggio di prima: cambia solo la posizione.
    assert few["score"] == next(r for r in plain if r["parameters"] == few["parameters"])["score"]


def test_88_2_zero_is_identical_to_no_option(research_data):
    base = StrategyParams(fee_bps=5)
    assert grid_search(MovingAverageCrossover, research_data, GRID, base, min_round_trips=0) == \
        grid_search(MovingAverageCrossover, research_data, GRID, base)


def test_88_2_golden_default_grid_is_unchanged(research_data):
    # Ordine e punteggi registrati con la versione precedente (4cfd724), commissione 5 bps.
    rows = grid_search(MovingAverageCrossover, research_data, GRID, StrategyParams(fee_bps=5))
    got = [(r["parameters"]["short_window"], r["parameters"]["long_window"], r["score"]) for r in rows]
    assert got == [(5, 60, -0.437), (10, 30, -0.62), (10, 60, -0.705), (5, 30, -0.713), (20, 30, -0.714),
                   (10, 100, -0.74), (5, 100, -0.75), (20, 60, -0.802), (20, 100, -0.919)]


def test_88_2_unreachable_threshold_is_a_clear_error():
    with pytest.raises(NotEnoughTrades, match="Nessuna combinazione ha almeno 400 trade chiusi nel training") as exc:
        grid_search(MovingAverageCrossover, _synthetic(), SYN_GRID, StrategyParams(), objective="total_return",
                    min_round_trips=400)
    assert str(exc.value) == NOT_ENOUGH_TRADES.format(n=400) and isinstance(exc.value, ValueError)


@pytest.mark.parametrize("bad", [-1, 501, 1.5, "10", True, None])
def test_88_2_threshold_must_be_an_int_between_0_and_500(bad):
    with pytest.raises(ValueError, match="min_round_trips deve essere un intero tra 0 e 500"):
        grid_search(MovingAverageCrossover, _synthetic(), SYN_GRID, StrategyParams(), min_round_trips=bad)


def test_88_3_genetic_default_is_unchanged(research_data):
    out = genetic_search(MovingAverageCrossover, research_data, SPACE, StrategyParams(fee_bps=5), population=8,
                         generations=4, seed=3)
    assert (out["best"]["parameters"], out["best"]["score"], out["evaluations"], out["history"]) == \
        ({"short_window": 5, "long_window": 66}, -0.572, 16, [-0.572] * 4)
    zero = genetic_search(MovingAverageCrossover, research_data, SPACE, StrategyParams(fee_bps=5), population=8,
                          generations=4, seed=3, min_round_trips=0)
    assert zero == out


def test_88_3_genetic_with_threshold_is_repeatable_and_respects_it():
    data, base = _synthetic(), StrategyParams()
    kw = dict(population=10, generations=5, seed=4, objective="total_return", min_round_trips=30)
    space = {"short_window": (2, 3), "long_window": (4, 60)}
    a = genetic_search(MovingAverageCrossover, data, space, base, **kw)
    b = genetic_search(MovingAverageCrossover, data, space, base, **kw)
    assert a == b
    assert a["best"]["metrics"]["round_trips"] >= 30 and a["best"]["excluded"] is False
    free = genetic_search(MovingAverageCrossover, data, space, base, **{**kw, "min_round_trips": 0})
    assert free["best"]["score"] >= a["best"]["score"]


def test_88_3_genetic_unreachable_threshold_is_not_enough_trades():
    with pytest.raises(NotEnoughTrades, match="almeno 400 trade chiusi"):
        genetic_search(MovingAverageCrossover, _synthetic(), {"short_window": (2, 3), "long_window": (4, 60)},
                       StrategyParams(), population=6, generations=2, objective="total_return", min_round_trips=400)


def test_88_3_genetic_external_evaluate_rows_with_excluded_never_win():
    def evaluate(p):
        return {"parameters": dict(p), "score": 100.0 - p["long_window"], "excluded": p["long_window"] < 40}

    out = genetic_search(MovingAverageCrossover, _synthetic(), {"short_window": (2, 3), "long_window": (4, 60)},
                         StrategyParams(), population=10, generations=5, seed=1, evaluate=evaluate)
    assert out["best"]["parameters"]["long_window"] >= 40
