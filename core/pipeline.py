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
* `Sizer.size`: quanto comprare, da cassa e costi del conto (`AccountView`) e, per chi la chiede
  (`VolatilitySizer`, contratto I19), dalla volatilità della candela del segnale (`MarketView`).
* `Executor.execute`: invia l'`OrderIntent` al broker con `place_order` e ricorda l'ultimo rifiuto.

Il modulo è puro: niente `config`, rete, orologio o FastAPI, e nessun import del
broker o del motore a livello di modulo. Così le stesse classi possono servire
anche a un backtest a eventi con orologio simulato. `TradingEngine.run_cycle`
(`core/engine.py`) le mette in fila.
"""

from __future__ import annotations

import math
import numbers
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Callable, Protocol

if TYPE_CHECKING:  # solo per i tipi: importarli davvero porterebbe con sé `config`
    from execution.broker import BaseBroker, Order
    from utils.data_fetcher import DataInfo

# = execution.broker.STATUS_REJECTED (un test lo controlla): non lo si importa per restare puri.
_REJECTED = "rejected"

# Passi al massimo per far entrare un BUY nella cassa: ne bastano uno o due (arrotondamenti).
_MAX_FIT_STEPS = 100

# ------------------------------------- Contratto I19 (giro 9, voce 39): dimensionamento per volatilità
# Quantità = cassa × risk_pct / 100 × peso / (atr_mult × ATR di Wilder della candela del segnale), al massimo
# la quota `cap_pct` della cassa (POSITION_SIZE_PCT), per difetto a 6 decimali. Limiti dei parametri e testi
# degli errori e dei BUY saltati: gli stessi per bot (SIZER_*), backtest a eventi, API e sito senza server.
VOLATILITY_MAX_RISK_PCT = 100.0        # risk_pct: numero finito, 0 < x <= 100
VOLATILITY_MAX_ATR_MULT = 100.0        # atr_mult: numero finito, 0 < x <= 100
VOLATILITY_MAX_ATR_WINDOW = 500        # atr_window: intero, 1 <= x <= 500
VOLATILITY_DEFAULTS = {"risk_pct": 1.0, "atr_mult": 2.0, "atr_window": 14}     # = Settings() senza variabili
VOLATILITY_MIN_QTY = 1e-6              # sotto questa quantità (6 decimali) il BUY salta
VOLATILITY_NUMBER_TEXT = "{name} deve essere un numero finito maggiore di 0 e al massimo {hi:g}, ricevuto {value!r}"
VOLATILITY_WINDOW_TEXT = "{name} deve essere un intero tra 1 e {hi}, ricevuto {value!r}"
VOLATILITY_COLUMNS_TEXT = "Il dimensionamento per volatilità richiede le colonne 'high', 'low' e 'close'."
VOLATILITY_ATR_MISSING_TEXT = ("BUY saltato: ATR({window}) di {symbol} non disponibile sulla candela del segnale "
                               "(servono almeno {window} candele con high, low e close)")
VOLATILITY_TOO_SMALL_TEXT = ("BUY saltato: con rischio {risk_pct:g}% e stop a {atr_mult:g} × ATR {atr!r} la "
                             "quantità di {symbol} è sotto 0,000001")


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


@dataclass(frozen=True)
class MarketView:
    """
    Volatilità della candela del segnale per il dimensionamento (contratto I19): `atr` = ATR di Wilder
    dell'ultima candela chiusa su cui si decide (None se non c'è o non è finito), `bar` = la sua data ISO.
    Mai la candela in formazione (bot) né quella d'esecuzione (backtest con `next_open`): niente look-ahead.
    """

    atr: float | None = None
    bar: str | None = None


def exit_intent(target: Target, position: float, price: float) -> OrderIntent:
    """Uscita completa (target a peso 0 con posizione aperta): si vende tutto, long-only."""
    return OrderIntent(target.symbol, "SELL", position, price, target.reason)


# ---------------------------------------------------------- Dimensionamento
class Sizer(Protocol):
    # Facoltativo: False se il dimensionatore non usa la cassa (il motore allora non la legge).
    needs_cash: bool

    def size(self, target: Target, price: float, account: AccountView,
             market: MarketView | None = None) -> Sizing:
        """
        Quantità da comprare per entrare in `target` al prezzo `price`. `market` (volatilità della candela
        del segnale) lo passa chi chiama solo se il dimensionatore ha `market_view` (`VolatilitySizer`): i
        dimensionatori a tre argomenti continuano a funzionare.
        """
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


_NO_CASH_TEXT = "BUY saltato: il broker non espone la liquidità disponibile"


def _cash_cap(cash: float, pct: float, target: Target, price: float,
              account: AccountView) -> tuple[float, float, float, float]:
    """
    (prezzo eseguito, fee_bps, budget, quantità massima non arrotondata) per la quota `pct`% della cassa
    (limitata a 0-100) per il peso del target. Il prezzo eseguito è price·(1 + slippage) e la commissione si
    paga su quello, quindi un'unità costa price·(1 + s)·(1 + fee).
    """
    share = min(max(pct, 0.0), 100.0) / 100
    fee_bps = account.fee_bps
    fill = price * (1 + account.slippage_bps / 10_000)
    budget = cash * share * target.weight
    return fill, fee_bps, budget, budget / (fill * (1 + fee_bps / 10_000))


def stop_distance(fill: float, *, strategy_stop_pct: float | None = None, risk_stop_pct: float | None = None,
                  atr: float | None = None, atr_mult: float | None = None) -> float | None:
    """
    Distanza dal prezzo d'ingresso `fill` al livello di stop più vicino (voce 98): il minimo fra lo stop della
    strategia (STOP_LOSS_PCT), lo stop delle protezioni (RISK_STOP_LOSS_PCT) e lo stop ATR del dimensionamento
    «volatility» (`atr_mult` × `atr`), contando solo quelli accesi (> 0 e finiti). None se non ce n'è nessuno.
    """
    found = []
    for pct in (strategy_stop_pct, risk_stop_pct):
        if _real_number(pct) and math.isfinite(pct) and pct > 0:
            found.append(fill * pct / 100)
    if _real_number(atr) and _real_number(atr_mult) and math.isfinite(atr) and math.isfinite(atr_mult):
        if atr > 0 and atr_mult > 0:
            found.append(atr * atr_mult)
    return min(found) if found else None


def _no_liquidity(target: Target, price: float, budget: float) -> str:
    return f"Liquidità insufficiente per comprare {target.symbol} @ {price!r}: disponibili {budget:.2f}"


def _fitted(fit, target: Target, price: float, qty: float, fill: float, fee_bps: float, budget: float) -> Sizing:
    """Stesso conto del broker: se l'arrotondamento in virgola mobile sfora il budget, si scende di poco."""
    fitted = fit(qty, fill, fee_bps, budget)
    if fitted <= 0:
        return Sizing(None, f"BUY non dimensionabile: la quantità {qty!r} di {target.symbol} @ {fill!r} "
                            f"(fee {fee_bps} bps) non entra in {budget!r} dopo {_MAX_FIT_STEPS} riduzioni")
    return Sizing(OrderIntent(target.symbol, "BUY", fitted, price, target.reason))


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

    def size(self, target: Target, price: float, account: AccountView,
             market: MarketView | None = None) -> Sizing:
        # `market` non serve: la quota della cassa non dipende dalla volatilità.
        cash = account.cash
        if cash is None:
            return Sizing(None, _NO_CASH_TEXT)
        fill, fee_bps, budget, cap_qty = _cash_cap(cash, self.pct, target, price, account)
        qty = int(cap_qty * 1e6) / 1e6
        if qty <= 0:
            return Sizing(None, _no_liquidity(target, price, budget))
        return _fitted(self._fit, target, price, qty, fill, fee_bps, budget)


