"""
strategy/optimization.py
========================
Ricerca dei parametri di una strategia: griglia completa o algoritmo genetico.

Attenzione: entrambe le funzioni valutano i parametri su **tutti** i dati che
ricevono, quindi il risultato è "in campione". Per stimare come andrebbero su
dati nuovi usale dentro `strategy.research.walk_forward` (scelta sul training,
verifica fuori campione).

La modalità genetica riprende l'idea della tesi THESIS-fuzzylogic-stocks
(alessandroiva), che ottimizza le gaussiane con PyGAD e un obiettivo
0,7 × guadagno + 0,3 × Sharpe (`objective="thesis"`). Qui è scritta da zero
con numpy: torneo, incrocio uniforme, mutazione gaussiana entro i limiti,
elitismo, seme fisso per risultati ripetibili.
"""

from __future__ import annotations

import itertools
from dataclasses import fields, replace
from typing import Any, Callable, Mapping, Sequence

import numpy as np
import pandas as pd

from strategy.metrics import MIN_TRADES_FOR_STATS, round_trip_rows, time_formatter
from strategy.quant_model import (
    EXIT_LIMITS,
    BaseStrategy,
    _reference_price,
    _returns_core,
    check_close,
    check_execution,
    exit_levels,
    start_position,
)

_KEPT = ("total_return_pct", "cagr_pct", "sharpe_ratio", "max_drawdown_pct", "num_trades", "round_trips")
MIN_ROUND_TRIPS_MAX = 500
NOT_ENOUGH_TRADES = "Nessuna combinazione ha almeno {n} trade chiusi nel training"


class NoValidCombination(ValueError):
    """`genetic_search` non ha trovato nessuna combinazione valida (tutte −∞) in tutta la ricerca."""


class NotEnoughTrades(ValueError):
    """Nessuna combinazione raggiunge `min_round_trips` trade chiusi sul training (voce 88)."""


SELECTS = ("score", "eb")
EB_SE_REL_TOL = 1e-9       # errore standard sotto 1e-9·max(1, |media|): rumore di float, trattato come 0
EB_MIN_TRADES = 2          # servono almeno 2 trade chiusi per una deviazione standard per trade


def check_select(value) -> str:
    """`select`: "score" (il punteggio, come sempre) o "eb" (Empirical Bayes, voce 95)."""
    if value not in SELECTS:
        raise ValueError(f"select deve essere uno di {', '.join(SELECTS)}, ricevuto {value!r}")
    return value


def eb_shrink(estimates, std_errors) -> dict:
    """
    Correzione Empirical Bayes del vincitore (voce 95): ogni stima viene avvicinata alla media di tutte, tanto
    più quanto è rumorosa. Con x_i le stime e s_i i loro errori standard:

        m   = Σ x_i / s_i² / Σ 1 / s_i²                (media pesata con pesi 1/s²; con tutti gli s_i = 0, la media semplice)
        τ²  = max(0, var(x) − mean(s²))                (varianza con ddof=0: parte «vera» della dispersione)
        x̂_i = m + τ² / (τ² + s_i²) · (x_i − m)

    Con τ² = 0 tutte le stime valgono m (anche con s_i = 0: 0/0 si legge come «nessuna informazione sulla
    dispersione»). Restituisce `{"m", "tau2", "shrunk"}` con `shrunk` un array numpy. Input non validi (lunghezze
    diverse, vuoto, valori non finiti o con più dimensioni, s_i < 0, risultato non finito): ValueError. Solo numpy, stessi numeri sul
    server e nel browser. I candidati vicini sono correlati, quindi la correzione è un'indicazione, non è esatta.
    """
    x = np.asarray(estimates, dtype=float)
    s = np.asarray(std_errors, dtype=float)
    if x.ndim != 1 or s.ndim != 1 or len(x) != len(s) or len(x) == 0:
        raise ValueError("estimates e std_errors devono essere due elenchi della stessa lunghezza, non vuoti.")
    if not (np.all(np.isfinite(x)) and np.all(np.isfinite(s))) or np.any(s < 0):
        raise ValueError("estimates e std_errors devono essere finiti e std_errors >= 0.")
    positive = s > 0
    with np.errstate(all="ignore"):                  # overflow con errori standard minuscoli: lo dice il ValueError sotto
        if positive.any():
            w = 1.0 / s[positive] ** 2
            m = float(np.sum(w * x[positive]) / np.sum(w))
        else:
            m = float(np.mean(x))
        tau2 = max(0.0, float(np.var(x)) - float(np.mean(s ** 2)))
    denom = tau2 + s ** 2
    with np.errstate(divide="ignore", invalid="ignore"):
        factor = np.where(denom > 0, tau2 / np.where(denom > 0, denom, 1.0), 0.0)
    shrunk = m + factor * (x - m)
    if not (np.isfinite(m) and np.isfinite(tau2) and np.all(np.isfinite(shrunk))):
        raise ValueError("La correzione non è finita: errori standard troppo piccoli o valori troppo grandi.")
    return {"m": m, "tau2": tau2, "shrunk": shrunk}


