"""
backtest/event_driven.py
========================
Backtest a eventi con lo stesso `PaperBroker` del bot (punto 8 del Piano),
quantità fissa (`TRADE_QUANTITY`, punto 13) e rischio fisso per trade con l'ATR
della candela del segnale (`volatility=`, `SIZER=volatility`, voce 39, contratto I19).

Come Zipline Reloaded e Backtrader, le barre si elaborano in ordine: la
strategia vede solo i dati fino alla barra corrente e ogni ordine passa dal
broker simulato, con la sua cassa, la sua commissione sul controvalore e il
suo slippage. I passi sono quelli di `TradingEngine.run_cycle`
(`core/pipeline.py`): segnale -> `Target` -> `RiskManager` -> `Sizer` ->
`Executor`. Serve a verificare il backtest vettorizzato
(`BaseStrategy.backtest`): `parity_report` confronta i due.

Dal giro 4 va anche nel sito senza server, con `engine=events`: il broker non
importa più `config` all'avvio (la lista dei file è `PY_FILES` di
`tools/build_static_site.py`).

Regola d'esecuzione, come il vettorizzato:

* `next_open` (predefinita): la decisione presa al close della barra t−1 si
  esegue sulla barra t al prezzo di riferimento (open di t, o close di t−1 se
  l'open manca), con la data di t. La quantità si calcola in quel momento, al
  prezzo d'esecuzione: è un ordine a controvalore («investi il p% della
  cassa»); il segnale usa comunque solo dati fino a t−1. Poi il conto si
  valorizza al close di t.
* `close` (solo per confronto): l'equity di t si registra prima di eseguire,
  poi l'ordine si esegue al close di t con la data di t (il vettorizzato data
  il trade sulla barra del segnale e mette il rendimento sulla barra dopo).

Quale bot rappresenta: con `execution="close"`, dati giornalieri e `strict`
il backtest coincide ordine per ordine con `run_cycle` chiamato una volta per
barra (lo verifica `tests/test_event_driven.py`). Il bot intraday invece
calcola il segnale sulle sole candele chiuse ed esegue all'ultimo prezzo, con
una decisione per ciclo e non per barra (su GitHub Actions un ciclo ogni ora,
cioè ogni 12 barre a 5 minuti): quel ritmo qui non è modellato.

Il backtest parte dalla barra t0 = la più tarda tra il riscaldamento
(`warmup_bars()`), `start` e l'ultima barra della serie più corta che la
strategia accetta (`signal_min_bars` − 1): prima di lì la strategia rifiuta i
dati (`InsufficientDataError`), come farebbe con il bot. Per le strategie di
`strategy/` `signal_min_bars` = `warmup_bars()` + 1 (contratto verificato da
`tests/test_strategy_contract.py`), quindi t0 è quello del vettorizzato. Un segnale che
cambia sull'ultima barra non si esegue: è `pending_order`.

Stop loss, take profit e trailing stop (voce 37) con la stessa regola per barra
del vettorizzato (`_bar_exit` di `strategy/quant_model.py`): con `next_open` a
ogni barra si esegue all'open la decisione di t−1, poi, se si è in posizione, si
controlla la barra (sulla barra d'ingresso niente gap e stop a min(livello,
open)), poi l'equity al close, poi la decisione di t; con `close` il controllo
parte dalla barra dopo l'ordine, gap compreso. L'uscita è un SELL al livello X
inviato al broker (eseguito a X·(1 − s), con commissione, motivo `stop_loss`,
`take_profit` o `trailing_stop`), che non passa dal controllo del rischio (è
come un ordine di stop già al broker). Dopo un'uscita protettiva nessun rientro
finché il segnale non torna a 0. Livelli dal prezzo eseguito del BUY, picco del
trailing dai massimi delle barre precedenti. Con `lens` le barre ambigue si
decidono con le sottocandele, come nel vettorizzato. Il bot applica gli stop della
strategia (`STOP_LOSS_PCT`, `TAKE_PROFIT_PCT`, `TRAILING_PCT`, voce 37b) con la
regola del percorso `close` (`core.pipeline.StrategyExits`, senza lente: le barre
ambigue vanno sullo stop): con un ciclo per candela bot e backtest coincidono
ordine per ordine (`tests/test_bot_exits.py`). Lo stop delle protezioni del bot
(`RISK_STOP_LOSS_PCT`) è al ciclo, al prezzo di mercato: qui è un `RiskManager`
che chiede la vendita, e il SELL porta il motivo del target (`risk_stop_loss`).
"""

from __future__ import annotations

import copy
import math
import numbers
from dataclasses import asdict, dataclass, field, replace
from typing import Any

import numpy as np
import pandas as pd

from core.pipeline import (
    DataGuard,
    Executor,
    FixedQuantitySizer,
    MarketView,
    NoRisk,
    OrderIntent,
    PercentOfCashSizer,
    RiskContext,
    RiskManager,
    Sizing,
    Target,
    VolatilitySizer,
    account_view,
    exit_intent,
    find_protection,
    stop_distance,
    target_from_signal,
)
from execution.broker import STATUS_FILLED, STATUS_REJECTED, PaperBroker
from strategy.metrics import round_trip_table, time_formatter
from strategy.quant_model import (
    EVENT_EXIT_REASONS,
    EXIT_REASONS,
    RISK_DAILY_REASONS,
    RISK_STOP_REASON,
    BaseStrategy,
    _bar_exit,
    _lens_reader,
    _reference_price,
    check_close,
    check_execution,
    check_lens,
    check_position_size,
    compute_metrics,
    exit_bars,
    exit_levels,
    lens_duration,
    position_returns,
    start_position,
)

ENGINE = "events"
# Contratto I19 (giro 9, voce 39): quantità per volatilità (`volatility=` di `run_event_backtest`).
VOLATILITY_FIXED_TEXT = "trade_quantity > 0 e il dimensionamento per volatilità si escludono"
VOLATILITY_PARITY_TEXT = ("sizer=volatility: il vettorizzato non modella la quantità in base alla volatilità, "
                          "nessun confronto.")
