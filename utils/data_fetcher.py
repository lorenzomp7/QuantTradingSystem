"""
utils/data_fetcher.py
=====================
Recupero dei dati di mercato (OHLCV).

Tre sorgenti:
    * "yahoo" -> dati storici reali via `yfinance` (nessuna API key richiesta).
    * "alpaca" -> (voce 105) azioni ed ETF USA dalle Market Data API v2 di Alpaca, piano Basic, feed IEX; chiavi solo
                 da ALPACA_API_KEY_ID e ALPACA_API_SECRET_KEY (variabili d'ambiente). Crypto, forex, indici e simboli
                 non USA restano su Yahoo; con `fallback="yahoo"` Yahoo subentra anche se Alpaca non risponde.
    * "mock"  -> serie sintetica generata con un Geometric Brownian Motion
                 (GBM), deterministica grazie a un seed: utile per test,
                 sviluppo offline e come fallback se Yahoo non risponde
                 (capita spesso da IP di datacenter come quelli cloud).

Tutte le funzioni restituiscono un DataFrame con indice `DatetimeIndex`
(UTC-naive, ordinato) e colonne: open, high, low, close, volume.
"""

from __future__ import annotations

import functools
import threading
import time
import zlib
from collections import deque
from dataclasses import asdict, dataclass, field

import numpy as np
import pandas as pd

from utils.logger import get_logger

logger = get_logger(__name__)

OHLCV_COLUMNS = ["open", "high", "low", "close", "volume"]

# Mappa periodo yfinance -> numero approssimativo di barre giornaliere (per il mock).
_PERIOD_TO_DAYS = {
    "1d": 1, "5d": 5, "7d": 7, "1mo": 21, "60d": 60, "3mo": 63, "6mo": 126,
    "1y": 252, "2y": 504, "5y": 1260, "10y": 2520, "ytd": 200, "max": 5000,
}

# Durata in minuti delle candele intraday.
_INTERVAL_MINUTES = {"1m": 1, "2m": 2, "5m": 5, "15m": 15, "30m": 30, "60m": 60, "90m": 90, "1h": 60}

# Limiti di Yahoo Finance sullo storico intraday: (giorni massimi, periodo da usare).
_YAHOO_INTRADAY_LIMIT = {
    "1m": (7, "7d"), "2m": (60, "60d"), "5m": (60, "60d"), "15m": (60, "60d"),
    "30m": (60, "60d"), "90m": (60, "60d"), "60m": (504, "2y"), "1h": (504, "2y"),
}

# Numero massimo di barre generate dal mock.
_MAX_MOCK_BARS = 20_000

# Backtest dell'API e del sito senza server: intervalli e periodi ammessi e numero massimo
# di barre per richiesta (oltre, risposta e grafico diventano troppo pesanti per il browser).
BACKTEST_INTERVALS = ("1m", "5m", "15m", "30m", "60m", "1h", "1d", "1wk", "1mo")
BACKTEST_PERIODS = ("1d", "5d", "7d", "1mo", "60d", "3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max")
MAX_BACKTEST_BARS = 20_000
_LIMIT_LABEL = {"7d": "7 giorni", "60d": "60 giorni", "2y": "2 anni"}

# Mappa interval -> frequenza pandas per l'indice temporale del mock.
_INTERVAL_TO_FREQ = {
    "1m": "1min", "5m": "5min", "15m": "15min", "30m": "30min",
    "1h": "1h", "60m": "1h", "1d": "B", "1wk": "W-FRI", "1mo": "ME",
}


# Alpaca (voce 105). Nessun import di rete a livello di modulo (regola di Pyodide): `os`, `json` e `urllib` stanno
# dentro le funzioni che li usano; niente `config` (le chiavi si leggono dall'ambiente).
ALPACA_SOURCE = "alpaca-iex"
ALPACA_BARS_URL = "https://data.alpaca.markets/v2/stocks/{symbol}/bars"
ALPACA_TIMEFRAMES = {"1m": "1Min", "5m": "5Min", "15m": "15Min", "30m": "30Min", "60m": "1Hour", "1h": "1Hour",
                     "1d": "1Day"}
