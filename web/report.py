"""
web/report.py
=============
Ciò che la risposta di `/api/backtest` dice oltre ai numeri della strategia:

* `assumptions` (Piano 20 e 24): con quali ipotesi è stato calcolato il
  risultato (fonte e periodo dei dati, regola d'esecuzione, costi,
  dimensionamento, stop, annualizzazione, capitale) e l'impronta SHA-256 dei
  dati usati, per riconoscere due prove fatte sugli stessi dati;
* `benchmark_metrics` (Piano 51): rendimento, CAGR, volatilità, Sharpe e max
  drawdown del Buy & Hold dello stesso periodo, calcolati con le stesse
  funzioni delle metriche della strategia;
* `bars` (Piano 19 e 45): candele OHLC e le due medie mobili dalla prima barra
  valutata, per il grafico dei prezzi della dashboard;
* `costs_breakdown` (giro 5, voce 50): lordo, commissioni, slippage e netto,
  in valuta e in % del capitale, solo a richiesta (`costs_breakdown=true`: fino a
  due backtest in più); senza il parametro è None (`null` nel JSON);
* `monthly_returns` (giro 5, voce 60): rendimento di ogni mese, della strategia
  e del Buy & Hold;
* `relative_metrics` (giro 11, voce 30, contratto I24): beta, alfa di Jensen,
  correlazione, tracking error e information ratio contro il Buy & Hold dello
  stesso periodo e capitale, su rendimenti per barra dopo il riscaldamento;
* `risk_profile` (giro 11, voce 44, contratto I25): per strategia e Buy & Hold,
  tempo sotto il massimo del drawdown peggiore e medio, recovery factor e classe
  (prudente / intermedio / aggressivo; recupero) con le soglie nella risposta;
* `monthly_summary` (giro 11, voce 60, contratto I26): mesi interi e parziali,
  medie mensili e rendimento composto, per il grafico a barre dei mesi.

`backtest_response` sceglie il motore (`engine`): `vectorized` (predefinito,
`BaseStrategy.backtest`) o `events` (`backtest/event_driven.py`: ordini veri del
`PaperBroker`, anche a quantità fissa con `trade_quantity` > 0).

Contratto I19 (giro 9, voce 39): dimensionamento (`check_sizing`, `SIZER_CHOICES`). Parametri di GET
/api/backtest, dei lavori `kind=backtest` e di `static_api.backtest`: `sizer` (auto, percent, fixed,
volatility; predefinito auto), `risk_pct`, `atr_mult`, `atr_window` (predefiniti 1, 2, 14; nell'API, senza
parametri, i SIZER_* del bot). `auto` = quantità fissa con `trade_quantity` > 0, altrimenti quota della cassa;
`volatility` = rischio fisso per trade (`core.pipeline.VolatilitySizer`), solo con il motore a eventi:
`engine=auto` diventa `events`, `engine=vectorized` è un 422 (SIZER_VECTORIZED_TEXT). `assumptions["sizing"]`
ha sempre `sizer` (quello usato davvero: percent, fixed o volatility); con volatility anche `risk_pct`,
`atr_mult`, `atr_window` e `rule` (VOLATILITY_RULE), e `position_size_pct` è il tetto della quota.

Contratto I22 (giro 10, voce 37a): lente (`check_lens_request`, `LENS_CHOICES`, `LensSpec`). Parametro `lens` di GET
/api/backtest, dei lavori `kind=backtest` e di `static_api.backtest`: off, 1m, 5m, 15m, 30m o 1h, candele più fini
che decidono le sole barre ambigue (stop e target nella stessa candela). Assente o `off`: nessuna chiave nuova.
Scelta sconosciuta o lente non più fine delle candele: 422 (stesso testo nei due). Altrimenti `assumptions["lens"]`
dice se la lente è stata usata e, se no, perché (`LENS_*_REASON`: regola prudente, stop).

Modulo puro (solo numpy e pandas): lo usano sia main.py sia web/static_api.py
nel browser (Pyodide), così API e sito senza server danno la stessa risposta.
Lavora sul risultato del backtest e sui dati, non sul JSON già arrotondato.
"""

from __future__ import annotations

import copy
import hashlib
import math
import numbers
import re
from dataclasses import replace

import numpy as np
import pandas as pd

from core.pipeline import (
    VOLATILITY_DEFAULTS,
    VOLATILITY_MAX_ATR_MULT,
    VOLATILITY_MAX_RISK_PCT,
    check_volatility_number,
    check_volatility_window,
)
from strategy.metrics import (
    RELATIVE_MIN_TRACKING_ERROR_PCT,
    drawdown_episodes,
    infer_market,
    relative_stats,
    time_formatter,
    trade_confidence,
)
from strategy.quant_model import BacktestResult, BaseStrategy, compute_metrics

OHLCV = ("open", "high", "low", "close", "volume")
ENGINE = "vectorized"
ENGINES = ("vectorized", "events")
ENGINE_CHOICES = ("auto", *ENGINES)    # auto: events con una quantità fissa > 0, altrimenti vectorized
LISTED_ORDERS = 50                     # ordini rifiutati e saltati elencati nella risposta (gli altri contati)
# Contratto I19: dimensionamento chiesto (`sizer`) e testi dei 422 (uguali per API e sito senza server).
SIZER_CHOICES = ("auto", "percent", "fixed", "volatility")
SIZER_CHOICE_TEXT = "sizer deve essere uno di {choices}, ricevuto {received!r}"
SIZER_FIXED_TEXT = "sizer=fixed richiede trade_quantity > 0"
SIZER_QUANTITY_TEXT = "trade_quantity > 0 vale solo con sizer=auto o fixed, ricevuto sizer={sizer}"
SIZER_VECTORIZED_TEXT = ("sizer=volatility richiede engine=events: il backtest vettorizzato non modella la quantità "
                         "in base alla volatilità")
# Voci 86 e 98: limiti della giornata e budget di perdita (solo con il motore a eventi).
DAILY_NUMBER_TEXT = "{name} deve essere un numero finito tra 0 (spento) e 100 (escluso), ricevuto {received!r}"
DAILY_VECTORIZED_TEXT = ("daily_loss_pct e daily_profit_pct richiedono engine=events: il backtest vettorizzato non "
                         "modella i limiti della giornata né il budget di perdita del giorno")
VOLATILITY_RULE = ("quantità = cassa × risk_pct / 100 / (atr_mult × ATR di Wilder della candela del segnale), al "
                   "massimo position_size_pct% della cassa, per difetto a 6 decimali")
EXECUTION_RULES = {
    "next_open": "Segnale calcolato al close della barra; ordine eseguito all'apertura della barra successiva "
                 "(nessun look-ahead), con commissione e slippage a ogni cambio di posizione.",
    "close": "Ordine eseguito al close della barra del segnale: nella realtà non si può, serve solo per confronto.",
}
BENCHMARK_KEYS = ("total_return_pct", "cagr_pct", "annual_volatility_pct", "sharpe_ratio", "max_drawdown_pct")
_FINGERPRINT_VERSION = b"qts-ohlcv-v1\n"


def dataset_sha256(data: pd.DataFrame) -> str:
    """
    Impronta SHA-256 dei dati OHLCV, uguale con pandas 2 e 3 (anche in Pyodide).

    Forma canonica: un'intestazione con le colonne presenti tra open, high,
    low, close e volume (in quest'ordine, le altre si ignorano), poi l'indice
    come interi a 64 bit in nanosecondi (`as_unit("ns").asi8`: l'unità
    dell'indice, us con pandas 3 e ns con pandas 2, non conta) e i valori come
    float64 little-endian, colonna dopo colonna. NaN e -0.0 si scrivono in un
    solo modo. Niente `hash_pandas_object`, che dipende dalla versione.

    Fuso orario: con un indice con fuso l'impronta è quella degli istanti UTC
    (lo stesso istante in due fusi dà la stessa impronta); un indice senza fuso
    è trattato come se fosse già in UTC (le sue ore si prendono così come sono).
    """
    cols = [c for c in OHLCV if c in data.columns]
    index = data.index
    if isinstance(index, pd.DatetimeIndex):
        stamps = index.as_unit("ns").asi8.astype("<i8")
        kind = b"ns"
    else:                                    # indice non temporale (serie costruite a mano nei test)
        stamps = np.asarray(index, dtype="<f8")
        kind = b"f8"
    h = hashlib.sha256(_FINGERPRINT_VERSION)
    h.update(kind + b"|" + ",".join(cols).encode() + b"|" + str(len(data)).encode() + b"\n")
    h.update(np.ascontiguousarray(stamps).tobytes())
    for col in cols:
        values = data[col].to_numpy(dtype="float64", na_value=np.nan) + 0.0       # + 0.0: -0.0 diventa 0.0
        values = np.where(np.isnan(values), np.nan, values).astype("<f8")        # un solo NaN
        h.update(np.ascontiguousarray(values).tobytes())
    return h.hexdigest()