TRADE_COLUMNS = ["side", "price", "quantity", "fee", "reason", "order_id"]
REJECTED_COLUMNS = ["side", "price", "quantity", "reason", "order_id"]
SKIPPED_COLUMNS = ["side", "price", "quantity", "reason"]


@dataclass
class EventBacktestResult:
    """
    Esito di `run_event_backtest`.

    `equity_curve` = cassa + posizione × close di ogni barra da t0 (dai campi
    esatti del broker, non da `get_account()`, che arrotonda a 2 decimali).
    `trades`: ordini eseguiti (lato, prezzo eseguito, quantità, commissione,
    motivo, id), datati con la barra d'esecuzione come nel broker.
    `rejected`: ordini rifiutati dal broker. `skipped`: ordini dovuti ma non
    inviati, **una voce per barra** in cui l'ordine era dovuto (BUY già
    rifiutato con la stessa cassa, quantità nulla, ordine fermato dal controllo
    del rischio, anche SELL): un BUY non ripetuto per 4 barre sono 4 voci
    (`metrics["skipped_buys"]`, `metrics["skipped_sells"]`). `positions`: 1 se
    in posizione quando l'equity della barra si registra. `broker_state`:
    `PaperBroker.to_state()` alla fine.

    `round_trips`: trade completi dagli ordini veri; la somma dei `pnl` è
    equity finale − capitale. `net_pct` = pnl / (controvalore d'ingresso +
    commissione), cioè (P_out/P_in)·(1 − c)/(1 + c) − 1: il vettorizzato usa
    (P_out/P_in)·(1 − c)² − 1, quindi (1 + net_pct) qui è quello del
    vettorizzato diviso (1 − c²). Le statistiche in `metrics` (win rate,
    expectancy…) usano la convenzione del vettorizzato, per confrontarle.
    """

    metrics: dict
    equity_curve: pd.Series = field(repr=False)
    trades: pd.DataFrame = field(repr=False)
    rejected: pd.DataFrame = field(repr=False)
    skipped: pd.DataFrame = field(repr=False)
    benchmark_curve: pd.Series = field(repr=False)
    round_trips: pd.DataFrame = field(repr=False)
    positions: pd.Series = field(repr=False)
    broker_state: dict = field(repr=False)
    # Note del controllo del rischio (`RiskDecision.note`), una riga per barra con la nota, anche quando non
    # hanno fermato un ordine dovuto (indice = barra della decisione, colonna `note`).
    risk_notes: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=["note"]), repr=False)
    # Riscaldamento degli indicatori (`BaseStrategy.warmup_report`, contratto I8), lo stesso del vettorizzato
    # sugli stessi dati: va nel JSON come `to_dict()["warmup"]`.
    warmup: dict | None = field(default=None, repr=False)


def _check_quantity(value: Any) -> float:
    """
    `trade_quantity` come la legge il bot (`sizer_from_settings`): > 0 è la
    quantità fissa, <= 0 vuol dire «usa la quota della cassa» (restituisce 0).
    Accetta numeri NumPy; `ValueError` per booleani, testo, NaN e infinito
    (`Settings` li rifiuta all'avvio).
    """
    ok = isinstance(value, numbers.Real) and not isinstance(value, (bool, np.bool_))
    if ok:
        try:
            ok = math.isfinite(value)
        except OverflowError:
            ok = False
    if not ok:
        raise ValueError(f"trade_quantity deve essere un numero finito (<= 0 = quota della cassa), ricevuto {value!r}.")
    return float(value) if value > 0 else 0.0


def _check_pct(value: Any) -> float:
    """
    Quota della cassa come nel vettorizzato e in `/api/backtest`: 0 < quota <= 100.
    Il bot limiterebbe 150 a 100 e con 0 non comprerebbe: qui sono errori chiari
    (la quota che il bot usa davvero si ottiene con `resolve_position_size`).
    """
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, numbers.Real):
        raise ValueError(f"position_size_pct deve essere un numero, ricevuto {value!r}.")
    return check_position_size(float(value))


def _frame(rows: list[tuple], columns: list[str], index: pd.Index, bars: list[int]) -> pd.DataFrame:
    """Righe datate con le barre `bars` di `index` (stesso tipo d'indice dei dati, anche vuoto)."""
    frame = pd.DataFrame(rows, columns=columns, index=index[np.asarray(bars, dtype=int)])
    for col in ("price", "quantity", "fee"):
        if col in frame.columns:
            frame[col] = frame[col].astype(float)
    # Testo con lo stesso tipo anche a frame vuoto (con pandas 3 sarebbe object invece di str).
    for col in ("side", "reason", "order_id", "note"):
        if col in frame.columns:
            frame[col] = frame[col].astype(str)
    return frame


def _accepts(strategy: BaseStrategy, data: pd.DataFrame, n: int) -> bool:
    try:
        strategy.generate_signals(data.iloc[:n].copy())
    except ValueError:
        return False
    return True


