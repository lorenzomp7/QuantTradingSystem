"""
Filtro facoltativo del bot sul consenso tecnico giornaliero (voce 42 del Piano, contratto I20):
`RATING_FILTER` (off/not_sell/buy), `RatingFilter` in `core/pipeline.py`, provider e cache in
`core/engine.py`. Spento per predefinito: nessun download e bot identico. Agisce solo sui nuovi
BUY: vendite e stop passano sempre. Solo dati costruiti: nessuna chiamata di rete.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from config import Settings
from core.pipeline import (
    AccountView,
    RatingFilter,
    RiskContext,
    RiskDecision,
    Target,
)
from execution.broker import PaperBroker
from tests.conftest import FixedSignal
from utils.data_fetcher import DataInfo

SELL_RATING = {"label": "sell", "label_text": "vendita", "score": -0.238095, "bar": "2026-12-08T00:00:00",
               "close": 100.0, "buy": 4, "sell": 9, "neutral": 8, "total": 21, "missing": 0}
SELL_NOTE = "BUY non inviato: consenso tecnico 1d «vendita» (saldo −0,238) con RATING_FILTER=not_sell"


def _hourly(sig, n=60, price=100.0):
    idx = pd.date_range("2026-12-01", periods=n, freq="h", name="date")
    close = np.full(n, price)
    return pd.DataFrame({"open": close, "high": close + 0.5, "low": close - 0.5, "close": close,
                         "volume": 1000.0, "sig": sig}, index=idx)


def _daily(close, end):
    close = np.asarray(close, dtype=float)
    idx = pd.date_range(end=end, periods=len(close), freq="D", name="date")
    return pd.DataFrame({"open": close, "high": close + 0.5, "low": close - 0.5, "close": close,
                         "volume": 1000.0}, index=idx)


class _Bot:
    """Dati del bot fissi (modificabili), scaricati «adesso» per l'orologio del motore."""

    last_source_used = "mock"

    def __init__(self, data, clock):
        self.data, self.clock = data, clock

    def pin(self, *a):
        pass

    def get_ohlcv_with_info(self, symbol, period, interval):
        df = self.data.copy()
        return df, DataInfo(symbol=symbol, interval=interval, requested_source="mock", source="mock",
                            rows=len(df), last_bar=df.index[-1].isoformat(),
                            fetched_at=(self.clock() - pd.Timestamp(0)).total_seconds())


class _Daily:
    """Candele giornaliere del filtro: conta i download; `data` può essere un'eccezione."""

    def __init__(self, data, clock, source="mock", requested="mock"):
        self.data, self.clock, self.source, self.requested = data, clock, source, requested
        self.calls = []

    def get_ohlcv_with_info(self, symbol, period, interval):
        self.calls.append((symbol, period, interval))
        if isinstance(self.data, Exception):
            raise self.data
        df = self.data.copy()
        return df, DataInfo(symbol=symbol, interval=interval, requested_source=self.requested, source=self.source,
                            rows=len(df), last_bar=df.index[-1].isoformat(),
                            fetched_at=(self.clock() - pd.Timestamp(0)).total_seconds())


def _engine(mode="not_sell", sig=1, daily=None, source="mock", requested="mock", **cfg_changes):
    from core.engine import TradingEngine

    data = _hourly(sig)
    clock = {"now": data.index[-1] + pd.Timedelta(minutes=30)}
    now = lambda: clock["now"]  # noqa: E731
    if daily is None:
        daily = _daily(np.full(300, 100.0), clock["now"].normalize())           # piatto: «neutro»
    cfg = replace(Settings(), data_source="mock", symbol="SPY", data_interval="1h", data_period="60d",
                  rating_filter=mode, **cfg_changes)
    rating_fetcher = _Daily(daily, now, source=source, requested=requested)
    eng = TradingEngine(cfg, strategy=FixedSignal(), fetcher=_Bot(data, now),
                        broker=PaperBroker(initial_cash=10_000, fee_bps=0), clock=now,
                        rating_fetcher=rating_fetcher)
    return eng, clock, rating_fetcher


def _sell(monkeypatch, out=None):
    import core.engine

    monkeypatch.setattr(core.engine, "technical_rating", lambda data: dict(out or SELL_RATING))


# ------------------------------------------------------------ 11. Settings
@pytest.mark.parametrize("raw,mode", [("", "off"), ("off", "off"), ("not_sell", "not_sell"), ("buy", "buy"),
                                      (" BUY ", "buy"), (" Not_Sell", "not_sell")])
def test_settings_read_rating_filter(monkeypatch, raw, mode):
    monkeypatch.setenv("RATING_FILTER", raw)
    assert Settings().rating_filter == mode


