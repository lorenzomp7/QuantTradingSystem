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
import copy
import dataclasses
import functools
import hashlib
import inspect
import json
import math
import os
import re
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Callable

import numpy as np
import pandas as pd

from config import Settings
from core.bot_months import BOT_MONTHS_RULE, month_digests, monthly_from_digests
from core.pipeline import (  # noqa: F401  (fit_quantity e _MAX_FIT_STEPS: nomi di sempre di questo modulo)
    _MAX_FIT_STEPS,
    AccountView,
    ChainedRisk,
    DataGuard,
    Executor,
    OrderIntent,
    ProtectionRisk,
    RatingFilter,
    RiskContext,
    RiskManager,
    Sizer,
    StrategyExits,
    Target,
    account_view,
    exit_intent,
    find_protection,
    fit_quantity,
    sizer_from_settings,
    target_from_signal,
)
from core.pipeline import _ORDER_REASONS, BOT_EXIT_REASONS, MANUAL_FLATTEN_REASON, RISK_STOP_REASON, make_client_id, parse_uncertain_symbols   # voci 99 e 102 (riga a parte: meno conflitti con altri branch)
from core import approval as _approval                                                      # voce 104 (riga a parte: meno conflitti con altri branch)
from core.approval import Approvals                                                          # voce 104
from execution.broker import STATUS_FILLED, BaseBroker, PaperBroker, create_broker
from strategy.quant_model import (
    DEFAULT_STRATEGY,
    BaseStrategy,
    InsufficientDataError,
    MovingAverageCrossover,
    StrategyParams,
    make_strategy,
)
from strategy.metrics import infer_market
from strategy.rating import TIMEFRAME_PERIODS, last_closed, technical_rating
from utils import data_fetcher as _data_fetcher
from utils.candle_checks import recent_gaps, report_skeleton, validate_ohlcv
from utils.data_fetcher import MarketDataFetcher, bar_age, clamp_period, interval_timedelta, order_block_reason
from utils.logger import get_logger

logger = get_logger(__name__)


def _fit(qty: float, fill: float, fee_bps: float, budget: float) -> float:
    # Passa da questo modulo a ogni chiamata: chi sostituisce `core.engine.fit_quantity`
    # (i test lo fanno) cambia anche il dimensionatore del motore.
    return fit_quantity(qty, fill, fee_bps, budget)


def _block_reason(info, now: pd.Timestamp | None = None) -> str | None:
    return order_block_reason(info, now)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_now() -> pd.Timestamp:
    # Letto dal modulo a ogni chiamata: chi sostituisce `utils.data_fetcher.utc_now` (i test lo
    # fanno, e la serie mock finisce a quell'ora) sposta anche l'orologio del motore.
    return _data_fetcher.utc_now()


def _utc_iso(ts: pd.Timestamp) -> str:
    """ISO con «+00:00» di un istante in UTC senza fuso (come `evaluated_at`)."""
    return pd.Timestamp(ts).tz_localize("UTC").isoformat()


def _naive_or_none(value) -> pd.Timestamp | None:
    """Istante ISO in UTC senza fuso, o None se non è una data leggibile."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return _naive_utc(value)
    except (TypeError, ValueError):
        return None


def _naive_utc(value) -> pd.Timestamp:
    """Istante in UTC senza fuso, come l'indice dei dati (un orologio con fuso si converte)."""
    ts = pd.Timestamp(value)
    return ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo is not None else ts


# Versione delle regole del motore che decidono il segnale (candele chiuse, chiave): cambiarla
# invalida le chiavi salvate. Il codice della strategia ha la sua impronta (`_code_fingerprint`).
SIGNAL_KEY_VERSION = 2

# Voce 102: con kill_switch attivo nessun nuovo BUY (vendite, stop e uscite della strategia passano).
KILL_SWITCH_TEXT = ("BUY non inviato: kill_switch attivo (Chiudi tutto e ferma); si toglie con "
                    "POST /api/bot/resume o «Riprendi»")

# Voce 104: «Procedi» aspetta al massimo questo tempo un ciclo in corso; poi l'ordine torna in attesa («ritocca»).
APPROVE_LOCK_TIMEOUT = 15.0
CYCLE_BUSY_TEXT = "ciclo in corso, ritocca"
NO_TELEGRAM_TEXT = ("BOT_MODE=approval ma Telegram non è configurato (TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID): "
                    "nessun nuovo ordine della strategia")

# Qualità delle candele, giro 7 (contratto I18, estensione di I14). `status.data.quality` (e
# `/api/data-health` → `quality`) ha in più:
#   "block_reasons": [ "candle_errors" | "recent_gaps" ]   # solo con DATA_QUALITY_BLOCK=true, altrimenti []
#   "blocked_since": ISO | None      # prima volta, di fila, con block_reasons non vuoto (ora del motore)
#   "window": {..., "recent_gaps": {window_minutes, since, gaps, last} | None}
# Una risposta senza queste chiavi (server di prima) vale «nessun calendario, nessun blocco per buchi».
# Orari: `blocked_since` (e `quality_alerted_at` in status.json del bot senza VM) sono ISO in UTC con «+00:00»,
# come `evaluated_at`; gli istanti delle candele (`recent_gaps.since`, `last.from`/`to`, `last_bad_bar`) restano
# ISO senza fuso, in UTC, come l'indice dei dati.
# `quality_alerted_at`: ultimo avviso «da più di …», oppure l'ultimo ciclo in cui l'avviso era fermo perché un'altra
# sospensione (dati vecchi, mercato chiuso, dati insufficienti, archivio) aveva la precedenza: da lì riparte l'attesa.
QUALITY_BLOCK_REASONS = ("candle_errors", "recent_gaps")
# Testo del blocco per i buchi recenti (in `orders_blocked`, unito agli altri con «; »).
RECENT_GAPS_BLOCK_TEXT = ("buchi nelle candele dell'ultima ora ({n}, ultimo da {start} a {end}): nessun nuovo "
                          "BUY (DATA_QUALITY_BLOCK; le uscite passano)")
# ERROR nei log (e avviso giallo nel bot senza VM) se i nuovi BUY restano sospesi a lungo: dopo
# max(QUALITY_ALERT_AFTER, 2 candele), poi con la stessa cadenza. `{after}`: «2 ore», «2 giorni»…
QUALITY_ALERT_AFTER = pd.Timedelta(hours=2)
QUALITY_ALERT_TEXT = "nuovi BUY sospesi da più di {after} per la qualità delle candele: {reason}"