def signal_min_bars(strategy: BaseStrategy, data: pd.DataFrame, guess: int | None = None) -> int:
    """
    Barre minime che `generate_signals` accetta (le più corte serie iniziali di
    `data`), cercando **solo verso l'alto** da `guess` (di norma
    `warmup_bars() + 1`, che il contratto delle strategie garantisce:
    `tests/test_strategy_contract.py`). Se `guess` è accettato si restituisce
    `guess` con una sola prova; altrimenti salti esponenziali (guess + 1, + 2,
    + 4…) fino a una serie accettata e ricerca binaria tra l'ultima rifiutata
    e quella. Presuppone la monotonia, come `strategy.lookahead.min_bars`: se
    n barre bastano bastano anche n + 1 (verificato per ogni strategia di
    `strategy/` dal test di contratto); una strategia che accettasse serie più
    corte di `guess` non lo farebbe vedere. La serie intera deve essere
    accettata (chi chiama l'ha già provato).
    """
    n = len(data)
    lo = min(max(int(guess or 1), 1), n)
    if _accepts(strategy, data, lo):
        return lo
    step = 1
    hi = min(lo + step, n)
    while not _accepts(strategy, data, hi):     # lo rifiutata; hi = lo + 1, + 2, + 4…
        if hi >= n:
            raise ValueError(f"La strategia rifiuta anche la serie intera ({n} barre).")
        lo = hi
        step *= 2
        hi = min(lo + step, n)
    while hi - lo > 1:                          # lo rifiutata, hi accettata
        mid = (lo + hi) // 2
        if _accepts(strategy, data, mid):
            hi = mid
        else:
            lo = mid
    return hi


