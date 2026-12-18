"""
execution/broker.py
===================
Livello di esecuzione ordini.

* `PaperBroker`  -> broker simulato in memoria (default). Nessun denaro reale.
* `AlpacaBroker` -> placeholder per Alpaca (azioni USA, endpoint paper).
* `CcxtBroker`   -> placeholder per exchange crypto via ccxt (Binance, ecc.).

I placeholder mostrano dove e come collegare le API reali: le chiavi vengono
lette SOLO da variabili d'ambiente (mai committate su GitHub).
"""

from __future__ import annotations

import math
import numbers
import threading
from abc import ABC, abstractmethod
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from uuid import uuid4

from utils.logger import get_logger

if TYPE_CHECKING:  # solo per il tipo di create_broker: nel sito senza server (Pyodide) config.py non c'è
    from config import Settings

logger = get_logger(__name__)

# Ordini senza log (`quiet_orders`): il backtest a eventi crea un PaperBroker suo per ogni richiesta
# e, sulla VM, gira nello stesso processo del bot. Senza questo una sola richiesta 60d a 5 minuti
# scriverebbe centinaia di righe [PAPER] nel registro del bot (500 righe, /api/logs). È una variabile
# di contesto: vale solo nel thread (o task) che la accende, non per il ciclo del bot.
_QUIET_ORDERS: ContextVar[bool] = ContextVar("qts_quiet_orders", default=False)


@contextmanager
def quiet_orders():
    """Dentro il blocco i PaperBroker non scrivono nel log gli ordini eseguiti e rifiutati."""
    token = _QUIET_ORDERS.set(True)
    try:
        yield
    finally:
        _QUIET_ORDERS.reset(token)


def _log_fill(side: str, quantity: float, symbol: str, fill: float, price: float, slippage_bps: float, fee: float) -> None:
    if not _QUIET_ORDERS.get():
        logger.info("[PAPER] %s %.4f %s @ %.4f (mercato %.4f, slippage %s bps, fee %.2f)",
                    side, quantity, symbol, fill, price, slippage_bps, fee)


def _log_rejection(reason: str | None) -> None:
    if not _QUIET_ORDERS.get():
        logger.warning("[PAPER] ordine rifiutato: %s", reason)

# Stati dell'ordine, dall'elenco di Vibe-Trading (agent/src/tools/paper_trade/
# order_lifecycle.py, MIT), che usa i nomi di JoinQuant. Lì "filled" vuol dire
# eseguito in parte e "held" eseguito per intero: qui si tengono i nomi
# dell'uso comune, quindi "partially_filled" e "filled".
STATUS_NEW = "new"
STATUS_OPEN = "open"
STATUS_PARTIALLY_FILLED = "partially_filled"
STATUS_FILLED = "filled"
STATUS_CANCELED = "canceled"
STATUS_REJECTED = "rejected"
STATUS_PENDING_CANCEL = "pending_cancel"
ORDER_STATUSES = (
    STATUS_NEW, STATUS_OPEN, STATUS_PARTIALLY_FILLED, STATUS_FILLED,
    STATUS_CANCELED, STATUS_REJECTED, STATUS_PENDING_CANCEL,
)
TERMINAL_STATUSES = frozenset({STATUS_FILLED, STATUS_CANCELED, STATUS_REJECTED})
# Passaggi ammessi da ogni stato; dagli stati finali non si esce. Un ordine nasce `new`: il
# PaperBroker lo chiude subito (`filled` o `rejected`), un broker vero lo apre e lo esegue
# anche a pezzi (`partially_filled` può ripetersi) o lo annulla.
ORDER_TRANSITIONS: dict[str, frozenset[str]] = {
    STATUS_NEW: frozenset({STATUS_OPEN, STATUS_FILLED, STATUS_REJECTED, STATUS_CANCELED}),
    STATUS_OPEN: frozenset({STATUS_PARTIALLY_FILLED, STATUS_FILLED, STATUS_PENDING_CANCEL,
                            STATUS_CANCELED, STATUS_REJECTED}),
    STATUS_PARTIALLY_FILLED: frozenset({STATUS_PARTIALLY_FILLED, STATUS_FILLED, STATUS_PENDING_CANCEL,
                                        STATUS_CANCELED}),
    STATUS_PENDING_CANCEL: frozenset({STATUS_CANCELED, STATUS_FILLED}),
    STATUS_FILLED: frozenset(),
    STATUS_CANCELED: frozenset(),
    STATUS_REJECTED: frozenset(),
}
# Stati che non hanno senso senza un motivo.
_REASON_REQUIRED = frozenset({STATUS_REJECTED, STATUS_CANCELED})