class FixedQuantitySizer:
    """Compra sempre `quantity` unità, per il peso del target (`TRADE_QUANTITY`); la cassa non conta."""

    needs_cash = False

    def __init__(self, quantity: float) -> None:
        if not (isinstance(quantity, (int, float)) and not isinstance(quantity, bool)
                and math.isfinite(quantity) and quantity > 0):
            raise ValueError(f"Quantità fissa non valida: {quantity!r} (atteso un numero finito > 0)")
        self.quantity = quantity

    def size(self, target: Target, price: float, account: AccountView,
             market: MarketView | None = None) -> Sizing:
        qty = self.quantity if target.weight == 1 else self.quantity * target.weight
        if qty <= 0:
            return Sizing(None, f"BUY saltato: quantità nulla per {target.symbol}")
        return Sizing(OrderIntent(target.symbol, "BUY", qty, price, target.reason))


def _real_number(value) -> bool:
    """Numero reale (anche NumPy), non booleano né testo."""
    return isinstance(value, numbers.Real) and not isinstance(value, bool) and type(value).__name__ != "bool_"


def check_volatility_number(name: str, value, hi: float) -> float:
    """`value` finito, 0 < value <= hi; altrimenti `ValueError` con VOLATILITY_NUMBER_TEXT e il nome."""
    ok = _real_number(value)
    if ok:
        try:
            ok = math.isfinite(value) and 0 < value <= hi
        except (OverflowError, TypeError):
            ok = False
    if not ok:
        raise ValueError(VOLATILITY_NUMBER_TEXT.format(name=name, hi=hi, value=value))
    return float(value)


def check_volatility_window(name: str, value, hi: int = VOLATILITY_MAX_ATR_WINDOW) -> int:
    """Intero (anche NumPy) in [1, hi], niente booleani né decimali (14.0 compreso); altrimenti `ValueError`."""
    ok = isinstance(value, numbers.Integral) and not isinstance(value, bool) and type(value).__name__ != "bool_"
    if not (ok and 1 <= value <= hi):
        raise ValueError(VOLATILITY_WINDOW_TEXT.format(name=name, hi=hi, value=value))
    return int(value)


