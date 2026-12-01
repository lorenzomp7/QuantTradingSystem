"""
core/pipeline.py
================
I quattro passi del bot, separati (punto 9 del Piano, come l'Algorithm
Framework di QuantConnect LEAN): segnale -> `Target` -> `RiskManager` ->
`Sizer` -> `Executor`.

* `Target`: dove vuole stare la strategia su un simbolo (peso 0 = fuori, 1 = tutto dentro).
* `RiskManager.review`: può fermare gli ordini (oggi solo `DataGuard`: dati di ripiego o vecchi).
* `Sizer.size`: quanto comprare, da cassa e costi del conto (`AccountView`).
* `Executor.execute`: invia l'`OrderIntent` al broker con `place_order` e ricorda l'ultimo rifiuto.

Il modulo è puro: niente `config`, rete, orologio o FastAPI, e nessun import del
broker o del motore a livello di modulo. Così le stesse classi possono servire
anche a un backtest a eventi con orologio simulato. `TradingEngine.run_cycle`
(`core/engine.py`) le mette in fila.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Protocol

if TYPE_CHECKING:  # solo per i tipi: importarli davvero porterebbe con sé `config`
    from execution.broker import BaseBroker, Order
    from utils.data_fetcher import DataInfo

# = execution.broker.STATUS_REJECTED (un test lo controlla): non lo si importa per restare puri.
_REJECTED = "rejected"

# Passi al massimo per far entrare un BUY nella cassa: ne bastano uno o due (arrotondamenti).
_MAX_FIT_STEPS = 100


# ----------------------------------------------------------------- Valori
@dataclass(frozen=True)
class Target:
    """Esposizione voluta su `symbol`: `weight` in [0, 1] (0 = fuori mercato, 1 = tutto dentro)."""

    symbol: str
    weight: float
    reason: str = "signal"

    def __post_init__(self) -> None:
        w = self.weight
        if isinstance(w, bool) or not isinstance(w, (int, float)) or not (math.isfinite(w) and 0 <= w <= 1):
            raise ValueError(f"Peso del target non valido: {w!r} (atteso un numero tra 0 e 1)")


def target_from_signal(symbol: str, signal) -> Target:
    """Segnale della strategia (1 = long, 0 = flat) -> `Target`. Altri valori: `ValueError`."""
    if signal == 1:
        return Target(symbol, 1.0)
    if signal == 0:
        return Target(symbol, 0.0)
    raise ValueError(f"Segnale non valido per {symbol}: {signal!r} (attesi 0 o 1)")


@dataclass(frozen=True)
class AccountView:
    """
    Quello che serve per dimensionare: cassa esatta e posizione (None se il
    broker non le espone o se non sono state lette), costi del broker.
    """

    cash: float | None
    position: float | None
    fee_bps: float
    slippage_bps: float


def account_view(broker: Any, symbol: str, *, fee_bps: float, slippage_bps: float,
                 position: float | None = None, read_cash: bool = True,
                 read_position: bool = True) -> AccountView:
    """
    Vista del conto per `symbol`. La cassa è quella esatta del broker
    (`broker.cash`) se c'è: quella di `get_account()` è arrotondata a 2
    decimali e, arrotondata per eccesso, un BUY al 100% chiederebbe più del
    disponibile. Commissione e slippage sono quelli del broker; `fee_bps` e
    `slippage_bps` valgono solo se il broker non li ha.

    Con un broker vero ogni lettura è una richiesta di rete: `position` già
    nota evita `get_position`, e `read_cash=False` / `read_position=False`
    lasciano None ciò che non serve.
    """
    cash = getattr(broker, "cash", None) if read_cash else None
    if cash is None and read_cash:
        try:
            cash = float(broker.get_account()["cash"])
        except (NotImplementedError, KeyError):
            cash = None
    if position is None and read_position:
        position = broker.get_position(symbol)
    return AccountView(
        cash=cash,
        position=position,
        fee_bps=getattr(broker, "fee_bps", fee_bps),
        slippage_bps=getattr(broker, "slippage_bps", slippage_bps),
    )


@dataclass(frozen=True)
class OrderIntent:
    """Ordine deciso ma non ancora inviato. `reference_price` è il prezzo di mercato."""

    symbol: str
    side: str            # "BUY" | "SELL"
    quantity: float
    reference_price: float
    reason: str = "signal"


@dataclass(frozen=True)
class Sizing:
    """Esito del dimensionamento: l'ordine da inviare, oppure None e il motivo (`skipped`)."""

    intent: OrderIntent | None
    skipped: str | None = None


def exit_intent(target: Target, position: float, price: float) -> OrderIntent:
    """Uscita completa (target a peso 0 con posizione aperta): si vende tutto, long-only."""
    return OrderIntent(target.symbol, "SELL", position, price, target.reason)


# ---------------------------------------------------------- Dimensionamento
class Sizer(Protocol):
    # Facoltativo: False se il dimensionatore non usa la cassa (il motore allora non la legge).
    needs_cash: bool

    def size(self, target: Target, price: float, account: AccountView) -> Sizing:
        """Quantità da comprare per entrare in `target` al prezzo `price`."""
        ...


