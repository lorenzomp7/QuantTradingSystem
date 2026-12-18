"""
web/studies.py
==============
Studi fuori campione per l'API e per il sito senza server: validazione
training/test (punto 16 del Piano), Monte Carlo sui trade chiusi (punto 17) e
studio del segnale (punto 34); dal giro 5 anche la griglia SMA in campione
(voce 15, contratto I10) e lo stesso backtest su più simboli (voce 18, contratto I11);
dal giro 6 la ricerca genetica nella validazione training/test (voce 16, contratto I15).

Lo stesso codice serve `main.py` (GET /api/backtest/holdout, /monte-carlo,
/signal-study, /grid e /multi) e la dashboard su GitHub Pages, che lo esegue con Pyodide come
`web/static_api.py`: per questo il modulo è puro (solo numpy, pandas e
`strategy/`), senza import di rete, FastAPI o `config` a livello di modulo.

* `check_query`: controlla i nomi e le ripetizioni dei parametri (un parametro
  ripetuto con valori diversi è un errore; uno sconosciuto che somiglia a un
  parametro del backtest o a un'opzione di uno studio è un errore con il
  suggerimento; gli altri sconosciuti si ignorano, come in /api/backtest) e
  restituisce un valore per chiave.
* `parse_holdout_options`, `parse_mc_options`, `parse_signal_options`,
  `parse_grid_options`, `parse_multi_options`: leggono
  le opzioni dello studio da quel dizionario (la query della richiesta o i
  parametri del browser) e sollevano `ValueError` con lo stesso messaggio nei
  due casi (l'API lo restituisce come 422). Nei messaggi il valore ricevuto è
  troncato a 40 caratteri; un valore oltre 300 caratteri è rifiutato prima di
  convertirlo.
* `run_holdout`, `run_monte_carlo`, `run_signal_study`, `run_grid`: lo studio su
  dati già caricati; `run_multi` riceve invece una funzione che carica i dati di un
  simbolo; restituiscono un dizionario JSON di soli tipi Python (niente
  np.int64 o np.float64, valori non finiti come None).
* `holdout`, `monte_carlo`, `signal_study`, `grid`: come gli endpoint, per il sito
  statico (parametri del backtest con `static_api.parse_params`, dati con
  `static_api.load_data`); `multi(params, csv_texts)` con un testo di snapshot per
  simbolo ({simbolo: csv o None}) e `multi_symbols(params)` per sapere quali caricare.

Contratto I10, `grid` e GET /api/backtest/grid (opzioni `short_windows`, `long_windows`,
`metric` = sharpe | total_return | cagr | max_drawdown; celle = coppie corta < lunga, 1–400):
    {"metric", "metric_key", "short_windows": [int], "long_windows": [int],
     "cells_count", "evaluated_count",
     "cells": [{"short_window", "long_window", "total_return_pct", "cagr_pct", "sharpe_ratio",
                "max_drawdown_pct", "num_trades", "value"}],     # ordine delle liste; null se lunga > barre − 29
     "best": cella | null, "start", "end", "bars", "bars_per_year",
     "buy_and_hold": {"total_return_pct", "cagr_pct", "annual_volatility_pct", "sharpe_ratio",
                      "max_drawdown_pct"},                       # stesso periodo e capitale delle celle
     "params": {"initial_capital", "fee_bps", "slippage_bps", "execution", "position_size_pct",
                "stop_loss_pct", "take_profit_pct", "trailing_pct"},
     "note": 'scelta in campione: verificala in "Training e test"',
     "symbol", "interval", "period", "data_source"}
Tutte le celle partono dallo stesso inizio (riscaldamento della lunga più grande): la cella
coincide con /api/backtest delle stesse finestre quando la sua lunga è la più grande della griglia,
altrimenti con il backtest dallo stesso `start`.

Contratto I11, `multi` e GET /api/backtest/multi (opzione `symbols`, da 1 a 6, obbligatoria):
    {"symbols": [str], "failed_count", "mock_count", "params", "note", "interval", "period",
     "rows": [{"symbol", "data_source", "data_warning", "error": null | str, "start", "end", "bars", "bars_per_year",
               "final_equity", "total_return_pct", "cagr_pct", "annual_volatility_pct", "sharpe_ratio",
               "sortino_ratio", "max_drawdown_pct", "num_trades", "round_trips", "win_rate_pct",
               "exposure_pct", "buy_and_hold_return_pct", "buy_and_hold": {come in I10},
               "excess_return_pct"}],       # riga con errore: stesse chiavi, null tranne symbol ed error
     "average": {"symbol": "media", "count", "mock_excluded", "total_return_pct", "cagr_pct", "sharpe_ratio",
                 "max_drawdown_pct", "num_trades", "win_rate_pct", "exposure_pct",
                 "buy_and_hold_return_pct", "buy_and_hold": {…}, "excess_return_pct"} | null}
Ogni riga riuscita ha le metriche di /api/backtest per quel simbolo (`metrics` e
`benchmark_metrics`); un simbolo che fallisce non ferma gli altri. `data_warning` = dati simulati
(mock): quelle righe restano fuori dalla media se almeno un simbolo ha dati veri (nel sito statico
un simbolo senza snapshot usa il mock e vale la stessa regola).

Contratto I24 (voce 103), `gap_study` e GET /api/backtest/gap-study (opzione `symbols`, da 1 a 6, facoltativa: senza,
vale il `symbol` del backtest; soglie fisse 2, 4 e 6 %, nessuna opzione; solo candele giornaliere, `interval=1d`,
altrimenti 422 GAP_DAILY_TEXT: il backtest predefinito è a 5m, quindi lo studio risponde 422 finché non si
sceglie `interval=1d`):
    {"symbols": [str], "thresholds": [2, 4, 6], "fee_bps", "slippage_bps", "failed_count", "mock_count",
     "interval", "period", "note",
     "rows": [{"symbol", "data_source", "data_warning", "error": null | str,
               "days", "start", "end", "baseline": {"days", "positive_pct", "mean_pct", "median_pct"},
               "rows": [{"threshold", "direction": "down" | "up", "events", "positive_pct", "mean_pct",
                         "median_pct", "worst_pct", "mean_ci95_pct": [basso, alto] | null,
                         "excess_mean_pct", "sample_warning"}],
               "events": [{"date", "gap_pct", "outcome_pct"}]}],   # riga con errore: null tranne symbol ed error
     "pooled": {"count", "mock_excluded", "thresholds", "fee_bps", "slippage_bps", "days", "baseline", "rows", "note"}
                | null}
Costi e slippage sono quelli del backtest (`fee_bps`, `slippage_bps`); l'esito è apertura → chiusura dello stesso
giorno con i costi di un ingresso e di un'uscita (`research.gap_study`). `pooled` mette insieme gli eventi e la
baseline delle righe riuscite con dati veri (solo se sono tutte simulate le usa tutte; `mock_excluded` dice quante ne
ha lasciate fuori); null se nessuna riga è riuscita. Un simbolo che fallisce non ferma gli altri. `dataset` con
questo studio è un 422 come per `multi`. Il bot non cambia.

Contratto I15, `holdout` e GET /api/backtest/holdout con `method` (grid predefinito | genetic) e
`seed` (0–4294967295, predefinito 12345, letto solo con genetic; con grid si ignora):
    risposta di oggi più "method": "grid" | "genetic" e "genetic": null | {
        "seed", "population": 16, "generations": 10, "elite": 2, "tournament": 3, "mutation_rate": 0.2,
        "space": {"short_window": [min, max], "long_window": [min, max]},
        "history": [miglior punteggio dopo ogni generazione | null], "evaluations", "valid", "shown"}
`space` viene da short_windows e long_windows, ristretto ai valori che possono stare in una coppia
valida: corte da min(short_windows) a min(max(short_windows), max(long_windows) − 1), lunghe da
max(min(long_windows), min(short_windows) + 1) a max(long_windows). `history` ha una voce per
generazione: null finché la ricerca non ha trovato nessuna combinazione valida (raro, solo all'inizio),
poi il miglior punteggio, che non scende.
Con genetic la scelta la fa `optimization.genetic_search` solo sul training (al massimo 16 × 11 = 176
valutazioni, nessun limite di 40 candidati); a parità di punteggio vince la prima combinazione valutata.
`candidates` sono le prime 20 righe, la scelta in testa (`chosen_index` = 0) e poi le altre valide dal
punteggio più alto (a parità nell'ordine di valutazione); `candidates_count` = `genetic.valid`.
Errori 422, stesso testo per API e sito statico: «method deve essere uno di grid, genetic, ricevuto …»,
«seed deve essere un intero tra 0 e 4294967295, ricevuto …», «Nessuna combinazione: con method=genetic
serve corta minima < lunga massima (short_windows e long_windows).», «Nessuna combinazione valida
trovata dalla ricerca genetica: allarga gli intervalli di short_windows e long_windows (serve corta <
lunga) o cambia seed.». Una risposta senza `method` (server di prima del giro 6) è una griglia.

Contratto I17 (giro 7, voce 24), parametro `dataset` di holdout, monte_carlo, signal_study e grid (e degli
endpoint): l'impronta `assumptions.dataset_sha256` di un backtest fissa i dati (regola e testi in `web/report.py`,
blocco «Dati ripetibili»). La risposta non cambia forma: con gli stessi dati è identica a quella senza dataset.
Formato sbagliato → 422 «dataset deve essere un'impronta SHA-256 …»; dati non più disponibili → 404 nell'API
e `DatasetUnavailableError` qui, stesso testo. Con più simboli (`multi`, `multi_symbols`) un dataset valido
è un 422 «dataset non vale con più simboli: …».

Limiti (contratto I4 del giro 4; endpoint pubblici su una VM da 1 GB):
al massimo 40 candidati (con la ricerca genetica 176 valutazioni), n ≤ 2000 scenari (bande solo se n · (trade + 1) ≤
2 000 000, vedi `research.monte_carlo`), al massimo 5 orizzonti ≤ 250 barre e,
nella risposta dello studio del segnale, gli ultimi 500 eventi (`events_total`
li conta tutti, `events_truncated` dice se sono stati tagliati; le statistiche
usano sempre tutti gli eventi).
Griglia: al massimo 400 celle, calcolate a blocchi di al massimo 1 000 000 di elementi
(coppie × barre); con quota < 100% o con stop, take profit o trailing ogni cella è un backtest a
sé, quindi al massimo 40 celle e 800 000 celle × barre. Più simboli: al massimo 6.
Tutti gli studi usano il motore vettorizzato.

Contratto I21 (giro 10, voce 72), parametro `strategy`: Monte Carlo, studio del segnale e più simboli usano la
strategia scelta (`strategy_from_params`); training/test e griglia cercano coppie di medie mobili e valgono solo
per `moving_average_crossover` (`check_study_strategy`, 422 «… vale solo per strategy=moving_average_crossover …»,
prima delle opzioni dello studio). Le risposte non hanno chiavi nuove.
"""

