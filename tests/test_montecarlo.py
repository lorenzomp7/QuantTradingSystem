"""Monte Carlo sull'ordine dei trade (punto 17 del Piano)."""

import json

import numpy as np
import pandas as pd
import pytest

from strategy.quant_model import MovingAverageCrossover, StrategyParams
from strategy.research import monte_carlo
from utils.data_fetcher import generate_mock_ohlcv


def _trades(net_pcts, status=None) -> pd.DataFrame:
    status = status or ["closed"] * len(net_pcts)
    return pd.DataFrame({"net_pct": [float(v) for v in net_pcts], "status": status})


MIXED = _trades([10, -20, 10, 5, -3, 7, -12, 4, 2, -1, 8, -6])


def test_actual_path_by_hand():
    # Fattori 1.1, 0.8, 1.1: equity 1 → 1.1 → 0.88 → 0.968. Drawdown peggiore 0.88/1.1 − 1 = −20%.
    out = monte_carlo(_trades([10, -20, 10]), n=50, seed=1)
    assert out["trades"] == 3
    assert out["actual"]["final_return_pct"] == pytest.approx(-3.2)
    assert out["actual"]["max_drawdown_pct"] == pytest.approx(-20.0)


def test_first_trade_losing_uses_initial_capital_as_peak():
    # Fattori 0.9, 1.2, 0.95: equity 0.9 → 1.08 → 1.026. Il primo massimo è il capitale iniziale (1),
    # quindi il drawdown peggiore è −10% e non 0 (primo punto) né −5% (1.026 / 1.08 − 1).
    out = monte_carlo(_trades([-10, 20, -5]), n=10, seed=1)
    assert out["actual"]["max_drawdown_pct"] == pytest.approx(-10.0)
    assert out["actual"]["final_return_pct"] == pytest.approx(2.6)


@pytest.mark.parametrize(("k", "warning"), [(29, True), (30, False)])
def test_sample_warning_boundary(k, warning):
    assert monte_carlo(_trades([1.0, -0.5] * 15)[:k], n=5, seed=1)["sample_warning"] is warning


def test_result_does_not_depend_on_chunks(monkeypatch):
    from strategy import research

    for method in ("shuffle", "bootstrap"):
        whole = monte_carlo(MIXED, n=257, seed=4, method=method)
        monkeypatch.setattr(research, "_MC_CHUNK_VALUES", 7 * len(MIXED))     # blocchi da 7 scenari
        assert monte_carlo(MIXED, n=257, seed=4, method=method) == whole
        monkeypatch.setattr(research, "_MC_CHUNK_VALUES", 1)                  # uno scenario per blocco
        assert monte_carlo(MIXED, n=257, seed=4, method=method) == whole
        monkeypatch.undo()


def test_exposure_scales_each_trade():
    # Con il 50% investito i fattori diventano 1 + 0.5 · net: 1.05, 0.9, 1.05.
    out = monte_carlo(_trades([10, -20, 10]), n=50, seed=1, exposure=0.5)
    assert out["actual"]["final_return_pct"] == pytest.approx((1.05 * 0.9 * 1.05 - 1) * 100)
    assert out["actual"]["max_drawdown_pct"] == pytest.approx((0.9 * 1.05 / 1.05 - 1) * 100)


@pytest.mark.parametrize("method", ["shuffle", "bootstrap"])
def test_fixed_seed_is_reproducible(method):
    a = monte_carlo(MIXED, n=300, seed=7, method=method)
    b = monte_carlo(MIXED, n=300, seed=7, method=method)
    assert a == b
    c = monte_carlo(MIXED, n=300, seed=8, method=method)
    assert c["max_drawdown_pct"] != a["max_drawdown_pct"]


def test_shuffle_keeps_final_return_and_median_equals_actual():
    out = monte_carlo(MIXED, n=500, seed=3, method="shuffle")
    final = out["final_return_pct"]
    # Il prodotto dei fattori non dipende dall'ordine: tutti i percentili coincidono col reale.
    assert final["p50"] == out["actual"]["final_return_pct"]
    assert final["p5"] == final["p95"] == final["p50"]
    dd = out["max_drawdown_pct"]
    assert dd["p5"] <= dd["p25"] <= dd["p50"] <= dd["p75"] <= dd["p95"] <= 0
    assert dd["p5"] < dd["p95"]          # l'ordine cambia il drawdown