def _pnl_stats(pnl) -> tuple[int, float | None, float | None]:
    """(n, media, errore standard della media) dei rendimenti netti per trade, in punti percentuali."""
    values = np.asarray(list(pnl), dtype=float)
    n = len(values)
    if n == 0:
        return 0, None, None
    mean = float(values.mean())
    if n < EB_MIN_TRADES:
        return n, mean, None
    return n, mean, float(values.std(ddof=1)) / float(np.sqrt(n))     # deviazione per trade con ddof=1


def _trade_stats(trades: pd.DataFrame, index, fee_bps: float) -> tuple[int, float | None, float | None]:
    """`_pnl_stats` dei trade chiusi di `round_trip_rows` (BUY → SELL, `net_pct` al netto delle commissioni)."""
    rows = round_trip_rows(trades, index, fee_bps)
    return _pnl_stats(r["net_pct"] for r in rows if r["status"] == "closed")


def eb_raw(stats: tuple[int, float | None, float | None]) -> dict | None:
    """Blocco `eb` di una riga prima della correzione; None con meno di 2 trade chiusi o deviazione 0 (o solo rumore di float)."""
    n, mean, se = stats
    if n < EB_MIN_TRADES or se is None or se <= EB_SE_REL_TOL * max(1.0, abs(mean)):
        return None
    return {"raw_pct": mean, "std_error_pct": se, "shrunk_pct": None, "reduction_pct": None, "n": n}


def eb_eligible(row: dict) -> bool:
    """Riga che può entrare nel gruppo della correzione e essere scelta: non esclusa e con il blocco `eb`."""
    return row.get("eb") is not None and not row.get("excluded", False)


def apply_eb(rows: Sequence[dict]) -> dict | None:
    """
    Corregge in place le righe `eb_eligible` (`shrunk_pct` e `reduction_pct` = grezzo − corretto, in punti
    percentuali) e restituisce `{"m_pct", "tau2", "pool"}`; None se nessuna riga è nel gruppo. Le altre righe
    restano come sono: il loro `eb` ha `shrunk_pct` None.
    """
    pool = [r for r in rows if eb_eligible(r)]
    if not pool:
        return None
    out = eb_shrink([r["eb"]["raw_pct"] for r in pool], [r["eb"]["std_error_pct"] for r in pool])
    for r, value in zip(pool, out["shrunk"]):
        r["eb"]["shrunk_pct"] = float(value)
        r["eb"]["reduction_pct"] = r["eb"]["raw_pct"] - float(value)
    return {"m_pct": out["m"], "tau2": out["tau2"], "pool": len(pool)}


def eb_order_key(row: dict) -> tuple:
    """Ordine di `select="eb"`: prima il gruppo, per valore corretto decrescente; poi le altre (sorted è stabile)."""
    ok = eb_eligible(row) and row["eb"]["shrunk_pct"] is not None
    return (not ok, -row["eb"]["shrunk_pct"] if ok else 0.0)


def eb_best(rows: Sequence[dict]) -> int:
    """Indice della riga del gruppo con il valore corretto più alto (la prima a parità)."""
    return max((i for i, r in enumerate(rows) if eb_eligible(r)), key=lambda i: rows[i]["eb"]["shrunk_pct"])


def _score(metrics: dict, objective: str) -> float:
    if objective == "sharpe":
        return float(metrics["sharpe_ratio"])
    if objective == "total_return":
        return float(metrics["total_return_pct"])
    if objective == "thesis":
        return 0.7 * metrics["total_return_pct"] / 100 + 0.3 * float(metrics["sharpe_ratio"])
    raise ValueError("objective deve essere 'sharpe', 'total_return' o 'thesis'.")