def candle_quality(data: pd.DataFrame, interval: str | None, symbol: str | None) -> dict | None:
    """
    Qualità delle candele dei dati del backtest (contratto I14, `utils.candle_checks.validate_ohlcv`) con il
    mercato del simbolo (`infer_market`): prezzi ≤ 0 o non numerici e high < low sono errori, buchi e volume
    a zero avvisi. None senza intervallo, con un intervallo che il controllo non conosce o senza il modulo
    (un sito senza server costruito senza `utils/candle_checks.py`, che è in OPTIONAL_PY_FILES).
    """
    try:
        from utils.candle_checks import validate_ohlcv   # qui: il modulo può mancare nel sito senza server
    except ImportError:
        return None
    if not interval:
        return None
    try:
        # Con il simbolo: buchi secondo il calendario della borsa (giro 7, contratto I18).
        return validate_ohlcv(data, str(interval), infer_market(str(symbol or "")), symbol=symbol)
    except ValueError:
        return None


def backtest_assumptions(result, tail: dict, bars_per_year: int | None, data: pd.DataFrame,
                         engine: str = ENGINE, lens: dict | None = None) -> dict:
    """
    Le ipotesi del backtest, dalla risposta del calcolo (`result`), dai campi
    comuni della risposta (`tail`: almeno `data_source`), dal fattore di
    annualizzazione chiesto (`bars_per_year`; None = misurato dalle date) e
    dai dati passati al backtest (`data`, riscaldamento compreso). `engine` è il
    motore che ha prodotto `result`: con `events` il dimensionamento dice anche la
    quantità fissa (`trade_quantity`, 0 = quota della cassa), che quel motore modella.

    `sizing` dice sempre `sizer`, il dimensionamento usato (contratto I19): `percent` col vettorizzato;
    col motore a eventi quello delle metriche (`percent`, `fixed` o `volatility`), e con `volatility` anche
    `risk_pct`, `atr_mult`, `atr_window` e la regola (`VOLATILITY_RULE`); `position_size_pct` è il tetto.

    `data_warning` è vero quando i dati sono la serie simulata (`mock`),
    chiesta o usata come ripiego perché Yahoo non risponde. `candle_quality` è il controllo
    delle candele di `data` (`candle_quality`, contratto I14; None se non si può fare).

    `lens` (contratto I22): il `LensSpec` della lente chiesta; solo allora c'è `lens` = `{"requested", "used",
    "reason", "interval", "period", "data_source", "rows", "start", "end", "sha256"}` (`sha256` =
    `dataset_sha256` delle candele della lente). Con `used=false` il motivo è in `reason`, `period` è quello
    calcolato, `data_source`, `start`, `end` e `sha256` sono null e `rows` 0.
    """
    m = result.metrics
    p = m.get("params", {})
    execution = p.get("execution", "next_open")
    source = tail.get("data_source")
    return {
        "data_source": source,
        "data_warning": source == "mock",
        "period_start": m.get("start"),
        "period_end": m.get("end"),
        "data_start": m.get("data_start"),
        "warmup_bars": m.get("warmup_bars"),
        "bars": m.get("bars"),
        "execution": {"mode": execution, "rule": EXECUTION_RULES.get(execution, execution)},
        "fee_bps": p.get("fee_bps"),
        "slippage_bps": p.get("slippage_bps"),
        "sizing": _sizing_assumption(m, p, engine),
        "stops": {k: p.get(k) for k in ("stop_loss_pct", "take_profit_pct", "trailing_pct")},
        "annualization": {"bars_per_year": m.get("bars_per_year"), "method": "market" if bars_per_year else "measured"},
        "initial_capital": m.get("initial_capital"),
        "engine": engine,
        "dataset_sha256": dataset_sha256(data),
        "dataset_rows": int(len(data)),
        "candle_quality": candle_quality(data, tail.get("interval"), tail.get("symbol")),
        **({"lens": _lens_assumption(lens)} if lens else {}),
    }


def _sizing_assumption(m: dict, p: dict, engine: str) -> dict:
    """`assumptions["sizing"]` (contratto I19) dalle metriche del risultato: vedi `backtest_assumptions`."""
    if engine != "events":
        return {"sizer": "percent", "position_size_pct": p.get("position_size_pct", 100.0),
                "trade_quantity_modeled": False}
    sizer = m.get("sizing", "percent")
    out = {"sizer": sizer, "position_size_pct": m.get("position_size_pct"), "trade_quantity": m.get("trade_quantity", 0.0),
           "trade_quantity_modeled": True}
    if sizer == "volatility":
        out.update(m.get("volatility_sizing") or {})
        out["rule"] = VOLATILITY_RULE
    return out


def benchmark_metrics(result) -> dict:
    """
    Metriche del Buy & Hold dello stesso periodo, capitale e costi (`benchmark_curve`
    del risultato), calcolate da `compute_metrics` come quelle della strategia e con
    lo stesso fattore di annualizzazione (`metrics["bars_per_year"]`).
    """
    m = result.metrics
    capital = float(m["initial_capital"])
    curve = _benchmark_curve(result).astype(float)      # un risultato costruito a mano non ha il benchmark
    # Rendimenti per barra dalla curva; la prima barra parte dal capitale iniziale.
    prev = curve.shift(1)
    prev.iloc[0] = capital
    returns = curve / prev - 1
    params = m.get("params", {})
    out = compute_metrics(
        strategy_returns=returns,
        asset_returns=returns,
        equity=curve,
        trades=result.trades.iloc[0:0],
        initial_capital=capital,
        risk_free_rate=params.get("risk_free_rate", 0.0),
        bars_per_year=m["bars_per_year"],
    )
    return {k: out[k] for k in BENCHMARK_KEYS}


def _benchmark_curve(result) -> pd.Series:
    """Curva del Buy & Hold del risultato; uno costruito a mano, senza, la ricava dai close (come `to_dict`)."""
    curve = result.benchmark_curve
    if curve is None:
        close = result.signals["close"].iloc[-len(result.equity_curve):]
        curve = float(result.metrics["initial_capital"]) * close / close.iloc[0]
    return curve


def monthly_returns(equity: pd.Series, capital: float, benchmark: pd.Series | None = None) -> list[dict]:
    """
    Rendimento di ogni mese (voce 60) in %: equity all'ultima barra del mese contro quella
    all'ultima barra del mese prima (il primo mese contro `capital`). Così il prodotto di
    (1 + m) è il rendimento totale, equity finale / capitale − 1. `benchmark` (Buy & Hold,
    allineato alla curva dalla fine) dà `benchmark_pct` nello stesso modo; senza, None.

    Righe `{"month": "AAAA-MM", "return_pct", "benchmark_pct"}` solo per i mesi con barre, nell'ordine
    della curva; il mese è quello della data dell'indice così com'è (UTC per i dati intraday). Un
    indice non temporale o vuoto non ha mesi ([]). Un mese che parte da un'equity a zero (o non
    finita) ha None. Numeri non arrotondati, perché il prodotto torni.
    """
    if not isinstance(equity.index, pd.DatetimeIndex) or not len(equity):
        return []
    idx = equity.index
    key = np.asarray(idx.year * 100 + idx.month)
    ends = np.flatnonzero(np.r_[key[1:] != key[:-1], True])       # ultima barra di ogni mese

    def by_month(curve) -> list:
        values = np.asarray(curve, dtype=float)[ends]
        prev = np.r_[float(capital), values[:-1]]
        out = []
        for a, b in zip(prev, values):
            ok = math.isfinite(a) and a > 0 and math.isfinite(b)
            out.append(float((b / a - 1) * 100) + 0.0 if ok else None)
        return out

    strat = by_month(equity.to_numpy(dtype=float))
    if benchmark is None:
        bench = [None] * len(ends)
    else:                                   # allineato dalla fine; se è più corto, le prime barre non lo hanno
        b = np.asarray(benchmark, dtype=float)[-len(equity):]
        bench = by_month(np.r_[np.full(len(equity) - len(b), np.nan), b])
    return [{"month": f"{key[e] // 100:04d}-{key[e] % 100:02d}", "return_pct": r, "benchmark_pct": b}
            for e, r, b in zip(ends, strat, bench)]


# ============================================================ Giro 11: metriche relative, profilo di rischio, mesi
# Calcolati sul risultato già pronto (a posteriori), senza toccare `compute_metrics` né le chiavi di prima:
# `report()` aggiunge `relative_metrics` (I24), `risk_profile` (I25) e `monthly_summary` (I26).

def _rounded(value, digits: int):
    """Numero arrotondato per il JSON (`+ 0.0`: niente -0.0), None se manca o non è finito."""
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), digits) + 0.0


