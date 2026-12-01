"""Stati dell'ordine e `place_order`: i rifiuti sono ordini `rejected`, non eccezioni (punto 9 del Piano)."""

import json
import math
import os
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from execution.broker import (
    ORDER_STATUSES,
    ORDER_TRANSITIONS,
    STATUS_CANCELED,
    STATUS_FILLED,
    STATUS_NEW,
    STATUS_OPEN,
    STATUS_PARTIALLY_FILLED,
    STATUS_PENDING_CANCEL,
    STATUS_REJECTED,
    TERMINAL_STATUSES,
    BaseBroker,
    Order,
    OrderRejected,
    PaperBroker,
)
from execution.reconcile import reconcile_broker

# Chiavi dello stato su disco e di ogni ordine prima di questo cambio: non se ne aggiungono.
STATE_KEYS = {"version", "initial_cash", "fee_bps", "slippage_bps", "cash", "positions", "last_prices",
              "orders", "rejected_orders", "rejected_count"}
ORDER_KEYS = {"symbol", "side", "quantity", "price", "id", "status", "timestamp", "reason",
              "reference_price", "fee_bps"}
# Copie dello stato vero del bot (branch `bot-state`), lette e mai scritte: percorsi separati da
# os.pathsep in QTS_REAL_BOT_STATE, per esempio QTS_REAL_BOT_STATE=/tmp/botstate/broker.json.
REAL_BOT_STATES = [Path(p) for p in os.environ.get("QTS_REAL_BOT_STATE", "").split(os.pathsep) if p]


# ------------------------------------------------------------ place_order
def test_insufficient_cash_returns_rejected_order_without_exception():
    b = PaperBroker(initial_cash=100, fee_bps=0)
    order = b.place_order("X", "BUY", 10, 50)                 # nessuna eccezione
    assert order.status == STATUS_REJECTED and "Liquidità insufficiente" in order.reason
    assert (order.symbol, order.side, order.quantity, order.reference_price) == ("X", "BUY", 10, 50)
    assert b.orders == [] and list(b.rejected_orders) == [order] and b.rejected_count == 1
    assert b.get_account()["order_counts"] == {"filled": 0, "rejected": 1}
    ok = b.place_order("X", "BUY", 1, 50)
    assert ok.status == STATUS_FILLED and ok.reason is None and b.orders == [ok]


def test_sell_without_position_is_rejected_with_reason():
    b = PaperBroker(initial_cash=100, fee_bps=0)
    order = b.place_order("X", "SELL", 1, 50)
    assert order.status == STATUS_REJECTED and order.reason == "Nessuna posizione da vendere su X"
    assert b.rejected_count == 1 and list(b.rejected_orders) == [order] and b.orders == []
    assert b.cash == 100 and b.get_position("X") == 0
    # Con una posizione la vendita resta long-only: non vende più di quanto ha.
    b.place_order("X", "BUY", 1, 50)
    sold = b.place_order("X", "SELL", 5, 60)
    assert sold.status == STATUS_FILLED and sold.quantity == 1 and b.get_position("X") == 0


@pytest.mark.parametrize("quantity,price", [
    (0, 50), (-1, 50), (1, 0), (1, -50), (float("nan"), 50), (1, float("nan")),
    (float("inf"), 50), (1, float("inf")), (1, -float("inf")), (10**400, 50),
])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_non_positive_quantity_or_price_is_rejected(side, quantity, price):
    b = PaperBroker(initial_cash=1_000, fee_bps=5, slippage_bps=3)
    b.place_order("X", "BUY", 2, 50)
    before = (b.cash, dict(b.positions), len(b.orders))
    order = b.place_order("X", side, quantity, price)
    assert order.status == STATUS_REJECTED and order.reason and order.side == side
    assert ("quantità" in order.reason) or ("prezzo" in order.reason)
    assert (b.cash, dict(b.positions), len(b.orders)) == before
    # Contato ma non tenuto tra gli ultimi rifiutati: lo stato v1 su disco vuole numeri finiti > 0.
    assert b.rejected_count == 1 and not b.rejected_orders
    assert math.isfinite(order.quantity) and math.isfinite(order.price)
    # Lo stato resta un JSON valido per il browser (niente NaN o Infinity) e si ricarica.
    text = json.dumps(b.to_state(), allow_nan=False)
    again = PaperBroker.from_state(json.loads(text))
    assert again.rejected_count == 1 and again.get_account() == b.get_account()


