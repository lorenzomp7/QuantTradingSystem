"""Segnale, dimensionamento, rischio ed esecuzione separati (punto 9 del Piano): `core/pipeline.py`."""

import ast
import json
import math
import random
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from config import Settings
from core import pipeline
from core.engine import TradingEngine
from core.pipeline import (
    AccountView,
    DataGuard,
    Executor,
    FixedQuantitySizer,
    NoRisk,
    OrderIntent,
    PercentOfCashSizer,
    RiskContext,
    RiskDecision,
    Sizing,
    Target,
    account_view,
    sizer_from_settings,
    target_from_signal,
)
from execution.broker import STATUS_FILLED, STATUS_REJECTED, PaperBroker
from utils.data_fetcher import DataInfo, MarketDataFetcher, generate_mock_ohlcv, normalize_ohlcv, utc_now

ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------- Riferimento: il codice di prima
_OLD_MAX_FIT_STEPS = 100


def _old_fit_quantity(qty, fill, fee_bps, budget):
    """Copia di `core.engine.fit_quantity` prima della separazione (commit dd1d23b)."""
    for _ in range(_OLD_MAX_FIT_STEPS):
        if qty <= 0:
            return 0.0
        notional = qty * fill
        if notional + notional * fee_bps / 10_000 <= budget:
            return qty
        nxt = round(qty - 1e-6, 6)
        qty = nxt if nxt < qty else math.nextafter(qty, 0.0)
    return 0.0


def _old_buy_quantity(cash, price, fee_bps, slippage_bps, pct_setting, symbol="X"):
    """
    Copia di `TradingEngine._buy_quantity` prima della separazione (ramo percentuale), con
    cassa e costi passati come argomenti. Restituisce (quantità, motivo del salto).
    """
    pct = min(max(pct_setting, 0.0), 100.0) / 100
    slip = slippage_bps / 10_000
    fill = price * (1 + slip)
    budget = cash * pct
    qty = int(budget / (fill * (1 + fee_bps / 10_000)) * 1e6) / 1e6
    if qty <= 0:
        return 0.0, (f"Liquidità insufficiente per comprare {symbol} @ {price!r}: "
                     f"disponibili {budget:.2f}")
    fitted = _old_fit_quantity(qty, fill, fee_bps, budget)
    if fitted <= 0:
        return fitted, (f"BUY non dimensionabile: la quantità {qty!r} di {symbol} @ {fill!r} "
                        f"(fee {fee_bps} bps) non entra in {budget!r} dopo {_OLD_MAX_FIT_STEPS} riduzioni")
    return fitted, None


def _info(requested="mock", source="mock", last_bar=None, interval="1h"):
    return DataInfo(symbol="X", interval=interval, requested_source=requested, source=source, rows=100,
                    last_bar=str(utc_now()) if last_bar is None else last_bar, fetched_at=0.0)


# ------------------------------------------------------------ Dimensionamento
def test_percent_sizer_matches_old_buy_quantity():
    rng = random.Random(20261130)
    cases = []
    for _ in range(4_000):
        cash = rng.choice([0.0, 0.004, 1.0, rng.uniform(0, 50), rng.uniform(0, 1e5), rng.uniform(0, 1e9),
                           10_000.0, 9_810.900682507578])
        price = rng.choice([rng.uniform(1e-7, 1e-5), rng.uniform(0.01, 10), rng.uniform(10, 1e3),
                            rng.uniform(1e3, 1e5), 1.5464e-06, 60_827.1796875])
        fee = rng.choice([0.0, 5.0, 10.0, rng.uniform(0, 100), 9_999.0])
        slip = rng.choice([0.0, 3.0, 12.5, rng.uniform(0, 200)])
        pct = rng.choice([100.0, 37.5, 0.0, -5.0, 150.0, rng.uniform(0, 100)])
        cases.append((cash, price, fee, slip, pct))
    for cash, price, fee, slip, pct in cases:
        sizer = PercentOfCashSizer(pct)
        account = AccountView(cash=cash, position=0.0, fee_bps=fee, slippage_bps=slip)
        got = sizer.size(Target("X", 1.0), price, account)
        want_qty, want_reason = _old_buy_quantity(cash, price, fee, slip, pct)
        if want_reason is None:
            assert got.skipped is None and got.intent is not None, (cash, price, fee, slip, pct)
            assert got.intent.quantity == want_qty                         # uguaglianza esatta
            assert (got.intent.side, got.intent.symbol, got.intent.reference_price) == ("BUY", "X", price)
        else:
            assert got.intent is None and got.skipped == want_reason, (cash, price, fee, slip, pct)

    # Anche attraverso il motore, con un PaperBroker vero: `_buy_quantity` dà lo stesso numero.
    for cash, price, fee, slip, pct in cases[:400]:
        if fee >= 10_000:
            continue
        cfg = replace(Settings(), data_source="mock", position_size_pct=pct, trade_quantity=0.0)
        broker = PaperBroker(initial_cash=10_000, fee_bps=fee, slippage_bps=slip)
        broker.cash = cash
        eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=broker)
        want_qty, want_reason = _old_buy_quantity(cash, price, fee, slip, pct, symbol=cfg.symbol)
        assert eng._buy_quantity(price) == want_qty
        assert eng._buy_skip_reason == want_reason


def test_percent_sizer_without_cash_gives_the_old_reason():
    got = PercentOfCashSizer(100).size(Target("X", 1.0), 10.0, AccountView(None, 0.0, 5.0, 0.0))
    assert got == Sizing(None, "BUY saltato: il broker non espone la liquidità disponibile")


def test_fixed_quantity_sizer_wins_over_percent():
    cfg = replace(Settings(), trade_quantity=0.25, position_size_pct=37.5)
    sizer = sizer_from_settings(cfg)
    assert isinstance(sizer, FixedQuantitySizer) and sizer.quantity == 0.25
    account = AccountView(cash=1.0, position=0.0, fee_bps=5.0, slippage_bps=0.0)   # la cassa non conta
    got = sizer.size(Target("X", 1.0), 60_000.0, account)
    assert got.skipped is None and got.intent == OrderIntent("X", "BUY", 0.25, 60_000.0, "signal")
    assert isinstance(sizer_from_settings(replace(cfg, trade_quantity=0.0)), PercentOfCashSizer)
    assert sizer_from_settings(replace(cfg, trade_quantity=0.0)).pct == 37.5
    with pytest.raises(ValueError):
        FixedQuantitySizer(0)


def test_zero_percent_gives_skip_reason():
    got = PercentOfCashSizer(0.0).size(Target("BTC-USD", 1.0), 123.5, AccountView(10_000.0, 0.0, 5.0, 0.0))
    assert got.intent is None
    assert got.skipped == "Liquidità insufficiente per comprare BTC-USD @ 123.5: disponibili 0.00"


def test_target_and_intent_values():
    assert target_from_signal("X", 1) == Target("X", 1.0, "signal")
    assert target_from_signal("X", 0) == Target("X", 0.0, "signal")
    for bad in (-0.1, 1.5, math.nan, math.inf, True):
        with pytest.raises(ValueError):
            Target("X", bad)
    with pytest.raises(ValueError):
        target_from_signal("X", -1)
    # Peso tra 0 e 1: si compra quella frazione del budget (con 1 il conto è identico a prima).
    full = PercentOfCashSizer(100).size(Target("X", 1.0), 10.0, AccountView(1_000.0, 0.0, 0.0, 0.0))
    half = PercentOfCashSizer(100).size(Target("X", 0.5), 10.0, AccountView(1_000.0, 0.0, 0.0, 0.0))
    assert (full.intent.quantity, half.intent.quantity) == (100.0, 50.0)