def test_settings_default_is_off(monkeypatch):
    monkeypatch.delenv("RATING_FILTER", raising=False)
    assert Settings().rating_filter == "off"


@pytest.mark.parametrize("raw", ["sell", "on", "1", " Sell ", "BUY!"])
def test_bad_rating_filter_stops_the_start(monkeypatch, raw):
    monkeypatch.setenv("RATING_FILTER", raw)
    with pytest.raises(ValueError) as e:
        Settings()
    assert str(e.value) == f"RATING_FILTER deve essere off, not_sell o buy (vuota = off), ricevuto {raw!r}"


# ------------------------------------------------------------ RatingFilter da solo
def _ctx(position):
    return RiskContext(price=100.0, account=AccountView(10_000.0, position, 0.0, 0.0), bar="b", equity=10_000.0)


def test_rating_filter_only_looks_at_new_buys():
    calls = []

    def provider():
        calls.append(1)
        return dict(SELL_RATING)

    flt = RatingFilter("not_sell", provider)
    buy, flat = Target("SPY", 1.0), Target("SPY", 0.0)
    assert flt.review(None, _ctx(0.0)) == RiskDecision(None, None, None)
    assert flt.review(flat, _ctx(5.0)) == RiskDecision(flat, None, None)
    assert flt.review(buy, _ctx(5.0)) == RiskDecision(buy, None, None)           # già dentro: niente
    assert flt.review(buy, RiskContext()) == RiskDecision(buy, None, None)       # posizione ignota
    assert flt.review(None, RiskContext()) == RiskDecision(None, None, None)     # /api/status
    assert calls == [] and flt.last_check is None
    d = flt.review(buy, _ctx(0.0))
    assert d == RiskDecision(None, None, SELL_NOTE) and calls == [1]
    assert flt.last_check == {"label": "sell", "score": -0.238095, "bar": "2026-12-08T00:00:00", "allowed": False}
    st = flt.status()
    assert st["mode"] == "not_sell" and st["timeframe"] == "1d" and st["last_note"] == SELL_NOTE
    assert st["error"] is None and st["last"]["label"] == "sell" and st["last"]["label_text"] == "vendita"


@pytest.mark.parametrize("mode,label,allowed", [
    ("not_sell", "strong_buy", True), ("not_sell", "buy", True), ("not_sell", "neutral", True),
    ("not_sell", "sell", False), ("not_sell", "strong_sell", False), ("not_sell", None, False),
    ("buy", "strong_buy", True), ("buy", "buy", True), ("buy", "neutral", False), ("buy", "sell", False),
    ("buy", None, False),
])
def test_rating_filter_rules(mode, label, allowed):
    texts = {"strong_buy": "acquisto forte", "buy": "acquisto", "neutral": "neutro", "sell": "vendita",
             "strong_sell": "vendita forte", None: "dati insufficienti"}
    out = {**SELL_RATING, "label": label, "label_text": texts[label], "score": 0.0 if label else None}
    if label is None:
        out["reason"] = "dati insufficienti: 5 indicatori calcolabili su 21, ne servono almeno 8"
    flt = RatingFilter(mode, lambda: dict(out))
    d = flt.review(Target("SPY", 1.0), _ctx(0.0))
    assert d.blocked is None and (d.target is not None) == allowed and (d.note is None) == allowed
    if label is None:
        assert d.note == ("BUY non inviato: consenso tecnico 1d non disponibile (dati insufficienti: 5 indicatori "
                          f"calcolabili su 21, ne servono almeno 8) con RATING_FILTER={mode}")
        assert flt.status()["error"].startswith("dati insufficienti")


def test_rating_filter_provider_error_is_unavailable():
    def boom():
        raise OSError("rete giù")

    flt = RatingFilter("buy", boom)
    d = flt.review(Target("SPY", 1.0), _ctx(0.0))
    assert d.target is None and d.blocked is None
    assert d.note == "BUY non inviato: consenso tecnico 1d non disponibile (OSError: rete giù) con RATING_FILTER=buy"
    assert flt.status()["error"] == "OSError: rete giù" and flt.status()["last"] is None
    assert flt.last_check == {"label": None, "score": None, "bar": None, "allowed": False}


def test_rating_filter_rejects_unknown_modes():
    for bad in ("off", "sell", "", None):
        with pytest.raises(ValueError):
            RatingFilter(bad, lambda: {})


# ------------------------------------------------------------ 10. Nel motore
def test_filter_off_downloads_nothing_and_keeps_the_signal(monkeypatch):
    eng, _, daily = _engine(mode="off")
    assert eng.rating_filter is None
    s = eng.run_cycle()
    assert s["order"]["side"] == "BUY" and s["order"]["status"] == "filled"
    assert "rating_filter" not in s and "risk_note" not in s
    assert eng.status()["rating_filter"] is None and daily.calls == []