def test_unknown_side_is_a_programming_error():
    b = PaperBroker(initial_cash=100, fee_bps=0)
    with pytest.raises(ValueError, match="Side non valido"):
        b.place_order("X", "HOLD", 1, 50)
    assert b.rejected_count == 0 and not b.rejected_orders
    assert b.place_order("X", "buy", 1, 50).side == "BUY"     # minuscolo accettato, come submit_order


def test_submit_order_still_raises_order_rejected():
    b = PaperBroker(initial_cash=100, fee_bps=0)
    with pytest.raises(OrderRejected) as info:
        b.submit_order("X", "BUY", 10, 50)
    assert isinstance(info.value, ValueError)
    assert info.value.order.status == STATUS_REJECTED and info.value.order is b.rejected_orders[-1]
    assert "Liquidità insufficiente" in str(info.value)
    with pytest.raises(ValueError, match="Nessuna posizione da vendere su X"):
        b.submit_order("X", "SELL", 1, 50)
    # Le verifiche di sempre restano eccezioni semplici, senza ordine registrato.
    count = b.rejected_count
    for args in (("X", "HOLD", 1, 50), ("X", "BUY", 0, 50), ("X", "BUY", 1, -1)):
        with pytest.raises(ValueError) as exc:
            b.submit_order(*args)
        assert not isinstance(exc.value, OrderRejected)
    assert b.rejected_count == count
    assert b.submit_order("X", "BUY", 1, 50).status == STATUS_FILLED


# ------------------------------------------------------------ Transizioni
def test_illegal_transitions_raise():
    order = Order(symbol="X", side="BUY", quantity=1, price=10, status=STATUS_NEW)
    with pytest.raises(ValueError, match="new.*partially_filled"):
        order.transition(STATUS_PARTIALLY_FILLED)             # non è mai stato aperto
    with pytest.raises(ValueError):
        order.transition(STATUS_PENDING_CANCEL)
    with pytest.raises(ValueError):
        order.transition("held")                              # stato che non esiste
    with pytest.raises(ValueError, match="motivo"):
        order.transition(STATUS_REJECTED)                     # il rifiuto vuole un motivo
    with pytest.raises(ValueError, match="motivo"):
        order.transition(STATUS_CANCELED, reason="  ")
    assert order.status == STATUS_NEW and order.reason is None   # un tentativo fallito non cambia nulla

    assert order.transition(STATUS_OPEN) is order and order.status == STATUS_OPEN
    with pytest.raises(ValueError):
        order.transition(STATUS_NEW)                          # non si torna indietro
    order.transition(STATUS_PARTIALLY_FILLED)
    order.transition(STATUS_PARTIALLY_FILLED)                 # un'altra esecuzione parziale
    order.transition(STATUS_PENDING_CANCEL)
    with pytest.raises(ValueError):
        order.transition(STATUS_PARTIALLY_FILLED)
    order.transition(STATUS_CANCELED, reason="annullato dall'utente")
    assert order.status == STATUS_CANCELED and order.reason == "annullato dall'utente"

    direct = Order(symbol="X", side="BUY", quantity=1, price=10, status=STATUS_NEW)
    direct.transition(STATUS_REJECTED, reason="Liquidità insufficiente")
    assert (direct.status, direct.reason) == (STATUS_REJECTED, "Liquidità insufficiente")