# ------------------------------------------------------------ Voce 30: metriche relative (contratto I24)
RELATIVE_MIN_BARS = 30                     # sotto: few_bars = true e nota (si calcola lo stesso)
# RELATIVE_MIN_TRACKING_ERROR_PCT (0,01% annuo: IR non definito sotto) viene da strategy.metrics, che la usa.
RELATIVE_METHOD = ("Rendimenti per barra della strategia e del Buy & Hold dello stesso periodo e capitale, dalla prima "
                   "barra in cui il Buy & Hold è investito (dopo il riscaldamento); beta = cov/var; alfa di Jensen "
                   "annuo = (media eccesso strategia − beta × media eccesso B&H) × barre l'anno; tracking error = "
                   "deviazione dei rendimenti attivi × √barre l'anno; information ratio = media/deviazione dei "
                   "rendimenti attivi × √barre l'anno. Stesse barre l'anno e tasso privo di rischio di Sharpe.")
REL_SHORT_TEXT = "Meno di 2 barre con il Buy & Hold investito: metriche relative non calcolabili"
REL_FEW_TEXT = "Meno di {n} barre: stime poco affidabili"
REL_FLAT_BENCH_TEXT = "Buy & Hold senza variazioni nel periodo: beta, alfa e correlazione non definiti"
REL_FLAT_STRATEGY_TEXT = "Strategia senza variazioni nel periodo (sempre in liquidità): correlazione non definita"
REL_SAME_TEXT = ("Strategia e Buy & Hold con gli stessi rendimenti (tracking error sotto lo 0,01% annuo): information "
                 "ratio non definito")
REL_DROPPED_TEXT = "{n} barre senza rendimento valido escluse (equity a zero o non finita)"


def relative_metrics(result) -> dict:
    """
    Chiave `relative_metrics` (voce 30, contratto I24): beta, alfa di Jensen annuo, correlazione, tracking error,
    information ratio e rendimento attivo annuo della strategia contro il Buy & Hold della stessa curva
    (`_benchmark_curve`, dalla barra t0 dopo il riscaldamento), con `strategy.metrics.relative_stats` e le stesse
    barre l'anno (`metrics["bars_per_year"]`) e tasso privo di rischio di Sharpe. Beta e correlazione a 4 decimali,
    percentuali a 2, IR a 3; `notes` nell'ordine SHORT (e basta) oppure FEW, DROPPED, FLAT_BENCH, FLAT_STRATEGY, SAME.
    """
    m = result.metrics
    stats = relative_stats(result.equity_curve, _benchmark_curve(result), m["bars_per_year"],
                           m.get("params", {}).get("risk_free_rate", 0.0))
    bars = stats["bars"]
    te = stats["tracking_error_annual"]
    if bars < 2:
        notes = [REL_SHORT_TEXT]
    else:
        notes = []
        if bars < RELATIVE_MIN_BARS:
            notes.append(REL_FEW_TEXT.format(n=RELATIVE_MIN_BARS))
        if stats["dropped_bars"]:
            notes.append(REL_DROPPED_TEXT.format(n=stats["dropped_bars"]))
        if stats["flat_benchmark"]:
            notes.append(REL_FLAT_BENCH_TEXT)
        if stats["flat_strategy"]:
            notes.append(REL_FLAT_STRATEGY_TEXT)
        if te is not None and te * 100 < RELATIVE_MIN_TRACKING_ERROR_PCT:
            notes.append(REL_SAME_TEXT)

    def pct(key, digits=2):
        return _rounded(stats[key] * 100, digits) if stats[key] is not None else None

    return {
        "method": RELATIVE_METHOD,
        "bars": bars, "dropped_bars": stats["dropped_bars"], "few_bars": bars < RELATIVE_MIN_BARS,
        "beta": _rounded(stats["beta"], 4), "alpha_annual_pct": pct("alpha_annual"),
        "correlation": _rounded(stats["correlation"], 4),
        "tracking_error_pct": pct("tracking_error_annual"), "information_ratio": _rounded(stats["information_ratio"], 3),
        "active_return_annual_pct": pct("active_return_annual"),
        "notes": notes,
    }


# ------------------------------------------------------------ Voce 44: profilo di rischio (contratto I25)
RISK_THRESHOLDS = {"prudent_max_drawdown_pct": 10.0, "prudent_max_volatility_pct": 15.0,
                   "aggressive_max_drawdown_pct": 25.0, "fast_recovery_bars": 20, "slow_recovery_bars": 100,
                   "min_bars": 30}
RISK_LEVELS = ("prudente", "intermedio", "aggressivo")
RECOVERY_CLASSES = ("veloce", "medio", "lento", "non recuperato", "nessun drawdown")
RISK_RULES_TEXT = ("Soglie nostre, da tarare: prudente se max drawdown < {prudent_max_drawdown_pct:g}% e volatilità "
                   "annua < {prudent_max_volatility_pct:g}%; aggressivo se max drawdown > "
                   "{aggressive_max_drawdown_pct:g}%; altrimenti intermedio. Recupero del drawdown peggiore: veloce "
                   "sotto {fast_recovery_bars} barre, lento oltre {slow_recovery_bars} (barre del backtest: con "
                   "candele intraday sono poche ore). Sotto {min_bars} barre nessuna classe.").format(**RISK_THRESHOLDS)
LEVEL_TEXTS = {
    "prudente": ("prudente (max drawdown sotto il {prudent_max_drawdown_pct:g}% e volatilità annua sotto il "
                 "{prudent_max_volatility_pct:g}%)").format(**RISK_THRESHOLDS),
    "intermedio": "intermedio (né prudente né aggressivo)",
    "aggressivo": "aggressivo (max drawdown oltre il {aggressive_max_drawdown_pct:g}%)".format(**RISK_THRESHOLDS),
}
RECOVERY_TEXTS = {
    "veloce": "veloce (meno di {fast_recovery_bars:g} barre per tornare al massimo)".format(**RISK_THRESHOLDS),
    "medio": "medio (da {fast_recovery_bars:g} a {slow_recovery_bars:g} barre)".format(**RISK_THRESHOLDS),
    "lento": "lento (oltre {slow_recovery_bars:g} barre)".format(**RISK_THRESHOLDS),
    "non recuperato": "non recuperato: a fine periodo l'equity è ancora sotto il massimo prima del drawdown peggiore",
    "nessun drawdown": "nessun drawdown: l'equity non è mai scesa sotto un massimo precedente",
}
RISK_UNCLASSIFIED_TEXT = "non classificato: meno di {min_bars} barre".format(**RISK_THRESHOLDS)


def classify_risk(max_dd_pct, vol_pct, tuw_bars, recovered: bool, has_drawdown: bool, bars: int,
                  thresholds: dict = RISK_THRESHOLDS) -> tuple:
    """
    Classe di rischio e di recupero `(level, recovery)` con le soglie `thresholds` (`RISK_THRESHOLDS`), sui valori
    mostrati (max drawdown e volatilità annua in %, arrotondati come nella risposta):

    - meno di `min_bars` barre: `(None, None)`;
    - `level`: «prudente» se |max DD| < prudente **e** volatilità < prudente; «aggressivo» se |max DD| > aggressivo;
      altrimenti «intermedio» (sul bordo: 25 esatto intermedio, 10 esatto non prudente). Un valore mancante: None;
    - `recovery` del drawdown peggiore: «nessun drawdown», «non recuperato», «veloce» sotto `fast_recovery_bars`,
      «lento» oltre `slow_recovery_bars`, altrimenti «medio» (i due bordi compresi).
    """
    if bars < thresholds["min_bars"]:
        return None, None
    if max_dd_pct is None or vol_pct is None:
        level = None
    elif abs(max_dd_pct) < thresholds["prudent_max_drawdown_pct"] and vol_pct < thresholds["prudent_max_volatility_pct"]:
        level = "prudente"
    elif abs(max_dd_pct) > thresholds["aggressive_max_drawdown_pct"]:
        level = "aggressivo"
    else:
        level = "intermedio"
    if not has_drawdown:
        recovery = "nessun drawdown"
    elif not recovered or tuw_bars is None:
        recovery = "non recuperato"
    elif tuw_bars < thresholds["fast_recovery_bars"]:
        recovery = "veloce"
    elif tuw_bars > thresholds["slow_recovery_bars"]:
        recovery = "lento"
    else:
        recovery = "medio"
    return level, recovery


def _bars_text(n: int) -> str:
    return f"{n} barra" if n == 1 else f"{n} barre"