@dataclass
class Order:
    symbol: str
    side: str          # "BUY" | "SELL"
    quantity: float
    price: float
    id: str = field(default_factory=lambda: uuid4().hex[:12])
    status: str = STATUS_FILLED
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    reason: str | None = None   # motivo del rifiuto o dell'annullamento
    # Prezzo di mercato passato al broker; `price` è quello eseguito, slippage compreso.
    # None negli ordini salvati prima che il broker avesse lo slippage.
    reference_price: float | None = None
    # Commissione applicata all'ordine, in punti base: resta quella di allora anche se la
    # configurazione cambia. None negli ordini salvati prima: vale quella del broker.
    fee_bps: float | None = None
    # Nome fisso dell'ordine (voce 99): data-ora UTC della candela del segnale, simbolo, lato, regola.
    # Order.id resta casuale. None per gli ordini senza client_id (backtest, sito senza server).
    client_id: str | None = None

    def __post_init__(self) -> None:
        if self.status not in ORDER_STATUSES:
            raise ValueError(f"Stato ordine non valido: {self.status!r} (attesi: {ORDER_STATUSES})")

    def transition(self, status: str, reason: str | None = None) -> "Order":
        """
        Porta l'ordine nello stato `status` se `ORDER_TRANSITIONS` lo ammette,
        altrimenti `ValueError` e l'ordine resta com'è. `rejected` e `canceled`
        vogliono un `reason`. Restituisce l'ordine stesso.
        """
        if status not in ORDER_STATUSES:
            raise ValueError(f"Stato ordine non valido: {status!r} (attesi: {ORDER_STATUSES})")
        if status not in ORDER_TRANSITIONS[self.status]:
            allowed = sorted(ORDER_TRANSITIONS[self.status]) or "nessuno: stato finale"
            raise ValueError(f"Passaggio di stato non ammesso per l'ordine {self.id}: "
                             f"{self.status} -> {status} (ammessi: {allowed})")
        if status in _REASON_REQUIRED and not (isinstance(reason, str) and reason.strip()):
            raise ValueError(f"Il passaggio a {status} richiede un motivo (reason).")
        self.status = status
        if reason is not None:
            self.reason = reason
        return self

    def to_dict(self) -> dict:
        out = asdict(self)
        if out.get("client_id") is None:     # voce 99: la chiave c'è solo se l'ordine ha un client_id
            del out["client_id"]
        return out


class OrderRejected(ValueError):
    """Ordine rifiutato dal broker. L'ordine (stato `rejected`) è in `.order`."""

    def __init__(self, order: Order) -> None:
        super().__init__(order.reason or "Ordine rifiutato")
        self.order = order


OUTCOME_UNKNOWN = "unknown"   # esito incerto (timeout o errore di rete dopo l'invio): non è uno stato d'ordine


class OrderOutcomeUnknown(RuntimeError):
    """
    Esito incerto di un ordine (voce 99): non si sa se il broker lo ha ricevuto. Lo solleva un broker
    vero dopo un timeout o un errore di rete successivo all'invio; chi lo riceve rilegge conto e ordini
    (`find_order`) e non rinvia.
    """

    outcome = OUTCOME_UNKNOWN

    def __init__(self, client_id: str | None, symbol: str, side: str, quantity: float, price: float) -> None:
        super().__init__(f"Esito incerto dell'ordine {client_id}: {side} {quantity} {symbol} a {price}")
        self.client_id, self.symbol, self.side = client_id, symbol, side
        self.quantity, self.price = quantity, price


class OrderAlreadySent(ValueError):
    """Un ordine con questo `client_id` è già stato eseguito: non si esegue di nuovo. L'ordine è in `.order`."""

    def __init__(self, order: Order) -> None:
        super().__init__(f"ordine già inviato: {order.client_id}")
        self.order = order