ALPACA_MAX_REQUESTS_PER_MINUTE = 200      # piano Basic, in comune per processo
ALPACA_429_DELAYS = (1.0, 2.0, 4.0)       # attese in secondi dopo un 429; poi errore, mai raffiche di tentativi
ALPACA_MAX_PAGES = 50
ALPACA_KEY_ENV = ("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY")
ALPACA_MAX_START = "2016-01-01"           # period="max": lo storico IEX parte da lì
ALPACA_ERROR_CHARS = 200                  # un messaggio d'errore di Alpaca non supera questi caratteri
# Giorni di calendario di ogni periodo (la tabella di Yahoo conta giorni di borsa).
_ALPACA_PERIOD_DAYS = {"1d": 1, "5d": 5, "7d": 7, "1mo": 30, "60d": 60, "3mo": 91, "6mo": 182, "1y": 365, "2y": 730,
                       "5y": 1826, "10y": 3652}


class DataFetchError(RuntimeError):
    """Sollevata quando non è possibile ottenere dati validi."""


# Numero massimo di serie tenute in cache da un fetcher.
MAX_CACHE_ENTRIES = 32


@dataclass
class DataInfo:
    """
    Provenienza di una serie OHLCV, restituita insieme ai dati.

    Come il gateway dati di Vibe-Trading: si sa sempre da dove arriva il dato
    (`source`), da dove lo si voleva (`requested_source`) e se è un ripiego
    (`fallback`), così il bot può fermarsi invece di operare su dati simulati.
    """

    symbol: str
    interval: str
    requested_source: str
    source: str
    rows: int
    last_bar: str | None
    fetched_at: float
    warnings: list[str] = field(default_factory=list)

    @property
    def fallback(self) -> bool:
        return self.source != self.requested_source

    @property
    def mock_fallback(self) -> bool:
        """Ripiego sulla serie mock (prezzi finti, ordini sospesi); il ripiego su Yahoo (voce 105) non lo è."""
        return self.fallback and self.source == "mock"

    def to_dict(self) -> dict:
        out = asdict(self)
        out["fallback"] = self.fallback
        return out


@dataclass
class _CacheEntry:
    data: pd.DataFrame
    info: DataInfo
    expires_at: float


