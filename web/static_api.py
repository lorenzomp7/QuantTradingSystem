"""
web/static_api.py
=================
`/api/backtest` e `/api/backtest/costs` senza server: la dashboard su GitHub
Pages esegue questo modulo nel browser con Pyodide, con lo stesso codice di
strategia, backtest e metriche del server FastAPI.

I prezzi arrivano dallo snapshot giornaliero pubblicato con il sito
(`data/<SIMBOLO>.csv`, aggiornato da GitHub Actions); per un simbolo senza
snapshot, o per un intervallo diverso da `1d`, si usa la serie mock, come fa
il server quando Yahoo non risponde. Stessi parametri, predefiniti, limiti ed
errori degli endpoint (ValueError -> messaggio di errore; `DatasetUnavailableError`
-> il 404 di `dataset=` quando i dati di oggi non hanno l'impronta chiesta, contratto I17).
"""

from __future__ import annotations

import io
import math
import re

import pandas as pd

from strategy.quant_model import (
    EXECUTIONS,
    StrategyParams,
    resolve_position_size,
    strategy_from_params,
)
from utils.data_fetcher import (
    BACKTEST_PERIODS,
    backtest_bars_per_year,
    check_bar_count,
    generate_mock_ohlcv,
    max_period,
    normalize_ohlcv,
    resolve_backtest_range,
)
from web.report import (
    LENS_MOCK_REASON,
    backtest_response,
    check_dataset,
    check_lens_request,
    lens_levels,
    lens_spec,
    parse_dataset,
    parse_flag,
    parse_strategy_query,
    strategies_response,
)
from web.rating import STATIC_INTRADAY_REASON, parse_rating_query, rating_response

# Predefiniti: gli stessi di `config.Settings` senza variabili d'ambiente, cioè la
# configurazione di partenza del bot (un test li confronta). Nel browser `config.py` non c'è.
DEFAULT_SYMBOL = "BTC-USD"
DEFAULT_INTERVAL = "5m"
DEFAULT_PERIOD = "5d"
DEFAULT_SHORT_WINDOW = 20
DEFAULT_LONG_WINDOW = 50
INITIAL_CAPITAL = 10_000.0
DEFAULT_FEE_BPS = 5.0
DEFAULT_SLIPPAGE_BPS = 0.0
DEFAULT_POSITION_SIZE_PCT = 100.0
DEFAULT_TRADE_QUANTITY = 0.0          # TRADE_QUANTITY di Settings: 0 = quota della cassa
# Dimensionamento (contratto I19): SIZER, SIZER_RISK_PCT, SIZER_ATR_MULT, SIZER_ATR_WINDOW di Settings.
DEFAULT_SIZER = "auto"
DEFAULT_RISK_PCT = 1.0
DEFAULT_ATR_MULT = 2.0
DEFAULT_ATR_WINDOW = 14
MIN_INITIAL_CAPITAL = 1.0
MAX_INITIAL_CAPITAL = 1e12
PERIODS = set(BACKTEST_PERIODS)
_OFFSETS = {"1d": pd.DateOffset(days=1), "5d": pd.DateOffset(days=5), "7d": pd.DateOffset(days=7),
            "1mo": pd.DateOffset(months=1), "60d": pd.DateOffset(days=60), "3mo": pd.DateOffset(months=3),
            "6mo": pd.DateOffset(months=6), "1y": pd.DateOffset(years=1), "2y": pd.DateOffset(years=2),
            "5y": pd.DateOffset(years=5), "10y": pd.DateOffset(years=10)}


def _int(params: dict, name: str, default: int, lo: int, hi: int) -> int:
    raw = params.get(name, default)
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise ValueError(f"{name} deve essere un intero, ricevuto {raw!r}") from exc
    if not lo <= value <= hi:
        raise ValueError(f"{name} deve essere tra {lo} e {hi}, ricevuto {value}")
    return value


