"""QA voci 76/88/95: combinazioni di opzioni (genetico + eb + soglia, più strategie nel walk-forward)."""

import numpy as np
import pytest

from strategy import research
from strategy.quant_model import StrategyParams
from utils.data_fetcher import generate_mock_ohlcv

MA, RSI = "moving_average_crossover", "rsi_macd_fuzzy"
SPACE = {"short_window": (5, 20), "long_window": (30, 80)}


def _tail_changed(data, first_bar):
    d = data.copy()
    n = len(d) - first_bar
    for col in ("open", "high", "low", "close"):
        if col in d:
            d.iloc[first_bar:, d.columns.get_loc(col)] *= np.linspace(1.0, 1.8, n)
    return d


@pytest.fixture(scope="module")
def data():
    return generate_mock_ohlcv("QA", "5y", seed=11)


def _holdout(d, **kw):
    return research.holdout_validation(None, d, None, base_params=StrategyParams(), method="genetic", seed=5,
                                       space=SPACE, population=8, generations=4, **kw)


@pytest.mark.parametrize("extra", [{"select": "eb"}, {"select": "eb", "min_round_trips": 3},
                                   {"min_round_trips": 3}])
def test_qa_genetic_same_seed_same_result_and_test_bars_do_not_change_choice(data, extra):
    first = _holdout(data, **extra)
    again = _holdout(data, **extra)
    assert first["chosen"] == again["chosen"] and first["candidates"] == again["candidates"]
    other = _holdout(_tail_changed(data, round(len(data) * 0.7)), **extra)
    assert other["chosen"] == first["chosen"]
    assert [r["score"] for r in other["candidates"]] == [r["score"] for r in first["candidates"]]


@pytest.mark.parametrize("select,min_trades", [("score", 0), ("eb", 0), ("eb", 2)])
def test_qa_walk_forward_two_strategies_choice_ignores_test_bars(data, select, min_trades):
    cands = [{"strategy": MA, "short_window": 10, "long_window": 40}, {"strategy": RSI}]
    kw = dict(train_bars=400, test_bars=150, base_params=StrategyParams(), select=select, min_round_trips=min_trades)
    a = research.walk_forward(None, data, cands, **kw)
    changed = _tail_changed(data, len(data) - 150)
    b = research.walk_forward(None, changed, cands, **kw)
    assert a["folds"][0]["chosen"] == b["folds"][0]["chosen"]
    assert a["folds"][0]["chosen_strategy"] == b["folds"][0]["chosen_strategy"]
    assert sum(a["strategy_counts"].values()) == len(a["folds"])
