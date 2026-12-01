"""Studi fuori campione via API e nel sito senza server (punti 16, 17 e 34; contratti I4 e I5 del giro 4)."""

import ast
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from web import studies

BASE = {"symbol": "SPY", "period": "5y", "short_window": "10", "long_window": "30"}
ENDPOINTS = {"holdout": "/api/backtest/holdout", "monte_carlo": "/api/backtest/monte-carlo",
             "signal_study": "/api/backtest/signal-study"}


def _dump(obj) -> str:
    return json.dumps(obj, sort_keys=True, allow_nan=False)


def _api(path: str, params: dict):
    import main

    with TestClient(main.app) as client:
        return client.get(path, params=params)


def _python_types_only(obj) -> None:
    if isinstance(obj, dict):
        assert all(type(k) is str for k in obj)
        for v in obj.values():
            _python_types_only(v)
    elif isinstance(obj, list):
        for v in obj:
            _python_types_only(v)
    else:
        assert obj is None or type(obj) in (bool, int, float, str), (type(obj), obj)


# ------------------------------------------------------- Parità API = sito statico
PARITY = [
    ("holdout", {}),
    ("holdout", {"objective": "sharpe", "train_frac": "0.6", "short_windows": "5,20", "long_windows": "50,100",
                 "degrade_threshold": "0.3"}),
    ("holdout", {"objective": "total_return", "position_size_pct": "50", "execution": "close"}),
    ("monte_carlo", {}),
    ("monte_carlo", {"n": "300", "seed": "7", "method": "bootstrap"}),
    ("monte_carlo", {"bands": "false", "position_size_pct": "40", "fee_bps": "10"}),
    ("signal_study", {}),
    ("signal_study", {"horizons": "2,10,250", "entry": "close"}),
    ("signal_study", {"execution": "close", "period": "2y", "symbol": "BTC-USD"}),
]


@pytest.mark.parametrize(("study", "extra"), PARITY)
def test_api_and_static_give_byte_identical_json(study, extra):
    q = {**BASE, **extra}
    r = _api(ENDPOINTS[study], q)
    assert r.status_code == 200, r.text
    mine = getattr(studies, study)(q, None)
    assert _dump(r.json()) == _dump(mine)
    assert mine["data_source"] == "mock" and mine["symbol"] == q["symbol"]
    _python_types_only(mine)


BAD = [
    ("holdout", {"train_frac": "0.95"}),
    ("holdout", {"train_frac": "0.4"}),
    ("holdout", {"train_frac": "x"}),
    ("holdout", {"train_frac": "nan"}),
    ("holdout", {"objective": "calmar"}),
    ("holdout", {"degrade_threshold": "1.5"}),
    ("holdout", {"short_windows": "5,5"}),
    ("holdout", {"short_windows": ""}),
    ("holdout", {"short_windows": "5,,10"}),
    ("holdout", {"long_windows": "a,100"}),
    ("holdout", {"long_windows": "1000"}),
    ("holdout", {"short_windows": "100", "long_windows": "50"}),                         # nessuna corta < lunga
    ("holdout", {"short_windows": ",".join(map(str, range(1, 11))), "long_windows": "11,12,13,14,15"}),  # 50
    ("holdout", {"short_windows": "10", "long_windows": "500", "period": "1y"}),        # training troppo corto
    ("monte_carlo", {"n": "0"}),
    ("monte_carlo", {"n": "2001"}),
    ("monte_carlo", {"n": "1.5"}),
    ("monte_carlo", {"n": "5_0"}),
    ("monte_carlo", {"seed": "-1"}),
    ("monte_carlo", {"seed": str(2**32)}),
    ("monte_carlo", {"method": "permute"}),
    ("monte_carlo", {"bands": "maybe"}),
    ("signal_study", {"horizons": "1,2,3,4,5,6"}),
    ("signal_study", {"horizons": "251"}),
    ("signal_study", {"horizons": "0,5"}),
    ("signal_study", {"horizons": "5,5"}),
    ("signal_study", {"entry": "open"}),
]


@pytest.mark.parametrize(("study", "extra"), BAD)
def test_api_and_static_reject_with_the_same_text(study, extra):
    q = {**BASE, **extra}
    r = _api(ENDPOINTS[study], q)
    assert r.status_code == 422, r.text
    with pytest.raises(ValueError) as exc:
        getattr(studies, study)(q, None)
    assert r.json()["detail"] == str(exc.value)