def test_account_view_reads_only_what_is_asked():
    class Counting(PaperBroker):
        calls = 0

        def get_position(self, symbol):
            Counting.calls += 1
            return super().get_position(symbol)

    b = Counting(initial_cash=100, fee_bps=3)
    view = account_view(b, "X", fee_bps=1.0, slippage_bps=2.0, position=0.0)
    assert view.position == 0.0 and Counting.calls == 0
    view = account_view(b, "X", fee_bps=1.0, slippage_bps=2.0, read_cash=False, read_position=False)
    assert view == AccountView(None, None, 3.0, 0.0) and Counting.calls == 0
    assert FixedQuantitySizer(1).needs_cash is False and PercentOfCashSizer(10).needs_cash is True


def test_account_view_reads_the_exact_cash():
    b = PaperBroker(initial_cash=10_000, fee_bps=7, slippage_bps=3)
    b.place_order("X", "BUY", 0.123457, 101.0)
    view = account_view(b, "X", fee_bps=1.0, slippage_bps=2.0)
    assert view == AccountView(cash=b.cash, position=0.123457, fee_bps=7.0, slippage_bps=3.0)
    assert view.cash != b.get_account()["cash"]                     # quella del conto è arrotondata

    class NoCashAttr:
        def get_position(self, symbol):
            return 2.0

        def get_account(self):
            return {"cash": "12.5"}

    assert account_view(NoCashAttr(), "X", fee_bps=1.0, slippage_bps=2.0) == AccountView(12.5, 2.0, 1.0, 2.0)

    class Placeholder(NoCashAttr):
        def get_account(self):
            raise NotImplementedError

    assert account_view(Placeholder(), "X", fee_bps=1.0, slippage_bps=2.0).cash is None


# ------------------------------------------------------------------ Rischio
def test_data_guard_blocks_on_fallback_and_stale_data():
    guard = DataGuard()
    target = Target("X", 1.0)
    ok = guard.review(target, RiskContext(_info()))
    assert ok == RiskDecision(target, None)
    fallback = guard.review(target, RiskContext(_info(requested="yahoo")))
    assert fallback.blocked == "dati mock al posto di yahoo: nessun ordine"
    stale = guard.review(target, RiskContext(_info(last_bar="2020-01-01 00:00:00")))
    assert stale.blocked.startswith("dati vecchi (ultima candela 2020-01-01 00:00:00")
    assert guard.review(None, RiskContext(_info(requested="yahoo"))).blocked     # anche senza target
    assert NoRisk().review(target, RiskContext(_info(requested="yahoo"))) == RiskDecision(target, None)


# --------------------------------------------------------------- Esecuzione
def test_executor_does_not_repeat_a_rejected_order_with_same_cash():
    b = PaperBroker(initial_cash=100, fee_bps=0)
    ex = Executor(b)
    big = OrderIntent("X", "BUY", 10.0, 50.0, "signal")
    assert ex.repeated(big) is None
    first = ex.execute(big)
    assert first.status == STATUS_REJECTED and ex.last_rejection == ("BUY", 10.0, 100.0, 50.0, 0.0, 0.0)
    assert ex.repeated(big) == "BUY non ripetuto: 10.0 X già rifiutato dal broker con la stessa liquidità"
    assert b.rejected_count == 1
    # Un altro importo o un'altra cassa: si riprova.
    assert ex.repeated(OrderIntent("X", "BUY", 9.0, 50.0, "signal")) is None
    ok = ex.execute(OrderIntent("X", "BUY", 1.0, 50.0, "signal"))
    assert ok.status == STATUS_FILLED and ex.last_rejection is None
    assert ex.repeated(big) is None
    # Le vendite non toccano la memoria del rifiuto, come prima.
    ex.last_rejection = ("BUY", 10.0, 50.0, 50.0, 0.0, 0.0)
    ex.execute(OrderIntent("X", "SELL", 1.0, 50.0, "signal"))
    assert ex.last_rejection == ("BUY", 10.0, 50.0, 50.0, 0.0, 0.0)


def test_rejected_buy_is_tried_again_when_the_price_falls():
    # Con TRADE_QUANTITY e posizione chiusa la cassa non cambia: senza il prezzo nella memoria
    # il BUY rifiutato non si ripeteva più, nemmeno quando diventava pagabile.
    b = PaperBroker(initial_cash=100, fee_bps=0)
    ex = Executor(b)
    first = ex.execute(OrderIntent("X", "BUY", 10.0, 11.0))
    assert first.status == STATUS_REJECTED and ex.last_rejection == ("BUY", 10.0, 100.0, 11.0, 0.0, 0.0)
    assert ex.repeated(OrderIntent("X", "BUY", 10.0, 11.0)) is not None          # stesso prezzo
    assert ex.repeated(OrderIntent("X", "BUY", 10.0, 12.0)) is not None          # prezzo salito
    cheaper = OrderIntent("X", "BUY", 10.0, 8.0)
    assert ex.repeated(cheaper) is None
    assert ex.execute(cheaper).status == STATUS_FILLED and ex.last_rejection is None


def test_rejection_saved_without_price_is_tried_once_more():
    # last_rejection di uno stato vecchio (lato, quantità, cassa): il prezzo non si conosce, il BUY
    # si riprova una volta; se il broker lo rifiuta di nuovo la memoria ha il prezzo.
    b = PaperBroker(initial_cash=100, fee_bps=0)
    ex = Executor(b)
    ex.last_rejection = ("BUY", 10.0, 100.0)
    big = OrderIntent("X", "BUY", 10.0, 11.0)
    assert ex.repeated(big) is None
    assert ex.execute(big).status == STATUS_REJECTED and ex.last_rejection == ("BUY", 10.0, 100.0, 11.0, 0.0, 0.0)
    assert ex.repeated(big) is not None
    ex.last_rejection = ("BUY", 10.0, 100.0, "11", 0.0, 0.0)       # prezzo non numerico: si riprova
    assert ex.repeated(big) is None
    ex.last_rejection = ("BUY", 10.0, 100.0, 11.0)                 # stato senza costi: si riprova
    assert ex.repeated(big) is None


def test_rejected_buy_is_tried_again_when_the_costs_fall():
    b = PaperBroker(initial_cash=100, fee_bps=50, slippage_bps=20)
    ex = Executor(b)
    intent = OrderIntent("X", "BUY", 10.0, 10.0)                   # 100 + costi > 100: rifiutato
    assert ex.execute(intent).status == STATUS_REJECTED
    assert ex.last_rejection == ("BUY", 10.0, 100.0, 10.0, 50.0, 20.0)
    assert ex.repeated(intent) is not None
    b.set_costs(fee_bps=60)                                        # costi saliti: resta saltato
    assert ex.repeated(intent) is not None
    b.set_costs(fee_bps=10)                                        # commissione scesa: si riprova
    assert ex.repeated(intent) is None
    b.set_costs(fee_bps=50, slippage_bps=0)                        # slippage sceso: si riprova
    assert ex.repeated(intent) is None