def test_not_sell_with_sell_skips_the_buy(monkeypatch):
    _sell(monkeypatch)
    eng, _, daily = _engine()
    s = eng.run_cycle()
    assert s["order"] is None and s["action"] == "HOLD" and s["orders_blocked"] is None
    assert s["skipped"].startswith("BUY non inviato: consenso tecnico 1d «vendita»") and s["skipped"] == SELL_NOTE
    assert s["risk_note"] == SELL_NOTE
    assert s["rating_filter"] == {"label": "sell", "score": -0.238095, "bar": "2026-12-08T00:00:00",
                                  "allowed": False}
    assert daily.calls == [("SPY", "2y", "1d")]
    st = eng.status()["rating_filter"]
    assert st["mode"] == "not_sell" and st["last_note"] == SELL_NOTE and st["error"] is None
    assert st["last"]["label"] == "sell" and st["last"]["data_source"] == "mock"
    assert st["last"]["checked_at"] == eng._now().isoformat()
    assert eng.broker.get_position("SPY") == 0
    assert len(daily.calls) == 1                         # /api/status non scarica nulla


def test_real_daily_rating_neutral_lets_the_buy_through_and_buy_mode_does_not():
    eng, clock, daily = _engine()
    s = eng.run_cycle()
    assert s["order"]["side"] == "BUY" and s["skipped"] is None
    assert s["rating_filter"]["label"] == "neutral" and s["rating_filter"]["allowed"] is True
    # La candela giornaliera in formazione (quella di oggi) non vota.
    assert s["rating_filter"]["bar"] == (clock["now"].normalize() - pd.Timedelta(days=1)).isoformat()
    assert eng.status()["rating_filter"]["last"]["label_text"] == "neutro"
    eng2, _, _ = _engine(mode="buy")
    s2 = eng2.run_cycle()
    assert s2["order"] is None
    # Piatto con massimi e minimi a ±0,5: PSAR e ATR stop restano lunghi sotto il close (2 voti su 21 = 0,095:
    # neutro). Con 3 decimali il saldo non sembra sulla soglia di 0,1.
    assert s2["skipped"] == "BUY non inviato: consenso tecnico 1d «neutro» (saldo +0,095) con RATING_FILTER=buy"


def test_real_daily_strong_sell_is_denied():
    end = pd.Timestamp("2026-12-03")
    eng, _, _ = _engine(daily=_daily(400.0 - np.arange(300.0), end))
    s = eng.run_cycle()
    assert s["order"] is None and s["skipped"].startswith("BUY non inviato: consenso tecnico 1d «vendita forte» (saldo −")


@pytest.mark.parametrize("case", ["fallback", "short", "error"])
def test_unavailable_rating_skips_the_buy(case):
    kwargs = {}
    if case == "fallback":
        kwargs = dict(source="mock", requested="yahoo")
    elif case == "short":
        kwargs = dict(daily=_daily(np.full(5, 100.0), pd.Timestamp("2026-12-02")))
    else:
        kwargs = dict(daily=OSError("timeout"))
    eng, _, _ = _engine(**kwargs)
    s = eng.run_cycle()
    assert s["order"] is None and s["orders_blocked"] is None
    assert s["skipped"].startswith("BUY non inviato: consenso tecnico 1d non disponibile (")
    assert s["skipped"].endswith(") con RATING_FILTER=not_sell")
    assert s["rating_filter"]["allowed"] is False
    assert eng.status()["rating_filter"]["error"]
    if case == "error":
        assert "OSError: timeout" in s["skipped"]
    if case == "fallback":
        assert "ripiego" in s["skipped"]


