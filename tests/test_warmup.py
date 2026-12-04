"""Riscaldamento degli indicatori e Buy & Hold sullo stesso periodo (punto 4 del Piano)."""

import numpy as np
import pandas as pd
import pytest

from strategy.optimization import grid_search, sma_grid_vectorized
from strategy.quant_model import BaseStrategy, MovingAverageCrossover, StrategyParams
from strategy.rsi_macd import RsiMacdFuzzy, RsiMacdParams
from utils.data_fetcher import generate_mock_ohlcv


@pytest.fixture
def data() -> pd.DataFrame:
    return generate_mock_ohlcv("WARMUP", period="2y")


def test_benchmark_starts_with_strategy(data):
    res = MovingAverageCrossover(StrategyParams(short_window=20, long_window=50)).backtest(data, bars_per_year=252)
    first = data.index[49]                                  # prima barra con la SMA lunga definita
    assert res.equity_curve.index[0] == first and res.benchmark_curve.index[0] == first
    assert res.equity_curve.index.equals(res.benchmark_curve.index)
    assert res.equity_curve.iloc[0] == pytest.approx(10_000.0)
    assert res.benchmark_curve.iloc[0] == pytest.approx(10_000.0)
    point = res.to_dict()["equity_curve"][0]
    assert point == {"date": first.strftime("%Y-%m-%d"), "equity": 10_000.0, "benchmark": 10_000.0, "in_market": 0}
    assert res.to_dict()["equity_curve"][-1]["benchmark"] == round(float(res.benchmark_curve.iloc[-1]), 2)


@pytest.mark.parametrize("execution", ["next_open", "close"])
def test_benchmark_pays_entry_fee(data, execution):
    c = 25 / 10_000
    params = StrategyParams(short_window=20, long_window=50, fee_bps=25, execution=execution)
    res = MovingAverageCrossover(params).backtest(data, bars_per_year=252)
    # Il Buy & Hold compra sulla barra dopo l'inizio, con la stessa regola della strategia, e non vende.
    entry = data["open"].iloc[50] if execution == "next_open" else data["close"].iloc[49]
    expected = 10_000 * data["close"].iloc[-1] / entry * (1 - c)
    assert res.benchmark_curve.iloc[-1] == pytest.approx(expected)
    assert res.benchmark_curve.iloc[1] == pytest.approx(10_000 * data["close"].iloc[50] / entry * (1 - c))
    assert res.metrics["buy_and_hold_return_pct"] == pytest.approx((expected / 10_000 - 1) * 100, abs=0.006)
    free = MovingAverageCrossover(StrategyParams(short_window=20, long_window=50, fee_bps=0, execution=execution))
    assert free.backtest(data, bars_per_year=252).benchmark_curve.iloc[-1] == pytest.approx(expected / (1 - c))


def test_longer_flat_history_same_result_with_start():
    # Serie piatta per tutto il riscaldamento, poi si muove: allungare lo storico piatto non cambia nulla.
    rng = np.random.default_rng(3)
    move = 100 * np.exp(np.cumsum(rng.normal(0.001, 0.02, 200)))

    def frame(flat_bars: int) -> pd.DataFrame:
        close = np.r_[np.full(flat_bars, 100.0), move]
        idx = pd.date_range(end="2025-06-30", periods=len(close), freq="B")
        open_ = np.r_[100.0, close[:-1]] * 1.001
        return pd.DataFrame({"open": open_, "high": np.maximum(open_, close) * 1.01,
                             "low": np.minimum(open_, close) * 0.99, "close": close, "volume": 1.0}, index=idx)

    strat = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20, fee_bps=10))
    short, long_ = frame(19), frame(150)
    start = short.index[19]
    a = strat.backtest(short, bars_per_year=252)
    b = strat.backtest(long_, bars_per_year=252, start=start)
    assert a.metrics["start"] == b.metrics["start"] == start.strftime("%Y-%m-%d")
    pd.testing.assert_series_equal(a.equity_curve, b.equity_curve)
    pd.testing.assert_series_equal(a.benchmark_curve, b.benchmark_curve)
    pd.testing.assert_frame_equal(a.trades, b.trades)
    skip = {"data_start", "params"}
    assert {k: v for k, v in a.metrics.items() if k not in skip} == {k: v for k, v in b.metrics.items() if k not in skip}
    assert a.metrics["num_trades"] > 0
    # Senza `start` lo storico più lungo anticipa l'inizio della valutazione.
    assert strat.backtest(long_, bars_per_year=252).metrics["bars"] == len(long_) - 19
    # `start` prima del riscaldamento: vale il riscaldamento; dopo la fine dei dati: errore.
    assert strat.backtest(short, bars_per_year=252, start=short.index[0]).metrics["start"] == a.metrics["start"]
    with pytest.raises(ValueError):
        strat.backtest(short, start="2030-01-01")