def test_pipeline_rejected_status_matches_the_broker():
    assert pipeline._REJECTED == STATUS_REJECTED


# ------------------------------------------------------------------- Motore
def _always(eng, monkeypatch, signal=1):
    monkeypatch.setattr(eng.strategy, "latest_signal",
                        lambda data: {"timestamp": "t", "close": 1.0, "signal": signal, "action": "BUY"})


# Cambiate di proposito con il punto 12: `signal_key` (candela e strategia valutate) e
# `signal_reused` (segnale riusato senza ricalcolo, stessa candela chiusa).
SIGNAL_KEYS = {"action", "close", "crossover", "data_source", "evaluated_at", "order", "orders_blocked",
               "signal", "signal_bar_close", "signal_key", "signal_reused", "skipped", "sma_long", "sma_short",
               "timestamp"}
# Giro 4: `risk` (protezioni, voce 23) e `state_db` (archivio, voce 14), None se spenti, e
# `strategy_params` (tutti i parametri della strategia). Giro 9: `rating_filter` (filtro del consenso, None se spento).
STATUS_KEYS = {"account", "cycles", "data", "data_interval", "data_period", "data_source", "last_data_source_used",
               "last_error", "last_run_at", "last_signal", "loop_interval_seconds", "params", "running",
               "started_at", "strategy", "symbol", "risk", "state_db", "strategy_params", "rating_filter",
               "strategy_exits", "rules"}      # `rules`: voce 101 (file delle regole, impronta e fonti)


def test_run_cycle_signal_dict_keys_unchanged():
    cfg = replace(Settings(), data_source="mock", symbol="BTC-USD", data_interval="1h", data_period="60d")
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"))
    for _ in range(3):
        sig = eng.run_cycle()
        assert set(sig) == SIGNAL_KEYS
    status = eng.status()
    assert set(status) == STATUS_KEYS and set(status["last_signal"]) == SIGNAL_KEYS
    assert json.loads(json.dumps(status, default=str))["cycles"] == 3


def test_engine_accepts_custom_sizer_and_risk(monkeypatch):
    class AlwaysBlock:
        def review(self, target, context):
            return RiskDecision(target, "fermo per prova")

    cfg = replace(Settings(), data_source="mock", trade_quantity=0.0, position_size_pct=100.0)
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"),
                        broker=PaperBroker(initial_cash=10_000, fee_bps=0), sizer=FixedQuantitySizer(0.5),
                        risk=AlwaysBlock())
    _always(eng, monkeypatch)
    sig = eng.run_cycle()
    assert sig["orders_blocked"] == "fermo per prova" and sig["order"] is None and sig["action"] == "HOLD"

    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"),
                        broker=PaperBroker(initial_cash=10_000, fee_bps=0), sizer=FixedQuantitySizer(0.5),
                        risk=NoRisk())
    _always(eng, monkeypatch)
    sig = eng.run_cycle()
    assert sig["action"] == "BUY" and sig["order"]["quantity"] == 0.5 and sig["orders_blocked"] is None
    assert eng._buy_quantity(100.0) == 0.5
    _always(eng, monkeypatch, signal=0)
    sig = eng.run_cycle()
    assert sig["action"] == "SELL" and sig["order"]["quantity"] == 0.5
    # Il costruttore di sempre funziona ancora, con i quattro argomenti posizionali.
    TradingEngine(cfg, None, MarketDataFetcher(source="mock"), PaperBroker())


def test_engine_rejection_memory_survives_like_before(monkeypatch):
    # bot_once legge e scrive `engine._last_rejection`: resta un attributo del motore.
    cfg = replace(Settings(), data_source="mock", trade_quantity=1e9)
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=PaperBroker(initial_cash=100))
    _always(eng, monkeypatch)
    eng.run_cycle()
    side, qty, cash, price, fee, slippage = eng._last_rejection
    assert (side, qty, cash) == ("BUY", 1e9, 100.0) and price > 0
    assert (fee, slippage) == (eng.broker.fee_bps, eng.broker.slippage_bps)
    restored = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=PaperBroker(initial_cash=100))
    _always(restored, monkeypatch)
    restored._last_rejection = tuple(json.loads(json.dumps(list(eng._last_rejection))))
    sig = restored.run_cycle()
    assert sig["order"] is None and "già rifiutato" in sig["skipped"] and restored.broker.rejected_count == 0


# ---------------------------------------------------------------- Purezza
_FORBIDDEN = ("config", "fastapi", "starlette", "uvicorn", "requests", "httpx", "urllib", "http", "socket",
              "yfinance", "ccxt", "alpaca", "datetime", "time", "utils.data_fetcher", "execution",
              "core.engine", "main", "web")


def test_pipeline_module_has_no_config_or_network_imports():
    tree = ast.parse((ROOT / "core" / "pipeline.py").read_text(encoding="utf-8"))
    top_level = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            top_level.append(node.module or "")
        elif isinstance(node, ast.If):                       # solo `if TYPE_CHECKING:` è ammesso
            assert ast.unparse(node.test) == "TYPE_CHECKING"
    for name in top_level:
        assert not any(name == f or name.startswith(f + ".") for f in _FORBIDDEN), name
    # Importato da solo, non si porta dietro configurazione, rete, broker o motore.
    code = ("import sys, json; import core.pipeline; "
            "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[0] in "
            "{'config','fastapi','yfinance','requests','execution','utils','main','web'} "
            "or m == 'core.engine')))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    assert json.loads(out.stdout) == []


# ------------------------------------------- Correzioni dopo QA e revisione
def _with_last_close(eng, monkeypatch, close=None, last_bar=None):
    """Il fetcher del motore restituisce l'ultima chiusura `close` e/o l'ultima candela `last_bar`."""
    orig = eng.fetcher.get_ohlcv_with_info

    def fake(symbol, period, interval):
        df, info = orig(symbol, period, interval)
        if close is not None:
            df = df.copy()
            df.iloc[-1, df.columns.get_loc("close")] = close
        if last_bar is not None:
            info = replace(info, last_bar=last_bar)
        return df, info

    monkeypatch.setattr(eng.fetcher, "get_ohlcv_with_info", fake)


@pytest.mark.parametrize("close", [0.0, -5.0, math.nan, math.inf])
@pytest.mark.parametrize("signal", [0, 1])
def test_invalid_last_price_is_a_cycle_error(monkeypatch, close, signal):
    # Prima un prezzo 0 o NaN finiva in mark_price e lo stato salvato non si caricava più.
    cfg = replace(Settings(), data_source="mock", trade_quantity=0.0, position_size_pct=50.0)
    broker = PaperBroker(initial_cash=10_000, fee_bps=5)
    broker.place_order(cfg.symbol, "BUY", 1.0, 100.0)
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=broker)
    _always(eng, monkeypatch, signal=signal)
    _with_last_close(eng, monkeypatch, close=close)
    before = json.dumps(broker.to_state())
    with pytest.raises(ValueError, match="Prezzo dell'ultima barra non valido"):
        eng.run_cycle()
    assert "Prezzo dell'ultima barra non valido" in eng.last_error
    assert json.dumps(broker.to_state()) == before and broker.rejected_count == 0
    PaperBroker.from_state(json.loads(before))
    assert eng.cycles == 0 and eng.last_signal is None