from __future__ import annotations

import difflib
import math
import re

import numpy as np
import pandas as pd

from strategy import research
from strategy.quant_model import MovingAverageCrossover, StrategyParams, all_strategy_fields, strategy_from_params

# ------------------------------------------------------------- Limiti e predefiniti
TRAIN_FRAC_DEFAULT, TRAIN_FRAC_MIN, TRAIN_FRAC_MAX = 0.7, 0.5, 0.9
OBJECTIVES = ("jesse", "sharpe", "total_return")
DEGRADE_THRESHOLD_DEFAULT = 0.5
SHORT_WINDOWS_DEFAULT = (5, 10, 20, 30, 50)
LONG_WINDOWS_DEFAULT = (50, 100, 150, 200)
SHORT_WINDOW_RANGE = (1, 400)         # come i Query di /api/backtest
LONG_WINDOW_RANGE = (2, 500)
MAX_CANDIDATES = 40
# Ricerca genetica nell'holdout (giro 6, voce 16, contratto I15): popolazione e generazioni fisse, non
# esposte (al massimo 16 × 11 = 176 valutazioni sul training); seme come il Monte Carlo.
METHODS = ("grid", "genetic")
HOLDOUT_SEED_DEFAULT = 12345
GENETIC_POPULATION = 16
GENETIC_GENERATIONS = 10
GENETIC_SHOWN = 20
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
                   "position_size_pct", "dataset", "strategy")
