"""
web/studies.py
==============
Studi fuori campione per l'API e per il sito senza server: validazione
training/test (punto 16 del Piano), Monte Carlo sui trade chiusi (punto 17) e
studio del segnale (punto 34).

Lo stesso codice serve `main.py` (GET /api/backtest/holdout, /monte-carlo e
/signal-study) e la dashboard su GitHub Pages, che lo esegue con Pyodide come
`web/static_api.py`: per questo il modulo è puro (solo numpy, pandas e
`strategy/`), senza import di rete, FastAPI o `config` a livello di modulo.

* `check_query`: controlla i nomi e le ripetizioni dei parametri (un parametro
  ripetuto con valori diversi è un errore; uno sconosciuto che somiglia a un
  parametro del backtest o a un'opzione di uno studio è un errore con il
  suggerimento; gli altri sconosciuti si ignorano, come in /api/backtest) e
  restituisce un valore per chiave.
* `parse_holdout_options`, `parse_mc_options`, `parse_signal_options`: leggono
  le opzioni dello studio da quel dizionario (la query della richiesta o i
  parametri del browser) e sollevano `ValueError` con lo stesso messaggio nei
  due casi (l'API lo restituisce come 422). Nei messaggi il valore ricevuto è
  troncato a 40 caratteri; un valore oltre 300 caratteri è rifiutato prima di
  convertirlo.
* `run_holdout`, `run_monte_carlo`, `run_signal_study`: lo studio su dati già
  caricati; restituiscono un dizionario JSON di soli tipi Python (niente
  np.int64 o np.float64, valori non finiti come None).
* `holdout`, `monte_carlo`, `signal_study`: come gli endpoint, per il sito
  statico (parametri del backtest con `static_api.parse_params`, dati con
  `static_api.load_data`).

Limiti (contratto I4 del giro 4; endpoint pubblici su una VM da 1 GB):
al massimo 40 candidati, n ≤ 2000 scenari (bande solo se n · (trade + 1) ≤
2 000 000, vedi `research.monte_carlo`), al massimo 5 orizzonti ≤ 250 barre e,
nella risposta dello studio del segnale, gli ultimi 500 eventi (`events_total`
li conta tutti, `events_truncated` dice se sono stati tagliati; le statistiche
usano sempre tutti gli eventi).
Tutti gli studi usano il motore vettorizzato (`MovingAverageCrossover`).
"""

from __future__ import annotations

import difflib
import math
import re

import numpy as np
import pandas as pd

from strategy import research
from strategy.quant_model import MovingAverageCrossover, StrategyParams

# ------------------------------------------------------------- Limiti e predefiniti
TRAIN_FRAC_DEFAULT, TRAIN_FRAC_MIN, TRAIN_FRAC_MAX = 0.7, 0.5, 0.9
OBJECTIVES = ("jesse", "sharpe", "total_return")
DEGRADE_THRESHOLD_DEFAULT = 0.5
SHORT_WINDOWS_DEFAULT = (5, 10, 20, 30, 50)
LONG_WINDOWS_DEFAULT = (50, 100, 150, 200)
SHORT_WINDOW_RANGE = (1, 400)         # come i Query di /api/backtest
LONG_WINDOW_RANGE = (2, 500)
MAX_CANDIDATES = 40
HOLDOUT_NOTE = ("un solo taglio training/test: rilanciarlo dopo aver visto il test equivale a scegliere "
                "sul test; per una verifica onesta usa walk_forward con il periodo finale riservato")

MC_N_DEFAULT, MC_N_MAX = 1000, 2000
MC_SEED_DEFAULT = 12345
MC_METHODS = ("shuffle", "bootstrap")
MC_BANDS_DEFAULT = True

HORIZONS_DEFAULT = (1, 5, 20)
MAX_HORIZONS = 5
MAX_HORIZON = 250
ENTRIES = ("close", "next_open")
MAX_EVENTS = 500                      # eventi del segnale nella risposta: gli ultimi

# Parametri di BacktestRequest (main.py; un test controlla che coincidano) e opzioni degli studi.
BACKTEST_PARAMS = ("symbol", "short_window", "long_window", "period", "interval", "initial_capital", "fee_bps",
                   "execution", "slippage_bps", "stop_loss_pct", "take_profit_pct", "trailing_pct",
                   "position_size_pct")