def test_start_begins_flat_even_if_signal_was_already_long(data):
    strat = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20, fee_bps=0))
    sig = strat.generate_signals(data)
    i = int(np.flatnonzero((sig["signal"].to_numpy()[:-2] == 1) & (sig["signal"].to_numpy()[1:-1] == 1))[5]) + 1
    res = strat.backtest(data, bars_per_year=252, start=data.index[i])
    # Segnale già long prima dell'inizio: si parte senza posizione e si compra all'open della barra dopo.
    assert res.signals["in_market"].iloc[: i + 1].sum() == 0 and res.signals["in_market"].iloc[i + 1] == 1
    assert res.equity_curve.iloc[0] == pytest.approx(10_000.0)
    assert res.trades.index[0] == data.index[i + 1] and res.trades["price"].iloc[0] == data["open"].iloc[i + 1]
    assert res.equity_curve.iloc[1] == pytest.approx(res.benchmark_curve.iloc[1])


def test_warmup_bars_reported(data):
    class NoWarmup(BaseStrategy):
        name = "no_warmup"

        def generate_signals(self, d):
            df = d.copy()
            df["signal"] = 1
            df["position"] = 0
            return df

    assert NoWarmup().warmup_bars() == 0
    assert NoWarmup().backtest(data, bars_per_year=252).metrics["bars"] == len(data)
    sma = MovingAverageCrossover(StrategyParams(short_window=10, long_window=30))
    assert sma.warmup_bars() == 29
    m = sma.backtest(data, bars_per_year=252).metrics
    assert m["warmup_bars"] == 29 and m["bars"] == len(data) - 29
    assert m["data_start"] == data.index[0].strftime("%Y-%m-%d")
    assert m["start"] == data.index[29].strftime("%Y-%m-%d") and m["end"] == data.index[-1].strftime("%Y-%m-%d")
    fuzzy = RsiMacdFuzzy(RsiMacdParams())
    mf = fuzzy.backtest(data, bars_per_year=252).metrics
    assert mf["warmup_bars"] == fuzzy.warmup_bars() == 74
    assert mf["start"] == data.index[74].strftime("%Y-%m-%d") and mf["bars"] == len(data) - 74


def test_curve_excludes_warmup(data):
    res = MovingAverageCrossover(StrategyParams(short_window=20, long_window=50)).backtest(data, bars_per_year=252)
    out = res.to_dict()
    assert len(out["equity_curve"]) == len(data) - 49 == len(res.equity_curve)
    assert out["equity_curve"][0]["date"] == data.index[49].strftime("%Y-%m-%d")
    assert len(res.signals) == len(data)                     # i segnali restano su tutta la serie
    assert res.signals["in_market"].iloc[:50].sum() == 0
    # CAGR sul periodo valutato, non su quello scaricato.
    years = (len(data) - 49) / 252
    assert res.metrics["cagr_pct"] == pytest.approx(((res.equity_curve.iloc[-1] / 10_000) ** (1 / years) - 1) * 100,
                                                    abs=0.006)


