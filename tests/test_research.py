"""Studi di ricerca: costi × slippage e walk-forward (integrazione QTS 4)."""

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from strategy.quant_model import MovingAverageCrossover, StrategyParams
from strategy.research import (
    _degradation,
    cost_sensitivity,
    holdout_validation,
    jesse_score,
    walk_forward,
    window_returns,
)
from utils.data_fetcher import generate_mock_ohlcv


@pytest.fixture
def data() -> pd.DataFrame:
    return generate_mock_ohlcv("RESEARCH", period="5y")


CANDIDATES = [{"short_window": 5, "long_window": 20}, {"short_window": 10, "long_window": 50},
              {"short_window": 20, "long_window": 100}]


# --------------------------------------------------------- Costi × slippage
def test_cost_sensitivity_rows_and_order(data):
    strat = MovingAverageCrossover(StrategyParams(fee_bps=5))
    out = cost_sensitivity(strat, data, fee_multipliers=(1, 2, 3), slippage_bps=(0, 5), bars_per_year=252)
    rows = out["rows"]
    assert len(rows) == 6
    assert {(r["fee_multiplier"], r["slippage_bps"]) for r in rows} == {(m, s) for m in (1, 2, 3) for s in (0, 5)}
    by = {(r["fee_multiplier"], r["slippage_bps"]): r for r in rows}
    # Più costi, rendimento più basso a parità di trade (le posizioni non cambiano).
    assert by[(1, 0)]["total_return_pct"] > by[(2, 0)]["total_return_pct"] > by[(3, 0)]["total_return_pct"]
    assert by[(1, 0)]["total_return_pct"] > by[(1, 5)]["total_return_pct"]
    assert len({r["num_trades"] for r in rows}) == 1
    # Il caso base coincide con il backtest normale.
    base = strat.backtest(data, bars_per_year=252).metrics
    assert by[(1, 0)]["total_return_pct"] == base["total_return_pct"]
    assert by[(1, 0)]["effective_cost_bps"] == 5 and by[(3, 5)]["effective_cost_bps"] == 20
    assert out["ranking"][0] == "fee×1 + 0 bps"


def test_cost_sensitivity_break_even_bracket():
    # Serie con piccolo guadagno: a costi alti il rendimento cambia segno.
    idx = pd.date_range("2024-01-01", periods=300, freq="B")
    close = pd.Series(100 + np.sin(np.arange(300) / 6) * 3 + np.arange(300) * 0.02, index=idx)
    df = pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 1.0})
    strat = MovingAverageCrossover(StrategyParams(short_window=3, long_window=8, fee_bps=5))
    out = cost_sensitivity(strat, df, fee_multipliers=(0, 1, 5, 20, 60), slippage_bps=(0,), bars_per_year=252)
    returns = [r["total_return_pct"] for r in sorted(out["rows"], key=lambda r: r["fee_multiplier"])]
    assert returns[0] > 0 > returns[-1]
    assert out["break_even_brackets"] == [{"slippage_bps": 0, "fee_multiplier_interval": [20, 60]}]


# -------------------------------------------------------------- Finestre
def test_window_starts_flat_and_liquidates(data):
    strat = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20, fee_bps=10))
    r = window_returns(strat, data, 300, 400)
    assert len(r.returns) == 100 and r.returns.index[0] == data.index[300]
    assert r.positions.iloc[0] == 0          # parte senza posizione
    assert r.turnover.iloc[-1] == r.positions.iloc[-1]  # liquida all'ultima barra
    assert (r.turnover >= 0).all()


def test_window_uses_no_data_after_its_end(data):
    strat = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20))
    a = window_returns(strat, data, 300, 400).returns
    changed = data.copy()
    changed.iloc[400:, :] *= 3.0             # dati dopo la finestra: non devono contare
    b = window_returns(strat, changed, 300, 400).returns
    pd.testing.assert_series_equal(a, b)