def _require_open(data: pd.DataFrame, executions) -> None:
    """
    Senza colonna `open` l'esecuzione `next_open` non è possibile: errore
    subito, invece di scartare in silenzio ogni combinazione (il backtest
    solleva `ValueError`, che `_evaluate` legge come «combinazione non valida»).
    """
    if "open" not in data.columns and any(e == "next_open" for e in executions):
        raise ValueError("Con execution='next_open' serve la colonna 'open'; senza open usa execution='close'.")


def _require_high_low(data: pd.DataFrame, stops_active: bool) -> None:
    """
    Stop loss, take profit o trailing stop attivi in qualche candidato su dati senza `high` o `low`:
    errore subito. Il backtest solleverebbe `ValueError` per quei candidati e `_evaluate` li
    scarterebbe in silenzio (con tutti attivi, un elenco vuoto).
    """
    if stops_active:
        missing = [c for c in ("high", "low") if c not in data.columns]
        if missing:
            raise ValueError(f"Stop loss, take profit e trailing stop richiedono le colonne 'high' e 'low' "
                             f"(mancano {missing}).")


def _common_start(strategy_cls, base, data: pd.DataFrame, candidates, start) -> pd.Timestamp:
    """
    Prima barra valutata, uguale per tutti i candidati: la più tarda tra
    `start` e il riscaldamento più lungo dei candidati validi (quelli il cui
    riscaldamento sta nei dati). Così i punteggi si confrontano sullo stesso
    periodo; senza, una SMA lunga 200 sarebbe valutata 150 barre dopo una lunga 50.
    """
    n = len(data)
    longest = 0
    for overrides in candidates:
        try:
            warmup = int(strategy_cls(replace(base, **overrides)).warmup_bars())
        except (ValueError, TypeError):
            continue                                 # combinazione non valida
        if warmup < n:
            longest = max(longest, warmup)
    first = start_position(data.index, start)
    if first >= n:
        raise ValueError(f"Nessuna barra da valutare: {n} barre, inizio richiesto {start!r}.")
    return data.index[max(longest, first)]


def sample_fields(round_trips: int, min_round_trips: int = 0) -> dict:
    """
    Chiavi di riga della voce 88: `sample_warning` sempre (meno di `MIN_TRADES_FOR_STATS` trade chiusi, soglia
    fissa 30 a prescindere da `min_round_trips`); con `min_round_trips > 0` anche `excluded` e, se esclusa,
    `excluded_reason`.
    """
    out: dict = {"sample_warning": round_trips < MIN_TRADES_FOR_STATS}
    if min_round_trips > 0:
        out["excluded"] = round_trips < min_round_trips
        if out["excluded"]:
            out["excluded_reason"] = f"esclusa: {round_trips} trade chiusi"
    return out


def check_min_round_trips(value) -> int:
    """`min_round_trips`: intero tra 0 e `MIN_ROUND_TRIPS_MAX` (i booleani non valgono)."""
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)) or not 0 <= value <= MIN_ROUND_TRIPS_MAX:
        raise ValueError(f"min_round_trips deve essere un intero tra 0 e {MIN_ROUND_TRIPS_MAX}, ricevuto {value!r}")
    return int(value)


def _evaluate(strategy_cls, base, data, overrides, objective, bars_per_year, start=None,
              min_round_trips=0, select="score") -> dict | None:
    try:
        params = replace(base, **overrides)
    except ValueError:
        return None                                  # combinazione non valida
    try:
        result = strategy_cls(params).backtest(data, bars_per_year=bars_per_year, start=start)
    except ValueError:
        return None                                  # es. dati insufficienti per le finestre
    m = result.metrics
    score = _score(m, objective)
    if not np.isfinite(score):
        return None
    row = {"parameters": dict(overrides), "score": round(score, 6), "metrics": {k: m[k] for k in _KEPT},
           **sample_fields(int(m["round_trips"]), min_round_trips)}
    if select == "eb":                               # trade chiusi del backtest (net_pct, in punti percentuali)
        table = result.round_trips
        closed = table.loc[table["status"] == "closed", "net_pct"] if table is not None else []
        row["eb"] = eb_raw(_pnl_stats(closed))
    return row