def test_grid_with_common_start_uses_one_period(data):
    shorts, longs = [5, 10], [20, 60, 120]
    base = StrategyParams(fee_bps=7)
    start = data.index[150]
    loop = grid_search(MovingAverageCrossover, data, {"short_window": shorts, "long_window": longs},
                       base_params=base, bars_per_year=252, start=start)
    vec = sma_grid_vectorized(data, shorts, longs, base_params=base, bars_per_year=252, start=start)
    key = lambda r: (r["parameters"]["short_window"], r["parameters"]["long_window"])  # noqa: E731
    by_loop = {key(r): r for r in loop}
    assert len(vec) == len(loop) == 6
    for r in vec:
        for k, v in by_loop[key(r)]["metrics"].items():
            assert r["metrics"][k] == pytest.approx(v, abs=0.011), (key(r), k)
    # Con l'inizio comune la coppia 5/20 è valutata dalla stessa barra della 10/120.
    direct = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20, fee_bps=7))
    assert by_loop[(5, 20)]["metrics"]["total_return_pct"] == \
        direct.backtest(data, bars_per_year=252, start=start).metrics["total_return_pct"]
    assert direct.backtest(data, bars_per_year=252, start=start).metrics["bars"] == len(data) - 150
    with pytest.raises(ValueError):
        sma_grid_vectorized(data, shorts, longs, base_params=base, start="2100-01-01")


# ------------------------------------- Inizio comune negli ottimizzatori
def test_optimizers_use_longest_warmup_as_common_start(data):
    from strategy.optimization import genetic_search

    shorts, longs = [5, 10], [20, 60, 120]
    base = StrategyParams(fee_bps=7)
    common = data.index[119]                                   # riscaldamento più lungo: SMA 120
    loop = grid_search(MovingAverageCrossover, data, {"short_window": shorts, "long_window": longs},
                       base_params=base, bars_per_year=252)
    vec = sma_grid_vectorized(data, shorts, longs, base_params=base, bars_per_year=252)
    key = lambda r: (r["parameters"]["short_window"], r["parameters"]["long_window"])  # noqa: E731
    by_vec = {key(r): r for r in vec}
    assert len(loop) == len(vec) == 6
    for r in loop:
        s, l = key(r)
        direct = MovingAverageCrossover(StrategyParams(short_window=s, long_window=l, fee_bps=7)).backtest(
            data, bars_per_year=252, start=common).metrics
        assert direct["bars"] == len(data) - 119               # tutte le coppie sullo stesso periodo
        for k, v in r["metrics"].items():
            assert v == direct[k], (key(r), k)
            assert by_vec[key(r)]["metrics"][k] == pytest.approx(v, abs=0.011), (key(r), k)
    # Da sola la 5/20 partirebbe 100 barre prima: risultato diverso da quello in griglia.
    alone = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20, fee_bps=7)).backtest(
        data, bars_per_year=252).metrics
    assert alone["bars"] == len(data) - 19
    # Uno `start` esplicito prima del riscaldamento più lungo non rompe l'inizio comune.
    early = grid_search(MovingAverageCrossover, data, {"short_window": shorts, "long_window": longs},
                        base_params=base, bars_per_year=252, start=data.index[30])
    assert early == loop
    assert sma_grid_vectorized(data, shorts, longs, base_params=base, bars_per_year=252, start=data.index[30]) == vec

    # Genetico: inizio comune = riscaldamento più lungo dello spazio (long_window fino a 90 -> barra 89).
    space = {"short_window": (3, 15), "long_window": (20, 90)}
    kw = dict(base_params=base, population=8, generations=3, seed=2, bars_per_year=252)
    ga = genetic_search(MovingAverageCrossover, data, space, **kw)
    p = ga["best"]["parameters"]
    direct = MovingAverageCrossover(StrategyParams(fee_bps=7, **p)).backtest(
        data, bars_per_year=252, start=data.index[89]).metrics
    assert ga["best"]["metrics"] == {k: direct[k] for k in ga["best"]["metrics"]}
    assert ga["start"] == data.index[89].strftime("%Y-%m-%d")
    # `start` esplicito anche nel genetico.
    late = genetic_search(MovingAverageCrossover, data, space, start=data.index[200], **kw)
    q = late["best"]["parameters"]
    direct_late = MovingAverageCrossover(StrategyParams(fee_bps=7, **q)).backtest(
        data, bars_per_year=252, start=data.index[200]).metrics
    assert late["best"]["metrics"] == {k: direct_late[k] for k in late["best"]["metrics"]}
    assert late["start"] == data.index[200].strftime("%Y-%m-%d")