def test_backtest_parameters_are_checked_first_as_in_the_api():
    # Parametro del backtest e opzione dello studio entrambi sbagliati: l'errore è quello del backtest.
    q = {**BASE, "execution": "vwap", "n": "0"}
    assert _api(ENDPOINTS["monte_carlo"], q).status_code == 422
    with pytest.raises(ValueError, match="execution"):
        studies.monte_carlo(q, None)


# ------------------------------------------------------------------ Contenuto
def test_holdout_defaults_count_and_note():
    out = studies.holdout(BASE, None)
    # 5 corte × 4 lunghe, tolta 50/50: 19 candidati nell'ordine delle liste.
    assert out["candidates_count"] == 19 == len(out["candidates"])
    assert out["candidates"][0]["parameters"] == {"short_window": 5, "long_window": 50}
    assert out["objective"] == "jesse" and out["split"]["train_bars"] == round(len_mock() * 0.7)
    assert "equivale a scegliere sul test" in out["note"]
    assert out["degrade_threshold"] == 0.5


def len_mock() -> int:
    from utils.data_fetcher import generate_mock_ohlcv

    return len(generate_mock_ohlcv("SPY", "5y", "1d"))


def test_holdout_choice_ignores_altered_test_bars():
    # Stessa scelta e stessi punteggi di training se cambiano solo le barre del test.
    from strategy.quant_model import StrategyParams
    from utils.data_fetcher import generate_mock_ohlcv

    data = generate_mock_ohlcv("SPY", "5y", "1d")
    opts = studies.parse_holdout_options({})
    a = studies.run_holdout(StrategyParams(fee_bps=5), data, 252, opts)
    changed = data.copy()
    split = a["split"]["train_bars"]
    changed.iloc[split:, :] = changed.iloc[split:, :].to_numpy()[::-1] * 0.5
    b = studies.run_holdout(StrategyParams(fee_bps=5), changed, 252, opts)
    assert a["chosen"] == b["chosen"] and a["candidates"] == b["candidates"]
    assert a["test"] != b["test"]


def test_monte_carlo_same_seed_same_numbers_and_shuffle_median_is_actual():
    q = {**BASE, "n": "500", "seed": "3"}
    first, second = _api(ENDPOINTS["monte_carlo"], q).json(), _api(ENDPOINTS["monte_carlo"], q).json()
    assert first == second
    assert first["method"] == "shuffle" and first["simulations"] == 500 and first["seed"] == 3
    b = first["bands"]
    assert first["bands_note"] is None and b["step"][0] == 0 and b["step"][-1] == first["trades"]
    # Con lo shuffle l'ultimo step è il rendimento reale per ogni percentile.
    assert b["p50"][-1] == b["actual"][-1] == first["actual"]["final_return_pct"]
    for i in range(len(b["step"])):
        assert b["p5"][i] <= b["p25"][i] <= b["p50"][i] <= b["p75"][i] <= b["p95"][i]
    other = _api(ENDPOINTS["monte_carlo"], {**q, "seed": "4", "method": "bootstrap"}).json()
    assert other["final_return_pct"] != first["final_return_pct"]


def test_monte_carlo_exposure_is_position_size():
    out = studies.monte_carlo({**BASE, "position_size_pct": "50", "bands": "0"}, None)
    assert out["exposure"] == 0.5 and "bands" not in out


def test_signal_study_entry_defaults_to_execution():
    assert studies.signal_study(BASE, None)["entry"] == "next_open"
    assert studies.signal_study({**BASE, "execution": "close"}, None)["entry"] == "close"
    assert studies.signal_study({**BASE, "execution": "close", "entry": "next_open"}, None)["entry"] == "next_open"
    out = studies.signal_study({**BASE, "horizons": "3,1"}, None)
    assert [h["horizon"] for h in out["horizons"]] == [3, 1]


