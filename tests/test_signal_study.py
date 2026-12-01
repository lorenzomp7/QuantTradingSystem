"""Studio del segnale da solo: rendimenti a orizzonte fisso dopo ogni ingresso (punto 34 del Piano)."""

import json

import numpy as np
import pandas as pd
import pytest

from strategy.metrics import round_trip_stats
from strategy.quant_model import MovingAverageCrossover, StrategyParams
from strategy.research import _fragility, signal_study
from tests.conftest import FixedSignal
from utils.data_fetcher import generate_mock_ohlcv

#           0   1   2   3   4     5     6   7   8   9   10  11
CLOSE = [10, 10, 10, 10, 11, 12, 12, 15, 15, 15, 15, 16]
OPEN = [10, 10, 10, 10, 10.5, 11.5, 12, 14, 15, 15, 15, 15.5]
SIG = [0, 0, 1, 1, 0, 0, 1, 0, 0, 0, 1, 1]          # ingressi (0 → 1) alle barre 2, 6 e 10


def _df(close=CLOSE, open_=OPEN, sig=SIG) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(close), freq="D")
    return pd.DataFrame({"open": np.asarray(open_, dtype=float), "high": np.asarray(close, dtype=float),
                         "low": np.asarray(close, dtype=float), "close": np.asarray(close, dtype=float),
                         "sig": sig}, index=idx)


def _row(out, h):
    return next(r for r in out["horizons"] if r["horizon"] == h)


def test_known_jumps_close_entry():
    out = signal_study(FixedSignal(StrategyParams()), _df(), horizons=(1, 3))
    assert [e["date"] for e in out["events"]] == ["2024-01-03", "2024-01-07", "2024-01-11"]
    assert out["events"][0]["returns_pct"] == {"1": 0.0, "3": 20.0}
    assert out["events"][1]["returns_pct"] == {"1": 25.0, "3": 25.0}
    # L'ingresso alla barra 10 ha solo una barra dopo: a 3 barre resta fuori.
    assert out["events"][2]["returns_pct"]["1"] == pytest.approx((16 / 15 - 1) * 100, abs=1e-4)
    assert out["events"][2]["returns_pct"]["3"] is None

    h1, h3 = _row(out, 1), _row(out, 3)
    r1 = [0.0, 25.0, (16 / 15 - 1) * 100]
    assert h1["events"] == 3 and h1["excluded_events"] == 0
    assert h1["mean_pct"] == pytest.approx(np.mean(r1), abs=1e-4)
    assert h1["median_pct"] == pytest.approx(np.median(r1), abs=1e-4)
    assert h1["worst_pct"] == 0.0
    assert h1["positive_pct"] == pytest.approx(200 / 3, abs=0.01)
    assert h3["events"] == 2 and h3["excluded_events"] == 1
    assert h3["mean_pct"] == pytest.approx(22.5) and h3["worst_pct"] == pytest.approx(20.0)


def test_known_jumps_next_open_entry():
    out = signal_study(FixedSignal(StrategyParams()), _df(), horizons=(1, 3), entry="next_open")
    # Ingresso all'open della barra dopo il segnale, uscita al close di t + h.
    assert out["events"][0]["returns_pct"] == {"1": 0.0, "3": 20.0}
    assert out["events"][1]["returns_pct"]["1"] == pytest.approx((15 / 14 - 1) * 100, abs=1e-4)
    assert out["events"][1]["returns_pct"]["3"] == pytest.approx((15 / 14 - 1) * 100, abs=1e-4)
    assert out["events"][2]["returns_pct"]["1"] == pytest.approx((16 / 15.5 - 1) * 100, abs=1e-4)
    assert out["entry"] == "next_open"


def test_missing_open_falls_back_to_signal_close():
    open_ = list(OPEN)
    open_[7] = float("nan")              # barra dopo il segnale della barra 6
    out = signal_study(FixedSignal(StrategyParams()), _df(open_=open_), horizons=(1,), entry="next_open")
    assert out["events"][1]["returns_pct"]["1"] == pytest.approx(25.0)   # dal close della barra 6 (12)


@pytest.mark.parametrize("entry", ["close", "next_open"])
def test_baseline_uses_every_valid_bar(entry):
    df = _df()
    out = signal_study(FixedSignal(StrategyParams()), df, horizons=(1, 3), entry=entry)
    close, open_ = df["close"].to_numpy(), df["open"].to_numpy()
    for h in (1, 3):
        t = np.arange(0, len(df) - h)
        base = close[t] if entry == "close" else open_[t + 1]
        ret = (close[t + h] / base - 1) * 100
        b = _row(out, h)["baseline"]
        assert b["bars"] == len(t)
        assert b["mean_pct"] == pytest.approx(ret.mean(), abs=1e-4)
        assert b["median_pct"] == pytest.approx(np.median(ret), abs=1e-4)
        assert _row(out, h)["excess_mean_pct"] == pytest.approx(_row(out, h)["mean_pct"] - b["mean_pct"], abs=2e-4)


def test_events_and_baseline_start_after_warmup():
    data = generate_mock_ohlcv("STUDY", period="2y")
    strat = MovingAverageCrossover(StrategyParams(short_window=10, long_window=30))
    out = signal_study(strat, data, horizons=(5,))
    sig = strat.generate_signals(data)["signal"]
    entries = sig.index[(sig == 1) & (sig.shift(1, fill_value=0) == 0)]
    entries = [d for d in entries if data.index.get_loc(d) > strat.warmup_bars()]
    assert [e["date"] for e in out["events"]] == [d.strftime("%Y-%m-%d") for d in entries]
    assert out["warmup_bars"] == 29
    assert _row(out, 5)["baseline"]["bars"] == len(data) - 29 - 5