def _risk_profile(curve: pd.Series, capital: float, shown: dict) -> dict:
    """Profilo di una curva (strategia o Buy & Hold); `shown` = max drawdown, volatilità e rendimento mostrati."""
    values = np.asarray(curve, dtype=float)
    n = len(values)
    episodes = drawdown_episodes(values)
    index = curve.index
    fmt = time_formatter(index) if isinstance(index, pd.DatetimeIndex) else None

    def date(pos):
        return fmt(index[pos]) if fmt is not None and pos is not None else None

    worst = None
    if episodes:
        with np.errstate(divide="ignore", invalid="ignore"):
            dd = values / np.fmax.accumulate(values) - 1
        low = int(np.nanargmin(dd))
        worst = next(e for e in episodes if e["start"] <= low <= e["end"])
    recovered_eps = [e for e in episodes if e["recovery"] is not None]
    if worst is None:
        tuw = days = None
        tuw_text = "nessun drawdown"
        worst_out = None
        recovery_factor = None
    else:
        recovered = worst["recovery"] is not None
        under = worst["end"] - worst["start"] + 1
        tuw = worst["recovery"] - worst["peak"] if recovered else None
        days = None
        if recovered and isinstance(index, pd.DatetimeIndex):
            days = _rounded((index[worst["recovery"]] - index[worst["peak"]]).total_seconds() / 86_400, 2)
        tuw_text = _bars_text(tuw) if recovered else f"non recuperato (sotto il massimo da {_bars_text(under)})"
        worst_out = {"depth_pct": _rounded(worst["depth"] * 100, 2), "peak": date(worst["peak"]),
                     "trough": date(worst["trough"]), "recovery": date(worst["recovery"]), "recovered": recovered,
                     "bars_under_water": int(under)}
        recovery_factor = _rounded((values[-1] / capital - 1) / abs(worst["depth"]), 3)
    level, recovery = classify_risk(shown.get("max_drawdown_pct"), shown.get("annual_volatility_pct"), tuw,
                                    worst is not None and worst["recovery"] is not None, worst is not None, n)
    unclassified = n < RISK_THRESHOLDS["min_bars"]
    return {
        "bars": n,
        "max_drawdown_pct": shown.get("max_drawdown_pct"),
        "annual_volatility_pct": shown.get("annual_volatility_pct"),
        "total_return_pct": shown.get("total_return_pct"),
        "recovery_factor": recovery_factor,
        "time_under_water_bars": tuw, "time_under_water_days": days, "time_under_water_text": tuw_text,
        "worst_drawdown": worst_out,
        "avg_time_under_water_bars": (_rounded(sum(e["recovery"] - e["peak"] for e in recovered_eps) / len(recovered_eps), 2)
                                      if recovered_eps else None),
        "drawdowns": len(episodes), "recovered_drawdowns": len(recovered_eps),
        "level": level,
        "level_text": RISK_UNCLASSIFIED_TEXT if unclassified else LEVEL_TEXTS.get(level),
        "recovery": recovery,
        "recovery_text": RISK_UNCLASSIFIED_TEXT if unclassified else RECOVERY_TEXTS.get(recovery),
    }


def risk_profile(result, benchmark_metrics: dict) -> dict:
    """
    Chiave `risk_profile` (voce 44, contratto I25): per la strategia (`equity_curve`, `result.metrics`) e per il
    Buy & Hold dello stesso capitale e periodo (`_benchmark_curve`, `benchmark_metrics` già calcolate da `report`)
    tempo sotto il massimo del drawdown peggiore e medio degli episodi recuperati (`drawdown_episodes`), recovery
    factor (rendimento netto / |max drawdown|, dalla curva) e classe con le soglie dichiarate (`RISK_THRESHOLDS`,
    `RISK_RULES_TEXT`), calcolata sui valori mostrati (`classify_risk`).
    """
    m = result.metrics
    capital = float(m.get("params", {}).get("initial_capital", m["initial_capital"]))
    return {
        "thresholds": dict(RISK_THRESHOLDS),
        "rules": RISK_RULES_TEXT,
        "strategy": _risk_profile(result.equity_curve, capital, m),
        "benchmark": _risk_profile(_benchmark_curve(result), capital, benchmark_metrics),
    }


# ------------------------------------------------------------ Voce 60, backtest: riepilogo dei mesi (contratto I26)
MONTHLY_RULE_TEXT = ("Rendimento di ogni mese: equity all'ultima barra del mese contro l'ultima del mese prima (il primo "
                     "mese contro il capitale). Il primo e l'ultimo mese sono parziali e restano fuori dalla media dei "
                     "mesi interi; media aritmetica dei mesi.")
MONTHLY_FEW_TEXT = "Meno di 3 mesi: il primo e l'ultimo sono parziali, nessuna media sui mesi interi"
MONTHLY_NO_MONTHS_TEXT = "Nessun mese: l'indice dei dati non è di date"


def _mean(values: list):
    present = [v for v in values if v is not None]
    if not present:
        return None
    total = 0.0
    for v in present:                       # da sinistra a destra, come la pagina
        total += v
    return total / len(present) + 0.0


def _compounded(values: list):
    if not values or any(v is None for v in values):
        return None
    product = 1.0
    for v in values:
        product *= 1 + v / 100
    return (product - 1) * 100 + 0.0


def monthly_summary(rows: list[dict]) -> dict:
    """
    Chiave `monthly_summary` (voce 60, contratto I26) dalle righe di `monthly_returns` (gli stessi numeri della
    tabella): il primo e l'ultimo mese sono sempre parziali; medie aritmetiche dei mesi interi (la linea del grafico)
    e di tutti, mesi interi positivi, rendimento composto (∏(1 + r) − 1 = rendimento totale della curva), per la
    strategia e il Buy & Hold. Numeri non arrotondati; i mesi senza valore (None) restano fuori dalle medie e
    rendono None il composto.
    """
    months = len(rows)
    partial = [rows[0]["month"], rows[-1]["month"]] if months >= 2 else [r["month"] for r in rows]
    full = rows[1:-1]
    strat_full = [r["return_pct"] for r in full]
    bench_full = [r["benchmark_pct"] for r in full]
    note = MONTHLY_NO_MONTHS_TEXT if months == 0 else MONTHLY_FEW_TEXT if not full else None
    return {
        "rule": MONTHLY_RULE_TEXT,
        "months": months, "full_months": len(full), "partial_months": partial,
        "mean_full_pct": _mean(strat_full), "benchmark_mean_full_pct": _mean(bench_full),
        "mean_all_pct": _mean([r["return_pct"] for r in rows]),
        "benchmark_mean_all_pct": _mean([r["benchmark_pct"] for r in rows]),
        "positive_full_months": sum(1 for v in strat_full if v is not None and v > 0),
        "benchmark_positive_full_months": sum(1 for v in bench_full if v is not None and v > 0),
        "compounded_pct": _compounded([r["return_pct"] for r in rows]),
        "benchmark_compounded_pct": _compounded([r["benchmark_pct"] for r in rows]),
        "note": note,
    }


def _num(value, digits: int = 8):
    """Numero per il JSON del grafico: `digits` cifre significative (va bene anche per prezzi minuscoli), None se manca."""
    v = float(value)
    return float(f"{v:.{digits}g}") + 0.0 if math.isfinite(v) else None


def price_bars(result, data: pd.DataFrame, strategy: BaseStrategy | None = None) -> list[dict]:
    """
    Candele e medie mobili delle barre valutate (le stesse date di `equity_curve`), per il
    grafico dei prezzi: `date` (stesso formato della curva), `open`, `high`, `low`, `close`,
    `sma_short`, `sma_long` (8 cifre significative; None se manca).

    Le medie vengono dai segnali del backtest vettorizzato (`result.signals`); il backtest a
    eventi non li ha e li calcola `strategy.generate_signals(data)` sugli stessi dati. Una
    strategia senza medie mobili (RSI/MACD) dà `sma_short` e `sma_long` None.
    """
    n = len(result.equity_curve)
    signals = getattr(result, "signals", None)
    if signals is None:
        if strategy is None:
            raise ValueError("Senza i segnali del backtest serve la strategia per le medie mobili.")
        signals = strategy.generate_signals(data)
    rows = data.iloc[len(data) - n:]
    sig = signals.iloc[len(signals) - n:]
    fmt = time_formatter(data.index)
    cols = {c: (rows[c].to_numpy(dtype=float) if c in rows.columns else np.full(n, np.nan))
            for c in ("open", "high", "low", "close")}
    cols.update({c: (sig[c].to_numpy(dtype=float) if c in sig.columns else np.full(n, np.nan))
                 for c in ("sma_short", "sma_long")})
    keys = ("open", "high", "low", "close", "sma_short", "sma_long")
    return [{"date": fmt(ts), **{k: _num(cols[k][i]) for k in keys}} for i, ts in enumerate(rows.index)]