# ---------------------------------------------------------- Walk-forward
def test_walk_forward_structure(data):
    out = walk_forward(MovingAverageCrossover, data, CANDIDATES, train_bars=400, test_bars=150,
                       holdout_bars=150, max_folds=3, base_params=StrategyParams(fee_bps=5), bars_per_year=252)
    assert len(out["folds"]) == 3
    holdout_start = pd.Timestamp(out["holdout"]["test_start"])
    for fold in out["folds"]:
        assert pd.Timestamp(fold["training_end"]) < pd.Timestamp(fold["test_start"])
        assert pd.Timestamp(fold["test_end"]) < holdout_start   # il finale non entra mai nei fold
        assert fold["chosen"] in [c for c in CANDIDATES]
        assert fold["chosen"] == max(fold["training"], key=lambda t: t["score"])["parameters"]
    assert pd.Timestamp(out["holdout"]["training_end"]) < holdout_start
    assert out["oos"]["bars"] == 3 * 150
    assert out["mode"] == "locked"


def test_walk_forward_selection_ignores_test_data(data):
    kwargs = dict(train_bars=400, test_bars=150, holdout_bars=0, max_folds=1,
                  base_params=StrategyParams(fee_bps=5), bars_per_year=252)
    a = walk_forward(MovingAverageCrossover, data, CANDIDATES, **kwargs)
    changed = data.copy()
    changed.iloc[400:, :] = changed.iloc[400:, :].values[::-1]  # test diverso
    b = walk_forward(MovingAverageCrossover, changed, CANDIDATES, **kwargs)
    assert a["folds"][0]["chosen"] == b["folds"][0]["chosen"]
    assert a["folds"][0]["training"] == b["folds"][0]["training"]
    assert a["folds"][0]["test"] != b["folds"][0]["test"]


def test_walk_forward_rejects_short_data(data):
    with pytest.raises(ValueError):
        walk_forward(MovingAverageCrossover, data.head(300), CANDIDATES, train_bars=200, test_bars=100,
                     holdout_bars=50, base_params=StrategyParams())


def test_walk_forward_expanding_training(data):
    out = walk_forward(MovingAverageCrossover, data, CANDIDATES[:2], train_bars=300, test_bars=200,
                       holdout_bars=0, max_folds=2, training="expanding",
                       base_params=StrategyParams(), bars_per_year=252)
    assert out["folds"][1]["training_start"] == data.index[0].strftime("%Y-%m-%d")


@pytest.mark.parametrize("training", ["rolling", "expanding"])
def test_walk_forward_training_starts_after_longest_warmup(data, training):
    from strategy.research import _window_metrics

    # Riscaldamento più lungo: SMA 100 → barra 99. Ogni fold valuta i candidati da max(inizio, 99).
    out = walk_forward(MovingAverageCrossover, data, CANDIDATES, train_bars=300, test_bars=150, holdout_bars=150,
                       max_folds=3, objective="sharpe", training=training,
                       base_params=StrategyParams(fee_bps=5), bars_per_year=252)
    for fold, boundary in zip(out["folds"] + [out["holdout"]], (300, 450, 600, len(data) - 150)):
        start = 0 if training == "expanding" else boundary - 300
        first = max(start, 99)
        assert fold["training_start"] == data.index[start].strftime("%Y-%m-%d")
        assert fold["training_evaluated_from"] == data.index[first].strftime("%Y-%m-%d")
        for row in fold["training"]:
            strat = MovingAverageCrossover(StrategyParams(fee_bps=5, **row["parameters"]))
            m, _ = _window_metrics(strat, data, first, boundary, 252)
            assert row["score"] == m["sharpe_ratio"]       # tutti sullo stesso tratto, dopo il riscaldamento
    # Il primo fold «rolling» parte dalla barra 0 ma è valutato dalla 99; il terzo parte dalla 300.
    assert out["folds"][0]["training_evaluated_from"] == data.index[99].strftime("%Y-%m-%d")
    if training == "rolling":
        assert out["folds"][2]["training_evaluated_from"] == out["folds"][2]["training_start"]


def test_walk_forward_short_training_after_warmup_is_a_clear_error(data):
    # SMA 150: riscaldamento di 149 barre, il primo training ne ha 150 → resta 1 barra valutabile.
    with pytest.raises(ValueError, match=r"long_window.: 150.*riscaldamento di 149 barre, ne resta 1 da valutare"):
        walk_forward(MovingAverageCrossover, data, [{"short_window": 10, "long_window": 150}], train_bars=150,
                     test_bars=100, max_folds=2, base_params=StrategyParams())
    # Con 2 barre valutabili si può (il riscaldamento lo decide il candidato più lento).
    out = walk_forward(MovingAverageCrossover, data, [{"short_window": 10, "long_window": 149}], train_bars=150,
                       test_bars=100, max_folds=1, base_params=StrategyParams())
    assert out["folds"][0]["training_evaluated_from"] == data.index[148].strftime("%Y-%m-%d")