def _duration_text(delta: pd.Timedelta) -> str:
    """«2 ore», «1 ora», «2 giorni», «90 minuti» per i testi degli avvisi."""
    minutes = int(delta.total_seconds() // 60)
    if minutes % (24 * 60) == 0:
        n, one, many = minutes // (24 * 60), "giorno", "giorni"
    elif minutes % 60 == 0:
        n, one, many = minutes // 60, "ora", "ore"
    else:
        n, one, many = minutes, "minuto", "minuti"
    return f"{n} {one if n == 1 else many}"

# Filtro del consenso tecnico (RATING_FILTER, voce 42): il consenso 1d si riusa per 15 minuti (i cicli del bot
# sono di norma ogni 60 s; la candela giornaliera chiusa cambia una volta al giorno).
RATING_FILTER_TTL = 900

# Una candela 5d di Yahoo copre 5 giorni di borsa, cioè fino a 7 di calendario: per non
# considerarla chiusa prima del tempo (look-ahead) il bot le dà 7 giorni.
_BOT_CANDLE_DURATION = {"5d": pd.Timedelta(days=7)}

# Margine dopo la fine della candela: il close appena chiuso può ancora essere ritoccato dalla fonte.
_CLOSE_GRACE = pd.Timedelta(minutes=1)


@functools.lru_cache(maxsize=64)
def candle_duration(interval: str) -> pd.Timedelta:
    """Durata di una candela per decidere se è chiusa (prudente per 5d: 7 giorni)."""
    return _BOT_CANDLE_DURATION.get(interval) or interval_timedelta(interval)


@functools.lru_cache(maxsize=64)
def _close_margin(interval: str) -> pd.Timedelta:
    """Margine dopo la fine della candela: un minuto, al massimo un quinto della durata."""
    return min(_CLOSE_GRACE, candle_duration(interval) / 5)


def _fetched_time(info) -> pd.Timestamp | None:
    """Ora del download dei dati (UTC senza fuso), o None se la fonte non la dice (0 o mancante)."""
    value = getattr(info, "fetched_at", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return None
    return pd.Timestamp(float(value), unit="s")


@functools.lru_cache(maxsize=None)
def _code_fingerprint(cls: type) -> str:
    """
    Nome qualificato della strategia più un'impronta del sorgente del suo modulo: un deploy che
    cambia il codice (anche funzioni del modulo usate da `generate_signals`) invalida le chiavi
    salvate senza che qualcuno debba ricordarsi di cambiare una costante. Una modifica d'altro
    nello stesso modulo costa solo un ricalcolo in più.
    """
    try:
        source = inspect.getsource(sys.modules[cls.__module__]).encode()
    except (KeyError, OSError, TypeError):      # sorgente non disponibile: il bytecode del metodo
        code = getattr(cls.generate_signals, "__code__", None)
        source = repr((code.co_code, code.co_consts)).encode() if code else repr(cls).encode()
    return f"{cls.__module__}.{cls.__qualname__}:{hashlib.sha256(source).hexdigest()[:12]}"


# Campi che `run_cycle` aggiunge o riscrive sopra l'uscita di `strategy.latest_signal`: tolti
# questi (e rimessi `close` e `action` della strategia) da `last_signal` torna il segnale valutato.
_ENGINE_SIGNAL_FIELDS = frozenset({
    "signal_bar_close", "close", "crossover", "action", "order", "skipped", "data_source",
    "orders_blocked", "evaluated_at", "signal_key", "signal_reused", "order_saved", "strategy_exit",
})


def _naive_info(info):
    """`DataInfo` con l'ultima candela in UTC senza fuso, come l'indice (fetcher su misura con fuso)."""
    last = getattr(info, "last_bar", None)
    if last is None or not dataclasses.is_dataclass(info):
        return info
    try:
        ts = pd.Timestamp(last)
    except (ValueError, TypeError):
        return info                               # illeggibile: lo dirà DataGuard
    return dataclasses.replace(info, last_bar=_naive_utc(ts).isoformat()) if ts.tzinfo is not None else info


def _check_index(data):
    """
    Indice dei dati in UTC senza fuso (con fuso si converte), crescente e senza duplicati:
    altrimenti «ultima candela» e candele chiuse non avrebbero senso (`ValueError`).
    """
    index = data.index
    if not isinstance(index, pd.DatetimeIndex):
        raise ValueError(f"Indice dei dati non valido: atteso un indice di date, trovato {type(index).__name__}")
    if index.tz is not None:
        data = data.copy()
        data.index = index = index.tz_convert("UTC").tz_localize(None)
    if index.has_duplicates:
        raise ValueError(f"Indice dei dati non valido: date duplicate ({index[index.duplicated()][0]})")
    if not index.is_monotonic_increasing:
        raise ValueError("Indice dei dati non valido: date non crescente")
    return data


def _strategy_output_from(last_signal) -> dict | None:
    """Uscita della strategia ricostruita da un `last_signal` salvato, o None se non si può."""
    if not isinstance(last_signal, dict) or not {"signal_bar_close", "crossover", "signal"} <= set(last_signal):
        return None
    raw = {k: v for k, v in last_signal.items() if k not in _ENGINE_SIGNAL_FIELDS}
    # Solo 0 o 1 interi: un last_signal alterato non deve trasformarsi in un ordine.
    if isinstance(raw["signal"], bool) or raw["signal"] not in (0, 1) or not isinstance(raw["signal"], int):
        return None
    raw["close"], raw["action"] = last_signal["signal_bar_close"], last_signal["crossover"]
    return raw


_INSUFFICIENT = re.compile(r"servono almeno (\d+) barre, ricevute (\d+)")


def _real(value) -> float | None:
    """`value` come float se è un numero reale finito (non booleano), altrimenti None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _entry_order(broker, symbol: str, position: float | None):
    """
    BUY eseguito che ha aperto la posizione aperta su `symbol` (None se piatto o se il broker non
    tiene un registro degli ordini). Il bot è long-only e compra solo da piatto: è l'ultimo BUY
    eseguito del simbolo.
    """
    if not position or position <= 0:
        return None
    orders = getattr(broker, "orders", None)
    if not isinstance(orders, list):
        return None
    for order in reversed(orders):
        if getattr(order, "symbol", None) == symbol and getattr(order, "side", None) == "BUY" \
                and getattr(order, "status", None) == STATUS_FILLED:
            return order
    return None


def _entry_price(broker, symbol: str, position: float | None) -> float | None:
    """Prezzo eseguito del BUY che ha aperto la posizione aperta su `symbol` (vedi `_entry_order`)."""
    order = _entry_order(broker, symbol, position)
    return _real(getattr(order, "price", None)) if order is not None else None


def with_exit_levels(strategy: BaseStrategy, cfg) -> BaseStrategy:
    """
    La strategia con i livelli d'uscita della configurazione (STOP_LOSS_PCT, TAKE_PROFIT_PCT, TRAILING_PCT,
    voce 37b): con tutti spenti è lo stesso oggetto; altrimenti una strategia della stessa classe con i tre
    campi dei parametri sostituiti (quelli spenti a None). Così bot e backtest leggono gli stop dalla stessa fonte.
    """
    from strategy.quant_model import EXIT_LIMITS     # locale: la riga d'import delle strategie resta com'è

    levels = {name: getattr(cfg, name, None) for name in EXIT_LIMITS}
    if all(v is None for v in levels.values()):
        return strategy
    return type(strategy)(dataclasses.replace(strategy.params, **levels))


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


def _sizer_name(cfg) -> str:
    """Dimensionamento del bot come lo sceglie `sizer_from_settings`: volatility, fixed o percent."""
    sizer = str(getattr(cfg, "sizer", "auto") or "auto")
    if sizer == "volatility":
        return "volatility"
    if sizer == "fixed" or (sizer == "auto" and _fixed_quantity(cfg.trade_quantity) > 0):
        return "fixed"
    return "percent"


def strategy_from_settings(cfg) -> BaseStrategy:
    """
    Strategia del bot dalla configurazione (STRATEGY, STRATEGY_PARAMS; contratto I21). Per le medie mobili
    esattamente l'oggetto di sempre (finestre SHORT_WINDOW/LONG_WINDOW, capitale, commissioni, slippage); per
    le altre `make_strategy` con i campi di STRATEGY_PARAMS più capitale, commissioni e slippage. Gli stop
    della strategia non si leggono qui.
    """
    name = getattr(cfg, "strategy", None) or DEFAULT_STRATEGY
    if name == DEFAULT_STRATEGY:
        return MovingAverageCrossover(
            StrategyParams(
                short_window=cfg.short_window,
                long_window=cfg.long_window,
                initial_capital=cfg.initial_capital,
                fee_bps=cfg.fee_bps,
                slippage_bps=cfg.slippage_bps,
            )
        )
    return make_strategy(name, {**(getattr(cfg, "strategy_params", None) or {}),
                                "initial_capital": cfg.initial_capital, "fee_bps": cfg.fee_bps,
                                "slippage_bps": cfg.slippage_bps})


# Storia dell'equity del bot (voce 65, contratto I13): stesse colonne di equity.csv del bot senza VM
# (tools/bot_once.py, EQUITY_FIELDS più order_reason). In memoria al massimo EQUITY_HISTORY_MAX righe;
# con l'archivio acceso si legge da equity_snapshots.
EQUITY_ROW_FIELDS = ("timestamp", "price", "cash", "equity", "position", "action", "data_source",
                     "orders_blocked", "order_reason")
EQUITY_HISTORY_MAX = 2_000

# Mesi del conto del bot (voce 60, contratto I27; regola in core/bot_months.py): GET /api/bot/equity/monthly.
# Cache di 60 s (orologio monotono) per non rifare l'aggregato dell'archivio a ogni aggiornamento del riquadro;
# un ciclo scritto (store.writes) o una scrittura fallita la rinnovano. Una sola lettura alla volta
# (`_months_lock`): le richieste che arrivano insieme a cache scaduta aspettano quella in corso e ne ricevono una
# copia, invece di rifare l'aggregato una dopo l'altra tenendo ognuna il lock dell'archivio. Oltre
# BOT_MONTHS_SLOW_SECONDS di lettura con il lock dell'archivio tenuto (il ciclo che scrive aspetta; l'attesa del lock
# prima della lettura non conta) un WARNING nei log.
BOT_MONTHS_CACHE_SECONDS = 60
BOT_MONTHS_SLOW_SECONDS = 2.0
BOT_MONTHS_MEMORY = "Dalla memoria del server: solo gli ultimi cicli (al massimo 2000), si azzera al riavvio"
BOT_MONTHS_FAILED_WRITES = "Archivio con scritture fallite: i cicli non scritti non sono nei mesi"
_monotonic = time.monotonic


def equity_row(signal: dict, account: dict, symbol: str) -> dict:
    """Riga di equity di un ciclo: conto dopo il ciclo, azione e motivo dell'ordine eseguito (se c'è)."""
    order = signal.get("order") or {}
    return {
        "timestamp": signal.get("evaluated_at"), "price": signal.get("close"), "cash": account.get("cash"),
        "equity": account.get("equity"), "position": (account.get("positions") or {}).get(symbol, 0),
        "action": signal.get("action"), "data_source": signal.get("data_source"),
        "orders_blocked": signal.get("orders_blocked"),
        # Solo il motivo di un ordine eseguito (quello di un rifiuto è un messaggio d'errore), come bot_once.
        "order_reason": order.get("reason") if order.get("status") == STATUS_FILLED else None,
    }


class CycleBusy(RuntimeError):
    """Un ciclo è già in esecuzione: nessun effetto, si può riprovare (l'API risponde 409)."""


def strategy_log_line(engine) -> str:
    """
    Riga INFO con la strategia del bot e i suoi parametri specifici (contratto I21), uguale nel ciclo continuo
    (`TradingEngine._loop`) e nella modalità senza VM (`tools/bot_once.py`): «Strategia del bot: 'nome', parametri
    k=v, …» (o «nessuno»).
    """
    name, params = engine.strategy_summary()
    return f"Strategia del bot: {name!r}, parametri " + (", ".join(f"{k}={v!r}" for k, v in params.items()) or "nessuno")


class TradingEngine:
    def __init__(
        self,
        cfg: Settings,
        strategy: BaseStrategy | None = None,
        fetcher: MarketDataFetcher | None = None,
        broker: BaseBroker | None = None,
        sizer: Sizer | None = None,
        risk: RiskManager | None = None,
        clock: Callable[[], pd.Timestamp] | None = None,
        rating_fetcher: MarketDataFetcher | None = None,
    ) -> None:
        self.cfg = cfg
        self.symbol = cfg.symbol
        # Periodo che il fetcher userà davvero: ridotto se troppo lungo per l'intervallo.
        self.data_period = clamp_period(cfg.data_period, cfg.data_interval)
        self.strategy = strategy or strategy_from_settings(cfg)
        self.fetcher = fetcher or MarketDataFetcher(
            source=cfg.data_source, cache_ttl_seconds=min(cfg.loop_interval_seconds, 300)
        )
        self.broker = broker or create_broker(cfg)
        # Passi del ciclo (core/pipeline.py): di norma quelli della configurazione.
        self.sizer: Sizer = sizer or sizer_from_settings(cfg, fit=_fit)
        # Uscite della strategia nel bot (voce 37b, contratto I23): i livelli della configurazione entrano nei
        # parametri della strategia costruita qui (con i predefiniti è lo stesso oggetto); una strategia passata da
        # fuori porta i suoi. None con gli stop spenti: nessuna riga nuova del ciclo viene eseguita.
        if strategy is None:
            self.strategy = with_exit_levels(self.strategy, cfg)
        self.exits: StrategyExits | None = StrategyExits.from_params(self.strategy.params)
        self._exits_loaded = False            # stato preso da last_signal al primo ciclo
        # /api/status (event loop) e il ciclo (asyncio.to_thread) possono caricare insieme: un solo caricamento.
        self._exits_load_lock = threading.Lock()
        if self.exits is not None and self.exits.stop_loss_pct is not None \
                and float(getattr(cfg, "risk_stop_loss_pct", 0) or 0) > 0:
            logger.info("Stop della strategia (STOP_LOSS_PCT, dentro la candela al livello) e stop delle protezioni "
                        "(RISK_STOP_LOSS_PCT, al prezzo del ciclo) accesi insieme: esce per primo quello che "
                        "scatta prima")
        # Stesso orologio del motore anche per l'età dei dati. Con le protezioni della configurazione
        # (voce 23) DataGuard viene prima e, se sospende gli ordini, le protezioni non guardano.
        if risk is None:
            protection = ProtectionRisk.from_settings(cfg)
            guard = DataGuard(self._block_reason)
            risk = ChainedRisk(guard, protection) if protection is not None else guard
        self.risk: RiskManager = risk
        # Le protezioni dentro `risk` (None se spente): stato in /api/status e in status.json.
        self.protection: ProtectionRisk | None = find_protection(risk)
        # Filtro del consenso tecnico (RATING_FILTER, voce 42; None se spento). Fuori dalla catena del rischio:
        # run_cycle lo chiama per ultimo, solo per un BUY che partirebbe (dopo il blocco per la qualità delle
        # candele e l'attesa dell'incrocio), così non scarica nulla quando il BUY non partirebbe comunque.
        # I suoi dati: un fetcher a parte (creato al primo uso, anche da /api/rating), così
        # `last_source_used` del bot non cambia; il consenso resta in cache RATING_FILTER_TTL secondi.
        mode = getattr(cfg, "rating_filter", "off") or "off"
        self.rating_filter: RatingFilter | None = (RatingFilter(mode, self._daily_rating)
                                                   if mode != "off" else None)
        self._last_rating_note: str | None = None
        self._rating_fetcher = rating_fetcher
        self._rating_fetcher_lock = threading.Lock()
        self._rating_cache: tuple | None = None       # (ora del calcolo, consenso)
        # Archivio facoltativo (voce 14, core/state_store.py): acceso da STATE_DB_PATH alla fine
        # del costruttore, solo se il motore crea da sé il broker paper.
        self.state_store = None
        self._state_db_off: dict | None = None     # configurato ma non acceso: perché
        self.executor = Executor(self.broker)
        # Ora attuale in UTC senza fuso (come l'indice dei dati): decide se l'ultima candela è chiusa.
        self.clock: Callable[[], pd.Timestamp] = clock or _utc_now
        # Ultima valutazione: {"key", "raw", "evaluator"}. Stessa chiave -> stesso segnale (punto 12).
        self._signal_cache: dict | None = None
        self._short_data: str | None = None      # «dati insufficienti» dell'ultimo ciclo, per /api/status
        self._quality: dict | None = None        # qualità delle candele dell'ultimo ciclo (voce 25)
        self._quality_note: str | None = None
        # Blocco dei nuovi BUY per la qualità delle candele (giro 7): da quando dura, ultimi motivi (per il livello
        # del log), ultimo ERROR «da più di 2 ore» e il suo testo per il ciclo appena fatto (tools/bot_once.py).
        self._quality_blocked_since: str | None = None
        self._quality_reasons: tuple = ()
        self._quality_alerted_at: str | None = None
        self._quality_info_at: pd.Timestamp | None = None    # ultimo INFO «sospesi» (al massimo uno all'ora)
        self._calendar_stale_warned = False                  # WARNING delle tabelle scadute: una volta sola
        self.quality_alert: str | None = None
        # Sospensione vera dell'ultimo ciclo (dati, archivio, controllo del rischio), senza il blocco della
        # qualità delle candele, che ferma solo i nuovi BUY: la usa blocked_cycles di tools/bot_once.py.
        self.last_hard_block: str | None = None
        # Barre minime che generate_signals accetta (signal_min_bars del backtest a eventi), misurate
        # una volta sui primi dati che bastano: (strategia e parametri, numero).
        self._min_bars: tuple[str, int] | None = None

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
        # Cancello degli ordini (D1 del giro 5): chiamato subito prima di ogni ordine (BUY, SELL, stop delle
        # protezioni); se restituisce un motivo l'ordine non parte e il motivo va in signal["skipped"].
        # Sul server di riserva è StandbyRelay.gate (lo collega il lifespan di main.py); altrove None.
        self.order_gate: Callable[[], str | None] | None = None
        # Interruttore d'emergenza (voce 102, il «kill_switch» della voce 43): campo dello stato, non una
        # variabile d'ambiente. Con True nessun nuovo BUY; presa e rilascio della staffetta non lo toccano.
        self.kill_switch = False
        # Approvazione degli ordini da Telegram (voce 104): None con BOT_MODE=auto (il ciclo non cambia di un byte).
        # `notify(testo, buttons=None) -> bool` lo collega main.py (core/telegram_bot.py); None = Telegram spento.
        self.approvals: Approvals | None = (Approvals(int(cfg.approval_ttl_minutes))
                                            if getattr(cfg, "bot_mode", "auto") == "approval" else None)
        self.notify: Callable[..., bool] | None = None
        self._last_error_notified: str | None = None   # ultimo errore del ciclo già avvisato su Telegram
        self._data_bad_notified = False                # dati non affidabili già avvisati (e poi di nuovo buoni)
        self._no_telegram_logged = False
        self._repropose_rule: str | None = None        # /riproponi: nome fisso nuovo per la preparazione
        self._exit_wants_sell = False                  # uscita della strategia in attesa di approvazione, questo ciclo
        # ENTRY_AFTER_NEW_CROSS: True finché, dopo l'avvio, non si è visto un segnale a 0 (niente BUY fino ad allora).
        self._await_cross = bool(getattr(cfg, "entry_after_new_cross", False))
        self._last_risk_note: str | None = None     # ultima nota delle protezioni (per il livello del log)
        # La serie del bot non va espulsa dalla cache dai backtest della dashboard.
        if hasattr(self.fetcher, "pin"):
            self.fetcher.pin(self.symbol, cfg.data_period, cfg.data_interval)
        self.signal_history: deque[dict] = deque(maxlen=200)
        # Una riga per ciclo su dati veri (non con la serie mock di ripiego): /api/bot/equity.
        self.equity_history: deque[dict] = deque(maxlen=EQUITY_HISTORY_MAX)
        self._months_cache: tuple | None = None        # (chiave, istante monotono, risposta) di equity_months
        self._months_lock = threading.Lock()           # una sola lettura dei mesi alla volta
        path = str(getattr(cfg, "state_db_path", "") or "").strip()
        if path and broker is None:
            # Un broker passato da fuori (tools/bot_once.py, prove) ha il suo stato altrove.
            self._open_state_store(path)

    # ------------------------------------------------------- Archivio (voce 14)
    def _open_state_store(self, path: str) -> None:
        """
        Apre l'archivio e, se contiene un'istantanea, riprende conto (riconciliato con
        `PaperBroker.from_state`), segnali, cicli, memoria del rifiuto e protezioni. Un archivio
        illeggibile non si sostituisce mai con un conto nuovo: il motore parte, ma con gli ordini
        sospesi (`_store_block`) e senza scrivere sul file. Solo con il broker paper.
        """
        if not isinstance(self.broker, PaperBroker):
            reason = f"STATE_DB_PATH vale solo con il broker paper (BROKER={self.cfg.broker!r}): archivio spento"
            self._state_db_off = {"enabled": False, "path": os.path.basename(path), "reason": reason}
            logger.warning("%s", reason)
            return
        from core.state_store import StateStore, StateStoreError   # sqlite3 solo con l'archivio acceso

        store = StateStore(path)
        self.state_store = store
        try:
            store.open()
            snap = store.load()
            if snap is None:
                logger.info("Archivio %s nuovo: si parte dal conto iniziale e lo si scrive a ogni ciclo.", store.name)
                return
            broker = PaperBroker.from_state(snap["broker_state"])
            broker.set_costs(fee_bps=self.cfg.fee_bps, slippage_bps=self.cfg.slippage_bps)
            rejection = snap["last_rejection"]
            uncertain = parse_uncertain_symbols(snap["uncertain_symbols"])
            approvals_state = snap.get("approvals")
        except (StateStoreError, ValueError, TypeError, KeyError) as exc:
            # Illeggibile, vuoto senza essere nuovo, in uso da un altro processo, cartella mancante.
            store.suspended = (f"archivio {store.name} non utilizzabile, ordini sospesi (il file resta com'è e "
                               f"non si riparte da un conto nuovo): {type(exc).__name__}: {store.public(exc)}")
            store.close()
            logger.error("%s", store.suspended)
            return
        self.broker = self.executor.broker = broker
        self.executor.last_rejection = tuple(rejection) if rejection else None
        self.executor.uncertain_symbols = uncertain          # voce 99: i simboli bloccati restano bloccati
        self.kill_switch = bool(snap["kill_switch"])         # voce 102: e il kill_switch resta attivo
        if self.approvals is not None:
            self._restore_approvals(approvals_state)
        self.signal_history.extend(snap["signal_history"])
        self.last_signal = snap["last_signal"]
        self.cycles = snap["cycles"]
        if self.protection is not None and snap["risk_state"] is not None:
            try:
                self.protection.load_state(snap["risk_state"])
            except ValueError as exc:      # come in bot_once: le protezioni ripartono da zero
                note = f"risk_state dell'archivio illeggibile ({exc}): le protezioni ripartono da zero"
                self.protection.last_note = note        # visibile in /api/status["risk"]
                logger.warning("Archivio %s: %s.", store.name, note)
        store.loaded, store.loaded_cycles = True, snap["cycles"]
        logger.info("Archivio %s caricato: %d cicli, %d ordini eseguiti.", store.name, self.cycles, len(broker.orders))

    def flatten(self, timeout: float = 60.0, command_id: str | None = None) -> dict:
        """
        «Chiudi tutto e ferma» (voce 102, POST /api/bot/flatten): kill_switch = True (salvato prima della
        vendita), poi con il lock del ciclo (attesa al massimo `timeout` secondi) vende l'intera posizione al
        prezzo dell'ultimo ciclo con motivo `manual_flatten` e salva di nuovo. Il nome fisso dell'ordine è legato al
        comando (`command_id`: l'Idempotency-Key, o l'ora del comando se manca), non alla candela: due «Chiudi
        tutto» in momenti diversi sulla stessa candela non si scambiano per lo stesso ordine. Non ferma il loop: lo fa chi
        chiama. Restituisce {order, skipped, busy, saved, kill_switch}: `busy` se un ciclo teneva il lock (nessuna
        vendita, ma il kill_switch resta attivo); `skipped` è il motivo se non si è venduto.
        """
        self.kill_switch = True
        logger.warning("Chiudi tutto e ferma su %s: kill_switch attivo, nessun nuovo BUY finché non si preme Riprendi.",
                       self.symbol)
        if self.approvals is not None:
            for item in self.approvals.cancel_all():
                self._notify(f"Proposta {item.side} {item.symbol} annullata: Chiudi tutto e ferma")
        self._save_controls()
        if not self._cycle_lock.acquire(timeout=timeout):
            logger.error("Chiudi tutto e ferma su %s: un ciclo è ancora in corso dopo %.0f s, posizione non venduta "
                         "(kill_switch attivo).", self.symbol, timeout)
            return {"order": None, "skipped": "un ciclo è ancora in corso: posizione non venduta, riprova",
                    "busy": True, "saved": False, "kill_switch": True}
        try:
            order, skipped = None, None
            position = self.broker.get_position(self.symbol)
            if not position or position <= 0:
                skipped = f"nessuna posizione da vendere su {self.symbol}"
            else:
                skipped = self._gate_reason()
            if skipped is None:
                last = getattr(self.broker, "last_prices", {}).get(self.symbol)
                if last is None and isinstance(self.last_signal, dict):
                    last = self.last_signal.get("close")
                if not (isinstance(last, (int, float)) and last > 0):
                    skipped = f"prezzo dell'ultimo ciclo non disponibile per {self.symbol}: posizione non venduta"
                else:
                    stamp = (self.last_signal or {}).get("timestamp") if isinstance(self.last_signal, dict) else None
                    stamp = stamp or _now()[:16]
                    command = command_id or datetime.now(timezone.utc).strftime("%H%M%S%f")
                    order, skipped = self.executor.send(
                        OrderIntent(self.symbol, "SELL", position, float(last), MANUAL_FLATTEN_REASON),
                        client_id=make_client_id(stamp, self.symbol, "SELL", f"{MANUAL_FLATTEN_REASON}-{command}"),
                        since=_now())
                    if order is not None and order.status == STATUS_FILLED and self.exits is not None:
                        self.exits.flat()
            if order is not None:
                self._notify_order(order, "Chiudi tutto e ferma")
                logger.warning("Chiudi tutto e ferma su %s: %s %s eseguito a %.4f (%s)", self.symbol, order.side,
                               order.quantity, order.price, order.status)
            elif skipped:
                logger.warning("Chiudi tutto e ferma su %s: nessuna vendita (%s)", self.symbol, skipped)
        finally:
            self._cycle_lock.release()
        saved = self._save_controls()
        return {"order": order.to_dict() if order is not None else None, "skipped": skipped, "busy": False,
                "saved": saved, "kill_switch": True}

    def resume_buys(self) -> dict:
        """«Riprendi» (voce 102, POST /api/bot/resume): toglie il kill_switch. Non riavvia il bot."""
        was = self.kill_switch
        self.kill_switch = False
        logger.warning("Riprendi su %s: kill_switch tolto (era %s), i nuovi BUY tornano possibili dal prossimo "
                       "ciclo; il bot non è stato riavviato.", self.symbol, "attivo" if was else "già spento")
        return {"kill_switch": False, "was_active": was, "saved": self._save_controls()}

    def unblock(self, symbol: str) -> dict:
        """
        Toglie `symbol` da `uncertain_symbols` (voce 99, POST /api/bot/unblock) e salva subito nell'archivio.
        `KeyError` se non è bloccato. Il blocco si toglie solo a mano: nessuna risoluzione automatica.
        """
        blocked = self.executor.uncertain_symbols.pop(symbol)
        logger.warning("Simbolo %s sbloccato a mano (ordine %s con esito incerto): nuovi ordini di nuovo possibili.",
                       symbol, blocked.get("client_id"))
        saved = self._save_controls()
        return {"symbol": symbol, "uncertain_symbols": self.controls_status()["uncertain_symbols"],
                "saved": saved, "detail": f"{symbol} sbloccato: i nuovi ordini sono di nuovo possibili"}

    def _save_controls(self) -> bool:
        """
        Salva subito nell'archivio, fuori ciclo, i campi dei comandi d'emergenza (e il conto con gli ordini
        nuovi). True se salvato; False con archivio spento o sospeso, o se la scrittura non riesce (errore in
        `state_db.last_error` e nei log, come per i cicli).
        """
        store = self.state_store
        if store is None or store.suspended:
            return False
        try:
            state = self.broker.to_state()
            PaperBroker.from_state(json.loads(json.dumps(state)))
            store.record_controls(broker_state=state, kill_switch=self.kill_switch,
                                  uncertain_symbols=self.controls_status()["uncertain_symbols"],
                                  **self._approvals_kwargs())
        except Exception as exc:
            store.failed(exc)
            logger.error("Archivio %s: scrittura dei comandi non riuscita: %s", store.name, store.last_error)
            return False
        return True

    @property
    def store_block(self) -> str | None:
        """
        Motivo per sospendere gli ordini dato dall'archivio (illeggibile, cancellato, in uso da un
        altro processo), o None. Lo usano il ciclo, /api/status e /api/data-health.
        """
        return self.state_store.suspended if self.state_store is not None else None

    @property
    def _store_block(self) -> str | None:
        return self.store_block

    def _archive(self, signal: dict, info) -> None:
        """
        Scrive il ciclo nell'archivio, se acceso: una transazione. Un errore non ferma il ciclo:
        va nei log (ERROR) e in /api/status["state_db"]. Lo stato del conto si salva solo se si
        ricarica (come in bot_once): altrimenti resta l'ultimo buono.
        """
        store = self.state_store
        if store is None or store.suspended:
            return
        try:
            state = self.broker.to_state()
            PaperBroker.from_state(json.loads(json.dumps(state)))
            store.record_cycle(
                broker_state=state, signal=signal, signal_history=list(self.signal_history),
                risk_state=self.protection.to_state() if self.protection is not None else None,
                last_rejection=self.executor.last_rejection, cycles=self.cycles, symbol=self.symbol,
                account=self.broker.get_account(), equity_row=not bool(getattr(info, "fallback", False)),
                kill_switch=self.kill_switch, uncertain_symbols=self.controls_status()["uncertain_symbols"],
                **self._approvals_kwargs())
        except Exception as exc:
            store.failed(exc)
            logger.error("Archivio %s: scrittura del ciclo non riuscita (il ciclo resta valido): %s",
                         store.name, store.last_error)
            if store.suspended:
                logger.error("%s", store.suspended)

    # ------------------------------------------------------------ Stato
    @property
    def _last_rejection(self) -> tuple | None:
        """(lato, quantità, cassa) dell'ultimo BUY rifiutato: la memoria è dell'`Executor`."""
        return self.executor.last_rejection

    @_last_rejection.setter
    def _last_rejection(self, value: tuple | None) -> None:
        self.executor.last_rejection = value

    def controls_status(self) -> dict:
        """Campi dei comandi d'emergenza (voci 99 e 102) per /api/status e status.json; `status()` non cambia."""
        return {"kill_switch": bool(self.kill_switch),
                "uncertain_symbols": [{"symbol": sym, **info}
                                      for sym, info in sorted(self.executor.uncertain_symbols.items())]}

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def status(self) -> dict:
        try:
            account = self.broker.get_account()
        except NotImplementedError:
            account = {"broker": self.broker.name, "detail": "account non disponibile (placeholder)"}
        if self.store_block and self.state_store is not None and not self.state_store.loaded \
                and self.state_store.writes == 0:
            # Archivio illeggibile all'avvio: il conto in memoria è nuovo e non quello vero; meglio
            # dirlo che mostrare 10 000 come se fosse il saldo.
            account = {"broker": self.broker.name,
                       "detail": f"conto non disponibile: {self.store_block}", "archive_suspended": True}
        params = self.strategy.params
        strategy_params = dataclasses.asdict(params) if dataclasses.is_dataclass(params) else dict(vars(params))
        if self.exits is not None and not self._exits_loaded:
            self._load_exits()      # prima del primo ciclo (BOT_ENABLED=false, riavvio): lo stato salvato
        return {
            "running": self.is_running,
            "symbol": self.symbol,
            "strategy": self.strategy.name,
            "params": {
                # Finestre dell'incrocio di medie; None per una strategia che non le ha (RSI/MACD).
                "short_window": getattr(params, "short_window", None),
                "long_window": getattr(params, "long_window", None),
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
                # Dimensionamento usato (contratto I19): percent, fixed o volatility, con la regola di
                # sizer_from_settings, e i parametri del rischio fisso (SIZER_*), nomi di /api/backtest.
                "sizer": _sizer_name(self.cfg),
                "risk_pct": float(getattr(self.cfg, "sizer_risk_pct", 1.0)),
                "atr_mult": float(getattr(self.cfg, "sizer_atr_mult", 2.0)),
                "atr_window": int(getattr(self.cfg, "sizer_atr_window", 14)),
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
            # Tutti i parametri della strategia, qualunque sia (RSI/MACD compresa).
            "strategy_params": json.loads(json.dumps(strategy_params, default=str)),
            # Protezioni (voce 23) e archivio (voce 14): None se spenti.
            "risk": self.protection.status() if self.protection is not None else None,
            # Filtro del consenso tecnico (voce 42, contratto I20): None se spento.
            "rating_filter": self.rating_filter.status() if self.rating_filter is not None else None,
            # Uscite della strategia nel bot (voce 37b, contratto I23): None con gli stop spenti.
            "strategy_exits": self.exits.status() if self.exits is not None else None,
            "state_db": (self.state_store.status() if self.state_store is not None else self._state_db_off),
        }

    # ------------------------------------------------------- Un ciclo
    def run_cycle(self) -> dict:
        """
        Esegue un singolo ciclo (sincrono):
            1. scarica i dati più recenti
            2. calcola il segnale e ne fa un `Target` (1 -> long, 0 -> flat)
            3. il `RiskManager` può fermare gli ordini (dati di ripiego o vecchi; anche l'archivio
               illeggibile li sospende) e, con le protezioni accese, togliere un BUY o chiedere
               l'uscita con una nota (pausa, stop del bot), senza sospendere gli ordini
            4. il `Sizer` dimensiona l'acquisto, l'`Executor` invia l'ordine
            5. registra l'esito nel dizionario del segnale

        Si confronta lo *stato* del segnale con la posizione reale (invece di
        reagire solo all'evento di crossover): è più robusto a riavvii del
        servizio (deploy e riavvii del container).
        """
        if not self._cycle_lock.acquire(blocking=False):
            raise CycleBusy("Un ciclo è già in esecuzione.")
        try:
            self._exit_wants_sell = False
            self.expire_approvals()
            data, info = self.fetcher.get_ohlcv_with_info(
                self.symbol, self.cfg.data_period, self.cfg.data_interval
            )
            data = _check_index(data)
            info = _naive_info(info)
            price = float(data["close"].iloc[-1])  # ultimo prezzo disponibile
            if not (math.isfinite(price) and price > 0):
                # Errore del ciclo, prima di valorizzare il conto o inviare ordini: un prezzo 0 o
                # NaN in `last_prices` renderebbe lo stato salvato non più caricabile.
                raise ValueError(f"Prezzo dell'ultima barra non valido per {self.symbol}: {price!r} "
                                 "(atteso un numero finito maggiore di 0)")

            # Il segnale si calcola solo sulle candele chiuse (punto 12): la candela in
            # formazione si scarta qualunque sia l'intervallo, e una candela già valutata con la
            # stessa strategia non si ricalcola. Prezzo, rischio e ordini invece sì, a ogni ciclo.
            closed, short = self.data_readiness(data, info)
            quality = self.candle_quality(data, closed)
            quality_block = self.quality_block(quality)
            if not short:
                signal_key = self._signal_key(closed, info)
                try:
                    signal, reused = self._evaluate(closed, signal_key)
                except ValueError:
                    # La strategia vuole più barre del suo riscaldamento (RSI/MACD): si misura il
                    # minimo, e se sono troppo poche è «dati insufficienti», come nel backtest.
                    short = self._short_after_rejection(data, closed)
                    if short is None:
                        raise
            if short:
                # Senza abbastanza candele chiuse niente segnale né ordini: il motivo va in
                # `orders_blocked` (e quindi in blocked_cycles e in /api/status).
                signal_key, reused = None, False
                signal = {"timestamp": closed.index[-1].isoformat() if len(closed) else None,
                          "close": round(float(closed["close"].iloc[-1]), 4) if len(closed) else None,
                          "signal": None, "action": "HOLD"}
            signal["signal_bar_close"] = signal["close"]
            signal["close"] = round(price, 4)

            # Il conto si valorizza solo a prezzi veri: con la serie mock di ripiego
            # l'equity salterebbe (BTC a ~100 invece che a decine di migliaia).
            if isinstance(self.broker, PaperBroker) and not info.fallback:
                self.broker.mark_price(self.symbol, price)

            position = self.broker.get_position(self.symbol)
            exit_order, exit_fired, exit_skip = None, None, None
            if self.exits is not None:
                # Uscite della strategia sulle candele chiuse, prima del controllo del rischio (che poi vede la
                # posizione già chiusa): solo con dati veri e ordini non sospesi; qualità e «dati insufficienti» no.
                position, exit_order, exit_fired, exit_skip = self._strategy_exits(closed, info, position)
            target = target_from_signal(self.symbol, signal["signal"]) if signal["signal"] in (0, 1) else None
            # Dati di ripiego (mock al posto di Yahoo) o vecchi: si calcola il
            # segnale ma non si inviano ordini (punto 1 del Piano). Le protezioni (voce 23) vedono
            # candela, equity e prezzo d'ingresso; non sospendono gli ordini, scrivono una nota.
            if self.rating_filter is not None:
                self.rating_filter.last_check = None   # esito del filtro solo se valuta in questo ciclo
            context = self._risk_context(info, price, position, closed)
            decision = self.risk.review(target, context)
            # Candele non valide (DATA_QUALITY_BLOCK): sospesi solo i nuovi BUY, le uscite (SELL, stop) passano.
            hard_block = "; ".join(r for r in (short, self._store_block, decision.blocked) if r) or None
            self.last_hard_block = hard_block
            blocked = "; ".join(r for r in (short, self._store_block, quality_block, decision.blocked) if r) or None
            if signal["signal"] == 0 and not info.fallback and not hard_block:
                # Da qui un segnale a 1 è un incrocio nuovo: solo con dati veri e ordini non sospesi (il blocco della
                # qualità delle candele sospende solo i nuovi BUY: non conta qui).
                self._await_cross = False
                if self.exits is not None:
                    self.exits.signal_flat()           # uscita della strategia: rientro di nuovo possibile
            # BUY dovuto e tolto dalle protezioni (pausa, niente rientro dopo lo stop): «saltato» con la nota,
            # come nel backtest a eventi (backtest/event_driven.py), non un blocco degli ordini.
            risk_skip = decision.note if (decision.target is None and decision.note and target is not None
                                          and target.weight > 0 and position <= 0) else None
            target = None if short else decision.target
            if self.approvals is not None:
                # La proposta lasciata cadere (scaduta o «Lascia stare») si rifà solo se il segnale cambia lato.
                wanted = None
                if self._exit_wants_sell:
                    wanted = "SELL"
                elif target is not None and target.weight > 0 and position <= 0:
                    wanted = "BUY"
                elif target is not None and target.weight == 0 and position > 0:
                    wanted = "SELL"
                self.approvals.sync_declined(self.symbol, wanted)
            if self.notify is not None:
                self._notify_data_trust(decision.blocked)
            if decision.note:
                # WARNING quando la nota cambia (pausa iniziata, stop), INFO quando si ripete a ogni ciclo.
                level = logger.warning if decision.note != self._last_risk_note else logger.info
                level("Protezioni su %s: %s", self.symbol, decision.note)
            self._last_risk_note = decision.note
            # Solo dopo il controllo: se la provenienza non si legge, /api/status resta sull'ultima buona.
            self.last_data_info = info
            self._short_data = short
            self._quality = quality
            self._track_quality_block(quality, hard_block)
            order = exit_order  # uscita della strategia di questo ciclo (al massimo un ordine per ciclo)
            skipped = exit_skip  # BUY dovuto ma non inviato (o uscita in attesa): il motivo va nel segnale
            rating_note = None  # BUY negato dal filtro del consenso (RATING_FILTER)
            if hard_block:
                # Il blocco dei soli nuovi BUY per la qualità delle candele ha il suo log (_track_quality_block).
                logger.warning("Ordini sospesi su %s: %s", self.symbol, blocked)
            if hard_block:
                pass
            elif target is not None and target.weight > 0 and position <= 0 and self.kill_switch:
                skipped = KILL_SWITCH_TEXT             # solo BUY: SELL, stop delle protezioni e uscite passano
                logger.info("%s", skipped)
            elif target is not None and target.weight > 0 and position <= 0 and quality_block:
                pass                                   # nuovo BUY sospeso: il motivo è in orders_blocked
            elif target is not None and target.weight > 0 and position <= 0 and self.exits is not None \
                    and self.exits.stopped:
                # Dopo un'uscita della strategia: niente rientro con il segnale ancora a 1.
                skipped = self.exits.reentry_text()
                logger.info("%s", skipped)
            elif target is not None and target.weight > 0 and position <= 0 and self._await_cross:
                skipped = ("BUY non inviato: dopo l'avvio si entra solo dopo un incrocio nuovo da 0 a 1 "
                           "(ENTRY_AFTER_NEW_CROSS)")
                logger.info("%s", skipped)
            elif target is not None and target.weight > 0 and position <= 0 and \
                    (rating_note := self._rating_review(target, context)) is not None:
                skipped = rating_note                  # filtro del consenso, per ultimo: niente BUY
            elif target is not None and target.weight > 0 and position <= 0:
                # Volatilità della candela del segnale (ultima chiusa, mai quella in formazione), solo per un
                # dimensionatore che la usa (SIZER=volatility): gli altri non la calcolano.
                market = self.sizer.market_view(closed) if hasattr(self.sizer, "market_view") else None
                sizing = self._size_buy(price, target, position, market)
                if sizing.intent is not None:
                    # Stesso BUY già rifiutato con la stessa cassa e un prezzo non più basso: non
                    # ripeterlo a ogni ciclo.
                    key = self.executor.rejection_key(sizing.intent)
                    skipped = self.executor.repeated(sizing.intent, key) or self._gate_reason()
                    if skipped is None and self.approvals is not None:
                        # BOT_MODE=approval (voce 104): ordine preparato e proposto su Telegram, non inviato.
                        skipped = self._prepare_approval(
                            sizing.intent, bar=closed.index[-1], reason=sizing.intent.reason,
                            client_id=make_client_id(closed.index[-1], self.symbol, "BUY", self._approval_rule()))
                    elif skipped is None:
                        # Rifiutato: resta tra i rifiutati del broker e nella memoria dell'Executor.
                        # Nome fisso dell'ordine (voce 99): candela chiusa del segnale, non l'ora del ciclo.
                        sent, skipped = self.executor.send(
                            sizing.intent, key=key, since=_now(),
                            client_id=make_client_id(closed.index[-1], self.symbol, "BUY", self.strategy.name))
                        if sent is not None:
                            order = sent
                        if self.exits is not None and sent is not None and sent.status == STATUS_FILLED:
                            self.exits.open_trade(entry_bar=pd.Timestamp(data.index[-1]).isoformat(),
                                                  entry_price=sent.price, order_id=sent.id)
                else:
                    skipped = sizing.skipped or f"BUY saltato: quantità nulla per {self.symbol}"
                    logger.warning("%s", skipped)
            elif target is not None and target.weight == 0 and position > 0:
                skipped = self._gate_reason()
                if skipped is None and self.approvals is not None and not self._protection_exit(target):
                    # Vendita della strategia: chiede l'approvazione; le uscite delle protezioni partono da sole.
                    intent = exit_intent(target, position, price)
                    skipped = self._prepare_approval(
                        intent, bar=closed.index[-1], reason=intent.reason,
                        client_id=make_client_id(closed.index[-1], self.symbol, "SELL", self._approval_rule()))
                elif skipped is None:
                    sent, skipped = self.executor.send(
                        exit_intent(target, position, price), since=_now(),
                        client_id=make_client_id(closed.index[-1], self.symbol, "SELL", self.strategy.name))
                    if sent is not None:
                        order = sent
                    if self.exits is not None and sent is not None and sent.status == STATUS_FILLED:
                        self.exits.flat()

            if order is not None and self.notify is not None:
                self._notify_order(order)
            if skipped is None and not blocked and risk_skip:
                skipped = risk_skip
            # `crossover` = evento sull'ultima barra; `action` = ciò che il bot ha fatto davvero.
            signal["crossover"] = signal["action"]
            signal["action"] = order.side if order and order.status == STATUS_FILLED else "HOLD"
            signal["order"] = order.to_dict() if order else None
            signal["skipped"] = skipped
            signal["data_source"] = info.source
            signal["orders_blocked"] = blocked
            signal["evaluated_at"] = _now()
            signal["signal_key"] = signal_key
            signal["signal_reused"] = reused
            if self.protection is not None or self.rating_filter is not None or decision.note is not None:
                # Solo con le protezioni o il filtro del consenso accesi (o un controllo che scrive note):
                # senza, il segnale resta quello di sempre.
                signal["risk_note"] = "; ".join(n for n in (decision.note, rating_note) if n) or None
            if self.rating_filter is not None and self.rating_filter.last_check is not None:
                # Il filtro ha valutato un BUY dovuto in questo ciclo: etichetta, saldo, candela e se è passato.
                signal["rating_filter"] = dict(self.rating_filter.last_check)
            if self.exits is not None:
                # Stato delle uscite (sopravvive a status.json e all'archivio) e uscita di questo ciclo.
                signal["strategy_exit"] = {"state": self.exits.to_state(), "fired": exit_fired}

            self.last_signal = signal
            self.signal_history.append(signal)
            self.last_run_at = signal["evaluated_at"]
            self.last_error = None
            self._last_error_notified = None
            self.cycles += 1
            self._archive(signal, info)
            self._record_equity(signal, info)
            logger.info(
                "Ciclo #%d %s: close=%.2f signal=%s action=%s order=%s",
                self.cycles, self.symbol, price, signal["signal"], signal["action"],
                order.side if order else "-",
            )
            return signal
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.exception("Errore durante il ciclo di trading")
            self._notify_cycle_error(exc)
            raise
        finally:
            self._cycle_lock.release()

    # ------------------------------------------------ Approvazione da Telegram (voce 104)
    @staticmethod
    def _protection_exit(target) -> bool:
        """
        Uscita delle protezioni (RISK_STOP_LOSS_PCT e, dopo la PR #16, i limiti giornalieri): parte senza
        approvazione e viene solo notificata. STOP_LOSS_PCT/TAKE_PROFIT_PCT/TRAILING_PCT della strategia no.
        """
        import core.pipeline as pipeline
        reasons = (RISK_STOP_REASON,) + tuple(getattr(pipeline, "RISK_DAILY_REASONS", ()))
        return target is not None and target.weight == 0 and target.reason in reasons

    def _approval_rule(self) -> str:
        """Regola del nome fisso dell'ordine: la strategia; con /riproponi un suffisso nuovo (altro nome)."""
        return self.strategy.name + (f"-{self._repropose_rule}" if self._repropose_rule else "")

    def _notify(self, text: str, buttons: list | None = None) -> bool:
        """Messaggio su Telegram, se configurato. Mai un'eccezione; True se inviato."""
        send = self.notify
        if send is None:
            return False
        try:
            return bool(send(text, buttons=buttons) if buttons else send(text))
        except Exception as exc:                  # noqa: BLE001 - la notifica non ferma né il ciclo né un ordine
            logger.warning("Notifica Telegram non inviata (%s)", type(exc).__name__)
            return False

    def _sim_suffix(self) -> str:
        return f" ({_approval.SIMULATION_TEXT})" if isinstance(self.broker, PaperBroker) else ""

    def _notify_order(self, order, label: str | None = None) -> None:
        """Esito di un ordine (eseguito o rifiutato), in tutte le modalità, se Telegram è configurato."""
        if self.notify is None:
            return
        what = f"{order.side} {order.quantity:g} {order.symbol} a {order.price:.4f}"
        if order.status == STATUS_FILLED:
            text = f"Ordine eseguito: {what}"
            if getattr(order, "reason", None):
                text += f" (motivo: {order.reason})"
        else:
            text = f"Ordine rifiutato dal broker: {what}: {getattr(order, 'reason', None) or order.status}"
        if label:
            text = f"{label}. {text}"
        self._notify(text + self._sim_suffix())

    def _notify_cycle_error(self, exc: BaseException) -> None:
        if self.notify is None:
            return
        text = f"{type(exc).__name__}: {exc}"
        if text == self._last_error_notified:
            return
        self._last_error_notified = text
        self._notify(f"Errore del ciclo di trading: {text[:300]}")

    def _notify_data_trust(self, blocked: str | None) -> None:
        if blocked and not self._data_bad_notified:
            self._data_bad_notified = True
            self._notify(f"Dati non affidabili su {self.symbol}: ordini sospesi ({blocked[:300]})")
        elif not blocked and self._data_bad_notified:
            self._data_bad_notified = False
            self._notify(f"Dati di nuovo affidabili su {self.symbol}: ordini di nuovo possibili")

    def _approvals_kwargs(self) -> dict:
        return {"approvals": self.approvals.to_state()} if self.approvals is not None else {}

    def _restore_approvals(self, state) -> None:
        """Ordini in attesa dall'archivio: restano approvabili se non scaduti; le scadute le chiude il primo giro."""
        loaded = self.approvals.load_state(state)
        if loaded:
            logger.warning("Archivio: %d ordini in attesa di approvazione ripresi (nessuno parte da solo; "
                           "le scadute si chiudono al primo giro).", len(loaded))

    def _protections_text(self) -> str:
        parts = []
        if self.protection is not None:
            st = self.protection.status()
            if st["stop_loss_pct"] > 0:
                parts.append(f"stop {st['stop_loss_pct']:g}%")
            if st["max_drawdown_pct"] > 0:
                parts.append(f"drawdown massimo {st['max_drawdown_pct']:g}%")
            if st["paused"]:
                parts.append("in pausa")
        if self.exits is not None and self.exits.enabled:
            parts.append("stop e target della strategia")
        if self.kill_switch:
            parts.append("kill_switch attivo")
        return ", ".join(parts) or "nessuna attiva"

    def _account_text(self) -> str:
        try:
            account = self.broker.get_account()
            return (f"liquidità {float(account['cash']):.2f}, posizione {self.broker.get_position(self.symbol):g} "
                    f"{self.symbol}, equity {float(account['equity']):.2f}")
        except Exception:                               # noqa: BLE001 - un conto non leggibile non blocca la proposta
            return "non disponibile"

    def _prepare_approval(self, intent: OrderIntent, *, bar, reason: str, client_id: str) -> str:
        """
        Ordine dimensionato e protetto come sempre, ma non inviato: preparato in attesa (stato pending_approval) e
        proposto su Telegram con due messaggi (dettagli; riga corta con i tasti). Restituisce il motivo di «non
        inviato» che va in signal["skipped"]. Telegram non risponde o non è configurato: nessuna proposta.
        """
        ap = self.approvals
        if self.notify is None:
            if not self._no_telegram_logged:
                self._no_telegram_logged = True
                logger.error("%s", NO_TELEGRAM_TEXT)
            return NO_TELEGRAM_TEXT
        waiting = ap.waiting(intent.symbol)
        if waiting is not None:
            return f"{waiting.side} in attesa di approvazione su Telegram ({waiting.id})"
        item = ap.prepare(symbol=intent.symbol, side=intent.side, quantity=intent.quantity,
                          bar_price=intent.reference_price, bar=pd.Timestamp(bar).isoformat(), reason=reason,
                          client_id=client_id, now=self._now(), simulation=isinstance(self.broker, PaperBroker))
        if item is None:
            return (f"{intent.side} già proposto e non confermato: si rifà se il segnale cambia lato o con "
                    "/riproponi su Telegram")
        sent = self._notify(_approval.details_text(item, protections=self._protections_text(),
                                                   account=self._account_text()))
        sent = sent and self._notify(_approval.short_text(item), buttons=[
            ("✅ Procedi", f"ok:{item.id}"), ("❌ Lascia stare", f"no:{item.id}")])
        if not sent:
            ap.close(item.id, _approval.CANCELED)
            logger.warning("Telegram non risponde: ordine %s %s non proposto, nessun ordine nuovo in approvazione "
                           "(posizioni sorvegliate e protezioni attive)", intent.side, intent.symbol)
            return "ordine non proposto: Telegram non risponde, nessun ordine nuovo in approvazione"
        self._save_controls()
        logger.info("Ordine %s %s %s preparato in attesa di approvazione (%s, scade %s)", intent.side, intent.quantity,
                    intent.symbol, item.id, item.expires_at)
        return f"{intent.side} in attesa di approvazione su Telegram ({item.id})"

    def expire_approvals(self) -> None:
        """Chiude le attese scadute con un messaggio «scaduta»: nessun ordine parte."""
        ap = self.approvals
        if ap is None:
            return
        expired = ap.expire(self._now())
        for item in expired:
            logger.info("Ordine in attesa %s (%s %s) scaduto: nessun ordine", item.id, item.side, item.symbol)
            self._notify(f"Scaduta: {item.side} {item.symbol} non eseguito, nessun ordine. "
                         "/riproponi per ricontrollare il segnale.")
        if expired:
            self._save_controls()

    def approve(self, approval_id: str) -> str:
        """
        «✅ Procedi» (voce 104): entro la scadenza e una volta sola (`claim`), ricontrolla protezioni e budget sui
        prezzi di adesso; se passano l'ordine parte con lo stesso nome fisso, altrimenti messaggio col motivo.
        Dopo la scadenza o su un ordine già chiuso: nessun ordine e risposta «scaduta». Restituisce la risposta
        breve del tasto.
        """
        ap = self.approvals
        if ap is None:
            return "approvazioni spente (BOT_MODE=auto)"
        item, why = ap.claim(approval_id, self._now())
        if why is not None:
            if item is not None:
                self._notify(f"Scaduta: {item.side} {item.symbol} non eseguito, nessun ordine.")
                self._save_controls()
            logger.info("«Procedi» su un ordine non più valido (%s): nessun ordine", why)
            return why
        if not self._cycle_lock.acquire(timeout=APPROVE_LOCK_TIMEOUT):
            ap.release(item.id)
            return CYCLE_BUSY_TEXT
        try:
            status, text = self._execute_approved(item)
        except Exception as exc:                     # noqa: BLE001 - mai un ordine a metà senza saperlo
            logger.exception("Esecuzione dell'ordine approvato %s non riuscita", item.id)
            status, text = _approval.REFUSED, f"errore ({type(exc).__name__}): controlla i log, ordine non confermato"
        finally:
            self._cycle_lock.release()
        ap.close(item.id, status)
        self._save_controls()
        if status == _approval.REFUSED:
            self._notify(f"{item.side} {item.symbol} non eseguito: {text}")
        return text[:180]

    def _execute_approved(self, item) -> tuple[str, str]:
        """Ricontrollo sui prezzi di adesso e invio; (stato finale, testo). Con il lock del ciclo."""
        symbol, side = item.symbol, item.side
        data, info = self.fetcher.get_ohlcv_with_info(symbol, self.cfg.data_period, self.cfg.data_interval)
        data, info = _check_index(data), _naive_info(info)
        price = float(data["close"].iloc[-1])
        if not (math.isfinite(price) and price > 0):
            return _approval.REFUSED, f"prezzo di adesso non valido ({price!r})"
        if getattr(info, "fallback", False):
            return _approval.REFUSED, "dati di ripiego: ordine non inviato"
        blocked = self._block_reason(info) or self._store_block
        if blocked:
            return _approval.REFUSED, f"ordini sospesi: {blocked}"
        closed, short = self.data_readiness(data, info)
        if short:
            return _approval.REFUSED, short
        if isinstance(self.broker, PaperBroker):
            self.broker.mark_price(symbol, price)
        position = self.broker.get_position(symbol)
        if side == "BUY":
            if self.kill_switch:
                return _approval.REFUSED, KILL_SWITCH_TEXT
            quality = self.quality_block(self.candle_quality(data, closed))
            if quality:
                return _approval.REFUSED, quality
            if position > 0:
                return _approval.REFUSED, f"posizione già aperta su {symbol}: BUY non più valido"
            quantity = item.quantity
        else:
            if position <= 0:
                return _approval.REFUSED, f"nessuna posizione da vendere su {symbol}: SELL non più valido"
            quantity = min(item.quantity, position)
        if self.protection is not None:
            # Solo le protezioni, su una copia: la revisione aggiorna lo stato (picco, pausa) e non va fatta due volte.
            target = Target(symbol, 1.0 if side == "BUY" else 0.0, "signal" if side == "BUY" else item.reason)
            decision = copy.deepcopy(self.protection).review(target, self._risk_context(info, price, position, closed))
            if decision.target is None:
                return _approval.REFUSED, decision.note or "bloccato dalle protezioni"
        if side == "BUY":
            cash = self.executor.cash()
            if cash is None:
                return _approval.REFUSED, "liquidità non disponibile"
            fee = float(getattr(self.broker, "fee_bps", self.strategy.params.fee_bps))
            fill = price * (1 + float(getattr(self.broker, "slippage_bps", self.cfg.slippage_bps)) / 10_000)
            if _fit(quantity, fill, fee, cash) < quantity:
                return _approval.REFUSED, (f"budget insufficiente: {quantity:g} {symbol} a {fill:.4f} (fee {fee:g} "
                                           f"bps) non entrano in {cash:.2f} di liquidità")
        gate = self._gate_reason()
        if gate:
            return _approval.REFUSED, gate
        reason = item.reason if item.reason in ("signal",) + tuple(_ORDER_REASONS) else "signal"
        order, skipped = self.executor.send(OrderIntent(symbol, side, quantity, price, reason),
                                            client_id=item.client_id, since=_now())
        if order is None:
            return _approval.REFUSED, skipped or "ordine non inviato"
        self._notify_order(order, "Approvato")
        if order.status != STATUS_FILLED:
            return _approval.REJECTED, f"rifiutato dal broker: {order.reason or order.status}"
        if self.exits is not None:
            if side == "BUY":
                self.exits.open_trade(entry_bar=pd.Timestamp(data.index[-1]).isoformat(), entry_price=order.price,
                                      order_id=order.id)
            else:
                scan = self.exits.scan(closed) if reason in BOT_EXIT_REASONS else None
                if scan is not None and scan.hit is not None:
                    self.exits.commit_exit(scan, order)
                else:
                    self.exits.flat()
        return _approval.SENT, f"eseguito: {order.side} {order.quantity:g} {symbol} a {order.price:.4f}"

    def decline(self, approval_id: str) -> str:
        """«❌ Lascia stare»: ordine annullato; la stessa proposta non si rifà finché il segnale non cambia lato."""
        ap = self.approvals
        item = ap.decline(approval_id) if ap is not None else None
        if item is None:
            return _approval.EXPIRED_TEXT
        logger.info("Ordine in attesa %s (%s %s) annullato dall'utente", item.id, item.side, item.symbol)
        self._save_controls()
        return "annullato"

    def repropose(self) -> str:
        """
        /riproponi: ricontrolla il segnale sui prezzi di adesso (un ciclo) e, se vale ancora, rifà il giro con una
        preparazione nuova e un nome fisso nuovo; la proposta lasciata cadere torna possibile.
        """
        ap = self.approvals
        if ap is None:
            return "approvazioni spente (BOT_MODE=auto)"
        if ap.waiting(self.symbol) is not None:
            return "c'è già un ordine in attesa: toccalo oppure aspetta la scadenza"
        ap.forget_declined(self.symbol)
        self._repropose_rule = "rip" + datetime.now(timezone.utc).strftime("%H%M%S%f")
        try:
            signal = self.run_cycle()
        except CycleBusy:
            return "ciclo in corso, riprova tra poco"
        except Exception as exc:                     # noqa: BLE001
            return f"errore del ciclo ({type(exc).__name__}): vedi i log"
        finally:
            self._repropose_rule = None
        if ap.waiting(self.symbol) is not None:
            return "Segnale ancora valido: nuova proposta inviata."
        return f"Niente da riproporre: {signal.get('skipped') or 'il segnale non chiede un ordine'}"

    def approval_status(self) -> dict | None:
        """Per /api/status["approval"]: modalità, scadenza e ordini in attesa; None con BOT_MODE=auto."""
        ap = self.approvals
        if ap is None:
            return None
        return {"mode": "approval", "ttl_minutes": ap.ttl_minutes, "pending": ap.snapshot()}

    def approval_text(self) -> str:
        """Risposta di /stato."""
        ap = self.approvals
        lines = [f"Modalità: {'approval' if ap is not None else 'auto'}{self._sim_suffix()}",
                 f"Simbolo: {self.symbol}, posizione {self.broker.get_position(self.symbol):g}",
                 f"kill_switch: {'attivo' if self.kill_switch else 'spento'}",
                 f"Bot: {'attivo' if self.is_running else 'fermo'}"]
        if ap is not None:
            pend = ap.snapshot()
            lines.append("In attesa: " + ("; ".join(f"{p['side']} {p['quantity']:g} {p['symbol']} ({p['id']}, "
                                                    f"scade {p['expires_at'][11:16]} UTC)" for p in pend)
                                          if pend else "nessuno"))
        return "\n".join(lines)

    # ------------------------------------------------ Qualità delle candele (voce 25)
    def candle_quality(self, data, closed=None) -> dict:
        """
        Qualità delle candele (contratti I14 e I18): `validate_ohlcv` sull'intera serie scaricata (solo
        informazione) più `block` (DATA_QUALITY_BLOCK), `window`, il controllo delle candele che decidono gli
        ordini (le ultime `bars_needed` chiuse, quelle del segnale, più la barra del prezzo del ciclo) con
        `window.recent_gaps` (buchi dell'ultima ora sulla serie intera, `utils.candle_checks.recent_gaps`),
        `block_reasons` e `blocked_since`. Con il calendario della borsa del simbolo.

        Solo con DATA_QUALITY_BLOCK i nuovi BUY si sospendono, per errori dentro `window` ("candle_errors") o
        per buchi recenti ("recent_gaps"); una candela rotta o un buco vecchi restano avvisi. Non tocca lo
        stato del blocco (lo chiama anche /api/data-health): `blocked_since` è quello in corso o adesso, e lo
        aggiorna solo il ciclo (`_track_quality_block`). Cambia solo la memoria dei log: `_quality_note` (WARNING
        o INFO degli errori) e `_calendar_stale_warned` (il WARNING delle tabelle scadute, una volta sola). Un
        controllo che fallisce non ferma il ciclo né sospende gli ordini: scheletro I14 con `ok` None ed `error`.
        """
        block = bool(getattr(self.cfg, "data_quality_block", False))
        market = infer_market(self.symbol)
        interval = self.cfg.data_interval
        try:
            out = validate_ohlcv(data, interval, market, symbol=self.symbol)
            tail = closed.iloc[-self.bars_needed:] if closed is not None and len(closed) else data.iloc[:0]
            last = data.iloc[-1:]
            span = pd.concat([tail, last]) if not len(last) or last.index[0] not in tail.index else tail
            win = validate_ohlcv(span, interval, market, symbol=self.symbol)
            recent = recent_gaps(data, interval, market, symbol=self.symbol)
        except Exception as exc:
            logger.error("Controllo della qualità delle candele non riuscito: %s: %s", type(exc).__name__, exc)
            return {**report_skeleton(interval, market), "block": block,
                    "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                    "window": {"bars": None, "ok": None, "errors": [], "recent_gaps": None},
                    "block_reasons": [], "blocked_since": None}
        self._warn_stale_calendar(out.get("calendar"), data)
        out["block"] = block
        out["window"] = {"bars": win["bars"], "ok": win["ok"], "errors": win["errors"], "recent_gaps": recent}
        reasons = []
        if block and win["ok"] is False:
            reasons.append("candle_errors")
        if block and recent.get("gaps"):
            reasons.append("recent_gaps")
        out["block_reasons"] = reasons
        out["blocked_since"] = (self._quality_blocked_since or _utc_iso(self._now())) if reasons else None
        note = "; ".join(out["errors"]) or None
        if note:
            # WARNING quando il problema cambia, INFO quando si ripete a ogni ciclo (come le protezioni).
            level = logger.warning if note != self._quality_note else logger.info
            level("Candele di %s non valide: %s%s", self.symbol, note,
                  " (nuovi BUY sospesi: DATA_QUALITY_BLOCK)" if block and not win["ok"] else "")
        self._quality_note = note
        return out

    @staticmethod
    def quality_block(quality: dict | None) -> str | None:
        """
        Motivo per sospendere i nuovi BUY: solo con DATA_QUALITY_BLOCK, per gli errori nelle candele che
        decidono gli ordini (`window`) e per i buchi dell'ultima ora (`window.recent_gaps`), uniti con «; ».
        Le uscite passano lo stesso. Un dizionario senza `block_reasons` (prima del giro 7) vale solo per gli errori.
        """
        if not quality or not quality.get("block"):
            return None
        window = quality.get("window") or {}
        reasons = quality.get("block_reasons")
        if reasons is None:
            reasons = ["candle_errors"] if window.get("ok") is False else []
        texts = []
        if "candle_errors" in reasons:
            texts.append(f"candele non valide fra le {window.get('bars')} che decidono gli ordini: "
                         f"{'; '.join(window.get('errors') or [])}: nessun nuovo BUY (DATA_QUALITY_BLOCK; le uscite passano)")
        if "recent_gaps" in reasons:
            recent = window.get("recent_gaps") or {}
            last = recent.get("last") or {}
            texts.append(RECENT_GAPS_BLOCK_TEXT.format(n=recent.get("gaps"), start=last.get("from"), end=last.get("to")))
        return "; ".join(texts) or None

    def _warn_stale_calendar(self, calendar: dict | None, data) -> None:
        """WARNING, una volta sola, quando i dati superano l'ultimo anno delle tabelle delle festività."""
        through = (calendar or {}).get("holidays_through")
        if self._calendar_stale_warned or not through or not len(data):
            return
        year = pd.Timestamp(data.index[-1]).year
        if year > int(through):
            self._calendar_stale_warned = True
            logger.warning("Calendario %s di %s: festività note fino al %s, dati del %s. Fuori dalle tabelle i buchi "
                           "contano solo dentro lo stesso giorno di borsa: aggiorna utils/market_calendar.py.",
                           calendar.get("name"), self.symbol, through, year)

    @property
    def quality_alert_after(self) -> pd.Timedelta:
        """Dopo quanto il blocco per la qualità delle candele diventa un ERROR: max(2 ore, 2 candele)."""
        return max(QUALITY_ALERT_AFTER, 2 * candle_duration(self.cfg.data_interval))

    def _track_quality_block(self, quality: dict | None, hard_block: str | None = None) -> None:
        """
        Stato del blocco per la qualità delle candele dopo un ciclo: `blocked_since` (azzerato allo sblocco),
        WARNING quando i motivi cambiano e INFO al massimo una volta all'ora quando si ripetono; ERROR se i nuovi
        BUY restano sospesi da più di `quality_alert_after` (max(2 ore, 2 candele)), poi con la stessa cadenza, con
        il testo anche in `quality_alert`. Con un'altra sospensione in corso (`hard_block`: dati vecchi o mercato
        chiuso, dati insufficienti, archivio) niente avviso e l'attesa riparte da questo ciclo.
        """
        self.quality_alert = None
        now = self._now()
        reasons = tuple((quality or {}).get("block_reasons") or ())
        if not reasons:
            if self._quality_blocked_since is not None:
                if (quality or {}).get("error"):
                    logger.warning("Controllo della qualità delle candele di %s non riuscito: il blocco dei nuovi BUY "
                                   "non si applica in questo ciclo (%s).", self.symbol, quality.get("error"))
                else:
                    logger.info("Nuovi BUY di nuovo consentiti su %s: qualità delle candele a posto.", self.symbol)
            self._quality_blocked_since = self._quality_alerted_at = self._quality_info_at = None
            self._quality_reasons = ()
            return
        text = self.quality_block(quality) or ", ".join(reasons)
        if reasons != self._quality_reasons:
            logger.warning("Nuovi BUY sospesi su %s per la qualità delle candele: %s", self.symbol, text)
            self._quality_info_at = now
        elif self._quality_info_at is None or now - self._quality_info_at >= pd.Timedelta(hours=1):
            logger.info("Nuovi BUY sospesi su %s per la qualità delle candele: %s", self.symbol, text)
            self._quality_info_at = now
        self._quality_reasons = reasons
        self._quality_blocked_since = quality.get("blocked_since") or _utc_iso(now)
        if hard_block:
            # Un'altra sospensione ha la precedenza (e il suo log): l'avviso non avanza, l'attesa riparte da qui.
            self._quality_alerted_at = _utc_iso(now)
            return
        after = self.quality_alert_after
        since = _naive_or_none(self._quality_blocked_since)
        alerted = _naive_or_none(self._quality_alerted_at)
        if since is not None and now - since > after and (alerted is None or now - alerted >= after):
            self.quality_alert = QUALITY_ALERT_TEXT.format(after=_duration_text(after), reason=text)
            self._quality_alerted_at = _utc_iso(now)
            logger.error("Qualità delle candele di %s: %s", self.symbol, self.quality_alert)

    def restore_quality_block(self, blocked_since, alerted_at=None, reasons=None) -> str | None:
        """
        Riprende `blocked_since`, l'ultimo avviso e gli ultimi motivi (per il livello del log) salvati dal bot
        senza VM in status.json. Valori non leggibili si ignorano: si riparte da zero e il motivo torna (None se
        tutto a posto).
        """
        if isinstance(reasons, list) and all(r in QUALITY_BLOCK_REASONS for r in reasons):
            self._quality_reasons = tuple(reasons)
        problems = []
        for name, value in (("quality_blocked_since", blocked_since), ("quality_alerted_at", alerted_at)):
            if value is not None and _naive_or_none(value) is None:
                problems.append(f"{name} non valido ({value!r})")
        if problems:
            self._quality_blocked_since = self._quality_alerted_at = None
            return "; ".join(problems)
        self._quality_blocked_since = _utc_iso(_naive_or_none(blocked_since)) if blocked_since else None
        self._quality_alerted_at = _utc_iso(_naive_or_none(alerted_at)) if alerted_at else None
        return None

    # ------------------------------------------- Uscite della strategia (voce 37b)
    def _load_exits(self) -> None:
        """
        Prima volta: stato delle uscite da `last_signal` (status.json o archivio); illeggibile = WARNING.

        Atomico e una volta sola (lock e doppio controllo): una richiesta di stato che ha visto «non caricato» prima
        che il primo ciclo caricasse e magari uscisse non ricarica il last_signal salvato, che riporterebbe lo stato
        a prima dell'uscita. Una lettura di /api/status non riporta mai indietro lo stato.
        """
        with self._exits_load_lock:
            if self._exits_loaded:
                return
            try:
                self._load_exits_once()
            finally:
                self._exits_loaded = True

    def _load_exits_once(self) -> None:
        saved = self.last_signal.get("strategy_exit") if isinstance(self.last_signal, dict) else None
        if not isinstance(saved, dict) or saved.get("state") is None:
            return                              # nessuno stato salvato: con una posizione aperta si ricostruisce
        try:
            self.exits.load_state(saved["state"])
        except ValueError as exc:
            note = f"stato delle uscite della strategia illeggibile ({exc}): si ricostruisce"
            self.exits.note = note
            logger.warning("Uscite della strategia su %s: %s.", self.symbol, note)

    def _strategy_exits(self, closed, info, position):
        """
        Passo delle uscite della strategia (`StrategyExits`, regola `EXIT_BOT_RULE`):
        (posizione dopo, ordine d'uscita o None, `last_exit` se eseguita in questo ciclo, motivo della staffetta).
        Con dati di ripiego o vecchi, o l'archivio sospeso, niente controllo e lo stato non avanza: le candele si
        controllano al prossimo ciclo buono. Una staffetta che blocca lascia lo stato com'è.
        """
        exits = self.exits
        if not self._exits_loaded:
            self._load_exits()
        if getattr(info, "fallback", False) or self._store_block or self._block_reason(info):
            return position, None, None, None
        if not position or position <= 0:
            exits.flat()
            return position, None, None, None
        if not len(closed):
            # Nessuna candela chiusa: niente da controllare e niente da cui ricostruire (lo stato non avanza).
            return position, None, None, None
        entry = _entry_order(self.broker, self.symbol, position)
        entry_price = _real(getattr(entry, "price", None)) if entry is not None else None
        if entry is None or entry_price is None or entry_price <= 0:
            note = ("posizione aperta senza un BUY eseguito nel registro del broker: uscite della strategia "
                    "non controllate")
            if exits.note != note:
                logger.warning("Uscite della strategia su %s: %s.", self.symbol, note)
            exits.note = note
            return position, None, None, None
        trade = exits.trade
        if trade is None or trade.get("entry_order_id") != str(entry.id):
            exits.rebuild(entry_price=entry_price, order_id=str(entry.id), bars=closed,
                          entry_time=getattr(entry, "timestamp", None))
            logger.warning("Uscite della strategia su %s: %s.", self.symbol, exits.note)
        scan = exits.scan(closed)
        if scan.hit is None:
            exits.commit(scan)
            return position, None, None, None
        hit = scan.hit
        gate = self._gate_reason()
        if gate is not None:
            logger.info("Uscita della strategia su %s in attesa (%s sulla candela %s, livello %.4f): %s",
                        self.symbol, hit.reason, hit.bar, hit.price, gate)
            return position, None, None, gate
        if self.approvals is not None:
            # Voce 104: stop e target della strategia non sono «protezioni»: chiedono l'approvazione. Lo stato delle
            # uscite non avanza (come con il cancello): la candela si ricontrolla finché non si decide.
            self._exit_wants_sell = True
            held = self._prepare_approval(
                OrderIntent(self.symbol, "SELL", position, hit.price, hit.reason), bar=hit.bar, reason=hit.reason,
                client_id=make_client_id(hit.bar, self.symbol, "SELL", self.strategy.name))
            return position, None, None, held
        order, skipped = self.executor.send(
            OrderIntent(self.symbol, "SELL", position, hit.price, hit.reason), since=_now(),
            client_id=make_client_id(hit.bar, self.symbol, "SELL", self.strategy.name))
        if order is None:
            # Già inviata o simbolo bloccato per esito incerto (voce 99): lo stato non avanza, come con il cancello.
            logger.info("Uscita della strategia su %s in attesa (%s sulla candela %s): %s",
                        self.symbol, hit.reason, hit.bar, skipped)
            return position, None, None, skipped
        if order.status != STATUS_FILLED:
            logger.error("Uscita della strategia su %s rifiutata dal broker (%s sulla candela %s): %s",
                         self.symbol, hit.reason, hit.bar, order.reason)
            return self.broker.get_position(self.symbol), order, None, None
        exits.commit_exit(scan, order)
        logger.warning("Uscita della strategia su %s: %s sulla candela %s, livello %.4f, eseguita a %.4f",
                       self.symbol, hit.reason, hit.bar, hit.price, order.price)
        return self.broker.get_position(self.symbol), order, dict(exits.last_exit), None

    def _gate_reason(self) -> str | None:
        """
        Motivo per non inviare l'ordine dato dal cancello (`order_gate`), o None. Non sospende gli ordini
        (`orders_blocked`): l'ordine è solo saltato. Un cancello che solleva vale come «via libera», come
        una sonda della VM che fallisce (VM giù): l'errore va nei log.
        """
        gate = self.order_gate
        if gate is None:
            return None
        try:
            reason = gate()
        except Exception as exc:
            logger.error("Cancello degli ordini non riuscito (%s): ordine inviato", type(exc).__name__)
            return None
        return str(reason) if reason else None

    def _record_equity(self, signal: dict, info) -> None:
        """
        Riga di equity del ciclo, solo su dati veri (con la serie mock di ripiego il prezzo è finto) e solo
        con il broker paper: con un broker vero ogni lettura del conto sarebbe una richiesta di rete in più.
        """
        broker = self.broker
        if getattr(info, "fallback", False) or not isinstance(broker, PaperBroker):
            return
        # Stessi conti di PaperBroker.get_account (cassa + posizioni × ultimo prezzo, arrotondati a 2
        # decimali) senza ricalcolare il registro degli ordini a ogni ciclo.
        market_value = sum(q * broker.last_prices.get(s, 0.0) for s, q in broker.positions.items())
        account = {"cash": round(broker.cash, 2), "equity": round(broker.cash + market_value, 2),
                   "positions": dict(broker.positions)}
        self.equity_history.append(equity_row(signal, account, self.symbol))

    def equity(self, limit: int = 500) -> dict:
        """
        Storia dell'equity per /api/bot/equity (contratto I13): ultime `limit` righe, dalla più vecchia.
        {"symbol", "initial_capital", "source": "memory" | "state_db" | "state_db+memory", "rows": [{EQUITY_ROW_FIELDS}]}
        "state_db+memory": archivio con scritture fallite, completato con i cicli in memoria di questo processo.
        """
        limit = max(int(limit), 1)
        source, rows = "memory", None
        store = self.state_store
        if store is not None and not store.suspended:
            # Archivio acceso: la storia sopravvive ai riavvii. Se non si legge, quella in memoria.
            try:
                rows, source = store.equity_rows(limit), "state_db"
            except Exception as exc:
                logger.warning("Archivio %s: storia dell'equity non leggibile (%s), uso quella in memoria",
                               store.name, type(exc).__name__)
                rows = None
        if rows is None:
            source, rows = "memory", list(self.equity_history)[-limit:]
        else:
            # Scritture fallite: l'archivio non ha quei cicli. Si aggiungono dalla memoria del processo, così
            # l'ultima riga è sempre il conto attuale (source "state_db+memory").
            # Solo le righe in memoria dentro la finestra letta dall'archivio (o più nuove): quelle più vecchie
            # non mancano, sono solo fuori da `limit`. "state_db+memory" solo se dopo il taglio resta almeno
            # una riga presa dalla memoria.
            stored = {r.get("timestamp") for r in rows}
            start = str(rows[0].get("timestamp") or "") if rows else ""
            extra = [dict(r, _memory=True) for r in self.equity_history
                     if r.get("timestamp") not in stored and str(r.get("timestamp") or "") >= start]
            if extra:
                rows = sorted(rows + extra, key=lambda r: str(r.get("timestamp") or ""))[-limit:]
                if any(r.get("_memory") for r in rows):
                    source = "state_db+memory"
        return {"symbol": self.symbol,
                "initial_capital": _real(getattr(self.broker, "initial_cash", None)) or self.cfg.initial_capital,
                "source": source, "rows": [{k: r.get(k) for k in EQUITY_ROW_FIELDS} for r in rows]}

    def equity_months(self) -> dict:
        """
        Mesi del conto paper del bot per /api/bot/equity/monthly (voce 60, contratto I27):
        {"symbol", "initial_capital", "source": "state_db" | "memory", "rule", "first", "last", "cycles", "months",
        "summary", "notes"}. Con l'archivio acceso tutti i cicli registrati (aggregato SQL, non tutte le righe);
        se non si legge, WARNING e memoria. A differenza di `equity()` i cicli non scritti non si recuperano dalla
        memoria: una nota lo dice. Mai chiamata dal ciclo del bot.
        Cache di 60 s con chiave (fonte, scritture, scritture fallite) o (memoria, cicli, righe); una sola lettura
        alla volta: chi arriva mentre un'altra è in corso aspetta e riceve la copia appena messa in cache.
        """
        hit = self._months_cached()
        if hit is not None:
            return hit
        with self._months_lock:
            hit = self._months_cached()          # la lettura appena finita di un'altra richiesta
            if hit is not None:
                return hit
            return self._months_read()

    def _months_key(self) -> tuple[tuple, object]:
        """(chiave della cache dei mesi, archivio da leggere o None)."""
        store = self.state_store
        if store is not None and not store.suspended:
            return ("state_db", store.writes, store.failed_writes), store
        return ("memory", self.cycles, len(self.equity_history)), None

    def _months_cached(self) -> dict | None:
        key, _ = self._months_key()
        cached = self._months_cache
        if cached is not None and cached[0] == key and _monotonic() - cached[1] < BOT_MONTHS_CACHE_SECONDS:
            return copy.deepcopy(cached[2])
        return None

    def _months_read(self) -> dict:
        """Legge i mesi (archivio o memoria) e li mette in cache; da chiamare con `_months_lock` tenuto."""
        key, store = self._months_key()
        now = _monotonic()
        source, digests, notes = "memory", None, []
        if store is not None:
            before = getattr(store, "last_months_read", None)
            try:
                digests, skipped = store.equity_month_digests()
                source = "state_db"
            except Exception as exc:
                # Il ripiego resta in cache con la chiave dell'archivio: al massimo 60 s o fino alla prossima
                # scrittura (riuscita o fallita), non una query e un WARNING a ogni richiesta.
                logger.warning("Archivio %s: mesi del bot non leggibili (%s), uso la memoria",
                               store.name, type(exc).__name__)
                digests = None
            else:
                timing = getattr(store, "last_months_read", None)
                if timing is not None and timing is not before and timing[1] > BOT_MONTHS_SLOW_SECONDS:
                    logger.warning("Archivio %s: mesi del bot letti in %.1f s con il lock dell'archivio tenuto "
                                   "(il ciclo che scrive aspetta), dopo %.1f s di attesa del lock",
                                   store.name, timing[1], timing[0])
        if digests is None:
            digests, skipped = month_digests(list(self.equity_history))
            notes.append(BOT_MONTHS_MEMORY)
        elif store.failed_writes > 0:
            notes.append(BOT_MONTHS_FAILED_WRITES)
        out = {"symbol": self.symbol,
               "initial_capital": _real(getattr(self.broker, "initial_cash", None)) or self.cfg.initial_capital,
               "source": source, "rule": BOT_MONTHS_RULE, **monthly_from_digests(digests, skipped), "notes": notes}
        self._months_cache = (key, now, out)
        return copy.deepcopy(out)

    def _risk_context(self, info, price: float, position, closed) -> RiskContext:
        """
        Contesto del controllo del rischio: candela chiusa su cui si decide, equity con i valori
        esatti del broker (cassa + posizione × close dell'ultima candela chiusa) e prezzo d'ingresso
        della posizione aperta.
        Nessuna richiesta in più al broker: si leggono solo attributi (None se mancano).
        """
        cash = _real(getattr(self.broker, "cash", None))
        pos = _real(position)
        # Picco e drawdown sul close dell'ultima candela chiusa, come close[t] nel backtest a eventi;
        # il prezzo del ciclo (`price`, candela in formazione) resta per lo stop. Senza candele
        # chiuse si usa il prezzo del ciclo.
        mark = _real(float(closed["close"].iloc[-1])) if len(closed) else None
        mark = mark if mark is not None and mark > 0 else price
        equity = cash + pos * mark if cash is not None and pos is not None else None
        account = AccountView(cash=cash, position=pos,
                              fee_bps=getattr(self.broker, "fee_bps", self.strategy.params.fee_bps),
                              slippage_bps=getattr(self.broker, "slippage_bps", self.cfg.slippage_bps))
        bar = pd.Timestamp(closed.index[-1]).isoformat() if len(closed) else None
        return RiskContext(data_info=info, price=price, account=account, bar=bar, equity=equity,
                           entry_price=_entry_price(self.broker, self.symbol, pos))

    # ------------------------------------------- Candele chiuse (punto 12)
    def data_readiness(self, data, info) -> tuple:
        """
        (candele chiuse, motivo «dati insufficienti» o None) per i dati scaricati: la stessa regola
        per il ciclo e per `/api/data-health`. Normalizza indice (UTC senza fuso; `ValueError` se
        non è un indice di date crescente e senza duplicati) e `info`, poi conta le candele chiuse
        contro `bars_needed`. Non chiama la strategia: se `generate_signals` rifiuta dati che
        bastano per il suo riscaldamento, il ciclo lo scopre valutando (`_short_after_rejection`).
        """
        data = _check_index(data)
        info = _naive_info(info)
        if not len(data):
            return data, f"dati insufficienti: 0 candele chiuse, ne servono {self.bars_needed}: nessun ordine"
        return self._closed_bars(data, info)

    def _now(self) -> pd.Timestamp:
        """Ora del motore (`clock`) in UTC senza fuso."""
        return _naive_utc(self.clock())

    def _block_reason(self, info) -> str | None:
        return _block_reason(info, self._now())

    @property
    def bars_needed(self) -> int:
        """
        Candele chiuse minime per valutare il segnale, le stesse con cui il backtest valuta la
        prima barra: `warmup_bars() + 1` della strategia e, se `generate_signals` ne vuole di più,
        quelle: `signal_min_bars` del backtest a eventi, misurato la prima volta che la strategia
        rifiuta le candele chiuse, oppure il minimo che dichiara con `InsufficientDataError` (con
        dati abbondanti non serve e non costa nulla). Per l'incrocio di medie è
        `long_window` (prima era `long_window + 1`: con un segnale già a 1 sulla prima barra il bot
        comprava una barra dopo il backtest).
        """
        base = max(int(self.strategy.warmup_bars()) + 1, 1)
        if self._min_bars is not None and self._min_bars[0] == self._strategy_id():
            return max(base, self._min_bars[1])
        return base

    def _strategy_id(self) -> str:
        params = self.strategy.params
        params = dataclasses.asdict(params) if dataclasses.is_dataclass(params) else dict(vars(params))
        return json.dumps([_code_fingerprint(type(self.strategy)), params], sort_keys=True, default=str)

    def _short_after_rejection(self, data, closed) -> str | None:
        """
        `generate_signals` ha rifiutato le candele chiuse (ValueError): misura una volta le barre
        minime che accetta (`signal_min_bars` del backtest a eventi; conta solo il numero, quindi
        si misura su tutti i dati scaricati) e restituisce il motivo «dati insufficienti» se le
        chiuse sono meno di quelle, altrimenti None (l'errore è un altro e resta un errore del ciclo).
        """
        base = self.bars_needed
        try:
            self.strategy.generate_signals(data.copy())
        except InsufficientDataError as exc:
            # Troppe poche barre anche con tutti i dati scaricati (la strategia lo dice): «dati
            # insufficienti» con il minimo della strategia, non un errore del ciclo (contratto I1).
            found = _INSUFFICIENT.search(str(exc))
            need = max(base, int(found.group(1))) if found else max(base, len(data) + 1)
            # Si ricorda come il minimo misurato: bars_needed e data_readiness (/api/data-health) lo usano.
            self._min_bars = (self._strategy_id(), need)
            return f"dati insufficienti: {len(closed)} candele chiuse, ne servono {need}: nessun ordine"
        except ValueError:
            # Rifiuta anche tutti i dati scaricati per un altro motivo (colonne, valori): resta
            # l'errore della strategia.
            return None
        from backtest.event_driven import signal_min_bars   # locale: il backtest importa core.pipeline
        need = max(base, int(signal_min_bars(self.strategy, data, guess=base)))
        self._min_bars = (self._strategy_id(), need)
        if len(closed) < need:
            return f"dati insufficienti: {len(closed)} candele chiuse, ne servono {need}: nessun ordine"
        return None

    def _closed_bars(self, data, info) -> tuple:
        """
        (candele chiuse di `data`, motivo per non valutare o None). L'ultima candela è chiusa
        solo se inizio + durata + un margine (un minuto, al massimo un quinto della durata) è
        passato sia per `clock()` sia per l'ora del download (`info.fetched_at`): dati presi
        dalla cache o da un feed in ritardo non chiudono una candela che, quando sono stati
        scaricati, era ancora in formazione. Senza l'ora del download (`fetched_at` mancante o
        ≤ 0) l'ultima candela resta aperta (regola prudente: al massimo una candela di ritardo);
        quella prima è chiusa perché ne esiste già una più nuova. Vale per ogni intervallo: con SPY giornaliero la
        candela di oggi si usa dalla mezzanotte UTC dopo. La candela in formazione non si usa
        mai: se le chiuse sono meno di `bars_needed` (`warmup_bars() + 1` della strategia), niente
        segnale e niente ordini.
        """
        duration = candle_duration(self.cfg.data_interval)
        fetched = _fetched_time(info)
        end = pd.Timestamp(data.index[-1]) + duration + _close_margin(self.cfg.data_interval)
        closed = data if fetched is not None and end <= min(self._now(), fetched) else data.iloc[:-1]
        need = self.bars_needed
        if len(closed) < need:
            return closed, f"dati insufficienti: {len(closed)} candele chiuse, ne servono {need}: nessun ordine"
        return closed, None

    def _signal_key(self, closed, info) -> dict:
        """
        Cosa identifica una valutazione: ultima candela chiusa (inizio e close), fonte,
        simbolo, intervallo, strategia e parametri. Passa da JSON, così quella salvata in
        status.json (bot senza VM) si confronta con quella nuova.
        """
        params = self.strategy.params
        # Finestra dell'impronta: long_window per l'incrocio di medie (chiave di sempre), altrimenti le
        # barre che la strategia usa.
        window = getattr(params, "long_window", None) or self.bars_needed - 1
        params = dataclasses.asdict(params) if dataclasses.is_dataclass(params) else dict(vars(params))
        # Impronta delle ultime long_window + 1 close: coglie le correzioni della fonte anche
        # sulle candele prima dell'ultima, che la strategia usa.
        tail = closed["close"].iloc[-(window + 1):].to_numpy(dtype="<f8")
        closes = hashlib.sha256(np.ascontiguousarray(tail).tobytes()).hexdigest()[:16]
        key = {"version": SIGNAL_KEY_VERSION, "symbol": self.symbol, "interval": self.cfg.data_interval,
               "source": info.source, "bar": pd.Timestamp(closed.index[-1]).isoformat(),
               "bar_close": float(closed["close"].iloc[-1]), "closes": closes, "strategy": self.strategy.name,
               "code": _code_fingerprint(type(self.strategy)), "params": params}
        return json.loads(json.dumps(key, default=str))

    def _evaluate(self, closed, key: dict) -> tuple[dict, bool]:
        """
        (segnale della strategia, riusato?). Con la stessa chiave dell'ultima valutazione e la
        stessa funzione di valutazione si riusa il segnale senza ricalcolarlo; la prima volta
        la chiave può venire da `last_signal` (ricaricato da status.json dal bot senza VM).
        """
        method = self.strategy.latest_signal
        evaluator = getattr(method, "__func__", method)
        cache = self._signal_cache
        if cache is None and isinstance(self.last_signal, dict) and self.last_signal.get("signal_key") == key:
            raw = _strategy_output_from(self.last_signal)
            cache = {"key": key, "raw": raw, "evaluator": None} if raw is not None else None
        if cache is not None and cache["key"] == key and cache["evaluator"] in (None, evaluator):
            logger.debug("Segnale di %s riusato: candela %s già valutata.", self.symbol, key["bar"])
            return dict(cache["raw"]), True
        raw = self.strategy.latest_signal(closed)
        self._signal_cache = {"key": key, "raw": dict(raw), "evaluator": evaluator}
        return raw, False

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
        age = bar_age(info.last_bar, self._now())
        out["age_seconds"] = round(age.total_seconds()) if age is not None else None
        # Stesso controllo del ciclo (di norma DataGuard, che ricalcola l'età dei dati adesso),
        # senza target né prezzo. Un RiskManager che non ci riesce non deve far fallire /api/status.
        try:
            out["orders_blocked"] = self.risk.review(None, RiskContext(data_info=info)).blocked
        except Exception as exc:
            out["orders_blocked"] = f"controllo non disponibile: {type(exc).__name__}: {exc}"
        out["quality"] = self._quality
        quality_block = self.quality_block(self._quality)
        if self._short_data or self._store_block or quality_block:  # candele insufficienti o non valide, archivio
            out["orders_blocked"] = "; ".join(
                r for r in (self._short_data, self._store_block, quality_block, out["orders_blocked"]) if r)
        return out

    # ------------------------------------ Consenso tecnico (voce 42, contratto I20)
    @property
    def rating_fetcher(self) -> MarketDataFetcher:
        """
        Fetcher del consenso tecnico (/api/rating e filtro del bot), separato da quello del bot: i suoi
        download non cambiano `last_source_used` né la cache della serie del bot. Creato al primo uso.
        """
        with self._rating_fetcher_lock:
            if self._rating_fetcher is None:
                self._rating_fetcher = MarketDataFetcher(source=self.cfg.data_source, cache_ttl_seconds=300)
            return self._rating_fetcher

    def _rating_review(self, target: Target, context: RiskContext) -> str | None:
        """
        Filtro del consenso per un BUY che partirebbe: None se è spento o lascia passare, altrimenti la
        nota del BUY negato. Log con un prefisso proprio: WARNING quando la nota cambia, INFO quando si ripete.
        """
        if self.rating_filter is None:
            return None
        decision = self.rating_filter.review(target, context)
        note = decision.note if decision.target is None else None
        if note:
            level = logger.warning if note != self._last_rating_note else logger.info
            level("Filtro del consenso su %s: %s", self.symbol, note)
        self._last_rating_note = note
        return note

    def _daily_rating(self) -> dict:
        """
        Consenso 1d del simbolo del bot per `RatingFilter`: candele giornaliere (2 anni) dal fetcher del
        consenso, solo quelle chiuse sia adesso sia all'ora del download (senza l'ora del download l'ultima
        resta aperta, come nel ciclo). Dati di ripiego (mock al posto di Yahoo) → `ValueError`: il filtro
        lo tratta come «non disponibile». Il risultato si riusa per `RATING_FILTER_TTL` secondi; gli
        errori no (il fetcher ha già la sua cache di 5 minuti).
        """
        now = self._now()
        cached = self._rating_cache
        if cached is not None and pd.Timedelta(0) <= now - cached[0] < pd.Timedelta(seconds=RATING_FILTER_TTL):
            return dict(cached[1])
        data, info = self.rating_fetcher.get_ohlcv_with_info(self.symbol, TIMEFRAME_PERIODS["1d"], "1d")
        data = _check_index(data)
        info = _naive_info(info)
        if info.fallback:
            raise ValueError(f"dati di ripiego: {info.source} al posto di {info.requested_source}")
        fetched = _fetched_time(info)
        closed = last_closed(data, "1d", min(now, fetched)) if fetched is not None else data.iloc[:-1]
        rated = technical_rating(closed)
        out = {k: rated.get(k) for k in ("label", "label_text", "score", "bar")}
        if rated.get("reason"):
            out["reason"] = rated["reason"]
        out.update(data_source=info.source, checked_at=now.isoformat())
        self._rating_cache = (now, out)
        return dict(out)

    def _cash(self) -> float | None:
        return self.executor.cash()

    def _size_buy(self, price: float, target: Target, position: float | None = None, market=None):
        """
        Dimensiona l'acquisto per `target` con il `Sizer` del motore; annota il motivo se salta. `market`
        (`MarketView`, contratto I19) arriva al dimensionatore solo se ha `market_view`: quelli a tre argomenti
        continuano a funzionare.
        """
        # Si legge solo ciò che serve: con un broker vero ogni lettura è una richiesta di rete.
        account = account_view(self.broker, self.symbol, position=position, read_position=False,
                               read_cash=getattr(self.sizer, "needs_cash", True),
                               fee_bps=self.strategy.params.fee_bps, slippage_bps=self.cfg.slippage_bps)
        if hasattr(self.sizer, "market_view"):
            sizing = self.sizer.size(target, price, account, market)
        else:
            sizing = self.sizer.size(target, price, account)
        self._buy_skip_reason = None if sizing.intent is not None else sizing.skipped
        return sizing

    def _buy_quantity(self, price: float) -> float:
        """
        Quantità da comprare per entrare del tutto (peso 1) al prezzo `price`:
        fissa (TRADE_QUANTITY > 0) oppure una percentuale della liquidità
        disponibile (POSITION_SIZE_PCT), al netto dei costi e arrotondata per
        difetto a 6 decimali. 0.0 se l'acquisto salta: il motivo è in
        `_buy_skip_reason`. Delega al `Sizer` (core/pipeline.py). Senza candele non c'è
        la volatilità: con SIZER=volatility dà 0.0 con il motivo dell'ATR mancante (il ciclo
        invece passa l'ATR della candela del segnale).
        """
        sizing = self._size_buy(price, Target(self.symbol, 1.0))
        return sizing.intent.quantity if sizing.intent is not None else 0.0

    def strategy_summary(self) -> tuple[str, dict]:
        """
        (nome, parametri specifici) della strategia del bot, per la riga INFO all'avvio (contratto I21): i campi
        di `param_specs` (finestre per le medie mobili, STRATEGY_PARAMS completati dai predefiniti per le altre);
        per una strategia non registrata (test) i parametri sono vuoti.
        """
        params = self.strategy.params
        specs = getattr(type(self.strategy), "param_specs", ()) or ()
        return self.strategy.name, {s.name: getattr(params, s.name, None) for s in specs}

    # ------------------------------------------------------------ Loop
    async def _loop(self) -> None:
        assert self._stop_event is not None
        logger.info("Bot avviato su %s (intervallo %ss).", self.symbol, self.cfg.loop_interval_seconds)
        logger.info("%s", strategy_log_line(self))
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
        # ENTRY_AFTER_NEW_CROSS: a ogni avvio (anche la presa della staffetta) si aspetta un incrocio nuovo.
        self._await_cross = bool(getattr(self.cfg, "entry_after_new_cross", False))
        self._task = asyncio.create_task(self._loop(), name="trading-loop")
        return True

    async def stop(self) -> bool:
        if not self.is_running:
            return False
        assert self._stop_event is not None and self._task is not None
        task = self._task
        self._stop_event.set()
        await task
        # se nel frattempo è partita una task nuova (start durante lo stop) resta quella: non va persa
        if self._task is task:
            self._task = None
        return True