class BaseBroker(ABC):
    name = "base"

    @abstractmethod
    def submit_order(self, symbol: str, side: str, quantity: float, price: float) -> Order: ...

    def place_order(self, symbol: str, side: str, quantity: float, price: float, *,
                    timestamp: str | None = None, client_id: str | None = None) -> Order:
        """
        Invia l'ordine e restituisce sempre un `Order`: un rifiuto è un ordine
        con stato `rejected` e il motivo, non un'eccezione. È il metodo che usa
        il motore (`core.pipeline.Executor`).

        Predefinito per i broker che conoscono solo `submit_order` (i segnaposto
        Alpaca e ccxt, i broker di prova): lo chiama e trasforma `OrderRejected`
        nel suo ordine. `timestamp` (ISO 8601) è l'ora dell'ordine per chi ha un
        orologio simulato; qui si ignora, perché `submit_order` non la riceve.
        `client_id` (voce 99) è il nome fisso dell'ordine: qui lo si mette sull'ordine restituito.
        """
        try:
            order = self.submit_order(symbol, side, quantity, price)
        except OrderRejected as exc:
            order = exc.order
        if client_id is not None:
            order.client_id = client_id
        return order

    def find_order(self, client_id: str) -> Order | None:
        """L'ordine eseguito con questo `client_id`, o None. Predefinito: nessuno (i segnaposto non hanno ordini)."""
        return None

    @abstractmethod
    def get_position(self, symbol: str) -> float: ...

    @abstractmethod
    def get_account(self) -> dict: ...


def _finite_number(value) -> bool:
    """Int o float (non booleano, non testo) finito; un intero troppo grande per un float non lo è."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:       # math.isfinite(10**400): un intero così non sta in un float
        return False


def check_cost_bps(name: str, value) -> float:
    """
    Costo in punti base: numero (non booleano, non testo) finito con
    0 <= valore < 10000; `ValueError` altrimenti.
    """
    if not (_finite_number(value) and 0 <= value < 10_000):
        raise ValueError(
            f"{name} deve essere un numero finito tra 0 (compreso) e 10000 (escluso), ricevuto {value!r}."
        )
    return float(value)


def check_slippage_bps(value) -> float:
    """Slippage in punti base: vedi `check_cost_bps`."""
    return check_cost_bps("slippage_bps", value)


_ORDER_FIELDS = frozenset(f.name for f in fields(Order))


def _order_from_state(raw) -> Order:
    """
    Ordine da un dizionario salvato. I campi sconosciuti (stato scritto da una
    versione più nuova) si ignorano; un ordine senza i campi obbligatori è un
    `ValueError`, non un `TypeError` del costruttore.
    """
    if not isinstance(raw, dict):
        raise ValueError(f"Ordine salvato non valido: {raw!r}")
    try:
        return Order(**{k: v for k, v in raw.items() if k in _ORDER_FIELDS})
    except TypeError as exc:
        raise ValueError(f"Ordine salvato incompleto ({exc}): {raw!r}") from exc


def _state_number(name: str, value, minimum: float = 0.0, strict: bool = False) -> float:
    """
    Numero letto dallo stato salvato: int o float (non booleano, non testo),
    finito, >= `minimum` (> se `strict`). `ValueError` con il nome del campo altrimenti.
    """
    if not (_finite_number(value) and (value > minimum if strict else value >= minimum)):
        bound = f"maggiore di {minimum:g}" if strict else f"almeno {minimum:g}"
        raise ValueError(f"Stato del broker non valido: {name} deve essere un numero finito {bound}, "
                         f"ricevuto {value!r}.")
    return float(value)


def _state_mapping(name: str, value, strict: bool) -> dict[str, float]:
    if not isinstance(value, dict):
        raise ValueError(f"Stato del broker non valido: {name} deve essere un oggetto, ricevuto {value!r}.")
    return {str(k): _state_number(f"{name}[{k}]", v, strict=strict) for k, v in value.items()}


def _state_orders(name: str, value, status: str) -> list[Order]:
    if not isinstance(value, list):
        raise ValueError(f"Stato del broker non valido: {name} deve essere un elenco, ricevuto {value!r}.")
    out = []
    for i, raw in enumerate(value):
        if not isinstance(raw, dict):
            raise ValueError(f"Stato del broker non valido: {name}[{i}] deve essere un oggetto, ricevuto {raw!r}.")
        order = _order_from_state(raw)
        for attr in ("symbol", "side"):     # testo: un elenco o un oggetto darebbe TypeError più avanti
            if not isinstance(getattr(order, attr), str):
                raise ValueError(f"Stato del broker non valido: {name}[{i}].{attr} deve essere un testo, "
                                 f"ricevuto {getattr(order, attr)!r}.")
        for attr in ("quantity", "price"):
            _state_number(f"{name}[{i}].{attr}", getattr(order, attr), strict=True)
        cid = order.client_id
        if cid is not None and not (isinstance(cid, str) and 1 <= len(cid) <= 128):
            raise ValueError(f"Stato del broker non valido: {name}[{i}].client_id deve essere un testo di "
                             f"1-128 caratteri, ricevuto {_short(cid)}.")
        # Su disco solo ordini chiusi: eseguiti nel registro, rifiutati tra i rifiutati.
        if order.status != status:
            raise ValueError(f"Stato del broker non valido: {name}[{i}].status deve essere {status!r}, "
                             f"ricevuto {order.status!r}.")
        out.append(order)
    return out


def _positive_number(value) -> bool:
    return _finite_number(value) and value > 0


def _positive_real(value) -> bool:
    """Numero di un ordine in arrivo (anche di NumPy) finito e maggiore di 0."""
    try:
        return math.isfinite(value) and value > 0
    except OverflowError:       # intero troppo grande per un float
        return False


def _check_side(side) -> str:
    """Lato dell'ordine in maiuscolo; `ValueError` se non è "BUY" o "SELL" (anche se non è un testo)."""
    up = side.upper() if isinstance(side, str) else None
    if up not in {"BUY", "SELL"}:
        raise ValueError(f"Side non valido: {side!r}")
    return up