def test_walk_forward_altered_test_bars_do_not_change_earlier_choices(data):
    kwargs = dict(train_bars=300, test_bars=150, holdout_bars=150, max_folds=4, objective="sharpe",
                  base_params=StrategyParams(fee_bps=5), bars_per_year=252)
    a = walk_forward(MovingAverageCrossover, data, CANDIDATES, **kwargs)
    changed = data.copy()
    changed.iloc[600:, :] = changed.iloc[600:, :].to_numpy()[::-1] * 0.6    # dal test del terzo fold in poi
    b = walk_forward(MovingAverageCrossover, changed, CANDIDATES, **kwargs)
    for i in (0, 1, 2):                      # i fold con training prima della barra 600: stesse scelte e punteggi
        assert a["folds"][i]["chosen"] == b["folds"][i]["chosen"]
        assert a["folds"][i]["training"] == b["folds"][i]["training"]
    assert a["folds"][2]["test"] != b["folds"][2]["test"]


# ----------------------------------------------------------------- API
def test_costs_endpoint():
    import main

    with TestClient(main.app) as client:
        r = client.get("/api/backtest/costs", params={"symbol": "SPY", "short_window": 10, "long_window": 30,
                                                      "period": "2y"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert len(body["rows"]) == 6
        assert body["rows"][0]["bars_per_year"] == 252


def test_window_trade_prices_use_execution_bar_open(data):
    from strategy.research import _window_trades

    strat = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20))
    w = window_returns(strat, data, 300, 400)
    trades = _window_trades(w)
    change = w.positions.diff().fillna(w.positions)
    first = change[change != 0].index[0]
    # La posizione cambia sulla barra dopo il segnale: l'ordine si esegue al suo open.
    assert trades.loc[first, "price"] == data.loc[first, "open"]
    if w.positions.iloc[-1] > 0:
        assert trades.iloc[-1]["side"] == "SELL" and trades.iloc[-1]["price"] == w.close.iloc[-1]
    # Con execution="close" il prezzo torna il close della barra del segnale (quella prima).
    w_close = window_returns(MovingAverageCrossover(StrategyParams(short_window=5, long_window=20, execution="close")),
                             data, 300, 400)
    i = w_close.close.index.get_loc(first)
    assert _window_trades(w_close).loc[first, "price"] == w_close.close.iloc[i - 1]


def test_walk_forward_oos_has_buy_and_hold(data):
    out = walk_forward(MovingAverageCrossover, data, CANDIDATES[:2], train_bars=400, test_bars=150,
                       max_folds=2, base_params=StrategyParams(), bars_per_year=252)
    # Buy & Hold di ogni finestra come nel backtest: compra all'open della seconda barra della
    # finestra, paga la commissione d'ingresso (5 bps) e non vende.
    expected = 1.0
    for a, b in ((400, 550), (550, 700)):
        expected *= data["close"].iloc[b - 1] / data["open"].iloc[a + 1] * (1 - 5 / 10_000)
    assert out["oos"]["buy_and_hold_return_pct"] == pytest.approx((expected - 1) * 100, abs=0.01)


@pytest.mark.parametrize(("execution", "entry"), [("next_open", 13.0), ("close", 12.0)])
def test_window_buy_and_hold_by_hand(execution, entry):
    from strategy.research import _window_metrics
    from tests.conftest import CLOSE, OPEN, SIGNAL, FixedSignal

    # open  [10, 10, 10, 11, 13, 12, 9, 9.5], close [10, 10, 11, 12, 12.5, 10, 9, 10]; finestra = barre 3..7.
    idx = pd.date_range("2024-01-01", periods=8, freq="D")
    df = pd.DataFrame({"open": np.asarray(OPEN, dtype=float), "close": np.asarray(CLOSE, dtype=float), "sig": SIGNAL},
                      index=idx)
    c, s = 10 / 10_000, 20 / 10_000
    strat = FixedSignal(StrategyParams(short_window=1, long_window=2, fee_bps=10, slippage_bps=20, execution=execution))
    w = window_returns(strat, df, 3, 8)
    # Il Buy & Hold compra sulla seconda barra della finestra (barra 4): all'open (13) con next_open,
    # al close della barra 3 (12) con close; prezzo più slippage, commissione d'ingresso, nessuna vendita.
    expected = 10.0 / (entry * (1 + s)) * (1 - c)
    assert w.asset_returns.iloc[0] == 0.0
    assert (1 + w.asset_returns).prod() == pytest.approx(expected)
    assert w.asset_returns.iloc[1] == pytest.approx(12.5 / (entry * (1 + s)) * (1 - c) - 1)
    assert w.asset_returns.iloc[2] == pytest.approx(10 / 12.5 - 1)
    m, _ = _window_metrics(strat, df, 3, 8, 252)
    assert m["buy_and_hold_return_pct"] == pytest.approx((expected - 1) * 100, abs=0.006)