# ------------------------------------------------------- Un solo studio alla volta
def test_busy_study_gets_503_and_options_are_still_checked_first():
    import main

    assert main._STUDY_GATE.acquire(blocking=False)
    try:
        with TestClient(main.app) as client:
            r = client.get(ENDPOINTS["signal_study"], params=BASE)
            assert r.status_code == 503 and r.json()["detail"] == main.STUDY_BUSY_DETAIL
            assert r.headers["retry-after"] == "5"
            assert client.get(ENDPOINTS["holdout"], params={**BASE, "objective": "x"}).status_code == 422
            assert client.get("/api/backtest", params=BASE).status_code == 200   # il backtest normale non aspetta
    finally:
        main._STUDY_GATE.release()
    assert _api(ENDPOINTS["signal_study"], BASE).status_code == 200


def test_gate_is_released_after_an_error():
    import main

    q = {**BASE, "short_windows": "10", "long_windows": "500", "period": "1y"}
    assert _api(ENDPOINTS["holdout"], q).status_code == 422          # errore dentro lo studio
    assert not main._STUDY_GATE.locked()


# ---------------------------------------------------------------- JSON e Pyodide
@pytest.mark.parametrize("study", ["holdout", "monte_carlo", "signal_study"])
def test_output_is_plain_json_without_default(study):
    out = getattr(studies, study)({**BASE, "period": "2y"}, None)
    text = json.dumps(out)                    # senza default: con pandas 3.0.2 nessun tipo di numpy
    assert json.loads(text) == out
    _python_types_only(out)


def test_plain_converts_numpy_and_non_finite():
    raw = {"a": np.int64(3), "b": np.float64(1.5), "c": np.bool_(True), "d": (1, np.float32(0.5)),
           "e": float("nan"), "f": np.float64("inf"), "g": pd.Timestamp("2024-01-02"), 4: None}
    out = studies.plain(raw)
    assert out == {"a": 3, "b": 1.5, "c": True, "d": [1, 0.5], "e": None, "f": None,
                   "g": "2024-01-02T00:00:00", "4": None}
    _python_types_only(out)
    with pytest.raises(TypeError):
        studies.plain({"x": object()})


def test_parsers_accept_numbers_from_the_browser():
    assert studies.parse_mc_options({"n": 10, "seed": 0, "bands": False}) == \
        {"n": 10, "seed": 0, "method": "shuffle", "bands": False}
    assert studies.parse_signal_options({"horizons": "1, 5"}) == {"horizons": (1, 5), "entry": None}
    opts = studies.parse_holdout_options({"train_frac": 0.8, "short_windows": 5, "long_windows": "20, 30"})
    assert opts["train_frac"] == 0.8
    assert opts["candidates"] == [{"short_window": 5, "long_window": 20}, {"short_window": 5, "long_window": 30}]


# ------------------------------------------- Parametri ripetuti, sconosciuti, troppo lunghi
def _both_reject(study: str, api_params, static_params) -> str:
    r = _api(ENDPOINTS[study], api_params)
    assert r.status_code == 422, r.text
    with pytest.raises(ValueError) as exc:
        getattr(studies, study)(static_params, None)
    assert r.json()["detail"] == str(exc.value)
    return str(exc.value)


@pytest.mark.parametrize(("study", "name", "values"), [
    ("signal_study", "horizons", ["1", "7"]),
    ("monte_carlo", "n", ["10", "20"]),
    ("holdout", "short_windows", ["5,10", "5"]),
    ("signal_study", "symbol", ["SPY", "QQQ"]),          # anche i parametri del backtest
])
def test_repeated_parameter_with_different_values_is_rejected(study, name, values):
    base = {k: v for k, v in BASE.items() if k != name}
    api = list(base.items()) + [(name, v) for v in values]
    detail = _both_reject(study, api, {**base, name: values})
    assert name in detail and "ripetuto" in detail


def test_repeated_parameter_with_the_same_value_is_accepted():
    api = list(BASE.items()) + [("horizons", "1,5"), ("horizons", "1,5")]
    r = _api(ENDPOINTS["signal_study"], api)
    assert r.status_code == 200, r.text
    mine = studies.signal_study({**BASE, "horizons": ["1,5", "1,5"]}, None)
    assert _dump(r.json()) == _dump(mine) and [h["horizon"] for h in mine["horizons"]] == [1, 5]