def test_data_info_is_kept_only_after_the_risk_review(monkeypatch):
    cfg = replace(Settings(), data_source="mock", symbol="BTC-USD", data_interval="1h", data_period="60d")
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"))
    eng.run_cycle()
    good = eng.status()["data"]
    _with_last_close(eng, monkeypatch, last_bar="non è una data")
    with pytest.raises(Exception):
        eng.run_cycle()                                     # DataGuard non sa leggere l'ultima candela
    status = eng.status()                                   # ma lo stato si legge ancora
    assert status["data"]["last_bar"] == good["last_bar"] and status["last_error"]


def _count_calls(broker):
    calls = {"get_account": 0, "get_position": 0}
    for name in calls:
        method = getattr(broker, name)

        def counted(*a, _m=method, _n=name, **k):
            calls[_n] += 1
            return _m(*a, **k)

        setattr(broker, name, counted)
    return calls


@pytest.mark.parametrize("trade_quantity", [0.5, 0.0])
def test_no_extra_broker_calls(monkeypatch, trade_quantity):
    # Con un broker vero ogni chiamata è una richiesta di rete: come prima, un BUY legge la
    # posizione una volta e il conto una volta (chiave del rifiuto); il dimensionamento nessuna.
    cfg = replace(Settings(), data_source="mock", trade_quantity=trade_quantity, position_size_pct=50.0)
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=PaperBroker(initial_cash=10_000))
    calls = _count_calls(eng.broker)
    eng._buy_quantity(100.0)
    assert calls == {"get_account": 0, "get_position": 0}
    _always(eng, monkeypatch, signal=1)
    assert eng.run_cycle()["action"] == "BUY"
    assert calls == {"get_account": 1, "get_position": 1}
    _always(eng, monkeypatch, signal=0)
    assert eng.run_cycle()["action"] == "SELL"
    assert calls == {"get_account": 1, "get_position": 2}


def test_flat_signal_never_sells_and_long_signal_never_adds(monkeypatch):
    cfg = replace(Settings(), data_source="mock", trade_quantity=0.5)
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=PaperBroker(initial_cash=10_000))
    _always(eng, monkeypatch, signal=0)
    for _ in range(5):
        sig = eng.run_cycle()
        assert sig["order"] is None and sig["action"] == "HOLD" and sig["skipped"] is None
    assert eng.broker.rejected_count == 0 and eng.broker.orders == []
    _always(eng, monkeypatch, signal=1)
    assert eng.run_cycle()["action"] == "BUY"
    for _ in range(5):
        sig = eng.run_cycle()
        assert sig["order"] is None and sig["action"] == "HOLD"
    assert len(eng.broker.orders) == 1 and eng.broker.rejected_count == 0
    assert eng.broker.get_position(cfg.symbol) == 0.5


def test_blocked_orders_are_logged_as_warning(monkeypatch, caplog):
    cfg = replace(Settings(), data_source="mock")
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=PaperBroker(initial_cash=10_000),
                        risk=_Fixed(lambda target: RiskDecision(target, "fermo per prova")))
    _always(eng, monkeypatch)
    with caplog.at_level("INFO"):
        eng.run_cycle()
    hits = [r for r in caplog.records if r.getMessage().startswith("Ordini sospesi")]
    assert len(hits) == 1 and hits[0].levelname == "WARNING"
    assert hits[0].getMessage() == f"Ordini sospesi su {cfg.symbol}: fermo per prova"


class _Fixed:
    """RiskManager di prova: applica `change` al target e non guarda altro."""

    def __init__(self, change):
        self.change = change

    def review(self, target, context):
        return self.change(target)


def test_run_cycle_follows_the_target_of_the_risk_manager(monkeypatch):
    cfg = replace(Settings(), data_source="mock", trade_quantity=0.0, position_size_pct=100.0)

    def engine(change, cash=10_000.0):
        eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"),
                            broker=PaperBroker(initial_cash=cash, fee_bps=0), risk=_Fixed(change))
        _always(eng, monkeypatch, signal=1)
        return eng

    full = engine(lambda t: RiskDecision(t)).run_cycle()["order"]["quantity"]
    half = engine(lambda t: RiskDecision(replace(t, weight=t.weight / 2))).run_cycle()
    assert half["action"] == "BUY" and half["order"]["quantity"] == pytest.approx(full / 2, rel=1e-5)
    none = engine(lambda t: RiskDecision(None)).run_cycle()
    assert none["order"] is None and none["action"] == "HOLD" and none["orders_blocked"] is None
    # Peso 0 deciso dal rischio: da fermo nessun ordine, con una posizione aperta si esce.
    zero = engine(lambda t: RiskDecision(replace(t, weight=0.0)))
    assert zero.run_cycle()["order"] is None
    zero.broker.place_order(cfg.symbol, "BUY", 1.0, 100.0)
    out = zero.run_cycle()
    assert out["action"] == "SELL" and out["order"]["quantity"] == 1.0
    # E un target None con una posizione aperta la lascia com'è.
    keep = engine(lambda t: RiskDecision(None))
    keep.broker.place_order(cfg.symbol, "BUY", 1.0, 100.0)
    _always(keep, monkeypatch, signal=0)
    assert keep.run_cycle()["order"] is None and keep.broker.get_position(cfg.symbol) == 1.0


def test_status_orders_blocked_comes_from_the_risk_manager(monkeypatch):
    cfg = replace(Settings(), data_source="mock")
    blocked = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"),
                            risk=_Fixed(lambda t: RiskDecision(t, "fermo per prova")))
    sig = blocked.run_cycle()
    assert blocked.status()["data"]["orders_blocked"] == sig["orders_blocked"] == "fermo per prova"
    # Dati di ripiego con NoRisk: il segnale non è bloccato e lo stato non dice il contrario.
    loose = TradingEngine(replace(cfg, data_source="yahoo"), fetcher=MarketDataFetcher(source="mock"),
                          risk=NoRisk())
    _with_last_close(loose, monkeypatch)
    import utils.data_fetcher as df_mod

    monkeypatch.setattr(df_mod, "fetch_yahoo",
                        lambda *a, **k: (_ for _ in ()).throw(df_mod.DataFetchError("no")))
    loose.fetcher = MarketDataFetcher(source="yahoo")
    sig = loose.run_cycle()
    assert sig["data_source"] == "mock" and sig["orders_blocked"] is None
    assert loose.status()["data"]["fallback"] is True and loose.status()["data"]["orders_blocked"] is None
    # Con il DataGuard di sempre, invece, il ripiego blocca e lo stato lo dice.
    guard = TradingEngine(replace(cfg, data_source="yahoo"), fetcher=MarketDataFetcher(source="yahoo"))
    sig = guard.run_cycle()
    assert sig["orders_blocked"] and guard.status()["data"]["orders_blocked"] == sig["orders_blocked"]