def test_terminal_states_have_no_transitions():
    assert set(ORDER_TRANSITIONS) == set(ORDER_STATUSES)
    for status in TERMINAL_STATUSES:
        assert ORDER_TRANSITIONS[status] == frozenset()
        order = Order(symbol="X", side="BUY", quantity=1, price=10, status=status,
                      reason=None if status == STATUS_FILLED else "motivo")
        for target in ORDER_STATUSES:
            with pytest.raises(ValueError):
                order.transition(target, reason="motivo")
        assert order.status == status
    assert ORDER_TRANSITIONS[STATUS_NEW] == {STATUS_OPEN, STATUS_FILLED, STATUS_REJECTED, STATUS_CANCELED}
    assert ORDER_TRANSITIONS[STATUS_OPEN] == {STATUS_PARTIALLY_FILLED, STATUS_FILLED, STATUS_PENDING_CANCEL,
                                              STATUS_CANCELED, STATUS_REJECTED}
    assert ORDER_TRANSITIONS[STATUS_PARTIALLY_FILLED] == {STATUS_PARTIALLY_FILLED, STATUS_FILLED,
                                                          STATUS_PENDING_CANCEL, STATUS_CANCELED}
    assert ORDER_TRANSITIONS[STATUS_PENDING_CANCEL] == {STATUS_CANCELED, STATUS_FILLED}
    for targets in ORDER_TRANSITIONS.values():
        assert targets <= set(ORDER_STATUSES)


def test_paper_broker_only_keeps_terminal_orders():
    # Il PaperBroker crea l'ordine `new` e lo chiude subito: su disco solo `filled` e `rejected`.
    b = PaperBroker(initial_cash=100, fee_bps=0)
    b.place_order("X", "BUY", 1, 50)
    b.place_order("X", "BUY", 10, 50)
    b.place_order("Y", "SELL", 1, 50)
    state = b.to_state()
    assert [o["status"] for o in state["orders"]] == [STATUS_FILLED]
    assert [o["status"] for o in state["rejected_orders"]] == [STATUS_REJECTED, STATUS_REJECTED]


# ------------------------------------------------------- Registro intatto
def test_rejected_orders_do_not_change_cash_or_positions():
    b = PaperBroker(initial_cash=1_000, fee_bps=7, slippage_bps=4)
    b.place_order("X", "BUY", 3, 100)
    b.mark_price("X", 101)
    before = (b.cash, dict(b.positions), dict(b.last_prices), [o.to_dict() for o in b.orders], b.get_account())
    rejected = [
        b.place_order("X", "BUY", 1_000, 100),      # liquidità insufficiente
        b.place_order("Y", "SELL", 1, 100),         # niente da vendere
        b.place_order("X", "BUY", 0, 100),          # quantità nulla
        b.place_order("X", "SELL", 1, -5),          # prezzo negativo
        b.place_order("X", "BUY", 1, math.nan),     # prezzo non finito
    ]
    assert all(o.status == STATUS_REJECTED and o.reason for o in rejected)
    account = b.get_account()
    assert account["order_counts"] == {"filled": 1, "rejected": 5}
    assert len(account["rejected_orders"]) == 2         # quantità o prezzo non validi: solo contati
    for key in ("cash", "market_value", "equity", "pnl", "positions", "orders"):
        assert account[key] == before[4][key]
    assert (b.cash, dict(b.positions), dict(b.last_prices), [o.to_dict() for o in b.orders]) == before[:4]
    assert reconcile_broker(b).ok
    assert reconcile_broker(PaperBroker.from_state(json.loads(json.dumps(b.to_state())))).ok


def test_place_order_uses_given_timestamp():
    b = PaperBroker(initial_cash=1_000, fee_bps=0)
    stamp = "2024-03-01T10:00:00+00:00"
    filled = b.place_order("X", "BUY", 1, 100, timestamp=stamp)
    rejected = b.place_order("X", "BUY", 1_000, 100, timestamp=stamp)
    invalid = b.place_order("X", "BUY", 0, 100, timestamp=stamp)
    assert filled.timestamp == rejected.timestamp == invalid.timestamp == stamp
    assert b.to_state()["orders"][0]["timestamp"] == stamp
    now = b.place_order("X", "SELL", 1, 100)                  # senza: «adesso», come sempre
    assert now.timestamp != stamp and now.timestamp.endswith("+00:00")
    assert b.submit_order("X", "BUY", 1, 100).timestamp.endswith("+00:00")


