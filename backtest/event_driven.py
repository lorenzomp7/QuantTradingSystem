"""
backtest/event_driven.py
========================
Backtest a eventi con lo stesso `PaperBroker` del bot (punto 8 del Piano) e
quantità fissa (`TRADE_QUANTITY`, punto 13).

Come Zipline Reloaded e Backtrader, le barre si elaborano in ordine: la
strategia vede solo i dati fino alla barra corrente e ogni ordine passa dal
broker simulato, con la sua cassa, la sua commissione sul controvalore e il
suo slippage. I passi sono quelli di `TradingEngine.run_cycle`
(`core/pipeline.py`): segnale -> `Target` -> `RiskManager` -> `Sizer` ->
`Executor`. Serve a verificare il backtest vettorizzato
(`BaseStrategy.backtest`): `parity_report` confronta i due.

Solo lato server: `execution/broker.py` importa `config` a livello di modulo,
quindi questo file non va in `PY_FILES` (`tools/build_static_site.py`).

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
cambia sull'ultima barra non si esegue: è `pending_order`. Stop loss, take
profit e trailing stop non sono ancora modellati qui.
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
    NoRisk,
    PercentOfCashSizer,
    RiskContext,
    RiskManager,
    Target,
    account_view,
    exit_intent,
    target_from_signal,
)
from execution.broker import STATUS_FILLED, STATUS_REJECTED, PaperBroker
from strategy.metrics import round_trip_table, time_formatter
from strategy.quant_model import (
    BaseStrategy,
    _reference_price,
    check_close,
    check_execution,
    check_position_size,
    compute_metrics,
    exit_levels,
    position_returns,
    start_position,
)

ENGINE = "events"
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
    for col in ("side", "reason", "order_id"):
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
) -> EventBacktestResult:
    """
    Backtest a eventi di `strategy` su `data` con un `PaperBroker` nuovo
    (capitale, commissione e slippage dei parametri della strategia).

    Dimensionamento come `sizer_from_settings`: quantità fissa se
    `trade_quantity` > 0 (<= 0 = quota), altrimenti `position_size_pct`
    (None = quello della strategia; 0 < quota <= 100, come il vettorizzato)
    della cassa a ogni BUY. `risk` (predefinito `NoRisk`) riceve il target con
    il prezzo del close e la vista del conto, senza `data_info`: `DataGuard`,
    che controlla provenienza ed età dei dati, qui è un `ValueError`.

    `strict=True`: a ogni barra la strategia riceve solo `data.iloc[:t+1]`
    (`latest_signal`), quindi nessun dato futuro, a costo di O(n²) (circa
    1,5 s per 1440 barre e 10 s per 6000 con la SMA). `strict=False`:
    `generate_signals` una volta sola e il segnale di t letto da lì: veloce, e
    uguale a `strict` per le strategie senza look-ahead
    (`strategy/lookahead.py` lo verifica). In entrambe un segnale che non è un
    numero intero (NaN) è un `ValueError`, come per il bot; un segnale diverso
    da 0 e 1 non dà ordini, come in `run_cycle`.

    La valutazione parte da t0 (vedi il docstring del modulo); `ValueError`
    con stop attivi, `next_open` senza la colonna `open`, parametri di
    dimensionamento non validi o nessuna barra da valutare.

    Regola delle decisioni, la stessa di `run_cycle`: BUY se il peso del
    target è > 0 e non c'è posizione; SELL di tutta la posizione se il peso è
    0; un BUY rifiutato non si ripete con la stessa cassa (`Executor`).
    """
    p = strategy.params
    execution = check_execution(getattr(p, "execution", "next_open"))
    if exit_levels(p):
        raise ValueError("Stop loss, take profit e trailing stop: stop non ancora modellati nel backtest a eventi "
                         f"(attivi: {sorted(exit_levels(p))}).")
    if "close" not in data.columns:
        raise ValueError("Il DataFrame deve contenere la colonna 'close'.")
    if execution == "next_open" and "open" not in data.columns:
        raise ValueError("Con execution='next_open' serve la colonna 'open'; senza open usa execution='close'.")
    if isinstance(risk, DataGuard):
        raise ValueError("DataGuard controlla provenienza ed età dei dati (DataInfo), che nel backtest non ci sono: "
                         "usa NoRisk o un RiskManager che non legga context.data_info.")
    fixed = _check_quantity(trade_quantity)
    pct = _check_pct(p.position_size_pct if position_size_pct is None else position_size_pct)

    n = len(data)
    warmup = int(strategy.warmup_bars())
    # La serie intera prima di tutto: un errore della strategia (colonne mancanti…) esce così com'è.
    full_signals = strategy.generate_signals(data)["signal"].to_numpy()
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
    sizer = FixedQuantitySizer(fixed) if fixed > 0 else PercentOfCashSizer(pct)
    executor = Executor(broker)
    risk = risk or NoRisk()

    trades: list[tuple] = []
    trade_bars: list[int] = []
    rejected: list[tuple] = []
    rejected_bars: list[int] = []
    skipped: list[tuple] = []
    skipped_bars: list[int] = []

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

    def decide(t: int) -> Target | None:
        """Target dal segnale di t, dopo il controllo del rischio (None se fermato o senza segnale)."""
        value = signal_at(t)
        target = target_from_signal(symbol, value) if value in (0, 1) else None
        account = account_view(broker, symbol, fee_bps=fee_bps, slippage_bps=slippage_bps)
        decision = risk.review(target, RiskContext(price=float(close[t]), account=account))
        if decision.blocked:
            side = would_trade(decision.target if decision.target is not None else target)
            if side is not None:
                quantity = broker.get_position(symbol) if side == "SELL" else 0.0
                skip(t, side, close[t], quantity, decision.blocked)
            return None
        return decision.target

    def record(order, t: int) -> None:
        if order.status == STATUS_FILLED:
            fee = order.quantity * order.price * order.fee_bps / 10_000
            trades.append((order.side, order.price, order.quantity, fee, "signal", order.id))
            trade_bars.append(t)
        elif order.status == STATUS_REJECTED:
            rejected.append((order.side, order.price, order.quantity, order.reason, order.id))
            rejected_bars.append(t)

    def act(target: Target | None, t: int, price: float) -> None:
        """Stessa regola di `run_cycle`, con l'ordine datato alla barra `t`."""
        side = would_trade(target)
        stamp = index[t].isoformat()
        if side == "BUY":
            account = account_view(broker, symbol, read_position=False, fee_bps=fee_bps, slippage_bps=slippage_bps,
                                   read_cash=getattr(sizer, "needs_cash", True))
            sizing = sizer.size(target, price, account)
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
            record(executor.execute(exit_intent(target, broker.get_position(symbol), price), timestamp=stamp), t)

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
            equity[i] = mark(t)
            held[i] = float(broker.get_position(symbol) > 0)
            target = decide(t)
            if t == n - 1:
                pending = would_trade(target)
        else:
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
        "sizing": "fixed" if fixed > 0 else "percent",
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
    return EventBacktestResult(
        metrics=metrics, equity_curve=equity_curve, trades=trades_df,
        rejected=_frame(rejected, REJECTED_COLUMNS, index, rejected_bars), skipped=skipped_df,
        benchmark_curve=benchmark, round_trips=round_trips, positions=positions, broker_state=broker.to_state(),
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
              entry_prices=None, quantities=None) -> tuple[pd.Series, list[float]]:
    """Equity attesa e quantità ideali q* = w·E/(P·(1 + c)) per ingresso (vedi `expected_event_equity`)."""
    eq = equity.to_numpy(dtype=float)
    h = np.asarray(held, dtype=float)
    if h.shape != eq.shape:
        raise ValueError("held deve avere la stessa lunghezza della curva di equity.")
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
        if h[i] > 0 and prev == 0:                     # ingresso: si riparte dalla cassa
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
        if h[i] > 0 or prev > 0:                       # in posizione, o barra d'uscita
            g = (value / base_vec - (1 - w)) / w       # crescita della quota investita (vettorizzato)
            out[i] = base_exp * (1 - w * rho + w * rho * g / k)
        else:                                          # fuori mercato: l'equity non cambia
            out[i] = out[i - 1] if i > 0 else value
        prev = h[i]
    return pd.Series(out, index=equity.index, name="expected_equity"), q_star


