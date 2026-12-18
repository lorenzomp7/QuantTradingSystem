"""Studio dei gap d'apertura (voce 103): dopo un'apertura in forte calo o rialzo il prezzo recupera nella giornata?"""

import numpy as np
import pandas as pd
import pytest

from strategy.research import gap_study
from utils.data_fetcher import generate_mock_ohlcv

FEE, SLIP = 5.0, 5.0


def _df(open_, close) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(close), freq="D")
    o, c = np.asarray(open_, dtype=float), np.asarray(close, dtype=float)
    return pd.DataFrame({"open": o, "high": np.maximum(o, c), "low": np.minimum(o, c), "close": c, "volume": 1.0},
                        index=idx)


def _flat_with(n=10, day=5, open_=95.0, close=95.95):
    """Close 100 senza gap, tranne il giorno `day`: apre a `open_` e chiude a `close`; dopo resta a `close`."""
    opens, closes = [100.0] * n, [100.0] * n
    opens[day] = open_
    for t in range(day, n):
        closes[t] = close
        if t > day:
            opens[t] = close
    return _df(opens, closes)


def _out(open_, close, c, s):
    """Esito di un giorno: close(1 - s) / (open(1 + s)) · (1 - c)² − 1, in punti percentuali."""
    return (close * (1 - s) / (open_ * (1 + s)) * (1 - c) ** 2 - 1) * 100


def _row(out, threshold, direction):
    return next(r for r in out["rows"] if r["threshold"] == threshold and r["direction"] == direction)


def _event_days(k, gap_open=95.0, close=100.0):
    """1 + 2k giorni: i giorni dispari aprono in calo del 5% e chiudono a 100 (k eventi)."""
    n = 1 + 2 * k
    opens = [100.0 if t % 2 == 0 else gap_open for t in range(n)]
    return _df(opens, [close] * n)


# a) un gap del -5% con chiusura +1% sopra l'apertura
def test_a_gap_of_minus_five_percent_is_one_event_for_thresholds_two_and_four():
    out = gap_study(_flat_with(), (2, 4, 6), fee_bps=FEE, slippage_bps=SLIP)
    expected = _out(95.0, 95.95, FEE / 1e4, SLIP / 1e4)
    for threshold in (2, 4):
        row = _row(out, threshold, "down")
        assert row["events"] == 1
        assert row["mean_pct"] == pytest.approx(expected, abs=1e-4)
        assert row["positive_pct"] == 100.0 and row["mean_ci95_pct"] is None
    assert _row(out, 6, "down")["events"] == 0
    assert all(_row(out, s, "up")["events"] == 0 for s in (2, 4, 6))
    assert [e["gap_pct"] for e in out["events"]] == [-5.0]
    assert out["events"][0]["date"] == "2024-01-06"
    assert out["events"][0]["outcome_pct"] == pytest.approx(expected, abs=1e-4)
    assert [(r["threshold"], r["direction"]) for r in out["rows"]] == [
        (2, "down"), (2, "up"), (4, "down"), (4, "up"), (6, "down"), (6, "up")]


# b) costi, excess e separazione calo/rialzo
def test_b_zero_costs_give_exactly_one_percent_and_higher_costs_lower_the_outcome():
    data = _flat_with()
    gross = gap_study(data, (2,), fee_bps=0, slippage_bps=0)
    assert _row(gross, 2, "down")["mean_pct"] == pytest.approx(1.0, abs=1e-9)
    assert gross["events"][0]["outcome_pct"] == 1.0
    net = gap_study(data, (2,), fee_bps=FEE, slippage_bps=0)
    both = gap_study(data, (2,), fee_bps=FEE, slippage_bps=SLIP)
    assert _row(both, 2, "down")["mean_pct"] < _row(net, 2, "down")["mean_pct"] < _row(gross, 2, "down")["mean_pct"]


def test_b_excess_mean_is_the_event_mean_minus_the_baseline_mean_of_all_valid_days():
    data = _flat_with(n=10)
    out = gap_study(data, (2,), fee_bps=0, slippage_bps=0)
    # 9 giorni validi (t >= 1): l'evento rende +1%, gli altri 0% (open = close); baseline compreso l'evento.
    baseline = 1.0 / 9
    assert out["days"] == 9 and out["baseline"]["days"] == 9
    assert out["baseline"]["mean_pct"] == pytest.approx(baseline, abs=1e-4)
    assert _row(out, 2, "down")["excess_mean_pct"] == pytest.approx(1.0 - baseline, abs=1e-4)
    assert out["start"] == "2024-01-02" and out["end"] == "2024-01-10"
    assert out["fee_bps"] == 0 and out["slippage_bps"] == 0 and out["thresholds"] == [2]