def _check_numbers(*values) -> None:
    """`ValueError` se un valore non è un numero reale (testo, None, booleano, elenco…)."""
    for value in values:
        if not isinstance(value, numbers.Real) or isinstance(value, bool):
            raise ValueError(f"Atteso un numero, ricevuto {value!r}")


def _finite_or_zero(value) -> float:
    try:
        number = float(value)
    except OverflowError:
        return 0.0
    return number if math.isfinite(number) else 0.0


def _short(value) -> str:
    """Valore per un messaggio, senza le centinaia di cifre di un intero enorme."""
    text = repr(value)
    return text if len(text) <= 40 else f"{text[:20]}… ({len(text)} cifre)"


class PaperBroker(BaseBroker):
    """
    Broker simulato: esegue gli ordini all'istante.

    Il prezzo eseguito è quello indicato spostato a sfavore di `slippage_bps`,
    come nel backtest (`strategy.quant_model.position_returns`): acquisto a
    prezzo × (1 + s), vendita a prezzo × (1 − s), con s = slippage_bps / 10000.
    La commissione si paga sul controvalore eseguito.
    """

    name = "paper"

    def __init__(self, initial_cash: float = 10_000.0, fee_bps: float = 5.0, slippage_bps: float = 0.0) -> None:
        self.initial_cash = initial_cash
        self.cash = initial_cash
        self.fee_bps = check_cost_bps("fee_bps", fee_bps)
        self.slippage_bps = check_slippage_bps(slippage_bps)
        self.positions: dict[str, float] = {}
        self.last_prices: dict[str, float] = {}
        self.orders: list[Order] = []                      # ordini eseguiti (il registro)
        self.rejected_orders: deque[Order] = deque(maxlen=50)   # ultimi rifiutati, non nel registro
        self.rejected_count = 0
        self._lock = threading.Lock()
        # (chiave del registro, utile realizzato, {simbolo: (quantità, costo)}): si ricalcola solo
        # quando cambiano gli ordini eseguiti; il non realizzato dipende anche dai prezzi.
        self._ledger_cache: tuple | None = None
        # Solo per i test (voce 99): simula l'esito «unknown» dell'ordine successivo con client_id.
        # Non è nello stato salvato né configurabile.
        self._simulate_unknown: bool | None = None

    def simulate_unknown_next(self, executed: bool) -> None:
        """
        Solo per i test: il prossimo ordine con `client_id` solleva `OrderOutcomeUnknown`, una volta sola.
        Con `executed=True` l'ordine viene prima eseguito (registro, cassa, posizione); con `False` no.
        """
        self._simulate_unknown = bool(executed)

    def find_order(self, client_id: str) -> Order | None:
        """L'ordine eseguito con questo `client_id` (non i rifiutati: non hanno messo nulla sul mercato)."""
        with self._lock:
            return next((o for o in self.orders if o.client_id == client_id), None)

    def place_order(self, symbol: str, side: str, quantity: float, price: float, *,
                    timestamp: str | None = None, client_id: str | None = None) -> Order:
        """
        Esegue l'ordine all'istante e restituisce sempre un `Order`: `filled`,
        oppure `rejected` con il motivo quando il mercato o il conto non lo
        permettono (liquidità insufficiente, niente da vendere, quantità o
        prezzo non positivi o non finiti). Un ordine rifiutato non tocca cassa
        né posizioni: si conta in `rejected_count` e si tiene in `rejected_orders`
        (tranne quello con quantità o prezzo non validi, che lo stato su disco
        non saprebbe rappresentare: solo contato e scritto nei log).

        `ValueError` solo per un errore di programmazione: `side` sconosciuto,
        quantità o prezzo che non sono numeri. `timestamp` (ISO 8601) è l'ora
        dell'ordine per chi ha un orologio simulato; senza, è adesso.

        `client_id` (voce 99): se un ordine eseguito ha già quel nome si solleva `OrderAlreadySent`
        senza eseguire (controllo sotto il lock, quindi atomico anche con due motori sullo stesso broker).
        """
        side = _check_side(side)
        _check_numbers(quantity, price)
        stamp = {} if timestamp is None else {"timestamp": timestamp}
        if client_id is not None:
            stamp["client_id"] = client_id
        unknown_after = False

        with self._lock:
            if client_id is not None:
                done = next((o for o in self.orders if o.client_id == client_id), None)
                if done is not None:
                    raise OrderAlreadySent(done)
                if self._simulate_unknown is not None:
                    executed, self._simulate_unknown = self._simulate_unknown, None
                    if not executed:
                        raise OrderOutcomeUnknown(client_id, symbol, side, quantity, price)
                    unknown_after = True
            invalid = [f"{label} {_short(value)}" for label, value in (("quantità", quantity), ("prezzo", price))
                       if not _positive_real(value)]
            if invalid:
                # Contato tra i rifiutati ma non tenuto in `rejected_orders`: quell'elenco va su
                # disco, e lo stato v1 accetta solo ordini con quantità e prezzo finiti e > 0
                # (con NaN o infinito non sarebbe nemmeno un JSON che il browser legge).
                order = Order(symbol=symbol, side=side, quantity=_finite_or_zero(quantity),
                              price=_finite_or_zero(price), fee_bps=self.fee_bps, status=STATUS_NEW, **stamp)
                return self._reject(order, f"Ordine non valido: {' e '.join(invalid)} "
                                           "(devono essere numeri finiti maggiori di 0)", keep=False)

            # Da qui solo float: un np.int64 o una Fraction non devono finire così nello stato.
            quantity, price = float(quantity), float(price)
            # Prezzo eseguito: quello di mercato spostato a sfavore dello slippage.
            slip = self.slippage_bps / 10_000
            fill = price * (1 + slip) if side == "BUY" else price * (1 - slip)
            held = self.positions.get(symbol, 0.0)
            if side == "SELL":
                requested = quantity
                quantity = min(quantity, held)  # long-only: niente short
                if quantity <= 0:
                    order = Order(symbol=symbol, side=side, quantity=requested, price=fill, reference_price=price,
                                  fee_bps=self.fee_bps, status=STATUS_NEW, **stamp)
                    return self._reject(order, f"Nessuna posizione da vendere su {symbol}")

            order = Order(symbol=symbol, side=side, quantity=quantity, price=fill, reference_price=price,
                          fee_bps=self.fee_bps, status=STATUS_NEW, **stamp)
            notional = quantity * fill
            fee = notional * self.fee_bps / 10_000
            if side == "BUY":
                if notional + fee > self.cash:
                    return self._reject(
                        order, f"Liquidità insufficiente: servono {notional + fee:.2f}, disponibili {self.cash:.2f}")
                self.cash -= notional + fee
                self.positions[symbol] = held + quantity
            else:
                self.cash += notional - fee
                self.positions[symbol] = held - quantity

            self.last_prices[symbol] = price     # il portafoglio si valorizza al prezzo di mercato
            order.transition(STATUS_FILLED)
            self.orders.append(order)

        _log_fill(side, quantity, symbol, fill, price, self.slippage_bps, fee)
        if unknown_after:
            raise OrderOutcomeUnknown(client_id, symbol, side, quantity, price)
        return order

    def _reject(self, order: Order, reason: str, keep: bool = True) -> Order:
        """
        Chiude l'ordine come rifiutato e lo conta; con `keep` lo tiene anche tra
        gli ultimi rifiutati (`rejected_orders`). Si chiama con il lock preso.
        """
        order.transition(STATUS_REJECTED, reason=reason)
        if keep:
            self.rejected_orders.append(order)
        self.rejected_count += 1
        _log_rejection(order.reason)
        return order

    def submit_order(self, symbol: str, side: str, quantity: float, price: float) -> Order:
        """
        Come `place_order`, ma un ordine rifiutato solleva `OrderRejected`
        (che è un `ValueError` e porta l'ordine in `.order`). Resta per chi
        preferisce l'eccezione; il motore usa `place_order`.
        """
        side = _check_side(side)
        _check_numbers(quantity, price)        # prima del confronto: un testo darebbe TypeError
        if quantity <= 0 or price <= 0:
            raise ValueError("quantity e price devono essere > 0")
        order = self.place_order(symbol, side, quantity, price)
        if order.status == STATUS_REJECTED:
            raise OrderRejected(order)
        return order

    def get_position(self, symbol: str) -> float:
        return self.positions.get(symbol, 0.0)

    def mark_price(self, symbol: str, price: float) -> None:
        """
        Aggiorna il prezzo di mercato per la valorizzazione del portafoglio.
        `ValueError` se non è un numero finito > 0: uno 0 o un NaN qui rende lo
        stato salvato non più caricabile (il ciclo dopo si fermerebbe).
        """
        _check_numbers(price)
        if not _positive_real(price):
            raise ValueError(f"Prezzo di mercato non valido per {symbol}: {_short(price)} "
                             "(atteso un numero finito maggiore di 0)")
        self.last_prices[symbol] = float(price)

    def set_costs(self, fee_bps: float | None = None, slippage_bps: float | None = None) -> dict:
        """
        Commissione e slippage per gli ordini **successivi** (None = invariato).

        Gli ordini già eseguiti non cambiano: lo slippage è nel loro prezzo e la
        commissione pagata resta scritta in ogni ordine (quelli salvati senza
        ricevono qui quella in vigore finora), così la riconciliazione continua
        a tornare. Restituisce i costi cambiati: {nome: (prima, dopo)}.
        """
        new_fee = self.fee_bps if fee_bps is None else check_cost_bps("fee_bps", fee_bps)
        new_slip = self.slippage_bps if slippage_bps is None else check_slippage_bps(slippage_bps)
        changed: dict = {}
        with self._lock:
            if new_fee != self.fee_bps:
                for o in self.orders:
                    if o.fee_bps is None:
                        o.fee_bps = self.fee_bps
                changed["fee_bps"] = (self.fee_bps, new_fee)
                self.fee_bps = new_fee
            if new_slip != self.slippage_bps:
                changed["slippage_bps"] = (self.slippage_bps, new_slip)
                self.slippage_bps = new_slip
        return changed

    # ------------------------------------------------------- Stato su disco
    def to_state(self) -> dict:
        """Stato completo, serializzabile in JSON (bot su GitHub Actions: un ciclo per esecuzione)."""
        with self._lock:
            return {
                "version": 1,
                "initial_cash": self.initial_cash,
                "fee_bps": self.fee_bps,
                "slippage_bps": self.slippage_bps,
                "cash": self.cash,
                "positions": dict(self.positions),
                "last_prices": dict(self.last_prices),
                "orders": [o.to_dict() for o in self.orders],
                "rejected_orders": [o.to_dict() for o in self.rejected_orders],
                "rejected_count": self.rejected_count,
            }

    @classmethod
    def from_state(cls, state: dict) -> "PaperBroker":
        """
        Ricrea il broker da `to_state()` e lo verifica con la riconciliazione
        indipendente: uno stato modificato a mano o corrotto (cassa o posizioni
        che non tornano con gli ordini) solleva ValueError invece di ripartire.
        """
        from execution.reconcile import reconcile_broker

        if not isinstance(state, dict):
            raise ValueError(f"Stato del broker non valido: atteso un oggetto, ricevuto {type(state).__name__}.")
        if state.get("version") != 1:
            raise ValueError(f"Versione dello stato del broker non supportata: {state.get('version')!r}")
        missing = [k for k in ("initial_cash", "cash", "fee_bps") if k not in state]
        if missing:
            raise ValueError(f"Stato del broker non valido: mancano i campi {missing}.")
        # Ogni numero si controlla prima di usarlo (niente testo, booleani, NaN): un valore
        # sbagliato è un ValueError che dice quale campo, non un errore di conversione più avanti.
        # Gli stati salvati prima dello slippage non hanno il campo: valgono 0, come allora.
        b = cls(initial_cash=_state_number("initial_cash", state["initial_cash"], strict=True),
                fee_bps=state["fee_bps"], slippage_bps=state.get("slippage_bps", 0.0))
        b.cash = _state_number("cash", state["cash"])
        b.positions = _state_mapping("positions", state.get("positions", {}), strict=False)
        b.last_prices = _state_mapping("last_prices", state.get("last_prices", {}), strict=True)
        b.orders = _state_orders("orders", state.get("orders", []), STATUS_FILLED)
        b.rejected_orders.extend(_state_orders("rejected_orders", state.get("rejected_orders", []), STATUS_REJECTED))
        count = state.get("rejected_count", len(b.rejected_orders))
        if not (isinstance(count, int) and not isinstance(count, bool) and count >= 0):
            raise ValueError("Stato del broker non valido: rejected_count deve essere un intero "
                             f"non negativo, ricevuto {count!r}.")
        if count < len(b.rejected_orders):
            raise ValueError(f"Stato del broker non valido: rejected_count ({count}) è minore degli ordini "
                             f"in rejected_orders ({len(b.rejected_orders)}).")
        b.rejected_count = count
        # La riconciliazione controlla che i conti tornino, non che abbiano senso:
        # un registro coerente ma con quantità o cassa negative va rifiutato prima.
        issues = []
        if b.initial_cash <= 0 or b.cash < 0:
            issues.append(f"cassa negativa o capitale iniziale non positivo (cash={b.cash})")
        issues += [f"posizione negativa su {k}: {q}" for k, q in b.positions.items() if q < 0]
        issues += [f"prezzo non positivo per {k}: {v}" for k, v in b.last_prices.items() if v <= 0]
        for o in b.orders + list(b.rejected_orders):
            if o.side not in {"BUY", "SELL"} or not _positive_number(o.quantity) or not _positive_number(o.price):
                issues.append(f"ordine {o.id} non valido ({o.side} {o.quantity!r} @ {o.price!r})")
            elif o.reference_price is not None and not _positive_number(o.reference_price):
                issues.append(f"ordine {o.id}: prezzo di riferimento (reference_price) non valido ({o.reference_price!r})")
            elif o.fee_bps is not None:
                try:
                    check_cost_bps("fee_bps", o.fee_bps)
                except ValueError as exc:
                    issues.append(f"ordine {o.id}: {exc}")
        if issues:
            raise ValueError(f"Stato del broker non valido: {issues}")
        issues = reconcile_broker(b).issues
        if issues:
            raise ValueError(f"Stato del broker incoerente con i suoi ordini: {issues}")
        return b

    def get_account(self) -> dict:
        """
        Conto valorizzato agli ultimi prezzi. `pnl` (equity − capitale iniziale) si divide in
        `realized_pnl`, utile dei trade chiusi al netto delle commissioni, e `unrealized_pnl`,
        valore di mercato meno costo delle posizioni aperte (commissione d'acquisto compresa),
        con la regola del costo medio di `execution/reconcile.py`: la somma è uguale al `pnl`
        entro un centesimo, perché ognuno dei tre è arrotondato a sé (punto 60). Realizzato e
        costo si ricalcolano solo quando cambiano gli ordini eseguiti.
        """
        from execution import reconcile as _reconcile   # puro: non richiama get_account

        with self._lock:
            market_value = sum(q * self.last_prices.get(s, 0.0) for s, q in self.positions.items())
            equity = self.cash + market_value
            key = (id(self.orders), len(self.orders), self.initial_cash)
            if self._ledger_cache is None or self._ledger_cache[0] != key:
                ledger = _reconcile.reconcile(self.initial_cash, self.fee_bps,
                                              [o.to_dict() for o in self.orders])
                held = {s: (q, ledger.avg_cost[s] * q) for s, q in ledger.positions.items()}
                self._ledger_cache = (key, ledger.realized_pnl, held)
            _, realized, held = self._ledger_cache
            unrealized = sum(q * self.last_prices.get(s, 0.0) - cost for s, (q, cost) in held.items())
            return {
                "broker": self.name,
                "cash": round(self.cash, 2),
                "market_value": round(market_value, 2),
                "equity": round(equity, 2),
                "pnl": round(equity - self.initial_cash, 2),
                "realized_pnl": round(realized, 2) + 0.0,          # + 0.0: niente -0.0
                "unrealized_pnl": round(unrealized, 2) + 0.0,
                "positions": {s: q for s, q in self.positions.items() if q},
                "orders": [o.to_dict() for o in self.orders[-50:]],
                "rejected_orders": [o.to_dict() for o in list(self.rejected_orders)[-10:]],
                "order_counts": {"filled": len(self.orders), "rejected": self.rejected_count},
            }