def event_to_dict(ev, index: pd.Index | None = None) -> dict:
    """
    Risultato del backtest a eventi (`EventBacktestResult`) nel formato di
    `BacktestResult.to_dict`: stesse chiavi (`metrics`, `equity_curve`, `trades`,
    `round_trips`, `warmup`) e stessi arrotondamenti, più `rejected` e `skipped`. Gli ordini
    portano quantità, commissione e motivo ma **non** `order_id`: sono uuid casuali,
    e due backtest uguali (API e sito senza server) devono dare lo stesso JSON.
    `in_market` è la posizione detenuta quando l'equity della barra si registra. Di `rejected`
    e `skipped` si elencano solo i primi `LISTED_ORDERS` (la dashboard usa il conteggio), con il
    totale in `rejected_total` e `skipped_total`. `index`
    (l'indice dei dati, riscaldamento compreso) sceglie il formato delle date come
    `to_dict`; senza, quello della curva.
    """
    fmt = time_formatter(ev.equity_curve.index if index is None else index)
    bench = ev.benchmark_curve.to_numpy()
    held = ev.positions.to_numpy()
    closed = ev.round_trips.loc[ev.round_trips["status"] == "closed", "net_pct"].tolist()
    metrics = ev.metrics if "expectancy_ci95_pct" in ev.metrics else {**ev.metrics, **trade_confidence(closed)}

    def orders(frame: pd.DataFrame, fields: tuple[str, ...]) -> list[dict]:
        out = []
        for d, row in frame.iterrows():
            item = {"date": fmt(d)}
            for k in fields:
                v = row[k]
                item[k] = (round(float(v), {"price": 4, "quantity": 6, "fee": 4}[k]) if k in ("price", "quantity", "fee")
                           else (v if isinstance(v, str) else None))
            out.append(item)
        return out

    # Stessa serializzazione della tabella dei trade del vettorizzato (usa solo `round_trips`).
    trips = BacktestResult._round_trips_json(ev, fmt)
    return {
        "metrics": metrics,
        "equity_curve": [{"date": fmt(d), "equity": round(float(v), 2), "benchmark": round(float(bench[i]), 2),
                          "in_market": int(held[i])} for i, (d, v) in enumerate(ev.equity_curve.items())],
        "trades": orders(ev.trades, ("side", "price", "quantity", "fee", "reason")),
        "round_trips": trips,
        "rejected": orders(ev.rejected.iloc[:LISTED_ORDERS], ("side", "price", "quantity", "reason")),
        "rejected_total": int(len(ev.rejected)),
        "skipped": orders(ev.skipped.iloc[:LISTED_ORDERS], ("side", "price", "quantity", "reason")),
        "skipped_total": int(len(ev.skipped)),
        # Riscaldamento degli indicatori (contratto I8), come `to_dict()["warmup"]` del vettorizzato (una copia).
        **({"warmup": copy.deepcopy(ev.warmup)} if getattr(ev, "warmup", None) is not None else {}),
    }


def check_engine(engine: str, trade_quantity) -> tuple[str, float]:
    """
    Motore e quantità fissa di una richiesta di backtest, come li accettano l'API e il sito
    senza server: `engine` tra `ENGINE_CHOICES` (nessuna pulizia del testo), `trade_quantity` un
    numero finito >= 0 (0 = quota della cassa). `auto` (il predefinito) diventa `events` con una
    quantità > 0 e `vectorized` altrimenti: così i `params` di /api/status, che portano la quantità
    del bot, sono una richiesta valida. Una quantità > 0 con `engine="vectorized"` chiesto è un
    `ValueError`: il backtest vettorizzato non la modella. Restituisce il motore usato davvero.
    """
    if engine not in ENGINE_CHOICES:
        raise ValueError(f"engine deve essere uno di {list(ENGINE_CHOICES)}, ricevuto {engine!r}")
    ok = isinstance(trade_quantity, numbers.Real) and not isinstance(trade_quantity, bool)
    if not ok or not math.isfinite(trade_quantity) or trade_quantity < 0:
        raise ValueError("trade_quantity deve essere un numero finito maggiore o uguale a 0 (0 = quota della cassa)")
    if engine == "auto":
        engine = "events" if trade_quantity > 0 else "vectorized"
    if engine == "vectorized" and trade_quantity > 0:
        raise ValueError("trade_quantity > 0 richiede engine=events: il backtest vettorizzato non modella "
                         "la quantità fissa")
    return engine, float(trade_quantity)


def check_daily_number(name: str, value) -> float:
    """Limite della giornata in % (voci 86 e 98): None o 0 = spento, altrimenti un numero finito in (0, 100)."""
    if value is None:
        return 0.0
    ok = isinstance(value, numbers.Real) and not isinstance(value, bool)
    if not (ok and math.isfinite(value) and 0 <= value < 100):
        raise ValueError(DAILY_NUMBER_TEXT.format(name=name, received=value))
    return float(value)


def check_sizing(engine: str, trade_quantity, sizer: str = "auto", risk_pct=VOLATILITY_DEFAULTS["risk_pct"],
                 atr_mult=VOLATILITY_DEFAULTS["atr_mult"], atr_window=VOLATILITY_DEFAULTS["atr_window"],
                 daily_loss_pct=None, daily_profit_pct=None) -> tuple[str, dict]:
    """
    Motore e dimensionamento di una richiesta di backtest (contratto I19), come li accettano l'API e il sito
    senza server; `ValueError` (422) con lo stesso testo nei due. Controlli in quest'ordine:

    1. `engine` e `trade_quantity` come `check_engine` (stessi testi);
    2. `sizer` tra `SIZER_CHOICES` (nessuna pulizia del testo);
    3. `risk_pct`, poi `atr_mult`: numeri finiti, 0 < x <= 100 (validati sempre, anche con un altro sizer);
    4. `atr_window`: intero tra 1 e 500;
    5. `sizer=fixed` richiede `trade_quantity` > 0;
    6. `trade_quantity` > 0 solo con `sizer` auto o fixed;
    7. `sizer=volatility` richiede il motore a eventi: `engine=auto` diventa `events`, `vectorized` è un errore;
    8. `daily_loss_pct` e `daily_profit_pct` (voci 86 e 98; None o 0 = spenti, altrimenti 0 < x < 100; validati
       sempre): con uno acceso valgono come `sizer=volatility` al punto 7 (`auto` diventa `events`, `vectorized`
       è un errore con DAILY_VECTORIZED_TEXT).

    Restituisce (motore usato, spec) con spec = {"sizer": percent|fixed|volatility (quello usato),
    "trade_quantity": float, "volatility": {"risk_pct", "atr_mult", "atr_window"} o None,
    "daily": {"daily_loss_pct", "daily_profit_pct"}} (la chiave `daily` solo con un limite acceso).
    """
    used, quantity = check_engine(engine, trade_quantity)
    if sizer not in SIZER_CHOICES:
        raise ValueError(SIZER_CHOICE_TEXT.format(choices=list(SIZER_CHOICES), received=sizer))
    risk = check_volatility_number("risk_pct", risk_pct, VOLATILITY_MAX_RISK_PCT)
    mult = check_volatility_number("atr_mult", atr_mult, VOLATILITY_MAX_ATR_MULT)
    window = check_volatility_window("atr_window", atr_window)
    if sizer == "fixed" and not quantity > 0:
        raise ValueError(SIZER_FIXED_TEXT)
    if sizer in ("percent", "volatility") and quantity > 0:
        raise ValueError(SIZER_QUANTITY_TEXT.format(sizer=sizer))
    volatility = None
    if sizer == "volatility":
        if engine == "vectorized":
            raise ValueError(SIZER_VECTORIZED_TEXT)
        used = "events"
        volatility = {"risk_pct": risk, "atr_mult": mult, "atr_window": window}
    loss = check_daily_number("daily_loss_pct", daily_loss_pct)
    profit = check_daily_number("daily_profit_pct", daily_profit_pct)
    daily = None
    if loss > 0 or profit > 0:
        if engine == "vectorized":
            raise ValueError(DAILY_VECTORIZED_TEXT)
        used = "events"
        daily = {"daily_loss_pct": loss, "daily_profit_pct": profit}
    effective = "volatility" if volatility else ("fixed" if quantity > 0 else "percent")
    spec = {"sizer": effective, "trade_quantity": quantity, "volatility": volatility}
    if daily is not None:
        spec["daily"] = daily                       # solo con un limite acceso: senza, lo spec è quello di prima
    return used, spec


# Contratto I22 (giro 10, voce 37a): lente di GET /api/backtest, dei lavori kind=backtest e di static_api.backtest.
LENS_CHOICES = ("off", "1m", "5m", "15m", "30m", "1h")
LENS_CHOICE_TEXT = "lens deve essere uno di {choices}, ricevuto {received}"
LENS_FINER_TEXT = "lens={lens} non è più fine delle candele del backtest ({interval}): scegli candele più brevi"
LENS_NO_AMBIGUITY_REASON = ("Lente non usata: servono take profit e stop loss (o trailing stop), altrimenti nessuna "
                            "candela tocca due livelli")
LENS_MOCK_REASON = ("Lente non usata: le candele {lens} non sono di mercato (serie simulata: senza server o senza Yahoo "
                    "non ci sono candele intraday vere); vale la regola prudente (stop)")
LENS_FETCH_REASON = "Lente non usata: candele {lens} non scaricate ({error}); vale la regola prudente (stop)"
LENS_EMPTY_REASON = "Lente non usata: nessuna candela {lens} nel periodo; vale la regola prudente (stop)"
LENS_INCOMPLETE_REASON = ("Lente non usata: le candele {lens} scaricate sono incomplete o illeggibili (servono high e "
                          "low numerici); vale la regola prudente (stop)")