class VolatilitySizer:
    """
    Rischio fisso per trade (voce 39, contratto I19; `SIZER=volatility`): a ogni BUY si rischia `risk_pct`%
    della cassa con uno stop teorico a `atr_mult` × ATR di Wilder (`atr_window` candele) della candela del
    segnale, quindi

        quantità = cassa × risk_pct / 100 × peso / (atr_mult × ATR)

    al massimo la quota `cap_pct`% della cassa (POSITION_SIZE_PCT, limitata a 0-100 come in
    `PercentOfCashSizer`), al netto di commissione e slippage, per difetto a 6 decimali. È la regola dello
    stop su multipli dell'ATR (per esempio la guida di Plus500 sul posizionamento dello stop con l'ATR) unita
    al dimensionamento per rischio (TradeTracer: quota del portafoglio a rischio diviso la distanza dello
    stop, arrotondata per difetto); formula e codice scritti qui da zero.

    Il capitale del rischio è la cassa: il BUY parte solo da posizione nulla, quando la cassa è l'equity. Lo
    stop è solo teorico (serve a dimensionare): il bot non lo piazza e il backtest non lo applica.

    L'ATR arriva in `market` (`MarketView`): il bot lo calcola sulle candele chiuse (`market_view`) e il
    backtest a eventi sulla candela del segnale (`atr_series` sulla serie intera, letta alla barra del
    segnale); senza ATR (meno di `atr_window` candele, NaN, negativo o infinito) il BUY salta con il motivo.
    ATR = 0 (prezzi fermi): il rischio non limita, comanda il tetto. `fit` fa entrare la quantità nel budget
    (di norma `fit_quantity`).
    """

    needs_cash = True

    def __init__(self, risk_pct: float, atr_mult: float, atr_window: int, cap_pct: float,
                 fit: Callable[[float, float, float, float], float] | None = None) -> None:
        self.risk_pct = check_volatility_number("risk_pct", risk_pct, VOLATILITY_MAX_RISK_PCT)
        self.atr_mult = check_volatility_number("atr_mult", atr_mult, VOLATILITY_MAX_ATR_MULT)
        self.atr_window = check_volatility_window("atr_window", atr_window)
        ok = _real_number(cap_pct)
        if ok:
            try:
                ok = math.isfinite(cap_pct)
            except (OverflowError, TypeError):
                ok = False
        if not ok:
            raise ValueError(f"cap_pct deve essere un numero finito, ricevuto {cap_pct!r}")
        self.cap_pct = min(max(float(cap_pct), 0.0), 100.0)
        self._fit = fit or fit_quantity

    def atr_series(self, frame) -> "Any":
        """ATR di Wilder (`strategy.indicators.atr`) su tutta la serie passata; servono high, low e close."""
        if not {"high", "low", "close"} <= set(frame.columns):
            raise ValueError(VOLATILITY_COLUMNS_TEXT)
        from strategy.indicators import atr            # qui: il modulo resta puro e leggero da importare

        return atr(frame["high"], frame["low"], frame["close"], self.atr_window)

    def market_view(self, closed) -> MarketView:
        """Volatilità dell'ultima candela di `closed` (le candele chiuse del bot): niente look-ahead."""
        if not len(closed):
            return MarketView(None, None)
        last = float(self.atr_series(closed).iloc[-1])
        bar = closed.index[-1]
        return MarketView(last if math.isfinite(last) else None,
                          bar.isoformat() if hasattr(bar, "isoformat") else str(bar))

    def size(self, target: Target, price: float, account: AccountView,
             market: MarketView | None = None) -> Sizing:
        cash = account.cash
        if cash is None:
            return Sizing(None, _NO_CASH_TEXT)
        value = market.atr if market is not None else None
        ok = _real_number(value)
        if ok:
            ok = math.isfinite(value) and value >= 0
        if not ok:
            return Sizing(None, VOLATILITY_ATR_MISSING_TEXT.format(window=self.atr_window, symbol=target.symbol))
        fill, fee_bps, budget, cap_qty = _cash_cap(cash, self.cap_pct, target, price, account)
        stop = self.atr_mult * float(value)
        risk_qty = cash * self.risk_pct / 100 * target.weight / stop if stop > 0 else math.inf
        qty = int(min(cap_qty, risk_qty) * 1e6) / 1e6
        if qty <= 0:
            if cap_qty <= risk_qty:                    # comanda il tetto: manca la cassa, non è il rischio
                return Sizing(None, _no_liquidity(target, price, budget))
            return Sizing(None, VOLATILITY_TOO_SMALL_TEXT.format(risk_pct=self.risk_pct, atr_mult=self.atr_mult,
                                                                 atr=float(value), symbol=target.symbol))
        return _fitted(self._fit, target, price, qty, fill, fee_bps, budget)