def test_fixed_quantity_does_not_read_the_cash_of_a_broker_without_cash_attribute(monkeypatch):
    # Broker senza `.cash` (come uno vero): la cassa costa una get_account. Con la quantità fissa
    # il ciclo legge il conto una volta sola (chiave del rifiuto), il dimensionamento mai.
    from execution.broker import BaseBroker, Order

    class NoCash(BaseBroker):
        name = "senza-cassa"

        def __init__(self, initial_cash):
            self._cash, self._positions = initial_cash, {}

        def submit_order(self, symbol, side, quantity, price):
            sign = 1 if side == "BUY" else -1
            self._cash -= sign * quantity * price
            self._positions[symbol] = self._positions.get(symbol, 0.0) + sign * quantity
            return Order(symbol=symbol, side=side, quantity=quantity, price=price, reference_price=price)

        def get_position(self, symbol):
            return self._positions.get(symbol, 0.0)

        def get_account(self):
            return {"cash": round(self._cash, 2)}

    cfg = replace(Settings(), data_source="mock", trade_quantity=0.5, position_size_pct=50.0)
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=NoCash(initial_cash=10_000))
    calls = _count_calls(eng.broker)
    assert eng._buy_quantity(100.0) == 0.5
    assert calls == {"get_account": 0, "get_position": 0}
    _always(eng, monkeypatch, signal=1)
    assert eng.run_cycle()["order"]["quantity"] == 0.5
    assert calls == {"get_account": 1, "get_position": 1}
    # Con la percentuale invece la cassa serve: una lettura per dimensionare, una per la chiave.
    pct = TradingEngine(replace(cfg, trade_quantity=0.0), fetcher=MarketDataFetcher(source="mock"),
                        broker=NoCash(initial_cash=10_000))
    calls = _count_calls(pct.broker)
    assert pct._buy_quantity(100.0) > 0 and calls == {"get_account": 1, "get_position": 0}


def test_status_survives_a_risk_manager_that_cannot_review_without_a_price():
    class NeedsPrice:
        def review(self, target, context):
            if context.price is None:
                raise TypeError("serve il prezzo")
            return RiskDecision(target, None)

    cfg = replace(Settings(), data_source="mock")
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), risk=NeedsPrice())
    sig = eng.run_cycle()
    assert sig["orders_blocked"] is None
    data = eng.status()["data"]                              # non solleva
    assert data["orders_blocked"] == "controllo non disponibile: TypeError: serve il prezzo"


# ------------------------------------- Punto 12: solo candele chiuse, una valutazione per candela
class _FixedFetcher:
    """Restituisce sempre `self.data` (modificabile tra un ciclo e l'altro), come dati freschi."""

    last_source_used = "mock"

    def __init__(self, data, interval, clock=None):
        # Dati scaricati «adesso» per l'orologio `clock` (quello del motore); senza, ora sconosciuta (0).
        self.data, self.interval, self.clock = data, interval, clock

    @property
    def fetched_at(self) -> float:
        return (self.clock() - pd.Timestamp(0)).total_seconds() if self.clock else 0.0

    def pin(self, *a):
        pass

    def get_ohlcv_with_info(self, symbol, period, interval):
        df = self.data.copy()
        return df, DataInfo(symbol=symbol, interval=interval, requested_source="mock", source="mock",
                            rows=len(df), last_bar=df.index[-1].isoformat(), fetched_at=self.fetched_at)


def _clocked(interval="1h", symbol="BTC-USD", after=pd.Timedelta(minutes=30), data=None, **cfg_changes):
    """Motore con dati fissi e orologio finto: `after` dopo l'inizio dell'ultima candela."""
    cfg = replace(Settings(), data_source="mock", symbol=symbol, data_interval=interval,
                  data_period="60d" if interval == "1h" else "1y", **cfg_changes)
    if data is None:
        data = generate_mock_ohlcv(symbol, cfg.data_period, interval)
    clock = {"now": data.index[-1] + after}
    fetcher = _FixedFetcher(data, interval, clock=lambda: clock["now"])
    eng = TradingEngine(cfg, fetcher=fetcher, broker=PaperBroker(initial_cash=10_000, fee_bps=0),
                        clock=lambda: clock["now"])
    calls = {"n": 0}
    original = eng.strategy.generate_signals

    def counted(d):
        calls["n"] += 1
        return original(d)

    eng.strategy.generate_signals = counted
    return eng, fetcher, clock, calls


def test_two_cycles_in_the_same_candle_evaluate_once_but_still_mark_the_price():
    eng, fetcher, clock, calls = _clocked()
    first = eng.run_cycle()
    assert calls["n"] == 1 and first["signal_reused"] is False
    assert first["timestamp"] == fetcher.data.index[-2].isoformat()     # candela in formazione scartata
    # Stessa candela chiusa, la candela in formazione si muove: prezzo nuovo, segnale riusato.
    fetcher.data = fetcher.data.copy()
    fetcher.data.iloc[-1, fetcher.data.columns.get_loc("close")] *= 1.01
    clock["now"] += pd.Timedelta(minutes=10)
    second = eng.run_cycle()
    assert calls["n"] == 1 and second["signal_reused"] is True and eng.cycles == 2
    assert second["signal_key"] == first["signal_key"]
    for k in ("timestamp", "signal", "signal_bar_close", "crossover", "sma_short", "sma_long"):
        assert second[k] == first[k]
    new_price = float(fetcher.data["close"].iloc[-1])
    assert second["close"] == round(new_price, 4) != first["close"]
    assert eng.broker.last_prices[eng.symbol] == new_price                  # mark_price resta
    # Candela nuova (la precedente si è chiusa): si ricalcola.
    clock["now"] += pd.Timedelta(hours=1)
    third = eng.run_cycle()
    assert calls["n"] == 2 and third["signal_reused"] is False
    assert third["timestamp"] == fetcher.data.index[-1].isoformat()


@pytest.mark.parametrize("symbol", ["SPY", "BTC-USD"])
def test_daily_candle_still_open_is_discarded_and_used_once_closed(symbol):
    eng, fetcher, clock, calls = _clocked(interval="1d", symbol=symbol, after=pd.Timedelta(hours=15))
    assert eng.run_cycle()["timestamp"] == fetcher.data.index[-2].isoformat()   # seduta in corso
    clock["now"] = fetcher.data.index[-1] + pd.Timedelta(days=1, minutes=1)
    sig = eng.run_cycle()
    assert sig["timestamp"] == fetcher.data.index[-1].isoformat() and calls["n"] == 2
    assert sig["signal_bar_close"] == round(float(fetcher.data["close"].iloc[-1]), 4)


def test_intraday_candle_already_closed_is_used():
    # Prima si scartava sempre l'ultima candela intraday; ora solo se è ancora in formazione
    # (chiusa = inizio + durata + un minuto di margine già passati).
    eng, fetcher, _, _ = _clocked(after=pd.Timedelta(hours=1, minutes=1))
    assert eng.run_cycle()["timestamp"] == fetcher.data.index[-1].isoformat()
    eng, fetcher, _, _ = _clocked(after=pd.Timedelta(hours=1, seconds=30))      # dentro il margine
    assert eng.run_cycle()["timestamp"] == fetcher.data.index[-2].isoformat()


