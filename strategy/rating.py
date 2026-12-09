"""
strategy/rating.py
==================
Riepilogo tecnico a consenso (voce 42 del Piano, contratto I20): 21 indicatori votano +1
(compra), 0 (neutro) o −1 (vende) sull'ultima candela chiusa; il saldo dei voti dà
un'etichetta da «vendita forte» ad «acquisto forte». Più i punti pivot classici e di
Fibonacci dall'ultima candela giornaliera chiusa.

Regole scritte da zero, ispirate alla descrizione pubblica dei «Technical Ratings» di
TradingView (voto per indicatore, media dei voti, soglie per neutro e forte): nessun codice
preso da TradingView né da librerie. Zone classiche dalle fonti degli indicatori: RSI 30/70
(J. Welles Wilder, 1978), stocastico 20/80 (George Lane), CCI ±100 (Donald Lambert, 1980),
Williams %R −80/−20 (Larry Williams), MFI 20/80 (Gene Quong e Avrum Soudack), ADX sopra 20
come trend presente (Wilder). Pivot classici (floor trader) e di Fibonacci dalle formule
pubbliche. Gli indicatori sono quelli di `strategy/indicators.py`.

Votanti (21, ordine fisso; `NaN` = non calcolabile, escluso dal totale)
----------------------------------------------------------------------
Gruppo `moving_averages` (medie e tendenza, 13):

* SMA 10/20/50/100/200 (`rolling(n, min_periods=n)`) ed EMA 10/20/50/100/200
  (`ewm(span=n, adjust=False, min_periods=n)`): +1 close sopra la media, −1 sotto, 0 uguali.
* Ichimoku 9/26/52/26 (nube disegnata sulla barra, calcolata con le sole barre fino a t − 26):
  +1 close sopra la nube e tenkan > kijun; −1 close sotto la nube e tenkan < kijun.
* Parabolic SAR (0,02/0,02/0,2): +1 trend lungo e close > SAR; −1 trend corto e close < SAR.
* ATR trailing stop 14/3: +1 trend lungo e close > stop; −1 trend corto e close < stop.

Gruppo `oscillators` (8):

* RSI 14: +1 sotto 30 e in salita; −1 sopra 70 e in discesa.
* Stocastico 14/3/3 (K = %K lisciato, D = media di 3 K): +1 K e D sotto 20 e K > D;
  −1 K e D sopra 80 e K < D.
* CCI 20: +1 sotto −100 e in salita; −1 sopra 100 e in discesa.
* ADX 14: +1 ADX > 20 e +DI > −DI; −1 ADX > 20 e +DI < −DI (ADX = 20 esatto: 0).
* Williams %R 14: +1 sotto −80 e in salita; −1 sopra −20 e in discesa.
* MACD 12/26/9: +1 istogramma > 0, −1 < 0 (|istogramma| ≤ 1e-9 × close: 0).
* MFI 14: +1 sotto 20 e in salita; −1 sopra 80 e in discesa; NaN senza la colonna `volume`
  o con volume tutto 0 nelle ultime 14 barre.
* Bollinger 20/2: +1 close sotto la banda inferiore; −1 sopra la superiore.

«In salita» = x_t > x_{t−1} con la tolleranza `TOL` (`_cmp`); confronti «uguali» entro
`TOL × max(|a|, |b|)`. Un voto che usa x_{t−1} è NaN se x_{t−1} manca.

Etichetta (interi, niente arrotondamenti): con b voti a +1, v a −1 e n votanti calcolabili,
neutro se 10·|b − v| ≤ n (saldo entro ±0,1, 0,1 esatto compreso), forte se 2·|b − v| > n
(oltre ±0,5; 0,5 esatto non è forte), altrimenti acquisto o vendita. `score` =
round((b − v)/n, 6). Con n < `MIN_VOTES` niente etichetta: «dati insufficienti». Le
etichette dei gruppi seguono le stesse soglie sui soli voti del gruppo (senza minimo:
nessun votante calcolabile = «dati insufficienti»).

Niente look-ahead: ogni voto alla riga t usa solo le barre fino a t (`rating_votes` è
causale, un test lo controlla per troncamento) e chi chiama passa le sole candele chiuse
(`last_closed`, la regola di `TradingEngine._closed_bars`). I pivot usano l'ultima candela
giornaliera chiusa.

Solo numpy, pandas, `strategy.indicators` e `utils.data_fetcher.interval_timedelta` a livello
di modulo: il file gira anche nel browser (Pyodide, pandas 3).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from strategy.indicators import (
    adx,
    atr_trailing_stop,
    bollinger,
    cci,
    ichimoku,
    macd_histogram,
    mfi,
    parabolic_sar,
    rsi,
    stochastic_k,
    williams_r,
)
from utils.data_fetcher import interval_timedelta

# ------------------------------------------------------------- Costanti (contratto I20)
TIMEFRAMES = ("15m", "1h", "1d")
# Storia scaricata per ogni timeframe: basta per SMA 200 e Ichimoku (78 barre) con margine.
TIMEFRAME_PERIODS = {"15m": "1mo", "1h": "3mo", "1d": "2y"}
MIN_VOTES = 8                  # votanti calcolabili minimi per un'etichetta
TOL = 1e-9                     # tolleranza relativa dei confronti
TOTAL_VOTERS = 21

LABELS = {
    "strong_buy": "acquisto forte",
    "buy": "acquisto",
    "neutral": "neutro",
    "sell": "vendita",
    "strong_sell": "vendita forte",
}
INSUFFICIENT_TEXT = "dati insufficienti"
# `reason` di un timeframe con meno di MIN_VOTES votanti calcolabili.
INSUFFICIENT_REASON = ("dati insufficienti: {n} indicatori calcolabili su " + str(TOTAL_VOTERS)
                       + ", ne servono almeno " + str(MIN_VOTES))
INSUFFICIENT_REASON_ONE = ("dati insufficienti: 1 indicatore calcolabile su " + str(TOTAL_VOTERS)
                           + ", ne servono almeno " + str(MIN_VOTES))
GROUPS = ("moving_averages", "oscillators")
COLUMNS_ERROR = "Il consenso tecnico richiede le colonne 'high', 'low' e 'close'."

# Nomi dei votanti (chiave `name` di `votes` e colonne di `rating_votes`), in ordine, con il gruppo.
VOTERS = (
    ("sma10", "moving_averages"), ("sma20", "moving_averages"), ("sma50", "moving_averages"),
    ("sma100", "moving_averages"), ("sma200", "moving_averages"),
    ("ema10", "moving_averages"), ("ema20", "moving_averages"), ("ema50", "moving_averages"),
    ("ema100", "moving_averages"), ("ema200", "moving_averages"),
    ("rsi14", "oscillators"), ("stoch14_3_3", "oscillators"), ("cci20", "oscillators"),
    ("adx14", "oscillators"), ("williams_r14", "oscillators"), ("macd12_26_9", "oscillators"),
    ("mfi14", "oscillators"), ("bollinger20_2", "oscillators"),
    ("psar", "moving_averages"), ("ichimoku9_26_52_26", "moving_averages"), ("atr_stop14_3", "moving_averages"),
)

# Testo di `method` nella risposta di /api/rating.
METHOD_TEXT = ("21 indicatori su candele chiuse (10 medie mobili, Ichimoku, Parabolic SAR, ATR trailing stop, "
               "RSI, stocastico, CCI, ADX, Williams %R, MACD, MFI, Bollinger): voto +1 compra, 0 neutro, "
               "−1 vende, non calcolabili esclusi; saldo = (compra − vende)/totale; neutro entro ±0,1, "
               "forte oltre ±0,5; servono almeno 8 indicatori calcolabili")


_GROUP_OF = dict(VOTERS)
# Margine dopo la fine della candela, come il bot (core/engine.py `_close_margin`): un minuto, al
# massimo un quinto della durata.
_CLOSE_GRACE = pd.Timedelta(minutes=1)


# ------------------------------------------------------------------ Confronti
def _cmp(a, b, scale=None):
    """
    Segno di a − b, vettoriale: 0 se |a − b| ≤ TOL·max(|a|, |b|) (o TOL·|scale| se `scale` è dato),
    NaN se manca a o b.
    """
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    ref = np.maximum(np.abs(a), np.abs(b)) if scale is None else np.abs(np.asarray(scale, dtype=float))
    diff = a - b
    with np.errstate(invalid="ignore"):
        out = np.where(np.abs(diff) <= TOL * ref, 0.0, np.sign(diff))
    return np.where(np.isnan(a) | np.isnan(b), np.nan, out)


def _vote(up, down, defined):
    """+1 dove `up`, −1 dove `down`, 0 altrove; NaN dove `defined` è falso."""
    up = np.asarray(up, dtype=bool)
    down = np.asarray(down, dtype=bool)
    out = np.where(up, 1.0, np.where(down, -1.0, 0.0))
    return np.where(np.asarray(defined, dtype=bool), out, np.nan)


def _zone_vote(x, low, high):
    """Oscillatore: +1 sotto `low` e in salita, −1 sopra `high` e in discesa (NaN senza x_t o x_{t−1})."""
    x = np.asarray(x, dtype=float)
    prev = np.r_[np.nan, x[:-1]]
    move = _cmp(x, prev)
    with np.errstate(invalid="ignore"):
        up = (_cmp(x, low) < 0) & (move > 0)
        down = (_cmp(x, high) > 0) & (move < 0)
    return _vote(up, down, ~np.isnan(move))


# ------------------------------------------------------------------- Votanti
def rating_votes(data: pd.DataFrame) -> pd.DataFrame:
    """
    Voti dei 21 indicatori, una colonna per votante (nomi e ordine di `VOTERS`), stesso indice di
    `data`: +1, 0, −1 o NaN (non calcolabile). Causale: la riga t usa solo le barre fino a t.
    Servono `high`, `low` e `close` (`ValueError` altrimenti); `volume` solo per l'MFI.
    """
    if not {"high", "low", "close"} <= set(data.columns):
        raise ValueError(COLUMNS_ERROR)
    h = data["high"].astype(float)
    lo = data["low"].astype(float)
    c = data["close"].astype(float)
    x = c.to_numpy(dtype=float)
    defined_c = ~np.isnan(x)
    out: dict[str, np.ndarray] = {}

    def above_below(level):
        s = _cmp(x, level)
        return _vote(s > 0, s < 0, ~np.isnan(s))

    for n in (10, 20, 50, 100, 200):
        out[f"sma{n}"] = above_below(c.rolling(n, min_periods=n).mean().to_numpy(dtype=float))
    for n in (10, 20, 50, 100, 200):
        out[f"ema{n}"] = above_below(c.ewm(span=n, adjust=False, min_periods=n).mean().to_numpy(dtype=float))

    out["rsi14"] = _zone_vote(rsi(c, 14).to_numpy(dtype=float), 30.0, 70.0)

    k = stochastic_k(h, lo, c, 14, 3)
    d = k.rolling(3, min_periods=3).mean()
    k_, d_ = k.to_numpy(dtype=float), d.to_numpy(dtype=float)
    kd = _cmp(k_, d_)
    with np.errstate(invalid="ignore"):
        up = (_cmp(k_, 20.0) < 0) & (_cmp(d_, 20.0) < 0) & (kd > 0)
        down = (_cmp(k_, 80.0) > 0) & (_cmp(d_, 80.0) > 0) & (kd < 0)
    out["stoch14_3_3"] = _vote(up, down, ~np.isnan(kd))

    out["cci20"] = _zone_vote(cci(h, lo, c, 20).to_numpy(dtype=float), -100.0, 100.0)

    dm = adx(h, lo, c, 14)
    strength = _cmp(dm["adx"].to_numpy(dtype=float), 20.0)
    direction = _cmp(dm["plus_di"].to_numpy(dtype=float), dm["minus_di"].to_numpy(dtype=float))
    with np.errstate(invalid="ignore"):
        out["adx14"] = _vote((strength > 0) & (direction > 0), (strength > 0) & (direction < 0),
                             ~(np.isnan(strength) | np.isnan(direction)))

    out["williams_r14"] = _zone_vote(williams_r(h, lo, c, 14).to_numpy(dtype=float), -80.0, -20.0)

    hist = _cmp(macd_histogram(c, 12, 26, 9).to_numpy(dtype=float), 0.0, scale=x)
    out["macd12_26_9"] = _vote(hist > 0, hist < 0, ~np.isnan(hist))

    if "volume" in data.columns:
        vol = data["volume"].astype(float)
        moving = (vol.abs() > 0).astype(float).where(vol.notna()).rolling(14, min_periods=14).max()
        flow = _zone_vote(mfi(h, lo, c, vol, 14).to_numpy(dtype=float), 20.0, 80.0)
        out["mfi14"] = np.where(moving.to_numpy(dtype=float) == 1.0, flow, np.nan)
    else:
        out["mfi14"] = np.full(len(x), np.nan)

    bands = bollinger(c, 20, 2.0)
    lower = _cmp(x, bands["lower"].to_numpy(dtype=float))
    upper = _cmp(x, bands["upper"].to_numpy(dtype=float))
    out["bollinger20_2"] = _vote(lower < 0, upper > 0, ~(np.isnan(lower) | np.isnan(upper)))

    ps = parabolic_sar(h, lo)
    trend = ps["trend"].to_numpy(dtype=float)
    side = _cmp(x, ps["sar"].to_numpy(dtype=float))
    with np.errstate(invalid="ignore"):
        out["psar"] = _vote((trend == 1) & (side > 0), (trend == -1) & (side < 0),
                            ~(np.isnan(trend) | np.isnan(side)))

    ich = ichimoku(h, lo, 9, 26, 52, 26)
    a, b = ich["senkou_a"].to_numpy(dtype=float), ich["senkou_b"].to_numpy(dtype=float)
    top = _cmp(x, np.maximum(a, b))
    bottom = _cmp(x, np.minimum(a, b))
    cross = _cmp(ich["tenkan"].to_numpy(dtype=float), ich["kijun"].to_numpy(dtype=float))
    with np.errstate(invalid="ignore"):
        out["ichimoku9_26_52_26"] = _vote((top > 0) & (cross > 0), (bottom < 0) & (cross < 0),
                                          ~(np.isnan(top) | np.isnan(bottom) | np.isnan(cross)))

    st = atr_trailing_stop(h, lo, c, 14, 3.0)
    trend = st["trend"].to_numpy(dtype=float)
    side = _cmp(x, st["stop"].to_numpy(dtype=float))
    with np.errstate(invalid="ignore"):
        out["atr_stop14_3"] = _vote((trend == 1) & (side > 0), (trend == -1) & (side < 0),
                                    ~(np.isnan(trend) | np.isnan(side)))

    frame = pd.DataFrame({name: out[name] for name, _ in VOTERS}, index=data.index)
    # Un close mancante non vota nulla (i confronti lo danno già NaN; qui per chiarezza).
    return frame.where(pd.Series(defined_c, index=data.index), np.nan, axis=0)


# ----------------------------------------------------------------- Etichette
def _label(buy: int, sell: int, n: int) -> str | None:
    """Etichetta dai conteggi interi: neutro se 10·|b − v| ≤ n, forte se 2·|b − v| > n."""
    if n <= 0:
        return None
    diff = buy - sell
    if 10 * abs(diff) <= n:
        return "neutral"
    strong = 2 * abs(diff) > n
    if diff > 0:
        return "strong_buy" if strong else "buy"
    return "strong_sell" if strong else "sell"


def _counts(votes: list) -> dict:
    buy = sum(1 for v in votes if v == 1)
    sell = sum(1 for v in votes if v == -1)
    neutral = sum(1 for v in votes if v == 0)
    n = buy + sell + neutral
    return {"buy": buy, "sell": sell, "neutral": neutral, "total": n, "missing": len(votes) - n}


def _group_summary(votes: list) -> dict:
    c = _counts(votes)
    label = _label(c["buy"], c["sell"], c["total"])
    return {"label": label, "label_text": LABELS[label] if label else INSUFFICIENT_TEXT,
            "score": round((c["buy"] - c["sell"]) / c["total"], 6) if c["total"] else None, **c}


def summarize(row) -> dict:
    """
    Riepilogo di una riga di `rating_votes`: etichetta, testo, saldo, conteggi, gruppi e voti in
    ordine. Con meno di `MIN_VOTES` votanti calcolabili: `label` e `score` None, «dati
    insufficienti» e `reason`.
    """
    votes = []
    for name, _ in VOTERS:
        v = row[name]
        votes.append(None if v is None or (isinstance(v, float) and math.isnan(v)) or pd.isna(v) else int(v))
    c = _counts(votes)
    label = _label(c["buy"], c["sell"], c["total"]) if c["total"] >= MIN_VOTES else None
    out = {"label": label, "label_text": LABELS[label] if label else INSUFFICIENT_TEXT,
           "score": round((c["buy"] - c["sell"]) / c["total"], 6) if label else None, **c}
    if label is None:
        out["reason"] = INSUFFICIENT_REASON_ONE if c["total"] == 1 else INSUFFICIENT_REASON.format(n=c["total"])
    out["groups"] = {g: _group_summary([v for (name, grp), v in zip(VOTERS, votes) if grp == g]) for g in GROUPS}
    out["votes"] = [{"name": name, "group": grp, "vote": v} for (name, grp), v in zip(VOTERS, votes)]
    return out


def technical_rating(data: pd.DataFrame) -> dict:
    """
    Consenso sull'ultima riga di `data` (che devono essere candele chiuse): `summarize` più `bar`
    (inizio della candela, ISO) e `close`. Nessuna riga: `ValueError` «nessuna candela chiusa».
    """
    if not len(data):
        raise ValueError("dati insufficienti: nessuna candela chiusa")
    votes = rating_votes(data)
    out = {"bar": pd.Timestamp(data.index[-1]).isoformat(), "close": float(data["close"].iloc[-1])}
    out.update(summarize(votes.iloc[-1]))
    return out


# ------------------------------------------------------------ Candele chiuse
def last_closed(data: pd.DataFrame, interval: str, now) -> pd.DataFrame:
    """
    Le sole candele chiuse a `now` (UTC senza fuso): la regola di `TradingEngine._closed_bars`
    senza l'ora del download. L'ultima riga resta solo se inizio + durata + min(1 minuto,
    durata/5) ≤ now; le altre sono chiuse perché ne esiste già una più nuova.
    """
    if not len(data):
        return data
    duration = interval_timedelta(interval)
    end = pd.Timestamp(data.index[-1]) + duration + min(_CLOSE_GRACE, duration / 5)
    return data if end <= pd.Timestamp(now) else data.iloc[:-1]


# ---------------------------------------------------------------------- Pivot
def pivots(daily_closed: pd.DataFrame) -> dict | None:
    """
    Pivot dall'ultima candela giornaliera chiusa (H, L, C). Classici: P = (H + L + C)/3,
    R1 = 2P − L, S1 = 2P − H, R2 = P + (H − L), S2 = P − (H − L), R3 = H + 2(P − L),
    S3 = L − 2(H − P). Fibonacci: P ± 0,382 / 0,618 / 1,000 × (H − L). None senza candele o con
    H, L o C mancanti.
    """
    if not len(daily_closed) or not {"high", "low", "close"} <= set(daily_closed.columns):
        return None
    last = daily_closed.iloc[-1]
    h, lo, c = float(last["high"]), float(last["low"]), float(last["close"])
    if not all(math.isfinite(v) for v in (h, lo, c)):
        return None
    p = (h + lo + c) / 3
    rng = h - lo
    classic = {"P": p, "R1": 2 * p - lo, "R2": p + rng, "R3": h + 2 * (p - lo),
               "S1": 2 * p - h, "S2": p - rng, "S3": lo - 2 * (h - p)}
    fib = {"P": p, "R1": p + 0.382 * rng, "R2": p + 0.618 * rng, "R3": p + rng,
           "S1": p - 0.382 * rng, "S2": p - 0.618 * rng, "S3": p - rng}
    return {"based_on": pd.Timestamp(daily_closed.index[-1]).date().isoformat(), "high": h, "low": lo,
            "close": c, "classic": classic, "fibonacci": fib}