def fit_quantity(qty: float, fill: float, fee_bps: float, budget: float) -> float:
    """
    Riduce `qty` finché l'ordine entra in `budget` con lo stesso conto del
    PaperBroker (controvalore al prezzo eseguito `fill` più commissione).

    Ogni passo toglie un milionesimo; se la quantità è così grande che il
    risultato, arrotondato a 6 decimali, non scende (prezzi minuscoli: da 2^32
    in su lo scarto del float è vicino o sopra 1e-6), si passa al float
    precedente. Dopo `_MAX_FIT_STEPS` passi si rinuncia e si restituisce 0.0,
    mai un ciclo senza fine: chi chiama registra il motivo.
    """
    for _ in range(_MAX_FIT_STEPS):
        if qty <= 0:
            return 0.0
        notional = qty * fill
        if notional + notional * fee_bps / 10_000 <= budget:
            return qty
        nxt = round(qty - 1e-6, 6)
        qty = nxt if nxt < qty else math.nextafter(qty, 0.0)
    return 0.0


class PercentOfCashSizer:
    """
    Compra con `pct`% della cassa (limitata a 0-100), moltiplicata per il peso
    del target, al netto di commissione e slippage, arrotondando per difetto a
    6 decimali (`POSITION_SIZE_PCT`). `fit` è la funzione che fa entrare la
    quantità nel budget (di norma `fit_quantity`).
    """

    needs_cash = True

    def __init__(self, pct: float, fit: Callable[[float, float, float, float], float] | None = None) -> None:
        self.pct = pct
        self._fit = fit or fit_quantity

    def size(self, target: Target, price: float, account: AccountView) -> Sizing:
        cash = account.cash
        if cash is None:
            return Sizing(None, "BUY saltato: il broker non espone la liquidità disponibile")
        pct = min(max(self.pct, 0.0), 100.0) / 100
        # Il prezzo eseguito è price·(1 + slippage) e la commissione si paga su quello,
        # quindi un'unità costa price·(1 + s)·(1 + fee).
        fee_bps = account.fee_bps
        slip = account.slippage_bps / 10_000
        fill = price * (1 + slip)
        budget = cash * pct * target.weight
        qty = int(budget / (fill * (1 + fee_bps / 10_000)) * 1e6) / 1e6
        if qty <= 0:
            return Sizing(None, f"Liquidità insufficiente per comprare {target.symbol} @ {price!r}: "
                                f"disponibili {budget:.2f}")
        # Stesso conto del broker: se l'arrotondamento in virgola mobile sfora, si scende di poco.
        fitted = self._fit(qty, fill, fee_bps, budget)
        if fitted <= 0:
            return Sizing(None, f"BUY non dimensionabile: la quantità {qty!r} di {target.symbol} @ {fill!r} "
                                f"(fee {fee_bps} bps) non entra in {budget!r} dopo {_MAX_FIT_STEPS} riduzioni")
        return Sizing(OrderIntent(target.symbol, "BUY", fitted, price, target.reason))


class FixedQuantitySizer:
    """Compra sempre `quantity` unità, per il peso del target (`TRADE_QUANTITY`); la cassa non conta."""

    needs_cash = False

    def __init__(self, quantity: float) -> None:
        if not (isinstance(quantity, (int, float)) and not isinstance(quantity, bool)
                and math.isfinite(quantity) and quantity > 0):
            raise ValueError(f"Quantità fissa non valida: {quantity!r} (atteso un numero finito > 0)")
        self.quantity = quantity

    def size(self, target: Target, price: float, account: AccountView) -> Sizing:
        qty = self.quantity if target.weight == 1 else self.quantity * target.weight
        if qty <= 0:
            return Sizing(None, f"BUY saltato: quantità nulla per {target.symbol}")
        return Sizing(OrderIntent(target.symbol, "BUY", qty, price, target.reason))


def sizer_from_settings(cfg: Any, fit: Callable[[float, float, float, float], float] | None = None) -> Sizer:
    """Dimensionatore della configurazione: quantità fissa se `trade_quantity` > 0, altrimenti percentuale."""
    if cfg.trade_quantity > 0:
        return FixedQuantitySizer(cfg.trade_quantity)
    return PercentOfCashSizer(cfg.position_size_pct, fit=fit)


# ------------------------------------------------------------------ Rischio
@dataclass(frozen=True)
class RiskContext:
    """
    Ciò che il controllo del rischio può guardare: provenienza dei dati, prezzo, conto.

    Campi facoltativi (None se chi chiama non li conosce):
    * `bar`: data ISO della candela chiusa su cui si decide;
    * `equity`: cassa + posizione × prezzo, con i valori esatti del broker;
    * `entry_price`: prezzo eseguito del BUY che ha aperto la posizione (None se piatto).
    """

    data_info: "DataInfo | None" = None
    price: float | None = None
    account: AccountView | None = None
    bar: str | None = None
    equity: float | None = None
    entry_price: float | None = None