def test_exit_sell_and_bot_stop_pass_with_strong_sell(monkeypatch):
    import core.engine

    eng, clock, daily = _engine(risk_stop_loss_pct=5.0)
    assert eng.run_cycle()["order"]["side"] == "BUY"                     # consenso neutro: entra
    assert len(daily.calls) == 1
    eng2, _, daily2 = _engine()
    assert eng2.run_cycle()["order"]["side"] == "BUY"
    strong = {**SELL_RATING, "label": "strong_sell", "label_text": "vendita forte", "score": -0.8}
    monkeypatch.setattr(core.engine, "technical_rating", lambda data: dict(strong))
    eng._rating_cache = None
    # In posizione con segnale a 1: HOLD, filtro non chiamato.
    s = eng.run_cycle()
    assert s["action"] == "HOLD" and "rating_filter" not in s and len(daily.calls) == 1
    # Stop del bot: prezzo del ciclo 10% sotto l'ingresso.
    last = eng.fetcher.data.index[-1]
    eng.fetcher.data.loc[last, ["close", "low"]] = [90.0, 89.5]
    s = eng.run_cycle()
    assert s["order"]["side"] == "SELL" and s["order"]["status"] == "filled"
    assert s["order"].get("reason") == "risk_stop_loss" and len(daily.calls) == 1
    # Uscita del segnale con un'altra posizione aperta.
    eng2._rating_cache = None
    nxt = _hourly(0, n=61)                       # una candela in più e segnale a 0: si valuta di nuovo
    eng2.fetcher.data = nxt
    eng2.clock = lambda: nxt.index[-1] + pd.Timedelta(minutes=30)
    s = eng2.run_cycle()
    assert s["order"]["side"] == "SELL" and s["order"]["status"] == "filled" and len(daily2.calls) == 1
    # Piatto con target 0: nessun download.
    s = eng2.run_cycle()
    assert s["order"] is None and len(daily2.calls) == 1 and "rating_filter" not in s


def test_daily_rating_is_cached_for_15_minutes(monkeypatch):
    from core.engine import RATING_FILTER_TTL

    assert RATING_FILTER_TTL == 900
    _sell(monkeypatch)
    eng, clock, daily = _engine()
    start = clock["now"]
    eng.run_cycle()
    clock["now"] = start + pd.Timedelta(minutes=10)
    s = eng.run_cycle()
    assert len(daily.calls) == 1 and s["skipped"] == SELL_NOTE
    clock["now"] = start + pd.Timedelta(minutes=16)
    eng.run_cycle()
    assert len(daily.calls) == 2


def test_filter_stays_out_of_the_risk_chain():
    # Il filtro si chiama per ultimo, solo per un BUY che partirebbe: non è nella catena del rischio
    # (che gira prima del blocco per la qualità delle candele e dell'attesa dell'incrocio).
    from core.pipeline import ChainedRisk, DataGuard, ProtectionRisk

    eng, _, _ = _engine(risk_stop_loss_pct=5.0)
    assert isinstance(eng.risk, ChainedRisk) and [type(m) for m in eng.risk.managers] == [DataGuard, ProtectionRisk]
    assert isinstance(eng.rating_filter, RatingFilter) and eng.rating_filter.mode == "not_sell"
    eng2, _, _ = _engine()
    assert isinstance(eng2.risk, DataGuard) and isinstance(eng2.rating_filter, RatingFilter)


def test_filter_waits_for_the_quality_block():
    eng, clock, daily = _engine(data_quality_block=True)
    data = eng.fetcher.data
    bad = data.index[-2]                                     # ultima candela chiusa: high < low
    data.loc[bad, ["high", "low"]] = [99.0, 101.0]
    s = eng.run_cycle()
    assert s["order"] is None and s["orders_blocked"] and "rating_filter" not in s
    assert daily.calls == [] and eng.status()["rating_filter"]["last"] is None


def test_filter_waits_for_a_new_cross():
    eng, _, daily = _engine(entry_after_new_cross=True)
    s = eng.run_cycle()
    assert s["order"] is None and "ENTRY_AFTER_NEW_CROSS" in s["skipped"]
    assert daily.calls == [] and "rating_filter" not in s


def test_rating_fetcher_is_lazy_and_separate():
    from core.engine import TradingEngine

    eng = TradingEngine(replace(Settings(), data_source="mock"))
    assert eng._rating_fetcher is None
    f = eng.rating_fetcher
    assert f is eng.rating_fetcher and f is not eng.fetcher and f.source == "mock" and f.cache_ttl_seconds == 300


def test_settings_normalize_rating_filter_also_when_built_by_hand():
    assert replace(Settings(), rating_filter=" Not_Sell ").rating_filter == "not_sell"
    with pytest.raises(ValueError) as e:
        replace(Settings(), rating_filter=" Sell ")
    assert str(e.value).endswith("ricevuto ' Sell '")


@pytest.mark.parametrize("score,text", [(-0.238095, "−0,238"), (0.095238, "+0,095"), (0.0, "0,000"),
                                        (0.5, "+0,500"), (-1.0, "−1,000"), (None, "n.d.")])
def test_score_text_has_three_decimals(score, text):
    flt = RatingFilter("buy", lambda: {**SELL_RATING, "label": "sell", "score": score})
    assert flt.review(Target("SPY", 1.0), _ctx(0.0)).note == \
        f"BUY non inviato: consenso tecnico 1d «vendita» (saldo {text}) con RATING_FILTER=buy"