def grid_search(
    strategy_cls: type[BaseStrategy],
    data: pd.DataFrame,
    grid: Mapping[str, Sequence[Any]],
    base_params,
    objective: str = "sharpe",
    bars_per_year: int | None = None,
    start: str | pd.Timestamp | None = None,
    *,
    min_round_trips: int = 0,
    select: str = "score",
) -> list[dict]:
    """
    Prova tutte le combinazioni valide di `grid`; restituisce i risultati dal migliore.

    `select` (voce 95): "score" (predefinito) ordina per punteggio; "eb" ordina per rendimento medio per trade
    corretto con Empirical Bayes (`eb_shrink`, sui trade chiusi di ogni combinazione), il migliore corretto in
    testa. Ogni riga ha `eb` (`raw_pct`, `std_error_pct`, `shrunk_pct`, `reduction_pct`, `n`; None con meno di
    2 trade chiusi o deviazione 0: queste righe e le escluse non si possono scegliere e vanno in fondo). Con
    "eb" la scelta segue il rendimento medio per trade, non lo Sharpe: il punteggio resta in ogni riga. Nessuna
    riga nel gruppo: `NotEnoughTrades` (almeno max(min_round_trips, 2) trade chiusi).

    `min_round_trips` (voce 88, predefinito 0 = spento, al massimo 500): le combinazioni con meno trade
    chiusi hanno `excluded` e `excluded_reason` («esclusa: N trade chiusi») e vanno in fondo alla lista,
    senza cambiare il loro punteggio; il migliore è tra le altre. Se tutte sono escluse: `NotEnoughTrades`.
    Spento, ordine e righe sono quelli di sempre. Ogni riga ha `round_trips` nelle metriche e
    `sample_warning` (meno di 30 trade chiusi).

    Tutte le combinazioni sono valutate sullo stesso periodo: l'inizio comune è
    la più tarda tra `start` (una data, facoltativa) e la fine del
    riscaldamento più lungo della griglia (`_common_start`). Per questo il
    risultato di una combinazione in griglia può differire dal suo backtest
    da sola, che parte dal proprio riscaldamento: per riprodurlo passa a
    `backtest` lo stesso `start`. Una finestra molto lunga in griglia accorcia
    il periodo valutato di tutte.
    """
    _score({"sharpe_ratio": 0.0, "total_return_pct": 0.0}, objective)   # valida l'obiettivo
    min_round_trips = check_min_round_trips(min_round_trips)
    check_select(select)
    _require_open(data, grid.get("execution", [getattr(base_params, "execution", "next_open")]))
    # Valori effettivi per chiave: quelli della griglia se c'è, altrimenti quello della base
    # (una griglia `[None]` spegne lo stop della base).
    _require_high_low(data, any(v is not None for k in EXIT_LIMITS
                                for v in (grid[k] if k in grid else [getattr(base_params, k, None)])))
    names = list(grid)
    combos = [dict(zip(names, values)) for values in itertools.product(*(grid[n] for n in names))]
    common = _common_start(strategy_cls, base_params, data, combos, start)
    out = []
    for overrides in combos:
        r = _evaluate(strategy_cls, base_params, data, overrides, objective, bars_per_year, common,
                      min_round_trips, select)
        if r is not None:
            out.append(r)
    if min_round_trips and out and all(r["excluded"] for r in out):
        raise NotEnoughTrades(NOT_ENOUGH_TRADES.format(n=min_round_trips))
    if select == "eb":
        if apply_eb(out) is None and out:
            raise NotEnoughTrades(NOT_ENOUGH_TRADES.format(n=max(min_round_trips, EB_MIN_TRADES)))
        return sorted(out, key=eb_order_key)                            # stabile: a parità l'ordine della griglia
    if min_round_trips == 0:
        return sorted(out, key=lambda r: r["score"], reverse=True)
    return sorted(out, key=lambda r: (r["excluded"], -r["score"]))      # stabile: a parità l'ordine della griglia


def _space_decoder(space: Mapping[str, tuple[float, float]], base_params):
    """
    Nomi, minimi, massimi e decodifica dei geni di `space`: un parametro è intero se il campo di
    `base_params` è intero (arrotondato), altrimenti decimale a 6 cifre; i geni si tagliano ai limiti.
    """
    names = list(space)
    types = {f.name: f.type for f in fields(base_params)}
    is_int = np.array([isinstance(getattr(base_params, n), int) or types.get(n) in (int, "int") for n in names])
    lo = np.array([float(space[n][0]) for n in names])
    hi = np.array([float(space[n][1]) for n in names])
    if np.any(lo > hi):
        raise ValueError("Ogni intervallo deve avere minimo <= massimo.")

    def decode(genes: np.ndarray) -> dict:
        vals = np.clip(genes, lo, hi)
        return {n: int(round(v)) if i else float(round(v, 6)) for n, v, i in zip(names, vals, is_int)}

    return names, lo, hi, decode


