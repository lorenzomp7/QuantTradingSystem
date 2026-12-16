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

Giro 8 (voce 38, completamento): Parabolic SAR (Wilder, 1978), Ichimoku Kinko
Hyo (Goichi Hosoda) e ATR trailing stop nella forma pubblica stop-and-reverse sul
close (thinkorswim, StockCharts). Codice scritto da zero dalle definizioni
pubbliche, nessuna strategia li usa ancora. SAR e stop sono cicli NumPy con lo
stato in float Python; Ichimoku non restituisce la chikou span (userebbe barre
future) e allinea la nube alla barra in cui il grafico la disegna, calcolata con
le sole barre fino a t − spostamento.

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


# ================================================================ Giro 8
def parabolic_sar(high: pd.Series, low: pd.Series, af_start: float = 0.02, af_step: float = 0.02,
                  af_max: float = 0.2) -> pd.DataFrame:
    """
    Parabolic SAR di Wilder (1978). Colonne `sar` e `trend` (+1.0 lunga, −1.0 corta, NaN).

    Partenza sulle prime due barre valide b0, b1: lunga se H1 − H0 ≥ L0 − L1 (SAR = min(L0, L1),
    EP = max(H0, H1)), altrimenti corta (SAR = max(H0, H1), EP = min(L0, L1)); AF = `af_start`.
    b0 resta NaN, la prima barra definita è b1. Poi, da lunghi:
    cand = SAR + AF·(EP − SAR), limitato a min(cand, L delle due barre valide precedenti); se
    L_t < cand (rottura stretta) si inverte: SAR = max(EP, H_t, H_{t−1}), EP = L_t, AF = af_start;
    altrimenti SAR = cand e, a ogni nuovo massimo sopra EP, EP = H_t e AF = min(AF + af_step, af_max).
    Da corti è simmetrico (max con i massimi, H_t > cand, SAR = min(EP, L_t, L_{t−1})).

    Uso senza look-ahead: il `trend` della riga t è noto alla chiusura di t e decide la posizione
    sulla barra t + 1. Alla barra di inversione `sar` è già il nuovo SAR, calcolato con H_t/L_t.

    La rottura stretta e la partenza possono differire da altre librerie (TA-Lib, per esempio,
    inverte già al tocco): i valori convergono dopo la prima inversione.

    Una barra con H o L NaN vale NaN e lo stato resta com'è: uguale a calcolare su `dropna()`
    e poi `reindex`. Su prezzi fermi SAR = prezzo esatto e trend +1, senza alternanze.
    """
    af_start = _check_positive("af_start", af_start)
    af_step = _check_positive("af_step", af_step)
    af_max = _check_positive("af_max", af_max)
    if af_start > af_max:
        raise ValueError(f"af_start ({af_start!r}) non può superare af_max ({af_max!r}).")
    h_all = high.to_numpy(dtype=float)
    l_all = low.to_numpy(dtype=float)
    sar = np.full(len(h_all), np.nan)
    trend = np.full(len(h_all), np.nan)
    keep = np.flatnonzero(~(np.isnan(h_all) | np.isnan(l_all)))
    if len(keep) >= 2:
        h = [float(v) for v in h_all[keep]]
        lo = [float(v) for v in l_all[keep]]
        up = h[1] - h[0] >= lo[0] - lo[1]
        if up:
            s, ep = min(lo[0], lo[1]), max(h[0], h[1])
        else:
            s, ep = max(h[0], h[1]), min(lo[0], lo[1])
        af = af_start
        sar[keep[1]] = s
        trend[keep[1]] = 1.0 if up else -1.0
        for j in range(2, len(h)):
            if up:
                cand = min(s + af * (ep - s), lo[j - 1], lo[j - 2])
                if lo[j] < cand:
                    s, up, ep, af = max(ep, h[j], h[j - 1]), False, lo[j], af_start
                else:
                    s = cand
                    if h[j] > ep:
                        ep, af = h[j], min(af + af_step, af_max)
            else:
                cand = max(s + af * (ep - s), h[j - 1], h[j - 2])
                if h[j] > cand:
                    s, up, ep, af = min(ep, lo[j], lo[j - 1]), True, h[j], af_start
                else:
                    s = cand
                    if lo[j] < ep:
                        ep, af = lo[j], min(af + af_step, af_max)
            sar[keep[j]] = s
            trend[keep[j]] = 1.0 if up else -1.0
    return pd.DataFrame({"sar": sar, "trend": trend}, index=high.index)


