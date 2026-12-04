"""Griglia SMA per l'API (voce 15, contratto I10): inizio comune e calcolo a blocchi."""

import pandas as pd
import pytest

from strategy.optimization import sma_grid_in_blocks, sma_grid_start, sma_grid_vectorized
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