@pytest.mark.parametrize("entry", ["close", "next_open"])
def test_truncating_data_does_not_change_earlier_events(entry):
    # Il segnale viene da generate_signals sui dati completi: lecito solo se troncare i dati non
    # cambia gli eventi precedenti né i loro esiti (assert_no_lookahead lo garantisce per le strategie).
    data = generate_mock_ohlcv("STUDY", period="2y")
    strat = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20))
    full = signal_study(strat, data, horizons=(1, 5, 20), entry=entry)
    for cut in (150, 300, 420):
        part = signal_study(strat, data.iloc[:cut], horizons=(1, 5, 20), entry=entry)
        cut_date = data.index[cut - 1].strftime("%Y-%m-%d")
        before = [e for e in full["events"] if e["date"] <= cut_date]
        assert [e["date"] for e in part["events"]] == [e["date"] for e in before]
        for short, long_ in zip(part["events"], before):
            for h, value in short["returns_pct"].items():
                assert value is None or value == long_["returns_pct"][h]


class WarmupSignal(FixedSignal):
    """Segnale fisso con 4 barre di riscaldamento: il segnale prima della barra 4 non deve contare."""

    def warmup_bars(self) -> int:
        return 4


def test_only_true_entries_after_warmup_are_events():
    #       0  1  2  3  4  5  6  7  8  9  10 11
    sig = [0, 1, 0, 0, 1, 0, 1, 1, 0, 0, 1, 1]
    out = signal_study(WarmupSignal(StrategyParams()), _df(sig=sig), horizons=(1,))
    # Barra 1: prima del riscaldamento. Barra 4: segnale a 1 sulla prima barra valida, dove il
    # segnale precedente non è ancora definito: nessun passaggio osservato (il backtest comprerebbe
    # alla barra 5, lo studio non lo conta). Eventi alle barre 6 e 10.
    assert [e["date"] for e in out["events"]] == ["2024-01-07", "2024-01-11"]
    assert out["warmup_bars"] == 4
    assert _row(out, 1)["baseline"]["bars"] == len(CLOSE) - 4 - 1


def test_entry_on_first_valid_bar_is_not_an_event():
    sig = [1] * len(CLOSE)
    out = signal_study(FixedSignal(StrategyParams()), _df(sig=sig), horizons=(1,))
    assert out["events"] == [] and _row(out, 1)["events"] == 0


@pytest.mark.parametrize("bad", [float("nan"), 0.0, -1.0, float("inf")])
def test_invalid_close_is_rejected(bad):
    close = list(CLOSE)
    close[5] = bad
    with pytest.raises(ValueError, match="close"):
        signal_study(FixedSignal(StrategyParams()), _df(close=close), horizons=(1,))


def test_invalid_close_before_warmup_is_ignored():
    close = list(CLOSE)
    close[1] = float("nan")
    sig = [0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 1, 1]
    out = signal_study(WarmupSignal(StrategyParams()), _df(close=close, sig=sig), horizons=(1,))
    assert [e["date"] for e in out["events"]] == ["2024-01-07", "2024-01-11"]


def test_no_negative_zero_in_output():
    close = [10, 10, 10, 10, 10, 10, 10, 9, 10, 10, 10, 10]
    sig = [0, 0, 1, 0, 1, 0, 1, 0, 0, 0, 0, 0]        # esiti a 1 barra: 0, 0, −10%
    out = signal_study(FixedSignal(StrategyParams()), _df(close=close, sig=sig), horizons=(1,))
    row = _row(out, 1)
    assert row["median_pct"] == 0.0 and str(row["median_pct"]) == "0.0"
    assert all(str(v) != "-0.0" for e in out["events"] for v in e["returns_pct"].values())


def test_fragility_matches_round_trip_stats():
    pnl = [0.02, 0.03, -0.09, 0.01, -0.12, 0.025, -0.01]
    idx = pd.date_range("2024-01-01", periods=2 * len(pnl), freq="D")
    trades = pd.DataFrame({"side": ["BUY", "SELL"] * len(pnl),
                           "price": [p for r in pnl for p in (100.0, 100.0 * (1 + r))]}, index=idx)
    assert round(_fragility(np.asarray(pnl)), 4) == round_trip_stats(trades)["fragility_ratio"]
    assert _fragility(np.asarray([-0.01, -0.02])) is None          # nessun guadagno
    assert _fragility(np.asarray([0.05, -0.01])) == 0.0            # nessuna perdita di coda


def test_no_events_gives_empty_rows():
    out = signal_study(FixedSignal(StrategyParams()), _df(sig=[0] * len(CLOSE)), horizons=(1,))
    assert out["events"] == []
    row = _row(out, 1)
    assert row["events"] == 0 and row["mean_pct"] is None and row["fragility_ratio"] is None
    assert row["baseline"]["bars"] == len(CLOSE) - 1


def test_rejects_invalid_arguments():
    strat = FixedSignal(StrategyParams())
    for horizons in ((), (0,), (-1, 5), (1.5,), (5, 5)):
        with pytest.raises(ValueError):
            signal_study(strat, _df(), horizons=horizons)
    with pytest.raises(ValueError):
        signal_study(strat, _df(), entry="open")
    with pytest.raises(ValueError):
        signal_study(strat, _df().drop(columns="open"), entry="next_open")


def test_result_is_plain_json():
    out = signal_study(FixedSignal(StrategyParams()), _df(), horizons=(1, 3))
    assert json.loads(json.dumps(out, allow_nan=False)) == out
