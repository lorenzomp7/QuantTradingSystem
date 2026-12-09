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