STUDY_OPTIONS = ("train_frac", "objective", "degrade_threshold", "short_windows", "long_windows",
                 "n", "seed", "method", "bands", "horizons", "entry", "metric", "symbols")
# Anche i campi delle strategie (contratto I21): `rsi_windw` → «forse 'rsi_window'?».
_KNOWN = BACKTEST_PARAMS + STUDY_OPTIONS + tuple(sorted(all_strategy_fields()))
# Studi che cercano coppie di medie mobili (= web.report.MA_ONLY_STUDIES) e il loro nome nei messaggi.
STUDY_MA_ONLY_TEXT = ("{label} vale solo per strategy=moving_average_crossover (prova coppie di medie mobili), "
                      "ricevuto strategy={strategy}: con questa strategia usa il backtest, il Monte Carlo, lo studio "
                      "del segnale o più simboli")
_MA_ONLY_LABELS = {"holdout": "Lo studio training/test", "grid": "La griglia"}
# Parametri del solo backtest (GET /api/backtest e POST /api/jobs kind=backtest): gli studi li ignorano, come
# prima. Esclusi dal suggerimento perché `atr_window` somiglia a `rsi_window`, un campo della strategia; anche
# scritti con maiuscole, spazi o trattini (`ATR_WINDOW`, `atr-window`), come li normalizza `check_query`.
_BACKTEST_ONLY = ("engine", "trade_quantity", "costs_breakdown", "sizer", "risk_pct", "atr_mult", "atr_window")
MAX_TEXT = 300                        # caratteri di un valore: oltre, errore prima di int() e float()
_ECHO = 40                            # caratteri del valore ricevuto ripetuti nei messaggi

# Griglia (voce 15, contratto I10) e più simboli (voce 18, contratto I11), giro 5.
GRID_MAX_CELLS = 400
GRID_MAX_MATRIX = 1_000_000           # coppie × barre per blocco di `sma_grid_in_blocks` (≈ 8 MB a matrice)
# Ramo lento (quota < 100% o uscite attive): `sma_grid_vectorized` passa a `grid_search`, un backtest
# per cella; il blocco degli studi resterebbe occupato per decine di secondi. Al massimo 40 celle
# (come i candidati dell'holdout) e 800 000 celle × barre (40 celle su 20 000 barre).
GRID_MIN_BARS = 30                    # barre valutate almeno per ogni cella: lunga ≤ barre − 29
GRID_SLOW_MAX_CELLS = MAX_CANDIDATES
GRID_SLOW_MAX_MATRIX = 40 * 20_000
GRID_METRICS = {"sharpe": "sharpe_ratio", "total_return": "total_return_pct", "cagr": "cagr_pct",
                "max_drawdown": "max_drawdown_pct"}
GRID_NOTE = 'scelta in campione: verificala in "Training e test"'
GRID_CELL_METRICS = ("total_return_pct", "cagr_pct", "sharpe_ratio", "max_drawdown_pct", "num_trades")
MULTI_MAX_SYMBOLS = 6
MULTI_ROW_METRICS = ("start", "end", "bars", "bars_per_year", "final_equity", "total_return_pct", "cagr_pct",
                     "annual_volatility_pct", "sharpe_ratio", "sortino_ratio", "max_drawdown_pct", "num_trades",
                     "round_trips", "win_rate_pct", "exposure_pct", "buy_and_hold_return_pct")
# Medie della riga «media»: cifre decimali di ogni chiave (Sharpe a 3 come nelle metriche).
MULTI_AVG_DIGITS = {"total_return_pct": 2, "cagr_pct": 2, "sharpe_ratio": 3, "max_drawdown_pct": 2,
                    "num_trades": 2, "win_rate_pct": 2, "exposure_pct": 2, "buy_and_hold_return_pct": 2}
BH_DIGITS = {"total_return_pct": 2, "cagr_pct": 2, "annual_volatility_pct": 2, "sharpe_ratio": 3,
             "max_drawdown_pct": 2}
GAP_ROW_KEYS = ("days", "start", "end", "baseline", "rows", "events")
MULTI_UNEXPECTED_ERROR = "errore inatteso nel caricamento o nel calcolo di questo simbolo"
MULTI_NOTE = ("media semplice delle righe riuscite: ogni simbolo ha il suo periodo, i suoi dati e il suo "
              "Buy & Hold; la media non è un portafoglio. Le righe con dati simulati (mock) restano fuori "
              "dalla media se almeno un simbolo ha dati veri")

GAP_THRESHOLDS = research.GAP_THRESHOLDS_DEFAULT        # fisse: nessuna opzione in query
GAP_DAILY_TEXT = ("Lo studio dei gap vale solo con candele giornaliere (interval=1d), ricevuto interval={interval}: "
                  "l'ingresso è all'apertura e l'uscita alla chiusura dello stesso giorno")