class _OnlySubmit(BaseBroker):
    """Broker che conosce solo `submit_order`, come i segnaposto Alpaca/ccxt e i broker di prova."""

    name = "only-submit"

    def __init__(self):
        self.calls = []

    def submit_order(self, symbol, side, quantity, price):
        self.calls.append((symbol, side, quantity, price))
        if quantity > 5:
            raise OrderRejected(Order(symbol=symbol, side=side, quantity=quantity, price=price,
                                      status=STATUS_REJECTED, reason="troppo"))
        return Order(symbol=symbol, side=side, quantity=quantity, price=price)

    def get_position(self, symbol):
        return 0.0

    def get_account(self):
        return {"cash": 0.0}


def test_base_broker_place_order_wraps_submit_order():
    b = _OnlySubmit()
    ok = b.place_order("X", "BUY", 1, 10)
    assert ok.status == STATUS_FILLED and b.calls == [("X", "BUY", 1, 10)]
    rejected = b.place_order("X", "BUY", 9, 10, timestamp="2024-01-01T00:00:00+00:00")
    assert rejected.status == STATUS_REJECTED and rejected.reason == "troppo"   # nessuna eccezione
    assert b.calls[-1] == ("X", "BUY", 9, 10)

    class _Broken(_OnlySubmit):
        def submit_order(self, symbol, side, quantity, price):
            raise NotImplementedError("da completare")

    with pytest.raises(NotImplementedError):                 # solo OrderRejected diventa un ordine
        _Broken().place_order("X", "BUY", 1, 10)


# ------------------------------------------------------- Stato su disco
def test_state_saved_before_this_change_still_loads():
    # Stato v1 scritto a mano com'era prima dello slippage: ordini senza reference_price né
    # fee_bps, nessuno slippage_bps, numeri interi dove capita.
    old = {
        "version": 1, "initial_cash": 10000, "fee_bps": 5, "cash": 9399.7,
        "positions": {"BTC-USD": 0.01}, "last_prices": {"BTC-USD": 60000},
        "orders": [{"symbol": "BTC-USD", "side": "BUY", "quantity": 0.01, "price": 60000, "id": "abc123abc123",
                    "status": "filled", "timestamp": "2026-11-20T10:17:03+00:00", "reason": None}],
        "rejected_orders": [{"symbol": "BTC-USD", "side": "BUY", "quantity": 5, "price": 60000,
                             "id": "def456def456", "status": "rejected",
                             "timestamp": "2026-11-20T11:17:03+00:00",
                             "reason": "Liquidità insufficiente: servono 300150.00, disponibili 9399.70"}],
        "rejected_count": 1,
    }
    b = PaperBroker.from_state(json.loads(json.dumps(old)))
    assert reconcile_broker(b).ok and b.slippage_bps == 0.0 and b.rejected_count == 1
    assert b.orders[0].reference_price is None and b.orders[0].fee_bps is None
    # Il registro continua con il codice nuovo e si ricarica.
    assert b.place_order("BTC-USD", "SELL", 0.01, 61_000).status == STATUS_FILLED
    assert b.place_order("BTC-USD", "SELL", 0.01, 61_000).status == STATUS_REJECTED
    again = PaperBroker.from_state(json.loads(json.dumps(b.to_state())))
    assert reconcile_broker(again).ok and again.get_account() == b.get_account()