# ------------------------------------------------- Validazione fuori campione (punto 16)
def test_jesse_score_formula():
    m = {"round_trips": 6, "sharpe_ratio": 1.0, "sortino_ratio": 3.0, "calmar_ratio": 2.0}
    trades_factor = np.log10(6) / np.log10(30)
    assert jesse_score(m, optimal_trades=30) == pytest.approx(trades_factor * (1.0 + 0.5) / 5.5)
    assert jesse_score(m, 30, "sortino") == pytest.approx(trades_factor * 3.5 / 15.5)
    assert jesse_score(m, 30, "calmar") == pytest.approx(trades_factor * 2.5 / 30.5)
    # Oltre i trade ottimali il fattore resta 1; il rapporto normalizzato non è tagliato.
    assert jesse_score({**m, "round_trips": 100, "sharpe_ratio": 6.0}, 30) == pytest.approx(6.5 / 5.5)


@pytest.mark.parametrize("metrics", [
    {"round_trips": 5, "sharpe_ratio": 2.0},           # 5 trade o meno: non utilizzabile
    {"round_trips": 40, "sharpe_ratio": -0.1},         # rapporto negativo
    {"round_trips": 40, "sharpe_ratio": None},
    {"round_trips": 40, "sharpe_ratio": float("nan")},
    {"round_trips": 40, "sharpe_ratio": 0.0},          # lo Sharpe è arrotondato: 0 e −0.0 non sono positivi
    {"round_trips": 40, "sharpe_ratio": -0.0},
    {"round_trips": 40, "sharpe_ratio": float("inf")},
])
def test_jesse_score_unusable_is_floor(metrics):
    assert jesse_score(metrics, optimal_trades=30) == 0.0001


def test_jesse_score_rejects_bad_arguments():
    with pytest.raises(ValueError):
        jesse_score({"round_trips": 10, "sharpe_ratio": 1.0}, optimal_trades=1)
    with pytest.raises(ValueError):
        jesse_score({"round_trips": 10, "sharpe_ratio": 1.0}, optimal_trades=30, ratio="omega")


@pytest.mark.parametrize(("train", "test", "degraded", "reason"), [
    (2.0, 1.1, False, None),
    (2.0, 0.9, True, "below_threshold"),
    (1.0, -0.1, True, "sign_change"),
    (1.0, 0.0, True, "sign_change"),
    # Training non positivo: la scelta è già debole, qualunque sia il test (niente regole instabili).
    (-1.0, -2.0, True, "training_not_positive"),
    (-1.0, -0.9, True, "training_not_positive"),
    (-0.001, -0.002, True, "training_not_positive"),
    (-0.002, -0.001, True, "training_not_positive"),
    (0.0, 0.5, True, "training_not_positive"),
    (None, 0.5, True, "training_not_positive"),
    (1.0, float("nan"), True, "test_not_available"),
    (1.0, None, True, "test_not_available"),
])
def test_degradation_rule(train, test, degraded, reason):
    assert _degradation(train, test, 0.5) == (degraded, reason)