def test_start_with_timezone_raises_clear_error(data):
    strat = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20))
    aware = pd.Timestamp(data.index[100]).tz_localize("UTC")
    with pytest.raises(ValueError, match="start"):
        strat.backtest(data, start=aware)
    with pytest.raises(ValueError, match="start"):
        sma_grid_vectorized(data, [5], [20], base_params=StrategyParams(), start=aware)
    with pytest.raises(ValueError, match="start"):
        grid_search(MovingAverageCrossover, data, {"short_window": [5], "long_window": [20]},
                    base_params=StrategyParams(), start=aware)
    with pytest.raises(ValueError, match="start"):
        strat.backtest(data, start="non una data")
    # Indice con fuso orario e start con lo stesso fuso: funziona.
    tz = data.copy()
    tz.index = tz.index.tz_localize("UTC")
    assert strat.backtest(tz, start=aware).metrics["bars"] == len(data) - 100


# ------------------------------------------- Rapporto del riscaldamento (voce 36, contratto I8)
# to_dict()["warmup"] = {"indicators": {nome: {"nan_bars", "first_valid", "first_valid_time"}}, "ready_bar"}:
#   nan_bars         barre con l'indicatore NaN su tutta la serie (riscaldamento compreso);
#   first_valid      posizione della prima barra con l'indicatore definito (None se mai);
#   first_valid_time la sua data, scritta come le date della curva (None se mai);
#   ready_bar        prima barra con tutti gli indicatori definiti (None se mai; 0 senza indicatori).
# Solo tipi Python (dict, str, int, None): il JSON dell'API e del sito senza server è lo stesso.
import json  # noqa: E402

from backtest.event_driven import run_event_backtest  # noqa: E402


def _python_only(value) -> bool:
    if value is None or type(value) in (int, str):
        return True
    if type(value) is dict:
        return all(type(k) is str and _python_only(v) for k, v in value.items())
    return False


def test_warmup_report_of_sma_50(data):
    strat = MovingAverageCrossover(StrategyParams(short_window=20, long_window=50))
    rep = strat.warmup_report(data)
    assert rep == {
        "indicators": {
            "sma_short": {"nan_bars": 19, "first_valid": 19, "first_valid_time": data.index[19].strftime("%Y-%m-%d")},
            "sma_long": {"nan_bars": 49, "first_valid": 49, "first_valid_time": data.index[49].strftime("%Y-%m-%d")},
        },
        "ready_bar": 49,
    }
    assert rep["ready_bar"] == strat.warmup_bars()
    assert _python_only(rep)


def test_backtest_to_dict_carries_the_warmup(data):
    strat = MovingAverageCrossover(StrategyParams(short_window=10, long_window=30))
    res = strat.backtest(data, bars_per_year=252)
    out = res.to_dict()
    assert out["warmup"] == res.warmup == strat.warmup_report(data)
    assert out["warmup"]["ready_bar"] == res.metrics["warmup_bars"] == 29
    assert _python_only(out["warmup"])
    assert json.loads(json.dumps(out["warmup"])) == out["warmup"]
    out["warmup"]["ready_bar"] = -1                          # il dizionario restituito è una copia
    assert res.to_dict()["warmup"]["ready_bar"] == 29
    assert res.to_dict(tail=5)["warmup"] == res.warmup       # la coda della curva non lo cambia