def sizer_from_settings(cfg: Any, fit: Callable[[float, float, float, float], float] | None = None) -> Sizer:
    """
    Dimensionatore della configurazione (`SIZER`, `getattr` per configurazioni costruite a mano):
    `volatility` = `VolatilitySizer` (SIZER_RISK_PCT, SIZER_ATR_MULT, SIZER_ATR_WINDOW, tetto
    POSITION_SIZE_PCT); `fixed`, oppure `auto` (predefinito) con `trade_quantity` > 0 = quantità fissa;
    altrimenti quota della cassa (`auto` è il bot di sempre).
    """
    sizer = str(getattr(cfg, "sizer", "auto") or "auto")
    if sizer == "volatility":
        return VolatilitySizer(cfg.sizer_risk_pct, cfg.sizer_atr_mult, cfg.sizer_atr_window, cfg.position_size_pct,
                               fit=fit)
    if sizer == "fixed" or (sizer == "auto" and cfg.trade_quantity > 0):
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
# Motivi dei limiti della giornata (voce 86) e del budget di perdita del giorno (voce 98).
RISK_DAILY_LOSS_REASON = "risk_daily_loss"
RISK_DAILY_PROFIT_REASON = "risk_daily_profit"
RISK_DAILY_BUDGET_REASON = "risk_daily_budget"
RISK_DAILY_REASONS = (RISK_DAILY_LOSS_REASON, RISK_DAILY_PROFIT_REASON)
_DAILY_HITS = {"loss": RISK_DAILY_LOSS_REASON, "profit": RISK_DAILY_PROFIT_REASON}
_PCT_EPS = 1e-9             # tolleranza dei float sul confronto con i limiti della giornata (punti percentuali)
DAILY_BUDGET_NO_STOP_NOTE = "budget del giorno non calcolabile senza stop"
_BUDGET_EPS = 1e-9          # tolleranza dei float nel confronto con il limite (frazione dell'equity del giorno)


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
      Poi nessun rientro finché il segnale non torna a 0. (Lo stop dentro la candela, al livello,
      è lo stop della strategia, STOP_LOSS_PCT: `StrategyExits`, la regola del backtest.)
    * **Limiti della giornata** (`daily_loss_pct`, `daily_profit_pct` > 0; voce 86): risultato del giorno =
      equity attuale / equity al close della prima candela chiusa del giorno − 1 (giornata di
      `utils.market_calendar.session_day`: data UTC, o seduta della borsa del `calendar`). Raggiunto un limite
      (≥) con una posizione aperta → target a peso 0 con reason "risk_daily_loss" o "risk_daily_profit" (SELL al
      prezzo del ciclo); finché la giornata non cambia niente nuovi BUY. Con candele giornaliere non scatta mai.
      Se nello stesso ciclo scatta anche lo stop del bot, vince lo stop (`risk_stop_loss`). Con `stop_known`
      (c'è almeno uno stop, voce 98) un BUY fermato dalla perdita del giorno porta il motivo "risk_daily_budget".

    Senza prezzo, equity o posizione (per esempio `/api/status`, che chiama `review(None, …)`)
    non cambia nulla. Lo stato va e viene da `to_state` / `load_state` (bot senza VM).
    """

    def __init__(self, max_drawdown_pct: float = 0.0, cooldown_bars: int = 0, stop_loss_pct: float = 0.0,
                 daily_loss_pct: float = 0.0, daily_profit_pct: float = 0.0, calendar: str | None = None) -> None:
        self.max_drawdown_pct = _percent("max_drawdown_pct", max_drawdown_pct)
        self.stop_loss_pct = _percent("stop_loss_pct", stop_loss_pct)
        self.daily_loss_pct = _percent("daily_loss_pct", daily_loss_pct)
        self.daily_profit_pct = _percent("daily_profit_pct", daily_profit_pct)
        self.calendar = calendar                  # calendario di `utils.market_calendar.exchange_for` (None = data UTC)
        # Impostato da chi costruisce bot e backtest: c'è almeno uno stop acceso (STOP_LOSS_PCT, RISK_STOP_LOSS_PCT
        # o stop ATR del dimensionamento «volatility»), quindi il budget della voce 98 si può calcolare.
        self.stop_known = False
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
        self.day: str | None = None
        self.day_start_equity: float | None = None
        self.daily_hit: str | None = None          # None, "loss" o "profit": limite raggiunto in questa giornata
        self.daily_budget_note: str | None = None  # ultimo esito del budget del giorno (voce 98)

    @classmethod
    def from_settings(cls, cfg: Any) -> "ProtectionRisk | None":
        """Protezioni della configurazione, o None se sono tutte spente (il bot di sempre)."""
        risk = cls(float(getattr(cfg, "risk_max_drawdown_pct", 0.0) or 0.0),
                   int(getattr(cfg, "risk_cooldown_bars", 0) or 0),
                   float(getattr(cfg, "risk_stop_loss_pct", 0.0) or 0.0),
                   float(getattr(cfg, "risk_daily_loss_pct", 0.0) or 0.0),
                   float(getattr(cfg, "risk_daily_profit_pct", 0.0) or 0.0))
        if risk.daily_loss_pct > 0 or risk.daily_profit_pct > 0:
            from utils.market_calendar import exchange_for      # solo con un limite acceso (nel sito può mancare)
            risk.calendar = exchange_for(getattr(cfg, "symbol", None))
        return risk if risk.enabled else None

    @property
    def enabled(self) -> bool:
        return (self.max_drawdown_pct > 0 or self.cooldown_bars > 0 or self.stop_loss_pct > 0
                or self.daily_limits)

    @property
    def daily_limits(self) -> bool:
        return self.daily_loss_pct > 0 or self.daily_profit_pct > 0

    def _session_day(self, bar: str) -> str:
        try:
            from utils.market_calendar import session_day
        except ImportError:                                     # sito senza il modulo: data UTC
            return str(bar)[:10]
        return session_day(bar, self.calendar)

    def _day_return_pct(self) -> float | None:
        if self.day_start_equity is None or self.last_equity is None or self.day_start_equity <= 0:
            return None
        return (self.last_equity / self.day_start_equity - 1) * 100

    def _daily_check(self, bar: str | None, equity: float, notes: list) -> None:
        """Giornata, equity di riferimento e limiti: il primo limite raggiunto resta fino al cambio di giornata."""
        if not self.daily_limits or bar is None:
            return
        day = self._session_day(bar)
        if day != self.day:
            self.day, self.day_start_equity, self.daily_hit = day, equity, None
        if self.daily_hit is not None or not self.day_start_equity or self.day_start_equity <= 0:
            return
        result = (equity / self.day_start_equity - 1) * 100
        if self.daily_loss_pct > 0 and result <= -self.daily_loss_pct + _PCT_EPS:
            self.daily_hit = "loss"
            notes.append(f"limite giornaliero di perdita raggiunto ({RISK_DAILY_LOSS_REASON}): {result:.2f}% "
                         f"nella giornata {day} (limite {self.daily_loss_pct:g}%)")
        elif self.daily_profit_pct > 0 and result >= self.daily_profit_pct - _PCT_EPS:
            self.daily_hit = "profit"
            notes.append(f"limite giornaliero di guadagno raggiunto ({RISK_DAILY_PROFIT_REASON}): +{result:.2f}% "
                         f"nella giornata {day} (limite {self.daily_profit_pct:g}%)")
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
        self._daily_check(bar, equity, notes)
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
            if target is not None and self.daily_hit is not None:
                reason = _DAILY_HITS[self.daily_hit]
                if long_now and target.reason != RISK_STOP_REASON:
                    target = Target(target.symbol, 0.0, reason)       # vendita al prezzo del ciclo
                elif target.weight > 0 and not long_now:
                    if self.daily_hit == "loss" and self.stop_known:
                        reason = RISK_DAILY_BUDGET_REASON
                    notes.append(f"BUY non inviato ({reason}): limite giornaliero raggiunto, si riprende dalla "
                                 "prima candela della giornata dopo")
                    target = None

        note = "; ".join(notes) or None
        if note:
            self.last_note = note
        return RiskDecision(target, None, note)

    # ------------------------------------------------- Budget di perdita del giorno (voce 98)
    def daily_budget(self, intent: "OrderIntent", fill: float,
                     distance: float | None) -> "tuple[OrderIntent | None, str | None, str | None]":
        """
        Prima di un BUY, con `daily_loss_pct` acceso: perdita_giorno = max(0, 1 − equity / equity di inizio
        giornata), rischio_nuovo = quantità × `distance` / equity di inizio giornata (`distance` = distanza
        dello stop più vicino, `stop_distance`). Se la somma supera il limite la quantità scende finché ci sta
        (per difetto a 6 decimali, poi `fit_quantity` sul rischio); se resta 0 o sotto `VOLATILITY_MIN_QTY` il BUY
        salta con il motivo "risk_daily_budget". Senza stop (`distance` None) non si controlla e la nota lo dice.
        Restituisce (ordine o None, nota o None, motivo del salto o None); con il limite spento (o senza una
        giornata iniziata) l'ordine passa com'è. `fill` è il prezzo eseguito (con slippage) dell'ingresso.
        """
        if self.daily_loss_pct <= 0 or intent.side != "BUY":
            return intent, None, None
        if distance is None or not (math.isfinite(distance) and distance > 0):
            self.daily_budget_note = DAILY_BUDGET_NO_STOP_NOTE
            return intent, DAILY_BUDGET_NO_STOP_NOTE, None
        start, equity = self.day_start_equity, self.last_equity
        if start is None or equity is None or start <= 0:
            return intent, None, None
        limit = self.daily_loss_pct / 100
        lost = max(0.0, 1 - equity / start)
        new_risk = intent.quantity * distance / start
        if lost + new_risk <= limit + _BUDGET_EPS:
            self.daily_budget_note = None
            return intent, None, None
        room = (limit - lost) * start                                 # perdita ancora ammessa, in valuta
        qty = 0.0
        if room > 0:
            # Per difetto a 6 decimali, con la tolleranza dei float (0,4999999999999986 è 0,5); poi nel budget.
            qty = int(min(intent.quantity, room / distance) * 1e6 + 1e-6) / 1e6
            qty = fit_quantity(qty, distance, 0.0, room * (1 + 1e-9))
        text = (f"perdita del giorno {lost * 100:.2f}% + rischio del nuovo acquisto {new_risk * 100:.2f}% "
                f"oltre il limite {self.daily_loss_pct:g}%")
        if qty <= 0 or qty < VOLATILITY_MIN_QTY:
            note = f"BUY saltato ({RISK_DAILY_BUDGET_REASON}): {text}"
            self.daily_budget_note = note
            return None, note, RISK_DAILY_BUDGET_REASON
        note = (f"quantità ridotta da {intent.quantity:g} a {qty:g} ({RISK_DAILY_BUDGET_REASON}): {text}")
        self.daily_budget_note = note
        return replace(intent, quantity=qty), note, None

    # ------------------------------------------------------------- Stato
    def status(self) -> dict:
        """Per `/api/status["risk"]` (formato I3): configurazione, picco, drawdown e pausa."""
        dd = self._drawdown()
        out = {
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
        if self.daily_limits:
            # Solo con un limite acceso: spenti, le chiavi sono quelle di sempre (contratto I3).
            ret = self._day_return_pct()
            out.update({"daily_loss_pct": self.daily_loss_pct, "daily_profit_pct": self.daily_profit_pct,
                        "day": self.day, "day_start_equity": None if self.day_start_equity is None
                        else round(self.day_start_equity, 2),
                        "day_return_pct": None if ret is None else round(ret, 2), "daily_hit": self.daily_hit})
            if self.daily_loss_pct > 0:
                out["daily_budget"] = self.daily_budget_note
        return out

    def to_state(self) -> dict:
        """Stato serializzabile in JSON (status.json del bot senza VM, archivio facoltativo)."""
        out = {"version": 1, "peak_equity": self.peak_equity, "pause_reason": self.pause_reason,
               "pause_bars_left": self.pause_bars_left, "last_bar": self.last_bar,
               "stopped_out": self.stopped_out, "was_long": self.was_long,
               "entry_equity": self.entry_equity, "last_equity": self.last_equity, "last_note": self.last_note}
        if self.daily_limits:                       # chiavi facoltative: senza limiti lo stato è quello di prima
            out.update({"day": self.day, "day_start_equity": self.day_start_equity, "daily_hit": self.daily_hit})
        return out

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

        day, hit = text("day"), state.get("daily_hit")
        if hit is not None and hit not in _DAILY_HITS:
            raise ValueError(f"stato delle protezioni non valido: daily_hit={hit!r}")
        day_start = number("day_start_equity")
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
        # Giornata: solo con un limite acceso (e il blocco solo se è ancora acceso quel limite).
        if self.daily_limits:
            self.day, self.day_start_equity = day, day_start
            self.daily_hit = hit if (hit == "loss" and self.daily_loss_pct > 0) or \
                (hit == "profit" and self.daily_profit_pct > 0) else None
        else:
            self.day = self.day_start_equity = self.daily_hit = None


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
    """
    Saldo con tre decimali alla italiana e segno: +0,095, −0,238, 0,000. Con al massimo 21 votanti tre
    decimali non portano mai un saldo sulle soglie ±0,1 e ±0,5 (2/21 = 0,095 non appare come +0,10).
    """
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
        return "n.d."
    text = f"{abs(score):.3f}".replace(".", ",")
    if text == "0,000":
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
    con gli ordini sospesi. Ha la forma di un `RiskManager`, ma `TradingEngine` lo chiama fuori dalla
    catena del rischio, per ultimo, solo per un BUY che partirebbe davvero.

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
        if order.status != _REJECTED and intent.reason in _ORDER_REASONS \
                and getattr(order, "reason", None) is None:
            # Stop delle protezioni del bot (I7) e uscite della strategia (stop_loss, take_profit,
            # trailing_stop: bot e backtest a eventi, I23): il motivo resta sull'ordine eseguito
            # (broker.json, archivio, equity.csv). Gli ordini del segnale restano come sempre, senza
            # motivo; quello di un rifiuto non si tocca.
            order.reason = intent.reason
        if key is not None:
            self.last_rejection = key if order.status == _REJECTED else None
        return order


# ------------------------------------------------------- Uscite della strategia nel bot (voce 37b, I23)
BOT_EXIT_REASONS = ("stop_loss", "take_profit", "trailing_stop")
# Motivi che restano sull'ordine eseguito (`Executor.execute`): protezioni e uscite della strategia.
_ORDER_REASONS = (RISK_STOP_REASON,) + RISK_DAILY_REASONS + BOT_EXIT_REASONS
EXIT_BOT_RULE = ("Uscite della strategia nel bot: dalla candela chiusa dopo quella dell'acquisto, stessa regola del "
                 "backtest (gap all'apertura → all'open; stop e target nella stessa candela → stop; trailing dal "
                 "massimo delle candele precedenti); vendita al livello, come un ordine di stop già al broker.")
EXIT_REENTRY_TEXT = "BUY non inviato: dopo l'uscita per {reason} si rientra solo quando il segnale torna a 0"
_EXIT_STATE_VERSION = 1


@dataclass(frozen=True)
class ExitHit:
    """Uscita trovata: candela (ISO), prezzo di riferimento X (livello o open) e motivo."""

    bar: str
    price: float
    reason: str


@dataclass(frozen=True)
class ExitScan:
    """
    Esito di `StrategyExits.scan`: uscita (o None), picco del trailing dopo le candele controllate senza uscita
    (None senza trade), ultima candela controllata e barre ambigue decise con la regola prudente.
    """

    hit: ExitHit | None
    peak: float | None
    checked_through: str | None
    prudent: int


def _naive_ts(value):
    """Istante pandas in UTC senza fuso (come l'indice dei dati del bot)."""
    import pandas as pd

    ts = pd.Timestamp(value)
    return ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo is not None else ts


def _naive_index(index):
    """Indice di date in UTC senza fuso (`ValueError` se non sono date)."""
    import pandas as pd

    idx = pd.DatetimeIndex(index)
    return idx.tz_convert("UTC").tz_localize(None) if idx.tz is not None else idx


def _exit_words(reason: str | None) -> str:
    """Motivo in parole per i testi: stop loss, take profit, trailing stop."""
    return str(reason or "stop_loss").replace("_", " ")


class StrategyExits:
    """
    Stop loss, take profit e trailing stop della strategia nel bot (`EXIT_BOT_RULE`), con la stessa funzione per
    barra del backtest (`strategy.quant_model._bar_exit`) e gli stessi open/massimi/minimi (`exit_bars`): è il
    percorso `execution="close"` del backtest a eventi (`backtest/event_driven.py`).

    * Si controllano solo le candele **chiuse** dopo quella dell'acquisto (`entry_bar`, la riga del prezzo del BUY,
      che può essere in formazione) e dopo `checked_through`, in ordine, con il gap all'apertura e senza lente:
      una candela che tocca stop e target va sullo stop e si conta in `prudent_bars`.
    * Livelli dal prezzo eseguito del BUY; picco del trailing = massimo del prezzo d'ingresso e dei massimi delle
      candele già controllate (il massimo di una candela conta dalla candela dopo).
    * Dopo un'uscita `stopped` resta vero finché il segnale non torna a 0 su dati veri (`signal_flat`).

    `scan` è puro; lo stato cambia solo con `commit` (nessuna uscita), `commit_exit` (uscita eseguita), `flat`,
    `signal_flat`, `open_trade`, `rebuild` e `load_state`. Lo stato (`to_state`, versione 1) viaggia nel segnale
    del bot (`last_signal["strategy_exit"]["state"]`): status.json di tools/bot_once.py e archivio SQLite.
    """

    def __init__(self, stop_loss_pct: float | None = None, take_profit_pct: float | None = None,
                 trailing_pct: float | None = None) -> None:
        from strategy.quant_model import check_exit_level

        self.stop_loss_pct = check_exit_level("stop_loss_pct", stop_loss_pct)
        self.take_profit_pct = check_exit_level("take_profit_pct", take_profit_pct)
        self.trailing_pct = check_exit_level("trailing_pct", trailing_pct)
        # Frazioni come nel backtest a eventi (pct / 100): stessi livelli al bit.
        self._sl, self._tp, self._tr = (None if v is None else v / 100
                                        for v in (self.stop_loss_pct, self.take_profit_pct, self.trailing_pct))
        self.trade: dict | None = None
        self._stopped = False
        self.last_exit: dict | None = None
        self.prudent_bars = 0
        self.note: str | None = None

    @classmethod
    def from_params(cls, params) -> "StrategyExits | None":
        """Uscite dei parametri della strategia, o None se sono tutte spente (`exit_levels` vuoto)."""
        from strategy.quant_model import exit_levels

        levels = exit_levels(params)
        return cls(**levels) if levels else None

    @property
    def enabled(self) -> bool:
        return any(v is not None for v in (self._sl, self._tp, self._tr))

    @property
    def stopped(self) -> bool:
        return self._stopped

    # ------------------------------------------------------------ Trade
    def _levels(self, entry_price: float) -> tuple:
        stop = entry_price * (1 - self._sl) if self._sl is not None else None
        target = entry_price * (1 + self._tp) if self._tp is not None else None
        return stop, target

    def open_trade(self, *, entry_bar: str, entry_price: float, order_id: str) -> None:
        """BUY eseguito: livelli da `entry_price`, controllo dalla candela chiusa dopo `entry_bar`."""
        self.trade = {"entry_order_id": str(order_id), "entry_bar": str(entry_bar), "entry_price": float(entry_price),
                      "peak": float(entry_price), "checked_through": None, "rebuilt": False}
        self.note = None

    def rebuild(self, *, entry_price: float, order_id: str, bars, entry_time: str | None = None) -> None:
        """
        Stato mancante, illeggibile o di un altro ordine con una posizione aperta: il controllo parte dalla candela
        chiusa dopo l'ultima di `bars` (mai uscite retroattive su candele vecchie); picco = massimo di
        `entry_price` e dei massimi delle candele di `bars` iniziate dopo l'ora dell'ordine `entry_time` (solo
        `entry_price` se non si conosce). `entry_bar` = ultima candela iniziata non dopo l'ordine (None se non c'è).
        """
        import numpy as np

        entry_price = float(entry_price)
        index = _naive_index(bars.index)
        checked = index[-1].isoformat() if len(index) else None
        peak, entry_bar = entry_price, None
        when = None
        if entry_time is not None:
            try:
                when = _naive_ts(entry_time)
            except (TypeError, ValueError):
                when = None
        if when is not None and len(index):
            highs = bars["high"].to_numpy(dtype=float) if "high" in bars.columns else \
                bars["close"].to_numpy(dtype=float)
            cut = int(index.searchsorted(when, side="right"))     # candele iniziate dopo l'ordine: da `cut`
            if cut > 0:
                entry_bar = index[cut - 1].isoformat()
            vals = highs[cut:]
            vals = vals[np.isfinite(vals)]
            if len(vals):
                peak = max(peak, float(vals.max()))
        self.trade = {"entry_order_id": str(order_id), "entry_bar": entry_bar, "entry_price": entry_price,
                      "peak": peak, "checked_through": checked, "rebuilt": True}
        self.note = (f"stato delle uscite ricostruito per l'ordine {order_id}: controllo dalla candela chiusa dopo "
                     f"{checked}, picco del trailing dai massimi disponibili dopo l'acquisto")

    def scan(self, bars) -> ExitScan:
        """
        Controlla le candele chiuse `bars` (indice crescente, colonne close e, se ci sono, open/high/low) dopo la
        candela d'acquisto e dopo `checked_through`, fermandosi alla prima uscita. Non cambia lo stato.
        """
        import numpy as np

        from strategy.quant_model import _bar_exit, exit_bars

        trade = self.trade
        if trade is None:
            return ExitScan(None, None, None, 0)
        peak, checked, prudent = float(trade["peak"]), trade["checked_through"], 0
        if not len(bars):
            return ExitScan(None, peak, checked, 0)
        marks = [trade[k] for k in ("entry_bar", "checked_through") if trade.get(k) is not None]
        index = _naive_index(bars.index)
        n = len(index)
        if not marks:
            # Né candela d'acquisto né candele già controllate (stato ricostruito senza candele chiuse): non si sa
            # quali candele vengono dopo l'acquisto, quindi nessun controllo; si riparte dalla candela dopo l'ultima
            # di `bars`. Mai uscite retroattive.
            return ExitScan(None, peak, index[-1].isoformat(), 0)
        after = max(_naive_ts(m) for m in marks)
        first = int(index.searchsorted(after, side="right"))

        def column(name):
            return bars[name].to_numpy(dtype=float) if name in bars.columns else np.full(n, np.nan)

        close = bars["close"].to_numpy(dtype=float)
        opens, high, low = exit_bars(close, bars["open"].to_numpy(dtype=float) if "open" in bars.columns else None,
                                     column("high"), column("low"))
        stop_fixed, target = self._levels(float(trade["entry_price"]))
        for i in range(first, n):
            trail = peak * (1 - self._tr) if self._tr is not None else None
            hit, lens_state = _bar_exit(opens[i], high[i], low[i], stop_fixed, trail, target, gap=True, cap=False,
                                        lens_bar=None, peak=peak if self._tr is not None else None)
            if lens_state == "unresolved":
                prudent += 1
            checked = index[i].isoformat()
            if hit is not None:
                return ExitScan(ExitHit(checked, float(hit[0]), str(hit[1])), float(peak), checked, prudent)
            peak = max(peak, float(high[i]))
        return ExitScan(None, float(peak), checked, prudent)

    def commit(self, scan: ExitScan) -> None:
        """Nessuna uscita: avanzano picco, ultima candela controllata e barre prudenti."""
        if self.trade is None or scan.hit is not None:
            return
        if scan.peak is not None:
            self.trade["peak"] = float(scan.peak)
        self.trade["checked_through"] = scan.checked_through
        self.prudent_bars += int(scan.prudent)

    def commit_exit(self, scan: ExitScan, order) -> None:
        """Uscita eseguita (`order`, il SELL): trade chiuso, `stopped` vero, `last_exit` scritto."""
        hit = scan.hit
        self.prudent_bars += int(scan.prudent)
        self.last_exit = {"bar": hit.bar, "reason": hit.reason, "level_price": float(hit.price),
                          "fill_price": float(getattr(order, "price", hit.price)),
                          "order_id": getattr(order, "id", None), "at": getattr(order, "timestamp", None)}
        self.trade = None
        self._stopped = True
        self.note = None

    def flat(self) -> None:
        """Posizione a 0 per altri motivi (segnale, protezioni, a mano): trade chiuso, `stopped` invariato."""
        self.trade = None

    def signal_flat(self) -> None:
        """Segnale a 0 su dati veri: rientro di nuovo possibile."""
        self._stopped = False

    def reentry_text(self) -> str:
        return EXIT_REENTRY_TEXT.format(reason=_exit_words((self.last_exit or {}).get("reason")))

    # ------------------------------------------------------------ Stato
    def to_state(self) -> dict:
        return {"version": _EXIT_STATE_VERSION, "trade": dict(self.trade) if self.trade is not None else None,
                "stopped": self._stopped, "last_exit": dict(self.last_exit) if self.last_exit is not None else None,
                "prudent_bars": self.prudent_bars}

    def load_state(self, state: Any) -> None:
        """Riprende lo stato di `to_state`; uno stato non valido solleva `ValueError` e non cambia nulla."""
        def bad(what):
            return ValueError(f"stato delle uscite della strategia non valido: {what}")

        if not isinstance(state, dict) or state.get("version") != _EXIT_STATE_VERSION:
            raise bad(f"atteso un oggetto con version {_EXIT_STATE_VERSION}, ricevuto {str(state)[:80]!r}")

        def number(obj, name, positive=False, optional=False):
            v = obj.get(name)
            if v is None and optional:
                return None
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or \
                    (positive and v <= 0):
                raise bad(f"{name}={v!r}")
            return float(v)

        def text(obj, name, optional=True):
            v = obj.get(name)
            if (v is None and optional) or isinstance(v, str):
                return v
            raise bad(f"{name}={v!r}")

        trade = state.get("trade")
        if trade is not None:
            if not isinstance(trade, dict):
                raise bad(f"trade={trade!r}")
            rebuilt = trade.get("rebuilt", False)
            if not isinstance(rebuilt, bool):
                raise bad(f"rebuilt={rebuilt!r}")
            trade = {"entry_order_id": text(trade, "entry_order_id", optional=False),
                     "entry_bar": text(trade, "entry_bar"),
                     "entry_price": number(trade, "entry_price", positive=True),
                     "peak": number(trade, "peak", positive=True),
                     "checked_through": text(trade, "checked_through"), "rebuilt": rebuilt}
            for name in ("entry_bar", "checked_through"):
                if trade[name] is not None:
                    try:
                        _naive_ts(trade[name])
                    except (TypeError, ValueError) as exc:
                        raise bad(f"{name}={trade[name]!r}") from exc
        stopped = state.get("stopped", False)
        if not isinstance(stopped, bool):
            raise bad(f"stopped={stopped!r}")
        last = state.get("last_exit")
        if last is not None:
            if not isinstance(last, dict) or last.get("reason") not in BOT_EXIT_REASONS:
                raise bad(f"last_exit={str(last)[:80]!r}")
            last = {"bar": text(last, "bar"), "reason": last["reason"],
                    "level_price": number(last, "level_price", optional=True),
                    "fill_price": number(last, "fill_price", optional=True),
                    "order_id": text(last, "order_id"), "at": text(last, "at")}
        prudent = state.get("prudent_bars", 0)
        if isinstance(prudent, bool) or not isinstance(prudent, int) or prudent < 0:
            raise bad(f"prudent_bars={prudent!r}")
        self.trade, self._stopped, self.last_exit, self.prudent_bars = trade, stopped, last, prudent

    def status(self) -> dict:
        """Per `/api/status["strategy_exits"]` (contratto I23): configurazione, regola, trade e livelli."""
        current = self.trade        # una lettura sola: il ciclo può chiudere il trade nel frattempo
        last = self.last_exit
        trade = None
        if current is not None:
            p_in = float(current["entry_price"])
            stop, target = self._levels(p_in)
            peak = float(current["peak"])
            trade = {"entry_order_id": current["entry_order_id"], "entry_bar": current["entry_bar"],
                     "entry_price": p_in, "stop_level": stop, "target_level": target,
                     "trailing_level": peak * (1 - self._tr) if self._tr is not None else None, "peak": peak,
                     "checked_through": current["checked_through"], "rebuilt": current["rebuilt"]}
        return {"stop_loss_pct": self.stop_loss_pct, "take_profit_pct": self.take_profit_pct,
                "trailing_pct": self.trailing_pct, "rule": EXIT_BOT_RULE, "trade": trade, "stopped": self._stopped,
                "last_exit": dict(last) if last is not None else None,
                "prudent_bars": self.prudent_bars, "note": self.note}