class MarketDataFetcher:
    """
    Fetcher con cache in memoria (TTL) per evitare di martellare l'API di
    Yahoo ad ogni ciclo del bot o ad ogni refresh della dashboard.
    """

    def __init__(self, source: str = "yahoo", cache_ttl_seconds: int = 300,
                 max_cache_entries: int = MAX_CACHE_ENTRIES, fallback: str | None = None) -> None:
        if source not in {"yahoo", "mock", "alpaca"}:
            raise ValueError(f"Sorgente dati non supportata: {source!r}")
        if fallback not in (None, "yahoo"):
            raise ValueError(f"Ripiego dati non supportato: {fallback!r} (vuoto o yahoo)")
        self.source = source
        self.fallback = fallback
        self.cache_ttl_seconds = cache_ttl_seconds
        self.max_cache_entries = max(int(max_cache_entries), 1)
        self._cache: dict[tuple, _CacheEntry] = {}
        self._pinned: set[tuple] = set()     # chiavi che il tetto della cache non espelle
        self._lock = threading.Lock()
        self.last_source_used: str | None = None
        self.last_info: DataInfo | None = None

    # ------------------------------------------------------------------ API
    def _key(self, symbol: str, period: str, interval: str) -> tuple:
        return (symbol.upper(), _clamped(period, interval), interval, self.source)

    def pin(self, symbol: str, period: str, interval: str) -> None:
        """
        La serie indicata (quella del bot) non viene espulsa per far posto ad altre:
        i backtest della dashboard non costringono il bot a riscaricarla. Scade come le altre.
        """
        with self._lock:
            self._pinned.add(self._key(symbol, period, interval))

    def get_ohlcv(
        self,
        symbol: str,
        period: str = "2y",
        interval: str = "1d",
        use_cache: bool = True,
    ) -> pd.DataFrame:
        """Restituisce i dati OHLCV per `symbol`, usando la cache se valida."""
        return self.get_ohlcv_with_info(symbol, period, interval, use_cache)[0]

    def get_ohlcv_with_info(
        self,
        symbol: str,
        period: str = "2y",
        interval: str = "1d",
        use_cache: bool = True,
    ) -> tuple[pd.DataFrame, DataInfo]:
        """Come `get_ohlcv`, ma restituisce anche la provenienza (`DataInfo`)."""
        period = clamp_period(period, interval)
        key = self._key(symbol, period, interval)
        now = time.monotonic()

        if use_cache:
            with self._lock:
                entry = self._cache.get(key)
            if entry and entry.expires_at > now:
                self.last_source_used = entry.info.source
                self.last_info = entry.info
                return entry.data.copy(), entry.info

        df, requested, used, warnings = self._download(symbol, period, interval)

        info = DataInfo(
            symbol=symbol.upper(),
            interval=interval,
            requested_source=requested,
            source=used,
            rows=len(df),
            last_bar=df.index[-1].isoformat() if len(df) else None,
            # Stesso orologio di utc_now (secondi dal 1970 in UTC): il motore lo confronta con il suo.
            fetched_at=(utc_now() - pd.Timestamp(0)).total_seconds(),
            warnings=warnings,
        )
        with self._lock:
            # La cache ha un tetto: gli endpoint di backtest sono pubblici e ogni combinazione di
            # simbolo, periodo e intervallo è una chiave (fino a 20.000 barre). A ogni inserimento
            # si tolgono le voci scadute e, se serve, quelle che scadono prima.
            for stale in [k for k, e in self._cache.items() if e.expires_at <= now]:
                del self._cache[stale]
            self._cache.pop(key, None)
            while len(self._cache) >= self.max_cache_entries:
                evictable = [k for k in self._cache if k not in self._pinned]
                if not evictable:
                    break
                del self._cache[min(evictable, key=lambda k: self._cache[k].expires_at)]
            self._cache[key] = _CacheEntry(df, info, now + self.cache_ttl_seconds)
        self.last_source_used = used
        self.last_info = info
        logger.info("Caricate %d barre per %s (%s, %s) da '%s'.", len(df), symbol, period, interval, used)
        return df.copy(), info

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def _download(self, symbol: str, period: str, interval: str) -> tuple:
        """
        (dati, fonte chiesta, fonte usata, avvisi) per un download. Yahoo e mock come sempre; con `alpaca` (voce 105):
        titolo USA con intervallo supportato -> Alpaca (`alpaca-iex`); altro -> Yahoo con una nota; Alpaca che non
        risponde -> Yahoo se `fallback="yahoo"` (ripiego dichiarato), altrimenti la serie mock.
        """
        warnings: list[str] = []
        if self.source == "alpaca":
            note = alpaca_route(symbol, interval)
            if note is None:
                try:
                    return fetch_alpaca(symbol, period, interval), ALPACA_SOURCE, ALPACA_SOURCE, warnings
                except Exception as exc:  # rete assente, 429, chiavi, simbolo...
                    reason = f"Alpaca non disponibile ({type(exc).__name__}: {str(exc)[:ALPACA_ERROR_CHARS]})"
                    if self.fallback == "yahoo":
                        logger.warning("%s: ripiego su Yahoo.", reason)
                        try:
                            return fetch_yahoo(symbol, period, interval), ALPACA_SOURCE, "yahoo", [
                                f"{reason}: ripiego su Yahoo"]
                        except Exception as exc2:  # noqa: BLE001
                            warnings.append(reason)
                            df, used = self._yahoo_or_mock(symbol, period, interval, warnings, exc2)
                            return df, ALPACA_SOURCE, used, warnings
                    logger.warning("%s: uso dati mock.", reason)
                    warnings.append(f"{reason}: serie mock")
                    return generate_mock_ohlcv(symbol, period, interval), ALPACA_SOURCE, "mock", warnings
            warnings.append(note)
            df, used = self._yahoo_or_mock(symbol, period, interval, warnings)
            return df, "yahoo", used, warnings
        if self.source == "yahoo":
            df, used = self._yahoo_or_mock(symbol, period, interval, warnings)
            return df, "yahoo", used, warnings
        return generate_mock_ohlcv(symbol, period, interval), self.source, "mock", warnings

    @staticmethod
    def _yahoo_or_mock(symbol, period, interval, warnings, error=None) -> tuple:
        """(dati, fonte usata): Yahoo, o la serie mock se non risponde (`error`: l'errore già avuto da Yahoo)."""
        try:
            if error is not None:
                raise error
            return fetch_yahoo(symbol, period, interval), "yahoo"
        except Exception as exc:  # rete assente, rate limit, ticker errato...
            logger.warning("Yahoo Finance non disponibile (%s): uso dati mock.", exc)
            warnings.append(f"Yahoo non disponibile ({type(exc).__name__}: {str(exc)[:200]}): serie mock")
            return generate_mock_ohlcv(symbol, period, interval), "mock"


