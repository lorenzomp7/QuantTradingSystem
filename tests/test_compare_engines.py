"""
Confronto del backtest di QTS con Backtesting.py e Backtrader (punto 11 del Piano).

Test marcati `external`: girano solo se le librerie sono in un ambiente separato

    python3 -m venv ~/.venvs/qts-compare
    ~/.venvs/qts-compare/bin/pip install -r requirements-compare.txt
    QTS_COMPARE_PYTHON=~/.venvs/qts-compare/bin/python python -m pytest -q -m external

Senza, sono saltati con il motivo (la CI non installa `requirements-compare.txt`).
Backtesting.py è AGPL-3.0 e Backtrader GPLv3+: solo strumenti di prova. Nessuna rete: dati mock.
"""

import pandas as pd
import pytest

import tools.compare_external as ce
from strategy.quant_model import MovingAverageCrossover, StrategyParams
from tests.conftest import CLOSE, OPEN, SIGNAL, FixedSignal

pytestmark = pytest.mark.external

SERIES = list(ce.SERIES)                      # 2y-1d e 5d-5m
PARAMS = StrategyParams(short_window=20, long_window=50, fee_bps=5, initial_capital=10_000)
TOLERANCE_PCT = 0.1                           # equity finale e Buy & Hold: relativo; drawdown: punti
_available: dict[str, bool] = {}


def compare_python(engine: str) -> str:
    """Python del confronto; salta il test, dicendo come rimediare, se la libreria non c'è."""
    python = ce.resolve_compare_python(None)
    if engine not in _available:
        _available[engine] = ce.engine_available(python, engine)
    if not _available[engine]:
        pytest.skip(f"{ce.ENGINES[engine]['module']} non installato: `pip install -r requirements-compare.txt` "
                    f"in un ambiente separato e `QTS_COMPARE_PYTHON=…` (Python provato: {python})")
    return python


def _matches_qts(engine: str, series: str, tmp_path) -> None:
    python = compare_python(engine)
    data = ce.engine_data("BTC-USD", series)
    # I dati non sono addomesticati: l'open è diverso dal close precedente, quindi sbagliare la
    # barra o il prezzo d'esecuzione si vedrebbe.
    assert (data["open"].iloc[1:].to_numpy() != data["close"].iloc[:-1].to_numpy()).mean() > 0.99
    report = ce.compare_with_engine(engine, python, data, PARAMS, TOLERANCE_PCT, workdir=tmp_path)
    rows = {r["misura"]: r for r in report["rows"]}
    table = ce.format_engine_table(report["rows"], report["label"])
    print(f"\n{report['label']} {report['version']} · {series} · {report['bars']} barre\n{table}")

    assert rows["num_trades"]["QTS"] >= 4, "troppo pochi trade perché il confronto dica qualcosa"
    assert rows["num_trades"]["ok"], (table, report["first_trade_difference"])
    assert rows["trade_times"]["differenza"] == 0, (table, report["first_trade_difference"])
    assert rows["trade_sides"]["differenza"] == 0, (table, report["first_trade_difference"])
    assert rows["trade_price_max_rel"]["differenza"] <= 1e-9, (table, report["first_trade_difference"])
    assert abs(rows["final_equity"]["differenza"]) <= TOLERANCE_PCT, table
    assert abs(rows["max_drawdown_pct"]["differenza"]) <= TOLERANCE_PCT, table
    assert rows["pending_order"]["ok"], table
    assert report["ok"], table
    # Lo scarto atteso è dell'ordine di c² per ingresso (commissione moltiplicativa in QTS): molto
    # sotto la tolleranza. Se un giorno fosse cento volte tanto, una regola non è più uguale.
    entries = (rows["num_trades"]["QTS"] + 1) // 2
    c = PARAMS.fee_bps / 10_000
    assert abs(rows["final_equity"]["differenza"]) / 100 <= 100 * entries * c ** 2, table


@pytest.mark.parametrize("series", SERIES)
def test_backtesting_py_matches_qts(series, tmp_path):
    _matches_qts("backtesting", series, tmp_path)


@pytest.mark.parametrize("series", SERIES)
def test_backtrader_matches_qts(series, tmp_path):
    _matches_qts("backtrader", series, tmp_path)


