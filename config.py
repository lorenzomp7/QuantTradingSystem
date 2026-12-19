"""
config.py
=========
Configurazione centralizzata dell'applicazione.

Tutti i parametri sono letti da variabili d'ambiente (12-factor app), così lo
stesso codice gira identico in locale (file `.env`) e sulla VM Oracle
(`deploy/compose.yml`, valori dai secret di GitHub). Nessun segreto è hard-coded.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field

# In locale carichiamo un eventuale file .env; nel container le variabili arrivano da Docker.
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover - python-dotenv è opzionale
    pass


def _env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _env_bps(name: str, default: float) -> float:
    """Costo in punti base: un valore non numerico è un errore di configurazione, non un default."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} deve essere un numero, ricevuto {raw!r}") from exc


def _env_strict_int(name: str, default: int) -> int:
    """Intero di configurazione: vuoto o assente = predefinito; un testo non intero è un errore all'avvio."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} deve essere un numero intero, ricevuto {raw!r}") from exc


_TRUE_WORDS = {"1", "true", "yes", "on"}
_FALSE_WORDS = {"0", "false", "no", "off"}


def _env_strict_float(name: str, default: float) -> float:
    """Numero di configurazione: vuoto o assente = predefinito; un testo non numerico è un errore all'avvio."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} deve essere un numero, ricevuto {raw!r}") from exc


def _env_strict_bool(name: str, default: bool) -> bool:
    """Interruttore rigido: 1/true/yes/on, 0/false/no/off (maiuscole e spazi ai bordi non contano) o vuoto =
    predefinito; ogni altro testo è un errore all'avvio, non un «false» silenzioso."""
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE_WORDS:
        return True
    if raw in _FALSE_WORDS:
        return False
    raise ValueError(f"{name} deve essere 1/true/yes/on o 0/false/no/off (o vuota), ricevuto {os.getenv(name)!r}")


def _env_risk_float(name: str) -> float:
    """
    Soglia di una protezione (in %): vuota o assente = 0 (spenta). Un testo non numerico è un
    errore all'avvio: una protezione che si spegne in silenzio per un refuso non protegge.
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return 0.0
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} deve essere un numero (0 o vuoto = spento), ricevuto {raw!r}") from exc


def _env_risk_int(name: str) -> int:
    """Numero di candele di una protezione: vuoto o assente = 0; non intero = errore all'avvio."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return 0
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} deve essere un numero intero di candele (0 o vuoto = spento), "
                         f"ricevuto {raw!r}") from exc