def test_bootstrap_varies_final_return():
    out = monte_carlo(MIXED, n=500, seed=3, method="bootstrap")
    final = out["final_return_pct"]
    assert final["p5"] < final["p50"] < final["p95"]
    assert out["method"] == "bootstrap" and out["simulations"] == 500


def test_open_trade_is_ignored():
    with_open = _trades([10, -20, 10, 50], status=["closed", "closed", "closed", "open"])
    assert monte_carlo(with_open, n=20, seed=1) == monte_carlo(_trades([10, -20, 10]), n=20, seed=1)


def test_no_closed_trades_gives_clear_empty_result():
    for table in (_trades([]), _trades([5.0], status=["open"])):
        out = monte_carlo(table, n=100, seed=1)
        assert out["trades"] == 0
        assert out["actual"] is None
        assert out["final_return_pct"] is None and out["max_drawdown_pct"] is None
        assert "nessun trade chiuso" in out["note"]


def test_accepts_list_of_dicts_from_json():
    rows = [{"net_pct": v, "status": "closed"} for v in (10.0, -20.0, 10.0)]
    assert monte_carlo(rows, n=40, seed=2) == monte_carlo(_trades([10, -20, 10]), n=40, seed=2)


def test_rejects_invalid_arguments():
    with pytest.raises(ValueError):
        monte_carlo(MIXED, n=0)
    with pytest.raises(ValueError):
        monte_carlo(MIXED, method="permute")
    for exposure in (0, -0.5, 1.5):
        with pytest.raises(ValueError):
            monte_carlo(MIXED, exposure=exposure)
    with pytest.raises(ValueError):
        monte_carlo(pd.DataFrame({"pnl": [1.0]}))
    for bad in ({"n": True}, {"n": 10_001}, {"n": 2.0}, {"exposure": True}):
        with pytest.raises(ValueError):
            monte_carlo(MIXED, **bad)
    with pytest.raises(ValueError, match="n · trade"):
        monte_carlo(_trades([1.0] * 5000), n=10_000)
    for seed in (-1, 2**32, True, 1.5):
        with pytest.raises(ValueError, match="seed"):
            monte_carlo(MIXED, seed=seed)
    assert monte_carlo(MIXED, n=3, seed=2**32 - 1)["seed"] == 2**32 - 1


@pytest.mark.parametrize("size", [100.0, 50.0])
def test_actual_matches_backtest_equity_at_last_exit(size):
    data = generate_mock_ohlcv("MC", period="5y")
    res = MovingAverageCrossover(StrategyParams(short_window=10, long_window=30, fee_bps=10,
                                                position_size_pct=size)).backtest(data, bars_per_year=252)
    closed = res.round_trips[res.round_trips["status"] == "closed"]
    assert len(closed) > 5
    out = monte_carlo(res.round_trips, n=10, seed=1, exposure=size / 100)
    # Fuori dai trade l'equity non si muove: dopo l'ultima uscita vale capitale × Π fattori.
    last_exit = closed["exit_time"].iloc[-1]
    expected = (res.equity_curve.loc[last_exit] / res.metrics["initial_capital"] - 1) * 100
    assert out["actual"]["final_return_pct"] == pytest.approx(expected, abs=1e-4)


def test_pinned_numbers_same_on_every_version():
    # Valori fissati con numpy 2.5 / pandas 2.3 e ricontrollati con pandas 3.0.2 (quello di Pyodide):
    # RandomState ha una sequenza stabile, quindi server e browser devono dare questi numeri.
    boot = monte_carlo(MIXED, n=200, seed=11, method="bootstrap")
    assert boot["final_return_pct"] == {"p5": -41.6476, "p25": -20.7307, "p50": 4.2311, "p75": 27.8937,
                                        "p95": 58.3393}
    assert boot["max_drawdown_pct"]["p5"] == -49.3565
    shuffle = monte_carlo(MIXED, n=200, seed=11)
    assert shuffle["max_drawdown_pct"] == {"p5": -34.4858, "p25": -29.6, "p50": -24.8, "p75": -20.8, "p95": -20.0}


def test_result_is_plain_json():
    out = monte_carlo(MIXED, n=100, seed=5, method="bootstrap")
    assert json.loads(json.dumps(out, allow_nan=False)) == out
    assert isinstance(out["final_return_pct"]["p50"], float)
    assert np.isfinite(out["max_drawdown_pct"]["p5"])