def run_event_backtest(
    strategy: BaseStrategy,
    data: pd.DataFrame,
    *,
    symbol: str = "ASSET",
    position_size_pct: float | None = None,
    trade_quantity: float = 0.0,
    risk: RiskManager | None = None,
    bars_per_year: int | None = None,
    start: str | pd.Timestamp | None = None,
    strict: bool = True,
    lens: pd.DataFrame | None = None,
    lens_interval=None,
    volatility: dict | None = None,
) -> EventBacktestResult:
    """
    Backtest a eventi di `strategy` su `data` con un `PaperBroker` nuovo
    (capitale, commissione e slippage dei parametri della strategia).

    Dimensionamento come `sizer_from_settings`: quantità fissa se
    `trade_quantity` > 0 (<= 0 = quota), altrimenti `position_size_pct`
    (None = quello della strategia; 0 < quota <= 100, come il vettorizzato)
    della cassa a ogni BUY. `risk` (predefinito `NoRisk`) riceve il target con
    `RiskContext`: prezzo del close, vista del conto, `bar` (ISO della barra),
    `equity` (cassa + posizione × close, esatti del broker) ed `entry_price`
    (prezzo eseguito dell'ultimo BUY se in posizione, altrimenti None), senza
    `data_info`: `DataGuard`, che controlla provenienza ed età dei dati, qui è
    un `ValueError`. `blocked` ferma l'ordine dovuto (voce in `skipped`); un
    `target` None con `note` quando era dovuto un BUY è una protezione voluta:
    voce in `skipped` con la nota come motivo, senza blocco.

    `strict=True`: a ogni barra la strategia riceve solo `data.iloc[:t+1]`
    (`latest_signal`), quindi nessun dato futuro, a costo di O(n²) (circa
    1,5 s per 1440 barre e 10 s per 6000 con la SMA). `strict=False`:
    `generate_signals` una volta sola e il segnale di t letto da lì: veloce, e
    uguale a `strict` per le strategie senza look-ahead
    (`strategy/lookahead.py` lo verifica). In entrambe un segnale che non è un
    numero intero (NaN) è un `ValueError`, come per il bot; un segnale diverso
    da 0 e 1 non dà ordini, come in `run_cycle`.

    La valutazione parte da t0 (vedi il docstring del modulo); `ValueError`
    con `next_open` senza la colonna `open`, stop attivi senza `high` e
    `low`, parametri di dimensionamento non validi, `lens` non valida o
    nessuna barra da valutare. Con stop attivi, o con almeno un'uscita
    `risk_stop_loss`, le metriche hanno `exit_reasons` sui motivi di
    `EVENT_EXIT_REASONS` (quelli del vettorizzato più `risk_stop_loss`); con
    `lens` anche `lens` (`{"used", "ambiguous_bars", "resolved",
    "unresolved"}`), come il vettorizzato, e `lens_interval` è la durata delle
    barre per la finestra dell'ultima (vedi `lens_duration`). Un SELL porta il
    motivo del target (`Target.reason`, "signal" se vuoto). `risk_notes`: le
    note del rischio per barra.

    Regola delle decisioni, la stessa di `run_cycle`: BUY se il peso del
    target è > 0 e non c'è posizione; SELL di tutta la posizione se il peso è
    0; un BUY rifiutato non si ripete con la stessa cassa (`Executor`).

    `volatility` (contratto I19, `SIZER=volatility` del bot): dizionario con `risk_pct`, `atr_mult` e
    `atr_window` per il rischio fisso per trade (`VolatilitySizer`, tetto = `position_size_pct`). L'ATR di
    Wilder si calcola una volta sulla serie intera dalla barra 0 e si legge alla **barra del segnale**: t − 1
    con `next_open` (mai la barra d'esecuzione), t con `close`. Wilder è causale: stesso valore sulla stessa
    serie; con finestre che partono da barre diverse (il periodo scaricato dal bot e quello del backtest) la
    differenza si riduce di un fattore (w−1)/w a ogni barra, con w = `atr_window`. Senza ATR su quella barra
    il BUY salta con il motivo. Con `trade_quantity` > 0 è un `ValueError`; servono `high`, `low` e `close`. Metriche:
    `sizing` = "volatility", `position_size_pct` = il tetto, `volatility_sizing` = i tre parametri.
    """
    p = strategy.params
    execution = check_execution(getattr(p, "execution", "next_open"))
    levels = exit_levels(p)
    if levels and not {"high", "low"} <= set(data.columns):
        raise ValueError("Stop loss, take profit e trailing stop richiedono le colonne 'high' e 'low'.")
    if lens is not None:
        check_lens(lens)
        duration = lens_duration(lens_interval)
    if "close" not in data.columns:
        raise ValueError("Il DataFrame deve contenere la colonna 'close'.")
    if execution == "next_open" and "open" not in data.columns:
        raise ValueError("Con execution='next_open' serve la colonna 'open'; senza open usa execution='close'.")
    if isinstance(risk, DataGuard):
        raise ValueError("DataGuard controlla provenienza ed età dei dati (DataInfo), che nel backtest non ci sono: "
                         "usa NoRisk o un RiskManager che non legga context.data_info.")
    fixed = _check_quantity(trade_quantity)
    pct = _check_pct(p.position_size_pct if position_size_pct is None else position_size_pct)
    if volatility is not None and fixed > 0:
        raise ValueError(VOLATILITY_FIXED_TEXT)

    n = len(data)
    warmup = int(strategy.warmup_bars())
    # La serie intera prima di tutto: un errore della strategia (colonne mancanti…) esce così com'è.
    full_frame = strategy.generate_signals(data)
    full_signals = full_frame["signal"].to_numpy()
    warmup_info = strategy.warmup_report(data, full_frame)
    min_bars = signal_min_bars(strategy, data, guess=warmup + 1)
    t0 = max(warmup, start_position(data.index, start), min_bars - 1)
    if t0 >= n:
        raise ValueError(f"Nessuna barra da valutare: {n} barre, riscaldamento {warmup}, inizio richiesto {start!r}.")

    index = data.index
    close = data["close"].to_numpy(dtype=float)
    check_close(close[t0:], index[t0:])
    open_all = data["open"].to_numpy(dtype=float) if "open" in data.columns else None
    # Stesso prezzo di riferimento del vettorizzato, calcolato sullo stesso tratto (da t0).
    ref, missing = (_reference_price(close[t0:], open_all[t0:], execution) if execution == "next_open"
                    else (None, np.zeros(n - t0, dtype=bool)))

    # Uscite protettive: stessi open, massimi e minimi del vettorizzato (dal tratto che parte da t0).
    sl, tp, tr = (levels.get(k) for k in ("stop_loss_pct", "take_profit_pct", "trailing_pct"))
    sl, tp, tr = (None if v is None else v / 100 for v in (sl, tp, tr))
    lens_stats = {"ambiguous_bars": 0, "resolved": 0, "unresolved": 0}
    lens_bar = None
    if levels:
        bar_open, bar_high, bar_low = exit_bars(close[t0:], open_all[t0:] if open_all is not None else None,
                                                data["high"].to_numpy(dtype=float)[t0:],
                                                data["low"].to_numpy(dtype=float)[t0:])
        if lens is not None:
            lens_bar = _lens_reader(index[t0:], lens, bar_high, bar_low, duration)

    def signal_at(t: int) -> int:
        # Come `latest_signal` (che fa int(...)): NaN o valori non numerici sono un errore in entrambe le modalità.
        try:
            if strict:
                return strategy.latest_signal(data.iloc[: t + 1])["signal"]
            return int(full_signals[t])
        except (ValueError, TypeError) as exc:
            raise ValueError(f"Segnale non valido alla barra {index[t]}: {exc}") from exc

    fee_bps, slippage_bps = float(p.fee_bps), float(getattr(p, "slippage_bps", 0.0))
    broker = PaperBroker(initial_cash=p.initial_capital, fee_bps=fee_bps, slippage_bps=slippage_bps)
    atr_all = None
    if volatility is not None:
        sizer = VolatilitySizer(**volatility, cap_pct=pct)
        # Una volta sulla serie intera, dalla barra 0. Stesso valore del bot sulla stessa serie; con finestre che
        # partono da barre diverse la differenza si riduce di un fattore (w−1)/w a ogni barra (w = atr_window).
        atr_all = sizer.atr_series(data).to_numpy(dtype=float)
    elif fixed > 0:
        sizer = FixedQuantitySizer(fixed)
    else:
        sizer = PercentOfCashSizer(pct)
    executor = Executor(broker)
    risk = risk or NoRisk()
    protection = find_protection(risk)
    if protection is not None:
        # Voce 98: il budget del giorno si calcola solo con almeno uno stop (stessa regola del bot).
        protection.stop_known = sl is not None or protection.stop_loss_pct > 0 or volatility is not None

    trades: list[tuple] = []
    trade_bars: list[int] = []
    rejected: list[tuple] = []
    rejected_bars: list[int] = []
    skipped: list[tuple] = []
    skipped_bars: list[int] = []
    notes: list[tuple] = []
    note_bars: list[int] = []

    def would_trade(target: Target | None) -> str | None:
        position = broker.get_position(symbol)
        if target is None:
            return None
        if target.weight > 0 and position <= 0:
            return "BUY"
        if target.weight == 0 and position > 0:
            return "SELL"
        return None

    def skip(t: int, side: str | None, price: float, quantity: float, reason: str) -> None:
        skipped.append((side, float(price), float(quantity), reason))
        skipped_bars.append(t)

    # Trade aperto per le uscite protettive: prezzo d'ingresso eseguito, livelli, picco del trailing e barra
    # dell'ingresso; `stopped` = uscito per uno stop e segnale ancora a 1 (nessun rientro finché non torna a 0).
    # `entry_price`: prezzo eseguito dell'ultimo BUY (per `RiskContext`, anche senza stop).
    state: dict[str, Any] = {"trade": None, "stopped": False, "entry_price": None}

    def decide(t: int) -> Target | None:
        """Target dal segnale di t, dopo il controllo del rischio (None se fermato o senza segnale)."""
        value = signal_at(t)
        if value == 0:
            state["stopped"] = False
        target = target_from_signal(symbol, value) if value in (0, 1) else None
        account = account_view(broker, symbol, fee_bps=fee_bps, slippage_bps=slippage_bps)
        position = broker.positions.get(symbol, 0.0)
        context = RiskContext(price=float(close[t]), account=account, bar=index[t].isoformat(),
                              equity=broker.cash + position * float(close[t]),
                              entry_price=state["entry_price"] if position > 0 else None)
        decision = risk.review(target, context)
        if decision.note:
            notes.append((decision.note,))
            note_bars.append(t)
        # Prima di tutto lo stop: dopo un'uscita protettiva con il segnale a 1 il BUY non è dovuto, quindi né
        # un blocco né una nota lo «saltano».
        if state["stopped"] and target is not None and target.weight > 0:
            return None                                # dopo uno stop: niente rientro con il segnale a 1
        if decision.blocked:
            side = would_trade(decision.target if decision.target is not None else target)
            if side is not None:
                quantity = broker.get_position(symbol) if side == "SELL" else 0.0
                skip(t, side, close[t], quantity, decision.blocked)
            return None
        if decision.target is None and decision.note and would_trade(target) == "BUY":
            skip(t, "BUY", close[t], 0.0, decision.note)    # protezione voluta: BUY non inviato, non un blocco
            return None
        return decision.target

    def record(order, t: int, reason: str = "signal") -> None:
        if order.status == STATUS_FILLED:
            fee = order.quantity * order.price * order.fee_bps / 10_000
            trades.append((order.side, order.price, order.quantity, fee, reason, order.id))
            trade_bars.append(t)
            state["entry_price"] = float(order.price) if order.side == "BUY" else None
            if order.side == "BUY" and levels:
                p_in = float(order.price)
                state["trade"] = {"bar": t, "peak": p_in,
                                  "stop": p_in * (1 - sl) if sl is not None else None,
                                  "target": p_in * (1 + tp) if tp is not None else None}
            elif order.side == "SELL":
                state["trade"] = None
        elif order.status == STATUS_REJECTED:
            rejected.append((order.side, order.price, order.quantity, order.reason, order.id))
            rejected_bars.append(t)

    def protect(t: int, entry_next_open: bool) -> None:
        """Uscita protettiva sulla barra t (`_bar_exit`, come il vettorizzato): SELL al livello X dal broker."""
        trade = state["trade"]
        i = t - t0
        trail = trade["peak"] * (1 - tr) if tr is not None else None
        hit, lens_state = _bar_exit(bar_open[i], bar_high[i], bar_low[i], trade["stop"], trail, trade["target"],
                                    gap=not entry_next_open, cap=entry_next_open,
                                    lens_bar=lens_bar(i) if lens_bar is not None else None,
                                    peak=trade["peak"] if tr is not None else None)
        if lens_state is not None:
            lens_stats["ambiguous_bars"] += 1
            lens_stats[lens_state] += 1
        if hit is None:
            trade["peak"] = max(trade["peak"], bar_high[i])
            return
        price, why = hit
        intent = OrderIntent(symbol, "SELL", broker.get_position(symbol), float(price), why)
        record(executor.execute(intent, timestamp=index[t].isoformat()), t, why)
        state["stopped"] = True

    def act(target: Target | None, t: int, price: float) -> None:
        """Stessa regola di `run_cycle`, con l'ordine datato alla barra `t`."""
        side = would_trade(target)
        stamp = index[t].isoformat()
        if side == "BUY":
            account = account_view(broker, symbol, read_position=False, fee_bps=fee_bps, slippage_bps=slippage_bps,
                                   read_cash=getattr(sizer, "needs_cash", True))
            if atr_all is not None:
                # Candela del segnale: quella prima dell'esecuzione con next_open, la stessa con close.
                sig = t - 1 if execution == "next_open" else t
                value = float(atr_all[sig])
                sizing = sizer.size(target, price, account,
                                    MarketView(value if math.isfinite(value) else None, index[sig].isoformat()))
            else:
                sizing = sizer.size(target, price, account)
            if sizing.intent is not None and protection is not None and protection.daily_loss_pct > 0:
                # Budget di perdita del giorno (voce 98): stesso calcolo del bot (`TradingEngine._daily_budget`).
                fill = price * (1 + slippage_bps / 10_000)
                distance = stop_distance(
                    fill, strategy_stop_pct=levels.get("stop_loss_pct"), risk_stop_pct=protection.stop_loss_pct,
                    atr=float(atr_all[sig]) if atr_all is not None else None,
                    atr_mult=sizer.atr_mult if atr_all is not None else None)
                intent, note, _ = protection.daily_budget(sizing.intent, fill, distance)
                if note:
                    notes.append((note,))
                    note_bars.append(t)
                sizing = Sizing(None, note) if intent is None else Sizing(intent, sizing.skipped)
            if sizing.intent is None:
                skip(t, "BUY", price, 0.0, sizing.skipped or f"BUY saltato: quantità nulla per {symbol}")
                return
            key = executor.rejection_key(sizing.intent)
            why = executor.repeated(sizing.intent, key)
            if why is not None:
                skip(t, "BUY", price, sizing.intent.quantity, why)
                return
            record(executor.execute(sizing.intent, key=key, timestamp=stamp), t)
        elif side == "SELL":
            # Motivo del target (per esempio `risk_stop_loss` delle protezioni del bot), altrimenti "signal".
            record(executor.execute(exit_intent(target, broker.get_position(symbol), price), timestamp=stamp), t,
                   target.reason or "signal")

    def mark(t: int) -> float:
        broker.mark_price(symbol, float(close[t]))
        return broker.cash + broker.positions.get(symbol, 0.0) * float(close[t])

    equity = np.empty(n - t0)
    held = np.zeros(n - t0)
    pending: str | None = None
    target: Target | None = None
    for t in range(t0, n):
        i = t - t0
        if execution == "next_open":
            if t > t0:
                act(target, t, float(ref[i]))          # decisione di t−1, al prezzo di riferimento di t
            if state["trade"] is not None:             # in posizione: stop, target e trailing sulla barra t
                protect(t, entry_next_open=state["trade"]["bar"] == t)
            equity[i] = mark(t)
            held[i] = float(broker.get_position(symbol) > 0)
            target = decide(t)
            if t == n - 1:
                pending = would_trade(target)
        else:
            if state["trade"] is not None and state["trade"]["bar"] < t:
                protect(t, entry_next_open=False)       # dalla barra dopo l'ordine, gap compreso
            equity[i] = mark(t)                         # prima dell'ordine al close di t
            held[i] = float(broker.get_position(symbol) > 0)
            target = decide(t)
            if t < n - 1:
                act(target, t, float(close[t]))
            else:
                pending = would_trade(target)

    eval_index = index[t0:]
    equity_curve = pd.Series(equity, index=eval_index, name="equity")
    positions = pd.Series(held, index=eval_index, name="positions")
    previous = np.concatenate(([float(p.initial_capital)], equity[:-1]))
    strategy_returns = pd.Series(equity / previous - 1, index=eval_index)

    # Buy & Hold come nel vettorizzato: compra sulla barra t0+1 con la stessa regola e gli stessi costi.
    close_s = data["close"].iloc[t0:].astype(float)
    open_s = data["open"].iloc[t0:].astype(float) if "open" in data.columns else None
    bench_held = pd.Series(1.0, index=close_s.index)
    bench_held.iloc[0] = 0.0
    bench_ret, _, _ = position_returns(close_s, open_s, bench_held, fee_bps, execution, slippage_bps)
    benchmark = p.initial_capital * (1 + bench_ret).cumprod()
    benchmark.name = "benchmark"

    trades_df = _frame(trades, TRADE_COLUMNS, index, trade_bars)
    metrics = compute_metrics(
        strategy_returns=strategy_returns,
        asset_returns=bench_ret,
        equity=equity_curve,
        trades=trades_df[["side", "price", "reason"]],
        initial_capital=p.initial_capital,
        risk_free_rate=getattr(p, "risk_free_rate", 0.0),
        bars_per_year=bars_per_year,
        fee_bps=fee_bps,
        positions=positions,
    )
    high_s = data["high"].iloc[t0:] if "high" in data.columns else None
    low_s = data["low"].iloc[t0:] if "low" in data.columns else None
    round_trips = _round_trips(trades_df, eval_index, fee_bps, close_s, high_s, low_s, execution)

    skipped_df = _frame(skipped, SKIPPED_COLUMNS, index, skipped_bars)
    metrics.update({
        "engine": ENGINE,
        "strict": bool(strict),
        "sizing": "volatility" if volatility is not None else "fixed" if fixed > 0 else "percent",
        "position_size_pct": None if fixed > 0 else pct,
        "trade_quantity": fixed,
        "rejected_orders": len(rejected),
        "skipped_buys": int((skipped_df["side"] == "BUY").sum()),
        "skipped_sells": int((skipped_df["side"] == "SELL").sum()),
        "warmup_bars": warmup,
        "signal_min_bars": int(min_bars),
        "data_start": time_formatter(index)(index[0]),
        "pending_order": pending,
        "open_missing_bars": int(missing.sum()),
        "strategy": strategy.name,
        "params": asdict(p),
    })
    closed = round_trips.loc[round_trips["status"] == "closed", "exit_reason"]
    daily_on = protection is not None and protection.daily_limits
    if levels or daily_on or (closed == RISK_STOP_REASON).any():
        reasons = EVENT_EXIT_REASONS + (RISK_DAILY_REASONS if daily_on else ())
        metrics["exit_reasons"] = {r: int((closed == r).sum()) for r in reasons}
    if lens is not None:
        metrics["lens"] = {"used": bool(levels), **lens_stats}
    if volatility is not None:
        metrics["volatility_sizing"] = {"risk_pct": sizer.risk_pct, "atr_mult": sizer.atr_mult,
                                        "atr_window": sizer.atr_window}
    return EventBacktestResult(
        metrics=metrics, equity_curve=equity_curve, trades=trades_df,
        rejected=_frame(rejected, REJECTED_COLUMNS, index, rejected_bars), skipped=skipped_df,
        benchmark_curve=benchmark, round_trips=round_trips, positions=positions, broker_state=broker.to_state(),
        risk_notes=_frame(notes, ["note"], index, note_bars), warmup=warmup_info,
    )