def _env_limit(name: str, default: int, lo: int, hi: int) -> int:
    """Intero in [lo, hi]; vuoto o assente = predefinito; altro = errore all'avvio."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        value = None
    if value is None or not lo <= value <= hi:
        raise ValueError(f"{name} deve essere un intero tra {lo} e {hi}, ricevuto {raw!r}")
    return value


_SIZERS = ("auto", "percent", "fixed", "volatility")


def _exit_level(name: str, raw, hi: float, inclusive: bool) -> float | None:
    """
    Livello d'uscita della strategia nel bot (STOP_LOSS_PCT, TAKE_PROFIT_PCT, TRAILING_PCT), dalla variabile
    grezza o da un numero: None, vuota o 0 = spento (None); altrimenti numero finito in (0, hi) o (0, hi]
    (gli stessi limiti di `strategy.quant_model.EXIT_LIMITS`). Ogni altro valore è un errore all'avvio.
    """
    value = raw
    if isinstance(raw, str):
        value = None if not raw.strip() else raw
        if value is not None:
            try:
                value = float(value)
            except ValueError:
                value = math.nan          # non numerico: lo rifiuta il controllo sotto, con il testo ricevuto
    if value is None:
        return None
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if ok and value == 0:
        return None
    if not (ok and value > 0 and (value <= hi if inclusive else value < hi)):
        bound = f"{hi:g} (compreso)" if inclusive else f"{hi:g} (escluso)"
        raise ValueError(f"{name} deve essere un numero finito tra 0 (spento) e {bound}, ricevuto {raw!r}")
    return float(value)


@dataclass(frozen=True)
class Settings:
    # --- Applicazione -------------------------------------------------------
    app_name: str = "QuantTradingSystem"
    environment: str = field(default_factory=lambda: os.getenv("ENVIRONMENT", "development"))
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO").upper())

    # Chiave che protegge gli endpoint di controllo (start/stop/run).
    # Se vuota, gli endpoint sono aperti (comodo in locale, sconsigliato in prod).
    control_api_key: str = field(default_factory=lambda: os.getenv("CONTROL_API_KEY", ""))

    # --- Dati di mercato ----------------------------------------------------
    # "yahoo" = dati reali via yfinance (fallback automatico su mock se fallisce)
    # "mock"  = serie sintetica (Geometric Brownian Motion), nessuna rete richiesta
    data_source: str = field(default_factory=lambda: os.getenv("DATA_SOURCE", "yahoo").lower())
    # Default: crypto (mercato aperto 24/7) su candele da 5 minuti -> segnali
    # più volte al giorno. Per azioni su base giornaliera: SYMBOL=SPY,
    # DATA_INTERVAL=1d, DATA_PERIOD=2y.
    symbol: str = field(default_factory=lambda: os.getenv("SYMBOL", "BTC-USD"))
    # Yahoo limita lo storico intraday (5m -> max 60 giorni): il fetcher
    # riduce automaticamente il periodo se troppo lungo per l'intervallo.
    data_period: str = field(default_factory=lambda: os.getenv("DATA_PERIOD", "5d"))
    data_interval: str = field(default_factory=lambda: os.getenv("DATA_INTERVAL", "5m"))

    # --- Strategia ----------------------------------------------------------
    short_window: int = field(default_factory=lambda: _env_int("SHORT_WINDOW", 20))
    long_window: int = field(default_factory=lambda: _env_int("LONG_WINDOW", 50))
    # Strategia del bot per nome (giro 10, voce 72, contratto I21): vuota = moving_average_crossover (le medie
    # mobili di SHORT_WINDOW e LONG_WINDOW, il bot di sempre); rsi_macd_fuzzy = RSI + MACD + stocastico.
    # STRATEGY_PARAMS = oggetto JSON con i soli campi specifici della strategia scelta (es. {"rsi_window": 7});
    # vuota = predefiniti. Capitale, costi e quota restano le variabili di sempre. Lette grezze e normalizzate
    # in __post_init__ (strategy in minuscolo, strategy_params come dict); un valore sbagliato è un errore
    # all'avvio. Con i predefiniti config.py non importa strategy/.
    strategy: str = field(default_factory=lambda: os.getenv("STRATEGY") or "")
    strategy_params: dict = field(default_factory=lambda: os.getenv("STRATEGY_PARAMS") or "")
    initial_capital: float = field(default_factory=lambda: _env_float("INITIAL_CAPITAL", 10_000.0))
    fee_bps: float = field(default_factory=lambda: _env_bps("FEE_BPS", 5.0))
    # Slippage sul prezzo eseguito, a sfavore: acquisti a prezzo × (1 + s), vendite a
    # prezzo × (1 − s). Vale per il paper broker del bot ed è il predefinito dei backtest.
    # 0 = prezzo esatto (come prima); consigliato 5.
    slippage_bps: float = field(default_factory=lambda: _env_bps("SLIPPAGE_BPS", 0.0))
    # Dimensione della posizione: percentuale della liquidità investita a ogni
    # BUY (100 = tutto, come nel backtest). Funziona con qualsiasi prezzo,
    # anche BTC, perché la quantità può essere frazionaria.
    position_size_pct: float = field(default_factory=lambda: _env_float("POSITION_SIZE_PCT", 100.0))
    # Quantità fissa (es. 10 azioni). Se > 0 ha la precedenza su POSITION_SIZE_PCT.
    trade_quantity: float = field(default_factory=lambda: _env_float("TRADE_QUANTITY", 0.0))
    # Dimensionamento (voce 39, contratto I19). SIZER vuota = auto: quantità fissa con TRADE_QUANTITY > 0,
    # altrimenti POSITION_SIZE_PCT (il bot di sempre); percent e fixed li scelgono in modo esplicito;
    # volatility = rischio fisso per trade: a ogni BUY si rischia SIZER_RISK_PCT % della cassa con uno stop
    # teorico a SIZER_ATR_MULT × ATR(SIZER_ATR_WINDOW) della candela del segnale, al massimo
    # POSITION_SIZE_PCT % della cassa (core.pipeline.VolatilitySizer). Spento per predefinito.
    sizer: str = field(default_factory=lambda: (os.getenv("SIZER") or "").strip().lower() or "auto")
    sizer_risk_pct: float = field(default_factory=lambda: _env_strict_float("SIZER_RISK_PCT", 1.0))
    sizer_atr_mult: float = field(default_factory=lambda: _env_strict_float("SIZER_ATR_MULT", 2.0))
    sizer_atr_window: int = field(default_factory=lambda: _env_strict_int("SIZER_ATR_WINDOW", 14))

    # --- Bot ----------------------------------------------------------------
    # Intervallo (secondi) tra un ciclo e l'altro del bot.
    loop_interval_seconds: int = field(default_factory=lambda: _env_int("LOOP_INTERVAL_SECONDS", 60))
    # Avvia automaticamente il bot all'avvio del server (e dopo ogni riavvio).
    auto_start_bot: bool = field(default_factory=lambda: _env_bool("AUTO_START_BOT", True))

    # --- Protezioni del bot (voce 23): tutte spente per predefinito -------------
    # Pausa per i nuovi BUY quando l'equity scende di RISK_MAX_DRAWDOWN_PCT % sotto il picco
    # (serve RISK_COOLDOWN_BARS ≥ 1); la stessa pausa dopo una chiusura in perdita; stop del bot
    # a RISK_STOP_LOSS_PCT % sotto il prezzo d'ingresso. 0 o vuoto = spento.
    risk_max_drawdown_pct: float = field(default_factory=lambda: _env_risk_float("RISK_MAX_DRAWDOWN_PCT"))
    risk_cooldown_bars: int = field(default_factory=lambda: _env_risk_int("RISK_COOLDOWN_BARS"))
    risk_stop_loss_pct: float = field(default_factory=lambda: _env_risk_float("RISK_STOP_LOSS_PCT"))

    # Ingresso solo dopo un incrocio nuovo (voce 14, parte codice): con true, dopo un avvio del bot (o la presa
    # della staffetta) niente BUY finché il segnale non passa da 0 a 1: non si compra a metà di un trend già
    # iniziato. Spento per predefinito.
    entry_after_new_cross: bool = field(default_factory=lambda: _env_bool("ENTRY_AFTER_NEW_CROSS", False))

    # --- Uscite della strategia nel bot (voce 37b, contratto I23): tutte spente per predefinito ----------
    # Stop loss, take profit e trailing stop in % del prezzo d'ingresso eseguito, con la regola del backtest
    # (core.pipeline.EXIT_BOT_RULE): dalla candela chiusa dopo quella dell'acquisto, vendita al livello. Diversi
    # da RISK_STOP_LOSS_PCT (stop delle protezioni, al prezzo del ciclo). Vuota o 0 = spento (None). Si leggono
    # grezze e si validano in __post_init__, così l'errore mostra il valore ricevuto.
    stop_loss_pct: float | None = field(default_factory=lambda: os.getenv("STOP_LOSS_PCT"))
    take_profit_pct: float | None = field(default_factory=lambda: os.getenv("TAKE_PROFIT_PCT"))
    trailing_pct: float | None = field(default_factory=lambda: os.getenv("TRAILING_PCT"))

    # Filtro del consenso tecnico giornaliero (voce 42, contratto I20): off (vuota, predefinito: nessun download),
    # not_sell (BUY solo se il consenso 1d non è «vendita» né «vendita forte») o buy (BUY solo con «acquisto» o
    # «acquisto forte»). Solo i nuovi BUY: vendite e stop passano sempre. Valore sconosciuto = errore all'avvio.
    # Si legge grezza e si normalizza in __post_init__, così l'errore mostra il valore ricevuto.
    rating_filter: str = field(default_factory=lambda: os.getenv("RATING_FILTER") or "")

    # --- Qualità delle candele (voce 25) --------------------------------------
    # Il controllo (utils/candle_checks.py) gira sempre e va in /api/status["data"]["quality"]; con true gli
    # ordini si sospendono quando le candele hanno errori (prezzi ≤ 0 o non numerici, high < low). Spento
    # per predefinito: buchi e volume a zero restano comunque solo avvisi.
    data_quality_block: bool = field(default_factory=lambda: _env_bool("DATA_QUALITY_BLOCK", False))

    # --- Archivio facoltativo (voce 14) -------------------------------------
    # File SQLite con conto, ordini, equity e segnali del bot. Vuoto = spento (stato solo in memoria).
    state_db_path: str = field(default_factory=lambda: os.getenv("STATE_DB_PATH", "").strip())

    # --- Dati ripetibili dei backtest (voce 24, contratto I17) ----------------
    # Cartella dei dati delle ultime prove, per rifarle con `dataset=<impronta>` senza riscaricarli
    # (utils/dataset_store.py). `auto` (predefinito) = cartella temporanea del sistema + qts-datasets
    # (/tmp/qts-datasets nel container: si perde a ogni deploy); vuoto o `off` = spento.
    dataset_dir: str = field(default_factory=lambda: os.getenv("DATASET_DIR", "auto").strip())
    # Limiti dell'archivio: oltre si tolgono i file usati meno di recente. Fuori dai limiti = errore all'avvio.
    dataset_max_files: int = field(default_factory=lambda: _env_limit("DATASET_MAX_FILES", 50, 1, 1000))
    dataset_max_mb: int = field(default_factory=lambda: _env_limit("DATASET_MAX_MB", 100, 1, 10_000))

    # --- Staffetta (solo sul server di riserva, Render) --------------------
    # /health della VM Oracle: se impostato (e AUTO_START_BOT=false) il bot parte qui solo quando la VM non
    # risponde da STANDBY_DOWN_SECONDS e si ferma quando risponde di nuovo da STANDBY_UP_SECONDS (core/standby.py).
    # Contiene l'IP della VM: lo scrive su Render il workflow staffetta-render.yml dal secret VM_HOST.
    standby_primary_url: str = field(default_factory=lambda: os.getenv("STANDBY_PRIMARY_URL", "").strip())
    standby_check_seconds: str = field(default_factory=lambda: os.getenv("STANDBY_CHECK_SECONDS", ""))
    standby_down_seconds: str = field(default_factory=lambda: os.getenv("STANDBY_DOWN_SECONDS", ""))
    standby_up_seconds: str = field(default_factory=lambda: os.getenv("STANDBY_UP_SECONDS", ""))
    # Render imposta RENDER=true nei suoi servizi: lì, senza STANDBY_PRIMARY_URL e con AUTO_START_BOT=false,
    # il bot non partirebbe mai (avviso all'avvio in main.make_relay).
    render: bool = field(default_factory=lambda: _env_bool("RENDER", False))

    # --- Calcoli in background (voce 22, contratto I16) -----------------------
    # POST /api/jobs: backtest e studi in un processo figlio, uno alla volta, con stato e annullamento.
    # I predefiniti sono i valori di produzione (deploy/compose.yml non passa queste variabili): lavori
    # accesi e pubblici come gli studi GET, runner `process` (`thread` solo per sviluppo: l'annullamento
    # non ferma il calcolo), scadenza di 120 s (5-600), al massimo 3 lavori in attesa oltre a quello in
    # corso (0-10). JOBS_REQUIRE_API_KEY=true chiede X-API-Key (CONTROL_API_KEY) per creare e annullare.
    # Gli interruttori JOBS_* sono rigidi (`_env_strict_bool`). Con JOBS_REQUIRE_API_KEY=true e CONTROL_API_KEY
    # vuota il server parte lo stesso (il bot non si ferma per un'impostazione dei lavori), ma POST e cancel
    # dei lavori rispondono 503 e l'avvio scrive un ERROR: chiusi, mai aperti per sbaglio.
    jobs_enabled: bool = field(default_factory=lambda: _env_strict_bool("JOBS_ENABLED", True))
    jobs_runner: str = field(default_factory=lambda: (os.getenv("JOBS_RUNNER") or "").strip().lower() or "process")
    job_timeout_seconds: int = field(default_factory=lambda: _env_strict_int("JOB_TIMEOUT_SECONDS", 120))
    jobs_max_queued: int = field(default_factory=lambda: _env_strict_int("JOBS_MAX_QUEUED", 3))
    jobs_require_api_key: bool = field(default_factory=lambda: _env_strict_bool("JOBS_REQUIRE_API_KEY", False))

    # --- Approvazione degli ordini da Telegram (voce 104) --------------------
    # BOT_MODE: auto (vuota = predefinita, gli ordini partono da soli come sempre) | approval (BUY e vendite della
    # strategia aspettano un tocco su Telegram; le protezioni partono da sole). APPROVAL_TTL_MINUTES: validità di
    # un ordine in attesa (1-60). Token e chat solo da variabili d'ambiente: mai nei log, nei messaggi o nelle API.
    bot_mode: str = field(default_factory=lambda: os.getenv("BOT_MODE") or "")
    approval_ttl_minutes: int = field(default_factory=lambda: _env_limit("APPROVAL_TTL_MINUTES", 10, 1, 60))
    telegram_bot_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), repr=False)
    telegram_chat_id: str = field(default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", "").strip(), repr=False)

    # --- CORS ---------------------------------------------------------------
    # Origini da cui il browser può chiamare l'API (la dashboard su GitHub Pages),
    # separate da virgola. Vuoto = solo la dashboard servita dallo stesso server.
    cors_origins: list[str] = field(
        default_factory=lambda: [
            o.strip().rstrip("/")
            for o in os.getenv("CORS_ORIGINS", "https://lorenzomp7.github.io").split(",")
            if o.strip()
        ]
    )

    # --- Broker -------------------------------------------------------------
    # "paper"  = broker simulato in memoria (default, sicuro)
    # "alpaca" = placeholder per Alpaca (paper trading endpoint)
    # "ccxt"   = placeholder per exchange crypto via ccxt (es. Binance testnet)
    broker: str = field(default_factory=lambda: os.getenv("BROKER", "paper").lower())
    alpaca_api_key: str = field(default_factory=lambda: os.getenv("ALPACA_API_KEY", ""))
    alpaca_secret_key: str = field(default_factory=lambda: os.getenv("ALPACA_SECRET_KEY", ""))
    alpaca_base_url: str = field(
        default_factory=lambda: os.getenv("ALPACA_BASE_URL", "https://paper-api.alpaca.markets")
    )
    ccxt_exchange: str = field(default_factory=lambda: os.getenv("CCXT_EXCHANGE", "binance"))
    ccxt_api_key: str = field(default_factory=lambda: os.getenv("CCXT_API_KEY", ""))
    ccxt_secret: str = field(default_factory=lambda: os.getenv("CCXT_SECRET", ""))
    ccxt_sandbox: bool = field(default_factory=lambda: _env_bool("CCXT_SANDBOX", True))

    def __post_init__(self) -> None:
        # Costi in punti base: un valore sbagliato è un errore all'avvio, non un default silenzioso.
        for name, value in (("FEE_BPS", self.fee_bps), ("SLIPPAGE_BPS", self.slippage_bps)):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            if not (ok and math.isfinite(value) and 0 <= value < 10_000):
                raise ValueError(
                    f"{name} deve essere un numero finito tra 0 (compreso) e 10000 (escluso), ricevuto {value!r}"
                )
        # Gli altri numeri con la virgola: float() accetta "nan" e "inf", che non sono valori sensati.
        # Rifiutati qui, all'avvio, invece di diventare un errore a ogni ciclo (POSITION_SIZE_PCT=nan)
        # o un ripiego silenzioso sulla percentuale (TRADE_QUANTITY=nan o -inf). I valori finiti si
        # comportano come prima: la percentuale si limita a 0-100, TRADE_QUANTITY <= 0 vuol dire
        # «usa la percentuale».
        for name, value in (("POSITION_SIZE_PCT", self.position_size_pct),
                            ("TRADE_QUANTITY", self.trade_quantity)):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            if not (ok and math.isfinite(value)):
                raise ValueError(f"{name} deve essere un numero finito, ricevuto {value!r}")
        # Capitale iniziale: stessi limiti di /api/backtest (da 1 a 1e12), così i params di
        # /api/status si possono rimandare tali e quali al backtest; sotto 1 (o <= 0, che
        # PaperBroker.from_state rifiuta) o non finito è un errore all'avvio.
        capital = self.initial_capital
        ok = isinstance(capital, (int, float)) and not isinstance(capital, bool)
        if not (ok and math.isfinite(capital) and 1 <= capital <= 1e12):
            raise ValueError(f"INITIAL_CAPITAL deve essere un numero finito tra 1 e 1e12, ricevuto {capital!r}")
        # Strategia del bot (contratto I21): validata qui, così un refuso ferma l'avvio invece di ogni ciclo.
        name, params = _strategy_setting(self.strategy, self.strategy_params)
        object.__setattr__(self, "strategy", name)
        object.__setattr__(self, "strategy_params", params)
        # Dimensionamento (contratto I19): validato sempre, anche con un altro SIZER, così un refuso si vede
        # all'avvio e non il giorno in cui si accende il rischio fisso.
        if self.sizer not in _SIZERS:
            raise ValueError(f"SIZER deve essere auto, percent, fixed o volatility (vuota = auto), "
                             f"ricevuto {self.sizer!r}")
        for name, value in (("SIZER_RISK_PCT", self.sizer_risk_pct), ("SIZER_ATR_MULT", self.sizer_atr_mult)):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            if not (ok and math.isfinite(value) and 0 < value <= 100):
                raise ValueError(f"{name} deve essere un numero finito maggiore di 0 e al massimo 100, "
                                 f"ricevuto {value!r}")
        window = self.sizer_atr_window
        if isinstance(window, bool) or not isinstance(window, int) or not 1 <= window <= 500:
            raise ValueError(f"SIZER_ATR_WINDOW deve essere un intero tra 1 e 500, ricevuto {window!r}")
        if self.sizer == "fixed" and not self.trade_quantity > 0:
            raise ValueError("SIZER=fixed richiede TRADE_QUANTITY > 0")
        if self.sizer in ("percent", "volatility") and self.trade_quantity > 0:
            raise ValueError(f"TRADE_QUANTITY > 0 vale solo con SIZER=auto o fixed, ricevuto SIZER={self.sizer}")
        # Protezioni: soglie in [0, 100), candele intere ≥ 0; il drawdown senza pausa non farebbe nulla.
        for name, value in (("RISK_MAX_DRAWDOWN_PCT", self.risk_max_drawdown_pct),
                            ("RISK_STOP_LOSS_PCT", self.risk_stop_loss_pct)):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
            if not (ok and math.isfinite(value) and 0 <= value < 100):
                raise ValueError(f"{name} deve essere un numero finito tra 0 (spento) e 100 (escluso), "
                                 f"ricevuto {value!r}")
        bars = self.risk_cooldown_bars
        if isinstance(bars, bool) or not isinstance(bars, int) or not 0 <= bars <= 10_000:
            raise ValueError(f"RISK_COOLDOWN_BARS deve essere un intero tra 0 e 10000, ricevuto {bars!r}")
        if self.risk_max_drawdown_pct > 0 and bars < 1:
            raise ValueError("RISK_MAX_DRAWDOWN_PCT > 0 richiede RISK_COOLDOWN_BARS ≥ 1 "
                             "(candele di pausa dopo il drawdown)")
        # Uscite della strategia nel bot (voce 37b): vuota o 0 = spento (None); testo non numerico, non finito o fuori
        # dai limiti di EXIT_LIMITS = errore all'avvio, mai uno stop spento in silenzio per un refuso.
        for attr, name, hi, inclusive in (("stop_loss_pct", "STOP_LOSS_PCT", 100.0, False),
                                          ("take_profit_pct", "TAKE_PROFIT_PCT", 1000.0, True),
                                          ("trailing_pct", "TRAILING_PCT", 100.0, False)):
            object.__setattr__(self, attr, _exit_level(name, getattr(self, attr), hi, inclusive))
        # Calcoli in background: un valore sbagliato è un errore all'avvio, non un ripiego silenzioso.
        if self.jobs_runner not in ("process", "thread"):
            raise ValueError(f"JOBS_RUNNER deve essere process o thread, ricevuto {self.jobs_runner!r}")
        for name, value, lo, hi in (("JOB_TIMEOUT_SECONDS", self.job_timeout_seconds, 5, 600),
                                    ("JOBS_MAX_QUEUED", self.jobs_max_queued, 0, 10)):
            if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
                raise ValueError(f"{name} deve essere un intero tra {lo} e {hi}, ricevuto {value!r}")
        # Filtro del consenso tecnico (voce 42): spazi ai bordi e maiuscole tollerati, vuota = off; un valore
        # sconosciuto non diventa «spento» in silenzio (l'errore mostra il valore ricevuto, non quello ripulito).
        raw = self.rating_filter
        mode = (raw.strip().lower() or "off") if isinstance(raw, str) else raw
        if mode not in ("off", "not_sell", "buy"):
            raise ValueError(f"RATING_FILTER deve essere off, not_sell o buy (vuota = off), ricevuto {raw!r}")
        object.__setattr__(self, "rating_filter", mode)
        # Approvazione degli ordini (voce 104): un valore sbagliato è un errore all'avvio, non «auto» in silenzio.
        raw = self.bot_mode
        bot_mode = (raw.strip().lower() or "auto") if isinstance(raw, str) else raw
        if bot_mode not in ("auto", "approval"):
            raise ValueError(f"BOT_MODE deve essere auto o approval (vuota = auto), ricevuto {raw!r}")
        object.__setattr__(self, "bot_mode", bot_mode)
        ttl = self.approval_ttl_minutes
        if isinstance(ttl, bool) or not isinstance(ttl, int) or not 1 <= ttl <= 60:
            raise ValueError(f"APPROVAL_TTL_MINUTES deve essere un intero tra 1 e 60, ricevuto {ttl!r}")

_DEFAULT_STRATEGY = "moving_average_crossover"     # = strategy.quant_model.DEFAULT_STRATEGY (un test lo controlla)
_STRATEGY_PARAMS_TEXT = "STRATEGY_PARAMS deve essere un oggetto JSON (vuota = parametri predefiniti), ricevuto {raw}"


_ECHO = 40                                          # caratteri del valore ricevuto nei messaggi (come l'API)


def _short_repr(value) -> str:
    """Testo ricevuto nei messaggi: repr, troncato a 40 caratteri con «…» (come STRATEGY_CHOICE_TEXT)."""
    text = value if isinstance(value, str) else str(value)
    return repr(text if len(text) <= _ECHO else text[:_ECHO] + "…")


def _short_value(value) -> str:
    """
    Valore JSON di STRATEGY_PARAMS nei messaggi: un testo come `_short_repr`, gli altri con il loro repr
    troncato a 40 caratteri con «…» (liste lunghissime, interi enormi, annidamenti profondi: mai un traceback).
    """
    if isinstance(value, str):
        return _short_repr(value)
    try:
        text = repr(value)
    except (RecursionError, ValueError):                # annidato troppo / intero oltre il limite di str()
        text = type(value).__name__
    return text if len(text) <= _ECHO else text[:_ECHO] + "…"


def _strategy_setting(raw_name, raw_params) -> tuple[str, dict]:
    """
    STRATEGY e STRATEGY_PARAMS normalizzati: (nome, campi specifici convertiti). Spazi e maiuscole del nome
    tollerati, vuota = moving_average_crossover; STRATEGY_PARAMS vuota = {} (accetta anche un dict). Con i
    predefiniti non importa nulla; altrimenti `strategy.quant_model` (dentro la funzione: nessun ciclo
    d'import, strategy/ non importa config). Valori JSON: interi per i campi interi (7.0 vale 7), numeri per
    gli altri, booleani e testi rifiutati; limiti di `param_specs` e vincoli di `__post_init__`.
    """
    name = (raw_name.strip().lower() or _DEFAULT_STRATEGY) if isinstance(raw_name, str) else raw_name
    if isinstance(raw_params, dict):
        parsed = dict(raw_params)
    elif isinstance(raw_params, str):
        text = raw_params.strip()
        try:
            parsed = json.loads(text) if text else {}
        except (ValueError, RecursionError):           # JSON non valido o annidato troppo in profondità
            parsed = None
        if not isinstance(parsed, dict):
            raise ValueError(_STRATEGY_PARAMS_TEXT.format(raw=_short_repr(raw_params)))
    else:
        raise ValueError(_STRATEGY_PARAMS_TEXT.format(raw=_short_repr(raw_params)))
    if name == _DEFAULT_STRATEGY and not parsed:
        return name, {}
    from strategy.quant_model import STRATEGY_FIELDS_TEXT, make_strategy, strategy_class, strategy_names

    names = strategy_names()
    if not isinstance(name, str) or name not in names:
        raise ValueError(f"STRATEGY deve essere uno di {list(names)} (vuota = {_DEFAULT_STRATEGY}), "
                         f"ricevuto {_short_repr(raw_name) if isinstance(raw_name, str) else repr(raw_name)}")
    if name == _DEFAULT_STRATEGY:
        raise ValueError("STRATEGY_PARAMS: per moving_average_crossover le finestre si impostano con SHORT_WINDOW "
                         "e LONG_WINDOW")
    specs = strategy_class(name).param_specs
    allowed = [s.name for s in specs]
    # Nomi lunghissimi troncati, come i valori: il messaggio finisce nei log e nella pagina.
    unknown = sorted(k if len(k) <= _ECHO else k[:_ECHO] + "…" for k in map(str, parsed) if k not in allowed)
    if unknown:
        raise ValueError("STRATEGY_PARAMS: " + STRATEGY_FIELDS_TEXT.format(strategy=name, unknown=unknown,
                                                                         allowed=sorted(allowed)))
    values = {}
    try:
        for spec in specs:
            if spec.name not in parsed:
                continue
            value = parsed[spec.name]
            if spec.kind == "int":
                integral = isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)
                                                      and value.is_integer())
                if isinstance(value, bool) or not integral:
                    raise ValueError(f"{spec.name} deve essere un intero, ricevuto {_short_value(value)}")
                values[spec.name] = spec.check(int(value))
            else:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"{spec.name} deve essere un numero")
                # Limiti controllati sul valore JSON (anche un intero enorme), poi float: niente OverflowError.
                values[spec.name] = float(spec.check(value))
        make_strategy(name, values)                     # vincoli tra campi (__post_init__)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"STRATEGY_PARAMS: {exc}") from exc
    return name, values


settings = Settings()