def test_open_candle_is_dropped_and_too_few_closed_candles_block_the_orders(caplog):
    # Mai la candela in formazione: se le chiuse non bastano niente segnale né ordini. Il minimo è
    # quello della strategia, warmup_bars() + 1 (per l'incrocio di medie long_window), lo stesso con
    # cui il backtest valuta la prima barra.
    cfg = Settings()
    need = cfg.long_window
    data = generate_mock_ohlcv("BTC-USD", "60d", "1h").iloc[-need:]
    eng, fetcher, _, calls = _clocked(data=data)
    assert eng.bars_needed == eng.strategy.warmup_bars() + 1 == need
    eng.broker.place_order(cfg.symbol, "BUY", 0.01, float(data["close"].iloc[-1]))   # posizione aperta
    sig = eng.run_cycle()
    reason = f"dati insufficienti: {need - 1} candele chiuse, ne servono {need}: nessun ordine"
    assert sig["orders_blocked"] == reason and sig["signal"] is None and calls["n"] == 0
    assert sig["order"] is None and sig["action"] == "HOLD" and sig["signal_key"] is None
    assert sig["timestamp"] == data.index[-2].isoformat()              # ultima candela chiusa
    assert eng.broker.get_position(cfg.symbol) == 0.01                 # nessuna vendita alla cieca
    assert eng.status()["data"]["orders_blocked"] == reason            # anche in /api/status
    # Con una candela chiusa in più (esattamente need) si valuta di nuovo.
    fetcher.data = generate_mock_ohlcv("BTC-USD", "60d", "1h").iloc[-(need + 1):]
    sig = eng.run_cycle()
    assert sig["orders_blocked"] is None and sig["signal"] in (0, 1) and calls["n"] == 1
    assert eng.status()["data"]["orders_blocked"] is None


def test_bars_needed_follows_the_strategy_warmup():
    eng, _, _, _ = _clocked()
    assert eng.bars_needed == eng.strategy.warmup_bars() + 1 == eng.strategy.params.long_window


@pytest.mark.parametrize("closed_bars", [74, 75])
def test_strategy_that_needs_more_than_its_warmup_waits_like_the_event_backtest(closed_bars):
    # RSI/MACD: riscaldamento 74 e generate_signals accetta 75 barre (signal_min_bars del backtest a
    # eventi = warmup_bars() + 1, il contratto delle strategie). Il bot chiede lo stesso minimo: con 74
    # candele chiuse «dati insufficienti», non un errore; con 75 si valuta.
    from backtest.event_driven import signal_min_bars
    from strategy.rsi_macd import RsiMacdFuzzy

    strat = RsiMacdFuzzy()
    full = generate_mock_ohlcv("BTC-USD", "60d", "1h")
    assert strat.warmup_bars() == 74 and signal_min_bars(strat, full, guess=75) == 75
    data = full.iloc[-(closed_bars + 1):]                     # l'ultima è in formazione
    cfg = replace(Settings(), data_source="mock", symbol="BTC-USD", data_interval="1h", data_period="60d")
    clock = {"now": data.index[-1] + pd.Timedelta(minutes=30)}
    eng = TradingEngine(cfg, strategy=strat, fetcher=_FixedFetcher(data, "1h", clock=lambda: clock["now"]),
                        broker=PaperBroker(initial_cash=10_000, fee_bps=0), clock=lambda: clock["now"])
    assert eng.bars_needed == 75                              # prima di vedere dati: warmup_bars() + 1
    sig = eng.run_cycle()
    if closed_bars == 74:
        assert sig["orders_blocked"] == "dati insufficienti: 74 candele chiuse, ne servono 75: nessun ordine"
        assert sig["signal"] is None and eng.bars_needed == 75
    else:
        # Bastano: si valuta senza misurare nulla (nessun costo in più con dati abbondanti).
        assert sig["orders_blocked"] is None and sig["signal"] in (0, 1) and eng.bars_needed == 75


def test_other_strategy_errors_are_not_called_insufficient_data():
    # Un ValueError che non dipende dal numero di barre (qui: sempre) resta un errore del ciclo.
    eng, _, _, _ = _clocked()

    def broken(data):
        raise ValueError("colonna mancante")

    eng.strategy.generate_signals = broken
    with pytest.raises(ValueError, match="colonna mancante"):
        eng.run_cycle()
    assert eng.bars_needed == eng.strategy.params.long_window


def test_busy_cycle_raises_cycle_busy():
    from core.engine import CycleBusy

    eng, _, _, _ = _clocked()
    eng._cycle_lock.acquire()
    try:
        with pytest.raises(CycleBusy, match="già in esecuzione"):
            eng.run_cycle()
    finally:
        eng._cycle_lock.release()
    assert issubclass(CycleBusy, RuntimeError) and not issubclass(NotImplementedError, CycleBusy)


def test_correction_of_a_closed_close_forces_a_new_evaluation():
    # Yahoo corregge il close dell'ultima candela chiusa (bar_close) o di una delle precedenti
    # che la strategia usa (impronta delle ultime long_window + 1): si ricalcola.
    eng, fetcher, _, calls = _clocked()
    eng.run_cycle()
    window = eng.strategy.params.long_window + 1          # chiuse da -2 (l'ultima è in formazione)
    for pos in (-2, -5, -(window + 1), -(window + 2)):
        fetcher.data = fetcher.data.copy()
        fetcher.data.iloc[pos, fetcher.data.columns.get_loc("close")] *= 1.001
        before = calls["n"]
        sig = eng.run_cycle()
        changed = pos >= -(window + 1)
        assert sig["signal_reused"] is (not changed) and calls["n"] == before + changed
        if pos == -2:
            assert sig["signal_key"]["bar_close"] == float(fetcher.data["close"].iloc[-2])


def test_changed_parameters_or_evaluation_function_force_a_new_evaluation(monkeypatch):
    eng, _, _, calls = _clocked()
    eng.run_cycle()
    eng.run_cycle()
    assert calls["n"] == 1
    eng.strategy.params = replace(eng.strategy.params, short_window=eng.strategy.params.short_window + 1)
    assert eng.run_cycle()["signal_reused"] is False and calls["n"] == 2
    eng.run_cycle()
    assert calls["n"] == 2
    _always(eng, monkeypatch, signal=1)                     # funzione di valutazione diversa
    assert eng.run_cycle()["signal"] == 1


def test_blocked_order_restarts_in_the_same_candle():
    eng, _, _, calls = _clocked(trade_quantity=0.5)
    gate = {"reason": "fermo per prova"}
    eng.risk = _Fixed(lambda target: RiskDecision(target, gate["reason"]))
    eng.strategy.latest_signal = lambda d: {**type(eng.strategy).latest_signal(eng.strategy, d), "signal": 1}
    first = eng.run_cycle()
    assert first["order"] is None and first["orders_blocked"] == "fermo per prova"
    gate["reason"] = None                                    # dati tornati buoni, stessa candela
    second = eng.run_cycle()
    assert second["signal_reused"] is True and calls["n"] == 1
    assert second["action"] == "BUY" and second["order"]["quantity"] == 0.5


