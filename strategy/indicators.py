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
%R −50, CCI 0, MFI 50, +DI/−DI 0, DX 0, bande di Bollinger chiuse sul prezzo.
Bollinger e CCI si calcolano finestra per finestra con NumPy, non con
`rolling().std()`, che con pandas 2 e 3 dà numeri diversi dopo salti di livello
e su prezzi fermi.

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


def _check_positive(name: str, value) -> float:
    """Numero finito > 0 (niente booleani né testo), altrimenti `ValueError`."""
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
        raise ValueError(f"{name} deve essere un numero > 0, ricevuto {value!r}.")
    if not np.isfinite(value) or value <= 0:
        raise ValueError(f"{name} deve essere un numero finito > 0, ricevuto {value!r}.")
    return float(value)


def _float(s: pd.Series) -> pd.Series:
    return s.astype(float)


def _rolling_windows(x: np.ndarray, window: int):
    """
    Finestre di `window` barre che finiscono alle barre window−1, …, n−1 (`sliding_window_view`),
    la loro media e se sono ferme (massimo = minimo). Ogni finestra si calcola da sé, senza le somme
    «online» di `rolling()`: niente errore che si trascina dopo un salto di livello, e stessi numeri
    con pandas 2 (server) e 3 (browser). None se le barre sono meno di `window`.
    """
    if len(x) < window:
        return None
    win = np.lib.stride_tricks.sliding_window_view(x, window)
    return win, win.mean(axis=1), win.max(axis=1) == win.min(axis=1)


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
    `window − 1` (il true range della barra 0 è H − L; dentro `adx` invece la barra 0 non
    ha TR, perché +DM e −DM partono dalla barra 1).
    """
    window = _check_window("window", window)
    return wilder_average(true_range(high, low, close), window)


def bollinger(close: pd.Series, window: int = 20, k: float = 2.0) -> pd.DataFrame:
    """
    Bande di Bollinger: `middle` = media semplice di `window` close, `upper`/`lower` =
    middle ± k·σ, con σ deviazione standard della popolazione (ddof = 0) sulla stessa
    finestra, calcolate finestra per finestra (`_rolling_windows`). Finestra ferma
    (massimo = minimo): middle = quel prezzo e σ = 0, anche per prezzi non esatti in binario
    come 1.1. Una finestra con un NaN dà NaN. Prima barra definita: `window − 1`.
    """
    window = _check_window("window", window, 2)
    k = _check_positive("k", k)
    c = _float(close)
    x = c.to_numpy(dtype=float)
    middle = np.full(len(x), np.nan)
    sigma = np.full(len(x), np.nan)
    rolled = _rolling_windows(x, window)
    if rolled is not None:
        win, mean, flat = rolled
        sd = np.sqrt(((win - mean[:, None]) ** 2).mean(axis=1))
        middle[window - 1:] = np.where(flat, win[:, -1], mean)
        sigma[window - 1:] = np.where(flat, 0.0, sd)
    return pd.DataFrame({"middle": middle, "upper": middle + k * sigma, "lower": middle - k * sigma},
                        index=c.index)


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
    tutto sulle ultime `window` barre. 0 se la finestra è ferma (massimo = minimo del prezzo
    tipico: con prezzi come 1.1 la media non torna esatta e il rapporto di due residui darebbe
    ±66,67) o se la deviazione media è nulla. Prima barra definita: `window − 1`.
    """
    window = _check_window("window", window, 2)
    constant = _check_positive("constant", constant)
    tp = (_float(high) + _float(low) + _float(close)) / 3
    x = tp.to_numpy(dtype=float)
    mean = np.full(len(x), np.nan)
    dev = np.full(len(x), np.nan)
    flat = np.zeros(len(x), dtype=bool)
    rolled = _rolling_windows(x, window)
    if rolled is not None:
        win, m, still = rolled
        mean[window - 1:] = m
        dev[window - 1:] = np.abs(win - m[:, None]).mean(axis=1)
        flat[window - 1:] = still
    with np.errstate(divide="ignore", invalid="ignore"):
        out = (x - mean) / (constant * dev)
    out = np.where(flat | (dev == 0), 0.0, out)
    return pd.Series(out, index=tp.index)


def obv(close: pd.Series, volume: pd.Series) -> pd.Series:
    """
    On-Balance Volume di Granville: 0 sulla prima barra, poi si somma il volume se il
    close sale, si sottrae se scende, niente se è uguale. Nessun riscaldamento; il
    livello dipende da dove comincia la serie, le variazioni no.

    NaN: una barra con close o volume NaN vale NaN e non contribuisce; non contribuisce
    nemmeno la barra dopo un close NaN (manca il confronto). Il livello riprende da lì,
    con le barre mancanti saltate.
    """
    c, v = _float(close), _float(volume)
    direction = np.sign(c.diff()).fillna(0.0)
    level = (direction * v.fillna(0.0)).cumsum()
    return level.where(c.notna() & v.notna())


def adx(high: pd.Series, low: pd.Series, close: pd.Series, window: int = 14) -> pd.DataFrame:
    """
    Directional Movement di Wilder. Dalla barra 1:
    +DM = H_t − H_{t−1} se è > 0 e > L_{t−1} − L_t, altrimenti 0;
    −DM = L_{t−1} − L_t se è > 0 e > H_t − H_{t−1}, altrimenti 0;
    TR = true range con il close precedente (qui manca sulla barra 0, mentre `atr()` usa
    TR₀ = H − L: per questo l'ATR parte dalla barra n−1 e i DI dalla n). TR, +DM e −DM hanno
    la stessa maschera dei NaN: una barra in cui ne manca uno si salta in tutti e tre, così
    le tre medie restano allineate. Medie di Wilder di TR, +DM e −DM
    (`wilder_average`, il rapporto è quello delle somme di Wilder): +DI = 100·+DM/TR,
    −DI = 100·−DM/TR, definiti dalla barra `window`; DX = 100·|+DI − −DI|/(+DI + −DI);
    `adx` = media di Wilder di DX, definita dalla barra `2·window − 1`. Con TR medio
    nullo +DI e −DI valgono 0, con +DI + −DI = 0 DX vale 0.
    """
    window = _check_window("window", window, 2)
    h, lo = _float(high), _float(low)
    up = h.diff()
    down = -lo.diff()
    tr = true_range(high, low, close)
    if len(tr):
        tr.iloc[0] = np.nan                      # il movimento direzionale parte dalla barra 1
    ok = up.notna() & down.notna() & tr.notna()
    plus_dm = up.where((up > down) & (up > 0), 0.0).where(ok)
    minus_dm = down.where((down > up) & (down > 0), 0.0).where(ok)
    tr = tr.where(ok)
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