class AlpacaBroker(BaseBroker):
    """
    Placeholder per Alpaca. Per attivarlo:
        1. `pip install alpaca-py`
        2. Impostare ALPACA_API_KEY / ALPACA_SECRET_KEY (paper trading!)
        3. Implementare i metodi usando `alpaca.trading.client.TradingClient`.
    """

    name = "alpaca"

    def __init__(self, api_key: str, secret_key: str, base_url: str) -> None:
        if not api_key or not secret_key:
            raise RuntimeError("ALPACA_API_KEY e ALPACA_SECRET_KEY sono obbligatorie per BROKER=alpaca")
        self.base_url = base_url
        # Esempio:
        # from alpaca.trading.client import TradingClient
        # self.client = TradingClient(api_key, secret_key, paper="paper" in base_url)

    def submit_order(self, symbol: str, side: str, quantity: float, price: float) -> Order:
        # from alpaca.trading.requests import MarketOrderRequest
        # from alpaca.trading.enums import OrderSide, TimeInForce
        # req = MarketOrderRequest(symbol=symbol, qty=quantity,
        #                          side=OrderSide.BUY if side == "BUY" else OrderSide.SELL,
        #                          time_in_force=TimeInForce.DAY)
        # self.client.submit_order(req)
        raise NotImplementedError("Integrazione Alpaca da completare (vedi commenti).")

    def get_position(self, symbol: str) -> float:
        raise NotImplementedError

    def get_account(self) -> dict:
        raise NotImplementedError