def _extremes(names, lo, hi, decode) -> list[dict]:
    """Estremi dello spazio: tutti gli angoli se i parametri sono pochi, altrimenti un parametro alla volta."""
    if len(names) <= 10:
        return [decode(np.array(corner)) for corner in itertools.product(*zip(lo, hi))]
    return [{n: decode(np.where(np.arange(len(names)) == i, bound, lo))[n]}
            for i, n in enumerate(names) for bound in (lo, hi)]


def space_extremes(space: Mapping[str, tuple[float, float]], base_params) -> list[dict]:
    """
    Estremi di `space` decodificati come nel genetico: con al massimo 10 parametri tutti gli angoli
    (nell'ordine di `itertools.product`, dal minimo al massimo di ogni parametro), oltre un
    parametro alla volta al minimo e al massimo. `genetic_search` li usa per il riscaldamento più
    lungo dello spazio; un angolo può essere una combinazione non valida (es. corta >= lunga).
    """
    return _extremes(*_space_decoder(space, base_params))


def genetic_search(
    strategy_cls: type[BaseStrategy],
    data: pd.DataFrame,
    space: Mapping[str, tuple[float, float]],
    base_params,
    population: int = 20,
    generations: int = 15,
    mutation_rate: float = 0.2,
    elite: int = 2,
    tournament: int = 3,
    seed: int = 0,
    objective: str = "sharpe",
    bars_per_year: int | None = None,
    start: str | pd.Timestamp | None = None,
    evaluate: Callable[[dict], dict | None] | None = None,
    *,
    min_round_trips: int = 0,
    select: str = "score",
) -> dict:
    """
    Algoritmo genetico sui parametri di `space` ({nome: (minimo, massimo)}).

    Un parametro è intero se il campo di `base_params` è intero. Le combinazioni
    non valide hanno punteggio −∞ e vengono scartate dalla selezione. `history`
    è il miglior punteggio dopo ogni generazione (non scende, grazie all'elitismo).
    A parità di punteggio `best` è la prima combinazione valutata: l'ordinamento
    dell'elite è stabile e la scelta finale prende il primo massimo della popolazione.

    Come nella griglia, tutti i candidati sono valutati dallo stesso inizio
    (riportato in `start`): la più tarda tra `start` e il riscaldamento più
    lungo dello spazio, cercato agli estremi di ogni intervallo (si assume che
    il riscaldamento cresca o cali in modo monotòno con ogni parametro, come
    per le finestre di medie e indicatori).

    `evaluate` (facoltativa) sostituisce la valutazione interna: riceve i parametri
    decodificati (un dizionario nell'ordine di `space`) e restituisce None per una
    combinazione non valida (punteggio −∞) oppure un dizionario con `score` finito,
    che diventa `best` se vince. Con `evaluate` l'inizio comune non si calcola
    (`start` è None): periodo e dati li sceglie chi la passa (es.
    `research.holdout_validation`, solo sul training). Si chiama una volta per
    combinazione, come la valutazione interna. Senza `evaluate` niente cambia.

    `min_round_trips` (voce 88, 0 = spento): una riga con `excluded` vero (anche quella di un `evaluate`
    esterno) vale −∞ nella selezione, ma resta valutata e in cache. Se la ricerca non trova nessuna
    combinazione non esclusa ma ne ha valutate di escluse: `NotEnoughTrades` (non `NoValidCombination`).

    `select` (voce 95, "score" = come sempre): con "eb" la ricerca è la stessa, con lo stesso punteggio (la
    correzione ha bisogno di tutti i candidati e non può essere la fitness); alla fine `best` è, tra tutte le
    combinazioni valide valutate (la cache) con almeno 2 trade chiusi e non escluse, quella con il rendimento
    medio per trade corretto più alto (`eb_shrink`; a parità la prima valutata), e il risultato ha `eb`
    (`m_pct`, `tau2`, `pool`). Le righe di un `evaluate` esterno portano il loro blocco `eb` grezzo. Nessuna
    riga nel gruppo: `NotEnoughTrades`.
    """
    _score({"sharpe_ratio": 0.0, "total_return_pct": 0.0}, objective)
    min_round_trips = check_min_round_trips(min_round_trips)
    check_select(select)
    if population < 4 or generations < 1 or not 0 <= mutation_rate <= 1 or not 1 <= elite < population:
        raise ValueError("Parametri dell'algoritmo genetico non validi.")
    _require_open(data, [getattr(base_params, "execution", "next_open")])
    # Chiavi dello spazio (sempre un numero) più quelle della base che lo spazio non sovrascrive.
    _require_high_low(data, any(k in space or getattr(base_params, k, None) is not None for k in EXIT_LIMITS))
    names, lo, hi, decode = _space_decoder(space, base_params)
    rng = np.random.default_rng(seed)
    cache: dict[tuple, dict | None] = {}
    common = None
    if evaluate is None:
        common = _common_start(strategy_cls, base_params, data, [{}] + _extremes(names, lo, hi, decode), start)

    def fitness(genes: np.ndarray) -> tuple[float, dict | None]:
        params = decode(genes)
        key = tuple(params.values())
        if key not in cache:
            if evaluate is None:
                cache[key] = _evaluate(strategy_cls, base_params, data, params, objective, bars_per_year, common,
                                       min_round_trips, select)
            else:
                cache[key] = evaluate(dict(params))
        r = cache[key]
        return (r["score"] if r and not r.get("excluded") else -np.inf), r

    pop = rng.uniform(lo, hi, size=(population, len(names)))
    scores = np.array([fitness(g)[0] for g in pop])
    history = []
    for _ in range(generations):
        order = np.argsort(-scores, kind="stable")
        children = [pop[i].copy() for i in order[:elite]]
        while len(children) < population:
            parents = []
            for _ in range(2):
                pick = rng.choice(population, size=tournament, replace=False)
                parents.append(pop[pick[np.argmax(scores[pick])]])
            mask = rng.random(len(names)) < 0.5
            child = np.where(mask, parents[0], parents[1])
            mutate = rng.random(len(names)) < mutation_rate
            child = child + mutate * rng.normal(0, 0.1 * (hi - lo))
            children.append(np.clip(child, lo, hi))
        pop = np.array(children)
        scores = np.array([fitness(g)[0] for g in pop])
        history.append(float(scores.max()))

    eb = None
    if select == "eb":
        valid = [r for r in cache.values() if r is not None]       # tutte le combinazioni valide, nell'ordine di valutazione
        if not valid:
            raise NoValidCombination("Nessuna combinazione valida trovata nello spazio indicato.")
        eb = apply_eb(valid)
        if eb is None:
            raise NotEnoughTrades(NOT_ENOUGH_TRADES.format(n=max(min_round_trips, EB_MIN_TRADES)))
        best = valid[eb_best(valid)]
        return {"best": best, "history": history, "evaluations": len(cache), "objective": objective,
                "start": None if common is None else time_formatter(data.index)(common), "eb": eb}
    best_score, best = fitness(pop[int(np.argmax(scores))])
    if (best is not None and best.get("excluded")) or (
            best is None and any(r and r.get("excluded") for r in cache.values())):
        raise NotEnoughTrades(NOT_ENOUGH_TRADES.format(n=min_round_trips))
    if best is None:
        raise NoValidCombination("Nessuna combinazione valida trovata nello spazio indicato.")
    return {"best": best, "history": history, "evaluations": len(cache), "objective": objective,
            "start": None if common is None else time_formatter(data.index)(common)}