STUDY_OPTIONS = ("train_frac", "objective", "degrade_threshold", "short_windows", "long_windows",
                 "n", "seed", "method", "bands", "horizons", "entry")
_KNOWN = BACKTEST_PARAMS + STUDY_OPTIONS
MAX_TEXT = 300                        # caratteri di un valore: oltre, errore prima di int() e float()
_ECHO = 40                            # caratteri del valore ricevuto ripetuti nei messaggi

_INT = re.compile(r"[+-]?[0-9]+")
_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}


# ------------------------------------------------------------------ Lettura opzioni
def _echo(text: str) -> str:
    """Valore ricevuto per i messaggi: tra apici, troncato a 40 caratteri con «…»."""
    return repr(text if len(text) <= _ECHO else text[:_ECHO] + "…")


def check_query(raw: dict) -> dict:
    """
    Nomi e ripetizioni dei parametri, uguale per API e sito statico; restituisce un valore per chiave.

    `raw` ha un valore per chiave o, per un parametro ripetuto, la lista dei valori (l'API la
    costruisce con `query_items`). Ripetuto con valori diversi → errore; con valori uguali vale
    quel valore. Un nome sconosciuto che somiglia a un parametro del backtest o a un'opzione di
    uno studio (maiuscole, trattini, singolare/plurale, una lettera in più o in meno) → errore con
    il suggerimento. Gli altri nomi sconosciuti si ignorano, come in /api/backtest (anti-cache
    della dashboard), e così le opzioni di un altro studio.
    """
    flat = {}
    for key, value in raw.items():
        values = list(value) if isinstance(value, (list, tuple)) else [value]
        texts = [None if v is None else str(v) for v in values]
        if len(set(texts)) > 1:
            shown = ", ".join("None" if t is None else _echo(t) for t in dict.fromkeys(texts))
            raise ValueError(f"Parametro {_echo(str(key))} ripetuto con valori diversi ({shown}): indicane uno solo.")
        flat[key] = values[-1] if values else None
    for key in flat:
        if key in _KNOWN:
            continue
        name = str(key).strip().lower().replace("-", "_")
        hint = name if name in _KNOWN else next(iter(difflib.get_close_matches(name, _KNOWN, n=1, cutoff=0.8)), None)
        if hint is not None:
            raise ValueError(f"Parametro sconosciuto {_echo(str(key))}: forse {hint!r}?")
    return flat


def query_items(items) -> dict:
    """Coppie (nome, valore) della query (`request.query_params.multi_items()`) → dizionario per `check_query`."""
    out: dict = {}
    for key, value in items:
        out.setdefault(key, []).append(value)
    return {k: v[0] if len(v) == 1 else v for k, v in out.items()}


def _text(raw: dict, name: str) -> str | None:
    """Valore dell'opzione come testo senza spazi ai bordi; None se manca. Oltre 300 caratteri: errore."""
    value = raw.get(name)
    if value is None:
        return None
    text = str(value).strip()
    if len(text) > MAX_TEXT:
        raise ValueError(f"{name}: valore troppo lungo ({len(text)} caratteri, al massimo {MAX_TEXT})")
    return text


def _float(raw: dict, name: str, default: float, lo: float, hi: float) -> float:
    text = _text(raw, name)
    if text is None:
        return default
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and lo <= value <= hi):
        raise ValueError(f"{name} deve essere un numero tra {lo:g} e {hi:g}, ricevuto {_echo(text)}")
    return value


def _int(raw: dict, name: str, default: int, lo: int, hi: int) -> int:
    text = _text(raw, name)
    if text is None:
        return default
    if not _INT.fullmatch(text) or not lo <= int(text) <= hi:
        raise ValueError(f"{name} deve essere un intero tra {lo} e {hi}, ricevuto {_echo(text)}")
    return int(text)


def _choice(raw: dict, name: str, default: str | None, choices: tuple[str, ...]) -> str | None:
    text = _text(raw, name)
    if text is None:
        return default
    if text not in choices:
        raise ValueError(f"{name} deve essere uno di {', '.join(choices)}, ricevuto {_echo(text)}")
    return text


def _bool(raw: dict, name: str, default: bool) -> bool:
    if isinstance(raw.get(name), bool):
        return raw[name]
    text = _text(raw, name)
    if text is None:
        return default
    if text.lower() in _TRUE:
        return True
    if text.lower() in _FALSE:
        return False
    raise ValueError(f"{name} deve essere true o false, ricevuto {_echo(text)}")