@dataclass(frozen=True)
class RiskDecision:
    """
    Target (eventualmente corretto) e, se gli ordini vanno fermati, il motivo.

    `blocked` sospende gli ordini (come `DataGuard`: conta nei cicli bloccati).
    `note` è solo un'informazione e NON sospende nulla: una protezione voluta
    (pausa, stop) che impedisce un BUY restituisce `target` None (o peso 0 per
    lo stop) più `note`, mai `blocked`.
    """

    target: Target | None
    blocked: str | None = None
    note: str | None = None


class RiskManager(Protocol):
    def review(self, target: Target | None, context: RiskContext) -> RiskDecision:
        """
        Target corretto e motivo del blocco. Deve accettare `target` None (segnale
        senza target) e un `context` con `price` e `account` None: `/api/status`
        lo chiama così per dire se gli ordini sono sospesi (se solleva, lo stato
        riporta «controllo non disponibile»).
        """
        ...


class NoRisk:
    """Nessun controllo: il target passa così com'è."""

    def review(self, target: Target | None, context: RiskContext) -> RiskDecision:
        return RiskDecision(target, None)


class DataGuard:
    """
    Niente ordini con dati di ripiego (mock al posto di Yahoo) o vecchi: la
    regola del punto 1 del Piano, `utils.data_fetcher.order_block_reason`. È
    l'unico controllo del bot. `check` sostituisce quella funzione (prove,
    orologio simulato); senza, la si importa qui, non a livello di modulo.
    """

    def __init__(self, check: Callable[["DataInfo"], str | None] | None = None) -> None:
        if check is None:
            from utils.data_fetcher import order_block_reason as check
        self._check = check

    def review(self, target: Target | None, context: RiskContext) -> RiskDecision:
        return RiskDecision(target, self._check(context.data_info))


# --------------------------------------------------------------- Esecuzione
def _not_lower(now, before) -> bool:
    """`now` >= `before` per numeri; due None (broker senza costi) contano come uguali."""
    if now is None and before is None:
        return True
    numbers = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (now, before))
    return numbers and now >= before


class Executor:
    """
    Invia gli `OrderIntent` al broker con `place_order` (un rifiuto è un ordine
    `rejected`, non un'eccezione) e ricorda l'ultimo BUY rifiutato come
    (lato, quantità, cassa del conto, prezzo di mercato, fee_bps, slippage_bps del
    broker): lo stesso ordine con la stessa cassa non si ripete a ogni ciclo, a meno
    che il prezzo o un costo siano scesi (allora potrebbe diventare pagabile). Una
    memoria senza prezzo o senza costi (stato salvato prima) fa riprovare il BUY una
    volta. Le vendite non toccano questa memoria.
    """

    def __init__(self, broker: "BaseBroker") -> None:
        self.broker = broker
        self.last_rejection: tuple | None = None

    def cash(self) -> float | None:
        """Cassa del conto come in `get_account()` (arrotondata): è quella della chiave del rifiuto."""
        try:
            return float(self.broker.get_account()["cash"])
        except (NotImplementedError, KeyError):
            return None

    def rejection_key(self, intent: OrderIntent) -> tuple:
        """
        (lato, quantità, cassa del conto, prezzo di mercato, fee_bps, slippage_bps): una
        lettura del conto, da riusare in `repeated` ed `execute`. I costi sono quelli del
        broker (None se non li espone).
        """
        return (intent.side, intent.quantity, self.cash(), intent.reference_price,
                getattr(self.broker, "fee_bps", None), getattr(self.broker, "slippage_bps", None))

    def repeated(self, intent: OrderIntent, key: tuple | None = None) -> str | None:
        """
        Motivo per non inviare `intent` (stesso BUY già rifiutato con la stessa cassa, a un
        prezzo e con costi non più alti di adesso), o None.
        """
        if intent.side == "BUY" and intent.quantity > 0:
            key = tuple(key if key is not None else self.rejection_key(intent))
            last = tuple(self.last_rejection or ())
            # Senza prezzo o costi (memoria di uno stato vecchio) non si sa se ora è pagabile: si riprova.
            if len(key) >= 6 and len(last) >= 6 and key[:3] == last[:3] and all(
                    _not_lower(now, before) for now, before in zip(key[3:6], last[3:6])):
                return (f"BUY non ripetuto: {intent.quantity} {intent.symbol} già rifiutato dal broker "
                        "con la stessa liquidità")
        return None

    def execute(self, intent: OrderIntent, *, key: tuple | None = None, timestamp: str | None = None) -> "Order":
        """Invia `intent`. Per un BUY `key` è la chiave del rifiuto già letta (altrimenti la si legge)."""
        if intent.side == "BUY" and key is None:
            key = self.rejection_key(intent)
        elif intent.side != "BUY":
            key = None
        order = self.broker.place_order(intent.symbol, intent.side, intent.quantity, intent.reference_price,
                                        timestamp=timestamp)
        if key is not None:
            self.last_rejection = key if order.status == _REJECTED else None
        return order