def _round_trips(trades: pd.DataFrame, index: pd.Index, fee_bps: float, close: pd.Series,
                 high: pd.Series | None, low: pd.Series | None, execution: str) -> pd.DataFrame:
    """
    Tabella dei trade dagli ordini veri. Date, barre, `gross_pct` e MAE/MFE
    come `round_trip_table`; `quantity`, `fees` e `pnl` dagli ordini del
    broker; `net_pct` = pnl / (controvalore d'ingresso + commissione) (vedi
    `EventBacktestResult`). Il trade aperto si valorizza all'ultimo close, con
    la sola commissione d'ingresso.
    """
    table = round_trip_table(trades[["side", "price", "reason"]], index, fee_bps, high=high, low=low,
                             close=close, execution=execution)
    quantity, fees, pnl, net = [], [], [], []
    entry = None
    for side, price, qty, fee in zip(trades["side"], trades["price"], trades["quantity"], trades["fee"]):
        if side == "BUY":
            entry = (price, qty, fee)
            continue
        cost = entry[1] * entry[0] + entry[2]
        profit = qty * price - fee - cost
        quantity.append(entry[1])
        fees.append(entry[2] + fee)
        pnl.append(profit)
        net.append(profit / cost * 100)
        entry = None
    if entry is not None:
        cost = entry[1] * entry[0] + entry[2]
        profit = entry[1] * float(close.iloc[-1]) - cost
        quantity.append(entry[1])
        fees.append(entry[2])
        pnl.append(profit)
        net.append(profit / cost * 100)
    table["quantity"] = np.asarray(quantity, dtype=float)
    table["fees"] = np.asarray(fees, dtype=float)
    table["pnl"] = np.asarray(pnl, dtype=float)
    table["net_pct"] = np.asarray(net, dtype=float)
    return table