def _int_list(raw: dict, name: str, default: tuple[int, ...], lo: int, hi: int, max_len: int) -> tuple[int, ...]:
    """Interi separati da virgole, ognuno in [lo, hi], senza ripetizioni, al massimo `max_len`."""
    text = _text(raw, name)
    if text is None:
        return default
    parts = [p.strip() for p in text.split(",")]
    if not text or any(not _INT.fullmatch(p) for p in parts):
        raise ValueError(f"{name}: interi separati da virgole, ricevuto {_echo(text)}")
    values = tuple(int(p) for p in parts)
    if len(values) > max_len:
        raise ValueError(f"{name}: al massimo {max_len} valori, ricevuti {len(values)}")
    if any(not lo <= v <= hi for v in values):
        raise ValueError(f"{name}: ogni valore deve essere tra {lo} e {hi}, ricevuto {_echo(text)}")
    if len(set(values)) != len(values):
        raise ValueError(f"{name} non deve avere ripetizioni, ricevuto {_echo(text)}")
    return values


def parse_holdout_options(raw: dict) -> dict:
    """
    Opzioni di /api/backtest/holdout: `train_frac` (0,5–0,9, predefinito 0,7),
    `objective` (jesse, sharpe o total_return; predefinito jesse), `degrade_threshold`
    (0–1, predefinito 0,5), `short_windows` e `long_windows` (interi separati da
    virgole; predefiniti 5,10,20,30,50 e 50,100,150,200). I candidati sono le coppie
    con corta < lunga, nell'ordine delle liste (a parità di punteggio vince la prima):
    almeno 1, al massimo 40.
    """
    shorts = _int_list(raw, "short_windows", SHORT_WINDOWS_DEFAULT, *SHORT_WINDOW_RANGE, MAX_CANDIDATES)
    longs = _int_list(raw, "long_windows", LONG_WINDOWS_DEFAULT, *LONG_WINDOW_RANGE, MAX_CANDIDATES)
    candidates = [{"short_window": s, "long_window": lw} for s in shorts for lw in longs if s < lw]
    if not candidates:
        raise ValueError("Nessun candidato: serve almeno una coppia con finestra corta < lunga "
                         "(short_windows e long_windows).")
    if len(candidates) > MAX_CANDIDATES:
        raise ValueError(f"Troppi candidati: {len(candidates)} coppie con corta < lunga, al massimo "
                         f"{MAX_CANDIDATES}; riduci short_windows o long_windows.")
    return {
        "train_frac": _float(raw, "train_frac", TRAIN_FRAC_DEFAULT, TRAIN_FRAC_MIN, TRAIN_FRAC_MAX),
        "objective": _choice(raw, "objective", "jesse", OBJECTIVES),
        "degrade_threshold": _float(raw, "degrade_threshold", DEGRADE_THRESHOLD_DEFAULT, 0.0, 1.0),
        "candidates": candidates,
    }


def parse_mc_options(raw: dict) -> dict:
    """
    Opzioni di /api/backtest/monte-carlo: `n` (1–2000, predefinito 1000), `seed`
    (0 – 2**32 − 1, predefinito 12345), `method` (shuffle o bootstrap, predefinito
    shuffle), `bands` (true/false, anche 1/0, yes/no, on/off; predefinito true).
    """
    return {
        "n": _int(raw, "n", MC_N_DEFAULT, 1, MC_N_MAX),
        "seed": _int(raw, "seed", MC_SEED_DEFAULT, 0, 2**32 - 1),
        "method": _choice(raw, "method", "shuffle", MC_METHODS),
        "bands": _bool(raw, "bands", MC_BANDS_DEFAULT),
    }


def parse_signal_options(raw: dict) -> dict:
    """
    Opzioni di /api/backtest/signal-study: `horizons` (interi separati da virgole,
    al massimo 5, ognuno tra 1 e 250, senza ripetizioni; predefinito 1,5,20) ed
    `entry` (close o next_open). Senza `entry` vale None: lo studio usa la regola
    d'esecuzione del backtest (`execution`).
    """
    return {
        "horizons": _int_list(raw, "horizons", HORIZONS_DEFAULT, 1, MAX_HORIZON, MAX_HORIZONS),
        "entry": _choice(raw, "entry", None, ENTRIES),
    }