def test_rsi_macd_reports_its_three_indicators(data):
    strat = RsiMacdFuzzy(RsiMacdParams())
    rep = strat.warmup_report(data)
    assert list(rep["indicators"]) == ["rsi", "macd_z", "sto"]
    assert rep["indicators"]["rsi"]["first_valid"] == 14
    assert rep["indicators"]["sto"]["first_valid"] == 14 + 2 - 1          # sto_k − 1 + sto_smooth − 1
    assert rep["indicators"]["macd_z"]["first_valid"] == 26 + 50 - 2       # macd_slow − 1 + norm_window − 1
    assert rep["ready_bar"] == strat.warmup_bars() == 74


def test_no_indicators_and_never_valid_indicator(data):
    class NoWarmup(BaseStrategy):
        name = "no_warmup_report"

        def generate_signals(self, d):
            df = d.copy()
            df["signal"] = 1
            df["position"] = 0
            return df

    assert NoWarmup().warmup_report(data) == {"indicators": {}, "ready_bar": 0}
    assert NoWarmup().backtest(data, bars_per_year=252).to_dict()["warmup"] == {"indicators": {}, "ready_bar": 0}

    class NeverReady(NoWarmup):
        name = "never_ready_report"

        def generate_signals(self, d):
            df = super().generate_signals(d)
            df["signal"] = 0
            df["ghost"] = np.nan
            df["note"] = "testo"                              # colonne non numeriche: non sono indicatori
            return df

    rep = NeverReady().warmup_report(data)
    assert rep == {"indicators": {"ghost": {"nan_bars": len(data), "first_valid": None, "first_valid_time": None}},
                   "ready_bar": None}


def test_intraday_first_valid_time_has_the_hour():
    data = generate_mock_ohlcv("BTC-USD", period="5d", interval="5m")
    strat = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20))
    rep = strat.backtest(data).to_dict()["warmup"]
    assert rep["indicators"]["sma_long"]["first_valid_time"] == data.index[19].isoformat()
    assert rep["ready_bar"] == 19


def _all_cases() -> dict:
    from tests.test_strategy_contract import CASES

    return CASES


@pytest.mark.parametrize("name", list(_all_cases()))
def test_ready_bar_is_the_warmup_and_no_long_signal_during_warmup(name, data):
    # Su dati puliti (senza NaN) ready_bar = warmup_bars(). La garanzia «nessun signal 1 con un indicatore
    # NaN» vale nel riscaldamento, prima di ready_bar; a metà serie RsiMacdFuzzy mantiene lo stato
    # (test_rsi_macd_holds_state_while_an_indicator_is_missing).
    strat = _all_cases()[name]()
    sig = strat.generate_signals(data)
    rep = strat.warmup_report(data, sig)
    assert rep == strat.warmup_report(data)                  # con i segnali già calcolati: stesso rapporto
    assert rep["indicators"], "nessun indicatore: il controllo non proverebbe nulla"
    assert rep["ready_bar"] == strat.warmup_bars()
    cols = list(rep["indicators"])
    warm = sig.iloc[: rep["ready_bar"]]
    assert warm[cols].isna().any(axis=1).all()               # nel riscaldamento manca sempre almeno un indicatore
    assert (warm["signal"] == 0).all()
    for c in cols:
        first = rep["indicators"][c]["first_valid"]
        assert sig[c].iloc[:first].isna().all() and pd.notna(sig[c].iloc[first])
        assert rep["indicators"][c]["nan_bars"] == int(sig[c].isna().sum())