def expected_event_equity(equity: pd.Series, held, *, position_size_pct: float, fee_bps: float,
                          initial_capital: float, entry_prices=None, quantities=None) -> pd.Series:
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
    allineata alla curva).
    """
    return _expected(equity, held, position_size_pct, fee_bps, initial_capital, entry_prices, quantities)[0]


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

    Restituisce: `same_trades` (date e lati uguali), `max_price_diff` (scarto
    assoluto massimo dei prezzi eseguiti), `max_equity_rel_diff_raw` (scarto
    relativo massimo dell'equity per barra) e `max_equity_rel_diff` (lo stesso
    rispetto all'equity attesa di `expected_event_equity`, con le quantità vere
    del broker), `max_quantity_gap` (massimo di q* − q, in unità: 0–2e-6 se il
    broker arrotonda per difetto al milionesimo come deve), `fee_factor_final`
    (atteso con ρ = 1 / vettorizzato sull'ultima barra), `entries`,
    `pending_order` dei due e `same_pending`, le equity finali. La quantità
    fissa non ha un equivalente nel vettorizzato: `ValueError`.
    """
    if _check_quantity(kw.get("trade_quantity", 0.0)) > 0:
        raise ValueError("trade_quantity > 0: il vettorizzato non modella la quantità fissa, nessun confronto.")
    ev = run_event_backtest(strategy, data, **kw)
    twin = strategy
    pct = kw.get("position_size_pct")
    if pct is not None:
        twin = copy.copy(strategy)
        twin.params = replace(strategy.params, position_size_pct=_check_pct(pct))
    start = ev.equity_curve.index[0]
    vec = twin.backtest(data, bars_per_year=kw.get("bars_per_year"), start=start)

    vt, et = vec.trades, ev.trades
    same_trades = bool(len(vt) == len(et) and list(vt.index) == list(et.index)
                       and list(vt["side"]) == list(et["side"]))
    m = min(len(vt), len(et))
    price_diff = (float(np.abs(vt["price"].to_numpy()[:m] - et["price"].to_numpy()[:m]).max()) if m else 0.0)

    p = strategy.params
    held = vec.signals["in_market"].to_numpy()[-len(vec.equity_curve):]
    w_pct, c_bps, capital = ev.metrics["position_size_pct"], float(p.fee_bps), float(p.initial_capital)
    plain = expected_event_equity(vec.equity_curve, held, position_size_pct=w_pct, fee_bps=c_bps,
                                  initial_capital=capital)
    v_eq, e_eq = vec.equity_curve.to_numpy(), ev.equity_curve.to_numpy()
    if same_trades:
        buys_v, buys_e = vt[vt["side"] == "BUY"], et[et["side"] == "BUY"]
        expected, ideal = _expected(vec.equity_curve, held, w_pct, c_bps, capital,
                                    buys_v["price"].tolist(), buys_e["quantity"].tolist())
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
        "max_price_diff": price_diff,
        "max_equity_rel_diff_raw": float(np.abs(e_eq / v_eq - 1).max()),
        "max_equity_rel_diff": rel_diff,
        "max_quantity_gap": gap,
        "fee_factor_final": float(plain.iloc[-1] / v_eq[-1]),
        "entries": int(((held > 0) & (prev == 0)).sum()),
        "pending_order": {"vectorized": vec.metrics["pending_order"], "events": ev.metrics["pending_order"]},
        "same_pending": vec.metrics["pending_order"] == ev.metrics["pending_order"],
        "final_equity": {"vectorized": float(v_eq[-1]), "events": float(e_eq[-1]),
                         "expected_events": float(expected.iloc[-1])},
        "rejected_orders": ev.metrics["rejected_orders"],
        "skipped_buys": ev.metrics["skipped_buys"],
        "skipped_sells": ev.metrics["skipped_sells"],
    }
