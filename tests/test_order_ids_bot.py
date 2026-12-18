"""Voce 99: client_id e simboli incerti nel motore, nell'API, nello stato salvato e nella staffetta."""
from __future__ import annotations

import json
import logging
import threading

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import main
from core.engine import TradingEngine
from execution.broker import Order, PaperBroker
from tests.test_bot_exits import Bot, _candles, _params

AUTH = {"X-API-Key": "test-key"}
UP = [(100, 101, 99, 100, 1)] * 6          # segnale 1 su ogni candela giornaliera
CID0 = "20240101-0000-X-buy-fixed_signal"


class OpenPaper(PaperBroker):
    """Broker che accetta l'ordine ma non lo esegue (posizione e cassa fisse): serve a provare find_order."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.sent: list[Order] = []

    def place_order(self, symbol, side, quantity, price, *, timestamp=None, client_id=None):
        order = Order(symbol, side, quantity, price, status="new", client_id=client_id)
        self.sent.append(order)
        return order

    def find_order(self, client_id):
        return next((o for o in self.sent if o.client_id == client_id), None)


def _bot(rows=UP, broker=None, **kw):
    return Bot(_candles(rows), _params(), broker=broker, **kw)


# ------------------------------------------------------------------ 15-16
def test_bot_client_id_is_the_closed_signal_candle_not_the_cycle_time():
    bot = _bot()
    signal = bot.cycle(0, late=pd.Timedelta(days=1, minutes=3))        # ciclo 3 minuti dopo la chiusura
    assert signal["order"]["client_id"] == CID0
    signal = bot.cycle(3)
    assert signal["timestamp"].startswith("2024-01-04")


def test_same_signal_twice_in_the_same_candle_sends_one_order(caplog):
    broker = OpenPaper(initial_cash=10_000, fee_bps=0)
    bot = _bot(broker=broker)
    bot.cycle(0)
    with caplog.at_level(logging.INFO):
        second = bot.cycle(0)
    assert len(broker.sent) == 1
    assert second["skipped"] == f"ordine già inviato: {CID0}" and second["order"] is None


# ------------------------------------------------------------------ 17
def test_two_engines_on_the_same_state_send_one_order():
    broker = OpenPaper(initial_cash=10_000, fee_bps=0)
    a, b = _bot(broker=broker), _bot(broker=broker)
    a.cycle(0)
    second = b.cycle(0)
    assert len(broker.sent) == 1 and second["skipped"] == f"ordine già inviato: {CID0}"


def test_two_engines_in_two_threads_on_one_paper_broker_send_one_order():
    broker = PaperBroker(initial_cash=10_000, fee_bps=0)
    bots = [_bot(broker=broker), _bot(broker=broker)]
    barrier = threading.Barrier(2)
    out = []

    def go(bot):
        barrier.wait()
        out.append(bot.cycle(0))

    threads = [threading.Thread(target=go, args=(b,)) for b in bots]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(broker.orders) == 1
    assert sorted(bool(s["order"]) for s in out) == [False, True]


# ------------------------------------------------------------------ 18-19
def test_unknown_with_the_order_present_updates_the_position():
    broker = PaperBroker(initial_cash=10_000, fee_bps=0)
    broker.simulate_unknown_next(executed=True)
    bot = _bot(broker=broker)
    signal = bot.cycle(0)
    assert len(broker.orders) == 1 and broker.get_position("X") > 0
    assert signal["action"] == "BUY" and signal["order"]["client_id"] == CID0
    assert bot.engine.executor.uncertain_symbols == {}
    # con gli stop della strategia accesi il trade risulta aperto
    broker2 = PaperBroker(initial_cash=10_000, fee_bps=0)
    broker2.simulate_unknown_next(executed=True)
    bot2 = Bot(_candles(UP), _params(stop_loss_pct=5.0), broker=broker2)
    bot2.cycle(0)
    assert bot2.engine.exits.trade is not None


@pytest.fixture
def blocked_bot(monkeypatch, caplog):
    broker = PaperBroker(initial_cash=10_000, fee_bps=0)
    broker.simulate_unknown_next(executed=False)
    bot = _bot(broker=broker)
    monkeypatch.setattr(main, "engine", bot.engine)
    with caplog.at_level(logging.INFO):
        bot.first = bot.cycle(0)
    return bot


def test_unknown_without_the_order_blocks_and_warns(blocked_bot, caplog):
    bot = blocked_bot
    assert bot.broker.orders == [] and bot.first["order"] is None and bot.first["skipped"]
    assert any(r.levelno == logging.ERROR and CID0 in r.getMessage() for r in caplog.get_records("setup"))
    with TestClient(main.app) as client:
        status = client.get("/api/status").json()
    [entry] = status["uncertain_symbols"]
    assert entry["symbol"] == "X" and entry["client_id"] == CID0 and entry["side"] == "BUY" and entry["since"]
    later = bot.cycle(1)
    assert later["order"] is None and "bloccati" in later["skipped"] and later["orders_blocked"] is None
    assert bot.broker.orders == []
    # anche la vendita è bloccata
    bot.broker.positions["X"], bot.broker.cash = 1.0, 9_900.0
    bot.broker.orders.append(Order("X", "BUY", 1.0, 100.0, client_id="x"))
    bot.broker.last_prices["X"] = 100.0
    bot.data["sig"] = 0
    sold = bot.cycle(2)
    assert sold["order"] is None and "bloccati" in sold["skipped"]


# ------------------------------------------------------------------ 29-30
def test_status_has_the_new_fields_with_safe_defaults():
    bot = _bot()
    assert bot.engine.controls_status()["uncertain_symbols"] == []
    assert "uncertain_symbols" not in bot.engine.status()          # engine.status() non cambia
    with TestClient(main.app) as client:
        status = client.get("/api/status").json()
    assert status["uncertain_symbols"] == []


def test_event_backtest_and_static_site_orders_have_no_client_id():
    from web import static_api

    q = {"symbol": "SPY", "short_window": "10", "long_window": "30", "period": "2y", "engine": "events"}
    with TestClient(main.app) as client:
        api = client.get("/api/backtest", params=q).json()
    mine = static_api.backtest(q, None)
    assert mine == api and api["trades"]
    assert "client_id" not in json.dumps(api) and "client_id" not in json.dumps(mine)