LENS_ECHO_CHARS = 40                   # valore ricevuto nel 422 della scelta: repr tagliato con «…» come in dataset
LENS_ERROR_CHARS = 120                 # errore del download riportato in LENS_FETCH_REASON
_CALENDAR_MINUTES = {"1d": 1440, "1wk": 10080, "1mo": 43200}
# `LensSpec` (contratto I22): dict {"requested", "frame", "reason", "period", "data_source"}, vedi `lens_spec`.
LensSpec = dict


def _interval_minutes(interval: str) -> int | None:
    from utils.data_fetcher import _INTERVAL_MINUTES   # qui: il modulo resta puro a livello di import

    return _CALENDAR_MINUTES.get(interval, _INTERVAL_MINUTES.get(interval))


def check_lens_request(lens: str | None, interval: str, levels: dict) -> tuple[str | None, str | None]:
    """
    Lente chiesta (`lens`, testo grezzo; None = assente) per un backtest con candele `interval` e uscite `levels`
    (`stop_loss_pct`, `take_profit_pct`, `trailing_pct`; None = spente). Stessa funzione per API e sito.

    Restituisce (intervallo della lente da scaricare o None, motivo per non usarla o None); `(None, None)` senza
    lente o con `off`. `ValueError` (422, stesso testo nei due) se la scelta non è in `LENS_CHOICES` (nessuna pulizia
    del testo; il valore ricevuto si ripete con repr, tagliato a `LENS_ECHO_CHARS` caratteri con «…») o se la
    lente non è più fine delle candele. Senza take profit, o senza stop loss e trailing, nessuna candela può
    toccare due livelli: motivo `LENS_NO_AMBIGUITY_REASON` e niente da scaricare.
    """
    if lens is not None and lens not in LENS_CHOICES:
        text = str(lens)
        echo = repr(text if len(text) <= LENS_ECHO_CHARS else text[:LENS_ECHO_CHARS] + "…")
        raise ValueError(LENS_CHOICE_TEXT.format(choices=list(LENS_CHOICES), received=echo))
    if lens is None or lens == "off":
        return None, None
    bar = _interval_minutes(interval)
    if bar is not None and _interval_minutes(lens) >= bar:
        raise ValueError(LENS_FINER_TEXT.format(lens=lens, interval=interval))
    levels = levels or {}
    has_stop = levels.get("stop_loss_pct") is not None or levels.get("trailing_pct") is not None
    if levels.get("take_profit_pct") is None or not has_stop:
        return None, LENS_NO_AMBIGUITY_REASON
    return lens, None


def lens_levels(params) -> dict:
    """Le uscite di parametri di strategia (`StrategyParams` o simili) per `check_lens_request`."""
    return {k: getattr(params, k, None) for k in ("stop_loss_pct", "take_profit_pct", "trailing_pct")}


def lens_spec(requested: str, period: str, frame: pd.DataFrame | None = None, reason: str | None = None,
              data_source: str | None = None) -> dict:
    """
    `LensSpec` (contratto I22): `{"requested", "frame", "reason", "period", "data_source"}`. `frame` sono le
    candele della lente (colonne `high` e `low`, indice UTC senza fuso come i dati del backtest) o None quando
    non si usa, e allora `reason` dice perché. `period` è quello delle candele della lente (`max_period`).
    """
    return {"requested": requested, "frame": frame, "reason": reason, "period": period,
            "data_source": data_source if frame is not None else None}


def lens_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """
    Le colonne `high` e `low` delle candele della lente, con l'indice in UTC senza fuso e in ordine.
    `ValueError("candele della lente senza high e low numerici")` se le colonne mancano o non sono numeriche;
    `ValueError("candele della lente con un indice di date illeggibile")` se l'indice non è di date
    (`DatetimeIndex`), ha date mancanti (NaT), non si porta in UTC né in nanosecondi (date fuori dal range dei
    nanosecondi, come l'anno 2500) o non è crescente dopo l'ordinamento. Chi la chiama risponde con
    `LENS_INCOMPLETE_REASON`.
    """
    try:
        out = frame[["high", "low"]].astype(float)
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError("candele della lente senza high e low numerici") from exc
    try:
        index = out.index
        if not isinstance(index, pd.DatetimeIndex):
            raise TypeError(f"indice {type(index).__name__} di tipo {index.dtype}, non di date")
        if index.hasnans:
            raise ValueError("indice con date mancanti (NaT)")
        if index.tz is not None:
            index = index.tz_convert("UTC").tz_localize(None)
        out.index = index.as_unit("ns")                  # come `dataset_sha256`: fuori range → OutOfBoundsDatetime
        out = out.sort_index()
        if not out.index.is_monotonic_increasing:
            raise ValueError("indice non crescente dopo l'ordinamento")
        return out
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("candele della lente con un indice di date illeggibile") from exc


def _lens_args(lens: dict | None, tail: dict) -> tuple:
    """(candele, durata delle barre) da passare ai motori per un `LensSpec`; (None, None) senza lente."""
    frame = lens.get("frame") if lens else None
    return (frame, tail.get("interval")) if frame is not None else (None, None)


def _lens_assumption(lens: dict) -> dict:
    """`assumptions["lens"]` (contratto I22) da un `LensSpec`."""
    frame = lens.get("frame")
    used = frame is not None
    fmt = time_formatter(frame.index) if used and len(frame) else None
    return {"requested": lens.get("requested"), "used": used, "reason": lens.get("reason"),
            "interval": lens.get("requested"), "period": lens.get("period"),
            "data_source": lens.get("data_source") if used else None,
            "rows": int(len(frame)) if used else 0,
            "start": fmt(frame.index[0]) if fmt else None, "end": fmt(frame.index[-1]) if fmt else None,
            "sha256": dataset_sha256(frame) if used else None}


COSTS_METHOD = ("Scomposizione in sequenza: lordo = stesso backtest senza commissioni né slippage; "
                "commissioni = lordo − stesso backtest con le sole commissioni; slippage = il resto fino al netto. "
                "Con stop o ordini rifiutati le parti dipendono dal percorso (i costi possono cambiare uscite e "
                "ordini) e una voce può risultare negativa, cioè a favore.")


def costs_breakdown(strategy: BaseStrategy, data: pd.DataFrame, bars_per_year: int | None, result,
                    engine: str = ENGINE, trade_quantity: float = 0.0, symbol: str = "ASSET",
                    volatility: dict | None = None, lens: pd.DataFrame | None = None, lens_interval=None,
                    daily: dict | None = None) -> dict:
    """
    Quanto del risultato se ne va in commissioni e quanto in slippage (voce 50), in valuta e in %
    del capitale iniziale. `result` è il backtest con i costi veri (il netto); lo stesso backtest,
    con lo stesso motore, si rifà senza costi (il lordo) e con le sole commissioni. Così, per
    costruzione, lordo − commissioni − slippage = netto (a meno degli errori di arrotondamento
    dei float, sotto 1e-9 relativo). Commissioni e slippage sono positivi quando tolgono.

    Senza slippage il backtest con le sole commissioni è `result` stesso, e senza costi anche il
    lordo: nessun backtest in più. I numeri non sono arrotondati, perché la somma torni. Le varianti usano lo
    stesso dimensionamento (`trade_quantity`, `volatility` del contratto I19) e la stessa lente (`lens`,
    `lens_interval`, contratto I22).
    """
    p = strategy.params
    capital = float(p.initial_capital)
    fee, slip = float(p.fee_bps), float(getattr(p, "slippage_bps", 0.0))

    def final(r) -> float:
        return float(r.equity_curve.iloc[-1]) if len(r.equity_curve) else capital

    def variant(fee_bps: float, slippage_bps: float) -> float:
        other = type(strategy)(replace(p, fee_bps=fee_bps, slippage_bps=slippage_bps))
        return final(run_engine(other, data, bars_per_year, engine, trade_quantity, symbol, volatility, lens,
                                lens_interval, daily))

    net = final(result)
    fees_only = net if slip == 0 else variant(fee, 0.0)
    gross = fees_only if fee == 0 else variant(0.0, 0.0)
    pnl = {"gross_pnl": gross - capital, "fees": gross - fees_only, "slippage": fees_only - net, "net_pnl": net - capital}
    pct = {"gross_return_pct": "gross_pnl", "fees_pct": "fees", "slippage_pct": "slippage", "net_return_pct": "net_pnl"}
    return {"method": COSTS_METHOD, "initial_capital": capital, "fee_bps": fee, "slippage_bps": slip,
            **{k: float(v) + 0.0 for k, v in pnl.items()},
            **{k: float(pnl[src] / capital * 100) + 0.0 for k, src in pct.items()}}