@pytest.mark.parametrize("objective", ["jesse", "sharpe", "total_return"])
def test_holdout_validation_structure(data, objective):
    out = holdout_validation(MovingAverageCrossover, data, CANDIDATES, train_frac=0.7, objective=objective,
                             base_params=StrategyParams(fee_bps=5), bars_per_year=252)
    split = round(len(data) * 0.7)
    assert out["split"]["train_bars"] == split and out["split"]["test_bars"] == len(data) - split
    assert out["split"]["train_end"] == data.index[split - 1].strftime("%Y-%m-%d")
    assert out["split"]["test_start"] == data.index[split].strftime("%Y-%m-%d")
    scores = [c["score"] for c in out["candidates"]]
    assert out["chosen_index"] == scores.index(max(scores))
    assert out["chosen"] == CANDIDATES[out["chosen_index"]]
    assert out["training"] == out["candidates"][out["chosen_index"]]["training"]
    for key in ("sharpe_ratio", "total_return_pct", "round_trips", "buy_and_hold_return_pct"):
        assert key in out["test"] and key in out["training"]
    assert out["degraded"] == _degradation(out["training"]["sharpe_ratio"], out["test"]["sharpe_ratio"], 0.5)[0]


def test_holdout_test_bars_do_not_change_choice_or_training(data):
    kwargs = {"train_frac": 0.7, "objective": "jesse", "base_params": StrategyParams(fee_bps=5), "bars_per_year": 252}
    a = holdout_validation(MovingAverageCrossover, data, CANDIDATES, **kwargs)
    changed = data.copy()
    split = a["split"]["train_bars"]
    changed.iloc[split:, :] = changed.iloc[split:, :].to_numpy()[::-1] * 0.7    # solo il test cambia
    b = holdout_validation(MovingAverageCrossover, changed, CANDIDATES, **kwargs)
    assert a["chosen"] == b["chosen"] and a["candidates"] == b["candidates"]
    assert a["test"] != b["test"]


def test_holdout_tie_goes_to_first_candidate(data):
    same = [{"short_window": 5, "long_window": 20}, {"short_window": 5, "long_window": 20}]   # Sharpe > 0
    out = holdout_validation(MovingAverageCrossover, data, same, objective="sharpe", base_params=StrategyParams(),
                             bars_per_year=252)
    assert out["candidates"][0]["score"] == out["candidates"][1]["score"]
    assert out["chosen_index"] == 0
    assert out["usable"] and out["chosen_reason"] == "tie_first_by_order"
    # Pari ma non utilizzabili (Sharpe < 0): vince il primo per ordine, e il risultato lo dice.
    weak = [{"short_window": 10, "long_window": 50}, {"short_window": 10, "long_window": 50}]
    out = holdout_validation(MovingAverageCrossover, data, weak, objective="sharpe", base_params=StrategyParams(),
                             bars_per_year=252)
    assert out["candidates"][0]["score"] < 0
    assert out["usable"] is False and out["chosen_index"] == 0 and out["chosen_reason"] == "first_by_order"


def test_holdout_best_score_reason(data):
    out = holdout_validation(MovingAverageCrossover, data, CANDIDATES, base_params=StrategyParams(fee_bps=5),
                             bars_per_year=252)
    assert out["usable"] and out["usable_candidates"] >= 1
    assert out["chosen_reason"] == "best_score"


def test_holdout_without_usable_candidate_says_so():
    # 2 anni e medie lente: nel training (353 barre) 2 trade o meno, punteggio di Jesse al minimo.
    data = generate_mock_ohlcv("SPY", period="2y")
    slow = [{"short_window": 20, "long_window": 100}, {"short_window": 50, "long_window": 200}]
    out = holdout_validation(MovingAverageCrossover, data, slow, base_params=StrategyParams(), bars_per_year=252)
    assert {c["score"] for c in out["candidates"]} == {0.0001}
    assert out["usable"] is False and out["usable_candidates"] == 0
    assert out["chosen_index"] == 0 and out["chosen_reason"] == "first_by_order"


def test_holdout_short_training_error_names_training_and_candidate(data):
    with pytest.raises(ValueError, match=r"candidato.*long_window.: 300.*training \(200 barre"):
        holdout_validation(MovingAverageCrossover, data.head(400), [{"short_window": 10, "long_window": 300}],
                           train_frac=0.5, base_params=StrategyParams())