@pytest.mark.skipif(not REAL_BOT_STATES, reason="QTS_REAL_BOT_STATE non impostata")
@pytest.mark.parametrize("path", REAL_BOT_STATES, ids=str)
def test_real_bot_state_still_loads(path):
    assert path.exists(), f"{path} (da QTS_REAL_BOT_STATE) non esiste"
    text = path.read_text(encoding="utf-8")                   # sola lettura
    b = PaperBroker.from_state(json.loads(text))
    assert reconcile_broker(b).ok
    saved = json.loads(text)
    assert set(b.to_state()) == STATE_KEYS and b.to_state()["cash"] == saved["cash"]
    assert len(b.orders) == len(saved["orders"]) and b.positions == saved["positions"]
    assert all(o["status"] == STATUS_FILLED for o in saved["orders"])
    assert all(o["status"] == STATUS_REJECTED for o in saved.get("rejected_orders", []))
    acct = b.get_account()                                     # punto 60 anche sugli stati veri
    assert _sums_to_pnl(acct)
    assert path.read_text(encoding="utf-8") == text


def test_state_round_trip_has_no_new_required_keys():
    b = PaperBroker(initial_cash=10_000, fee_bps=5, slippage_bps=3)
    b.place_order("BTC-USD", "BUY", 0.01, 60_000)
    b.place_order("BTC-USD", "BUY", 5, 60_000)
    b.place_order("ETH-USD", "SELL", 1, 3_000)
    state = json.loads(json.dumps(b.to_state()))
    assert set(state) == STATE_KEYS and state["version"] == 1
    for order in state["orders"] + state["rejected_orders"]:
        assert set(order) == ORDER_KEYS
    assert PaperBroker.from_state(state).get_account() == b.get_account()
    # Le chiavi facoltative restano facoltative: tolte, lo stato si carica ancora.
    minimal = {k: state[k] for k in ("version", "initial_cash", "cash", "fee_bps", "positions", "last_prices")}
    minimal["orders"] = [{k: o[k] for k in ("symbol", "side", "quantity", "price")} for o in state["orders"]]
    # Senza reference_price lo slippage dell'ordine non si ricostruisce: la cassa va ricalcolata
    # con il prezzo eseguito, quindi qui basta che il caricamento non chieda campi nuovi.
    loaded = PaperBroker.from_state(minimal)
    assert loaded.rejected_count == 0 and len(loaded.orders) == 1 and loaded.orders[0].status == STATUS_FILLED


# ------------------------------------------- Correzioni dopo QA e revisione
def _state_with_both() -> dict:
    b = PaperBroker(initial_cash=1_000, fee_bps=5)
    b.place_order("X", "BUY", 1, 100)
    b.place_order("X", "BUY", 100, 100)
    return json.loads(json.dumps(b.to_state()))


@pytest.mark.parametrize("change,field", [
    (lambda st: st["orders"][0].update(status="rejected", reason="x"), "orders[0].status"),
    (lambda st: st["orders"][0].update(status="new"), "orders[0].status"),
    (lambda st: st["orders"][0].update(status="open"), "orders[0].status"),
    (lambda st: st["rejected_orders"][0].update(status="filled"), "rejected_orders[0].status"),
    (lambda st: st["rejected_orders"][0].update(status="canceled"), "rejected_orders[0].status"),
    (lambda st: st.update(rejected_count=0), "rejected_count"),
])
def test_from_state_requires_terminal_statuses_in_the_right_list(change, field):
    state = _state_with_both()
    assert PaperBroker.from_state(json.loads(json.dumps(state))).rejected_count == 1
    change(state)
    with pytest.raises(ValueError) as exc:
        PaperBroker.from_state(state)
    assert type(exc.value) is ValueError and field in str(exc.value)


@pytest.mark.parametrize("side", [None, 5, ["BUY"], b"BUY"])
def test_place_order_with_non_text_side_is_a_value_error(side):
    b = PaperBroker(initial_cash=100, fee_bps=0)
    for call in (b.place_order, b.submit_order):
        with pytest.raises(ValueError) as exc:
            call("X", side, 1, 50)
        assert type(exc.value) is ValueError and "Side" in str(exc.value)
    assert b.rejected_count == 0 and not b.orders