def run_engine(strategy: BaseStrategy, data: pd.DataFrame, bars_per_year: int | None, engine: str,
               trade_quantity: float = 0.0, symbol: str = "ASSET", volatility: dict | None = None,
               lens: pd.DataFrame | None = None, lens_interval=None, daily: dict | None = None):
    """
    Un backtest con il motore già controllato da `check_engine` / `check_sizing`: `vectorized`
    (`BaseStrategy.backtest`) o `events` (`run_event_backtest` con `strict=False`, la quantità fissa
    `trade_quantity` o il rischio fisso `volatility`, il simbolo `symbol` nei motivi degli ordini e senza log
    degli ordini, `quiet_orders`). `lens` e `lens_interval` (contratto I22): candele più fini per le barre
    ambigue e durata delle barre del backtest, passate così come sono ai due motori (None = senza lente: stesso
    risultato di prima). `daily` (voci 86 e 98): `daily_loss_pct` e `daily_profit_pct` di `check_sizing`; con uno
    acceso il backtest a eventi usa una `ProtectionRisk` nuova a ogni esecuzione, con il calendario del `symbol`.
    """
    lens_kw = {"lens": lens, "lens_interval": lens_interval} if lens is not None else {}
    if engine != "events":
        return strategy.backtest(data, bars_per_year=bars_per_year, **lens_kw)
    from backtest.event_driven import run_event_backtest   # solo quando serve: carica broker e pipeline
    from execution.broker import quiet_orders

    risk = None
    if daily:
        from core.pipeline import ProtectionRisk
        try:
            from utils.market_calendar import exchange_for
            calendar = exchange_for(symbol)
        except ImportError:                         # senza il modulo dei calendari: data UTC
            calendar = None
        risk = ProtectionRisk(daily_loss_pct=daily["daily_loss_pct"], daily_profit_pct=daily["daily_profit_pct"],
                              calendar=calendar)
    with quiet_orders():
        return run_event_backtest(strategy, data, symbol=symbol, trade_quantity=trade_quantity, risk=risk,
                                  bars_per_year=bars_per_year, strict=False, volatility=volatility, **lens_kw)


def backtest_response(strategy: BaseStrategy, data: pd.DataFrame, bars_per_year: int | None, tail: dict,
                      engine: str = "auto", trade_quantity: float = 0.0, costs: bool = False,
                      sizing: dict | None = None, lens: dict | None = None) -> dict:
    """
    Risposta completa di `/api/backtest` (API e sito senza server): risultato del motore
    scelto, campi comuni (`tail`) e `report` (con `relative_metrics`, `risk_profile` e `monthly_summary` del
    giro 11, che arrivano così uguali anche ai lavori e al sito senza server). Il backtest a eventi gira con `strict=False`
    (segnali calcolati una volta: uguale a `strict` per le strategie senza look-ahead, che
    `tests/test_lookahead.py` verifica), con la quantità fissa `trade_quantity` (0 = quota), con il
    simbolo della richiesta (nei motivi degli ordini) e senza log degli ordini (`quiet_orders`):
    il broker del backtest non deve riempire il registro del bot. `costs` (parametro `costs_breakdown`)
    chiede il dettaglio dei costi, che costa fino a due backtest in più: senza, `costs_breakdown` è None.
    `sizing` (contratto I19): il dimensionamento chiesto, chiavi facoltative `sizer`, `risk_pct`, `atr_mult`,
    `atr_window` (mancanti = predefiniti di `check_sizing`), controllato con `check_sizing`.
    `lens` (contratto I22): il `LensSpec` della lente chiesta (`lens_spec`) o None; con le sue candele (`frame`)
    il backtest le usa per le barre ambigue, con durata delle barre `tail["interval"]`, e `assumptions["lens"]`
    descrive la lente (anche quando non si usa, con il motivo). Senza, nessuna chiave nuova.
    """
    engine, spec = check_sizing(engine, trade_quantity, **(sizing or {}))
    symbol = str(tail.get("symbol") or "ASSET")
    result = run_engine(strategy, data, bars_per_year, engine, spec["trade_quantity"], symbol, spec["volatility"],
                        *_lens_args(lens, tail), spec.get("daily"))
    out = event_to_dict(result, data.index) if engine == "events" else result.to_dict()
    out.update(tail)
    out.update(report(result, tail, bars_per_year, data, engine=engine, strategy=strategy,
                      trade_quantity=spec["trade_quantity"], costs=costs, sizing=spec, lens=lens))
    return out


def report(result, tail: dict, bars_per_year: int | None, data: pd.DataFrame, engine: str = ENGINE,
           strategy: BaseStrategy | None = None, trade_quantity: float = 0.0, costs: bool = False,
           sizing: dict | None = None, lens: dict | None = None) -> dict:
    """
    I campi da aggiungere alla risposta di `/api/backtest` (API e sito senza server): ipotesi, metriche del
    Buy & Hold, barre del grafico, rendimenti mensili (`monthly_returns`), metriche relative al Buy & Hold
    (`relative_metrics`), profilo di rischio (`risk_profile`), riepilogo dei mesi (`monthly_summary`; giro 11,
    calcolati sul risultato già pronto, senza toccare le metriche) e il dettaglio dei costi
    (`costs_breakdown`): solo se chiesto (`costs`) e con la strategia, perché rifà il backtest senza costi;
    altrimenti None. `sizing` è lo spec di `check_sizing`: le varianti dei costi usano lo stesso dimensionamento.
    `lens` è il `LensSpec` (contratto I22) o None: le varianti dei costi usano la stessa lente.
    """
    capital = float(strategy.params.initial_capital) if strategy is not None else float(result.metrics["initial_capital"])
    out = {"assumptions": backtest_assumptions(result, tail, bars_per_year, data, engine, lens=lens),
           "benchmark_metrics": benchmark_metrics(result),
           "bars": price_bars(result, data, strategy),
           "monthly_returns": monthly_returns(result.equity_curve, capital, _benchmark_curve(result))}
    # Giro 11 (contratti I24, I25, I26): chiavi nuove, calcolate sul risultato già pronto.
    out["relative_metrics"] = relative_metrics(result)
    out["risk_profile"] = risk_profile(result, out["benchmark_metrics"])
    out["monthly_summary"] = monthly_summary(out["monthly_returns"])
    out["costs_breakdown"] = (costs_breakdown(strategy, data, bars_per_year, result, engine, trade_quantity,
                                              str(tail.get("symbol") or "ASSET"), (sizing or {}).get("volatility"),
                                              *_lens_args(lens, tail), (sizing or {}).get("daily"))
                              if costs and strategy is not None else None)
    return out


# Valori di un parametro booleano come li accetta FastAPI (pydantic), senza distinzione tra maiuscole e minuscole.
FLAG_TRUE = frozenset({"true", "1", "yes", "on", "t", "y"})
FLAG_FALSE = frozenset({"false", "0", "no", "off", "f", "n"})