def ichimoku(high: pd.Series, low: pd.Series, tenkan: int = 9, kijun: int = 26, senkou: int = 52,
             displacement: int = 26) -> pd.DataFrame:
    """
    Ichimoku Kinko Hyo di Goichi Hosoda, senza look-ahead. Colonne:
    `tenkan` e `kijun` = metà del canale di Donchian su `tenkan` e `kijun` barre (barra corrente
    compresa); `senkou_a` = (tenkan + kijun)/2 e `senkou_b` = metà del canale su `senkou` barre,
    **spostati in avanti** di `displacement`: la riga t contiene la nube che il grafico disegna
    sulla barra t, calcolata con le sole barre fino a t − displacement. Nessun valore proiettato
    oltre l'ultima barra; per i valori «di testa» (quelli che il grafico disegna nel futuro) si
    chiama con `displacement=0`. TradingView sposta la nube di displacement − 1 barre: per
    confrontare con i suoi valori si usa `displacement=25`.

    La chikou span (close spostato indietro) NON è restituita: alla barra t userebbe il close di
    t + displacement. Il confronto equivalente senza futuro è close contro
    `close.shift(displacement)`.

    Prima barra definita con i predefiniti 9/26/52/26: tenkan 8, kijun 25, senkou_a 51, senkou_b 77.
    Un NaN in H o L dà NaN finché la finestra lo contiene. Prezzi fermi: livello esatto ovunque.
    """
    tenkan = _check_window("tenkan", tenkan)
    kijun = _check_window("kijun", kijun)
    senkou = _check_window("senkou", senkou)
    displacement = _check_window("displacement", displacement, 0)
    conv = donchian(high, low, tenkan)["middle"]
    base = donchian(high, low, kijun)["middle"]
    span_b = donchian(high, low, senkou)["middle"]
    return pd.DataFrame({
        "tenkan": conv.to_numpy(dtype=float),
        "kijun": base.to_numpy(dtype=float),
        "senkou_a": ((conv + base) / 2).shift(displacement).to_numpy(dtype=float),
        "senkou_b": span_b.shift(displacement).to_numpy(dtype=float),
    }, index=high.index)


def atr_trailing_stop(high: pd.Series, low: pd.Series, close: pd.Series, window: int = 14,
                      k: float = 3.0) -> pd.DataFrame:
    """
    ATR trailing stop nella forma pubblica stop-and-reverse sul close (thinkorswim ATRTrailingStop,
    StockCharts «ATR Trailing Stops»). Colonne `stop` e `trend` (+1.0 lunga, −1.0 corta, NaN).
    Corrisponde alla forma «unmodified» di thinkorswim con ATR di Wilder, stop dal close corrente e
    rottura stretta. 14 barre e 3 ATR sono una scelta del progetto, non verificata su Plus500.
    Altre piattaforme usano altri predefiniti e varianti (per esempio StockCharts: ATR a 21 periodi,
    moltiplicatore 3 e stop lungo dal close più alto invece che dal close corrente), quindi i numeri
    possono differire.

    A = `atr(high, low, close, window)`. Partenza alla prima barra con close e A validi: lunga,
    stop = C − k·A. Da lunghi: se C_t < stop_{t−1} (rottura stretta) si va corti con
    stop = C_t + k·A_t, altrimenti stop = max(stop_{t−1}, C_t − k·A_t). Da corti: se
    C_t > stop_{t−1} si va lunghi con stop = C_t − k·A_t, altrimenti stop = min(stop_{t−1}, C_t + k·A_t).
    Uso long-only: barre con trend +1; la riga t si confronta con il close di t + 1.

    Una barra con close o A NaN vale NaN e lo stato resta com'è (un close NaN alla barra j dà NaN
    anche in j + 1, dove manca il close precedente per il true range). Prezzi fermi: A = 0,
    stop = prezzo, trend +1.
    """
    window = _check_window("window", window)
    k = _check_positive("k", k)
    c = close.to_numpy(dtype=float)
    a = atr(high, low, close, window).to_numpy(dtype=float)
    stop = np.full(len(c), np.nan)
    trend = np.full(len(c), np.nan)
    level = None
    up = True
    for i in range(len(c)):
        ci, ai = float(c[i]), float(a[i])
        if np.isnan(ci) or np.isnan(ai):
            continue
        if level is None:
            level, up = ci - k * ai, True
        elif up:
            if ci < level:
                level, up = ci + k * ai, False
            else:
                level = max(level, ci - k * ai)
        else:
            if ci > level:
                level, up = ci - k * ai, True
            else:
                level = min(level, ci + k * ai)
        stop[i] = level
        trend[i] = 1.0 if up else -1.0
    return pd.DataFrame({"stop": stop, "trend": trend}, index=high.index)