@pytest.mark.parametrize("quantity,price", [("1", 50), (1, "50"), (None, 50), (1, [50]), (True, 50)])
def test_submit_order_with_non_numbers_is_a_value_error(quantity, price):
    b = PaperBroker(initial_cash=100, fee_bps=0)
    with pytest.raises(ValueError) as exc:                    # non TypeError
        b.submit_order("X", "BUY", quantity, price)
    assert not isinstance(exc.value, OrderRejected)
    with pytest.raises(ValueError):
        b.place_order("X", "BUY", quantity, price)
    assert b.rejected_count == 0 and not b.orders


@pytest.mark.parametrize("quantity,price", [
    (np.int64(2), np.float64(50.5)), (Fraction(3, 2), Fraction(101, 2)), (np.float32(1.5), np.int32(50)),
])
def test_orders_store_plain_floats(quantity, price):
    b = PaperBroker(initial_cash=1_000, fee_bps=5, slippage_bps=2)
    filled = b.place_order("X", "BUY", quantity, price)
    rejected = b.place_order("X", "BUY", quantity * 1_000, price)
    sold = b.submit_order("X", "SELL", quantity, price)
    for order in (filled, rejected, sold):
        for attr in ("quantity", "price", "reference_price"):
            assert type(getattr(order, attr)) is float, (attr, type(getattr(order, attr)))
    state = json.loads(json.dumps(b.to_state()))              # senza default=str: tutto numeri JSON
    assert type(state["orders"][0]["quantity"]) is float
    assert all(type(v) is float for v in state["positions"].values())
    assert PaperBroker.from_state(state).get_account() == b.get_account()


@pytest.mark.parametrize("price", [0, 0.0, -5, math.nan, math.inf, -math.inf, "100", None, True])
def test_mark_price_rejects_invalid_prices(price):
    b = PaperBroker(initial_cash=1_000, fee_bps=0)
    b.place_order("X", "BUY", 1, 100)
    with pytest.raises(ValueError) as exc:
        b.mark_price("X", price)
    assert type(exc.value) is ValueError
    assert b.last_prices == {"X": 100.0}
    PaperBroker.from_state(json.loads(json.dumps(b.to_state())))
    b.mark_price("X", np.float64(101.5))
    assert b.last_prices == {"X": 101.5} and type(b.last_prices["X"]) is float


# ------------------------------------ Punto 60: profitto realizzato e non realizzato
def _split(acct):
    return acct["realized_pnl"], acct["unrealized_pnl"]


def _sums_to_pnl(acct) -> bool:
    """realized + unrealized = pnl entro 0,01: tre valori arrotondati a 2 decimali ciascuno."""
    return abs(round(acct["realized_pnl"] + acct["unrealized_pnl"] - acct["pnl"], 6)) <= 0.01


def test_closed_trade_in_gain_is_all_realized():
    b = PaperBroker(initial_cash=10_000, fee_bps=10, slippage_bps=5)
    b.place_order("X", "BUY", 10, 100)
    b.place_order("X", "SELL", 10, 120)
    realized, unrealized = _split(b.get_account())
    buy, sell = b.orders
    expected = (10 * sell.price * (1 - 0.001)) - (10 * buy.price * (1 + 0.001))     # netto delle commissioni
    assert realized == pytest.approx(expected, abs=0.01) and realized > 0
    assert unrealized == 0
    assert _sums_to_pnl(b.get_account())


def test_open_position_is_unrealized_against_its_cost_with_the_buy_fee():
    b = PaperBroker(initial_cash=10_000, fee_bps=10)
    b.place_order("X", "BUY", 4, 100)                          # costo 400 + 0,40 di commissione
    b.mark_price("X", 110)
    acct = b.get_account()
    assert acct["realized_pnl"] == 0
    assert acct["unrealized_pnl"] == pytest.approx(4 * 110 - 400.4, abs=0.01)
    assert acct["unrealized_pnl"] == pytest.approx(4 * (110 - reconcile_broker(b).avg_cost["X"]), abs=0.01)
    b.place_order("X", "SELL", 1, 120)                          # chiusura parziale
    acct = b.get_account()
    assert acct["realized_pnl"] == pytest.approx(120 * 0.999 - 100.1, abs=0.01)
    assert acct["unrealized_pnl"] == pytest.approx(3 * 120 - 3 * 100.1, abs=0.01)
    assert _sums_to_pnl(acct)