# --------------------------------------------------------------------- JSON pulito
def plain(obj):
    """
    Copia JSON con soli tipi di Python: np.int64 → int, np.float64 → float,
    np.bool_ → bool, tuple → list, Timestamp → testo ISO; float non finiti → None
    (il JSON non li ammette). Un tipo sconosciuto è un errore, non un valore muto.
    """
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        value = float(obj)
        return value if math.isfinite(value) else None
    if isinstance(obj, dict):
        return {str(k): plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [plain(v) for v in obj]
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    raise TypeError(f"Valore non serializzabile nello studio: {type(obj).__name__}")


# ------------------------------------------------------------------------ Studi
def run_holdout(params: StrategyParams, data: pd.DataFrame, bars_per_year: int | None, options: dict) -> dict:
    """`research.holdout_validation` con i candidati delle opzioni, più `candidates_count` e la nota."""
    out = research.holdout_validation(
        MovingAverageCrossover, data, options["candidates"], train_frac=options["train_frac"],
        objective=options["objective"], base_params=params, degrade_threshold=options["degrade_threshold"],
        bars_per_year=bars_per_year,
    )
    out["candidates_count"] = len(options["candidates"])
    out["note"] = HOLDOUT_NOTE
    return plain(out)


def run_monte_carlo(params: StrategyParams, data: pd.DataFrame, bars_per_year: int | None, options: dict) -> dict:
    """Backtest con `params`, poi `research.monte_carlo` sui suoi trade chiusi (exposure = quota investita)."""
    result = MovingAverageCrossover(params).backtest(data, bars_per_year=bars_per_year)
    out = research.monte_carlo(result.round_trips, n=options["n"], seed=options["seed"], method=options["method"],
                               exposure=params.position_size_pct / 100, bands=options["bands"])
    return plain(out)


def run_signal_study(params: StrategyParams, data: pd.DataFrame, bars_per_year: int | None, options: dict) -> dict:
    """
    `research.signal_study`; senza `entry` l'ingresso segue `params.execution` (close o next_open).
    La lista `events` si limita agli ultimi `MAX_EVENTS` (500): `events_total` li conta tutti,
    `events_truncated` dice se è tagliata. Le statistiche per orizzonte usano sempre tutti gli eventi.
    """
    entry = options["entry"] or params.execution
    out = research.signal_study(MovingAverageCrossover(params), data, horizons=options["horizons"], entry=entry)
    total = len(out["events"])
    out["events"] = out["events"][max(total - MAX_EVENTS, 0):]   # gli ultimi MAX_EVENTS, in ordine di data
    out["events_total"] = total
    out["events_truncated"] = total > MAX_EVENTS
    return plain(out)


# ------------------------------------------------------------ Sito senza server
def _static(params: dict, csv_text: str | None, parse, study) -> dict:
    """Come gli endpoint: parametri del backtest, poi opzioni dello studio, poi dati (stesso ordine degli errori)."""
    from utils.data_fetcher import backtest_bars_per_year, check_bar_count
    from web.static_api import load_data, parse_params

    # Come FastAPI per i parametri del backtest: di un parametro ripetuto vale l'ultimo valore.
    last = {k: (v[-1] if v else None) if isinstance(v, (list, tuple)) else v for k, v in params.items()}
    symbol, period, interval, strat = parse_params(last)
    options = parse(check_query(params))
    data, source = load_data(symbol, period, csv_text, interval)
    check_bar_count(len(data), period, interval)
    bpy = backtest_bars_per_year(symbol, interval, source)
    out = study(strat, data, bpy, options)
    out.update({"symbol": symbol.upper(), "interval": interval, "period": period, "data_source": source})
    return out


def holdout(params: dict, csv_text: str | None) -> dict:
    """Come GET /api/backtest/holdout."""
    return _static(params, csv_text, parse_holdout_options, run_holdout)


def monte_carlo(params: dict, csv_text: str | None) -> dict:
    """Come GET /api/backtest/monte-carlo."""
    return _static(params, csv_text, parse_mc_options, run_monte_carlo)


def signal_study(params: dict, csv_text: str | None) -> dict:
    """Come GET /api/backtest/signal-study."""
    return _static(params, csv_text, parse_signal_options, run_signal_study)
