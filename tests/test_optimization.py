"""Griglia SMA per l'API (voce 15, contratto I10): inizio comune e calcolo a blocchi."""

import numpy as np
import pandas as pd
import pytest

from strategy.metrics import MIN_TRADES_FOR_STATS
from strategy.optimization import (
    NOT_ENOUGH_TRADES,
    NotEnoughTrades,
    eb_shrink,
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


# ------------------------------------------------ Voce 95: Empirical Bayes (correzione del vincitore)
def test_95_1_eb_shrink_follows_the_formula():
    from strategy.optimization import eb_shrink

    x, s = np.array([0.0, 3.0]), np.array([1.0, 3.0])
    out = eb_shrink(x, s)
    m = (0.0 / 1 + 3.0 / 9) / (1 + 1 / 9)                                  # media pesata con pesi 1/s²
    assert out["m"] == pytest.approx(m) == pytest.approx(0.3)
    tau2 = max(0.0, np.var(x) - np.mean(s ** 2))                           # ddof=0 e media degli s²
    assert out["tau2"] == tau2 == 0.0                                      # 2.25 − 5 < 0
    assert np.allclose(out["shrunk"], m)                                   # τ² = 0: tutti a m
    y, t = np.array([0.0, 10.0, -10.0, 5.0]), np.ones(4)
    got = eb_shrink(y, t)
    var = np.var(y)                                                        # ddof=0
    tau2 = var - 1.0
    assert got["tau2"] == pytest.approx(tau2) and got["m"] == pytest.approx(y.mean())
    assert np.allclose(got["shrunk"], got["m"] + tau2 / (tau2 + t ** 2) * (y - got["m"]))
    assert isinstance(got["shrunk"], np.ndarray) and got["shrunk"].shape == (4,)


def test_95_1_eb_shrink_with_small_variance_gives_the_weighted_mean_to_everyone():
    from strategy.optimization import eb_shrink

    out = eb_shrink([1.0, 1.1, 0.9], [1.0, 1.0, 1.0])                     # var 0,0067 < media s² = 1
    assert out["tau2"] == 0.0 and np.all(out["shrunk"] == out["m"]) and out["m"] == pytest.approx(1.0)
    zero = eb_shrink([2.0, 2.0], [0.0, 0.0])                               # s = 0 e τ² = 0: vale m (0/0 non si calcola)
    assert zero["tau2"] == 0.0 and list(zero["shrunk"]) == [2.0, 2.0] and zero["m"] == 2.0


def test_95_1_the_best_of_many_noisy_candidates_is_pulled_towards_zero():
    from strategy.optimization import eb_shrink

    rng = np.random.default_rng(12345)
    s = rng.uniform(0.5, 2.0, size=50)
    x = rng.normal(0.0, s)                                                 # media vera 0 per tutti
    out = eb_shrink(x, s)
    assert x.max() > 0.5                                                   # il migliore grezzo sembra buono
    best = int(np.argmax(out["shrunk"]))
    assert abs(out["shrunk"][best]) < 0.5 * x.max()                        # il corretto è molto più vicino a 0
    assert np.all(np.abs(out["shrunk"] - out["m"]) <= np.abs(x - out["m"]) + 1e-12)   # mai oltre il grezzo


@pytest.mark.parametrize(("x", "s"), [([1.0, 2.0], [1.0]), ([], []), ([1.0], [-1.0]), ([1.0, float("nan")], [1.0, 1.0]),
                                      ([1.0], [float("inf")]), ([[1.0, 2.0]], [[1.0, 1.0]])])
def test_95_1_eb_shrink_rejects_invalid_input(x, s):
    from strategy.optimization import eb_shrink

    with pytest.raises(ValueError):
        eb_shrink(x, s)


def test_95_2_trade_stats_are_mean_and_standard_error_of_the_closed_net_trades():
    from strategy.metrics import round_trip_rows
    from strategy.optimization import _trade_stats

    idx = pd.bdate_range("2024-01-01", periods=10)
    trades = pd.DataFrame({"side": ["BUY", "SELL", "BUY", "SELL", "BUY", "SELL", "BUY"],
                           "price": [100.0, 110.0, 100.0, 95.0, 100.0, 104.0, 100.0]},
                          index=[idx[0], idx[1], idx[2], idx[3], idx[4], idx[5], idx[6]])      # l'ultimo è aperto
    n, mean, se = _trade_stats(trades, None, 10.0)
    pnl = np.array([r["net_pct"] for r in round_trip_rows(trades, None, 10.0) if r["status"] == "closed"])
    assert n == 3 == len(pnl) and mean == pytest.approx(pnl.mean())
    assert se == pytest.approx(pnl.std(ddof=1) / np.sqrt(3))
    assert mean == pytest.approx(((110 / 100 * (1 - 0.001) ** 2 - 1) + (95 / 100 * (1 - 0.001) ** 2 - 1)
                                  + (104 / 100 * (1 - 0.001) ** 2 - 1)) / 3 * 100)
    assert _trade_stats(trades.iloc[:2], None, 0.0)[0] == 1 and _trade_stats(trades.iloc[:2], None, 0.0)[2] is None
    assert _trade_stats(trades.iloc[:0], None, 0.0) == (0, None, None)


def _eb_ok(r):
    return r.get("eb") is not None and r["eb"]["shrunk_pct"] is not None


def test_95_3_grid_search_eb_adds_the_block_and_orders_by_the_corrected_value(research_data):
    base = StrategyParams(fee_bps=5)
    grid = {"short_window": [5, 10, 20, 30], "long_window": [40, 60, 100, 150]}
    plain = grid_search(MovingAverageCrossover, research_data, grid, base)
    assert all("eb" not in r for r in plain)                                 # select="score": come prima
    assert grid_search(MovingAverageCrossover, research_data, grid, base, select="score") == plain
    rows = grid_search(MovingAverageCrossover, research_data, grid, base, select="eb")
    assert {_key(r) for r in rows} == {_key(r) for r in plain}
    ok = [r for r in rows if _eb_ok(r)]
    assert ok and rows[:len(ok)] == ok, "le righe con la correzione vengono prima"
    shrunk = [r["eb"]["shrunk_pct"] for r in ok]
    assert shrunk == sorted(shrunk, reverse=True)
    for r in ok:
        e = r["eb"]
        assert set(e) == {"raw_pct", "std_error_pct", "shrunk_pct", "reduction_pct", "n"}
        assert e["n"] == r["metrics"]["round_trips"] >= 2
        assert e["reduction_pct"] == pytest.approx(e["raw_pct"] - e["shrunk_pct"])
    for r in rows[len(ok):]:
        assert r["eb"] is None                                              # meno di 2 trade o deviazione 0
    # Il punteggio e le metriche di ogni riga restano quelli di prima.
    by = {_key(r): r for r in plain}
    assert all(by[_key(r)]["score"] == r["score"] and by[_key(r)]["metrics"] == r["metrics"] for r in rows)


def test_95_3_grid_search_eb_with_the_selection_bias_picks_a_combination_with_more_trades():
    data = _synthetic()
    grid = {"short_window": [2, 3], "long_window": [4, 5, 60]}
    plain = grid_search(MovingAverageCrossover, data, grid, StrategyParams(), objective="total_return")
    assert plain[0]["parameters"]["long_window"] == 60 and plain[0]["metrics"]["round_trips"] <= 2
    rows = grid_search(MovingAverageCrossover, data, grid, StrategyParams(), objective="total_return", select="eb")
    assert rows[0]["metrics"]["round_trips"] >= 30 and rows[0]["parameters"]["long_window"] in (4, 5)
    last = [r for r in rows if r["eb"] is None]
    assert last and all(r["metrics"]["round_trips"] < 2 for r in last) and rows[-len(last):] == last


def test_95_3_grid_search_eb_with_min_round_trips_and_errors(research_data):
    base = StrategyParams()
    data = _synthetic()
    rows = grid_search(MovingAverageCrossover, data, SYN_GRID, base, objective="total_return", min_round_trips=30,
                       select="eb")
    assert [r["excluded"] for r in rows] == [False, False, True, True] and rows[0]["eb"]["n"] >= 30
    assert all(r["eb"] is None or r["eb"]["shrunk_pct"] is None for r in rows[2:])      # le escluse non si correggono
    with pytest.raises(NotEnoughTrades, match="almeno 2 trade chiusi"):         # nessuna riga con 2 trade: pool vuoto
        grid_search(MovingAverageCrossover, data.assign(open=100.0, high=100.0, low=100.0, close=100.0), SYN_GRID,
                    base, objective="total_return", select="eb")
    with pytest.raises(ValueError, match="select deve essere uno di score, eb, ricevuto 'bayes'"):
        grid_search(MovingAverageCrossover, research_data, GRID, base, select="bayes")


def test_95_5_genetic_eb_picks_the_maximum_corrected_value_among_all_valid_combinations():
    seen = []

    def evaluate(p):
        seen.append(dict(p))
        n = 4 + p["long_window"] % 7
        raw = float(p["long_window"] % 5) - 1.0
        return {"parameters": dict(p), "score": float(p["short_window"]),
                "eb": {"raw_pct": raw, "std_error_pct": 5.0 / n, "shrunk_pct": None, "reduction_pct": None, "n": n}}

    out = genetic_search(MovingAverageCrossover, _synthetic(), {"short_window": (2, 30), "long_window": (31, 90)},
                         StrategyParams(), population=10, generations=4, seed=2, evaluate=evaluate, select="eb")
    best = out["best"]
    assert best["eb"]["shrunk_pct"] is not None and set(out["eb"]) == {"m_pct", "tau2", "pool"}
    assert out["eb"]["pool"] == out["evaluations"] == len({tuple(p.values()) for p in seen})
    # Controllo con la stessa formula, a mano, su tutte le combinazioni valutate.
    from strategy.optimization import eb_shrink
    rows = [evaluate(p) for p in {tuple(p.values()): p for p in seen}.values()]
    ref = eb_shrink([r["eb"]["raw_pct"] for r in rows], [r["eb"]["std_error_pct"] for r in rows])
    assert out["eb"]["m_pct"] == pytest.approx(ref["m"]) and out["eb"]["tau2"] == pytest.approx(ref["tau2"])
    assert best["eb"]["shrunk_pct"] == pytest.approx(ref["shrunk"].max())


def test_95_5_genetic_eb_internal_evaluation_is_repeatable_and_score_search_is_unchanged(research_data):
    kw = dict(population=8, generations=4, seed=3)
    score = genetic_search(MovingAverageCrossover, research_data, SPACE, StrategyParams(fee_bps=5), **kw)
    eb = genetic_search(MovingAverageCrossover, research_data, SPACE, StrategyParams(fee_bps=5), select="eb", **kw)
    assert eb == genetic_search(MovingAverageCrossover, research_data, SPACE, StrategyParams(fee_bps=5), select="eb", **kw)
    assert eb["history"] == score["history"] and eb["evaluations"] == score["evaluations"]       # la ricerca è la stessa
    assert "eb" not in score and "eb" in eb and eb["best"]["eb"]["n"] == eb["best"]["metrics"]["round_trips"]


def test_95_5_genetic_eb_without_valid_pool_is_not_enough_trades():
    flat = _synthetic().assign(open=100.0, high=100.0, low=100.0, close=100.0)
    with pytest.raises(NotEnoughTrades, match="almeno 2 trade chiusi"):
        genetic_search(MovingAverageCrossover, flat, {"short_window": (2, 3), "long_window": (4, 60)}, StrategyParams(),
                       population=6, generations=2, objective="total_return", select="eb")


def test_eb_raw_leaves_out_a_float_noise_standard_error():
    from strategy.optimization import _pnl_stats, eb_raw

    n, mean, se = _pnl_stats([0.3, 0.1 + 0.2, 0.3 + 1e-15])          # trade uguali a meno del rumore di float
    assert n == 3 and 0 < se < 1e-9
    assert eb_raw((n, mean, se)) is None
    assert eb_raw((3, 1e6, 5e-4)) is None                              # relativo alla media
    assert eb_raw((3, 0.3, 7e-15)) is None
    assert eb_raw((3, 0.3, 0.01))["std_error_pct"] == 0.01             # errore vero: resta nel gruppo


def test_eb_shrink_raises_when_the_result_is_not_finite():
    with pytest.raises(ValueError):
        eb_shrink([1.0, 2.0], [1e-200, 1e-200])                        # 1/s² va in overflow
