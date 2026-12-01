"""
core/engine.py
==============
Motore del bot: collega dati -> strategia -> broker in un ciclo periodico.

Un ciclo (`run_cycle`) mette in fila i passi di `core/pipeline.py`: dati ->
segnale -> `Target` -> `RiskManager` -> `Sizer` -> `Executor` -> registrazione.

Il loop gira come task asyncio nello stesso processo del web server, così un
singolo container (VM Oracle) ospita sia l'API sia il bot. Le
operazioni bloccanti (download dati, calcoli Pandas) sono delegate a un
thread con `asyncio.to_thread` per non bloccare l'event loop di FastAPI.
"""

from __future__ import annotations

import asyncio
import math
import threading
from collections import deque
from datetime import datetime, timezone

from config import Settings
from core.pipeline import (  # noqa: F401  (fit_quantity e _MAX_FIT_STEPS: nomi di sempre di questo modulo)
    _MAX_FIT_STEPS,
    DataGuard,
    Executor,
    RiskContext,
    RiskManager,
    Sizer,
    Target,
    account_view,
    exit_intent,
    fit_quantity,
    sizer_from_settings,
    target_from_signal,
)
from execution.broker import STATUS_FILLED, BaseBroker, PaperBroker, create_broker
from strategy.quant_model import BaseStrategy, MovingAverageCrossover, StrategyParams
from utils.data_fetcher import MarketDataFetcher, bar_age, clamp_period, order_block_reason
from utils.logger import get_logger

logger = get_logger(__name__)


def _fit(qty: float, fill: float, fee_bps: float, budget: float) -> float:
    # Passa da questo modulo a ogni chiamata: chi sostituisce `core.engine.fit_quantity`
    # (i test lo fanno) cambia anche il dimensionatore del motore.
    return fit_quantity(qty, fill, fee_bps, budget)


def _block_reason(info) -> str | None:
    return order_block_reason(info)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _share_pct(value) -> float:
    """Quota della cassa per BUY come la applica il bot, limitata a [0, 100].

    Settings rifiuta all'avvio i valori non finiti: lo 0 per NaN resta solo come protezione
    per configurazioni costruite a mano.
    """
    pct = float(value)
    return 0.0 if math.isnan(pct) else min(max(pct, 0.0), 100.0)


def _fixed_quantity(value) -> float:
    """TRADE_QUANTITY se il bot la usa (numero > 0, come `sizer_from_settings`), altrimenti 0."""
    qty = float(value)
    return qty if math.isfinite(qty) and qty > 0 else 0.0


