"""
strategy/metrics.py
===================
Fattore di annualizzazione, tabella dei trade e statistiche per trade.

Prima tutte le metriche erano annualizzate con 252 barre l'anno, giusto solo
per le azioni con candele giornaliere. Con la configurazione predefinita del
bot (BTC-USD a 5 minuti, mercato aperto 24/7) CAGR, volatilità, Sharpe e
Sortino risultavano sbagliati. Qui il numero di barre l'anno dipende da
intervallo e mercato, oppure si misura dalle date della serie.

Logica ripresa da Vibe-Trading (HKUDS), `agent/backtest/metrics.py`:
`calc_bars_per_year`, `effective_bars_per_year` e `win_rate_and_stats`
(commit 597d902, 23/11/2026). Codice riscritto per QuantTradingSystem.

    Copyright (c) 2026 Vibe-Trading Contributors — MIT License
    https://github.com/HKUDS/Vibe-Trading/blob/main/LICENSE
"""

from __future__ import annotations

import math
import re
from typing import Any

import numpy as np
import pandas as pd

DEFAULT_BARS_PER_YEAR = 252

# Sotto questo numero di round-trip le statistiche per trade dicono poco (`sample_warning`).
MIN_TRADES_FOR_STATS = 30

# Giorni di contrattazione per anno e minuti di seduta per giorno.
#   crypto: 24/7          -> 365 giorni, 1440 minuti
#   stocks: borsa USA     -> 252 giorni, 6,5 h = 390 minuti
#   forex : 24/5          -> 260 giorni, 1440 minuti
_MARKETS: dict[str, tuple[int, int]] = {
    "crypto": (365, 1440),
    "stocks": (252, 390),
    "forex": (260, 1440),
}

# Durata delle candele intraday in minuti (token di yfinance).
_INTRADAY_MINUTES = {"1m": 1, "2m": 2, "5m": 5, "15m": 15, "30m": 30, "60m": 60, "90m": 90, "1h": 60}

# Barre per giorno in borsa quando la seduta non si divide in parti intere:
# Yahoo restituisce 7 candele orarie (9:30…15:30) e 5 da 90 minuti.
_STOCK_BARS_OVERRIDE = {"60m": 7, "1h": 7, "90m": 5}

# Candele che contano periodi di calendario, qualunque sia il mercato.
_CALENDAR_BARS_PER_YEAR = {"1wk": 52, "1mo": 12, "3mo": 4}

# Suffissi dei ticker crypto di Yahoo (BTC-USD, ETH-USDT, …).
_CRYPTO_QUOTES = {"USD", "USDT", "USDC", "EUR", "GBP", "JPY", "BTC", "ETH"}


def normalize_interval(interval: str) -> str:
    """
    Riporta un intervallo ai token di yfinance (minuscoli).

    `1M` è un mese e va riconosciuto prima di passare alle minuscole, che lo
    leggerebbero come un minuto (stessa regola di Vibe-Trading).
    """
    token = str(interval or "1d").strip()
    if token == "1M":
        return "1mo"
    lower = token.lower()
    return {"1w": "1wk", "1mo": "1mo", "1wk": "1wk"}.get(lower, lower)


def infer_market(symbol: str) -> str:
    """Mercato del simbolo: `crypto` (BTC-USD), `forex` (EURUSD=X) o `stocks`."""
    s = (symbol or "").strip().upper()
    if s.endswith("=X"):
        return "forex"
    m = re.fullmatch(r"[A-Z0-9]+-([A-Z]+)", s)
    if m and m.group(1) in _CRYPTO_QUOTES:
        return "crypto"
    return "stocks"