@pytest.mark.parametrize("name", list(_all_cases()))
def test_warmup_report_survives_truncation(name, data):
    # Il rapporto su data[:t+1] è quello della serie intera ristretto alle prime t+1 barre: niente look-ahead.
    strat = _all_cases()[name]()
    full_sig = strat.generate_signals(data)
    full = strat.warmup_report(data, full_sig)
    ready = full["ready_bar"]
    for t in (ready, ready + 1, ready + 37, len(data) - 2):
        part = strat.warmup_report(data.iloc[: t + 1])
        assert part["ready_bar"] == ready
        for c, info in full["indicators"].items():
            assert part["indicators"][c]["first_valid"] == info["first_valid"]
            assert part["indicators"][c]["first_valid_time"] == info["first_valid_time"]
            assert part["indicators"][c]["nan_bars"] == int(full_sig[c].iloc[: t + 1].isna().sum())


@pytest.mark.parametrize("name", list(_all_cases()))
@pytest.mark.parametrize("execution", ["next_open", "close"])
def test_event_engine_reports_the_same_warmup(name, execution, data):
    strat = _all_cases()[name]()
    strat.params.execution = execution
    vec = strat.backtest(data, bars_per_year=252).to_dict()["warmup"]
    ev = run_event_backtest(strat, data, bars_per_year=252, strict=False)
    assert ev.warmup == vec
    assert _python_only(ev.warmup)
    assert run_event_backtest(strat, data.iloc[: vec["ready_bar"] + 30], strict=False).warmup["ready_bar"] == \
        vec["ready_bar"]


def test_rsi_macd_holds_state_while_an_indicator_is_missing(data):
    # Comportamento fissato (non una garanzia di uscita): senza tutti gli indicatori validi RsiMacdFuzzy
    # mantiene lo stato. Long prima del buco -> signal 1 resta per tutte le barre senza stocastico, e
    # nessuna entrata nuova mentre l'indicatore manca. Gli stop del backtest restano attivi.
    strat = RsiMacdFuzzy(RsiMacdParams())
    clean = strat.generate_signals(data)
    sig_clean = clean["signal"].to_numpy()
    w = strat.warmup_bars()
    k = next(t for t in range(w + 1, len(data) - 40) if sig_clean[t - 1] == 1 and sig_clean[t] == 1)
    holed = data.copy()
    holed.iloc[k, holed.columns.get_loc("high")] = np.nan
    sig = strat.generate_signals(holed)
    missing = sig[["rsi", "macd_z", "sto"]].isna().any(axis=1).to_numpy()
    gap = np.flatnonzero(missing[w:]) + w
    p = strat.params
    assert gap.tolist() == list(range(k, k + p.sto_k + p.sto_smooth - 1))   # il massimo NaN resta nella finestra
    assert (sig["signal"].to_numpy()[gap] == 1).all()                      # stato mantenuto: ancora long
    assert (sig["position"].to_numpy()[gap] != 1).all()                    # nessuna entrata nel buco
    assert sig["signal"].iloc[:k].tolist() == clean["signal"].iloc[:k].tolist()
    rep = strat.warmup_report(holed, sig)
    # nan_bars > first_valid rivela i NaN dopo il riscaldamento.
    assert rep["indicators"]["sto"]["nan_bars"] > rep["indicators"]["sto"]["first_valid"]
    assert rep["indicators"]["rsi"]["nan_bars"] == rep["indicators"]["rsi"]["first_valid"]
    # Un buco mentre si è flat: nessuna entrata finché manca.
    j = next(t for t in range(w + 1, len(data) - 40) if sig_clean[t - 1] == 0 and sig_clean[t] == 0)
    flat = data.copy()
    flat.iloc[j, flat.columns.get_loc("high")] = np.nan
    sig2 = strat.generate_signals(flat)
    gap2 = np.arange(j, j + p.sto_k + p.sto_smooth - 1)
    assert (sig2["signal"].to_numpy()[gap2] == 0).all()


def test_unknown_indicator_column_is_an_error(data):
    class Wrong(MovingAverageCrossover):
        name = "wrong_indicator_columns"
        indicator_columns = ("sma_long", "non_esiste")

    with pytest.raises(ValueError, match="non_esiste"):
        Wrong(StrategyParams(short_window=5, long_window=20)).warmup_report(data)