class TradingEngine:
    def __init__(
        self,
        cfg: Settings,
        strategy: BaseStrategy | None = None,
        fetcher: MarketDataFetcher | None = None,
        broker: BaseBroker | None = None,
        sizer: Sizer | None = None,
        risk: RiskManager | None = None,
    ) -> None:
        self.cfg = cfg
        self.symbol = cfg.symbol
        # Periodo che il fetcher userà davvero: ridotto se troppo lungo per l'intervallo.
        self.data_period = clamp_period(cfg.data_period, cfg.data_interval)
        self.strategy = strategy or MovingAverageCrossover(
            StrategyParams(
                short_window=cfg.short_window,
                long_window=cfg.long_window,
                initial_capital=cfg.initial_capital,
                fee_bps=cfg.fee_bps,
                slippage_bps=cfg.slippage_bps,
            )
        )
        self.fetcher = fetcher or MarketDataFetcher(
            source=cfg.data_source, cache_ttl_seconds=min(cfg.loop_interval_seconds, 300)
        )
        self.broker = broker or create_broker(cfg)
        # Passi del ciclo (core/pipeline.py): di norma quelli della configurazione.
        self.sizer: Sizer = sizer or sizer_from_settings(cfg, fit=_fit)
        self.risk: RiskManager = risk or DataGuard(_block_reason)
        self.executor = Executor(self.broker)

        self._task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None
        self._cycle_lock = threading.Lock()   # evita due cicli in parallelo

        self.started_at: str | None = None
        self.last_run_at: str | None = None
        self.last_error: str | None = None
        self.cycles = 0
        self.last_signal: dict | None = None
        self.last_data_info = None   # DataInfo dell'ultimo ciclo (non dei backtest)
        self._buy_skip_reason: str | None = None    # perché l'ultimo `_buy_quantity` ha dato 0
        # La serie del bot non va espulsa dalla cache dai backtest della dashboard.
        if hasattr(self.fetcher, "pin"):
            self.fetcher.pin(self.symbol, cfg.data_period, cfg.data_interval)
        self.signal_history: deque[dict] = deque(maxlen=200)

    # ------------------------------------------------------------ Stato
    @property
    def _last_rejection(self) -> tuple | None:
        """(lato, quantità, cassa) dell'ultimo BUY rifiutato: la memoria è dell'`Executor`."""
        return self.executor.last_rejection

    @_last_rejection.setter
    def _last_rejection(self, value: tuple | None) -> None:
        self.executor.last_rejection = value

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def status(self) -> dict:
        try:
            account = self.broker.get_account()
        except NotImplementedError:
            account = {"broker": self.broker.name, "detail": "account non disponibile (placeholder)"}
        return {
            "running": self.is_running,
            "symbol": self.symbol,
            "strategy": self.strategy.name,
            "params": {
                "short_window": self.strategy.params.short_window,
                "long_window": self.strategy.params.long_window,
                # Costi che il broker applica davvero (di norma quelli della configurazione).
                "fee_bps": getattr(self.broker, "fee_bps", self.strategy.params.fee_bps),
                "slippage_bps": getattr(self.broker, "slippage_bps", self.cfg.slippage_bps),
                # Il resto della configurazione, con i nomi dei parametri di /api/backtest:
                # la dashboard può rifare il backtest «con la configurazione del bot».
                "initial_capital": self.cfg.initial_capital,
                # Quota che il bot investe davvero: POSITION_SIZE_PCT limitata a [0, 100] come in
                # PercentOfCashSizer (NaN = 0: il bot non compra). Con il valore grezzo (150)
                # i params passati a /api/backtest darebbero 422.
                "position_size_pct": _share_pct(self.cfg.position_size_pct),
                # Quantità fissa per ogni BUY (TRADE_QUANTITY) se il bot la usa, altrimenti 0:
                # stessa regola di sizer_from_settings (> 0; valori ≤ 0 non la attivano, i non
                # finiti li rifiuta Settings all'avvio).
                "trade_quantity": _fixed_quantity(self.cfg.trade_quantity),
                "interval": self.cfg.data_interval,
                "period": self.data_period,
            },
            "data_source": self.cfg.data_source,
            "data_interval": self.cfg.data_interval,
            "data_period": self.cfg.data_period,
            "last_data_source_used": self.fetcher.last_source_used,
            "data": self._data_status(),
            "loop_interval_seconds": self.cfg.loop_interval_seconds,
            "started_at": self.started_at,
            "last_run_at": self.last_run_at,
            "cycles": self.cycles,
            "last_signal": self.last_signal,
            "last_error": self.last_error,
            "account": account,
        }

    # ------------------------------------------------------- Un ciclo
    def run_cycle(self) -> dict:
        """
        Esegue un singolo ciclo (sincrono):
            1. scarica i dati più recenti
            2. calcola il segnale e ne fa un `Target` (1 -> long, 0 -> flat)
            3. il `RiskManager` può fermare gli ordini (dati di ripiego o vecchi)
            4. il `Sizer` dimensiona l'acquisto, l'`Executor` invia l'ordine
            5. registra l'esito nel dizionario del segnale

        Si confronta lo *stato* del segnale con la posizione reale (invece di
        reagire solo all'evento di crossover): è più robusto a riavvii del
        servizio (deploy e riavvii del container).
        """
        if not self._cycle_lock.acquire(blocking=False):
            raise RuntimeError("Un ciclo è già in esecuzione.")
        try:
            data, info = self.fetcher.get_ohlcv_with_info(
                self.symbol, self.cfg.data_period, self.cfg.data_interval
            )
            price = float(data["close"].iloc[-1])  # ultimo prezzo disponibile
            if not (math.isfinite(price) and price > 0):
                # Errore del ciclo, prima di valorizzare il conto o inviare ordini: un prezzo 0 o
                # NaN in `last_prices` renderebbe lo stato salvato non più caricabile.
                raise ValueError(f"Prezzo dell'ultima barra non valido per {self.symbol}: {price!r} "
                                 "(atteso un numero finito maggiore di 0)")

            # Con candele intraday l'ultima barra è ancora "in formazione": il
            # segnale si calcola solo sulle candele chiuse, per non far
            # oscillare BUY/SELL nel giro di pochi secondi.
            intraday = self.cfg.data_interval not in {"1d", "5d", "1wk", "1mo", "3mo"}
            closed = data.iloc[:-1] if intraday and len(data) > self.strategy.params.long_window + 1 else data
            signal = self.strategy.latest_signal(closed)
            signal["signal_bar_close"] = signal["close"]
            signal["close"] = round(price, 4)

            # Il conto si valorizza solo a prezzi veri: con la serie mock di ripiego
            # l'equity salterebbe (BTC a ~100 invece che a decine di migliaia).
            if isinstance(self.broker, PaperBroker) and not info.fallback:
                self.broker.mark_price(self.symbol, price)

            position = self.broker.get_position(self.symbol)
            target = target_from_signal(self.symbol, signal["signal"]) if signal["signal"] in (0, 1) else None
            # Dati di ripiego (mock al posto di Yahoo) o vecchi: si calcola il
            # segnale ma non si inviano ordini (punto 1 del Piano).
            decision = self.risk.review(target, RiskContext(data_info=info, price=price))
            blocked, target = decision.blocked, decision.target
            # Solo dopo il controllo: se la provenienza non si legge, /api/status resta sull'ultima buona.
            self.last_data_info = info
            order = None
            skipped = None      # BUY dovuto ma non inviato: il motivo va nel segnale (e in /api/status)
            if blocked:
                logger.warning("Ordini sospesi su %s: %s", self.symbol, blocked)
            elif target is not None and target.weight > 0 and position <= 0:
                sizing = self._size_buy(price, target, position)
                if sizing.intent is not None:
                    # Stesso ordine già rifiutato con la stessa cassa: non ripeterlo a ogni ciclo.
                    key = self.executor.rejection_key(sizing.intent)
                    skipped = self.executor.repeated(sizing.intent, key)
                    if skipped is None:
                        # Rifiutato: resta tra i rifiutati del broker e nella memoria dell'Executor.
                        order = self.executor.execute(sizing.intent, key=key)
                else:
                    skipped = sizing.skipped or f"BUY saltato: quantità nulla per {self.symbol}"
                    logger.warning("%s", skipped)
            elif target is not None and target.weight == 0 and position > 0:
                order = self.executor.execute(exit_intent(target, position, price))

            # `crossover` = evento sull'ultima barra; `action` = ciò che il bot ha fatto davvero.
            signal["crossover"] = signal["action"]
            signal["action"] = order.side if order and order.status == STATUS_FILLED else "HOLD"
            signal["order"] = order.to_dict() if order else None
            signal["skipped"] = skipped
            signal["data_source"] = info.source
            signal["orders_blocked"] = blocked
            signal["evaluated_at"] = _now()

            self.last_signal = signal
            self.signal_history.append(signal)
            self.last_run_at = signal["evaluated_at"]
            self.last_error = None
            self.cycles += 1
            logger.info(
                "Ciclo #%d %s: close=%.2f signal=%d action=%s order=%s",
                self.cycles, self.symbol, price, signal["signal"], signal["action"],
                order.side if order else "-",
            )
            return signal
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.exception("Errore durante il ciclo di trading")
            raise
        finally:
            self._cycle_lock.release()

    def _data_status(self) -> dict | None:
        """
        Provenienza ed età dei dati dell'ultimo ciclo del bot, per /api/status.

        Non si usa `fetcher.last_info`: lo stesso fetcher serve anche i backtest
        della dashboard (altro simbolo e intervallo), che lo sovrascriverebbero.
        """
        info = self.last_data_info
        if info is None:
            return None
        out = info.to_dict()
        age = bar_age(info.last_bar)
        out["age_seconds"] = round(age.total_seconds()) if age is not None else None
        # Stesso controllo del ciclo (di norma DataGuard, che ricalcola l'età dei dati adesso),
        # senza target né prezzo. Un RiskManager che non ci riesce non deve far fallire /api/status.
        try:
            out["orders_blocked"] = self.risk.review(None, RiskContext(data_info=info)).blocked
        except Exception as exc:
            out["orders_blocked"] = f"controllo non disponibile: {type(exc).__name__}: {exc}"
        return out

    def _cash(self) -> float | None:
        return self.executor.cash()

    def _size_buy(self, price: float, target: Target, position: float | None = None):
        """Dimensiona l'acquisto per `target` con il `Sizer` del motore; annota il motivo se salta."""
        # Si legge solo ciò che serve: con un broker vero ogni lettura è una richiesta di rete.
        account = account_view(self.broker, self.symbol, position=position, read_position=False,
                               read_cash=getattr(self.sizer, "needs_cash", True),
                               fee_bps=self.strategy.params.fee_bps, slippage_bps=self.cfg.slippage_bps)
        sizing = self.sizer.size(target, price, account)
        self._buy_skip_reason = None if sizing.intent is not None else sizing.skipped
        return sizing

    def _buy_quantity(self, price: float) -> float:
        """
        Quantità da comprare per entrare del tutto (peso 1) al prezzo `price`:
        fissa (TRADE_QUANTITY > 0) oppure una percentuale della liquidità
        disponibile (POSITION_SIZE_PCT), al netto dei costi e arrotondata per
        difetto a 6 decimali. 0.0 se l'acquisto salta: il motivo è in
        `_buy_skip_reason`. Delega al `Sizer` (core/pipeline.py).
        """
        sizing = self._size_buy(price, Target(self.symbol, 1.0))
        return sizing.intent.quantity if sizing.intent is not None else 0.0

    # ------------------------------------------------------------ Loop
    async def _loop(self) -> None:
        assert self._stop_event is not None
        logger.info("Bot avviato su %s (intervallo %ss).", self.symbol, self.cfg.loop_interval_seconds)
        while not self._stop_event.is_set():
            try:
                await asyncio.to_thread(self.run_cycle)
            except Exception:
                pass  # già loggato in run_cycle; il loop continua
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.cfg.loop_interval_seconds)
            except asyncio.TimeoutError:
                continue
        logger.info("Bot fermato.")

    async def start(self) -> bool:
        if self.is_running:
            return False
        self._stop_event = asyncio.Event()
        self.started_at = _now()
        self._task = asyncio.create_task(self._loop(), name="trading-loop")
        return True

    async def stop(self) -> bool:
        if not self.is_running:
            return False
        assert self._stop_event is not None and self._task is not None
        self._stop_event.set()
        await self._task
        self._task = None
        return True