# ---------------------------------------------------------------- Sorgenti
class _RateLimiter:
    """Al massimo `max_calls` richieste ogni `per_seconds` (finestra mobile); `acquire()` aspetta se serve."""

    def __init__(self, max_calls: int, per_seconds: float) -> None:
        self.max_calls = int(max_calls)
        self.per_seconds = float(per_seconds)
        self._calls: deque = deque()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = _clock()
                while self._calls and now - self._calls[0] >= self.per_seconds:
                    self._calls.popleft()
                if len(self._calls) < self.max_calls:
                    self._calls.append(now)
                    return
                wait = self._calls[0] + self.per_seconds - now
            _sleep(wait)                      # fuori dal lucchetto: gli altri thread non restano bloccati


_clock = time.monotonic                       # sostituibili nei test
_sleep = time.sleep
_ALPACA_LIMITER = _RateLimiter(ALPACA_MAX_REQUESTS_PER_MINUTE, 60.0)      # uno per processo


def alpaca_keys() -> tuple[str, str]:
    """(id, segreto) di Alpaca dall'ambiente; se mancano un errore che nomina solo le variabili, mai i valori."""
    import os

    values = tuple(os.environ.get(name, "").strip() for name in ALPACA_KEY_ENV)
    if not all(values):
        raise DataFetchError(f"Alpaca: servono {' e '.join(ALPACA_KEY_ENV)} (solo variabili d'ambiente)")
    return values


def alpaca_route(symbol: str, interval: str) -> str | None:
    """
    None se `symbol` con `interval` si scarica da Alpaca; altrimenti la nota per `DataInfo.warnings` (resta su
    Yahoo): solo azioni ed ETF USA (calendario NYSE/Nasdaq, niente indici «^») e intervalli di `ALPACA_TIMEFRAMES`.
    """
    sym = str(symbol or "").strip().upper()
    tail = "dati da Yahoo (DATA_SOURCE=alpaca)"
    if interval not in ALPACA_TIMEFRAMES:
        return f"{sym}: intervallo {interval} non disponibile su Alpaca: {tail}"
    if sym.startswith("^"):
        return f"{sym}: indice, non disponibile su Alpaca: {tail}"
    try:
        from utils import market_calendar        # qui: nel sito senza server il modulo può mancare
    except ImportError:
        return f"{sym}: calendario delle borse non disponibile: {tail}"
    if market_calendar.exchange_for(sym) != "XNYS":
        return f"{sym}: non è un titolo USA (Alpaca dà solo azioni ed ETF USA): {tail}"
    return None


def _alpaca_request(url: str, params: dict, headers: dict, timeout: float = 30) -> tuple:
    """(codice HTTP, intestazioni, corpo in byte) di una GET; un errore HTTP è un codice, non un'eccezione."""
    import urllib.error
    import urllib.parse
    import urllib.request

    req = urllib.request.Request(f"{url}?{urllib.parse.urlencode(params)}", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - URL fisso https
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def _alpaca_get(url: str, params: dict, headers: dict) -> dict:
    """Una pagina di barre: limitatore comune, con 429 attese `ALPACA_429_DELAYS` poi errore; mai gli header nei messaggi."""
    import json

    for attempt in range(len(ALPACA_429_DELAYS) + 1):
        _ALPACA_LIMITER.acquire()
        try:
            status, _headers, body = _alpaca_request(url, params, headers)
        except OSError as exc:                    # rete assente, timeout (il messaggio non contiene header)
            raise DataFetchError(f"Alpaca: richiesta non riuscita ({type(exc).__name__})") from None
        except DataFetchError:
            raise
        except Exception:                         # es. ValueError per caratteri di controllo nella chiave: il testo
            raise DataFetchError("Alpaca: richiesta non riuscita (errore nella richiesta)") from None  # può citarla
        if status != 429:
            break
        if attempt < len(ALPACA_429_DELAYS):
            _sleep(ALPACA_429_DELAYS[attempt])
    else:
        raise DataFetchError(f"Alpaca: troppe richieste (429) dopo {len(ALPACA_429_DELAYS)} attese")
    text = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body)
    if status != 200:
        raise DataFetchError(f"Alpaca: HTTP {status}: {text[:ALPACA_ERROR_CHARS]}"[:ALPACA_ERROR_CHARS])
    try:
        payload = json.loads(text)
    except ValueError:
        raise DataFetchError("Alpaca: risposta non valida (JSON illeggibile)") from None
    if not isinstance(payload, dict):
        raise DataFetchError("Alpaca: risposta non valida")
    return payload


