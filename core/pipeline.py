"""
core/pipeline.py
================
I quattro passi del bot, separati (punto 9 del Piano, come l'Algorithm
Framework di QuantConnect LEAN): segnale -> `Target` -> `RiskManager` ->
`Sizer` -> `Executor`.

* `Target`: dove vuole stare la strategia su un simbolo (peso 0 = fuori, 1 = tutto dentro).
* `RiskManager.review`: può fermare gli ordini (`DataGuard`: dati di ripiego o vecchi) o, con
  le protezioni accese, `ProtectionRisk` (in una `ChainedRisk` dopo `DataGuard`) toglie un BUY o
  chiede l'uscita, con una nota che non sospende gli ordini.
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


class ChainedRisk:
    """
    Più controlli in fila (di norma `DataGuard`, poi `ProtectionRisk`): il target corretto da
    uno passa al successivo, le note si uniscono con «; ». Il primo che sospende gli ordini
    (`blocked`) ferma la catena: con dati di ripiego o vecchi le protezioni non guardano prezzi
    né equity (sarebbero quelli sbagliati) e non contano quella candela.
    """

    def __init__(self, *managers: RiskManager) -> None:
        self.managers = managers

    def review(self, target: Target | None, context: RiskContext) -> RiskDecision:
        notes: list[str] = []
        for manager in self.managers:
            decision = manager.review(target, context)
            if decision.note:
                notes.append(decision.note)
            if decision.blocked:
                return RiskDecision(decision.target, decision.blocked, "; ".join(notes) or None)
            target = decision.target
        return RiskDecision(target, None, "; ".join(notes) or None)


def find_protection(risk: Any) -> "ProtectionRisk | None":
    """La `ProtectionRisk` dentro `risk` (lei stessa o in una `ChainedRisk`), o None."""
    if isinstance(risk, ProtectionRisk):
        return risk
    for manager in getattr(risk, "managers", ()) if isinstance(risk, ChainedRisk) else ():
        found = find_protection(manager)
        if found is not None:
            return found
    return None


def _percent(name: str, value) -> float:
    """Percentuale in [0, 100): 0 = spenta. Altrimenti `ValueError` con il nome del parametro."""
    ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    if not (ok and math.isfinite(value) and 0 <= value < 100):
        raise ValueError(f"{name} deve essere un numero finito tra 0 (spento) e 100 (escluso), ricevuto {value!r}")
    return float(value)


_PAUSE_REASONS = ("drawdown", "loss")
# Pausa massima (RISK_COOLDOWN_BARS): oltre, è quasi certamente un refuso (10 000 candele orarie ≈ 14 mesi).
MAX_COOLDOWN_BARS = 10_000
# Motivo dello stop delle protezioni del bot (I7): diverso da "stop_loss" degli stop della strategia
# (dentro la candela, al livello), finisce sull'ordine e nello storico.
RISK_STOP_REASON = "risk_stop_loss"


class ProtectionRisk:
    """
    Protezioni del bot (voce 23 del Piano). Non sospendono mai gli ordini (`blocked` resta
    None, altrimenti conterebbero tra i cicli bloccati e manderebbero e-mail false): impediscono
    un BUY restituendo `target` None, o chiedono l'uscita con un target a peso 0, sempre con una
    `note` che dice perché.

    * **Drawdown** (`max_drawdown_pct` > 0): picco su `context.equity`; se l'equity scende del
      `max_drawdown_pct`% o più sotto il picco, pausa di `cooldown_bars` candele per i soli nuovi
      BUY (una posizione aperta non si vende, un segnale a 0 vende come sempre). Le candele si
      contano su `context.bar` distinte, non sui cicli: la pausa vale per la candela dell'evento
      e per le `cooldown_bars` candele dopo. Durante la pausa per drawdown il picco non si
      aggiorna; finita la pausa riparte dall'equity di quel momento. Un drawdown durante una pausa
      per perdita la trasforma in pausa per drawdown (vedi `_start_pause`): ogni pausa finisce.
    * **Chiusura in perdita** (`cooldown_bars` > 0): posizione passata da > 0 a 0 con equity
      sotto quella prima dell'acquisto (commissioni comprese) → stessa pausa (motivo "loss").
    * **Stop del bot** (`stop_loss_pct` > 0): con una posizione aperta e un segnale valutato, se il
      prezzo del ciclo è ≤ `entry_price`·(1 − stop_loss_pct/100) → target a peso 0 con reason
      "risk_stop_loss" (I7): l'uscita è un SELL normale, al prezzo di mercato del ciclo e con la
      commissione, e il motivo resta sull'ordine.
      Poi nessun rientro finché il segnale non torna a 0. (Lo stop del backtest a eventi è
      un'altra regola: dentro la candela, al livello.)

    Senza prezzo, equity o posizione (per esempio `/api/status`, che chiama `review(None, …)`)
    non cambia nulla. Lo stato va e viene da `to_state` / `load_state` (bot senza VM).
    """

    def __init__(self, max_drawdown_pct: float = 0.0, cooldown_bars: int = 0, stop_loss_pct: float = 0.0) -> None:
        self.max_drawdown_pct = _percent("max_drawdown_pct", max_drawdown_pct)
        self.stop_loss_pct = _percent("stop_loss_pct", stop_loss_pct)
        if isinstance(cooldown_bars, bool) or not isinstance(cooldown_bars, int) or \
                not 0 <= cooldown_bars <= MAX_COOLDOWN_BARS:
            raise ValueError(f"cooldown_bars deve essere un intero tra 0 e {MAX_COOLDOWN_BARS}, ricevuto {cooldown_bars!r}")
        if self.max_drawdown_pct > 0 and cooldown_bars < 1:
            raise ValueError("con max_drawdown_pct > 0 serve cooldown_bars ≥ 1 (la pausa dopo il drawdown)")
        self.cooldown_bars = cooldown_bars
        self._reset()

    def _reset(self) -> None:
        self.peak_equity: float | None = None
        self.pause_reason: str | None = None
        self.pause_bars_left = 0
        self.last_bar: str | None = None
        self.stopped_out = False
        self.was_long = False
        self.entry_equity: float | None = None
        self.last_equity: float | None = None
        self.last_note: str | None = None

    @classmethod
    def from_settings(cls, cfg: Any) -> "ProtectionRisk | None":
        """Protezioni della configurazione, o None se sono tutte spente (il bot di sempre)."""
        risk = cls(float(getattr(cfg, "risk_max_drawdown_pct", 0.0) or 0.0),
                   int(getattr(cfg, "risk_cooldown_bars", 0) or 0),
                   float(getattr(cfg, "risk_stop_loss_pct", 0.0) or 0.0))
        return risk if risk.enabled else None

    @property
    def enabled(self) -> bool:
        return self.max_drawdown_pct > 0 or self.cooldown_bars > 0 or self.stop_loss_pct > 0

    @property
    def paused(self) -> bool:
        return self.pause_reason is not None

    # ------------------------------------------------------------ Decisione
    def _start_pause(self, reason: str) -> None:
        """
        Pausa di `cooldown_bars` candele. Già in pausa: si allunga a `cooldown_bars`, e un drawdown
        trasforma una pausa «loss» in «drawdown» (picco fermo, poi riparte a fine pausa). Senza
        questo una pausa «loss» con l'equity sotto il picco si riallungava a ogni candela per sempre:
        il drawdown si ricontrollava, ma il picco non ripartiva mai. Così ogni pausa finisce: una
        «loss» diventa «drawdown» al massimo una volta, e la «drawdown» azzera il picco quando finisce.
        """
        if self.paused:
            self.pause_bars_left = max(self.pause_bars_left, self.cooldown_bars)
            if reason == "drawdown":
                self.pause_reason = "drawdown"
        else:
            self.pause_reason, self.pause_bars_left = reason, self.cooldown_bars

    def _drawdown(self, equity: float | None = None) -> float | None:
        equity = self.last_equity if equity is None else equity
        if self.peak_equity is None or equity is None or self.peak_equity <= 0:
            return None
        return max(0.0, (self.peak_equity - equity) / self.peak_equity * 100)

    def review(self, target: Target | None, context: RiskContext) -> RiskDecision:
        account = context.account
        price, equity = context.price, context.equity
        position = account.position if account is not None else None
        if not self.enabled or price is None or equity is None or position is None:
            return RiskDecision(target, None, None)
        notes: list[str] = []

        # 1. Candele della pausa: si conta una volta per candela chiusa nuova.
        bar = context.bar
        if bar is not None and bar != self.last_bar:
            if self.paused:
                if self.pause_bars_left == 0:
                    if self.pause_reason == "drawdown":
                        self.peak_equity = equity          # il picco riparte da qui
                    self.pause_reason = None
                else:
                    self.pause_bars_left -= 1
            self.last_bar = bar

        # 2. Ingresso e chiusura in perdita.
        long_now = position > 0
        if self.was_long and not long_now:
            if self.cooldown_bars > 0 and self.entry_equity is not None and equity < self.entry_equity:
                self._start_pause("loss")
                notes.append(f"pausa dopo una chiusura in perdita (equity {equity:.2f} sotto {self.entry_equity:.2f} "
                             f"prima dell'acquisto): niente nuovi BUY per {self.cooldown_bars} candele")
            self.entry_equity = None
        elif long_now and not self.was_long:
            self.entry_equity = self.last_equity if self.last_equity is not None else equity
        self.was_long = long_now

        # 3. Drawdown dal picco (non durante una pausa per drawdown).
        if self.max_drawdown_pct > 0 and self.pause_reason != "drawdown":
            self.peak_equity = equity if self.peak_equity is None else max(self.peak_equity, equity)
            dd = self._drawdown(equity)
            if dd is not None and dd >= self.max_drawdown_pct:
                self._start_pause("drawdown")
                notes.append(f"pausa per drawdown: {dd:.2f}% dal picco {self.peak_equity:.2f} (massimo "
                             f"{self.max_drawdown_pct:g}%): niente nuovi BUY per {self.cooldown_bars} candele")
        self.last_equity = equity

        # 4. Stop del bot e rientro dopo lo stop.
        entry = context.entry_price
        if target is not None:
            if self.stop_loss_pct > 0 and long_now and entry is not None and entry > 0:
                level = entry * (1 - self.stop_loss_pct / 100)
                if price <= level:
                    self.stopped_out = True
                    notes.append(f"stop loss: prezzo {price!r} ≤ {level!r} (ingresso {entry!r} − "
                                 f"{self.stop_loss_pct:g}%): vendita al prezzo di mercato")
                    target = Target(target.symbol, 0.0, RISK_STOP_REASON)
            if target.weight == 0 and target.reason != RISK_STOP_REASON:
                self.stopped_out = False           # il segnale è tornato a 0: rientro possibile
            elif target.weight > 0 and not long_now:
                if self.stopped_out:
                    notes.append("BUY non inviato: dopo lo stop si rientra solo quando il segnale torna a 0")
                    target = None
                elif self.paused:
                    why = "drawdown" if self.pause_reason == "drawdown" else "chiusura in perdita"
                    notes.append(f"BUY non inviato: pausa per {why}, ancora {self.pause_bars_left} candele "
                                 "dopo questa")
                    target = None

        note = "; ".join(notes) or None
        if note:
            self.last_note = note
        return RiskDecision(target, None, note)

    # ------------------------------------------------------------- Stato
    def status(self) -> dict:
        """Per `/api/status["risk"]` (formato I3): configurazione, picco, drawdown e pausa."""
        dd = self._drawdown()
        return {
            "max_drawdown_pct": self.max_drawdown_pct,
            "cooldown_bars": self.cooldown_bars,
            "stop_loss_pct": self.stop_loss_pct,
            "peak_equity": None if self.peak_equity is None else round(self.peak_equity, 2),
            "drawdown_pct": None if dd is None else round(dd, 2),
            "paused": self.paused,
            "pause_reason": self.pause_reason,
            "pause_bars_left": self.pause_bars_left if self.paused else 0,
            "stopped_out": self.stopped_out,
            "last_note": self.last_note,
        }

    def to_state(self) -> dict:
        """Stato serializzabile in JSON (status.json del bot senza VM, archivio facoltativo)."""
        return {"version": 1, "peak_equity": self.peak_equity, "pause_reason": self.pause_reason,
                "pause_bars_left": self.pause_bars_left, "last_bar": self.last_bar,
                "stopped_out": self.stopped_out, "was_long": self.was_long,
                "entry_equity": self.entry_equity, "last_equity": self.last_equity, "last_note": self.last_note}

    def load_state(self, state: Any) -> None:
        """
        Riprende lo stato di `to_state`. Uno stato non valido solleva `ValueError` e lascia lo
        stato com'era. Con la configurazione cambiata: pausa al massimo di `cooldown_bars` candele
        (nessuna se la pausa è spenta, o se è per drawdown e il drawdown è spento), niente
        «stop scattato» se lo stop è spento.
        """
        if not isinstance(state, dict) or state.get("version") != 1:
            raise ValueError(f"stato delle protezioni non valido: atteso un oggetto con version 1, "
                             f"ricevuto {str(state)[:80]!r}")

        def number(name):
            v = state.get(name)
            if v is None:
                return None
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"stato delle protezioni non valido: {name}={v!r}")
            return float(v)

        def flag(name):
            v = state.get(name, False)
            if not isinstance(v, bool):
                raise ValueError(f"stato delle protezioni non valido: {name}={v!r}")
            return v

        def text(name):
            v = state.get(name)
            if v is not None and not isinstance(v, str):
                raise ValueError(f"stato delle protezioni non valido: {name}={v!r}")
            return v

        reason = state.get("pause_reason")
        if reason is not None and reason not in _PAUSE_REASONS:
            raise ValueError(f"stato delle protezioni non valido: pause_reason={reason!r}")
        left = state.get("pause_bars_left", 0)
        if isinstance(left, bool) or not isinstance(left, int) or left < 0:
            raise ValueError(f"stato delle protezioni non valido: pause_bars_left={left!r}")
        values = dict(peak_equity=number("peak_equity"), entry_equity=number("entry_equity"),
                      last_equity=number("last_equity"), last_bar=text("last_bar"), last_note=text("last_note"),
                      stopped_out=flag("stopped_out"), was_long=flag("was_long"))
        # Tutto valido: si applica.
        for k, v in values.items():
            setattr(self, k, v)
        self.pause_reason, self.pause_bars_left = reason, (left if reason is not None else 0)
        if self.cooldown_bars == 0 or (reason == "drawdown" and self.max_drawdown_pct == 0):
            self.pause_reason, self.pause_bars_left = None, 0
        self.pause_bars_left = min(self.pause_bars_left, self.cooldown_bars)
        if self.stop_loss_pct == 0:
            self.stopped_out = False


# ----------------------------------------- Filtro del consenso tecnico (voce 42, contratto I20)
# RATING_FILTER: off (predefinito, nessun download) | not_sell (BUY solo se il consenso 1d non è
# «vendita» né «vendita forte») | buy (BUY solo con «acquisto» o «acquisto forte»). Agisce solo sui
# nuovi BUY: vendite, stop e `review(None, …)` di /api/status passano senza chiamare il provider.
# Consenso non disponibile (errore, dati di ripiego, dati insufficienti) → niente BUY (regola prudente).
# Un BUY negato è un `RiskDecision(None, None, nota)`: «saltato» con la nota, mai un blocco degli ordini.
# Il motore lo chiama fuori dalla catena del rischio, per ultimo, solo per un BUY che partirebbe davvero
# (dopo il blocco per la qualità delle candele e l'attesa dell'incrocio): altrimenti nessun download e
# nessun `signal["rating_filter"]`. Nella nota il saldo ha 3 decimali con il segno (−0,238; +0,095; 0,000):
# con al massimo 21 votanti così non si confonde mai con le soglie ±0,1 e ±0,5.
#
# `/api/status["rating_filter"]` (null con il filtro spento)::
#
#     {"mode": "not_sell" | "buy", "timeframe": "1d",
#      "last": {"label", "label_text", "score", "bar", "data_source", "checked_at"} | null,
#      "last_note": str | null,     # ultima nota di un BUY negato
#      "error": str | null}         # perché l'ultimo consenso non era disponibile (null se lo era)
#
# `signal["rating_filter"]` (solo nei cicli in cui il filtro ha valutato un BUY)::
#
#     {"label", "score", "bar", "allowed": bool}
RATING_FILTER_MODES = ("off", "not_sell", "buy")
RATING_FILTER_TIMEFRAME = "1d"
RATING_FILTER_DENIED = "BUY non inviato: consenso tecnico 1d «{label_text}» (saldo {score}) con RATING_FILTER={mode}"
RATING_FILTER_UNAVAILABLE = ("BUY non inviato: consenso tecnico 1d non disponibile ({reason}) "
                             "con RATING_FILTER={mode}")
# Etichette ammesse per un BUY in ogni modalità.
_RATING_ALLOWED = {"not_sell": ("strong_buy", "buy", "neutral"), "buy": ("strong_buy", "buy")}


def _score_text(score) -> str:
    """Saldo con due decimali alla italiana e segno: +0,33, −0,24, 0,00."""
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
        return "n.d."
    text = f"{abs(score):.2f}".replace(".", ",")
    if text == "0,00":
        return text
    return ("−" if score < 0 else "+") + text


class RatingFilter:
    """
    Filtro del consenso tecnico giornaliero (RATING_FILTER, voce 42). `provider()` restituisce il
    consenso 1d (`{"label", "label_text", "score", "bar", "data_source", "checked_at", "reason"?}`)
    o solleva se non è disponibile; lo chiama solo per un BUY dovuto (target con peso > 0 e
    posizione nota e ≤ 0). Ogni altro caso passa così com'è senza chiamarlo: vendite, stop del
    bot, posizione aperta, `review(None, …)` di /api/status. Consenso senza etichetta (dati
    insufficienti) o errore del provider = non disponibile = niente BUY (regola prudente).
    Un BUY negato è `RiskDecision(None, None, nota)`: mai `blocked`, quindi non conta tra i cicli
    con gli ordini sospesi.

    `last_check` è l'esito dell'ultima valutazione ({"label", "score", "bar", "allowed"}); il motore
    lo azzera prima di ogni ciclo e lo mette in `signal["rating_filter"]` se il filtro ha valutato.
    """

    timeframe = RATING_FILTER_TIMEFRAME

    def __init__(self, mode: str, provider: Callable[[], dict]) -> None:
        if mode not in _RATING_ALLOWED:
            raise ValueError(f"modalità del filtro del consenso non valida: {mode!r} (attese not_sell o buy)")
        self.mode = mode
        self.provider = provider
        self.last: dict | None = None
        self.last_note: str | None = None
        self.error: str | None = None
        self.last_check: dict | None = None

    def review(self, target: Target | None, context: RiskContext) -> RiskDecision:
        account = context.account
        position = account.position if account is not None else None
        if target is None or target.weight <= 0 or position is None or position > 0:
            return RiskDecision(target, None, None)
        try:
            rating = dict(self.provider())
        except Exception as exc:          # rete, dati di ripiego, bug: consenso non disponibile
            rating, reason = None, f"{type(exc).__name__}: {str(exc)[:200]}"
        else:
            self.last = {k: rating.get(k) for k in ("label", "label_text", "score", "bar", "data_source",
                                                     "checked_at")}
            reason = None if rating.get("label") else (rating.get("reason") or rating.get("label_text")
                                                       or "consenso senza etichetta")
        label = rating.get("label") if rating else None
        allowed = reason is None and label in _RATING_ALLOWED[self.mode]
        self.error = reason
        self.last_check = {"label": label, "score": rating.get("score") if rating else None,
                           "bar": rating.get("bar") if rating else None, "allowed": allowed}
        if allowed:
            return RiskDecision(target, None, None)
        if reason is not None:
            note = RATING_FILTER_UNAVAILABLE.format(reason=reason, mode=self.mode)
        else:
            note = RATING_FILTER_DENIED.format(label_text=rating.get("label_text") or label,
                                               score=_score_text(rating.get("score")), mode=self.mode)
        self.last_note = note
        return RiskDecision(None, None, note)

    def status(self) -> dict:
        """Per `/api/status["rating_filter"]` (contratto I20)."""
        return {"mode": self.mode, "timeframe": self.timeframe, "last": self.last, "last_note": self.last_note,
                "error": self.error}


def find_rating_filter(risk: Any) -> "RatingFilter | None":
    """Il `RatingFilter` dentro `risk` (lui stesso o in una `ChainedRisk`), o None."""
    if isinstance(risk, RatingFilter):
        return risk
    for manager in getattr(risk, "managers", ()) if isinstance(risk, ChainedRisk) else ():
        found = find_rating_filter(manager)
        if found is not None:
            return found
    return None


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
        if order.status != _REJECTED and intent.reason == RISK_STOP_REASON \
                and getattr(order, "reason", None) is None:
            # Stop delle protezioni del bot (I7): il motivo resta sull'ordine eseguito (broker.json,
            # archivio, equity.csv). Solo questo: le uscite della strategia nel backtest a eventi
            # (stop_loss, take_profit, trailing_stop) registrano il motivo da sé, e gli ordini del
            # segnale restano come sempre, senza motivo; quello di un rifiuto non si tocca.
            order.reason = intent.reason
        if key is not None:
            self.last_rejection = key if order.status == _REJECTED else None
        return order