@pytest.mark.parametrize(("study", "name", "suggestion"), [
    ("signal_study", "horizon", "horizons"),
    ("holdout", "short_window_s", "short_windows"),
    ("holdout", "longwindows", "long_windows"),
    ("monte_carlo", "seeds", "seed"),
    ("monte_carlo", "Method", "method"),
    ("signal_study", "position_size", "position_size_pct"),
])
def test_unknown_parameter_close_to_an_option_is_rejected_with_a_hint(study, name, suggestion):
    q = {**BASE, name: "5"}
    detail = _both_reject(study, q, q)
    assert repr(name) in detail and repr(suggestion) in detail


def test_unrelated_parameters_and_options_of_other_studies_are_ignored():
    # Come /api/backtest: un parametro che non somiglia a nessuna opzione (es. anti-cache) è ignorato,
    # e le opzioni di un altro studio non danno errore (la dashboard può mandarle tutte).
    q = {**BASE, "_": "1733059200", "horizons": "1,5", "n": "10", "train_frac": "0.6"}
    r = _api(ENDPOINTS["holdout"], q)
    assert r.status_code == 200, r.text
    assert _dump(r.json()) == _dump(studies.holdout(q, None))
    assert r.json()["split"]["train_bars"] == round(len_mock() * 0.6)


def test_backtest_parameter_names_match_the_api():
    import inspect

    import main

    assert set(studies.BACKTEST_PARAMS) == set(inspect.signature(main.BacktestRequest.__init__).parameters) - {"self"}


def test_long_values_are_rejected_before_int_and_echo_is_truncated():
    detail = _both_reject("monte_carlo", {**BASE, "n": "1" * 5000}, {**BASE, "n": "1" * 5000})
    assert "troppo lungo" in detail and "4300" not in detail and len(detail) < 200
    detail = _both_reject("holdout", {**BASE, "train_frac": "x" * 100}, {**BASE, "train_frac": "x" * 100})
    assert "'" + "x" * 40 + "…'" in detail and "x" * 41 not in detail
    detail = _both_reject("signal_study", {**BASE, "entry": "y" * 60}, {**BASE, "entry": "y" * 60})
    assert "y" * 41 not in detail and "…" in detail


# -------------------------------------------------------------- Eventi del segnale limitati
def test_signal_events_are_limited_to_the_last_ones(monkeypatch):
    from strategy.quant_model import MovingAverageCrossover
    from strategy.research import signal_study as research_signal_study
    from utils.data_fetcher import generate_mock_ohlcv

    full = studies.signal_study(BASE, None)
    assert full["events_truncated"] is False and full["events_total"] == len(full["events"]) > 8
    monkeypatch.setattr(studies, "MAX_EVENTS", 8)
    r = _api(ENDPOINTS["signal_study"], BASE)
    mine = studies.signal_study(BASE, None)
    assert _dump(r.json()) == _dump(mine)
    assert mine["events_truncated"] is True and mine["events_total"] == full["events_total"]
    assert mine["events"] == full["events"][-8:]                      # gli ultimi, nell'ordine
    assert mine["horizons"] == full["horizons"]                      # le statistiche usano tutti gli eventi
    # research.signal_study resta invariata: restituisce sempre tutti gli eventi.
    data = generate_mock_ohlcv("SPY", "5y", "1d")
    from strategy.quant_model import StrategyParams
    raw = research_signal_study(MovingAverageCrossover(StrategyParams(short_window=10, long_window=30)), data,
                                entry="next_open")
    assert len(raw["events"]) == full["events_total"] and "events_total" not in raw


def test_signal_events_default_limit_keeps_the_response_small():
    q = {"symbol": "BTC-USD", "interval": "1h", "period": "2y", "short_window": "1", "long_window": "2",
         "horizons": "1,5,20,100,250"}
    out = studies.signal_study(q, None)
    assert out["events_truncated"] is True and out["events_total"] > studies.MAX_EVENTS == len(out["events"])
    assert len(json.dumps(out)) < 80_000


def test_studies_module_is_pure_for_pyodide():
    # Nel browser non ci sono fastapi, config né rete: nessun import del genere a livello di modulo.
    tree = ast.parse((Path(studies.__file__)).read_text(encoding="utf-8"))
    top = {a.name.split(".")[0] for n in tree.body if isinstance(n, ast.Import) for a in n.names}
    top |= {n.module.split(".")[0] for n in tree.body if isinstance(n, ast.ImportFrom) and n.module}
    assert top <= {"__future__", "difflib", "math", "re", "numpy", "pandas", "strategy"}, top