GAP_NOTE = ("numeri da verificare, non da usare; soglie fisse; apertura → chiusura dello stesso giorno con i costi "
            "del backtest. «pooled» mette insieme i simboli con dati veri (le serie simulate restano fuori se ce n'è "
            "di vere)")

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
        if name in _BACKTEST_ONLY:          # anche ATR_WINDOW o atr-window: ignorati come prima (1cd0334)
            continue
        hint = name if name in _KNOWN else next(iter(difflib.get_close_matches(name, _KNOWN, n=1, cutoff=0.8)), None)
        if hint is not None:
            raise ValueError(f"Parametro sconosciuto {_echo(str(key))}: forse {hint!r}?")
    return flat


def check_study_strategy(study: str, params) -> None:
    """
    Training/test (`holdout`) e griglia (`grid`) provano coppie di medie mobili: con parametri di un'altra
    strategia ValueError STUDY_MA_ONLY_TEXT (422 nell'API, prima delle opzioni dello studio). Gli altri studi
    accettano ogni strategia.
    """
    label = _MA_ONLY_LABELS.get(study)
    if label is not None and type(params) is not StrategyParams:
        name = strategy_from_params(params).name
        raise ValueError(STUDY_MA_ONLY_TEXT.format(label=label, strategy=name))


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


def _int_list(raw: dict, name: str, default: tuple[int, ...], lo: int, hi: int,
              max_len: int | None) -> tuple[int, ...]:
    """Interi separati da virgole, ognuno in [lo, hi], senza ripetizioni, al massimo `max_len` (None: nessun limite)."""
    text = _text(raw, name)
    if text is None:
        return default
    parts = [p.strip() for p in text.split(",")]
    if not text or any(not _INT.fullmatch(p) for p in parts):
        raise ValueError(f"{name}: interi separati da virgole, ricevuto {_echo(text)}")
    values = tuple(int(p) for p in parts)
    if max_len is not None and len(values) > max_len:
        raise ValueError(f"{name}: al massimo {max_len} valori, ricevuti {len(values)}")
    if any(not lo <= v <= hi for v in values):
        raise ValueError(f"{name}: ogni valore deve essere tra {lo} e {hi}, ricevuto {_echo(text)}")
    if len(set(values)) != len(values):
        raise ValueError(f"{name} non deve avere ripetizioni, ricevuto {_echo(text)}")
    return values


