"""
strategy/indicators.py
======================
Indicatori tecnici calcolati solo con dati passati (nessuna finestra centrata).

Formule standard, con gli stessi parametri predefiniti di pandas_ta usati nella
tesi THESIS-fuzzylogic-stocks (alessandroiva): RSI 14 di Wilder, MACD 12/26/9,
stocastico %K 14 lisciato su 3. Codice scritto da zero (la repo della tesi non
ha licenza).

Giro 5 (voce 38): ATR e ADX di Wilder, bande di Bollinger, canale di Donchian,
Williams %R, CCI, OBV e MFI, scritti dalle definizioni pubbliche (J. Welles
Wilder, «New Concepts in Technical Trading Systems», 1978; John Bollinger;
Richard Donchian; Larry Williams; Donald Lambert, 1980; Joseph Granville, 1963;
Gene Quong e Avrum Soudack), senza codice preso da librerie. Il valore alla
barra t usa solo le barre fino a t: calcolato su `data[:t+1]` è uguale a quello
sulla serie intera (`tests/test_indicators.py`). Prima della barra in cui la
finestra è piena il valore è NaN; OBV non ha riscaldamento. Su prezzi fermi
(intervallo nullo) i rapporti danno il valore neutro invece di NaN: Williams
%R −50, CCI 0, MFI 50, +DI/−DI 0, DX 0.

Solo NumPy e pandas a livello di modulo: il file gira anche nel browser
(Pyodide, pandas 3).
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def rsi(close: pd.Series, window: int = 14) -> pd.Series:
    """RSI di Wilder: medie esponenziali con α = 1/window di guadagni e perdite."""
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / window, adjust=False, min_periods=window).mean()
    loss = (-delta).clip(lower=0).ewm(alpha=1 / window, adjust=False, min_periods=window).mean()
    with np.errstate(divide="ignore", invalid="ignore"):
        out = 100 - 100 / (1 + gain / loss)
    out[(gain == 0) & (loss == 0)] = 50.0          # prezzo fermo: neutro
    return out.where(gain.notna())


def macd_histogram(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.Series:
    """Istogramma MACD: (EMA veloce − EMA lenta) − sua EMA di segnale. NaN per le prime slow−1 barre."""
    ema = lambda s, n: s.ewm(span=n, adjust=False).mean()  # noqa: E731
    line = ema(close, fast) - ema(close, slow)
    hist = line - ema(line, signal)
    hist.iloc[: slow - 1] = np.nan
    return hist


def stochastic_k(high: pd.Series, low: pd.Series, close: pd.Series, window: int = 14, smooth: int = 3) -> pd.Series:
    """%K lisciato: media su `smooth` barre di 100 × (close − minimo) / (massimo − minimo)."""
    lowest = low.rolling(window, min_periods=window).min()
    highest = high.rolling(window, min_periods=window).max()
    span = highest - lowest
    raw = 100 * (close - lowest) / span.where(span > 0)
    raw = raw.where(span != 0, 50.0).where(span.notna())
    return raw.rolling(smooth, min_periods=smooth).mean()


# ================================================================ Giro 5
def _check_window(name: str, value, minimum: int = 1) -> int:
    """Finestra intera >= `minimum` (niente booleani né decimali), altrimenti `ValueError`."""
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)) or int(value) < minimum:
        raise ValueError(f"{name} deve essere un intero >= {minimum}, ricevuto {value!r}.")
    return int(value)


def _float(s: pd.Series) -> pd.Series:
    return s.astype(float)


def wilder_average(values: pd.Series, window: int) -> pd.Series:
    """
    Media di Wilder (RMA): il primo valore è la media semplice dei primi `window`
    valori non NaN, alla barra dell'ultimo di essi; poi
    M_t = (M_{t−1}·(window − 1) + x_t) / window. I NaN iniziali si saltano; un NaN
    dopo il seme dà NaN su quella barra e la media riparte dal valore precedente.
    """
    window = _check_window("window", window)
    x = values.to_numpy(dtype=float)
    out = np.full(len(x), np.nan)
    seen = 0
    total = 0.0
    prev = np.nan
    for i, v in enumerate(x):
        if np.isnan(v):
            continue
        if seen < window:
            total += v
            seen += 1
            if seen == window:
                prev = total / window
                out[i] = prev
        else:
            prev = (prev * (window - 1) + v) / window
            out[i] = prev
    return pd.Series(out, index=values.index)


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    """
    True range di Wilder: max(H − L, |H − C_{t−1}|, |L − C_{t−1}|). Sulla prima barra,
    senza close precedente, vale H − L.
    """
    h, lo, c = _float(high), _float(low), _float(close)
    prev = c.shift(1)
    tr = pd.concat([h - lo, (h - prev).abs(), (lo - prev).abs()], axis=1).max(axis=1, skipna=False)
    if len(tr):
        tr.iloc[0] = h.iloc[0] - lo.iloc[0]
    return tr


def atr(high: pd.Series, low: pd.Series, close: pd.Series, window: int = 14) -> pd.Series:
    """
    Average True Range di Wilder: media di Wilder del true range. Prima barra definita:
    `window − 1` (il true range della barra 0 è H − L).
    """
    window = _check_window("window", window)
    return wilder_average(true_range(high, low, close), window)


def bollinger(close: pd.Series, window: int = 20, k: float = 2.0) -> pd.DataFrame:
    """
    Bande di Bollinger: `middle` = media semplice di `window` close, `upper`/`lower` =
    middle ± k·σ, con σ deviazione standard della popolazione (ddof = 0) sulla stessa
    finestra. Prima barra definita: `window − 1`.
    """
    window = _check_window("window", window, 2)
    if not np.isfinite(k) or k <= 0:
        raise ValueError(f"k deve essere un numero > 0, ricevuto {k!r}.")
    c = _float(close)
    roll = c.rolling(window, min_periods=window)
    middle = roll.mean()
    sigma = roll.std(ddof=0)
    return pd.DataFrame({"middle": middle, "upper": middle + k * sigma, "lower": middle - k * sigma})


def donchian(high: pd.Series, low: pd.Series, window: int = 20) -> pd.DataFrame:
    """
    Canale di Donchian sulle ultime `window` barre, **barra corrente compresa**:
    `upper` = massimo dei massimi, `lower` = minimo dei minimi, `middle` = la loro media.
    Per una rottura («close sopra il massimo delle barre precedenti») si confronta con
    `upper.shift(1)`. Prima barra definita: `window − 1`.
    """
    window = _check_window("window", window)
    upper = _float(high).rolling(window, min_periods=window).max()
    lower = _float(low).rolling(window, min_periods=window).min()
    return pd.DataFrame({"upper": upper, "lower": lower, "middle": (upper + lower) / 2})


def williams_r(high: pd.Series, low: pd.Series, close: pd.Series, window: int = 14) -> pd.Series:
    """
    Williams %R = −100·(massimo − close)/(massimo − minimo) sulle ultime `window` barre,
    tra −100 e 0; −50 se massimo = minimo. Prima barra definita: `window − 1`.
    """
    window = _check_window("window", window)
    channel = donchian(high, low, window)
    span = channel["upper"] - channel["lower"]
    raw = -100 * (channel["upper"] - _float(close)) / span.where(span > 0)
    return raw.where(span != 0, -50.0).where(span.notna())


def cci(high: pd.Series, low: pd.Series, close: pd.Series, window: int = 20, constant: float = 0.015) -> pd.Series:
    """
    Commodity Channel Index di Lambert: prezzo tipico TP = (H + L + C)/3,
    CCI = (TP − media(TP)) / (constant · deviazione media assoluta di TP dalla sua media),
    tutto sulle ultime `window` barre; 0 se la deviazione media è nulla. Prima barra
    definita: `window − 1`.
    """
    window = _check_window("window", window, 2)
    if not np.isfinite(constant) or constant <= 0:
        raise ValueError(f"constant deve essere un numero > 0, ricevuto {constant!r}.")
    tp = (_float(high) + _float(low) + _float(close)) / 3
    x = tp.to_numpy(dtype=float)
    mean = np.full(len(x), np.nan)
    dev = np.full(len(x), np.nan)
    if len(x) >= window:
        win = np.lib.stride_tricks.sliding_window_view(x, window)
        m = win.mean(axis=1)
        mean[window - 1:] = m
        dev[window - 1:] = np.abs(win - m[:, None]).mean(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = (x - mean) / (constant * dev)
    out = np.where(dev == 0, 0.0, out)
    return pd.Series(out, index=tp.index)


def obv(close: pd.Series, volume: pd.Series) -> pd.Series:
    """
    On-Balance Volume di Granville: 0 sulla prima barra, poi si somma il volume se il
    close sale, si sottrae se scende, niente se è uguale. Nessun riscaldamento; il
    livello dipende da dove comincia la serie, le variazioni no.
    """
    c = _float(close)
    direction = np.sign(c.diff()).fillna(0.0)
    return (direction * _float(volume)).cumsum()


def adx(high: pd.Series, low: pd.Series, close: pd.Series, window: int = 14) -> pd.DataFrame:
    """
    Directional Movement di Wilder. Dalla barra 1:
    +DM = H_t − H_{t−1} se è > 0 e > L_{t−1} − L_t, altrimenti 0;
    −DM = L_{t−1} − L_t se è > 0 e > H_t − H_{t−1}, altrimenti 0;
    TR = true range con il close precedente. Medie di Wilder di TR, +DM e −DM
    (`wilder_average`, il rapporto è quello delle somme di Wilder): +DI = 100·+DM/TR,
    −DI = 100·−DM/TR, definiti dalla barra `window`; DX = 100·|+DI − −DI|/(+DI + −DI);
    `adx` = media di Wilder di DX, definita dalla barra `2·window − 1`. Con TR medio
    nullo +DI e −DI valgono 0, con +DI + −DI = 0 DX vale 0.
    """
    window = _check_window("window", window, 2)
    h, lo = _float(high), _float(low)
    up = h.diff()
    down = -lo.diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0).where(up.notna())
    minus_dm = down.where((down > up) & (down > 0), 0.0).where(down.notna())
    tr = true_range(high, low, close)
    if len(tr):
        tr.iloc[0] = np.nan                      # il movimento direzionale parte dalla barra 1
    tr_avg = wilder_average(tr, window)
    with np.errstate(divide="ignore", invalid="ignore"):
        plus_di = (100 * wilder_average(plus_dm, window) / tr_avg).where(tr_avg != 0, 0.0).where(tr_avg.notna())
        minus_di = (100 * wilder_average(minus_dm, window) / tr_avg).where(tr_avg != 0, 0.0).where(tr_avg.notna())
        total = plus_di + minus_di
        dx = (100 * (plus_di - minus_di).abs() / total).where(total != 0, 0.0).where(total.notna())
    return pd.DataFrame({"plus_di": plus_di, "minus_di": minus_di, "adx": wilder_average(dx, window)})


def mfi(high: pd.Series, low: pd.Series, close: pd.Series, volume: pd.Series, window: int = 14) -> pd.Series:
    """
    Money Flow Index: prezzo tipico TP = (H + L + C)/3, flusso = TP·volume, positivo se
    TP sale rispetto alla barra prima, negativo se scende, nessuno se uguale (e sulla
    barra 0). MFI = 100·positivo/(positivo + negativo) sulle ultime `window` barre,
    cioè 100 − 100/(1 + rapporto); 50 se non c'è flusso. Prima barra definita: `window`.
    """
    window = _check_window("window", window)
    tp = (_float(high) + _float(low) + _float(close)) / 3
    flow = tp * _float(volume)
    change = tp.diff()
    pos = flow.where(change > 0, 0.0).where(change.notna())
    neg = flow.where(change < 0, 0.0).where(change.notna())
    pos_sum = pos.rolling(window, min_periods=window).sum()
    neg_sum = neg.rolling(window, min_periods=window).sum()
    total = pos_sum + neg_sum
    with np.errstate(divide="ignore", invalid="ignore"):
        out = 100 * pos_sum / total
    return out.where(total != 0, 50.0).where(total.notna())