def test_b_down_and_up_gaps_are_separate():
    opens = [100.0, 106.0, 100.0, 94.0, 100.0]
    closes = [100.0, 107.0, 100.0, 93.0, 100.0]
    # giorno 1: gap +6% (apre 106 su close 100); giorno 2: gap -6,5% (100 su 107); giorno 3: -6% (94 su 100)
    out = gap_study(_df(opens, closes), (2, 6), fee_bps=0, slippage_bps=0)
    assert _row(out, 6, "up")["events"] == 1
    assert _row(out, 6, "up")["mean_pct"] == pytest.approx((107 / 106 - 1) * 100, abs=1e-4)
    assert _row(out, 6, "down")["events"] == 2     # giorni 2 e 3
    assert _row(out, 2, "up")["events"] == 1 and _row(out, 2, "down")["events"] == 2
    down_outcomes = [(100 / 100 - 1) * 100, (93 / 94 - 1) * 100]
    assert _row(out, 6, "down")["mean_pct"] == pytest.approx(np.mean(down_outcomes), abs=1e-4)
    assert _row(out, 6, "down")["worst_pct"] == pytest.approx(min(down_outcomes), abs=1e-4)
    assert _row(out, 6, "down")["median_pct"] == pytest.approx(np.median(down_outcomes), abs=1e-4)
    assert _row(out, 6, "down")["positive_pct"] == 0.0


def test_b_confidence_interval_is_mean_plus_minus_normal_95_percent():
    out = gap_study(_event_days(5), (2,), fee_bps=0, slippage_bps=0)
    row = _row(out, 2, "down")
    assert row["events"] == 5 and row["mean_ci95_pct"] == [row["mean_pct"], row["mean_pct"]]   # sd = 0
    opens = [100.0, 95.0, 100.0, 95.0, 100.0, 95.0]
    closes = [100.0, 95.0, 100.0, 95.0 * 1.04, 100.0, 95.0 * 0.98]
    out = gap_study(_df(opens, closes), (2,), fee_bps=0, slippage_bps=0)
    vals = np.array([0.0, 4.0, -2.0])
    half = 1.96 * vals.std(ddof=1) / np.sqrt(3)
    assert _row(out, 2, "down")["mean_ci95_pct"] == pytest.approx([vals.mean() - half, vals.mean() + half], abs=1e-3)


# c) campione piccolo
def test_c_sample_warning_below_thirty_events():
    assert _row(gap_study(_event_days(29), (2,), fee_bps=0, slippage_bps=0), 2, "down")["sample_warning"] is True
    out = gap_study(_event_days(30), (2,), fee_bps=0, slippage_bps=0)
    assert _row(out, 2, "down")["events"] == 30 and _row(out, 2, "down")["sample_warning"] is False
    assert _row(out, 2, "up")["sample_warning"] is True       # 0 eventi: campione piccolo


# d) niente look-ahead
def _noisy(n=120, seed=3):
    rng = np.random.default_rng(seed)
    close = 100 * np.cumprod(1 + rng.normal(0, 0.02, n))
    opens = np.empty(n)
    opens[0] = close[0]
    opens[1:] = close[:-1] * (1 + rng.normal(0, 0.035, n - 1))
    return _df(opens, close)


def test_d_truncating_the_data_only_cuts_the_end_of_the_events():
    data = _noisy()
    full = gap_study(data, (2, 4, 6), fee_bps=FEE, slippage_bps=SLIP)["events"]
    assert len(full) > 10
    for k in range(2, len(data) + 1):
        part = gap_study(data.iloc[:k], (2, 4, 6), fee_bps=FEE, slippage_bps=SLIP)["events"]
        assert part == full[:len(part)]
        assert [e["date"] for e in part] == [e["date"] for e in full if e["date"] <= str(data.index[k - 1].date())]


def test_d_changing_the_data_after_t_does_not_change_the_event_in_t():
    data = _noisy()
    full = gap_study(data, (2, 4, 6), fee_bps=FEE, slippage_bps=SLIP)["events"]
    for event in full[:8]:
        t = data.index.get_loc(pd.Timestamp(event["date"]))
        changed = data.copy()
        changed.iloc[t + 1:, changed.columns.get_indexer(["open", "high", "low", "close"])] *= 3.7
        again = gap_study(changed, (2, 4, 6), fee_bps=FEE, slippage_bps=SLIP)["events"]
        assert next(e for e in again if e["date"] == event["date"]) == event


def test_d_truncation_holds_on_the_daily_mock_series():
    data = generate_mock_ohlcv("MOCK", "2y", "1d", seed=5)
    full = gap_study(data, (0.5, 1), fee_bps=FEE, slippage_bps=SLIP)["events"]
    for k in (50, 200, 400, len(data)):
        part = gap_study(data.iloc[:k], (0.5, 1), fee_bps=FEE, slippage_bps=SLIP)["events"]
        assert part == full[:len(part)]


# e) soglie e dati non validi
@pytest.mark.parametrize("thresholds", [(), (0,), (-1,), (100,), (2, 2), (float("nan"),), (True,), ("2",)])
def test_e_invalid_thresholds_are_rejected(thresholds):
    with pytest.raises(ValueError):
        gap_study(_flat_with(), thresholds, fee_bps=0, slippage_bps=0)


def test_e_days_with_invalid_open_are_skipped_and_invalid_close_is_an_error():
    data = _flat_with()
    data.iloc[5, data.columns.get_loc("open")] = np.nan          # il giorno del gap perde l'open
    out = gap_study(data, (2,), fee_bps=0, slippage_bps=0)
    assert out["events"] == [] and out["days"] == 8
    data = _flat_with()
    data.iloc[3, data.columns.get_loc("close")] = np.nan
    with pytest.raises(ValueError, match="close"):
        gap_study(data, (2,), fee_bps=0, slippage_bps=0)


def test_e_costs_are_required_by_name():
    with pytest.raises(TypeError):
        gap_study(_flat_with(), (2, 4, 6), 5, 5)