def _expected(equity: pd.Series, held, position_size_pct: float, fee_bps: float, initial_capital: float,
              entry_prices=None, quantities=None, same_bar=None) -> tuple[pd.Series, list[float]]:
    """Equity attesa e quantità ideali q* = w·E/(P·(1 + c)) per ingresso (vedi `expected_event_equity`)."""
    eq = equity.to_numpy(dtype=float)
    h = np.asarray(held, dtype=float)
    if h.shape != eq.shape:
        raise ValueError("held deve avere la stessa lunghezza della curva di equity.")
    once = np.zeros(eq.shape, dtype=bool) if same_bar is None else np.asarray(same_bar, dtype=bool)
    if once.shape != eq.shape:
        raise ValueError("same_bar deve avere la stessa lunghezza della curva di equity.")
    w = _check_pct(position_size_pct) / 100
    c = fee_bps / 10_000
    k = 1 - c * c
    exact = entry_prices is not None and quantities is not None
    if exact:
        entry_prices, quantities = list(entry_prices), list(quantities)
    out = np.empty_like(eq)
    q_star: list[float] = []
    trade = -1
    base_vec = base_exp = rho = None
    prev = 0.0
    for i, value in enumerate(eq):
        if (h[i] > 0 and prev == 0) or once[i]:        # ingresso (anche con uscita nella stessa barra)
            trade += 1
            base_vec = eq[i - 1] if i > 0 else float(initial_capital)
            base_exp = out[i - 1] if i > 0 else float(initial_capital)
            rho = 1.0
            if exact:
                if trade >= len(entry_prices) or trade >= len(quantities):
                    raise ValueError("entry_prices e quantities devono avere un valore per ogni ingresso.")
                ideal = w * base_exp / (entry_prices[trade] * (1 + c))
                q_star.append(ideal)
                rho = quantities[trade] / ideal
        if h[i] > 0 or prev > 0 or once[i]:            # in posizione, barra d'uscita o trade nella barra
            g = (value / base_vec - (1 - w)) / w       # crescita della quota investita (vettorizzato)
            out[i] = base_exp * (1 - w * rho + w * rho * g / k)
        else:                                          # fuori mercato: l'equity non cambia
            out[i] = out[i - 1] if i > 0 else value
        prev = h[i]
    return pd.Series(out, index=equity.index, name="expected_equity"), q_star


