"""
Dimensionamento per volatilità (giro 9, voce 39, contratto I19): `VolatilitySizer` di core/pipeline.py,
usato dal bot (`TradingEngine`, SIZER=volatility) e dal backtest a eventi (`volatility=`), con l'ATR di Wilder
della candela del segnale (mai di quella in formazione o di quella d'esecuzione).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from core.pipeline import (
    AccountView,
    MarketView,
    OrderIntent,
    PercentOfCashSizer,
    Sizing,
    Target,
    VolatilitySizer,
    fit_quantity,
)
from strategy.indicators import atr


def _account(cash=10_000.0, fee=0.0, slip=0.0) -> AccountView:
    return AccountView(cash=cash, position=0.0, fee_bps=fee, slippage_bps=slip)


def _sizer(risk=1.0, mult=2.0, window=14, cap=100.0) -> VolatilitySizer:
    return VolatilitySizer(risk, mult, window, cap)


def _qty(sizing: Sizing) -> float:
    assert sizing.intent is not None, sizing.skipped
    return sizing.intent.quantity


# ------------------------------------------------------------------ 1. Conti a mano
@pytest.mark.parametrize("atr_value, expected", [(50.0, 1.0), (100.0, 0.5), (25.0, 2.0)])
def test_quantity_by_hand(atr_value, expected):
    # cassa 10 000, rischio 1% = 100; stop a 2 × ATR: 100 / (2 × ATR) unità.
    got = _sizer().size(Target("X", 1.0), 100.0, _account(), MarketView(atr=atr_value, bar="2026-01-02T00:00:00"))
    assert got == Sizing(OrderIntent("X", "BUY", expected, 100.0, "signal"))


def test_fee_does_not_change_the_risk_quantity_below_the_cap():
    got = _sizer().size(Target("X", 1.0), 100.0, _account(fee=5.0), MarketView(atr=50.0))
    assert _qty(got) == 1.0


def test_quantity_is_rounded_down_to_six_decimals():
    # 100 / (3 × 7) = 4.7619047…: per difetto, mai per eccesso.
    got = _sizer(mult=3.0).size(Target("X", 1.0), 100.0, _account(), MarketView(atr=7.0))
    assert _qty(got) == 4.761904


def test_target_weight_scales_the_risk():
    got = _sizer().size(Target("X", 0.5), 100.0, _account(), MarketView(atr=50.0))
    assert _qty(got) == 0.5


# ------------------------------------------------------------------ 2. Tetto della quota
@pytest.mark.parametrize("atr_value", [0.01, 0.0])
@pytest.mark.parametrize("cap", [100.0, 40.0])
@pytest.mark.parametrize("fee, slip", [(0.0, 0.0), (5.0, 3.0), (17.0, 11.0)])
def test_cap_equals_percent_of_cash_sizer(atr_value, cap, fee, slip):
    # ATR minuscolo o nullo: comanda il tetto, identico al dimensionamento a quota con la stessa percentuale.
    # Con ATR 0.01 il rischio (5000 unità) comanda sotto ~2 di prezzo: il prezzo minuscolo solo con ATR 0.
    for price in (100.0, 61_234.5, 3.3) + ((0.123456,) if atr_value == 0 else ()):
        account = _account(cash=10_000.0, fee=fee, slip=slip)
        got = _sizer(cap=cap).size(Target("X", 1.0), price, account, MarketView(atr=atr_value))
        want = PercentOfCashSizer(cap).size(Target("X", 1.0), price, account)
        assert got == want
        q, fill = _qty(got), price * (1 + slip / 10_000)
        assert q * fill * (1 + fee / 10_000) <= 10_000.0 * cap / 100 + 1e-9


def test_cap_is_limited_like_the_percent_sizer():
    account = _account()
    assert _sizer(cap=150.0).size(Target("X", 1.0), 100.0, account, MarketView(atr=0.0)) == \
        PercentOfCashSizer(100.0).size(Target("X", 1.0), 100.0, account)


def test_fit_keeps_the_order_inside_the_budget():
    calls = []

    def fit(qty, fill, fee_bps, budget):
        calls.append((qty, fill, fee_bps, budget))
        return fit_quantity(qty, fill, fee_bps, budget)

    sizer = VolatilitySizer(1.0, 2.0, 14, 30.0, fit=fit)
    got = sizer.size(Target("X", 1.0), 100.0, _account(fee=5.0, slip=5.0), MarketView(atr=0.001))
    qty, fill, fee_bps, budget = calls[-1]
    assert fill == 100.0 * (1 + 5 / 10_000) and fee_bps == 5.0 and budget == 3_000.0
    assert _qty(got) == qty and qty * fill * (1 + fee_bps / 10_000) <= budget


def test_fit_returning_zero_gives_the_percent_text():
    sizer = VolatilitySizer(1.0, 2.0, 14, 100.0, fit=lambda *a: 0.0)
    got = sizer.size(Target("X", 1.0), 100.0, _account(), MarketView(atr=50.0))
    assert got.intent is None and got.skipped.startswith("BUY non dimensionabile: la quantità 1.0 di X")


# ------------------------------------------------------------------ 3. Motivi di salto e parametri
@pytest.mark.parametrize("market", [None, MarketView(), MarketView(atr=float("nan")), MarketView(atr=-1.0),
                                    MarketView(atr=float("inf"))])
def test_missing_atr_skips_the_buy(market):
    got = _sizer(window=10).size(Target("BTC-USD", 1.0), 100.0, _account(), market)
    assert got == Sizing(None, "BUY saltato: ATR(10) di BTC-USD non disponibile sulla candela del segnale "
                               "(servono almeno 10 candele con high, low e close)")


def test_no_cash_skips_with_the_percent_text():
    got = _sizer().size(Target("X", 1.0), 100.0, _account(cash=None), MarketView(atr=1.0))
    assert got == Sizing(None, "BUY saltato: il broker non espone la liquidità disponibile")


def test_tiny_quantity_skips_with_the_risk_text():
    got = _sizer(risk=0.5, mult=3.0).size(Target("ETH", 1.0), 100.0, _account(cash=10.0), MarketView(atr=1e9))
    assert got == Sizing(None, "BUY saltato: con rischio 0.5% e stop a 3 × ATR 1000000000.0 la quantità di ETH "
                               "è sotto 0,000001")


def test_tiny_cap_skips_with_the_cash_text():
    # Il tetto (la cassa) e non il rischio rende nulla la quantità: stesso motivo del dimensionamento a quota.
    got = _sizer().size(Target("X", 1.0), 100.0, _account(cash=1e-5), MarketView(atr=1e-12))
    assert got == PercentOfCashSizer(100.0).size(Target("X", 1.0), 100.0, _account(cash=1e-5))
    assert got.skipped.startswith("Liquidità insufficiente per comprare X")


@pytest.mark.parametrize("name", ["risk_pct", "atr_mult"])
@pytest.mark.parametrize("value", [0, -1, 101, float("nan"), float("inf"), True, "1", None])
def test_invalid_numbers_are_rejected_with_the_name(name, value):
    kw = {"risk_pct": 1.0, "atr_mult": 2.0, "atr_window": 14, "cap_pct": 100.0, name: value}
    with pytest.raises(ValueError) as err:
        VolatilitySizer(**kw)
    assert str(err.value) == f"{name} deve essere un numero finito maggiore di 0 e al massimo 100, ricevuto {value!r}"


@pytest.mark.parametrize("value", [0, 501, 2.5, 14.0, True, "14", None, -3])
def test_invalid_window_is_rejected(value):
    with pytest.raises(ValueError) as err:
        VolatilitySizer(1.0, 2.0, value, 100.0)
    assert str(err.value) == f"atr_window deve essere un intero tra 1 e 500, ricevuto {value!r}"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True, "50"])
def test_invalid_cap_is_rejected(value):
    with pytest.raises(ValueError, match="cap_pct"):
        VolatilitySizer(1.0, 2.0, 14, value)


def test_limits_are_inclusive_and_numpy_numbers_work():
    sizer = VolatilitySizer(np.float64(100.0), 100, np.int64(500), -5)
    assert (sizer.risk_pct, sizer.atr_mult, sizer.atr_window, sizer.cap_pct) == (100.0, 100.0, 500, 0.0)
    assert sizer.needs_cash is True
    assert VolatilitySizer(1e-9, 1e-9, 1, 0.0).atr_window == 1


# ------------------------------------------------------------------ ATR della candela del segnale
def _frame(n=40, seed=3) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100 + np.cumsum(rng.normal(0, 1, n))
    high = close + rng.uniform(0.1, 2, n)
    low = close - rng.uniform(0.1, 2, n)
    idx = pd.date_range("2026-01-01", periods=n, freq="D")
    return pd.DataFrame({"open": close, "high": high, "low": low, "close": close, "volume": 1.0}, index=idx)


def test_atr_series_is_wilder_atr():
    data = _frame()
    pd.testing.assert_series_equal(_sizer(window=5).atr_series(data), atr(data["high"], data["low"], data["close"], 5))


def test_atr_series_needs_high_low_close():
    with pytest.raises(ValueError) as err:
        _sizer().atr_series(_frame().drop(columns=["low"]))
    assert str(err.value) == "Il dimensionamento per volatilità richiede le colonne 'high', 'low' e 'close'."


def test_market_view_is_the_last_closed_bar():
    data = _frame()
    view = _sizer(window=5).market_view(data)
    assert view == MarketView(atr=float(atr(data["high"], data["low"], data["close"], 5).iloc[-1]),
                              bar=data.index[-1].isoformat())
    short = _sizer(window=14).market_view(data.iloc[:13])            # 13 candele: ATR(14) non c'è
    assert short.atr is None and short.bar == data.index[12].isoformat()
    assert _sizer().market_view(data.iloc[:0]) == MarketView(None, None)


def test_atr_is_prefix_invariant():
    # Wilder è causale: l'ATR alla riga t non dipende dalle barre dopo t (stesso valore nel bot e nel backtest).
    data = _frame(80)
    full = _sizer(window=7).atr_series(data).to_numpy()
    for t in range(6, 80, 5):
        assert _sizer(window=7).market_view(data.iloc[: t + 1]).atr == full[t]


def test_other_sizers_accept_and_ignore_the_market():
    from core.pipeline import FixedQuantitySizer

    account = _account()
    assert PercentOfCashSizer(50).size(Target("X", 1.0), 10.0, account, MarketView(atr=1.0)) == \
        PercentOfCashSizer(50).size(Target("X", 1.0), 10.0, account)
    assert FixedQuantitySizer(2).size(Target("X", 1.0), 10.0, account, market=None).intent.quantity == 2
    assert not hasattr(PercentOfCashSizer(50), "market_view") and not hasattr(FixedQuantitySizer(1), "market_view")


def test_zero_atr_has_no_risk_limit():
    # ATR = 0 (prezzi fermi): il rischio non limita (quantità infinita), comanda il tetto.
    got = _sizer(cap=10.0).size(Target("X", 1.0), 100.0, _account(), MarketView(atr=0.0))
    assert _qty(got) == 10.0 and math.isfinite(_qty(got))
