"""
core/engine.py
==============
Motore del bot: collega dati -> strategia -> broker in un ciclo periodico.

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
from execution.broker import STATUS_FILLED, BaseBroker, OrderRejected, PaperBroker, create_broker
from strategy.quant_model import BaseStrategy, MovingAverageCrossover, StrategyParams
from utils.data_fetcher import MarketDataFetcher, bar_age, clamp_period, order_block_reason
from utils.logger import get_logger

logger = get_logger(__name__)


# Passi al massimo per far entrare un BUY nella cassa: ne bastano uno o due (arrotondamenti).
_MAX_FIT_STEPS = 100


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


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TradingEngine:
    def __init__(
        self,
        cfg: Settings,
        strategy: BaseStrategy | None = None,
        fetcher: MarketDataFetcher | None = None,
        broker: BaseBroker | None = None,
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

        self._task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None
        self._cycle_lock = threading.Lock()   # evita due cicli in parallelo

        self.started_at: str | None = None
        self.last_run_at: str | None = None
        self.last_error: str | None = None
        self.cycles = 0
        self.last_signal: dict | None = None
        self.last_data_info = None   # DataInfo dell'ultimo ciclo (non dei backtest)
        self._last_rejection: tuple | None = None   # (lato, quantità, cassa) dell'ultimo rifiuto
        self._buy_skip_reason: str | None = None    # perché l'ultimo `_buy_quantity` ha dato 0
        # La serie del bot non va espulsa dalla cache dai backtest della dashboard.
        if hasattr(self.fetcher, "pin"):
            self.fetcher.pin(self.symbol, cfg.data_period, cfg.data_interval)
        self.signal_history: deque[dict] = deque(maxlen=200)

    # ------------------------------------------------------------ Stato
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
                "position_size_pct": self.cfg.position_size_pct,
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
            2. calcola il segnale
            3. allinea la posizione al segnale (signal=1 -> long, 0 -> flat)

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
            # Dati di ripiego (mock al posto di Yahoo) o vecchi: si calcola il
            # segnale ma non si inviano ordini (punto 1 del Piano).
            blocked = order_block_reason(info)
            self.last_data_info = info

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
            order = None
            skipped = None      # BUY dovuto ma non inviato: il motivo va nel segnale (e in /api/status)
            if blocked:
                logger.warning("Ordini sospesi su %s: %s", self.symbol, blocked)
            elif signal["signal"] == 1 and position <= 0:
                qty = self._buy_quantity(price)
                key = ("BUY", qty, self._cash())
                if qty > 0 and key == self._last_rejection:
                    # Stesso ordine già rifiutato con la stessa cassa: non ripeterlo a ogni ciclo.
                    skipped = (f"BUY non ripetuto: {qty} {self.symbol} già rifiutato dal broker "
                               "con la stessa liquidità")
                elif qty > 0:
                    try:
                        order = self.broker.submit_order(self.symbol, "BUY", qty, price)
                        self._last_rejection = None
                    except OrderRejected as exc:
                        order = exc.order  # tenuto dal broker tra i rifiutati
                        self._last_rejection = key
                else:
                    skipped = self._buy_skip_reason or f"BUY saltato: quantità nulla per {self.symbol}"
                    logger.warning("%s", skipped)
            elif signal["signal"] == 0 and position > 0:
                order = self.broker.submit_order(self.symbol, "SELL", position, price)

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
        out["orders_blocked"] = order_block_reason(info)
        return out

    def _cash(self) -> float | None:
        try:
            return float(self.broker.get_account()["cash"])
        except (NotImplementedError, KeyError):
            return None

    def _buy_quantity(self, price: float) -> float:
        """
        Quantità da comprare: fissa (TRADE_QUANTITY > 0) oppure una
        percentuale della liquidità disponibile (POSITION_SIZE_PCT), al netto
        delle commissioni e arrotondata per difetto a 6 decimali.
        """
        self._buy_skip_reason = None
        if self.cfg.trade_quantity > 0:
            return self.cfg.trade_quantity
        # Cassa esatta se il broker la espone: quella del conto è arrotondata a 2 decimali e,
        # se arrotondata per eccesso, un BUY al 100% chiederebbe più del disponibile.
        cash = getattr(self.broker, "cash", None)
        if cash is None:
            try:
                cash = float(self.broker.get_account()["cash"])
            except (NotImplementedError, KeyError):
                self._buy_skip_reason = "BUY saltato: il broker non espone la liquidità disponibile"
                return 0.0
        pct = min(max(self.cfg.position_size_pct, 0.0), 100.0) / 100
        # Costi che applicherà il broker: il prezzo eseguito è price·(1 + slippage) e la
        # commissione si paga su quello, quindi un'unità costa price·(1 + s)·(1 + fee).
        fee_bps = getattr(self.broker, "fee_bps", self.strategy.params.fee_bps)
        slip = getattr(self.broker, "slippage_bps", self.cfg.slippage_bps) / 10_000
        fill = price * (1 + slip)
        budget = cash * pct
        qty = int(budget / (fill * (1 + fee_bps / 10_000)) * 1e6) / 1e6
        if qty <= 0:
            self._buy_skip_reason = (f"Liquidità insufficiente per comprare {self.symbol} @ {price!r}: "
                                     f"disponibili {budget:.2f}")
            return 0.0
        # Stesso conto del broker: se l'arrotondamento in virgola mobile sfora, si scende di poco.
        fitted = fit_quantity(qty, fill, fee_bps, budget)
        if fitted <= 0:
            self._buy_skip_reason = (f"BUY non dimensionabile: la quantità {qty!r} di {self.symbol} @ {fill!r} "
                                     f"(fee {fee_bps} bps) non entra in {budget!r} dopo {_MAX_FIT_STEPS} riduzioni")
        return fitted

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