def parse_flag(raw, name: str, default: bool = False) -> bool:
    """Un parametro booleano della query (`costs_breakdown`): stessi valori di FastAPI, ValueError per gli altri."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).lower()          # niente strip: come FastAPI, " true" è un errore
    if text in FLAG_TRUE:
        return True
    if text in FLAG_FALSE:
        return False
    raise ValueError(f"{name} deve essere true o false, ricevuto {str(raw)[:40]!r}")


# ------------------------------------------------- Dati ripetibili (giro 7, voce 24, contratto I17)
# Parametro `dataset` di /api/backtest, /costs, /holdout, /monte-carlo, /signal-study, /grid (e dei lavori
# POST /api/jobs, che usano gli stessi parametri) e delle funzioni del sito senza server
# (`static_api.backtest`, `costs`; `studies.holdout`, `monte_carlo`, `signal_study`, `grid`).
#
# * Valore: l'impronta `assumptions.dataset_sha256` di una risposta (`dataset_sha256`), 64 caratteri
#   esadecimali; spazi ai bordi tolti, maiuscole portate in minuscolo; vuoto = assente.
# * La risposta NON ha chiavi nuove: con gli stessi dati è identica, byte per byte, a quella senza dataset.
# * Regola (uguale per API e sito; il sito non ha il passo 1):
#   1. sul server, se l'archivio dei dati (`utils/dataset_store.py`) ha quell'impronta per lo stesso
#      simbolo (maiuscolo), intervallo e periodo già risolti, si usano quei dati e la loro `data_source`,
#      senza scaricare nulla;
#   2. altrimenti si caricano i dati come senza dataset (cache, Yahoo; nel sito lo snapshot o il mock):
#      se la loro impronta coincide, si usano;
#   3. altrimenti 404 nell'API (`detail` = DATASET_GONE) e `DatasetUnavailableError` nel sito, con lo
#      stesso testo.
# * Errori 422, stesso testo per API e sito (ValueError nel sito):
#   - formato: DATASET_FORMAT_TEXT (oltre DATASET_MAX_TEXT caratteri si rifiuta senza altre letture);
#   - più simboli (/api/backtest/multi e `studies.multi`, anche `studies.multi_symbols`): DATASET_MULTI_TEXT.
DATASET_RE = re.compile(r"[0-9a-f]{64}")
DATASET_MAX_TEXT = 300                 # caratteri del valore ricevuto: oltre, errore prima di ogni altra lettura
_DATASET_ECHO = 40                     # caratteri del valore ripetuti nel messaggio (come studies._echo)
DATASET_FORMAT_TEXT = ("dataset deve essere un'impronta SHA-256 di 64 caratteri esadecimali (0-9, a-f), "
                       "ricevuto {received}")
DATASET_MULTI_TEXT = "dataset non vale con più simboli: ogni simbolo ha i suoi dati; togli dataset."
DATASET_GONE = ("Dati con impronta {short}… non disponibili per {symbol} {interval} {period}: non sono fra "
                "quelli salvati e i dati di oggi sono diversi (sul server i dati salvati si perdono a ogni "
                "aggiornamento e i meno usati si tolgono oltre il limite; il sito senza server ha solo lo "
                "snapshot di oggi). Rifai il backtest senza dataset per usare i dati di oggi.")


class DatasetUnavailableError(LookupError):
    """
    I dati con l'impronta chiesta non ci sono più (regola I17, passo 3). L'API risponde 404 con il testo
    DATASET_GONE; il sito senza server solleva questa eccezione con lo stesso testo. Non è un ValueError,
    così chi traduce i ValueError in 422 (`main.run_job`) non lo confonde. Lo stato 404 nella pagina del
    sito dipende dalla mappa in `staticGet` di templates/dashboard.html (Lotto C), che riconosce il nome
    della classe; `status_code` è solo un'indicazione per chi la gestisce in Python.
    """

    status_code = 404


def _dataset_echo(text: str) -> str:
    return repr(text if len(text) <= _DATASET_ECHO else text[:_DATASET_ECHO] + "…")


def parse_dataset(raw) -> str | None:
    """
    Valore del parametro `dataset`: impronta in minuscolo, oppure None se manca o è vuoto.
    ValueError (422) con DATASET_FORMAT_TEXT se non sono 64 caratteri esadecimali; oltre
    DATASET_MAX_TEXT caratteri si rifiuta subito, ripetendo solo i primi 40.
    """
    if raw is None:
        return None
    text = str(raw)
    if len(text) > DATASET_MAX_TEXT:
        raise ValueError(DATASET_FORMAT_TEXT.format(received=_dataset_echo(text[:_DATASET_ECHO + 1])))
    text = text.strip()
    if not text:
        return None
    value = text.lower()
    if not DATASET_RE.fullmatch(value):
        raise ValueError(DATASET_FORMAT_TEXT.format(received=_dataset_echo(text)))
    return value


def dataset_gone_text(sha: str, symbol: str, interval: str, period: str) -> str:
    """Testo del 404 (API) e di `DatasetUnavailableError` (sito): uguale nei due casi."""
    return DATASET_GONE.format(short=sha[:12], symbol=symbol, interval=interval, period=period)


def check_dataset(requested: str | None, data: pd.DataFrame, symbol: str, interval: str, period: str) -> None:
    """
    Passo 2 della regola I17: con `requested` (già passato da `parse_dataset`) i dati caricati devono avere
    quell'impronta, altrimenti `DatasetUnavailableError`. Senza `requested` non fa nulla.
    """
    if requested is not None and dataset_sha256(data) != requested:
        raise DatasetUnavailableError(dataset_gone_text(requested, symbol, interval, period))


# ------------------------------------------------ Strategia per nome (giro 10, voce 72, contratto I21)
# Parametro `strategy` di /api/backtest, /api/backtest/costs, degli studi, dei lavori e del sito senza server,
# e catalogo di GET /api/strategies. Stessa funzione per API e sito: stessi testi d'errore.
MA_ONLY_STUDIES = ("holdout", "grid")             # cercano coppie di medie mobili: solo moving_average_crossover
_STUDY_KINDS = ("holdout", "monte-carlo", "signal-study", "grid", "multi")
# Interi come il Query `int` dell'API (pydantic, da testo): segno, cifre ASCII con «_» tra le cifre, al più una
# parte decimale di soli zeri (come static_api._INT_TEXT).
_STRATEGY_INT_RE = re.compile(r"[+-]?[0-9](?:_?[0-9])*(?:\.0+)?")
_STRATEGY_MAX_TEXT = 300                           # caratteri: oltre, errore prima di int() e float()


def _strategy_echo(raw):
    """Valore ricevuto nei messaggi: un testo oltre 40 caratteri si tronca con «…»."""
    return raw[:40] + "…" if isinstance(raw, str) and len(raw) > 40 else raw


def _strategy_field(spec, raw):
    """Un campo specifico dalla richiesta (testo o numero), convertito e controllato con il suo ParamSpec."""
    from strategy.quant_model import STRATEGY_INT_TEXT, STRATEGY_NUMBER_TEXT

    text = str(raw).strip()
    if spec.kind == "int":
        if len(text) > _STRATEGY_MAX_TEXT or not _STRATEGY_INT_RE.fullmatch(text):
            raise ValueError(STRATEGY_INT_TEXT.format(field=spec.name, raw=_strategy_echo(raw)))
        value = int(text.split(".")[0])
    else:
        try:
            if len(text) > _STRATEGY_MAX_TEXT or not text.isascii():
                raise ValueError(text)
            value = float(text)
        except ValueError as exc:
            raise ValueError(STRATEGY_NUMBER_TEXT.format(field=spec.name)) from exc
    return spec.check(value)


def parse_strategy_query(raw, common: dict, mapped=None, defaults=None):
    """
    Parametri della strategia scelta dalla richiesta (contratto I21); restituisce la dataclass dei parametri.

    1. `raw["strategy"]`: None o assente = DEFAULT_STRATEGY; nessuna pulizia del testo; sconosciuta →
       ValueError STRATEGY_CHOICE_TEXT.
    2. Campi «della strategia» = chiavi di `raw` tra `all_strategy_fields()` (None = assenti), più quelle di
       `mapped` già convertite dal chiamante (finestre SMA: Query di pydantic nell'API, `_int` nel sito; None =
       assenti). `mapped` vince su `raw`.
    3. I campi della strategia scelta si convertono con i suoi `param_specs` (testi «deve essere un intero»,
       «deve essere un numero», «deve essere tra …»); mancanti = `defaults[nome][campo]` o predefiniti della
       dataclass.
    4. Un campo di un'altra strategia arriva a `make_strategy`, che lo rifiuta con STRATEGY_FIELDS_TEXT (anche
       `rsi_window` senza `strategy`: niente backtest delle medie mobili che ignora in silenzio un parametro).
    5. `make_strategy(nome, {**common, **campi})`: i vincoli di `__post_init__` passano così come sono.
    """
    from strategy.quant_model import DEFAULT_STRATEGY, all_strategy_fields, make_strategy, strategy_class

    name = raw.get("strategy")
    name = DEFAULT_STRATEGY if name is None else name
    cls = strategy_class(name)
    mapped = {k: v for k, v in dict(mapped or {}).items() if v is not None}
    given = {k: v for k, v in raw.items() if k in all_strategy_fields() and v is not None}
    given.update(mapped)
    own = dict((defaults or {}).get(name) or {})
    values = {}
    for spec in cls.param_specs:
        if spec.name in mapped:
            values[spec.name] = mapped[spec.name]
        elif spec.name in given:
            values[spec.name] = _strategy_field(spec, given[spec.name])
        elif spec.name in own:
            values[spec.name] = own[spec.name]
    foreign = {k: v for k, v in given.items() if k not in values}
    return make_strategy(name, {**common, **values, **foreign}).params


def strategies_response(defaults=None) -> dict:
    """
    JSON di GET /api/strategies (contratto I21), uguale nel sito (`static_api.strategies`): strategia
    predefinita e, per ogni strategia registrata, nome, etichetta, descrizione, studi che la accettano e
    parametri specifici con tipo, limiti e predefinito (`defaults[nome]` se c'è, altrimenti la dataclass).
    """
    import dataclasses

    from strategy.quant_model import DEFAULT_STRATEGY, StrategyParams, strategy_class, strategy_names

    out = []
    for name in strategy_names():
        cls = strategy_class(name)
        base = {f.name: f.default for f in dataclasses.fields(cls.params_class)}
        own = dict((defaults or {}).get(name) or {})
        cast = {"int": int, "float": float}
        params = [{"name": s.name, "label": s.label, "type": s.kind, "min": cast[s.kind](s.lo),
                   "max": cast[s.kind](s.hi), "min_open": bool(s.lo_open), "max_open": bool(s.hi_open),
                   "default": cast[s.kind](own.get(s.name, base[s.name]))}
                  for s in cls.param_specs]
        studies = [k for k in _STUDY_KINDS if cls.params_class is StrategyParams or k not in MA_ONLY_STUDIES]
        out.append({"name": name, "label": cls.label, "description": cls.description, "studies": studies,
                    "params": params})
    return {"default": DEFAULT_STRATEGY, "strategies": out}