def test_signal_key_survives_a_restart_through_last_signal():
    # Senza VM ogni ciclo è un processo nuovo: la chiave torna da status.json (last_signal).
    eng, fetcher, clock, calls = _clocked()
    first = json.loads(json.dumps(eng.run_cycle()))
    again, _, _, calls2 = _clocked(data=fetcher.data)
    again.last_signal = first
    sig = again.run_cycle()
    assert calls2["n"] == 0 and sig["signal_reused"] is True
    for k in ("timestamp", "signal", "signal_bar_close", "crossover", "sma_short", "sma_long", "signal_key"):
        assert sig[k] == first[k]
    # Chiave diversa (altra candela) o last_signal di una versione precedente: si ricalcola.
    for stale in ({**first, "signal_key": {**first["signal_key"], "bar": "2020-01-01T00:00:00"}},
                  # codice della strategia o regole del motore cambiati con un deploy
                  {**first, "signal_key": {**first["signal_key"], "code": "altra versione"}},
                  {**first, "signal_key": {**first["signal_key"], "version": 0}},
                  {k: v for k, v in first.items() if k != "signal_key"},
                  {**first, "signal": "1"}):
        other, _, _, calls3 = _clocked(data=fetcher.data)
        other.last_signal = stale
        assert other.run_cycle()["signal_reused"] is False and calls3["n"] == 1


def test_engine_clock_defaults_to_utc_now_of_the_data_module(monkeypatch):
    import utils.data_fetcher as df_mod

    eng, fetcher, _, _ = _clocked()
    eng.clock = TradingEngine(replace(Settings(), data_source="mock"),
                              fetcher=MarketDataFetcher(source="mock")).clock
    fetcher.clock = eng.clock                                        # dati scaricati adesso
    monkeypatch.setattr(df_mod, "utc_now", lambda: fetcher.data.index[-1] + pd.Timedelta(hours=2))
    assert eng.run_cycle()["timestamp"] == fetcher.data.index[-1].isoformat()


def test_signal_key_names_the_strategy_code_and_engine_rules():
    eng, _, _, _ = _clocked()
    key = eng.run_cycle()["signal_key"]
    from core.engine import SIGNAL_KEY_VERSION

    assert key["version"] == SIGNAL_KEY_VERSION
    assert key["code"].startswith("strategy.quant_model.MovingAverageCrossover:") and len(key["closes"]) == 16


def test_data_downloaded_before_the_close_keep_the_candle_open(monkeypatch):
    # Sulla VM la cache del fetcher può dare alle 11:00:20 i dati scaricati alle 10:59:50: la
    # candela delle 10 non è chiusa per quei dati (il suo close non è definitivo).
    import utils.data_fetcher as df_mod

    now = {"t": pd.Timestamp("2026-11-30 10:59:50")}
    monkeypatch.setattr(df_mod, "utc_now", lambda: now["t"])
    cfg = replace(Settings(), data_source="mock", symbol="BTC-USD", data_interval="1h", data_period="60d")
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock", cache_ttl_seconds=300),
                        broker=PaperBroker(initial_cash=10_000))
    first = eng.run_cycle()
    assert first["timestamp"] == "2026-11-30T09:00:00"
    assert eng.last_data_info.fetched_at == (now["t"] - pd.Timestamp(0)).total_seconds()   # stesso orologio
    now["t"] = pd.Timestamp("2026-11-30 11:00:20")                     # dati ancora in cache
    second = eng.run_cycle()
    assert second["timestamp"] == "2026-11-30T09:00:00" and second["signal_reused"] is True
    # Dati scaricati adesso: c'è già la candela delle 11, quindi quella delle 10 è finita.
    eng.fetcher.clear_cache()
    third = eng.run_cycle()
    assert third["timestamp"] == "2026-11-30T10:00:00" and third["signal_reused"] is False


def _yahoo_like(index, start=100.0):
    n = len(index)
    close = start * (1 + 0.01 * np.sin(np.arange(n) / 3.0))
    raw = pd.DataFrame({"Open": close, "High": close * 1.01, "Low": close * 0.99, "Close": close,
                        "Volume": np.full(n, 1e6)}, index=index)
    return normalize_ohlcv(raw)


def test_yahoo_daily_index_without_timezone_closes_at_midnight_utc():
    # yf.download con 1d usa ignore_tz=True: data locale della borsa alle 00:00 senza fuso,
    # letta come 00:00 UTC. La seduta di SPY del 1/12 conta come chiusa dalle 00:00 UTC del 2/12
    # (più un minuto), cioè 3-4 ore dopo le 16:00 di New York.
    days = pd.bdate_range(end="2026-12-01", periods=80)
    data = _yahoo_like(pd.DatetimeIndex(days.date))
    assert data.index[-1] == pd.Timestamp("2026-12-01 00:00")
    eng, fetcher, clock, _ = _clocked(interval="1d", symbol="SPY", data=data, short_window=5, long_window=20)
    clock["now"] = pd.Timestamp("2026-12-01 23:59")                    # 18:59 a New York: dopo la chiusura
    assert eng.run_cycle()["timestamp"] == "2026-11-30T00:00:00"
    clock["now"] = pd.Timestamp("2026-12-02 00:01")
    assert eng.run_cycle()["timestamp"] == "2026-12-01T00:00:00"


def test_yahoo_hourly_index_with_new_york_timezone_and_last_half_hour_candle():
    # 1h con fuso di New York: candele 9:30 … 15:30, l'ultima dura solo fino alle 16:00 ma il bot
    # la considera di un'ora (prudente: si usa dalle 16:31 di New York, 21:31 UTC d'inverno).
    days = pd.bdate_range(end="2026-12-01", periods=6)
    idx = pd.DatetimeIndex([pd.Timestamp(f"{d.date()} {h}:30", tz="America/New_York")
                            for d in days for h in range(9, 16)])
    data = _yahoo_like(idx)
    assert data.index[-1] == pd.Timestamp("2026-12-01 20:30")          # 15:30 di New York in UTC
    eng, _, clock, _ = _clocked(data=data, short_window=5, long_window=20)
    clock["now"] = pd.Timestamp("2026-12-01 21:10")                    # 16:10 a New York
    assert eng.run_cycle()["timestamp"] == "2026-12-01T19:30:00"
    clock["now"] = pd.Timestamp("2026-12-01 21:31")
    assert eng.run_cycle()["timestamp"] == "2026-12-01T20:30:00"


def test_five_day_candles_last_seven_calendar_days_for_the_bot():
    # Una candela 5d di Yahoo copre 5 giorni di borsa, cioè fino a 7 di calendario: regola prudente.
    from core.engine import candle_duration

    assert candle_duration("5d") == pd.Timedelta(days=7) and candle_duration("1h") == pd.Timedelta(hours=1)
    idx = pd.date_range(end="2026-11-30", periods=60, freq="7D")
    eng, _, clock, _ = _clocked(interval="5d", data=_yahoo_like(idx), short_window=5, long_window=20)
    clock["now"] = idx[-1] + pd.Timedelta(days=6)                      # 5 giorni passati: ancora aperta
    assert eng.run_cycle()["timestamp"] == idx[-2].isoformat()
    clock["now"] = idx[-1] + pd.Timedelta(days=7, minutes=2)
    assert eng.run_cycle()["timestamp"] == idx[-1].isoformat()