class CcxtBroker(BaseBroker):
    """
    Placeholder per exchange crypto via ccxt. Per attivarlo:
        1. `pip install ccxt`
        2. Impostare CCXT_EXCHANGE, CCXT_API_KEY, CCXT_SECRET (CCXT_SANDBOX=true)
        3. Implementare i metodi con `exchange.create_market_order(...)`.
    """

    name = "ccxt"

    def __init__(self, exchange: str, api_key: str, secret: str, sandbox: bool = True) -> None:
        if not api_key or not secret:
            raise RuntimeError("CCXT_API_KEY e CCXT_SECRET sono obbligatorie per BROKER=ccxt")
        self.exchange_id = exchange
        # Esempio:
        # import ccxt
        # self.exchange = getattr(ccxt, exchange)({"apiKey": api_key, "secret": secret})
        # self.exchange.set_sandbox_mode(sandbox)

    def submit_order(self, symbol: str, side: str, quantity: float, price: float) -> Order:
        # self.exchange.create_market_order(symbol, side.lower(), quantity)
        raise NotImplementedError("Integrazione ccxt da completare (vedi commenti).")

    def get_position(self, symbol: str) -> float:
        raise NotImplementedError

    def get_account(self) -> dict:
        raise NotImplementedError


def create_broker(cfg: Settings) -> BaseBroker:
    """Factory: sceglie il broker in base alla variabile d'ambiente BROKER."""
    if cfg.broker == "alpaca":
        return AlpacaBroker(cfg.alpaca_api_key, cfg.alpaca_secret_key, cfg.alpaca_base_url)
    if cfg.broker == "ccxt":
        return CcxtBroker(cfg.ccxt_exchange, cfg.ccxt_api_key, cfg.ccxt_secret, cfg.ccxt_sandbox)
    if cfg.broker != "paper":
        logger.warning("BROKER=%r sconosciuto: uso il PaperBroker.", cfg.broker)
    return PaperBroker(initial_cash=cfg.initial_capital, fee_bps=cfg.fee_bps, slippage_bps=cfg.slippage_bps)