def parse_params(params: dict) -> tuple[str, str, str, StrategyParams]:
    """
    Stessi limiti e stessi predefiniti dei Query di main.py: (simbolo, periodo, intervallo, parametri).
    I parametri sono la dataclass della strategia scelta con `strategy` (contratto I21, `parse_strategy_query`):
    senza, `StrategyParams` delle medie mobili come sempre.
    """
    raw_symbol = str(params.get("symbol", DEFAULT_SYMBOL))
    symbol = raw_symbol.strip()
    # Come l'API: la lunghezza si conta sul valore ricevuto, poi si tolgono gli spazi ai bordi.
    if not (1 <= len(raw_symbol) <= 20 and symbol):
        raise ValueError("Il simbolo deve avere da 1 a 20 caratteri.")
    # Nessuna pulizia, come l'API; ciò che manca segue la stessa regola (resolve_backtest_range).
    period, interval = params.get("period"), params.get("interval")
    period, interval = resolve_backtest_range(
        None if period is None else str(period), None if interval is None else str(interval),
        DEFAULT_PERIOD, DEFAULT_INTERVAL)
    try:
        fee = float(params.get("fee_bps", DEFAULT_FEE_BPS))
    except ValueError as exc:
        raise ValueError("fee_bps deve essere un numero") from exc
    if not 0 <= fee <= 500:
        raise ValueError("fee_bps deve essere tra 0 e 500")
    try:
        slippage = float(params.get("slippage_bps", DEFAULT_SLIPPAGE_BPS))
    except ValueError as exc:
        raise ValueError("slippage_bps deve essere un numero") from exc
    if not 0 <= slippage <= 500:
        raise ValueError("slippage_bps deve essere tra 0 e 500")
    try:
        capital = float(params.get("initial_capital", INITIAL_CAPITAL))
    except ValueError as exc:
        raise ValueError("initial_capital deve essere un numero") from exc
    if not (math.isfinite(capital) and MIN_INITIAL_CAPITAL <= capital <= MAX_INITIAL_CAPITAL):
        raise ValueError(f"initial_capital deve essere tra {MIN_INITIAL_CAPITAL:g} e {MAX_INITIAL_CAPITAL:g}")
    size = None                                                # None: quota del bot, come l'API
    if "position_size_pct" in params and params["position_size_pct"] is not None:
        try:
            size = float(params["position_size_pct"])
        except ValueError as exc:
            raise ValueError("position_size_pct deve essere un numero") from exc
        if not 0 < size <= 100:                                # come Query(gt=0, le=100); NaN compreso
            raise ValueError("position_size_pct deve essere maggiore di 0 e al massimo 100")
    exits = {}                                                 # come i Query dell'API: gt=0, lt=100 (le=1000)
    for name, hi, inclusive in (("stop_loss_pct", 100.0, False), ("take_profit_pct", 1000.0, True),
                                ("trailing_pct", 100.0, False)):
        if params.get(name) is None:
            continue
        try:
            value = float(params[name])
        except ValueError as exc:
            raise ValueError(f"{name} deve essere un numero") from exc
        if not (0 < value and (value <= hi if inclusive else value < hi)):     # NaN compreso
            raise ValueError(f"{name} deve essere maggiore di 0 e " + (f"al massimo {hi:g}" if inclusive
                                                                       else f"minore di {hi:g}"))
        exits[name] = value
    execution = str(params.get("execution", "next_open"))      # nessuna pulizia, come il Query dell'API
    if execution not in EXECUTIONS:
        raise ValueError(f"execution deve essere uno di {list(EXECUTIONS)}, ricevuto {execution!r}")
    common = {"initial_capital": capital, "fee_bps": fee, "execution": execution, "slippage_bps": slippage,
              "position_size_pct": resolve_position_size(size, DEFAULT_POSITION_SIZE_PCT), **exits}
    # Finestre SMA con `_int` come sempre (l'API le converte con i Query di pydantic), solo se presenti: con
    # un'altra strategia una finestra è un parametro sconosciuto (`parse_strategy_query`).
    windows = {name: _int(params, name, 0, lo, hi)
               for name, lo, hi in (("short_window", 1, 400), ("long_window", 2, 500)) if name in params}
    strat = parse_strategy_query(params, common, mapped=windows, defaults={
        "moving_average_crossover": {"short_window": DEFAULT_SHORT_WINDOW, "long_window": DEFAULT_LONG_WINDOW}})
    return symbol, period, interval, strat


def slice_period(data: pd.DataFrame, period: str) -> pd.DataFrame:
    """Le ultime barre del periodo, come `period` di Yahoo Finance."""
    if period == "max" or data.empty:
        return data
    last = data.index[-1]
    start = pd.Timestamp(year=last.year, month=1, day=1) if period == "ytd" else last - _OFFSETS[period]
    return data[data.index >= start]