def sma_grid_vectorized(
    data: pd.DataFrame,
    shorts: Sequence[int],
    longs: Sequence[int],
    base_params,
    objective: str = "sharpe",
    bars_per_year: int | None = None,
    start: str | pd.Timestamp | None = None,
) -> list[dict]:
    """
    Stessa griglia di `grid_search(MovingAverageCrossover, …)`, calcolata in blocco.

    Le medie mobili si calcolano una volta per finestra (con pandas, come la
    strategia, per avere gli stessi confronti), poi segnali, posizioni, costi,
    equity e metriche di tutte le coppie short < long stanno in matrici numpy
    (coppie × barre). Stesse regole e stessa formula del backtest
    (`quant_model._returns_core`): posizione in t = segnale di t-1, eseguita
    all'open di t o al close di t-1 secondo `base_params.execution`, `fee_bps`
    sulla barra d'esecuzione e `slippage_bps` sul prezzo eseguito; i trade si contano sui cambi della posizione detenuta.

    Come in `grid_search` tutte le coppie sono valutate dallo stesso inizio:
    la più tarda tra `start` (una data, facoltativa) e la fine del
    riscaldamento più lungo della griglia (`long − 1` della finestra lunga più
    grande che sta nei dati).

    Con `position_size_pct` diverso da 100 la matrice non basta (la quota
    investita dipende dalla storia di ogni coppia): la funzione passa il lavoro
    a `grid_search`, con le stesse coppie e lo stesso `start`. Lo stesso con
    stop loss, take profit o trailing stop attivi (uscite che dipendono dal percorso).
    """
    from strategy.metrics import effective_bars_per_year

    _score({"sharpe_ratio": 0.0, "total_return_pct": 0.0}, objective)
    pairs = [(s, l) for s in shorts for l in longs if 1 <= s < l and l >= 2 and l <= len(data)]
    if not pairs:
        return []
    if float(getattr(base_params, "position_size_pct", 100.0)) != 100.0 or exit_levels(base_params):
        from strategy.quant_model import MovingAverageCrossover

        grid = {"short_window": [int(s) for s in shorts], "long_window": [int(l) for l in longs]}
        return grid_search(MovingAverageCrossover, data, grid, base_params, objective, bars_per_year, start)
    execution = check_execution(getattr(base_params, "execution", "next_open"))
    _require_open(data, [execution])
    close = data["close"].astype(float)
    n = len(close)
    windows = sorted({w for p in pairs for w in p})
    sma = {w: close.rolling(w, min_periods=w).mean().to_numpy() for w in windows}

    s_idx = np.array([p[0] for p in pairs])
    l_idx = np.array([p[1] for p in pairs])
    short_m = np.vstack([sma[w] for w in s_idx])
    long_m = np.vstack([sma[w] for w in l_idx])
    with np.errstate(invalid="ignore"):
        signal = ((short_m > long_m) & ~np.isnan(long_m)).astype(float)

    # Inizio comune della valutazione: riscaldamento più lungo della griglia o `start`, il più tardo.
    first = start_position(close.index, start)
    if first >= n:
        raise ValueError(f"Nessuna barra da valutare: {n} barre, inizio richiesto {start!r}.")
    t0 = np.full(len(pairs), max(int(l_idx.max()) - 1, first))
    bar = np.arange(n)
    evaluated = bar[None, :] >= t0[:, None]
    bars = n - t0

    held = np.zeros_like(signal)
    held[:, 1:] = signal[:, :-1]
    held[bar[None, :] <= t0[:, None]] = 0.0                # senza posizione fino all'inizio compreso
    close_np = close.to_numpy()
    check_close(close_np[int(t0.min()):], close.index[int(t0.min()):])
    open_np = data["open"].to_numpy(dtype=float) if "open" in data.columns else None
    ref, _ = _reference_price(close_np, open_np, execution)
    ret, turnover, _ = _returns_core(close_np, ref, held, base_params.fee_bps / 10_000,
                                     float(getattr(base_params, "slippage_bps", 0.0)) / 10_000)
    capital = float(base_params.initial_capital)
    equity = capital * np.cumprod(1 + ret, axis=1)         # piatta a `capital` prima di t0

    if bars_per_year:
        bpy = np.full(len(pairs), int(bars_per_year), dtype=float)
    else:                                                  # misurato sulle barre valutate di ogni coppia
        measured = {int(t): effective_bars_per_year(close.index[int(t):]) for t in np.unique(t0)}
        bpy = np.array([measured[int(t)] for t in t0], dtype=float)
    years = np.maximum(bars / bpy, 1e-9)
    final = equity[:, -1]
    total = final / capital - 1
    with np.errstate(divide="ignore", invalid="ignore"):
        cagr = np.where(final > 0, (final / capital) ** (1 / years) - 1, -1.0)
    # Media e deviazione standard solo sulle barre valutate.
    excess = ret - (base_params.risk_free_rate / bpy)[:, None]
    mean = (excess * evaluated).sum(axis=1) / bars
    std = np.sqrt((((excess - mean[:, None]) ** 2) * evaluated).sum(axis=1) / bars)
    with np.errstate(divide="ignore", invalid="ignore"):
        sharpe = np.where(std > 0, mean / std * np.sqrt(bpy), 0.0)
    max_dd = (equity / np.maximum.accumulate(equity, axis=1) - 1).min(axis=1)
    trades = (turnover != 0).sum(axis=1)

    out = []
    for i, (s, l) in enumerate(pairs):
        m = {
            "total_return_pct": round(float(total[i]) * 100, 2),
            "cagr_pct": round(float(cagr[i]) * 100, 2),
            "sharpe_ratio": round(float(sharpe[i]), 3),
            "max_drawdown_pct": round(float(max_dd[i]) * 100, 2),
            "num_trades": int(trades[i]),
            "round_trips": int(trades[i] // 2),            # alternano ingresso e uscita, partendo piatti
        }
        score = _score(m, objective)
        if np.isfinite(score):
            out.append({"parameters": {"short_window": int(s), "long_window": int(l)},
                        "score": round(score, 6), "metrics": m, **sample_fields(m["round_trips"])})
    return sorted(out, key=lambda r: r["score"], reverse=True)


def _grid_pairs(n: int, shorts: Sequence[int], longs: Sequence[int]) -> list[tuple[int, int]]:
    """Coppie che `sma_grid_vectorized` valuta: 1 <= corta < lunga e lunga entro le `n` barre."""
    return [(int(s), int(l)) for s in shorts for l in longs if 1 <= s < l and l >= 2 and l <= n]


def sma_grid_start(
    data: pd.DataFrame,
    shorts: Sequence[int],
    longs: Sequence[int],
    start: str | pd.Timestamp | None = None,
) -> pd.Timestamp:
    """
    Prima barra valutata da `sma_grid_vectorized` con queste finestre: la più tarda tra `start`
    e la fine del riscaldamento più lungo (`lunga − 1` della finestra lunga più grande che sta
    nei dati). Serve a chi deve riprodurre una cella con `backtest(…, start=…)` o calcolare il
    Buy & Hold sullo stesso periodo. `ValueError` se nessuna coppia corta < lunga sta nei dati.
    """
    pairs = _grid_pairs(len(data), shorts, longs)
    if not pairs:
        raise ValueError(f"Nessuna coppia valutabile: serve almeno una coppia con corta < lunga e lunga "
                         f"entro le {len(data)} barre dei dati.")
    first = start_position(data.index, start)
    if first >= len(data):
        raise ValueError(f"Nessuna barra da valutare: {len(data)} barre, inizio richiesto {start!r}.")
    return data.index[max(max(l for _, l in pairs) - 1, first)]


def sma_grid_in_blocks(
    data: pd.DataFrame,
    shorts: Sequence[int],
    longs: Sequence[int],
    base_params,
    objective: str = "sharpe",
    bars_per_year: int | None = None,
    start: str | pd.Timestamp | None = None,
    max_matrix: int = 1_000_000,
) -> list[dict]:
    """
    `sma_grid_vectorized` con la memoria limitata: se coppie × barre supera `max_matrix`, la
    griglia si calcola a blocchi (una finestra corta alla volta, e le sue lunghe a gruppi di
    `max_matrix // barre`), tutti dallo stesso inizio (`sma_grid_start`). Stesse celle, stessi
    numeri e stesso ordine (dal punteggio migliore) del calcolo in una matrice sola; le matrici
    numpy restano sotto `max_matrix` elementi (≈ 8 MB l'una con il valore predefinito), anche
    con molte candele intraday sulla VM da 1 GB.
    """
    if max_matrix < 1:
        raise ValueError("max_matrix deve essere almeno 1.")
    n = len(data)
    pairs = _grid_pairs(n, shorts, longs)
    if len(pairs) * max(n, 1) <= max_matrix:
        return sma_grid_vectorized(data, shorts, longs, base_params, objective, bars_per_year, start)
    common = sma_grid_start(data, shorts, longs, start)
    size = max(1, max_matrix // max(n, 1))
    out: list[dict] = []
    for s in dict.fromkeys(s for s, _ in pairs):
        mine = [l for t, l in pairs if t == s]
        for i in range(0, len(mine), size):
            out += sma_grid_vectorized(data, [s], mine[i:i + size], base_params, objective, bars_per_year, common)
    # Stabile: a parità di punteggio resta l'ordine delle coppie, come in `sorted` della matrice unica.
    order = {p: i for i, p in enumerate(pairs)}
    out.sort(key=lambda r: order[(r["parameters"]["short_window"], r["parameters"]["long_window"])])
    return sorted(out, key=lambda r: r["score"], reverse=True)