def bars_per_year(interval: str = "1d", market: str = "stocks") -> int:
    """
    Numero di barre in un anno per l'intervallo e il mercato indicati.

    Esempi: `1d` crypto = 365, `1d` azioni = 252, `5m` crypto = 365 × 288,
    `1h` azioni = 252 × 7, `1wk` = 52, `1mo` (o `1M`) = 12.
    """
    if market not in _MARKETS:
        raise ValueError(f"Mercato sconosciuto: {market!r} (attesi: {sorted(_MARKETS)})")
    key = normalize_interval(interval)
    if key in _CALENDAR_BARS_PER_YEAR:
        return _CALENDAR_BARS_PER_YEAR[key]
    days, session_minutes = _MARKETS[market]
    if key == "1d":
        return days
    if key == "5d":
        return max(days // 5, 1)
    minutes = _INTRADAY_MINUTES.get(key)
    if minutes is None:
        raise ValueError(f"Intervallo non supportato: {interval!r}")
    if market == "stocks" and key in _STOCK_BARS_OVERRIDE:
        return days * _STOCK_BARS_OVERRIDE[key]
    return days * (session_minutes // minutes)


def years_elapsed(index: Any) -> float:
    """
    Anni di calendario coperti dall'indice: secondi totali / (365,25 giorni).

    Si usa `total_seconds()` e non `.days`, che tronca la frazione di giorno:
    72 barre orarie coprono 2 giorni e 23 ore, non 2 giorni.
    """
    if len(index) < 2:
        return 0.0
    try:
        span = index[-1] - index[0]
        seconds = span.total_seconds()
    except (AttributeError, TypeError):
        return 0.0
    return seconds / 86_400.0 / 365.25


def effective_bars_per_year(index: Any, default: int = DEFAULT_BARS_PER_YEAR) -> int:
    """
    Barre per anno misurate sulla serie: barre osservate / anni trascorsi.

    Serve quando intervallo o mercato non sono noti. Senza date misurabili
    restituisce `default`; una serie più corta di un giorno conta come un
    anno, così una curva di poche barre si annualizza al proprio rendimento.
    """
    n = len(index)
    if n == 0:
        return default
    if n >= 2:
        try:
            index[-1] - index[0]
        except TypeError:
            return default
    calendar_days = years_elapsed(index) * 365.25
    years = calendar_days / 365.25 if calendar_days >= 1.0 else 1.0
    return int(n / years) if years > 0 else default


ROUND_TRIP_COLUMNS = ["entry_time", "exit_time", "entry_price", "exit_price", "bars", "gross_pct", "net_pct",
                      "pnl", "fees", "quantity", "mae_pct", "mfe_pct", "status", "exit_reason"]


def time_formatter(index: Any):
    """
    Funzione che scrive una data dell'indice come testo.

    Se tutte le barre sono a mezzanotte (dati giornalieri o più lenti) basta la
    data, `YYYY-MM-DD`; con barre intraday serve anche l'ora, altrimenti barre
    dello stesso giorno avrebbero la stessa etichetta: si usa `isoformat()`.
    """
    try:
        daily = bool((index == index.normalize()).all())
    except (AttributeError, TypeError):
        daily = True
    return (lambda ts: ts.strftime("%Y-%m-%d")) if daily else (lambda ts: ts.isoformat())


def _bar_position(index: pd.Index, ts) -> int:
    """Posizione della barra `ts`; con date duplicate nell'indice, la prima."""
    loc = index.get_loc(ts)
    if isinstance(loc, slice):
        return int(loc.start)
    if isinstance(loc, np.ndarray):
        return int(np.argmax(loc))
    return int(loc)


def round_trip_rows(
    trades: pd.DataFrame,
    index: pd.Index | None = None,
    fee_bps: float = 0.0,
    initial_capital: float | None = None,
    high: pd.Series | None = None,
    low: pd.Series | None = None,
    close: pd.Series | None = None,
    execution: str = "next_open",
    exposure: float = 1.0,
) -> list[dict]:
    """
    Tabella dei trade: una riga (dizionario) per ogni BUY, chiuso dal SELL
    successivo. `round_trip_table` dà le stesse righe come DataFrame; le
    statistiche usano le righe direttamente, senza costruire il DataFrame a
    ogni backtest di una griglia.

    `trades` ha indice datetime e colonne `side` e `price` (prezzo eseguito,
    slippage compreso). Con c = fee_bps / 10000, pagata all'ingresso e all'uscita:

        gross_pct = P_out / P_in − 1
        net_pct   = (P_out / P_in) · (1 − c)² − 1

    Percentuali in punti percentuali. Con `initial_capital` a ogni ingresso
    si investe la quota `exposure` del capitale (1 = tutto, come nel backtest
    al 100%; `position_size_pct / 100` altrimenti): `quantity`, `pnl` e `fees`
    in valuta, e la somma dei `pnl` è la variazione dell'equity. `gross_pct`,
    `net_pct`, `mae_pct` e `mfe_pct` sono sul capitale investito nel trade e
    non dipendono da `exposure`. `bars` (barre tra ingresso e uscita) richiede `index`.

    Un BUY senza SELL è il trade ancora aperto: `status = "open"`, uscita
    all'ultimo `close` con la sola commissione d'ingresso (senza `close` i
    campi d'uscita restano vuoti).

    `exit_reason` è il motivo dell'uscita, dalla colonna `reason` dei trade
    (`signal` se manca; None per il trade aperto). Con un'uscita protettiva
    (stop, target, trailing) la barra d'uscita conta solo fino al prezzo
    d'uscita, con entrambe le esecuzioni: il resto della barra viene dopo.

    `mae_pct` / `mfe_pct` sono il peggiore e il migliore scostamento dal prezzo
    d'ingresso toccati durante il trade, da `low` e `high` (vuoti se mancano).
    Contano solo i prezzi tra ingresso e uscita: con `next_open` le barre da
    quella d'ingresso a quella prima dell'uscita, più il prezzo d'uscita (il
    resto della barra d'uscita viene dopo la vendita); con `close` le barre
    dopo quella d'ingresso fino a quella d'uscita compresa.
    """
    c = fee_bps / 10_000
    lo = low.to_numpy(dtype=float) if (low is not None and high is not None and index is not None) else None
    hi = high.to_numpy(dtype=float) if lo is not None else None
    capital = float(initial_capital) if initial_capital is not None else None
    rows: list[dict] = []

    def add(entry_ts, entry_price: float, exit_ts, exit_price: float | None, closed: bool,
            reason: str | None = None) -> None:
        nonlocal capital
        i_in = _bar_position(index, entry_ts) if index is not None else None
        i_out = _bar_position(index, exit_ts) if index is not None and exit_ts is not None else None
        gross = net = None
        if exit_price is not None:
            gross = exit_price / entry_price - 1
            net = (1 + gross) * (1 - c) * ((1 - c) if closed else 1.0) - 1
        quantity = pnl = fees = None
        if capital is not None:
            invested = capital * exposure                      # quota della cassa messa nel trade
            quantity = invested * (1 - c) / entry_price
            fees = invested * c
            if net is not None:
                pnl = invested * net
                if closed:
                    fees += quantity * exit_price * c
                    capital += pnl
        mae = mfe = None
        if lo is not None and exit_price is not None and i_out is not None:
            if execution == "next_open":
                first, stop = i_in, (i_out if closed else i_out + 1)
            else:
                first, stop = i_in + 1, i_out + 1
            if closed and reason not in (None, "signal"):     # uscita dentro la barra: il resto non conta
                stop = i_out
            worst, best = min(entry_price, exit_price), max(entry_price, exit_price)
            if stop > first:
                worst = min(worst, float(np.nanmin(np.append(lo[first:stop], worst))))
                best = max(best, float(np.nanmax(np.append(hi[first:stop], best))))
            mae, mfe = (worst / entry_price - 1) * 100, (best / entry_price - 1) * 100
        rows.append({
            "entry_time": entry_ts, "exit_time": exit_ts, "entry_price": entry_price, "exit_price": exit_price,
            "bars": (i_out - i_in) if i_out is not None else None,
            "gross_pct": gross * 100 if gross is not None else None,
            "net_pct": net * 100 if net is not None else None,
            "pnl": pnl, "fees": fees, "quantity": quantity, "mae_pct": mae, "mfe_pct": mfe,
            "status": "closed" if closed else "open",
            "exit_reason": (reason or "signal") if closed else None,
        })

    entry_price, entry_time = None, None
    # zip sulle colonne e non iterrows: la tabella si costruisce a ogni backtest di una griglia.
    reasons = trades["reason"].tolist() if "reason" in trades.columns else [None] * len(trades)
    for ts, side, price, reason in zip(trades.index, trades["side"].tolist(), trades["price"].tolist(), reasons):
        if side == "BUY":
            entry_price, entry_time = float(price), ts
        elif entry_price is not None:
            add(entry_time, entry_price, ts, float(price), closed=True, reason=reason)
            entry_price, entry_time = None, None
    if entry_price is not None:                               # trade ancora aperto a fine periodo
        if close is not None and len(close):
            add(entry_time, entry_price, close.index[-1], float(close.iloc[-1]), closed=False)
        else:
            add(entry_time, entry_price, None, None, closed=False)

    return rows


def round_trip_table(
    trades: pd.DataFrame,
    index: pd.Index | None = None,
    fee_bps: float = 0.0,
    initial_capital: float | None = None,
    high: pd.Series | None = None,
    low: pd.Series | None = None,
    close: pd.Series | None = None,
    execution: str = "next_open",
    exposure: float = 1.0,
) -> pd.DataFrame:
    """Le righe di `round_trip_rows` come DataFrame (colonne `ROUND_TRIP_COLUMNS`, vuoti = NaN)."""
    rows = round_trip_rows(trades, index, fee_bps, initial_capital, high, low, close, execution, exposure)
    table = pd.DataFrame(rows, columns=ROUND_TRIP_COLUMNS)
    numeric = [c_ for c_ in ROUND_TRIP_COLUMNS if c_ not in ("entry_time", "exit_time", "status", "exit_reason")]
    table[numeric] = table[numeric].astype(float)             # None -> NaN, uguale con pandas 2 e 3
    return table


def round_trip_stats(trades: pd.DataFrame, index: pd.Index | None = None, fee_bps: float = 0.0) -> dict:
    """
    Statistiche sui round-trip completi (BUY seguito da SELL), al netto delle
    commissioni: ogni trade rende `(P_out / P_in) · (1 − c)² − 1` con
    c = fee_bps / 10000 (con `fee_bps = 0` sono i valori lordi). Si calcolano
    dalle righe di `round_trip_rows`, le stesse di `round_trip_table`.

    `trades` ha indice datetime e colonne `side` e `price`. Un BUY senza SELL
    successivo (posizione ancora aperta) non entra nelle statistiche: è
    contato in `open_trades`. `index` è l'indice delle barre del backtest e
    serve solo per la durata media in barre.

    Come in Vibe-Trading `win_rate_and_stats`: profit factor e rapporto
    guadagno/perdita sono `None` quando nessun trade ha perso, perché
    dividono per le perdite (0 farebbe sembrare il risultato pessimo).

    Dal riepilogo di TradeTracer (solo la logica), sempre sui netti:
    * `expectancy_pct` = (vinti / n) · guadagno medio − (persi / n) · |perdita media|;
    * `accuracy_magnitude_pct` = profitto lordo / (profitto lordo + |perdita lorda|),
      `accuracy_frequency_pct` = trade vinti / totale (è il win rate);
    * `max_consecutive_wins`, `best_trade_pct`, `worst_trade_pct`;
    * `fragility_ratio`: con g = guadagno mediano dei trade vincenti, le perdite
      di coda sono quelle con |perdita| >= 3·g; fragility = (perdita di coda
      massima / g) × (n° perdite di coda / n° trade). 0 senza perdite di coda,
      `None` senza trade vincenti (g non esiste).

    `sample_warning` è vero con meno di `MIN_TRADES_FOR_STATS` (30) round-trip:
    il campione è troppo piccolo per fidarsi di win rate ed expectancy
    (vedi `trade_confidence` per l'intervallo).
    """
    rows = round_trip_rows(trades, index, fee_bps)
    closed = [r for r in rows if r["status"] == "closed"]
    pnl = [r["net_pct"] / 100 for r in closed]
    holding = [int(r["bars"]) for r in closed] if index is not None else []

    n = len(pnl)
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p < 0]
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = sum(losses) / len(losses) if losses else 0.0
    gross_loss = abs(sum(losses))

    max_consec = cur = 0
    max_consec_wins = cur_wins = 0
    for p in pnl:
        cur = cur + 1 if p < 0 else 0
        max_consec = max(max_consec, cur)
        cur_wins = cur_wins + 1 if p > 0 else 0
        max_consec_wins = max(max_consec_wins, cur_wins)

    gross_profit = sum(wins)
    expectancy = (len(wins) / n * avg_win - len(losses) / n * abs(avg_loss)) if n else None
    magnitude = gross_profit / (gross_profit + gross_loss) if n and gross_profit + gross_loss > 1e-12 else None

    fragility = None
    if wins:
        median_gain = float(np.median(wins))
        # Soglia compresa (>=): il margine evita che l'arrotondamento dei float escluda |perdita| = 3·g.
        tail = [abs(p) for p in losses if abs(p) >= 3 * median_gain - 1e-12]
        fragility = max(tail) / median_gain * len(tail) / n if tail else 0.0

    return {
        "round_trips": n,
        "sample_warning": n < MIN_TRADES_FOR_STATS,
        "open_trades": int(len(rows) - n),
        "win_rate_pct": round(len(wins) / n * 100, 2) if n else None,
        "avg_win_pct": round(avg_win * 100, 2) if wins else None,
        "avg_loss_pct": round(avg_loss * 100, 2) if losses else None,
        "avg_trade_pct": round(sum(pnl) / n * 100, 2) if n else None,
        "profit_loss_ratio": round(avg_win / abs(avg_loss), 4) if losses else None,
        "profit_factor": round(sum(wins) / gross_loss, 4) if gross_loss > 1e-12 else None,
        "max_consecutive_losses": max_consec,
        "max_consecutive_wins": max_consec_wins,
        "expectancy_pct": round(expectancy * 100, 4) if expectancy is not None else None,
        "accuracy_magnitude_pct": round(magnitude * 100, 2) if magnitude is not None else None,
        "accuracy_frequency_pct": round(len(wins) / n * 100, 2) if n else None,
        "best_trade_pct": round(max(pnl) * 100, 2) if n else None,
        "worst_trade_pct": round(min(pnl) * 100, 2) if n else None,
        "fragility_ratio": round(fragility, 4) if fragility is not None else None,
        "avg_holding_bars": round(sum(holding) / len(holding), 1) if holding else None,
    }


def trade_confidence(pnl, resamples: int = 2000, seed: int = 12345) -> dict:
    """
    Intervallo bootstrap al 95% di expectancy e win rate, dai PnL netti per trade.

    `pnl` sono i rendimenti netti dei round-trip chiusi, in punti percentuali
    (colonna `net_pct` di `round_trip_table`). Si ricampionano i trade con
    reinserimento `resamples` volte e si prendono i percentili 2,5 e 97,5
    della media (l'expectancy è la media dei PnL per trade) e della quota di
    trade vincenti. Con meno di due trade gli intervalli sono `None`.

    Il generatore è `np.random.RandomState`: la sua sequenza è fissata tra le
    versioni di numpy, quindi con lo stesso seme server e browser (Pyodide)
    danno lo stesso intervallo.
    """
    if resamples < 1:
        raise ValueError("resamples deve essere almeno 1.")
    values = np.asarray(list(pnl), dtype=float)
    values = values[~np.isnan(values)]
    n = len(values)
    if n < 2:
        return {"expectancy_ci95_pct": None, "win_rate_ci95_pct": None}
    rng = np.random.RandomState(seed)
    sample = values[rng.randint(0, n, size=(resamples, n))]
    expectancy = np.percentile(sample.mean(axis=1), [2.5, 97.5])
    win_rate = np.percentile((sample > 0).mean(axis=1) * 100, [2.5, 97.5])
    return {
        "expectancy_ci95_pct": [round(float(expectancy[0]), 4), round(float(expectancy[1]), 4)],
        "win_rate_ci95_pct": [round(float(win_rate[0]), 2), round(float(win_rate[1]), 2)],
    }


# ============================================================ Giro 11: metriche relative e drawdown
# Solo numeri, sulle curve già calcolate (a posteriori): nessuna entra nel segnale o nel bot. Testi, soglie,
# arrotondamenti e JSON stanno in web/report.py (`relative_metrics`, `risk_profile`).

RELATIVE_ZERO_STD = 1e-12          # deviazione standard per barra sotto cui una serie è «senza variazioni»
# Tracking error annuo (in %) sotto cui l'information ratio non è definito: con il motore a eventi una strategia
# sempre investita ha rendimenti attivi di puro arrotondamento (std ~1e-8) e un IR casuale. Ripreso da web/report.py.
RELATIVE_MIN_TRACKING_ERROR_PCT = 0.01


def bar_returns(curve) -> np.ndarray:
    """curve[1:] / curve[:-1] − 1 (float64); la prima barra non ha rendimento. 0/0 e x/0 danno NaN e inf."""
    values = np.asarray(curve, dtype=float)
    if len(values) < 2:
        return np.empty(0, dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        return values[1:] / values[:-1] - 1


def relative_stats(strategy_curve, benchmark_curve, bars_per_year: int, risk_free_rate: float = 0.0) -> dict:
    """
    Beta, alfa di Jensen, correlazione, tracking error e information ratio della strategia contro il Buy & Hold
    (voce 30, contratto I24), da curve allineate per posizione e della stessa lunghezza (equity e Buy & Hold del
    risultato, che partono entrambe dalla barra t0): altrimenti `ValueError`.

    Rendimenti **per barra** dalla barra t0+1 (`bar_returns`: la barra t0, dove il Buy & Hold non è ancora
    investito, non ha rendimento). Le coppie con un valore non finito (equity a zero o non finita) si tolgono
    (`dropped_bars`); `bars` = coppie usate. Eccessi = rendimento − `risk_free_rate / bars_per_year`, medie e
    varianze con ddof=0, come Sharpe in `compute_metrics`:

    - beta = cov(eccessi) / var(eccesso B&H); None se la std del B&H è sotto `RELATIVE_ZERO_STD` (`flat_benchmark`);
    - alfa annuo = (media eccesso strategia − beta × media eccesso B&H) × barre l'anno; None senza beta;
    - correlazione = cov / (std × std), in [−1, 1]; None se una delle due std è sotto `RELATIVE_ZERO_STD`
      (`flat_strategy` per la strategia);
    - rendimenti attivi = strategia − B&H: tracking error annuo = std × √barre l'anno, rendimento attivo annuo =
      media × barre l'anno, information ratio = media / std × √barre l'anno, None con un tracking error annuo
      sotto `RELATIVE_MIN_TRACKING_ERROR_PCT`.

    Frazioni non arrotondate. Con meno di 2 barre tutto None (`bars` e `dropped_bars` restano numeri).
    """
    s = np.asarray(strategy_curve, dtype=float)
    b = np.asarray(benchmark_curve, dtype=float)
    if len(s) != len(b):
        raise ValueError(f"Curve di lunghezza diversa: strategia {len(s)}, Buy & Hold {len(b)}.")
    rs, rb = bar_returns(s), bar_returns(b)
    ok = np.isfinite(rs) & np.isfinite(rb)
    rs, rb = rs[ok], rb[ok]
    n = len(rs)
    out = {"bars": int(n), "dropped_bars": int((~ok).sum()), "beta": None, "alpha_annual": None, "correlation": None,
           "tracking_error_annual": None, "information_ratio": None, "active_return_annual": None,
           "flat_benchmark": None, "flat_strategy": None}
    if n < 2:
        return out
    bpy = float(bars_per_year)
    rf = float(risk_free_rate) / bpy
    xs, xb = rs - rf, rb - rf
    ms, mb = float(xs.mean()), float(xb.mean())
    ds, db = xs - ms, xb - mb
    cov = float(np.mean(ds * db))
    var_s, var_b = float(np.mean(ds * ds)), float(np.mean(db * db))
    std_s, std_b = math.sqrt(var_s), math.sqrt(var_b)
    flat_b, flat_s = std_b < RELATIVE_ZERO_STD, std_s < RELATIVE_ZERO_STD
    beta = None if flat_b else cov / var_b
    active = rs - rb
    ma = float(active.mean())
    sa = math.sqrt(float(np.mean((active - ma) ** 2)))
    te = sa * math.sqrt(bpy)
    out.update({
        "beta": beta,
        "alpha_annual": None if beta is None else (ms - beta * mb) * bpy,
        "correlation": None if flat_b or flat_s else min(1.0, max(-1.0, cov / (std_s * std_b))),
        "tracking_error_annual": te,
        "information_ratio": ma / sa * math.sqrt(bpy) if te * 100 >= RELATIVE_MIN_TRACKING_ERROR_PCT else None,
        "active_return_annual": ma * bpy,
        "flat_benchmark": bool(flat_b),
        "flat_strategy": bool(flat_s),
    })
    return out


def drawdown_episodes(equity) -> list[dict]:
    """
    Episodi sotto il massimo (voce 44, contratto I25): `[{"peak", "start", "trough", "end", "recovery", "depth"}]`,
    posizioni intere nella curva, `depth` ≤ 0 (frazione).

    Sotto il massimo = equity < massimo precedente (la stessa regola stretta di `max_drawdown_duration_bars` in
    `compute_metrics`); un episodio è una sequenza massima di barre sotto il massimo, `start`…`end`. `peak` =
    `start − 1`, l'ultima barra al massimo prima della discesa; `recovery` = `end + 1`, la prima barra di nuovo
    ≥ quel massimo (tornarci basta), None se a fine serie l'equity è ancora sotto; `trough` = prima barra del minimo
    di equity / massimo − 1 nell'episodio, `depth` quel minimo. Valori NaN non contano come barre sotto il massimo.
    """
    values = np.asarray(equity, dtype=float)
    n = len(values)
    if n == 0:
        return []
    peak = np.fmax.accumulate(values)
    with np.errstate(divide="ignore", invalid="ignore"):
        under = values < peak
        dd = values / peak - 1
    edges = np.diff(np.r_[0, under.astype(np.int8), 0])
    starts = np.flatnonzero(edges == 1)
    ends = np.flatnonzero(edges == -1) - 1
    out = []
    for start, end in zip(starts.tolist(), ends.tolist()):
        trough = start + int(np.argmin(dd[start:end + 1]))
        out.append({"peak": start - 1, "start": start, "trough": trough, "end": end,
                    "recovery": end + 1 if end + 1 < n else None, "depth": float(dd[trough])})
    return out