def load_data(symbol: str, period: str, csv_text: str | None, interval: str = "1d") -> tuple[pd.DataFrame, str]:
    """
    Snapshot pubblicato se c'è, altrimenti serie mock (come il server senza Yahoo).

    Lo snapshot è giornaliero: vale solo per `interval="1d"`. Per gli altri
    intervalli il sito senza server non ha dati veri e usa la serie mock,
    dichiarata in `data_source` (come l'API con `DATA_SOURCE=mock`).
    """
    if csv_text and interval == "1d":
        frame = pd.read_csv(io.StringIO(csv_text), index_col=0, parse_dates=True)
        return slice_period(normalize_ohlcv(frame), period), "snapshot"
    return generate_mock_ohlcv(symbol, period, interval), "mock"


def _run(params: dict, csv_text: str | None):
    symbol, period, interval, strat = parse_params(params)
    # `dataset` (contratto I17): stesso ordine degli errori dell'API (dopo i parametri del backtest);
    # il sito ha solo i dati di oggi, quindi un'impronta diversa è DatasetUnavailableError (404).
    dataset = parse_dataset(params.get("dataset"))
    data, source = load_data(symbol, period, csv_text, interval)
    check_bar_count(len(data), period, interval)
    check_dataset(dataset, data, symbol.upper(), interval, period)
    bpy = backtest_bars_per_year(symbol, interval, source)
    tail = {"symbol": symbol.upper(), "interval": interval, "period": period, "data_source": source}
    return strategy_from_params(strat), data, bpy, tail


# Interi come li accetta il Query `int` dell'API (pydantic, modalità lax, da testo): spazi ai bordi, segno,
# cifre ASCII con «_» tra una cifra e l'altra, al più una parte decimale di soli zeri («10.0», «10.00»).
# Niente «10.», «1e1», «10.5» né cifre non ASCII («١٠», «１０»), che int() di Python accetterebbe.
_INT_TEXT = re.compile(r"[+-]?[0-9](?:_?[0-9])*(?:\.0+)?")


def _window(raw) -> int:
    """`atr_window` come lo converte il Query `int` dell'API (pydantic): altrimenti ValueError."""
    text = str(raw).strip()
    if not _INT_TEXT.fullmatch(text):
        raise ValueError(f"atr_window deve essere un intero, ricevuto {raw!r}")
    return int(text.split(".")[0])


def _float(raw, name: str) -> float:
    """
    Numero come lo converte il Query `float` dell'API: float() di Python, ma solo con caratteri ASCII dopo
    aver tolto gli spazi ai bordi (pydantic rifiuta le cifre non ASCII, che float() accetterebbe).
    """
    text = str(raw).strip()
    try:
        if not text.isascii():
            raise ValueError(text)
        return float(text)
    except ValueError as exc:
        raise ValueError(f"{name} deve essere un numero") from exc


def parse_engine(params: dict) -> tuple[str, float, dict, str | None]:
    """
    `engine`, `trade_quantity` e dimensionamento (contratto I19: `sizer`, `risk_pct`, `atr_mult`,
    `atr_window`, più `daily_loss_pct` e `daily_profit_pct` delle voci 86 e 98, solo se chiesti) di GET /api/backtest (solo lì: costi e studi restano vettorizzati). Motore
    predefinito `auto` (events con una quantità > 0 o con sizer=volatility), nessuna pulizia del testo
    di engine e sizer, come i Query dell'API; i predefiniti sono quelli di `Settings` senza variabili
    d'ambiente (`DEFAULT_*`). Un testo che non è un numero è un errore qui (l'API dà il 422 di pydantic);
    i limiti e le combinazioni li controlla `web.report.check_sizing`, lo stesso codice dell'API.
    Restituisce (engine, quantità, dimensionamento grezzo per `backtest_response`, lente): la lente
    (contratto I22) è il testo grezzo di `lens` (None se assente), che controlla `web.report.check_lens_request`.
    """
    engine = str(params.get("engine", "auto"))
    raw = params.get("trade_quantity")
    quantity = DEFAULT_TRADE_QUANTITY
    if raw is not None:
        quantity = _float(raw, "trade_quantity")
    sizing = {"sizer": str(params.get("sizer", DEFAULT_SIZER)), "risk_pct": DEFAULT_RISK_PCT,
              "atr_mult": DEFAULT_ATR_MULT, "atr_window": DEFAULT_ATR_WINDOW}
    for name in ("risk_pct", "atr_mult"):
        if params.get(name) is not None:
            sizing[name] = _float(params[name], name)
    if params.get("atr_window") is not None:
        sizing["atr_window"] = _window(params["atr_window"])
    for name in ("daily_loss_pct", "daily_profit_pct"):            # voci 86 e 98: solo se chiesti
        if params.get(name) is not None:
            sizing[name] = _float(params[name], name)
    lens = params.get("lens")
    return engine, quantity, sizing, (None if lens is None else str(lens))