def expected_event_equity(equity: pd.Series, held, *, position_size_pct: float, fee_bps: float,
                          initial_capital: float, entry_prices=None, quantities=None, same_bar=None) -> pd.Series:
    """
    Equity che il backtest a eventi deve avere, ricavata da quella del vettorizzato.

    Le due commissioni d'ingresso differiscono. Con cassa E, quota w e
    c = fee_bps / 10000, il vettorizzato toglie w·E·c (`position_path` più
    `scale_exposure`); il broker compra q* = w·E / (P·(1 + c)) e paga la
    commissione sul controvalore, w·E·c / (1 + c). Con G = crescita della quota
    investita dall'ingresso (commissioni del vettorizzato comprese), nel trade:

        vettorizzato  V   = (1 − w) + w·G
        broker        V_b = (1 − w) + w·q*·C / (w·E) = (1 − w) + w·G / (1 − c²)

    perché q*·C / (w·E) = C / (P·(1 + c)) e G = (C / P)·(1 − c) sulla barra
    d'ingresso. All'uscita il broker incassa q*·X·(1 − c), il vettorizzato
    moltiplica per (X / C)·(1 − c): il rapporto resta 1 / (1 − c²) sulla quota
    investita. Fuori dai trade l'equity resta al valore d'uscita. Con w = 1 il
    fattore è esattamente (1 − c²)^−ingressi; con w < 1 sta tra 1 e quello
    (circa w·c² per ingresso).

    Il broker però compra la quantità arrotondata per difetto al milionesimo,
    q = ρ·q*: la cassa non investita è E·(1 − w·ρ) e quindi

        V_b = 1 − w·ρ + w·ρ·G / (1 − c²).

    Con `entry_prices` (prezzi eseguiti d'ingresso, uno per trade) e
    `quantities` (quantità vere del broker) si usa ρ = q / q*, con q* calcolato
    sull'equity attesa prima dell'ingresso: il risultato non dipende più dal
    prezzo (con prezzi alti l'arrotondamento pesa: con BTC ×1e5 e w = 30% lo
    scarto sarebbe ~1e-3). Senza, ρ = 1.

    `held` = posizione per barra del vettorizzato (`signals["in_market"]`
    allineata alla curva). `same_bar` (facoltativo, stessa lunghezza) è vero
    sulle barre con un trade aperto e chiuso nella stessa barra di rendimento
    (uscita protettiva nella barra d'ingresso: lì `held` è 0): la barra è un
    ingresso e un'uscita insieme, con la stessa formula (V_b = 1 − w·ρ +
    w·ρ·G / (1 − c²), G = (X(1 − s) / P_in)·(1 − c)²).
    """
    return _expected(equity, held, position_size_pct, fee_bps, initial_capital, entry_prices, quantities,
                     same_bar)[0]