def test_holdout_rejects_bad_arguments(data):
    for kwargs in ({"train_frac": 0.0}, {"train_frac": 1.0}, {"objective": "calmar"},
                   {"degrade_threshold": -0.1}, {"degrade_threshold": 1.5}):
        with pytest.raises(ValueError):
            holdout_validation(MovingAverageCrossover, data, CANDIDATES, base_params=StrategyParams(), **kwargs)
    with pytest.raises(ValueError):
        holdout_validation(MovingAverageCrossover, data, [], base_params=StrategyParams())
    with pytest.raises(ValueError):
        holdout_validation(MovingAverageCrossover, data, [{"short_window": 60, "long_window": 50}])


# ------------------------- Candidati utilizzabili per obiettivo e training dopo il riscaldamento
SLOW = [{"short_window": 10, "long_window": 50}, {"short_window": 20, "long_window": 100}]


@pytest.mark.parametrize("objective", ["sharpe", "total_return"])
def test_holdout_usable_follows_objective_when_all_negative(data, objective):
    # Sui dati RESEARCH di 5 anni entrambi i candidati perdono sul training: nessuno è utilizzabile,
    # anche se uno dei due ha comunque il punteggio migliore.
    out = holdout_validation(MovingAverageCrossover, data, SLOW, objective=objective,
                             base_params=StrategyParams(fee_bps=5), bars_per_year=252)
    assert all(c["training"]["sharpe_ratio"] < 0 and c["training"]["total_return_pct"] < 0
               for c in out["candidates"])
    assert [c["usable"] for c in out["candidates"]] == [False, False]
    assert out["usable"] is False and out["usable_candidates"] == 0
    assert out["chosen_reason"] == "best_score"           # scelta unica, ma da non usare


@pytest.mark.parametrize("objective", ["jesse", "sharpe", "total_return"])
def test_holdout_usable_rule_per_candidate(data, objective):
    out = holdout_validation(MovingAverageCrossover, data, CANDIDATES, objective=objective,
                             base_params=StrategyParams(fee_bps=5), bars_per_year=252)
    for c in out["candidates"]:
        t = c["training"]
        expected = {"jesse": c["score"] > 0.0001,
                    "sharpe": t["sharpe_ratio"] > 0,
                    "total_return": t["total_return_pct"] > 0 and t["round_trips"] >= 1}[objective]
        assert c["usable"] is expected
    assert out["usable_candidates"] == sum(c["usable"] for c in out["candidates"])
    assert out["usable"] is out["candidates"][out["chosen_index"]]["usable"]


def test_holdout_training_starts_after_longest_warmup(data):
    from strategy.research import _window_metrics

    kwargs = {"objective": "sharpe", "base_params": StrategyParams(fee_bps=5), "bars_per_year": 252}
    out = holdout_validation(MovingAverageCrossover, data, CANDIDATES, **kwargs)
    split, start = out["split"]["train_bars"], 99            # riscaldamento più lungo: SMA 100
    assert out["split"]["training_evaluated_from"] == data.index[start].strftime("%Y-%m-%d")
    assert out["split"]["training_evaluated_bars"] == split - start
    for c in out["candidates"]:
        # Tutti sullo stesso tratto, anche la SMA 20 che sarebbe pronta dalla barra 19.
        assert c["training"]["bars"] == split - start
        strat = MovingAverageCrossover(StrategyParams(fee_bps=5, **c["parameters"]))
        m, _ = _window_metrics(strat, data, start, split, 252)
        assert c["score"] == m["sharpe_ratio"]
    # Il test fuori campione non cambia: stessa finestra e stessi parametri congelati.
    chosen = MovingAverageCrossover(StrategyParams(fee_bps=5, **out["chosen"]))
    test_m, _ = _window_metrics(chosen, data, split, len(data), 252)
    assert out["test"]["sharpe_ratio"] == test_m["sharpe_ratio"]
    assert out["test"]["bars"] == len(data) - split


def test_holdout_warmup_changes_only_training_not_test(data):
    # Con un solo candidato il test fuori campione è lo stesso aggiungendo un candidato più lento.
    base = {"objective": "sharpe", "base_params": StrategyParams(fee_bps=5), "bars_per_year": 252}
    alone = holdout_validation(MovingAverageCrossover, data, [CANDIDATES[0]], **base)
    both = holdout_validation(MovingAverageCrossover, data, [CANDIDATES[0], {"short_window": 50, "long_window": 200}],
                              **base)
    assert alone["split"]["training_evaluated_from"] != both["split"]["training_evaluated_from"]
    if both["chosen_index"] == 0:
        assert both["test"] == alone["test"]