def _lens(params: dict, lens: str | None) -> dict | None:
    """
    `LensSpec` della lente chiesta (contratto I22), controllata come l'API: dopo i parametri del backtest e
    `dataset`, prima dei dati (stessi testi dei 422). Senza server non ci sono candele intraday vere: una lente
    usabile ha sempre il motivo `LENS_MOCK_REASON`, senza generare dati, come l'API con `DATA_SOURCE=mock`.
    """
    if lens is None or lens == "off":                 # nessuna lente: niente da controllare (risposta di prima)
        return None
    _, period, interval, strat = parse_params(params)
    parse_dataset(params.get("dataset"))
    lens_interval, reason = check_lens_request(lens, interval, lens_levels(strat))
    if lens_interval is None and reason is None:
        return None
    if lens_interval is None:
        return lens_spec(lens, max_period(period, lens), reason=reason)
    return lens_spec(lens_interval, max_period(period, lens_interval),
                     reason=LENS_MOCK_REASON.format(lens=lens_interval))


def backtest(params: dict, csv_text: str | None) -> dict:
    """Come GET /api/backtest (anche con `engine=events` e con la lente `lens`)."""
    engine, quantity, sizing, lens = parse_engine(params)
    costs = parse_flag(params.get("costs_breakdown"), "costs_breakdown")   # dettaglio dei costi solo a richiesta
    spec = _lens(params, lens)
    strategy, data, bpy, tail = _run(params, csv_text)
    # Come /api/backtest: risultato del motore scelto, ipotesi, impronta, Buy & Hold e barre del grafico.
    return backtest_response(strategy, data, bpy, tail, engine, quantity, costs, sizing, lens=spec)


def costs(params: dict, csv_text: str | None) -> dict:
    """Come GET /api/backtest/costs."""
    from strategy.research import cost_sensitivity

    strategy, data, bpy, tail = _run(params, csv_text)
    out = cost_sensitivity(strategy, data, bars_per_year=bpy)
    out.update(tail)
    return out


def strategies() -> dict:
    """Come GET /api/strategies (contratto I21), con i predefiniti delle dataclass (nel browser non c'è config)."""
    return strategies_response(None)


# Consenso tecnico (voce 42, contratto I20): solo il giornaliero, dallo snapshot o dalla serie mock.
RATING_DAILY_PERIOD = "2y"            # = strategy.rating.TIMEFRAME_PERIODS["1d"] (un test lo controlla)


def rating(params: dict, csv_text: str | None, now=None, fetched_at=None) -> dict:
    """
    Come GET /api/rating. Senza server ci sono solo le candele giornaliere (snapshot pubblicato o
    serie mock, come il backtest): 15m e 1h restano `available: false` con il motivo. Una candela vota
    se è chiusa sia a `now` (UTC senza fuso; predefinito: adesso) sia a `fetched_at`, l'ora dello
    snapshot (`updated_at` di data/index.json, ISO con fuso, o secondi dal 1970): senza, l'ultima
    candela resta aperta, come nel bot. A parità di `fetched_at` la risposta è quella dell'API.
    """
    symbol, timeframes = parse_rating_query(params.get("symbol"), params.get("timeframes"), DEFAULT_SYMBOL)
    frames = {}
    for tf in timeframes:
        if tf == "1d":
            data, source = load_data(symbol, RATING_DAILY_PERIOD, csv_text, "1d")
            frames[tf] = (data, source, RATING_DAILY_PERIOD, fetched_at)
        else:
            frames[tf] = STATIC_INTRADAY_REASON
    if now is None:
        now = pd.Timestamp.now("UTC").tz_localize(None)
    return rating_response(symbol, frames, now)


def snapshot_name(symbol: str) -> str:
    """Nome del file di snapshot per un simbolo (uguale a tools/data_snapshot.py)."""
    s = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9^=.\-]{1,20}", s) or ".." in s:
        raise ValueError(f"Simbolo non valido: {symbol!r}")
    return s.replace("^", "_") + ".csv"