def _alpaca_start(period: str, now: pd.Timestamp) -> pd.Timestamp:
    """Inizio dello storico per `period` (giorni di calendario; ytd dal 1° gennaio; max dal 2016)."""
    now = pd.Timestamp(now)
    if period == "max":
        return pd.Timestamp(ALPACA_MAX_START)
    if period == "ytd":
        return pd.Timestamp(year=now.year, month=1, day=1)
    if period not in _ALPACA_PERIOD_DAYS:
        raise DataFetchError(f"Alpaca: periodo non supportato: {period!r}")
    return now - pd.Timedelta(days=_ALPACA_PERIOD_DAYS[period])


def fetch_alpaca(symbol: str, period: str = "2y", interval: str = "1d", *, now: pd.Timestamp | None = None
                 ) -> pd.DataFrame:
    """
    Barre storiche di un titolo USA dalle Market Data API v2 di Alpaca (feed IEX, piano Basic): paginazione con
    `next_page_token`, dati giornalieri rettificati (`adjustment=all`), indice in UTC senza fuso e colonne come
    Yahoo. Chiavi da `alpaca_keys()`. `DataFetchError` se mancano le chiavi, per un errore HTTP, per troppe
    richieste (429), per troppe pagine o senza barre.
    """
    import urllib.parse

    key_id, secret = alpaca_keys()
    timeframe = ALPACA_TIMEFRAMES.get(interval)
    if timeframe is None:
        raise DataFetchError(f"Alpaca: intervallo non supportato: {interval!r}")
    period = clamp_period(period, interval)
    start = _alpaca_start(period, pd.Timestamp(now) if now is not None else utc_now())
    params = {"timeframe": timeframe, "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "limit": 10000, "feed": "iex",
              "sort": "asc"}
    if timeframe == "1Day":
        params["adjustment"] = "all"
        params["start"] = start.normalize().strftime("%Y-%m-%dT%H:%M:%SZ")    # le barre giornaliere partono a mezzanotte
    headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret, "Accept": "application/json"}
    url = ALPACA_BARS_URL.format(symbol=urllib.parse.quote(str(symbol).strip().upper().replace("-", "."), safe="."))
    bars: list = []
    token = None
    for _ in range(ALPACA_MAX_PAGES):
        payload = _alpaca_get(url, {**params, **({"page_token": token} if token else {})}, headers)
        bars.extend(payload.get("bars") or [])
        token = payload.get("next_page_token")
        if not token:
            break
    else:
        raise DataFetchError(f"Alpaca: oltre {ALPACA_MAX_PAGES} pagine di barre per {symbol!r}: dati incompleti")
    if not bars:
        raise DataFetchError(f"Alpaca: nessuna barra restituita per {symbol!r}")
    try:
        frame = pd.DataFrame({
            "open": [b["o"] for b in bars], "high": [b["h"] for b in bars], "low": [b["l"] for b in bars],
            "close": [b["c"] for b in bars], "volume": [b["v"] for b in bars]},
            index=pd.to_datetime([b["t"] for b in bars], utc=True))
    except (KeyError, TypeError, ValueError):
        raise DataFetchError("Alpaca: barre in un formato non valido") from None
    try:
        return normalize_ohlcv(frame)
    except (TypeError, ValueError):               # prezzi non numerici: mai il testo della risposta nel messaggio
        raise DataFetchError("Alpaca: barre con prezzi non validi") from None


def fetch_yahoo(symbol: str, period: str = "2y", interval: str = "1d") -> pd.DataFrame:
    """Scarica dati storici da Yahoo Finance tramite yfinance."""
    import yfinance as yf  # import lazy: non serve se si usa solo il mock

    raw = yf.download(
        tickers=symbol,
        period=period,
        interval=interval,
        auto_adjust=True,   # prezzi già aggiustati per split/dividendi
        progress=False,
        threads=False,
    )
    if raw is None or raw.empty:
        raise DataFetchError(f"Nessun dato restituito da Yahoo per {symbol!r}")
    return normalize_ohlcv(raw)