def test_realized_plus_unrealized_is_the_pnl_on_random_ledgers():
    rng = np.random.default_rng(60)
    for _ in range(200):
        b = PaperBroker(initial_cash=float(rng.uniform(100, 1e6)), fee_bps=float(rng.uniform(0, 50)),
                        slippage_bps=float(rng.uniform(0, 20)))
        for _ in range(int(rng.integers(1, 30))):
            sym = str(rng.choice(["A", "B"]))
            price = float(rng.uniform(0.01, 5_000))
            if rng.random() < 0.55:
                b.place_order(sym, "BUY", float(rng.uniform(0.001, 1)) * b.cash / price / 1.01 or 1e-6, price)
            else:
                b.place_order(sym, "SELL", float(rng.uniform(0.1, 1.2)) * (b.get_position(sym) or 1), price)
            if rng.random() < 0.3 and b.get_position(sym) > 0:
                b.mark_price(sym, float(rng.uniform(0.01, 5_000)))
        acct = b.get_account()
        assert _sums_to_pnl(acct)


def test_pnl_split_on_reloaded_states_old_and_new():
    # Stato «vecchio»: ordini senza fee_bps (prima che fosse scritta ordine per ordine) e senza slippage.
    b = PaperBroker(initial_cash=10_000, fee_bps=5)
    b.place_order("BTC-USD", "BUY", 0.1, 60_000)
    b.place_order("BTC-USD", "SELL", 0.04, 62_000)
    b.mark_price("BTC-USD", 61_000)
    old = json.loads(json.dumps(b.to_state()))
    old.pop("slippage_bps")
    for o in old["orders"]:
        o.pop("fee_bps"); o.pop("reference_price")
    for state in (old, json.loads(json.dumps(b.to_state()))):
        again = PaperBroker.from_state(state)
        acct, same = again.get_account(), b.get_account()
        for k in ("cash", "market_value", "equity", "pnl", "realized_pnl", "unrealized_pnl"):
            assert acct[k] == same[k]
        assert acct["realized_pnl"] == pytest.approx(0.04 * 62_000 * 0.9995 - 0.04 * 60_000 * 1.0005, abs=0.01)
        assert _sums_to_pnl(acct)
        assert set(again.to_state()) == STATE_KEYS                # lo stato su disco non cambia


def test_realized_and_cost_are_recomputed_only_when_orders_change(monkeypatch):
    import execution.reconcile as rec_mod

    calls = {"n": 0}
    original = rec_mod.reconcile

    def counted(*a, **k):
        calls["n"] += 1
        return original(*a, **k)

    monkeypatch.setattr(rec_mod, "reconcile", counted)
    b = PaperBroker(initial_cash=10_000, fee_bps=10)
    b.place_order("X", "BUY", 4, 100)
    first = b.get_account()
    b.mark_price("X", 110)
    second = b.get_account()                                   # solo il prezzo: niente ricalcolo
    assert calls["n"] == 1
    assert second["unrealized_pnl"] == pytest.approx(4 * 110 - 400.4, abs=0.01) != first["unrealized_pnl"]
    assert second["realized_pnl"] == first["realized_pnl"] == 0
    b.place_order("X", "SELL", 1, 120)                         # ordine nuovo: si ricalcola
    third = b.get_account()
    assert calls["n"] == 2 and third["realized_pnl"] == pytest.approx(120 * 0.999 - 100.1, abs=0.01)
    b.place_order("X", "BUY", 1e9, 120)                        # rifiutato: il registro non cambia
    b.get_account()
    assert calls["n"] == 2 and _sums_to_pnl(b.get_account())