@pytest.mark.parametrize("series", SERIES)
@pytest.mark.parametrize("engine", list(ce.ENGINES))
def test_buy_and_hold_matches(engine, series, tmp_path):
    python = compare_python(engine)
    data = ce.engine_data("BTC-USD", series)
    start = ce.common_start_index(PARAMS)
    own = MovingAverageCrossover(PARAMS).backtest(data, start=data.index[start])
    bench = ce.run_engine(engine, python, data, ce.runner_config(PARAMS, start, mode="buy_and_hold"), tmp_path)

    # Un solo acquisto, all'open della barra dopo l'inizio comune, mai venduto.
    assert [(t["time"], t["side"]) for t in bench.trades] == [(data.index[start + 1].strftime(ce.TIME_FORMAT), "BUY")]
    assert bench.trades[0]["price"] == pytest.approx(float(data["open"].iloc[start + 1]), rel=1e-9)
    assert bench.pending_order is None and len(bench.equity) == len(own.benchmark_curve)
    final = float(own.benchmark_curve.iloc[-1])
    gap_pct = (bench.final_equity / final - 1) * 100
    print(f"\n{engine} · {series} · Buy & Hold finale: QTS {final:.4f}, motore {bench.final_equity:.4f}, "
          f"scarto {gap_pct:+.3e} %")
    assert abs(gap_pct) <= TOLERANCE_PCT
    # Tutta la curva, non solo l'ultimo punto.
    worst = max(abs(b / a - 1) for a, b in zip(own.benchmark_curve, bench.equity))
    assert worst * 100 <= TOLERANCE_PCT


@pytest.mark.parametrize("engine", list(ce.ENGINES))
def test_hand_made_series_matches_expected_trades(engine, tmp_path):
    # Serie a mano di conftest con i segnali già pronti: i trade verificati a mano in
    # tests/test_execution.py (BUY 11 alla barra 3, SELL 12 alla 5, BUY 9,5 alla 7).
    python = compare_python(engine)
    idx = pd.date_range("2024-01-01", periods=len(CLOSE), freq="D")
    hand = pd.DataFrame({"open": OPEN, "close": CLOSE, "sig": SIGNAL}, index=idx, dtype=float)
    params = StrategyParams(short_window=1, long_window=2, fee_bps=0)
    config = ce.runner_config(params, start_index=0, mode="signal_column", signal_column="sig")
    res = ce.run_engine(engine, python, hand, config, tmp_path / "fee0")

    times = [idx[i].strftime(ce.TIME_FORMAT) for i in (3, 5, 7)]
    assert [(t["time"], t["side"], t["price"]) for t in res.trades] == [
        (times[0], "BUY", pytest.approx(11.0, rel=1e-9)), (times[1], "SELL", pytest.approx(12.0, rel=1e-9)),
        (times[2], "BUY", pytest.approx(9.5, rel=1e-9))]
    expected = [10000, 10000, 10000, 10909.09, 11363.64, 10909.09, 10909.09, 11483.25]
    assert res.equity == pytest.approx(expected, abs=0.005)
    assert res.pending_order is None
    # Tutto investito: la quantità comprata è l'intera liquidità all'open.
    assert res.trades[0]["size"] == pytest.approx(10_000 / 11, rel=1e-6)
    assert res.trades[2]["size"] == pytest.approx(10_909.0909 / 9.5, rel=1e-6)
    # Stessi trade del backtest di QTS sulla stessa serie.
    ref = ce.qts_reference(FixedSignal(params), hand, 0)
    same = ce.compare_trades(ref["trades"], res.trades)
    assert same["first_difference"] is None and same["count_other"] == 3

    # Con commissione: resta aperta fino alla fine, niente commissione d'uscita (c² di scarto atteso).
    fee = StrategyParams(short_window=1, long_window=2, fee_bps=10)
    held = hand.assign(sig=[0, 0, 1, 1, 1, 1, 1, 1])
    res = ce.run_engine(engine, python, held, ce.runner_config(fee, 0, mode="signal_column", signal_column="sig"),
                        tmp_path / "fee10")
    c = 10 / 10_000
    assert res.final_equity == pytest.approx(10_000 * (CLOSE[-1] / OPEN[3]) / (1 + c), rel=1e-6)
    assert res.final_equity == pytest.approx(10_000 * (CLOSE[-1] / OPEN[3]) * (1 - c), rel=2 * c ** 2)   # QTS

    # Ordine nato sull'ultima barra: non si esegue, resta in attesa come `pending_order` di QTS.
    for signal, pending, sides in (([0, 0, 1, 1, 0, 0, 0, 1], "BUY", ["BUY", "SELL"]),
                                   ([0, 0, 1, 1, 1, 1, 1, 0], "SELL", ["BUY"])):
        late = hand.assign(sig=signal)
        res = ce.run_engine(engine, python, late, config, tmp_path / f"pending-{pending}")
        ref = ce.qts_reference(FixedSignal(params), late, 0)
        assert res.pending_order == pending == ref["pending_order"]
        assert [t["side"] for t in res.trades] == sides == [t["side"] for t in ref["trades"]]