def generate_mock_ohlcv(
    symbol: str = "MOCK",
    period: str = "2y",
    interval: str = "1d",
    start_price: float = 100.0,
    mu: float = 0.08,
    sigma: float = 0.20,
    seed: int | None = None,
) -> pd.DataFrame:
    """
    Genera una serie OHLCV sintetica con Geometric Brownian Motion:

        S_t = S_{t-1} * exp((mu - sigma^2 / 2) * dt + sigma * sqrt(dt) * Z_t)

    con Z_t ~ N(0, 1) e dt = 1/252 (barre giornaliere). Il seed di default è
    derivato dal simbolo, così lo stesso ticker produce sempre la stessa serie.
    """
    days = _PERIOD_TO_DAYS.get(period, 504)
    freq = _INTERVAL_TO_FREQ.get(interval, "B")
    minutes = _INTERVAL_MINUTES.get(interval)
    # Settimanale e mensile: una barra ogni 5 e ogni 21 giorni di borsa, così la serie copre
    # il periodo chiesto (prima era una barra per giorno: «1 anno» mensile durava 21 anni).
    days_per_bar = {"1wk": 5, "1mo": 21}.get(interval, 1)
    if interval == "1d" and _is_crypto(symbol):
        # Crypto giornaliera: aperta 24/7, 365 barre l'anno come nelle metriche.
        freq = "D"
        days = round(days * 365 / 252)
    # Intraday: barre continue 24/7 (come le crypto); giornaliero: 1 barra al giorno.
    bars_per_day = (24 * 60) // minutes if minutes else 1
    n = min(max(days * bars_per_day // days_per_bar, 1), _MAX_MOCK_BARS)
    if seed is None:
        seed = zlib.crc32(symbol.upper().encode())  # deterministico tra processi
    rng = np.random.default_rng(seed)

    dt = days_per_bar / (252 * bars_per_day)
    shocks = rng.standard_normal(n)
    log_returns = (mu - 0.5 * sigma**2) * dt + sigma * np.sqrt(dt) * shocks
    close = start_price * np.exp(np.cumsum(log_returns))

    # Open = close precedente con un piccolo gap; high/low coerenti con open/close.
    open_ = np.empty(n)
    open_[0] = start_price
    open_[1:] = close[:-1] * (1 + rng.normal(0, 0.002, n - 1))
    intrabar = np.abs(rng.normal(0, sigma * np.sqrt(dt) / 2, n))
    high = np.maximum(open_, close) * (1 + intrabar)
    low = np.minimum(open_, close) * (1 - intrabar)
    volume = rng.integers(1_000_000, 10_000_000, n).astype(float)

    # Fine della serie in UTC senza fuso, come i dati Yahoo normalizzati: l'età
    # dell'ultima candela si misura con utc_now() qualunque sia il fuso della macchina.
    end = utc_now().floor(freq) if minutes else utc_now().normalize()
    # Fine riportata sull'ultima data della frequenza (venerdì, fine mese, giorno di borsa):
    # pandas 2 lo fa da solo; pandas 3.0, quello di Pyodide, con una fine fuori ancora
    # restituisce una data in meno e la serie non combacia più con i prezzi.
    end = pd.tseries.frequencies.to_offset(freq).rollback(end)
    index = pd.date_range(end=end, periods=n, freq=freq, name="date")

    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=index,
    )


# ------------------------------------------------------------- Freschezza
@functools.lru_cache(maxsize=64)
def interval_timedelta(interval: str) -> pd.Timedelta:
    """Durata di una candela (1d per giornaliero, 7d per settimanale, …)."""
    minutes = _INTERVAL_MINUTES.get(interval)
    if minutes:
        return pd.Timedelta(minutes=minutes)
    return {"5d": pd.Timedelta(days=5), "1wk": pd.Timedelta(days=7),
            "1mo": pd.Timedelta(days=31), "3mo": pd.Timedelta(days=92)}.get(interval, pd.Timedelta(days=1))


@functools.lru_cache(maxsize=64)
def max_bar_age(interval: str) -> pd.Timedelta:
    """
    Età massima dell'ultima candela prima di considerare i dati vecchi.

    Intraday: 10 candele, almeno un'ora. Giornaliero: 7 giorni (fine
    settimana e festività). Settimanale e mensile: due candele più un margine.
    """
    minutes = _INTERVAL_MINUTES.get(interval)
    if minutes:
        return pd.Timedelta(minutes=max(10 * minutes, 60))
    if interval in {"1d", "5d"}:
        return pd.Timedelta(days=7 if interval == "1d" else 12)
    return 2 * interval_timedelta(interval) + pd.Timedelta(days=3)


def utc_now() -> pd.Timestamp:
    """Ora attuale in UTC senza fuso, come l'indice dei dati normalizzati."""
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


def bar_age(last_bar: str | pd.Timestamp | None, now: pd.Timestamp | None = None) -> pd.Timedelta | None:
    """Età dell'ultima candela (0 se è nel futuro per pochi minuti di fuso)."""
    if last_bar is None:
        return None
    age = (now or utc_now()) - pd.Timestamp(last_bar)
    return max(age, pd.Timedelta(0))


def order_block_reason(info: DataInfo, now: pd.Timestamp | None = None) -> str | None:
    """
    Motivo per cui il bot non deve inviare ordini con questi dati, o None.

    Regola del punto 1 del Piano: si opera solo sulla fonte richiesta e con
    dati recenti. Il ripiego sulla serie mock non è mai silenzioso.
    """
    if info.mock_fallback:
        return f"dati {info.source} al posto di {info.requested_source}: nessun ordine"
    if info.rows == 0 or info.last_bar is None:
        return "nessun dato: nessun ordine"
    age = bar_age(info.last_bar, now)
    limit = max_bar_age(info.interval)
    if age is not None and age > limit:
        return f"dati vecchi (ultima candela {info.last_bar}, età {age}, limite {limit}): nessun ordine"
    return None


def _is_crypto(symbol: str) -> bool:
    from strategy.metrics import infer_market  # import locale: evita dipendenze circolari

    return infer_market(symbol) == "crypto"


# ------------------------------------------------------------- Utilities
def _clamped(period: str, interval: str) -> str:
    """`period`, oppure il massimo consentito da Yahoo per l'intervallo intraday se è più lungo."""
    limit = _YAHOO_INTRADAY_LIMIT.get(interval)
    if limit is None:
        return period
    max_days, max_period = limit
    return max_period if _PERIOD_TO_DAYS.get(period, max_days + 1) > max_days else period


def max_period(period: str, interval: str) -> str:
    """
    Il periodo più lungo che la fonte dà per `interval` entro `period` (come `_clamped`, senza log): il periodo
    delle candele della lente di un backtest (giro 10, contratto I22; 5m -> al massimo 60d, 1h -> al massimo 2y).
    """
    return _clamped(period, interval)


def clamp_period(period: str, interval: str) -> str:
    """
    Riduce `period` al massimo consentito da Yahoo per l'intervallo intraday
    richiesto (es. 5m -> 60d): evita errori come DATA_PERIOD=2y con 5m.
    """
    out = _clamped(period, interval)
    if out != period:
        logger.warning("Periodo %r troppo lungo per l'intervallo %r: uso %r.", period, interval, out)
    return out


def resolve_backtest_range(
    period: str | None, interval: str | None, bot_period: str, bot_interval: str,
) -> tuple[str, str]:
    """
    Periodo e intervallo di un backtest dell'API o del sito senza server
    (None = non indicato nella richiesta). Regola unica per i due:

    * né periodo né intervallo -> quelli del bot, con il periodo ridotto come fa il bot;
    * solo il periodo          -> candele giornaliere (`1d`), come prima del punto 7;
    * solo l'intervallo        -> periodo del bot, ridotto al massimo che la fonte dà per
                                  quell'intervallo;
    * entrambi                 -> quelli chiesti, e una combinazione non valida è un errore.

    `ValueError` con il motivo se il risultato non è ammesso. Quando il valore
    non ammesso viene dalla configurazione del bot e non dalla richiesta
    (per esempio DATA_INTERVAL=90m), il messaggio lo dice.
    """
    if interval is None and period is not None:
        interval = "1d"
    elif interval is None:
        if bot_interval not in BACKTEST_INTERVALS:
            raise ValueError(
                f"L'intervallo del bot (DATA_INTERVAL={bot_interval}) non è tra quelli del backtest "
                f"({', '.join(BACKTEST_INTERVALS)}): indica interval e period nella richiesta."
            )
        interval = bot_interval
    if interval not in BACKTEST_INTERVALS:
        raise ValueError(f"Intervallo non valido: {interval!r} (validi: {', '.join(BACKTEST_INTERVALS)})")
    if period is None:
        if bot_period not in BACKTEST_PERIODS:
            raise ValueError(
                f"Il periodo del bot (DATA_PERIOD={bot_period}) non è tra quelli del backtest "
                f"({', '.join(BACKTEST_PERIODS)}): indica period nella richiesta."
            )
        period = _clamped(bot_period, interval)
    check_backtest_range(period, interval)
    return period, interval


def backtest_bars_per_year(symbol: str, interval: str, source: str | None) -> int | None:
    """
    Fattore di annualizzazione di un backtest dell'API o del sito senza server:
    `bars_per_year(intervallo, mercato)`, oppure None (misurato dalle date
    della serie) quando la tabella non descrive i dati.

    Succede con la serie mock intraday di un simbolo non crypto: il mock è
    continuo 24/7, mentre azioni e forex hanno sedute più corte, e con il
    fattore di borsa 5 giorni di barre conterebbero come un mese.
    """
    from strategy.metrics import bars_per_year, infer_market  # import locale: evita dipendenze circolari

    market = infer_market(symbol)
    if source == "mock" and interval in _INTERVAL_MINUTES and market != "crypto":
        return None
    return bars_per_year(interval, market)


def check_backtest_range(period: str, interval: str) -> None:
    """
    `ValueError` se intervallo o periodo non sono ammessi per un backtest, o se
    il periodo supera lo storico che la fonte dà per quell'intervallo intraday
    (1m: 7 giorni; 5m, 15m, 30m: 60 giorni; 60m, 1h: 2 anni).

    Il bot riduce da solo un periodo troppo lungo (`clamp_period`); un backtest
    chiesto in modo esplicito no: coprirebbe un periodo diverso da quello chiesto.
    """
    if interval not in BACKTEST_INTERVALS:
        raise ValueError(f"Intervallo non valido: {interval!r} (validi: {', '.join(BACKTEST_INTERVALS)})")
    if period not in BACKTEST_PERIODS:
        raise ValueError(f"Periodo non valido: {period!r} (validi: {', '.join(BACKTEST_PERIODS)})")
    limit = _YAHOO_INTRADAY_LIMIT.get(interval)
    if limit is not None and _PERIOD_TO_DAYS[period] > limit[0]:
        allowed = [p for p in BACKTEST_PERIODS if _PERIOD_TO_DAYS[p] <= limit[0]]
        raise ValueError(
            f"Con candele da {interval} la fonte dà al massimo {_LIMIT_LABEL.get(limit[1], limit[1])} di storico: "
            f"period={period} non è disponibile (validi: {', '.join(allowed)})."
        )


def check_bar_count(rows: int, period: str, interval: str) -> None:
    """`ValueError` se un backtest avrebbe più di `MAX_BACKTEST_BARS` barre."""
    if rows > MAX_BACKTEST_BARS:
        raise ValueError(
            f"Troppe barre: {rows} con interval={interval} e period={period} (massimo {MAX_BACKTEST_BARS}). "
            "Riduci il periodo o usa candele più lunghe."
        )


def normalize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
    """
    Uniforma un DataFrame OHLCV: colonne minuscole, niente MultiIndex
    (yfinance >= 0.2.48 restituisce colonne (Price, Ticker)), indice datetime
    ordinato e senza timezone, righe senza prezzo di chiusura rimosse.
    """
    out = df.copy()
    if isinstance(out.columns, pd.MultiIndex):
        out.columns = out.columns.get_level_values(0)
    out.columns = [str(c).lower().replace(" ", "_") for c in out.columns]
    if "close" not in out.columns and "adj_close" in out.columns:
        out = out.rename(columns={"adj_close": "close"})

    missing = [c for c in OHLCV_COLUMNS if c not in out.columns]
    if missing:
        raise DataFetchError(f"Colonne mancanti nei dati: {missing}")

    out = out[OHLCV_COLUMNS].astype(float)
    out.index = pd.to_datetime(out.index)
    if out.index.tz is not None:
        out.index = out.index.tz_convert("UTC").tz_localize(None)
    out.index.name = "date"
    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out.dropna(subset=["close"])