def test_one_clock_for_closed_candles_data_guard_and_status():
    # Orologio con fuso: si normalizza. DataGuard e /api/status usano lo stesso orologio del motore.
    eng, fetcher, clock, _ = _clocked()
    last = fetcher.data.index[-1]
    utc = (last + pd.Timedelta(minutes=30)).tz_localize("UTC")
    eng.clock = lambda: utc.tz_convert("Europe/Rome")
    assert eng.run_cycle()["timestamp"] == fetcher.data.index[-2].isoformat()
    eng.clock = lambda: (last + pd.Timedelta(days=3)).tz_localize("UTC")       # tre giorni dopo
    sig = eng.run_cycle()
    assert sig["orders_blocked"].startswith("dati vecchi")
    data = eng.status()["data"]
    assert data["orders_blocked"].startswith("dati vecchi") and data["age_seconds"] == 3 * 86400


@pytest.mark.parametrize("damage, message", [
    (lambda df: df.iloc[::-1], "non crescente"),
    (lambda df: pd.concat([df, df.iloc[[-1]]]), "duplicat"),
])
def test_engine_rejects_a_bad_data_index(damage, message):
    eng, fetcher, _, _ = _clocked()
    fetcher.data = damage(fetcher.data)
    with pytest.raises(ValueError, match=message):
        eng.run_cycle()
    assert "Indice dei dati non valido" in eng.last_error


def test_engine_normalizes_a_data_index_with_timezone():
    eng, fetcher, _, _ = _clocked()
    plain = eng.run_cycle()
    eng2, fetcher2, _, _ = _clocked(data=fetcher.data)
    fetcher2.data = fetcher.data.tz_localize("UTC").tz_convert("America/New_York")
    sig = eng2.run_cycle()
    assert sig["timestamp"] == plain["timestamp"] and sig["signal"] == plain["signal"]


def test_reused_signal_message_is_debug(caplog):
    eng, _, _, _ = _clocked()
    with caplog.at_level("DEBUG"):
        eng.run_cycle()
        eng.run_cycle()
    hits = [r for r in caplog.records if "riusato" in r.getMessage()]
    assert len(hits) == 1 and hits[0].levelname == "DEBUG"


class _OwnCacheFetcher(_FixedFetcher):
    """Fetcher con una cache sua che non dice quando ha scaricato i dati (fetched_at = 0)."""

    def __init__(self, data, interval):
        super().__init__(data, interval, clock=None)


def test_unknown_download_time_keeps_the_last_candle_open():
    # Regola prudente: senza l'ora del download l'ultima candela non è mai chiusa, nemmeno se per
    # l'orologio lo sarebbe (i dati potrebbero essere vecchi di una cache): al massimo una candela
    # di ritardo. Quando arriva una candela più nuova, la precedente si usa.
    full = generate_mock_ohlcv("BTC-USD", "60d", "1h")
    eng, _, clock, calls = _clocked(data=full.iloc[:-1], after=pd.Timedelta(hours=3))
    eng.fetcher = _OwnCacheFetcher(full.iloc[:-1], "1h")
    first = eng.run_cycle()
    assert first["timestamp"] == full.index[-3].isoformat() and calls["n"] == 1
    eng.fetcher.data = full                                       # la cache si aggiorna
    second = eng.run_cycle()
    assert second["timestamp"] == full.index[-2].isoformat() and calls["n"] == 2


# ------------------------------------------------- Giro 4: residui del motore
def test_data_readiness_is_the_rule_of_the_cycle():
    eng, fetcher, _, _ = _clocked()
    data, info = fetcher.get_ohlcv_with_info("BTC-USD", "60d", "1h")
    closed, short = eng.data_readiness(data, info)
    assert short is None and closed.index[-1] == data.index[-2]          # candela in formazione esclusa
    sig = eng.run_cycle()
    assert sig["timestamp"] == closed.index[-1].isoformat()
    few = data.iloc[-eng.bars_needed:]
    closed, short = eng.data_readiness(few, info)
    assert len(closed) == eng.bars_needed - 1
    assert short == f"dati insufficienti: {len(closed)} candele chiuse, ne servono {eng.bars_needed}: nessun ordine"
    closed, short = eng.data_readiness(data.iloc[0:0], info)
    assert len(closed) == 0 and short.startswith("dati insufficienti: 0 candele chiuse")
    with pytest.raises(ValueError, match="duplicate"):
        eng.data_readiness(pd.concat([data, data.iloc[-1:]]), info)


def test_insufficient_data_error_on_all_data_is_not_a_cycle_error():
    # La strategia dice «troppe poche barre» anche con tutti i dati scaricati (InsufficientDataError):
    # è «dati insufficienti» con il suo minimo, nessun ordine e nessun errore del ciclo (contratto I1).
    from strategy.quant_model import InsufficientDataError

    eng, fetcher, _, _ = _clocked()
    eng.broker.place_order("BTC-USD", "BUY", 0.01, float(fetcher.data["close"].iloc[-1]))

    def needs_more(data):
        raise InsufficientDataError(f"Dati insufficienti: servono almeno 5000 barre, ricevute {len(data)}.")

    eng.strategy.generate_signals = needs_more
    sig = eng.run_cycle()
    closed = len(fetcher.data) - 1
    assert sig["orders_blocked"] == f"dati insufficienti: {closed} candele chiuse, ne servono 5000: nessun ordine"
    assert sig["signal"] is None and sig["order"] is None and eng.last_error is None
    assert eng.broker.get_position("BTC-USD") == 0.01                     # nessuna vendita alla cieca
    assert eng.status()["data"]["orders_blocked"] == sig["orders_blocked"]
    # Il minimo dichiarato si ricorda: bars_needed e data_readiness (quindi /api/data-health) lo usano.
    assert eng.bars_needed == 5000
    data, info = fetcher.get_ohlcv_with_info("BTC-USD", "60d", "1h")
    assert eng.data_readiness(data, info)[1] == sig["orders_blocked"]


def test_status_works_for_a_strategy_without_moving_average_windows():
    from strategy.rsi_macd import RsiMacdFuzzy

    cfg = replace(Settings(), data_source="mock", symbol="BTC-USD", data_interval="1h", data_period="60d")
    eng = TradingEngine(cfg, strategy=RsiMacdFuzzy(), fetcher=MarketDataFetcher(source="mock"))
    eng.run_cycle()
    status = eng.status()
    assert status["params"]["short_window"] is None and status["params"]["long_window"] is None
    assert status["strategy_params"]["fee_bps"] == eng.strategy.params.fee_bps
    json.dumps(status)
    ma = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock")).status()
    assert ma["params"]["short_window"] == cfg.short_window and ma["strategy_params"]["long_window"] == cfg.long_window


def test_executor_writes_only_the_bot_stop_reason_on_the_order():
    # I7 e I23: lo stop delle protezioni e le uscite della strategia (stop_loss, take_profit, trailing_stop:
    # bot e backtest a eventi) restano sull'ordine eseguito; gli ordini del segnale no.
    from core.pipeline import RISK_STOP_REASON

    for reason, expected in ((RISK_STOP_REASON, RISK_STOP_REASON), ("stop_loss", "stop_loss"),
                             ("take_profit", "take_profit"), ("trailing_stop", "trailing_stop"),
                             ("signal", None)):
        broker = PaperBroker(initial_cash=1_000, fee_bps=0)
        broker.place_order("X", "BUY", 1.0, 100.0)
        order = Executor(broker).execute(OrderIntent("X", "SELL", 1.0, 100.0, reason))
        assert order.status == STATUS_FILLED and order.reason == expected, reason