def parity_report(strategy: BaseStrategy, data: pd.DataFrame, **kw) -> dict:
    """
    Confronto tra il backtest a eventi e `BaseStrategy.backtest` sugli stessi
    dati, costi, regola d'esecuzione, inizio e quota (`kw` come
    `run_event_backtest`; `position_size_pct` vale anche per il vettorizzato).
    Il vettorizzato parte dalla stessa barra del backtest a eventi (`start`):
    se una strategia chiedesse più barre del riscaldamento, il vettorizzato
    altrimenti userebbe sulla barra `warmup_bars()` un segnale che lì la
    strategia rifiuta i dati (per le strategie di `strategy/` le due barre
    coincidono).

    Con stop attivi il confronto copre anche le uscite protettive, comprese
    quelle nella barra d'ingresso (`same_bar_trades`), e con `lens` la passa
    anche al vettorizzato.

    Restituisce: `same_trades` (date e lati uguali), `same_reasons` (anche i
    motivi), `exit_reasons` (vendite del backtest a eventi per motivo),
    `same_bar_trades` (trade aperti e chiusi nella stessa barra di rendimento,
    dove `in_market` è 0 ma l'equity cambia), `lens` (conteggi dei due, se
    passata), `max_price_diff` (scarto
    assoluto massimo dei prezzi eseguiti), `max_equity_rel_diff_raw` (scarto
    relativo massimo dell'equity per barra) e `max_equity_rel_diff` (lo stesso
    rispetto all'equity attesa di `expected_event_equity`, con le quantità vere
    del broker), `max_quantity_gap` (massimo di q* − q, in unità: 0–2e-6 se il
    broker arrotonda per difetto al milionesimo come deve), `fee_factor_final`
    (atteso con ρ = 1 / vettorizzato sull'ultima barra), `entries`,
    `pending_order` dei due e `same_pending`, le equity finali. La quantità
    fissa e la quantità per volatilità (`volatility`) non hanno un equivalente nel vettorizzato: `ValueError`.
    """
    if _check_quantity(kw.get("trade_quantity", 0.0)) > 0:
        raise ValueError("trade_quantity > 0: il vettorizzato non modella la quantità fissa, nessun confronto.")
    if kw.get("volatility") is not None:
        raise ValueError(VOLATILITY_PARITY_TEXT)
    ev = run_event_backtest(strategy, data, **kw)
    twin = strategy
    pct = kw.get("position_size_pct")
    if pct is not None:
        twin = copy.copy(strategy)
        twin.params = replace(strategy.params, position_size_pct=_check_pct(pct))
    start = ev.equity_curve.index[0]
    vec = twin.backtest(data, bars_per_year=kw.get("bars_per_year"), start=start, lens=kw.get("lens"),
                        lens_interval=kw.get("lens_interval"))

    vt, et = vec.trades, ev.trades
    same_trades = bool(len(vt) == len(et) and list(vt.index) == list(et.index)
                       and list(vt["side"]) == list(et["side"]))
    same_reasons = bool(same_trades and list(vt["reason"]) == list(et["reason"]))
    m = min(len(vt), len(et))
    price_diff = (float(np.abs(vt["price"].to_numpy()[:m] - et["price"].to_numpy()[:m]).max()) if m else 0.0)

    p = strategy.params
    held = vec.signals["in_market"].to_numpy()[-len(vec.equity_curve):]
    # Barre d'ingresso dei BUY del vettorizzato (con `close` il BUY ha la data della barra prima); dove la
    # posizione a fine barra è 0 il trade si è aperto e chiuso nella stessa barra (uscita protettiva).
    buy_bars = vec.equity_curve.index.get_indexer(vt.index[(vt["side"] == "BUY").to_numpy()])
    buy_bars = buy_bars + (1 if p.execution == "close" else 0)
    same_bar = np.zeros(len(held), dtype=bool)
    inside = buy_bars[(buy_bars >= 0) & (buy_bars < len(held))]
    same_bar[inside[held[inside] == 0]] = True
    w_pct, c_bps, capital = ev.metrics["position_size_pct"], float(p.fee_bps), float(p.initial_capital)
    plain = expected_event_equity(vec.equity_curve, held, position_size_pct=w_pct, fee_bps=c_bps,
                                  initial_capital=capital, same_bar=same_bar)
    v_eq, e_eq = vec.equity_curve.to_numpy(), ev.equity_curve.to_numpy()
    if same_trades:
        buys_v, buys_e = vt[vt["side"] == "BUY"], et[et["side"] == "BUY"]
        expected, ideal = _expected(vec.equity_curve, held, w_pct, c_bps, capital,
                                    buys_v["price"].tolist(), buys_e["quantity"].tolist(), same_bar)
        rel_diff = float(np.abs(e_eq / expected.to_numpy() - 1).max())
        gap = float(max(np.asarray(ideal) - buys_e["quantity"].to_numpy(), default=0.0))
    else:                                              # trade diversi: il confronto per barra non ha senso
        expected, rel_diff, gap = plain, float("nan"), float("nan")
    prev = np.concatenate(([0.0], held[:-1]))
    return {
        "engine": ENGINE,
        "execution": p.execution,
        "fee_bps": c_bps,
        "slippage_bps": float(getattr(p, "slippage_bps", 0.0)),
        "position_size_pct": w_pct,
        "start": start.isoformat(),
        "trades": {"vectorized": len(vt), "events": len(et)},
        "same_trades": same_trades,
        "same_reasons": same_reasons,
        "exit_reasons": {r: int((et.loc[et["side"] == "SELL", "reason"] == r).sum()) for r in EXIT_REASONS},
        "same_bar_trades": int(same_bar.sum()),
        "max_price_diff": price_diff,
        "max_equity_rel_diff_raw": float(np.abs(e_eq / v_eq - 1).max()),
        "max_equity_rel_diff": rel_diff,
        "max_quantity_gap": gap,
        "fee_factor_final": float(plain.iloc[-1] / v_eq[-1]),
        "entries": int(((held > 0) & (prev == 0)).sum() + same_bar.sum()),
        "pending_order": {"vectorized": vec.metrics["pending_order"], "events": ev.metrics["pending_order"]},
        "same_pending": vec.metrics["pending_order"] == ev.metrics["pending_order"],
        "final_equity": {"vectorized": float(v_eq[-1]), "events": float(e_eq[-1]),
                         "expected_events": float(expected.iloc[-1])},
        "rejected_orders": ev.metrics["rejected_orders"],
        "skipped_buys": ev.metrics["skipped_buys"],
        "skipped_sells": ev.metrics["skipped_sells"],
        **({"lens": {"vectorized": vec.metrics.get("lens"), "events": ev.metrics.get("lens")}}
           if kw.get("lens") is not None else {}),
    }
