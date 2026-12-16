"""
strategy/research.py
====================
Studi per validare una strategia senza ingannarsi:

* `cost_sensitivity`: rilancia lo stesso backtest con commissioni moltiplicate
  e slippage aggiuntivo sul prezzo d'esecuzione (tabella «costi × slippage» per la dashboard), con le
  coppie di scenari tra cui il rendimento cambia segno (punto 10 del Piano).
* `walk_forward`: sceglie i parametri **solo** sul training, li congela e li
  prova fuori campione; un periodo finale (`holdout_bars`) resta fuori da ogni
  training e da ogni fold (punto 16 del Piano).
* `holdout_validation` e `jesse_score`: un taglio training/test, scelta sul
  training con il punteggio di Jesse e avviso se il test peggiora (punto 16).
* `signal_study`: rendimenti a orizzonte fisso dopo ogni ingresso del segnale,
  contro la stessa misura su tutte le barre (punto 34).
* `monte_carlo`: rimescola o ricampiona i trade chiusi, percentili di
  rendimento finale e drawdown (punto 17).

Fonti, solo logica o riscritte da zero (nessun codice copiato):

* `walk_forward` e le finestre: Research Lab di Vibe-Trading (HKUDS),
  `agent/src/research_lab/studies.py` (commit 597d902, 23/11/2026): stesse regole
  (finestre di test che partono senza posizione e liquidano alla fine, scelta
  stabile a parità di punteggio, finale riservato), riscritte sul backtest
  vettorizzato di QTS.

      Copyright (c) 2026 Vibe-Trading Contributors — MIT License
      https://github.com/HKUDS/Vibe-Trading/blob/main/LICENSE

* `jesse_score`, `holdout_validation` e `monte_carlo`: Jesse,
  `jesse/modes/optimize_mode/fitness.py` e `jesse/research/monte_carlo/`
  (commit 54f9922, 30/11/2026), formule e idea riscritte da zero.

      Copyright (c) 2020 Jesse.Trade — MIT License
      https://github.com/jesse-ai/jesse/blob/master/LICENSE

* `signal_study`: dal backtest dei segnali dell'app TradeTracer
  (ai.tradetracer.app 1.1, analisi statica del 24/11/2026): solo la logica.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
from typing import Iterable, Sequence

import numpy as np
import pandas as pd

from strategy.metrics import time_formatter
from strategy.optimization import (  # noqa: F401 (eb_shrink e _trade_stats si importano anche da qui)
    EB_MIN_TRADES,
    NOT_ENOUGH_TRADES,
    NotEnoughTrades,
    _trade_stats,
    apply_eb,
    check_min_round_trips,
    check_select,
    eb_best,
    eb_eligible,
    eb_order_key,
    eb_raw,
    eb_shrink,
    sample_fields,
)
from strategy.quant_model import (
    COMMON_PARAM_FIELDS,
    BaseStrategy,
    StrategyParams,
    check_close,
    check_execution,
    check_position_size,
    compute_metrics,
    exit_levels,
    position_path,
    position_returns,
    scale_exposure,
    strategy_class,
    strategy_from_params,
)

_OBJECTIVES = {"sharpe": "sharpe_ratio", "total_return": "total_return_pct"}


# ============================================================ Costi
def cost_sensitivity(
    strategy: BaseStrategy,
    data: pd.DataFrame,
    fee_multipliers: Sequence[float] = (1, 2, 3),
    slippage_bps: Sequence[float] = (0, 5),
    bars_per_year: int | None = None,
) -> dict:
    """
    Stesso backtest con costi diversi.

    Ogni scenario usa `fee_bps × moltiplicatore` come commissione e
    `slippage_bps` della strategia + quello dello scenario come slippage sul
    prezzo d'esecuzione (acquisti più cari, vendite più basse), non più sommato
    alla commissione. In ogni riga `slippage_bps` è quello dello scenario,
    `total_slippage_bps` quello davvero applicato (base + scenario) e
    `effective_cost_bps` = commissione + `total_slippage_bps`, per cambio di
    posizione. Senza stop le posizioni non cambiano con i costi, quindi il
    numero di trade resta lo stesso in tutti gli scenari. Con stop loss, take
    profit o trailing stop lo slippage sposta il prezzo d'ingresso eseguito e
    con lui i livelli d'uscita: cambiano soprattutto le uscite per motivo,
    mentre `num_trades` cambia al massimo di 1 (ogni tratto con segnale a 1 dà
    un BUY e, se chiuso, un SELL; solo l'ultimo trade può essere chiuso da uno
    stop in uno scenario e restare aperto in un altro).
    """
    base = strategy.params
    rows = []
    for slip in slippage_bps:
        for mult in fee_multipliers:
            if mult < 0 or slip < 0:
                raise ValueError("Moltiplicatori e slippage devono essere >= 0.")
            fee = base.fee_bps * mult
            slippage = float(getattr(base, "slippage_bps", 0.0)) + slip
            cost = fee + slippage
            variant = type(strategy)(replace(base, fee_bps=fee, slippage_bps=slippage))
            m = variant.backtest(data, bars_per_year=bars_per_year).metrics
            rows.append({
                "name": f"fee×{mult:g} + {slip:g} bps",
                "fee_multiplier": mult,
                "slippage_bps": slip,
                "total_slippage_bps": round(slippage, 4),
                "effective_cost_bps": round(cost, 4),
                **{k: m[k] for k in ("total_return_pct", "cagr_pct", "sharpe_ratio", "max_drawdown_pct",
                                     "num_trades", "buy_and_hold_return_pct", "bars_per_year")},
            })

    # Solo cambi di segno osservati tra scenari vicini, mai un pareggio interpolato.
    brackets = []
    for slip in sorted({r["slippage_bps"] for r in rows}):
        ordered = sorted((r for r in rows if r["slippage_bps"] == slip), key=lambda r: r["fee_multiplier"])
        for left, right in zip(ordered, ordered[1:]):
            a, b = left["total_return_pct"], right["total_return_pct"]
            if a * b <= 0 and a != b:
                brackets.append({"slippage_bps": slip,
                                 "fee_multiplier_interval": [left["fee_multiplier"], right["fee_multiplier"]]})
    return {
        "rows": rows,
        "break_even_brackets": brackets,
        "break_even_method": "observed_sign_change_only",
        "ranking": [r["name"] for r in sorted(rows, key=lambda r: r["total_return_pct"], reverse=True)],
    }


# ======================================================= Finestre
@dataclass
class WindowResult:
    returns: pd.Series        # rendimento della strategia per barra della finestra
    positions: pd.Series      # posizione detenuta per barra (0 alla prima barra)
    turnover: pd.Series       # cambi di posizione, compresa la liquidazione finale
    close: pd.Series
    asset_returns: pd.Series  # rendimento per barra del Buy & Hold della finestra (0 alla prima)
    prices: pd.Series         # prezzo d'esecuzione per barra (conta dove la posizione cambia)
    exit_slippage: float = 0.0  # slippage (frazione) sulla liquidazione di fine finestra
    exit_reason: dict = field(default_factory=dict)  # uscite protettive {barra: motivo}
    same_bar: dict = field(default_factory=dict)     # ingresso e uscita nella stessa barra {barra: prezzo d'ingresso}


def window_returns(strategy: BaseStrategy, data: pd.DataFrame, start: int, stop: int) -> WindowResult:
    """
    Rendimenti della strategia sulle barre `[start, stop)`.

    Gli indicatori usano lo storico dall'inizio dei dati (riscaldamento) ma
    **nessuna** barra da `stop` in poi. La finestra parte senza posizione e
    chiude la posizione al close dell'ultima barra, pagando i costi di entrambe
    le operazioni (come i fold di test di Vibe-Trading). Rendimenti e prezzi
    vengono da `position_returns`, la stessa formula del backtest: posizione in
    t = segnale di t-1, eseguito all'open di t (`execution="next_open"`) o al
    close di t-1 (`"close"`). `asset_returns` è il Buy & Hold della finestra
    con le stesse regole: compra sulla seconda barra (stessa esecuzione,
    commissione e slippage d'ingresso) e non vende.

    Con `position_size_pct` < 100 i rendimenti si calcolano al 100%,
    liquidazione finale compresa, e poi passano da `scale_exposure`: a ogni
    BUY si investe quella quota della cassa, senza ribilanciare, come nel
    backtest. Il Buy & Hold resta al 100%.

    Stop loss, take profit e trailing stop dei parametri valgono anche qui:
    la posizione viene da `position_path`, come nel backtest (`positions` è
    quella effettiva), e la liquidazione finale riguarda solo una posizione
    ancora aperta.
    """
    if not 0 <= start < stop <= len(data):
        raise ValueError(f"Finestra non valida: [{start}, {stop}) su {len(data)} barre.")
    p = strategy.params
    execution = check_execution(getattr(p, "execution", "next_open"))
    sig = strategy.generate_signals(data.iloc[:stop])
    if execution == "next_open" and "open" not in sig.columns:
        raise ValueError("Con execution='next_open' serve la colonna 'open'; senza open usa execution='close'.")
    held = sig["signal"].shift(1).fillna(0.0).astype(float).iloc[start:stop].copy()
    held.iloc[0] = 0.0
    close = sig["close"].iloc[start:stop]
    open_ = sig["open"].iloc[start:stop] if "open" in sig.columns else None
    slippage = float(getattr(p, "slippage_bps", 0.0))
    path = position_path(close, open_, held, p.fee_bps, execution, slippage,
                         high=sig["high"].iloc[start:stop] if "high" in sig.columns else None,
                         low=sig["low"].iloc[start:stop] if "low" in sig.columns else None, **exit_levels(p))
    returns, turnover, prices, held = path.returns, path.turnover.copy(), path.price, path.held
    entries = path.entries                     # prima della liquidazione, che tocca il turnover
    # Buy & Hold della finestra, come nel backtest: compra sulla seconda barra con la stessa
    # regola d'esecuzione, commissione e slippage d'ingresso, e non vende.
    bench_held = pd.Series(1.0, index=close.index)
    bench_held.iloc[0] = 0.0
    asset_ret, _, _ = position_returns(close, open_, bench_held, p.fee_bps, execution, slippage)
    # Liquidazione a fine finestra: vendita al close dell'ultima barra, con commissione e slippage.
    last = abs(held.iloc[-1])
    turnover.iloc[-1] += last
    returns.iloc[-1] = (1 + returns.iloc[-1]) * (1 - slippage / 10_000 * last) * (1 - p.fee_bps / 10_000 * last) - 1
    exposure = check_position_size(getattr(p, "position_size_pct", 100.0)) / 100
    if exposure != 1.0:
        returns = pd.Series(scale_exposure(returns.to_numpy(), entries, exposure), index=returns.index)
    return WindowResult(returns=returns, positions=held, turnover=turnover, close=close, asset_returns=asset_ret,
                        prices=prices, exit_slippage=slippage / 10_000, exit_reason=path.exit_reason,
                        same_bar=path.same_bar)


def _window_trades(w: WindowResult) -> pd.DataFrame:
    """
    Trade della finestra: una riga per ogni cambio della posizione detenuta,
    sulla barra d'esecuzione e al prezzo eseguito P_t (l'open della barra con
    `next_open`). La liquidazione di fine finestra avviene al close dell'ultima
    barra, meno lo slippage. `reason` è il motivo (`signal` o quello dell'uscita
    protettiva); un trade aperto e chiuso nella stessa barra dà BUY e SELL.
    """
    held = w.positions.to_numpy()
    prev = np.concatenate(([0.0], held[:-1]))
    prices = w.prices.to_numpy()
    rows = [(i, 0 if held[i] > prev[i] else 1, "BUY" if held[i] > prev[i] else "SELL", prices[i],
             w.exit_reason.get(i, "signal") if held[i] < prev[i] else "signal")
            for i in np.flatnonzero(held != prev)]
    for i, p_in in w.same_bar.items():
        rows += [(i, 0, "BUY", p_in, "signal"), (i, 1, "SELL", prices[i], w.exit_reason[i])]
    rows.sort(key=lambda r: (r[0], r[1]))
    rows = [(w.close.index[r[0]],) + r[2:] for r in rows]
    if held[-1] > 0:
        rows.append((w.close.index[-1], "SELL", w.close.iloc[-1] * (1 - w.exit_slippage), "signal"))
    idx = pd.DatetimeIndex([r[0] for r in rows], name=w.close.index.name)
    return pd.DataFrame({"side": [r[1] for r in rows], "price": [r[2] for r in rows],
                         "reason": [r[3] for r in rows]}, index=idx)


def _window_metrics(strategy: BaseStrategy, data: pd.DataFrame, start: int, stop: int,
                    bars_per_year: int | None) -> tuple[dict, pd.Series]:
    w = window_returns(strategy, data, start, stop)
    p = strategy.params
    equity = p.initial_capital * (1 + w.returns).cumprod()
    m = compute_metrics(
        strategy_returns=w.returns, asset_returns=w.asset_returns, equity=equity,
        trades=_window_trades(w), initial_capital=p.initial_capital, risk_free_rate=p.risk_free_rate,
        bars_per_year=bars_per_year, fee_bps=p.fee_bps, positions=w.positions,
    )
    return m, w


EB_NOTE = "I candidati vicini sono correlati: la correzione è un'indicazione, non è esatta"
SELECTION_NOTE = "Più candidati rendono più ottimista il punteggio di training: conta solo il test"


def _candidate_strategy(strategy_cls: type[BaseStrategy] | None, base, c: dict) -> BaseStrategy:
    """
    Strategia del candidato `c` (modifiche a `base`). Senza la chiave `"strategy"` è `strategy_cls`
    (se None, la strategia dei parametri di `base`) con `replace(base, **c)`: come è sempre stato. Con
    `"strategy": nome` (voce 76) è la classe registrata con quel nome (ValueError con l'elenco se sconosciuta),
    e il resto di `c` modifica i suoi parametri: da `base` se è già della sua dataclass, altrimenti da
    predefiniti più i campi comuni di `base` (capitale, costi, esecuzione, quota, uscite).
    """
    if "strategy" not in c:
        cls = strategy_cls if strategy_cls is not None else type(strategy_from_params(base))
        return cls(replace(base, **c))
    rest = {k: v for k, v in c.items() if k != "strategy"}
    cls = strategy_class(c["strategy"])
    if type(base) is cls.params_class:
        return cls(replace(base, **rest))
    return cls(cls.params_class(**{f: getattr(base, f) for f in COMMON_PARAM_FIELDS}, **rest))


def _eb_trades(strategy: BaseStrategy, window: WindowResult) -> tuple[int, float | None, float | None]:
    """(n, media, errore standard) dei trade chiusi della finestra, in punti percentuali (voce 95)."""
    return _trade_stats(_window_trades(window), None, strategy.params.fee_bps)


def _eb_block(info: dict, row: dict, test_avg_trade_pct: float | None) -> dict:
    """Blocco `eb` di un fold o dell'holdout: gruppo, scelto (grezzo, corretto, riduzione) e rendimento medio per trade del test."""
    e = row["eb"]
    return {"m_pct": info["m_pct"], "tau2": info["tau2"], "pool": info["pool"], "chosen_raw_pct": e["raw_pct"],
            "chosen_shrunk_pct": e["shrunk_pct"], "chosen_reduction_pct": e["reduction_pct"],
            "test_avg_trade_pct": test_avg_trade_pct, "note": EB_NOTE}


def _strategy_counts(names: Sequence[str], chosen: Sequence[str]) -> dict:
    """Quante volte è stata scelta ogni strategia dei candidati (nell'ordine in cui compaiono), anche zero."""
    return {n: sum(c == n for c in chosen) for n in dict.fromkeys(names)}


def _longest_warmup(strategy_cls: type[BaseStrategy] | None, base: StrategyParams,
                    candidates: list[dict]) -> tuple[int, dict]:
    """Riscaldamento più lungo tra i candidati e il candidato che lo ha (il primo a parità)."""
    warmups = [int(_candidate_strategy(strategy_cls, base, c).warmup_bars()) for c in candidates]
    i = int(np.argmax(warmups))
    return warmups[i], candidates[i]


# ===================================================== Walk-forward
def walk_forward(
    strategy_cls: type[BaseStrategy] | None,
    data: pd.DataFrame,
    candidates: Iterable[dict],
    train_bars: int,
    test_bars: int,
    holdout_bars: int = 0,
    max_folds: int = 5,
    objective: str = "sharpe",
    training: str = "rolling",
    base_params: StrategyParams | None = None,
    bars_per_year: int | None = None,
    *,
    min_round_trips: int = 0,
    select: str = "score",
) -> dict:
    """
    Scelta dei parametri sul training, poi test fuori campione con parametri congelati.

    `strategy_cls` può essere None: la strategia è quella dei parametri di `base_params`. Un candidato può
    avere la chiave `"strategy"` (nome registrato, voce 76): allora ogni fold sceglie anche la strategia, con i
    suoi parametri predefiniti più i campi comuni di `base_params` (il riscaldamento è il più lungo tra le
    strategie). Solo in quel caso ogni fold ha `chosen_strategy` e la risposta `strategy_counts` (fold vinti da
    ciascuna strategia), `candidates_count` e `selection_note`; senza la chiave nulla cambia.

    `min_round_trips` (voce 88, 0 = spento, al massimo 500): in ogni fold le combinazioni con meno trade
    chiusi sul training sono `excluded` (con `excluded_reason`), restano nell'elenco e non possono essere
    scelte; vince la migliore delle altre. Se in un fold nessuna combinazione raggiunge la soglia,
    `NotEnoughTrades` ferma tutto il walk-forward (nessun test). Ogni riga di training ha `round_trips` e
    `sample_warning` (meno di 30 trade chiusi); la scelta resta solo sul training.

    `select` (voce 95): "score" (predefinito) sceglie per punteggio; "eb" sceglie, tra le combinazioni non
    escluse con almeno 2 trade chiusi e deviazione per trade > 0, quella con il rendimento medio per trade
    corretto più alto (`eb_shrink` sui trade chiusi del training di quel fold; a parità la prima). Con "eb" la
    scelta segue il rendimento medio per trade, non lo Sharpe: il punteggio resta in ogni riga. Ogni riga di
    training ha `eb` (grezzo, errore standard, corretto, riduzione, n; None se n < 2 o deviazione 0), ogni fold il
    blocco `eb` (`m_pct`, `tau2`, `pool`, grezzo/corretto/riduzione dello scelto, `test_avg_trade_pct` del test
    del fold, `note`) e la risposta `select`. Nessuna combinazione nel gruppo: `NotEnoughTrades` (almeno
    max(min_round_trips, 2) trade chiusi). Senza "eb" niente di tutto questo.

    Come in `holdout_validation`, in ogni fold tutti i candidati si valutano sullo
    stesso tratto del training, da `training_evaluated_from`: max(inizio del
    training, barra in cui è pronto il candidato con il riscaldamento più lungo,
    `warmup_bars()`). Gli indicatori usano lo storico precedente, che non entra
    nelle metriche: le finestre lunghe non pagano barre piatte di riscaldamento.
    Cambia qualcosa in ogni fold il cui training parte prima che sia pronto il
    candidato più lento e, con `training="expanding"` (training sempre dalla barra
    0), in tutti i fold; un fold «rolling» che parte dopo resta com'era. Se in un
    training restano meno di 2 barre valutabili è un errore. `training_start` resta
    l'inizio dei dati del training; il test non cambia.

    `candidates` è un elenco di modifiche a `base_params` (es. `{"short_window": 10,
    "long_window": 50}`). Per ogni fold vince il candidato con il punteggio migliore
    (`objective`) sul training; a parità vince il primo dell'elenco. Il periodo di
    test non partecipa mai alla scelta. Con `holdout_bars > 0` le ultime barre sono
    il periodo finale: nessun fold le usa, e lo si valuta una sola volta alla fine
    con parametri scelti sulle barre che lo precedono.
    """
    if objective not in _OBJECTIVES:
        raise ValueError(f"objective deve essere uno di {sorted(_OBJECTIVES)}")
    if training not in {"rolling", "expanding"}:
        raise ValueError("training deve essere 'rolling' o 'expanding'")
    if min(train_bars, test_bars) <= 0 or holdout_bars < 0 or max_folds < 1:
        raise ValueError("train_bars e test_bars devono essere > 0, holdout_bars >= 0, max_folds >= 1.")
    min_round_trips = check_min_round_trips(min_round_trips)
    check_select(select)
    candidates = [dict(c) for c in candidates]
    if not candidates:
        raise ValueError("Serve almeno un candidato.")
    base = base_params or StrategyParams()
    for c in candidates:                     # parametri non validi: errore subito
        _candidate_strategy(strategy_cls, base, c)
    multi = any("strategy" in c for c in candidates)

    n = len(data)
    limit = n - holdout_bars
    if limit < train_bars + test_bars:
        raise ValueError("Troppe poche barre per training, test e periodo finale riservato.")
    boundaries = list(range(train_bars, limit - test_bars + 1, test_bars))[:max_folds]
    key = _OBJECTIVES[objective]
    idx = data.index
    fmt = time_formatter(idx)        # solo la data con barre giornaliere, data e ora in intraday
    warmup, slowest = _longest_warmup(strategy_cls, base, candidates)

    def fit_and_test(boundary: int, end: int) -> tuple[dict, WindowResult]:
        start = 0 if training == "expanding" else boundary - train_bars
        first = max(start, warmup)               # stesso tratto valutato per tutti i candidati
        if boundary - first < 2:
            left = max(boundary - first, 0)
            raise ValueError(f"Il candidato {slowest} non è valutabile sul training {fmt(idx[start])} – "
                             f"{fmt(idx[boundary - 1])} ({boundary - start} barre): riscaldamento di {warmup} "
                             f"barre, ne resta{'' if left == 1 else 'no'} {left} da valutare "
                             f"(servono almeno 2); aumenta train_bars o togli le finestre più lunghe.")
        results = []
        for c in candidates:
            candidate = _candidate_strategy(strategy_cls, base, c)
            m, window = _window_metrics(candidate, data, first, boundary, bars_per_year)
            score = m[key]
            if score is None or not np.isfinite(score):
                raise ValueError(f"Il candidato {c} non ha un punteggio finito sul training.")
            results.append({"parameters": c, "score": score,
                            "metrics": {k: m[k] for k in ("total_return_pct", "sharpe_ratio",
                                                          "max_drawdown_pct", "num_trades", "round_trips")},
                            **sample_fields(int(m["round_trips"]), min_round_trips),
                            **({"eb": eb_raw(_eb_trades(candidate, window))} if select == "eb" else {})})
        pool = [i for i, r in enumerate(results) if not r.get("excluded")]
        if not pool:
            raise NotEnoughTrades(NOT_ENOUGH_TRADES.format(n=min_round_trips))
        eb_info = None
        if select == "eb":
            eb_info = apply_eb(results)
            if eb_info is None:
                raise NotEnoughTrades(NOT_ENOUGH_TRADES.format(n=max(min_round_trips, EB_MIN_TRADES)))
            picked = eb_best(results)                                   # il primo vince a parità
        else:
            picked = max(pool, key=lambda i: results[i]["score"])       # il primo vince a parità
        chosen = results[picked]["parameters"]
        chosen_strategy = _candidate_strategy(strategy_cls, base, chosen)
        test_m, test_w = _window_metrics(chosen_strategy, data, boundary, end, bars_per_year)
        return {
            "training_start": fmt(idx[start]), "training_evaluated_from": fmt(idx[first]),
            "training_end": fmt(idx[boundary - 1]), "test_start": fmt(idx[boundary]), "test_end": fmt(idx[end - 1]),
            "training": results, "chosen": chosen,
            **({"chosen_strategy": chosen_strategy.name} if multi else {}),
            **({"eb": _eb_block(eb_info, results[picked], _eb_trades(chosen_strategy, test_w)[1])} if eb_info else {}),
            "test": {k: test_m[k] for k in ("total_return_pct", "cagr_pct", "sharpe_ratio",
                                            "max_drawdown_pct", "num_trades", "buy_and_hold_return_pct")},
        }, test_w

    folds, oos, oos_asset = [], [], []
    for number, boundary in enumerate(boundaries, 1):
        fold, w = fit_and_test(boundary, boundary + test_bars)
        folds.append({"fold": number, **fold})
        oos.append(w.returns)
        oos_asset.append(w.asset_returns)
    holdout = fit_and_test(limit, n)[0] if holdout_bars else None

    # Buy & Hold sulle stesse finestre di test, concatenate come la strategia.
    combined = pd.concat(oos)
    equity = base.initial_capital * (1 + combined).cumprod()
    oos_m = compute_metrics(combined, pd.concat(oos_asset), equity, pd.DataFrame(columns=["side", "price"]),
                            base.initial_capital, base.risk_free_rate, bars_per_year=bars_per_year)
    return {
        "mode": "locked" if holdout_bars else "strict",
        "objective": objective,
        "training": training,
        "base_params": asdict(base),
        "folds": folds,
        "oos": {k: oos_m[k] for k in ("bars", "total_return_pct", "cagr_pct", "sharpe_ratio", "max_drawdown_pct",
                                      "buy_and_hold_return_pct")},
        "holdout": holdout,
        **({"select": "eb"} if select == "eb" else {}),
        **({"strategy_counts": _strategy_counts([_candidate_strategy(strategy_cls, base, c).name for c in candidates],
                                                [f["chosen_strategy"] for f in folds]),
            "candidates_count": len(candidates), "selection_note": SELECTION_NOTE} if multi else {}),
    }


# ============================================ Validazione fuori campione
# Intervalli di normalizzazione dei rapporti in Jesse (fitness.py, vedi jesse_score).
_JESSE_RATIOS = {"sharpe": ("sharpe_ratio", 5.0), "sortino": ("sortino_ratio", 15.0),
                 "calmar": ("calmar_ratio", 30.0)}
_JESSE_FLOOR = 0.0001
_HOLDOUT_KEYS = ("bars", "total_return_pct", "cagr_pct", "sharpe_ratio", "sortino_ratio", "calmar_ratio",
                 "max_drawdown_pct", "round_trips", "num_trades", "buy_and_hold_return_pct")


def jesse_score(metrics: dict, optimal_trades: int = 30, ratio: str = "sharpe") -> float:
    """
    Punteggio di ottimizzazione di Jesse, scritto da zero dalla sua definizione.

    Fonte: Jesse (MIT, Copyright (c) 2020 Jesse.Trade), `jesse/modes/optimize_mode/
    fitness.py`, funzione `get_fitness`, letta al commit 54f9922 (30/11/2026), e
    `jesse.helpers.normalize`; https://github.com/jesse-ai/jesse. Codice non copiato.
    Con T = trade chiusi del periodo (`round_trips`):

    * T <= 5 → 0.0001 (combinazione non utilizzabile);
    * rapporto <= 0, mancante o non finito (anche +inf) → 0.0001. Jesse scarta solo
      il rapporto < 0; qui anche lo 0, perché `compute_metrics` arrotonda lo Sharpe a
      3 decimali e uno Sharpe di −0,0004 arriverebbe come −0.0 (o 0.0) e prenderebbe
      0,5 / 5,5 × fattore dei trade invece del minimo;
    * altrimenti min(log10(T) / log10(optimal_trades), 1) × (rapporto + 0.5) / (max + 0.5),
      con max = 5 per lo Sharpe, 15 per il Sortino, 30 per il Calmar (come Jesse il
      rapporto normalizzato non è tagliato a 1: oltre max il punteggio supera 1).

    `optimal_trades` è il numero di trade atteso nel periodo di training (Jesse
    consiglia di non tenerlo basso); deve essere > 1. Omega, Serenity e le
    versioni «smart» di Jesse non ci sono perché QTS non calcola quei rapporti.
    """
    if ratio not in _JESSE_RATIOS:
        raise ValueError(f"ratio deve essere uno di {sorted(_JESSE_RATIOS)}.")
    if optimal_trades <= 1:
        raise ValueError("optimal_trades deve essere > 1 (log10(1) = 0).")
    trades = int(metrics.get("round_trips") or 0)
    if trades <= 5:
        return _JESSE_FLOOR
    key, top = _JESSE_RATIOS[ratio]
    value = metrics.get(key)
    if value is None or not np.isfinite(value) or value <= 0:
        return _JESSE_FLOOR
    trades_factor = min(np.log10(trades) / np.log10(optimal_trades), 1.0)
    return float(trades_factor * (value + 0.5) / (top + 0.5))


def _degradation(train_sharpe: float | None, test_sharpe: float | None,
                 threshold: float) -> tuple[bool, str | None]:
    """
    Il risultato fuori campione è da non fidarsi? `(degraded, motivo)`, in quest'ordine:

    * `training_not_positive`: Sharpe di training <= 0 (o mancante). La scelta era già
      debole: nessun confronto con il test, che con valori vicini a 0 sarebbe instabile
      (−0,001 → −0,002 peggiora, −0,002 → −0,001 no) e farebbe passare per «superato»
      un test negativo appena meno peggio del training;
    * `test_not_available`: Sharpe di test mancante o non finito;
    * `sign_change`: Sharpe di test <= 0 con training positivo;
    * `below_threshold`: Sharpe di test < soglia × Sharpe di training.
    """
    if train_sharpe is None or not np.isfinite(train_sharpe) or train_sharpe <= 0:
        return True, "training_not_positive"
    if test_sharpe is None or not np.isfinite(test_sharpe):
        return True, "test_not_available"
    if test_sharpe <= 0:
        return True, "sign_change"
    if test_sharpe < threshold * train_sharpe:
        return True, "below_threshold"
    return False, None


_HOLDOUT_METHODS = ("grid", "genetic")
_GENETIC_FIXED = {"elite": 2, "tournament": 3, "mutation_rate": 0.2}     # passati a genetic_search
NO_GENETIC_COMBINATION = ("Nessuna combinazione: con method=genetic serve corta minima < lunga massima "
                          "(short_windows e long_windows).")
NO_GENETIC_VALID = ("Nessuna combinazione valida trovata dalla ricerca genetica: allarga gli intervalli di "
                    "short_windows e long_windows (serve corta < lunga) o cambia seed.")


def holdout_validation(
    strategy_cls: type[BaseStrategy] | None,
    data: pd.DataFrame,
    candidates: Iterable[dict] | None,
    train_frac: float = 0.7,
    objective: str = "jesse",
    base_params: StrategyParams | None = None,
    degrade_threshold: float = 0.5,
    optimal_trades: int = 30,
    jesse_ratio: str = "sharpe",
    bars_per_year: int | None = None,
    *,
    method: str = "grid",
    space: dict | None = None,
    seed: int = 0,
    population: int = 16,
    generations: int = 10,
    shown: int = 20,
    min_round_trips: int = 0,
    select: str = "score",
) -> dict:
    """
    Scelta dei parametri sul training, verifica sul test con parametri congelati
    (punto 16 del Piano, come l'ottimizzazione di Jesse: periodo di training e
    periodo di testing).

    Le prime `round(len(data) · train_frac)` barre sono il training, le altre il
    test. Ogni candidato (modifiche a `base_params`) è valutato **solo** sul
    training con `_window_metrics` (parte senza posizione e liquida alla fine,
    come le finestre del walk-forward); vince il punteggio più alto
    (`objective`: "jesse" con `jesse_score`, "sharpe" o "total_return"), a parità
    il primo dell'elenco. Il test non partecipa alla scelta: gli indicatori del
    test usano lo storico del training come riscaldamento, mai il contrario.

    Tutti i candidati si valutano sullo stesso tratto del training, da
    `split["training_evaluated_from"]`: la barra in cui è pronto il candidato con il
    riscaldamento più lungo (`warmup_bars()`). Gli indicatori usano lo storico
    precedente, che non entra nelle metriche: le finestre lunghe non pagano barre
    piatte di riscaldamento. Il test non cambia.

    Ogni candidato ha `usable`, che dipende dall'obiettivo: con "jesse" punteggio
    sopra il minimo 0.0001 (più di 5 trade e rapporto > 0), con "sharpe" Sharpe di
    training > 0, con "total_return" rendimento di training > 0 con almeno un trade
    chiuso. `usable` del risultato è quello del candidato scelto, falso solo quando
    nessuno è utilizzabile (`usable_candidates` li conta): la scelta c'è comunque, ma
    non va usata. `chosen_reason`: "best_score" se il punteggio migliore è di un solo
    candidato; a parità vince il primo dell'elenco, "tie_first_by_order" tra candidati
    utilizzabili, "first_by_order" quando nessuno lo è (con "jesse", tutti al minimo).

    `degraded` dice quando non fidarsi del risultato (vedi `_degradation`): Sharpe di
    training <= 0, Sharpe di test mancante, Sharpe di test <= 0 o sotto
    `degrade_threshold` × quello di training; `degrade_reason` dice quale.

    Un solo split non basta a fidarsi, e rilanciarlo con altri candidati dopo
    aver visto il test equivale a scegliere sul test: per più periodi usa
    `walk_forward` con `holdout_bars`. Date dello split come nel backtest
    (`metrics.time_formatter`).

    `method="grid"` (predefinito) è quanto sopra; la risposta dice `"method": "grid"` e
    `"genetic": None`. Con `method="genetic"` (giro 6, voce 16) i candidati non si
    elencano (`candidates` vuoto o None) e la scelta la fa
    `optimization.genetic_search` nello spazio `space` ({nome: (minimo, massimo)}), con
    `population` individui per `generations` generazioni e seme `seed` (al massimo
    population × (generations + 1) valutazioni). La ricerca riceve solo il training
    (`data.iloc[:split]`) e ogni combinazione è valutata come i candidati della griglia,
    con `_window_metrics` sullo stesso tratto del training, dopo il riscaldamento più
    lungo degli angoli validi di `space` (`optimization.space_extremes`; nessun angolo
    valido → ValueError). Le combinazioni non valide (es. corta >= lunga) o con punteggio
    non finito si scartano. `chosen` è la migliore trovata; a parità di punteggio vince
    la prima combinazione valutata (`chosen_reason` come sopra, con l'ordine di
    valutazione al posto di quello dell'elenco). `candidates` ha prima la scelta
    (`chosen_index` = 0), poi le altre valide dal punteggio più alto (a parità
    nell'ordine di valutazione), al massimo `shown`; `usable_candidates` e
    `chosen_reason` contano tutte le valide. Il test non cambia: parametri congelati
    sulle barre dopo lo split. Il blocco `genetic` riporta seme, popolazione,
    generazioni, elite, torneo, mutazione, `space` come [minimo, massimo], `history`
    (miglior punteggio dopo ogni generazione, None finché nessuna combinazione valida
    è stata trovata; con l'elitismo poi non scende), `evaluations` (combinazioni
    provate), `valid` (quelle valide) e `shown` (righe in `candidates`). Se in tutta
    la ricerca non c'è nessuna combinazione valida: ValueError `NO_GENETIC_VALID`.

    `strategy_cls` può essere None (la strategia dei parametri di `base_params`). Un candidato della griglia può
    avere la chiave `"strategy"` (voce 76, vedi `_candidate_strategy`): la scelta è anche tra strategie, a
    parità vince il primo dell'elenco e il test non partecipa. Solo in quel caso la risposta ha
    `chosen_strategy`, `strategy_counts` (la strategia scelta vale 1, le altre 0) e `selection_note`.

    `min_round_trips` (voce 88, 0 = spento, al massimo 500, solo parola chiave): ogni riga ha
    `sample_warning` (meno di 30 trade chiusi sul training); con soglia > 0 le righe con meno trade
    chiusi sul training hanno `excluded` (e `excluded_reason`), restano nell'elenco, non possono essere
    scelte e non contano per `usable_candidates` né per `chosen_reason`; la risposta riporta
    `min_round_trips`. Nessuna riga che la raggiunge: `NotEnoughTrades` (un `ValueError`). Con il
    genetico le escluse valgono −∞ nella selezione e in `candidates` vanno dopo le altre. La soglia
    conta solo i trade del training.

    `select` (voce 95, solo parola chiave): "score" (predefinito) è la scelta di sempre; "eb" sceglie, tra le
    righe non escluse con almeno 2 trade chiusi sul training e deviazione per trade > 0, quella con il
    rendimento medio per trade corretto più alto (`eb_shrink`, Empirical Bayes; a parità la prima). Con
    il genetico la ricerca resta quella col punteggio di sempre e la correzione sceglie tra tutte le
    combinazioni valide valutate; `candidates` ha prima la scelta, poi le altre dal valore corretto più alto.
    Con "eb" la scelta segue il rendimento medio per trade, non Jesse né lo Sharpe: `usable`, `degraded` e il
    resto restano quelli del candidato scelto, `chosen_reason` è "eb_best" o "eb_tie_first_by_order". Ogni
    riga ha `eb` (`raw_pct`, `std_error_pct`, `shrunk_pct`, `reduction_pct`, `n`; None con n < 2 o
    deviazione 0) e la risposta `select` e il blocco `eb` (`m_pct`, `tau2`, `pool`, grezzo, corretto e riduzione
    dello scelto, `test_avg_trade_pct` = rendimento medio per trade nel test, `note`). Nessuna riga nel gruppo:
    `NotEnoughTrades` (almeno max(min_round_trips, 2) trade chiusi). Senza "eb" niente di tutto questo.
    """
    if method not in _HOLDOUT_METHODS:
        raise ValueError(f"method deve essere uno di {', '.join(_HOLDOUT_METHODS)}.")
    if objective not in ("jesse", *_OBJECTIVES):
        raise ValueError(f"objective deve essere uno di {sorted(('jesse', *_OBJECTIVES))}")
    if not 0 < train_frac < 1:
        raise ValueError("train_frac deve essere tra 0 e 1 esclusi.")
    if not 0 <= degrade_threshold <= 1:
        raise ValueError("degrade_threshold deve essere tra 0 e 1.")
    if objective == "jesse":
        jesse_score({}, optimal_trades, jesse_ratio)          # valida optimal_trades e ratio
    min_round_trips = check_min_round_trips(min_round_trips)
    check_select(select)
    genetic = method == "genetic"
    candidates = [dict(c) for c in candidates] if candidates is not None else []
    base = base_params or StrategyParams()
    if genetic:
        if space is None:
            raise ValueError("Con method=genetic serve space ({nome: (minimo, massimo)}).")
        if candidates:
            raise ValueError("Con method=genetic i candidati non si elencano: candidates deve essere vuoto o None.")
        if not 1 <= shown:
            raise ValueError("shown deve essere almeno 1.")
        unknown = [k for k in space if k not in {f.name for f in fields(base)}]
        if unknown:
            raise ValueError(f"space: parametri sconosciuti {unknown}.")
        from strategy import optimization

        corners = []
        for c in optimization.space_extremes(space, base):
            try:
                replace(base, **c)
            except (ValueError, TypeError):
                continue                                       # angolo non valido (es. corta >= lunga)
            corners.append(c)
        if not corners:
            raise ValueError(NO_GENETIC_COMBINATION)
    else:
        if not candidates:
            raise ValueError("Serve almeno un candidato.")
        for c in candidates:                                   # parametri non validi: errore subito
            _candidate_strategy(strategy_cls, base, c)
    multi = any("strategy" in c for c in candidates)
    n = len(data)
    split = round(n * train_frac)
    if split < 2 or n - split < 2:
        raise ValueError("Training e test devono avere almeno 2 barre ciascuno.")
    warmup, slowest = _longest_warmup(strategy_cls, base, corners if genetic else candidates)
    if split - warmup < 2:
        who = "L'angolo dello spazio" if genetic else "Il candidato"
        raise ValueError(f"{who} {slowest} non è valutabile sul training ({split} barre su {n}, "
                         f"train_frac={train_frac}): riscaldamento di {warmup} barre.")

    def subset(m: dict) -> dict:
        return {k: m.get(k) for k in _HOLDOUT_KEYS}

    def usable(m: dict, value: float) -> bool:
        if objective == "jesse":
            return value > _JESSE_FLOOR
        if objective == "sharpe":
            return value > 0
        return value > 0 and (m.get("round_trips") or 0) >= 1     # total_return

    def raw_score(m: dict) -> float | None:
        if objective == "jesse":
            return jesse_score(m, optimal_trades, jesse_ratio)
        value = m[_OBJECTIVES[objective]]
        return float(value) if value is not None and np.isfinite(value) else None

    def score(m: dict) -> float:
        value = raw_score(m)
        if value is None:
            raise ValueError("Un candidato non ha un punteggio finito sul training.")
        return value

    def training_metrics(c: dict, strategy: BaseStrategy) -> tuple[dict, WindowResult]:
        try:
            return _window_metrics(strategy, data, warmup, split, bars_per_year)
        except ValueError as exc:
            raise ValueError(f"Il candidato {c} non è valutabile sul training ({split} barre "
                             f"su {n}, train_frac={train_frac}): {exc}") from exc

    ga_block = None
    if genetic:
        evaluated: list[dict] = []                             # righe valide, nell'ordine di valutazione

        def evaluate(p: dict) -> dict | None:
            try:
                strategy = _candidate_strategy(strategy_cls, base, p)
            except (ValueError, TypeError):
                return None                                    # combinazione non valida, come negli angoli
            m, window = training_metrics(p, strategy)          # solo le barre [warmup, split)
            value = raw_score(m)
            if value is None or not np.isfinite(value):
                return None
            row = {"parameters": dict(p), "score": value, "usable": usable(m, value), "training": subset(m),
                   **sample_fields(int(m["round_trips"]), min_round_trips),
                   **({"eb": eb_raw(_eb_trades(strategy, window))} if select == "eb" else {})}
            evaluated.append(row)
            return row

        try:
            ga = optimization.genetic_search(strategy_cls, data.iloc[:split], space, base, population=population,
                                             generations=generations, seed=seed, evaluate=evaluate,
                                             min_round_trips=min_round_trips, select=select, **_GENETIC_FIXED)
        except optimization.NoValidCombination:
            raise ValueError(NO_GENETIC_VALID) from None
        top = ga["best"]
        eb_info = ga.get("eb")
        rest = (r for r in evaluated if r is not top)
        others = (sorted(rest, key=eb_order_key) if select == "eb" else
                  sorted(rest, key=lambda r: r["score"], reverse=True) if not min_round_trips else
                  sorted(rest, key=lambda r: (r["excluded"], -r["score"])))
        everything = [top] + others                            # `sorted` è stabile: a parità, l'ordine di valutazione
        rows = everything[:shown]
        best = 0
        chosen = top["parameters"]
        ga_block = {"seed": seed, "population": population, "generations": generations, **_GENETIC_FIXED,
                    "space": {k: [v[0], v[1]] for k, v in space.items()},
                    # −∞ (nessuna valida fino a quella generazione) non è JSON: None.
                    "history": [h if np.isfinite(h) else None for h in ga["history"]],
                    "evaluations": ga["evaluations"], "valid": len(evaluated), "shown": len(rows)}
    else:
        rows = []
        for c in candidates:
            candidate = _candidate_strategy(strategy_cls, base, c)
            m, window = training_metrics(c, candidate)
            value = score(m)
            rows.append({"parameters": c, "score": value, "usable": usable(m, value), "training": subset(m),
                         **sample_fields(int(m["round_trips"]), min_round_trips),
                         **({"eb": eb_raw(_eb_trades(candidate, window))} if select == "eb" else {})})
        everything = rows
        eligible = [i for i, r in enumerate(rows) if not r.get("excluded")]
        if not eligible:
            raise NotEnoughTrades(NOT_ENOUGH_TRADES.format(n=min_round_trips))
        if select == "eb":
            eb_info = apply_eb(rows)
            if eb_info is None:
                raise NotEnoughTrades(NOT_ENOUGH_TRADES.format(n=max(min_round_trips, EB_MIN_TRADES)))
            best = eb_best(rows)                                         # il primo vince a parità
        else:
            best = max(eligible, key=lambda i: rows[i]["score"])         # il primo vince a parità
        chosen = candidates[best]
    everything = [r for r in everything if not r.get("excluded")]        # solo chi può essere scelto
    usable_count = sum(r["usable"] for r in everything)
    if select == "eb":
        top = rows[best]["eb"]["shrunk_pct"]
        tied = sum(r["eb"]["shrunk_pct"] == top for r in everything if eb_eligible(r))
        chosen_reason = "eb_best" if tied == 1 else "eb_tie_first_by_order"
    elif sum(r["score"] == rows[best]["score"] for r in everything) == 1:
        chosen_reason = "best_score"
    else:
        chosen_reason = "tie_first_by_order" if rows[best]["usable"] else "first_by_order"
    chosen_strategy = _candidate_strategy(strategy_cls, base, chosen)
    test_m, test_w = _window_metrics(chosen_strategy, data, split, n, bars_per_year)
    train, test = rows[best]["training"], subset(test_m)
    degraded, reason = _degradation(train["sharpe_ratio"], test["sharpe_ratio"], degrade_threshold)
    idx = data.index
    fmt = time_formatter(idx)
    return {
        "method": method,
        "objective": objective,
        **({"optimal_trades": optimal_trades, "jesse_ratio": jesse_ratio} if objective == "jesse" else {}),
        "split": {"train_start": fmt(idx[0]), "training_evaluated_from": fmt(idx[warmup]),
                  "train_end": fmt(idx[split - 1]), "test_start": fmt(idx[split]), "test_end": fmt(idx[-1]),
                  "train_bars": split, "training_evaluated_bars": split - warmup, "test_bars": n - split},
        "base_params": asdict(base),
        "candidates": rows,
        "usable": rows[best]["usable"],
        "usable_candidates": usable_count,
        "chosen_index": best,
        "chosen_reason": chosen_reason,
        "chosen": chosen,
        "training": train,
        "test": test,
        "degraded": degraded,
        "degrade_reason": reason,
        "degrade_threshold": degrade_threshold,
        "genetic": ga_block,
        **({"min_round_trips": min_round_trips} if min_round_trips else {}),
        **({"select": "eb", "eb": _eb_block(eb_info, rows[best], _eb_trades(chosen_strategy, test_w)[1])}
           if select == "eb" else {}),
        **({"chosen_strategy": chosen_strategy.name,
            "strategy_counts": _strategy_counts([_candidate_strategy(strategy_cls, base, c).name for c in candidates],
                                                [chosen_strategy.name]),
            "selection_note": SELECTION_NOTE} if multi else {}),
    }


# =================================================== Studio del segnale
def _fragility(values: np.ndarray) -> float | None:
    """
    Fragility come in `metrics.round_trip_stats`, su rendimenti in frazioni: con g =
    mediana dei guadagni, perdite di coda quelle con |perdita| >= 3·g; fragility =
    (perdita di coda massima / g) × (n° perdite di coda / n). 0 senza perdite di coda,
    None senza guadagni.
    """
    wins = values[values > 0]
    if not len(wins):
        return None
    g = float(np.median(wins))
    tail = np.abs(values[values < 0])
    tail = tail[tail >= 3 * g - 1e-12]       # stesso margine di round_trip_stats
    return float(tail.max() / g * len(tail) / len(values)) if len(tail) else 0.0


def _pct(value) -> float | None:
    """Frazione → punti percentuali a 4 decimali; + 0.0 trasforma −0.0 in 0.0."""
    return round(float(value) * 100, 4) + 0.0 if value is not None else None


def signal_study(strategy: BaseStrategy, data: pd.DataFrame, horizons: Sequence[int] = (1, 5, 20),
                 entry: str = "close") -> dict:
    """
    Valore del solo segnale d'ingresso: rendimento a orizzonte fisso dopo ogni
    passaggio del segnale da 0 a 1, indipendentemente da quando la strategia
    uscirebbe (punto 34 del Piano; logica dal backtest dei segnali di TradeTracer).

    **Misura la qualità del segnale, non un rendimento ottenibile**: niente
    commissioni, slippage, uscite né sovrapposizione tra eventi.

    Eventi: passaggi veri del segnale da 0 a 1, cioè barre t > `strategy.warmup_bars()`
    con segnale 1 in t e 0 in t − 1, entrambe barre valide. Un segnale già a 1 sulla
    prima barra valida (t = warmup) non è un evento: il segnale prima non è definito e
    non c'è un incrocio osservato (il backtest invece comprerebbe sulla barra dopo).
    Esito a h barre:
    * `entry="close"` (predefinito): close(t + h) / close(t) − 1;
    * `entry="next_open"`: close(t + h) / open(t + 1) − 1, come l'ordine del
      backtest; se l'open di t + 1 manca (NaN, infinito o <= 0) si usa close(t),
      la stessa ricaduta del backtest.
    Gli eventi con t + h oltre l'ultima barra restano fuori da quell'orizzonte
    (`excluded_events`; nel singolo evento l'esito è None).

    Per ogni orizzonte: numero di eventi, % positivi, media, mediana, peggiore
    (in punti percentuali) e `fragility_ratio` (stessa definizione di
    `metrics.round_trip_stats`). `baseline` è lo stesso esito calcolato da
    **tutte** le barre valide (t da `warmup_bars` all'ultima con t + h nei dati,
    eventi compresi); `excess_mean_pct` = media degli eventi − media della baseline.

    Il segnale si calcola una volta su tutti i dati con `generate_signals`: è
    lecito perché `assert_no_lookahead` (test_lookahead.py) garantisce che il
    segnale in t non cambi troncando i dati dopo t, quindi l'evento in t è
    deciso solo con dati fino a t (test_signal_study lo verifica anche qui).
    """
    if entry not in ("close", "next_open"):
        raise ValueError("entry deve essere 'close' o 'next_open'.")
    hs = list(horizons)
    if not hs or any(isinstance(h, bool) or not isinstance(h, (int, np.integer)) or h < 1 for h in hs):
        raise ValueError("horizons deve contenere interi >= 1.")
    if len(set(hs)) != len(hs):
        raise ValueError("horizons non deve avere ripetizioni.")
    if entry == "next_open" and "open" not in data.columns:
        raise ValueError("Con entry='next_open' serve la colonna 'open'.")

    sig = strategy.generate_signals(data)
    n = len(sig)
    warmup = int(strategy.warmup_bars())
    close = sig["close"].to_numpy(dtype=float)
    # Close non finiti o <= 0 darebbero NaN (JSON non valido) o esiti falsati: errore come nel backtest.
    check_close(close[warmup:], sig.index[warmup:])
    signal = sig["signal"].to_numpy(dtype=float)
    prev = np.concatenate(([0.0], signal[:-1]))
    events = np.flatnonzero((signal == 1) & (prev == 0))
    events = events[events > warmup]                   # solo passaggi tra due barre valide

    if entry == "close":
        base = close
    else:
        nxt = np.full(n, np.nan)
        nxt[:-1] = sig["open"].to_numpy(dtype=float)[1:]
        with np.errstate(invalid="ignore"):
            missing = ~(np.isfinite(nxt) & (nxt > 0))
        base = np.where(missing, close, nxt)           # prezzo d'ingresso per un segnale in t

    fmt = time_formatter(sig.index)
    per_event = {int(t): {} for t in events}
    rows = []
    for h in hs:
        h = int(h)
        valid = np.arange(warmup, max(warmup, n - h))           # t con t + h nei dati
        outcome = close[valid + h] / base[valid] - 1 if len(valid) else np.empty(0)
        ok = events[events + h < n]
        ev = close[ok + h] / base[ok] - 1
        for t in events:
            per_event[int(t)][str(h)] = None
        for t, r in zip(ok, ev):
            per_event[int(t)][str(h)] = _pct(r)
        base_mean = float(outcome.mean()) if len(outcome) else None
        mean = float(ev.mean()) if len(ev) else None
        rows.append({
            "horizon": h,
            "events": len(ev),
            "excluded_events": int(len(events) - len(ev)),
            "positive_pct": round(float((ev > 0).mean()) * 100, 2) if len(ev) else None,
            "mean_pct": _pct(mean),
            "median_pct": _pct(np.median(ev)) if len(ev) else None,
            "worst_pct": _pct(ev.min()) if len(ev) else None,
            "fragility_ratio": round(f, 4) if len(ev) and (f := _fragility(ev)) is not None else None,
            "baseline": {
                "bars": len(outcome),
                "positive_pct": round(float((outcome > 0).mean()) * 100, 2) if len(outcome) else None,
                "mean_pct": _pct(base_mean),
                "median_pct": _pct(np.median(outcome)) if len(outcome) else None,
            },
            "excess_mean_pct": _pct(mean - base_mean) if mean is not None and base_mean is not None else None,
        })
    return {
        "entry": entry,
        "warmup_bars": warmup,
        "bars": n,
        "horizons": rows,
        "events": [{"date": fmt(sig.index[t]), "returns_pct": per_event[int(t)]} for t in events],
        "note": "qualità del segnale, non un rendimento ottenibile: niente costi, uscite né sovrapposizioni",
    }


# ======================================================= Monte Carlo
_MC_PERCENTILES = (5, 25, 50, 75, 95)
# Valori per blocco di scenari: con 250k valori (2 MB per matrice) il picco resta sui 12 MB,
# sopportabile anche da Pyodide su un telefono.
_MC_CHUNK_VALUES = 250_000
_MC_MAX_SIMULATIONS = 10_000
_MC_MAX_VALUES = 20_000_000    # n · trade: oltre, troppi secondi di calcolo nel browser
_MC_MAX_BAND_VALUES = 2_000_000   # n · (trade + 1) per le bande: oltre, bands = None con una nota
_MC_MAX_BAND_POINTS = 200         # punti delle bande al massimo (step sottocampionati)


def _closed_net_pct(round_trips) -> np.ndarray:
    """`net_pct` dei trade chiusi da una tabella `round_trips` (DataFrame o lista di dizionari)."""
    table = round_trips if isinstance(round_trips, pd.DataFrame) else pd.DataFrame(list(round_trips))
    if len(table) == 0:
        return np.empty(0)
    if "net_pct" not in table.columns:
        raise ValueError("La tabella dei trade deve avere la colonna 'net_pct' (vedi BacktestResult.round_trips).")
    if "status" in table.columns:
        table = table[table["status"].astype(object) == "closed"]
    values = table["net_pct"].to_numpy(dtype=float)
    if not np.isfinite(values).all():
        raise ValueError("Ogni trade chiuso deve avere un net_pct finito.")
    return values


def _paths(factors: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Rendimento finale, max drawdown (frazioni) ed equity dopo ogni trade di ogni riga di fattori (da 1)."""
    equity = np.cumprod(factors, axis=1)
    peaks = np.maximum(np.maximum.accumulate(equity, axis=1), 1.0)   # il capitale iniziale è il primo massimo
    drawdown = np.minimum((equity / peaks).min(axis=1) - 1.0, 0.0)
    return equity[:, -1] - 1.0, drawdown, equity


def _band_steps(k: int) -> np.ndarray:
    """
    Step delle bande (0 = capitale iniziale, j = dopo il j-esimo trade chiuso): tutti fino a
    `_MC_MAX_BAND_POINTS`, altrimenti `_MC_MAX_BAND_POINTS` step con il primo e l'ultimo, scelti
    con soli interi (i · K // (punti − 1)): stessi step su ogni versione di numpy, nessun doppione
    perché K / (punti − 1) > 1.
    """
    if k + 1 <= _MC_MAX_BAND_POINTS:
        return np.arange(k + 1)
    return np.arange(_MC_MAX_BAND_POINTS) * k // (_MC_MAX_BAND_POINTS - 1)


def _round_list(values: np.ndarray) -> list[float]:
    return [round(float(v), 4) + 0.0 for v in values]           # niente −0.0, solo float di Python


def _pct_summary(values: np.ndarray) -> dict:
    q = np.percentile(values * 100, _MC_PERCENTILES)
    return {f"p{p}": round(float(v), 4) + 0.0 for p, v in zip(_MC_PERCENTILES, q)}   # niente −0.0


def monte_carlo(round_trips, n: int = 1000, seed: int = 12345, method: str = "shuffle",
                exposure: float = 1.0, bands: bool = False) -> dict:
    """
    Monte Carlo sui trade chiusi: quanto rendimento finale e drawdown dipendono
    dall'ordine (o dalla scelta) dei trade (punto 17 del Piano).

    `round_trips` è la tabella dei trade del backtest (`BacktestResult.round_trips`,
    o la lista `round_trips` del JSON): contano solo le righe con `status ==
    "closed"`; il trade ancora aperto resta fuori, quindi il rendimento «reale»
    qui è quello all'ultima uscita, non `total_return_pct` se a fine periodo c'è
    una posizione aperta. `net_pct` è il rendimento netto (commissioni e
    slippage compresi) sul capitale **investito** nel trade e non dipende da
    `position_size_pct`; per questo `exposure` (= `position_size_pct / 100`,
    in (0, 1]) va passata: ogni trade moltiplica l'equity per
    `1 + exposure · net_pct / 100`, come in `round_trip_rows` (fuori dai trade
    l'equity non si muove).

    `method`:
    * `"shuffle"`: n permutazioni casuali degli stessi trade. Il prodotto dei
      fattori non dipende dall'ordine, quindi il rendimento finale è uguale in
      tutti gli scenari (percentili tutti uguali al reale): varia solo il drawdown.
    * `"bootstrap"`: n campioni con reinserimento, stesso numero di trade:
      variano sia il rendimento finale sia il drawdown.

    Il drawdown è calcolato sull'equity **dopo ogni trade chiuso** (punto di
    partenza compreso), sia negli scenari sia nel reale (`actual`): non vede i
    minimi dentro i trade, quindi **sottostima** il drawdown per barra e non va
    confrontato con `max_drawdown_pct` del backtest, solo con `actual`.

    Risultati in punti percentuali, percentili 5/25/50/75/95 (con il drawdown,
    negativo, p5 è lo scenario peggiore). Stesso seme, stessi trade → stesso
    risultato: il generatore è `np.random.RandomState`, come in
    `metrics.trade_confidence`, perché la sua sequenza è fissata tra le versioni
    di numpy (server e browser danno gli stessi numeri). Permutazioni e indici
    vengono da numeri uniformi (`random_sample`) letti a blocchi di scenari
    (`_MC_CHUNK_VALUES`, 250 000 valori: picco di circa 12 MB anche su telefono),
    così la memoria resta limitata e il risultato non dipende dai blocchi.

    Con `bands=True` il risultato ha anche `bands` (per il grafico a ventaglio, punto 17):
    `{"step": [0, …, K], "p5", "p25", "p50", "p75", "p95", "actual"}`, liste parallele in
    punti percentuali di rendimento dal capitale. Lo step j è l'equity dopo il j-esimo trade
    chiuso (0 = capitale iniziale, tutto a 0), K = trade chiusi; `actual` è il percorso reale,
    i percentili sono calcolati su tutti gli scenari a ogni step. Con più di 200 step se ne
    tengono 200 (`_band_steps`, primo e ultimo compresi, scelti in modo deterministico). Se
    n · (K + 1) > 2 000 000 le bande non si calcolano: `bands` è None e `bands_note` dice perché
    (None quando ci sono). Le bande non toccano i numeri casuali: gli altri campi restano
    identici a `bands=False`, che non aggiunge né `bands` né `bands_note`.

    Per mettere gli step su un asse dei tempi: `actual[j]` coincide con l'equity del backtest
    (`equity_curve`, in % dal capitale) dopo l'uscita del j-esimo trade chiuso, ma la barra
    dipende dall'esecuzione. Con `execution="next_open"` (predefinito) l'uscita si paga sulla
    barra di `exit_time`: step j ↔ `exit_time` del trade j. Con `execution="close"` l'ordine si
    esegue al close della barra del segnale (`exit_time`), ma l'equity del backtest lo registra
    sulla barra **successiva** (il rendimento close → close di quella barra): step j ↔ la barra
    dopo `exit_time` (test_band_actual_matches_backtest_equity_after_each_exit).

    Limiti: `n` intero tra 1 e 10 000, n · trade <= 20 milioni, `seed` intero in
    [0, 2**32) (limite di RandomState); booleani rifiutati per `n`, `seed` ed `exposure`,
    `bands` solo booleano.
    """
    if isinstance(n, bool) or not isinstance(n, (int, np.integer)) or not 1 <= n <= _MC_MAX_SIMULATIONS:
        raise ValueError(f"n deve essere un intero tra 1 e {_MC_MAX_SIMULATIONS}.")
    if isinstance(seed, bool) or not isinstance(seed, (int, np.integer)) or not 0 <= seed < 2**32:
        raise ValueError("seed deve essere un intero in [0, 2**32) (limite di np.random.RandomState).")
    if method not in ("shuffle", "bootstrap"):
        raise ValueError("method deve essere 'shuffle' o 'bootstrap'.")
    if (isinstance(exposure, bool) or not isinstance(exposure, (int, float, np.integer, np.floating))
            or not 0 < float(exposure) <= 1):
        raise ValueError("exposure deve essere un numero in (0, 1] (position_size_pct / 100).")
    if not isinstance(bands, (bool, np.bool_)):
        raise ValueError("bands deve essere True o False.")
    exposure = float(exposure)
    net = _closed_net_pct(round_trips)
    k = len(net)
    if n * k > _MC_MAX_VALUES:
        raise ValueError(f"Troppi valori da simulare: n · trade = {n} · {k} > {_MC_MAX_VALUES:,}; riduci n.")
    out = {"method": method, "simulations": int(n), "seed": int(seed), "exposure": exposure,
           "trades": k, "level": "closed_trades", "sample_warning": k < 30}
    band_note = None
    if bands and k == 0:
        band_note = "nessun trade chiuso: niente bande"
    elif bands and n * (k + 1) > _MC_MAX_BAND_VALUES:
        band_note = (f"bande non calcolate: n · (trade + 1) = {n} · {k + 1} > 2.000.000; "
                     f"riduci n per averle")
    want_bands = bool(bands) and band_note is None
    extra = {"bands": None, "bands_note": band_note} if bands else {}
    if k == 0:
        return {**out, "actual": None, "final_return_pct": None, "max_drawdown_pct": None,
                "note": "nessun trade chiuso: niente da simulare", **extra}

    factors = 1.0 + exposure * net / 100.0
    real_final, real_dd, real_eq = _paths(factors[None, :])
    steps = _band_steps(k)
    cols = steps[1:] - 1                   # colonna dell'equity dopo il trade j (lo step 0 è il capitale)
    rng = np.random.RandomState(seed)
    finals, drawdowns, band_parts = [], [], []
    rows = max(1, _MC_CHUNK_VALUES // k)
    for first in range(0, n, rows):
        u = rng.random_sample((min(rows, n - first), k))
        idx = np.argsort(u, axis=1, kind="stable") if method == "shuffle" else np.minimum((u * k).astype(int), k - 1)
        f, d, eq = _paths(factors[idx])
        finals.append(f)
        drawdowns.append(d)
        if want_bands:
            band_parts.append(eq[:, cols])          # solo gli step tenuti: al massimo n · 200 valori
    if want_bands:
        q = np.percentile((np.concatenate(band_parts) - 1.0) * 100, _MC_PERCENTILES, axis=0)
        extra["bands"] = {
            "step": [int(s) for s in steps],
            **{f"p{p}": [0.0] + _round_list(row) for p, row in zip(_MC_PERCENTILES, q)},
            "actual": [0.0] + _round_list((real_eq[0, cols] - 1.0) * 100),
        }
    return {
        **out,
        "actual": {"final_return_pct": _pct(real_final[0]), "max_drawdown_pct": _pct(real_dd[0])},
        "final_return_pct": _pct_summary(np.concatenate(finals)),
        "max_drawdown_pct": _pct_summary(np.concatenate(drawdowns)),
        "note": "drawdown sull'equity a fine trade: sottostima quello per barra, non confrontarlo "
                "con max_drawdown_pct del backtest",
        **extra,
    }