def parse_holdout_options(raw: dict) -> dict:
    """
    Opzioni di /api/backtest/holdout: `method` (grid o genetic, predefinito grid),
    `train_frac` (0,5–0,9, predefinito 0,7), `objective` (jesse, sharpe o total_return;
    predefinito jesse), `degrade_threshold` (0–1, predefinito 0,5), `short_windows` e
    `long_windows` (interi separati da virgole; predefiniti 5,10,20,30,50 e
    50,100,150,200).

    Con grid i candidati sono le coppie con corta < lunga, nell'ordine delle liste (a
    parità di punteggio vince la prima): almeno 1, al massimo 40; `seed` si ignora.
    Con genetic le liste danno gli intervalli della ricerca (dal minimo al massimo di
    ciascuna, ristretti alle coppie che possono essere valide: corte fino a lunga massima
    − 1, lunghe da corta minima + 1; nessun limite sul numero di coppie), serve corta
    minima < lunga massima e `seed` (0 – 2**32 − 1, predefinito 12345) fissa la ricerca.
    """
    method = _choice(raw, "method", "grid", METHODS)
    genetic = method == "genetic"
    limit = None if genetic else MAX_CANDIDATES
    shorts = _int_list(raw, "short_windows", SHORT_WINDOWS_DEFAULT, *SHORT_WINDOW_RANGE, limit)
    longs = _int_list(raw, "long_windows", LONG_WINDOWS_DEFAULT, *LONG_WINDOW_RANGE, limit)
    if genetic:
        if min(shorts) >= max(longs):
            raise ValueError(research.NO_GENETIC_COMBINATION)
        candidates: list[dict] = []
        # Solo valori che possono stare in una coppia valida: corte fino a lunga massima − 1, lunghe da
        # corta minima + 1. Con liste sbilanciate (es. 399,400 e 2,400) lo spazio min–max sarebbe quasi
        # tutto corta >= lunga e la ricerca potrebbe non trovare nessuna coppia valida.
        space = {"short_window": (min(shorts), min(max(shorts), max(longs) - 1)),
                 "long_window": (max(min(longs), min(shorts) + 1), max(longs))}
        extra = {"seed": _int(raw, "seed", HOLDOUT_SEED_DEFAULT, 0, 2**32 - 1), "space": space}
    else:
        candidates = [{"short_window": s, "long_window": lw} for s in shorts for lw in longs if s < lw]
        if not candidates:
            raise ValueError("Nessun candidato: serve almeno una coppia con finestra corta < lunga "
                             "(short_windows e long_windows).")
        if len(candidates) > MAX_CANDIDATES:
            raise ValueError(f"Troppi candidati: {len(candidates)} coppie con corta < lunga, al massimo "
                             f"{MAX_CANDIDATES}; riduci short_windows o long_windows.")
        extra = {}
    return {
        "method": method,
        **extra,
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


def parse_grid_options(raw: dict) -> dict:
    """
    Opzioni di /api/backtest/grid: `short_windows` e `long_windows` (interi separati da virgole;
    predefiniti 5,10,20,30,50 e 50,100,150,200) e `metric` (sharpe, total_return, cagr o
    max_drawdown; predefinito sharpe), il valore della cella e il criterio della migliore. Le
    celle sono le coppie con corta < lunga, nell'ordine delle liste: almeno 1, al massimo 400.
    """
    # Nessun limite sul numero di valori: con 300 caratteri una lista ne ha circa 100, e il limite che
    # conta è quello delle celle (400).
    shorts = _int_list(raw, "short_windows", SHORT_WINDOWS_DEFAULT, *SHORT_WINDOW_RANGE, None)
    longs = _int_list(raw, "long_windows", LONG_WINDOWS_DEFAULT, *LONG_WINDOW_RANGE, None)
    pairs = [(s, lw) for s in shorts for lw in longs if s < lw]
    if not pairs:
        raise ValueError("Nessuna cella: serve almeno una coppia con finestra corta < lunga "
                         "(short_windows e long_windows).")
    if len(pairs) > GRID_MAX_CELLS:
        raise ValueError(f"Troppe celle: {len(pairs)} coppie con corta < lunga, al massimo {GRID_MAX_CELLS}; "
                         f"riduci short_windows o long_windows.")
    return {"short_windows": shorts, "long_windows": longs, "pairs": pairs,
            "metric": _choice(raw, "metric", "sharpe", tuple(GRID_METRICS))}


def parse_multi_options(raw: dict) -> dict:
    """
    Opzioni di /api/backtest/multi: `symbols`, da 1 a 6 simboli separati da virgole (obbligatorio),
    ognuno da 1 a 20 caratteri tra lettere, cifre e ^ = . - (senza «..»; la regola di
    `static_api.snapshot_name`) senza gli spazi ai bordi, senza ripetizioni (maiuscole e minuscole
    sono lo stesso simbolo). I simboli restano come scritti (spazi tolti) per caricare i dati, come
    `symbol` di /api/backtest; nella risposta sono in maiuscolo.
    """
    # `dataset` (contratto I17) fissa i dati di un simbolo solo: prima il formato, come l'API, poi il rifiuto.
    from web.report import DATASET_MULTI_TEXT, parse_dataset

    if parse_dataset(raw.get("dataset")) is not None:
        raise ValueError(DATASET_MULTI_TEXT)
    text = _text(raw, "symbols")
    if not text:
        raise ValueError(f"symbols: indica da 1 a {MULTI_MAX_SYMBOLS} simboli separati da virgole (es. SPY,QQQ)")
    parts = [p.strip() for p in text.split(",")]
    if any(not p for p in parts):
        raise ValueError(f"symbols: simboli separati da virgole, senza voci vuote, ricevuto {_echo(text)}")
    if len(parts) > MULTI_MAX_SYMBOLS:
        raise ValueError(f"symbols: al massimo {MULTI_MAX_SYMBOLS} simboli, ricevuti {len(parts)}")
    # Stessa regola dei nomi degli snapshot del sito statico (import locale: `web` non è un import
    # di modulo di studies), così API e sito accettano gli stessi simboli.
    from web.static_api import snapshot_name

    for part in parts:
        try:
            snapshot_name(part)
        except ValueError:
            raise ValueError(f"symbols: simbolo non valido {_echo(part)}: da 1 a 20 caratteri tra lettere, "
                             f"cifre e ^ = . - (senza ..)") from None
    upper = [p.upper() for p in parts]
    if len(set(upper)) != len(upper):
        raise ValueError(f"symbols non deve avere ripetizioni, ricevuto {_echo(text)}")
    return {"symbols": tuple(parts)}


def check_gap_interval(interval: str) -> None:
    """Lo studio dei gap vale solo con candele giornaliere: altrimenti ValueError GAP_DAILY_TEXT (422 nell'API)."""
    if interval != "1d":
        raise ValueError(GAP_DAILY_TEXT.format(interval=_echo(str(interval))))


def parse_gap_options(raw: dict) -> dict:
    """
    Opzioni di /api/backtest/gap-study: `symbols` come in `parse_multi_options` (da 1 a 6 simboli, stesse regole e
    stessi messaggi) ma facoltativa: senza, o vuota, `symbols` vale None (il chiamante usa il `symbol` del
    backtest). `dataset` non vale (stesso 422 di `multi`). Le soglie sono fisse e non si scelgono.
    """
    text = _text(raw, "symbols")
    if text:
        return parse_multi_options(raw)
    from web.report import DATASET_MULTI_TEXT, parse_dataset

    if parse_dataset(raw.get("dataset")) is not None:
        raise ValueError(DATASET_MULTI_TEXT)
    return {"symbols": None}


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
    """
    `research.holdout_validation` con i candidati delle opzioni (griglia) o con la ricerca genetica
    nello spazio delle opzioni (16 individui × 10 generazioni, prime 20 righe), più
    `candidates_count` (candidati della griglia, combinazioni valide valutate dal genetico) e la nota.
    """
    genetic = options.get("method", "grid") == "genetic"
    search = ({"method": "genetic", "space": options["space"], "seed": options["seed"],
               "population": GENETIC_POPULATION, "generations": GENETIC_GENERATIONS, "shown": GENETIC_SHOWN}
              if genetic else {"method": "grid"})
    out = research.holdout_validation(
        MovingAverageCrossover, data, options["candidates"], train_frac=options["train_frac"],
        objective=options["objective"], base_params=params, degrade_threshold=options["degrade_threshold"],
        bars_per_year=bars_per_year, **search,
    )
    out["candidates_count"] = out["genetic"]["valid"] if genetic else len(options["candidates"])
    out["note"] = HOLDOUT_NOTE
    return plain(out)


def run_monte_carlo(params: StrategyParams, data: pd.DataFrame, bars_per_year: int | None, options: dict) -> dict:
    """Backtest con `params`, poi `research.monte_carlo` sui suoi trade chiusi (exposure = quota investita)."""
    result = strategy_from_params(params).backtest(data, bars_per_year=bars_per_year)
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
    out = research.signal_study(strategy_from_params(params), data, horizons=options["horizons"], entry=entry)
    total = len(out["events"])
    out["events"] = out["events"][max(total - MAX_EVENTS, 0):]   # gli ultimi MAX_EVENTS, in ordine di data
    out["events_total"] = total
    out["events_truncated"] = total > MAX_EVENTS
    return plain(out)


def _params_echo(params: StrategyParams) -> dict:
    """Parametri di backtest uguali per tutte le celle o tutti i simboli (capitale, costi, esecuzione, uscite)."""
    return {k: getattr(params, k) for k in ("initial_capital", "fee_bps", "slippage_bps", "execution",
                                            "position_size_pct", "stop_loss_pct", "take_profit_pct",
                                            "trailing_pct")}


def _check_slow_grid(params: StrategyParams, cells: int, bars: int) -> None:
    """Quota < 100% o uscite attive: un backtest per cella, quindi al massimo 40 celle e 800 000 celle × barre."""
    from strategy.quant_model import exit_levels

    if float(params.position_size_pct) == 100.0 and not exit_levels(params):
        return
    limit = max(1, min(GRID_SLOW_MAX_CELLS, GRID_SLOW_MAX_MATRIX // max(bars, 1)))
    if cells > limit:
        raise ValueError(
            f"Griglia troppo lenta: con position_size_pct diverso da 100 o con stop_loss_pct, take_profit_pct "
            f"o trailing_pct ogni cella è un backtest a sé, quindi al massimo {limit} celle con {bars} barre "
            f"(al massimo {GRID_SLOW_MAX_CELLS} celle e {GRID_SLOW_MAX_MATRIX} celle × barre); richieste "
            f"{cells} celle. Riduci short_windows o long_windows, oppure togli quota e uscite.")


def run_grid(params: StrategyParams, data: pd.DataFrame, bars_per_year: int | None, options: dict) -> dict:
    """
    Griglia SMA in campione (voce 15, contratto I10) con `optimization.sma_grid_in_blocks`, cioè
    `sma_grid_vectorized` a blocchi di al massimo `GRID_MAX_MATRIX` elementi: le stesse regole del
    backtest (posizione in t = segnale di t-1, `fee_bps` a ogni cambio, slippage, esecuzione).
    Tutte le celle sono valutate dallo stesso inizio (`start`: fine del riscaldamento della finestra
    lunga più grande che sta nei dati), e il Buy & Hold (`web.report.benchmark_metrics`) è calcolato
    su quello stesso periodo e capitale, con la commissione d'ingresso. Una cella la cui lunga
    lascerebbe meno di `GRID_MIN_BARS` (30) barre valutate, o che non sta nei dati, ha metriche e
    `value` null e non sposta l'inizio comune; senza nessuna cella valida, ValueError. `best` è la cella con il `value` più alto
    (a parità vince la prima nell'ordine delle liste): una scelta in campione, da verificare.
    """
    from dataclasses import replace

    from strategy.optimization import sma_grid_in_blocks, sma_grid_start
    # Import locali: `web` e `dataclasses` non sono import di modulo di studies (Pyodide).
    from web.report import benchmark_metrics

    shorts, longs, metric = options["short_windows"], options["long_windows"], options["metric"]
    key = GRID_METRICS[metric]
    _check_slow_grid(params, len(options["pairs"]), len(data))
    # Una lunga quasi quanto i dati lascerebbe poche barre valutate a tutte le celle (inizio comune):
    # resta fuori dal calcolo e le sue celle sono null, come quelle oltre i dati.
    max_long = len(data) - GRID_MIN_BARS + 1
    usable = [lw for lw in longs if lw <= max_long]
    if not any(s < lw for s in shorts for lw in usable):
        raise ValueError(f"Nessuna coppia valutabile: con {len(data)} barre la finestra lunga può arrivare al "
                         f"massimo a {max_long}, per avere almeno {GRID_MIN_BARS} barre valutate.")
    start = sma_grid_start(data, shorts, usable)
    objective = "total_return" if metric == "total_return" else "sharpe"
    found = {(r["parameters"]["short_window"], r["parameters"]["long_window"]): r["metrics"]
             for r in sma_grid_in_blocks(data, shorts, usable, params, objective, bars_per_year,
                                         max_matrix=GRID_MAX_MATRIX)}
    cells, best = [], None
    for s, lw in options["pairs"]:
        m = found.get((s, lw))
        cell = {"short_window": s, "long_window": lw, **{k: (m[k] if m else None) for k in GRID_CELL_METRICS},
                "value": m[key] if m else None}
        cells.append(cell)
        if cell["value"] is not None and (best is None or cell["value"] > best["value"]):
            best = cell
    # Buy & Hold e periodo: il backtest di una cella valutabile dallo stesso inizio (non dipende dalla cella).
    s0, l0 = next((s, lw) for s, lw in options["pairs"] if lw <= max_long)
    result = MovingAverageCrossover(replace(params, short_window=s0, long_window=l0)).backtest(
        data, bars_per_year=bars_per_year, start=start)
    m0 = result.metrics
    out = {
        "metric": metric, "metric_key": key,
        "short_windows": list(shorts), "long_windows": list(longs),
        "cells_count": len(cells), "evaluated_count": sum(c["value"] is not None for c in cells),
        "cells": cells, "best": dict(best) if best else None,
        "start": m0["start"], "end": m0["end"], "bars": m0["bars"], "bars_per_year": m0["bars_per_year"],
        "buy_and_hold": benchmark_metrics(result),
        "params": _params_echo(params),
        "note": GRID_NOTE,
    }
    return plain(out)


def _error_text(exc: Exception) -> str:
    """
    Testo dell'errore di un simbolo nella risposta (pubblica): il messaggio per un ValueError (dati
    insufficienti, CSV non valido: come i 422); per gli altri solo il tipo e un testo generico, senza
    `str(exc)`, che potrebbe contenere percorsi o indirizzi. Il dettaglio va nel log del server (`on_error`).
    """
    if isinstance(exc, ValueError):
        return str(exc)[:300]
    return f"{type(exc).__name__}: {MULTI_UNEXPECTED_ERROR}"


def _mean(values, digits: int):
    vals = [float(v) for v in values if v is not None]
    return round(sum(vals) / len(vals), digits) if vals else None


def run_multi(params: StrategyParams, options: dict, load, on_error=None) -> dict:
    """
    Stesso backtest su più simboli (voce 18, contratto I11): una riga per simbolo, nell'ordine
    chiesto, con le metriche del backtest vettorizzato (le stesse di /api/backtest per quel simbolo),
    il suo Buy & Hold (`buy_and_hold`, stesso periodo, capitale e commissione d'ingresso) e
    `excess_return_pct` (strategia − Buy & Hold, punti percentuali). `load(simbolo)` restituisce
    (dati, barre per anno, fonte): l'API la prende da Yahoo, il sito statico dagli snapshot.
    Un simbolo che fallisce (dati, rete, dati insufficienti) ha `error` e le altre chiavi null, e
    non ferma gli altri. `data_warning` è vero per una riga su serie simulata (`mock`, chiesta o
    ripiego), come in `web.report.backtest_assumptions`; `mock_count` le conta. `average` è la media
    semplice delle righe riuscite con dati veri; solo se sono tutte simulate le usa tutte
    (`mock_excluded` dice quante ne ha lasciate fuori); null se nessuna riga è riuscita.
    `on_error(simbolo, eccezione)`, se c'è, si chiama dentro l'`except` per ogni errore che non è un
    ValueError: il server lo usa per registrare il traceback (`logger.exception`).
    """
    from web.report import benchmark_metrics

    rows = []
    for symbol in options["symbols"]:
        try:
            data, bpy, source = load(symbol)
            result = strategy_from_params(params).backtest(data, bars_per_year=bpy)
            m, bh = result.metrics, benchmark_metrics(result)
            row = {"symbol": symbol.upper(), "data_source": source, "data_warning": source == "mock", "error": None,
                   **{k: m[k] for k in MULTI_ROW_METRICS}, "buy_and_hold": bh,
                   "excess_return_pct": round(float(m["total_return_pct"]) - float(bh["total_return_pct"]), 2)}
        except Exception as exc:  # noqa: BLE001 — un simbolo che fallisce non ferma gli altri
            if on_error is not None and not isinstance(exc, ValueError):
                on_error(symbol, exc)
            row = {"symbol": symbol.upper(), "data_source": None, "data_warning": None, "error": _error_text(exc),
                   **{k: None for k in MULTI_ROW_METRICS}, "buy_and_hold": None, "excess_return_pct": None}
        rows.append(row)
    ok = [r for r in rows if r["error"] is None]
    # Serie simulata (mock, chiesta o ripiego) accanto a dati veri: la riga resta, con `data_warning`,
    # ma una media tra dati veri e simulati non vuol dire niente. Se sono tutte simulate, la media le usa.
    averaged = [r for r in ok if not r["data_warning"]] or ok
    average = None
    if averaged:
        average = {"symbol": "media", "count": len(averaged), "mock_excluded": len(ok) - len(averaged),
                   **{k: _mean((r[k] for r in averaged), d) for k, d in MULTI_AVG_DIGITS.items()},
                   "buy_and_hold": {k: _mean((r["buy_and_hold"][k] for r in averaged), d)
                                    for k, d in BH_DIGITS.items()},
                   "excess_return_pct": _mean((r["excess_return_pct"] for r in averaged), 2)}
    out = {"symbols": [s.upper() for s in options["symbols"]], "rows": rows, "average": average,
           "failed_count": len(rows) - len(ok), "mock_count": sum(bool(r["data_warning"]) for r in ok),
           "params": _params_echo(params), "note": MULTI_NOTE}
    return plain(out)


def run_gap_study(params: StrategyParams, options: dict, load, on_error=None) -> dict:
    """
    Studio dei gap d'apertura su più simboli (voce 103, contratto I24): una riga per simbolo, nell'ordine chiesto,
    con `research.gap_study` (soglie GAP_THRESHOLDS, costi `fee_bps` e `slippage_bps` di `params`) e `pooled` con
    eventi e baseline di tutti i simboli messi insieme (`research.gap_pool`). `load(simbolo)` e `on_error` come in
    `run_multi`. `data_warning` è vero per una riga su serie simulata (mock): `pooled` la lascia fuori se almeno una
    riga ha dati veri (`mock_excluded`), altrimenti le usa tutte; null se nessuna riga è riuscita.
    """
    fee, slip = params.fee_bps, params.slippage_bps
    rows, frames = [], []
    for symbol in options["symbols"]:
        try:
            data, _bpy, source = load(symbol)
            study = research.gap_study(data, GAP_THRESHOLDS, fee_bps=fee, slippage_bps=slip)
            row = {"symbol": symbol.upper(), "data_source": source, "data_warning": source == "mock", "error": None,
                   **{k: study[k] for k in GAP_ROW_KEYS}}
            frames.append((data, row["data_warning"]))
        except Exception as exc:  # noqa: BLE001 — un simbolo che fallisce non ferma gli altri
            if on_error is not None and not isinstance(exc, ValueError):
                on_error(symbol, exc)
            row = {"symbol": symbol.upper(), "data_source": None, "data_warning": None, "error": _error_text(exc),
                   **{k: None for k in GAP_ROW_KEYS}}
        rows.append(row)
    ok = [r for r in rows if r["error"] is None]
    used = [d for d, warning in frames if not warning] or [d for d, _ in frames]
    pooled = None
    if used:
        pooled = {"count": len(used), "mock_excluded": len(ok) - len(used),
                  **research.gap_pool(used, GAP_THRESHOLDS, fee_bps=fee, slippage_bps=slip)}
    out = {"symbols": [s.upper() for s in options["symbols"]], "thresholds": list(GAP_THRESHOLDS),
           "fee_bps": fee, "slippage_bps": slip, "rows": rows, "pooled": pooled,
           "failed_count": len(rows) - len(ok), "mock_count": sum(bool(r["data_warning"]) for r in ok),
           "note": GAP_NOTE}
    return plain(out)


# ------------------------------------------------------------ Sito senza server
def _static(params: dict, csv_text: str | None, parse, study, kind: str | None = None) -> dict:
    """Come gli endpoint: parametri del backtest, poi opzioni dello studio, poi dati (stesso ordine degli errori)."""
    from utils.data_fetcher import backtest_bars_per_year, check_bar_count
    from web.report import check_dataset, parse_dataset
    from web.static_api import load_data, parse_params

    # Come FastAPI per i parametri del backtest: di un parametro ripetuto vale l'ultimo valore.
    last = {k: (v[-1] if v else None) if isinstance(v, (list, tuple)) else v for k, v in params.items()}
    symbol, period, interval, strat = parse_params(last)
    dataset = parse_dataset(last.get("dataset"))           # contratto I17: dopo i parametri, come l'API
    if kind is not None:
        check_study_strategy(kind, strat)                  # contratto I21: prima delle opzioni, come l'API
    options = parse(check_query(params))
    data, source = load_data(symbol, period, csv_text, interval)
    check_bar_count(len(data), period, interval)
    check_dataset(dataset, data, symbol.upper(), interval, period)
    bpy = backtest_bars_per_year(symbol, interval, source)
    out = study(strat, data, bpy, options)
    out.update({"symbol": symbol.upper(), "interval": interval, "period": period, "data_source": source})
    return out


def holdout(params: dict, csv_text: str | None) -> dict:
    """Come GET /api/backtest/holdout."""
    return _static(params, csv_text, parse_holdout_options, run_holdout, "holdout")


def monte_carlo(params: dict, csv_text: str | None) -> dict:
    """Come GET /api/backtest/monte-carlo."""
    return _static(params, csv_text, parse_mc_options, run_monte_carlo)


def signal_study(params: dict, csv_text: str | None) -> dict:
    """Come GET /api/backtest/signal-study."""
    return _static(params, csv_text, parse_signal_options, run_signal_study)


def grid(params: dict, csv_text: str | None) -> dict:
    """Come GET /api/backtest/grid."""
    return _static(params, csv_text, parse_grid_options, run_grid, "grid")


def multi_symbols(params: dict) -> list[str]:
    """
    Simboli di `symbols` in maiuscolo, per la pagina che deve caricare uno snapshot per ciascuno
    prima di chiamare `multi`. Stessi errori di `multi` per l'opzione (ValueError).
    """
    return [s.upper() for s in parse_multi_options(check_query(params))["symbols"]]


def multi(params: dict, csv_texts: dict | None) -> dict:
    """
    Come GET /api/backtest/multi. `csv_texts` = {simbolo: testo dello snapshot o None}: chiavi senza
    distinzione tra maiuscole e minuscole; un simbolo senza snapshot (o con candele non giornaliere)
    usa la serie mock, come `static_api.backtest`, e lo dichiara in `data_source`.
    """
    from utils.data_fetcher import backtest_bars_per_year, check_bar_count
    from web.report import parse_dataset
    from web.static_api import load_data, parse_params

    last = {k: (v[-1] if v else None) if isinstance(v, (list, tuple)) else v for k, v in params.items()}
    _, period, interval, strat = parse_params(last)
    parse_dataset(last.get("dataset"))                     # formato prima di tutto, come BacktestRequest dell'API
    options = parse_multi_options(check_query(params))
    texts = {str(k).strip().upper(): v for k, v in dict(csv_texts or {}).items()}

    def load(symbol: str):
        data, source = load_data(symbol, period, texts.get(symbol.upper()), interval)
        check_bar_count(len(data), period, interval)
        return data, backtest_bars_per_year(symbol, interval, source), source

    out = run_multi(strat, options, load)
    out.update({"interval": interval, "period": period})
    return out


def gap_symbols(params: dict) -> list[str]:
    """
    Simboli dello studio dei gap in maiuscolo, per la pagina che deve caricare uno snapshot per ciascuno prima di
    chiamare `gap_study`: `symbols` se c'è, altrimenti il `symbol` del backtest. Stessi errori di `gap_study`
    (candele non giornaliere, opzioni).
    """
    from web.static_api import parse_params

    last = {k: (v[-1] if v else None) if isinstance(v, (list, tuple)) else v for k, v in params.items()}
    symbol, _period, interval, _strat = parse_params(last)
    check_gap_interval(interval)
    options = parse_gap_options(check_query(params))
    return [s.upper() for s in (options["symbols"] or (symbol,))]


def gap_study(params: dict, csv_texts: dict | None) -> dict:
    """
    Come GET /api/backtest/gap-study. `csv_texts` = {simbolo: testo dello snapshot o None}, come `multi`: un
    simbolo senza snapshot usa la serie mock e lo dichiara in `data_source`.
    """
    from utils.data_fetcher import backtest_bars_per_year, check_bar_count
    from web.report import parse_dataset
    from web.static_api import load_data, parse_params

    last = {k: (v[-1] if v else None) if isinstance(v, (list, tuple)) else v for k, v in params.items()}
    symbol, period, interval, strat = parse_params(last)
    parse_dataset(last.get("dataset"))                     # formato prima di tutto, come BacktestRequest dell'API
    check_gap_interval(interval)
    options = parse_gap_options(check_query(params))
    options = {"symbols": options["symbols"] or (symbol,)}
    texts = {str(k).strip().upper(): v for k, v in dict(csv_texts or {}).items()}

    def load(sym: str):
        data, source = load_data(sym, period, texts.get(sym.upper()), interval)
        check_bar_count(len(data), period, interval)
        return data, backtest_bars_per_year(sym, interval, source), source

    out = run_gap_study(strat, options, load)
    out.update({"interval": interval, "period": period})
    return out
