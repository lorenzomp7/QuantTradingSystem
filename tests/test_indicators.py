"""
Indicatori di strategy/indicators.py (giro 5, voce 38).

Per ognuno: valori calcolati a mano su sei barre con finestra 3 (frazioni esatte nei commenti), NaN nel
riscaldamento e nessun look-ahead: il valore alla barra t calcolato su data[:t+1] è quello calcolato
sulla serie intera, per ogni t. I test girano con pandas 2 e 3 (Pyodide ha pandas 3).
"""

import math
from fractions import Fraction

import numpy as np
import pandas as pd
import pytest

from strategy import indicators as ind
from utils.data_fetcher import generate_mock_ohlcv

# Sei barre: high, low, close, volume.
H = [10.0, 11.0, 12.0, 11.0, 13.0, 12.0]
L = [8.0, 9.0, 9.0, 8.0, 10.0, 10.0]
C = [9.0, 10.0, 11.0, 9.0, 12.0, 11.0]
V = [100.0, 200.0, 150.0, 300.0, 250.0, 100.0]
NAN = float("nan")


@pytest.fixture
def bars() -> pd.DataFrame:
    idx = pd.date_range("2025-01-06", periods=6, freq="B")
    return pd.DataFrame({"open": C, "high": H, "low": L, "close": C, "volume": V}, index=idx)


def _close(values, expected):
    np.testing.assert_allclose(np.asarray(values, dtype=float), np.asarray(expected, dtype=float),
                               rtol=1e-12, atol=1e-12, equal_nan=True)


# ------------------------------------------------------------- Valori a mano
def test_atr_wilder_by_hand(bars):
    # TR: barra 0 = H − L = 2; poi max(H − L, |H − C_prec|, |L − C_prec|) = 2, 3, 3, 4, 2.
    # ATR alla barra 2 = media dei primi tre TR = 7/3; poi ATR_t = (2·ATR_{t−1} + TR_t) / 3.
    out = ind.atr(bars["high"], bars["low"], bars["close"], window=3)
    _close(ind.true_range(bars["high"], bars["low"], bars["close"]), [2, 2, 3, 3, 4, 2])
    _close(out, [NAN, NAN, 7 / 3, 23 / 9, 82 / 27, 218 / 81])
    assert out.index.equals(bars.index)


def test_bollinger_by_hand(bars):
    # Media 3 dei close e deviazione standard della popolazione (ddof = 0), bande a ±2σ.
    # Barre 2 e 3: media 10, σ = √(2/3); barre 4 e 5: media 32/3, σ = √14 / 3.
    out = ind.bollinger(bars["close"], window=3, k=2.0)
    assert list(out.columns) == ["middle", "upper", "lower"]
    s1, s2 = math.sqrt(2 / 3), math.sqrt(14) / 3
    _close(out["middle"], [NAN, NAN, 10, 10, 32 / 3, 32 / 3])
    _close(out["upper"], [NAN, NAN, 10 + 2 * s1, 10 + 2 * s1, 32 / 3 + 2 * s2, 32 / 3 + 2 * s2])
    _close(out["lower"], [NAN, NAN, 10 - 2 * s1, 10 - 2 * s1, 32 / 3 - 2 * s2, 32 / 3 - 2 * s2])


def test_donchian_by_hand(bars):
    # Massimo dei massimi e minimo dei minimi delle ultime 3 barre, barra corrente compresa.
    out = ind.donchian(bars["high"], bars["low"], window=3)
    assert list(out.columns) == ["upper", "lower", "middle"]
    _close(out["upper"], [NAN, NAN, 12, 12, 13, 13])
    _close(out["lower"], [NAN, NAN, 8, 8, 8, 8])
    _close(out["middle"], [NAN, NAN, 10, 10, 10.5, 10.5])


def test_williams_r_by_hand(bars):
    # %R = −100 · (massimo − close) / (massimo − minimo): (12−11)/4, (12−9)/4, (13−12)/5, (13−11)/5.
    _close(ind.williams_r(bars["high"], bars["low"], bars["close"], window=3), [NAN, NAN, -25, -75, -20, -40])


def test_cci_by_hand(bars):
    # Prezzo tipico (H + L + C)/3 = 9, 10, 32/3, 28/3, 35/3, 11.
    # Barra 2: media 89/9, deviazione media 16/27, CCI = (7/9) / (0,015 · 16/27) = 87,5.
    # Barra 3: media 10, dev. 4/9 -> −100. Barra 4: media 95/9, dev. 22/27 -> 1000/11. Barra 5: dev. 8/9 -> 25.
    _close(ind.cci(bars["high"], bars["low"], bars["close"], window=3), [NAN, NAN, 87.5, -100, 1000 / 11, 25])


def test_obv_by_hand(bars):
    # Barra 0 = 0; poi + volume se il close sale, − se scende, invariato se uguale.
    _close(ind.obv(bars["close"], bars["volume"]), [0, 200, 350, 50, 300, 200])
    flat = pd.Series([5.0, 5.0, 6.0, 6.0, 4.0])
    _close(ind.obv(flat, pd.Series([10.0, 20.0, 30.0, 40.0, 50.0])), [0, 0, 30, 30, -20])


def test_adx_by_hand(bars):
    # Dalla barra 1: +DM = 1, 1, 0, 2, 0; −DM = 0, 0, 1, 0, 0; TR = 2, 3, 3, 4, 2.
    # Medie di Wilder (seme = media delle prime 3, alla barra 3): TR 8/3, +DM 2/3, −DM 1/3
    #   -> +DI 25, −DI 12,5, DX 100/3. Barra 4: TR 28/9, +DM 10/9, −DM 2/9 -> +DI 250/7, −DI 50/7, DX 200/3.
    #   Barra 5: TR 74/27, +DM 20/27, −DM 4/27 -> +DI 1000/37, −DI 200/37, DX 200/3.
    # ADX alla barra 2·3 − 1 = 5: media dei primi tre DX = 500/9.
    out = ind.adx(bars["high"], bars["low"], bars["close"], window=3)
    assert list(out.columns) == ["plus_di", "minus_di", "adx"]
    _close(out["plus_di"], [NAN, NAN, NAN, 25, 250 / 7, 1000 / 37])
    _close(out["minus_di"], [NAN, NAN, NAN, 12.5, 50 / 7, 200 / 37])
    _close(out["adx"], [NAN, NAN, NAN, NAN, NAN, 500 / 9])


def test_adx_recursion_after_the_seed():
    # Una barra in più con lo stesso schema: ADX_6 = (2 · ADX_5 + DX_6) / 3.
    h, lo, c = pd.Series(H + [14.0]), pd.Series(L + [11.0]), pd.Series(C + [13.0])
    out = ind.adx(h, lo, c, window=3)
    # Barra 6: +DM = 14 − 12 = 2, −DM 0, TR = max(3, |14 − 11|, |11 − 11|) = 3.
    tr, pdm, mdm = (2 * 74 / 27 + 3) / 3, (2 * 20 / 27 + 2) / 3, (2 * 4 / 27) / 3
    plus, minus = 100 * pdm / tr, 100 * mdm / tr
    dx = 100 * abs(plus - minus) / (plus + minus)
    assert out["adx"].iloc[6] == pytest.approx((2 * 500 / 9 + dx) / 3, rel=1e-12)


def test_mfi_by_hand(bars):
    # Flusso = prezzo tipico · volume: 900, 2000, 1600, 2800, 8750/3, 1100. Positivo se il prezzo tipico
    # sale (barre 1, 2, 4), negativo se scende (3, 5). MFI = 100 · positivo / (positivo + negativo) su 3 barre:
    # barra 3: 3600 / 6400 -> 56,25; barra 4: (13550/3) / (13550/3 + 2800) -> 27100/439;
    # barra 5: (8750/3) / (8750/3 + 3900) -> 17500/409.
    _close(ind.mfi(bars["high"], bars["low"], bars["close"], bars["volume"], window=3),
           [NAN, NAN, NAN, 56.25, 27100 / 439, 17500 / 409])


# --------------------------------------------------- Casi limite e parametri
def test_flat_prices_give_neutral_values():
    idx = pd.date_range("2025-01-06", periods=8, freq="B")
    flat = pd.Series(50.0, index=idx)
    vol = pd.Series(10.0, index=idx)
    assert (ind.williams_r(flat, flat, flat, window=3).iloc[2:] == -50.0).all()
    assert (ind.cci(flat, flat, flat, window=3).iloc[2:] == 0.0).all()
    assert (ind.mfi(flat, flat, flat, vol, window=3).iloc[3:] == 50.0).all()
    assert (ind.atr(flat, flat, flat, window=3).iloc[2:] == 0.0).all()
    out = ind.adx(flat, flat, flat, window=3)
    assert (out.iloc[3:][["plus_di", "minus_di"]] == 0.0).all().all() and (out["adx"].iloc[5:] == 0.0).all()
    band = ind.bollinger(flat, window=3)
    assert (band["upper"].iloc[2:] == 50.0).all() and (band["lower"].iloc[2:] == 50.0).all()
    # Giro 8: SAR e stop ATR sul prezzo, sempre lunghi; Ichimoku sul prezzo in tutte e quattro le colonne.
    sar = ind.parabolic_sar(flat, flat)
    assert (sar["sar"].iloc[1:] == 50.0).all() and (sar["trend"].iloc[1:] == 1.0).all()
    trail = ind.atr_trailing_stop(flat, flat, flat, window=3)
    assert (trail["stop"].iloc[2:] == 50.0).all() and (trail["trend"].iloc[2:] == 1.0).all()
    cloud = ind.ichimoku(flat, flat, tenkan=2, kijun=3, senkou=4, displacement=2)
    for col, first in {"tenkan": 1, "kijun": 2, "senkou_a": 4, "senkou_b": 5}.items():
        assert (cloud[col].iloc[first:] == 50.0).all(), col


def test_only_rising_money_flow_is_100():
    up = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
    assert ind.mfi(up, up, up, pd.Series(1.0, index=up.index), window=3).iloc[3:].tolist() == [100.0, 100.0]


@pytest.mark.parametrize("call", [
    lambda s: ind.atr(s, s, s, window=0),
    lambda s: ind.bollinger(s, window=1),
    lambda s: ind.bollinger(s, window=3, k=0),
    lambda s: ind.donchian(s, s, window=0),
    lambda s: ind.williams_r(s, s, s, window=0),
    lambda s: ind.cci(s, s, s, window=1),
    lambda s: ind.adx(s, s, s, window=1),
    lambda s: ind.mfi(s, s, s, s, window=0),
    lambda s: ind.atr(s, s, s, window=2.5),
    lambda s: ind.atr(s, s, s, window=True),
])
def test_invalid_windows_raise(call):
    with pytest.raises(ValueError):
        call(pd.Series([1.0, 2.0, 3.0]))


def test_short_series_is_all_nan():
    s = pd.Series([1.0, 2.0])
    assert ind.atr(s, s, s, window=3).isna().all()
    assert ind.adx(s, s, s, window=3).isna().all().all()
    assert ind.mfi(s, s, s, s, window=3).isna().all()


def test_inputs_are_not_modified(bars):
    before = bars.copy()
    _all(bars)
    pd.testing.assert_frame_equal(bars, before)


# ---------------------------------------------------- Riscaldamento e look-ahead
WINDOW = 14
# Prima barra definita di ogni colonna con finestra 14 (OBV non ha riscaldamento).
FIRST_VALID = {"atr": 13, "bb_middle": 19, "bb_upper": 19, "bb_lower": 19, "dc_upper": 19, "dc_lower": 19,
               "dc_middle": 19, "williams_r": 13, "cci": 19, "obv": 0, "plus_di": 14, "minus_di": 14,
               "adx": 27, "mfi": 14,
               # Giro 8: PSAR dalla barra 1; Ichimoku 9/26/52 spostato di 26 (8, 25, 51, 77); stop ATR 14 dalla 13.
               "psar": 1, "psar_trend": 1, "tenkan": 8, "kijun": 25, "senkou_a": 51, "senkou_b": 77,
               "atr_stop": 13, "atr_stop_trend": 13}


def _all(df: pd.DataFrame) -> pd.DataFrame:
    h, lo, c, v = df["high"], df["low"], df["close"], df["volume"]
    bb = ind.bollinger(c)                          # predefiniti: 20 barre, 2σ
    dc = ind.donchian(h, lo)                       # predefinito: 20 barre
    dmi = ind.adx(h, lo, c, WINDOW)
    sar = ind.parabolic_sar(h, lo)                 # predefiniti: 0,02 / 0,02 / 0,2
    cloud = ind.ichimoku(h, lo)                    # predefiniti: 9 / 26 / 52, spostamento 26
    trail = ind.atr_trailing_stop(h, lo, c)        # predefiniti: 14 barre, 3 ATR
    return pd.DataFrame({
        "atr": ind.atr(h, lo, c, WINDOW),
        "bb_middle": bb["middle"], "bb_upper": bb["upper"], "bb_lower": bb["lower"],
        "dc_upper": dc["upper"], "dc_lower": dc["lower"], "dc_middle": dc["middle"],
        "williams_r": ind.williams_r(h, lo, c, WINDOW),
        "cci": ind.cci(h, lo, c),                  # predefinito: 20 barre
        "obv": ind.obv(c, v),
        "plus_di": dmi["plus_di"], "minus_di": dmi["minus_di"], "adx": dmi["adx"],
        "mfi": ind.mfi(h, lo, c, v, WINDOW),
        "psar": sar["sar"], "psar_trend": sar["trend"],
        "tenkan": cloud["tenkan"], "kijun": cloud["kijun"], "senkou_a": cloud["senkou_a"],
        "senkou_b": cloud["senkou_b"],
        "atr_stop": trail["stop"], "atr_stop_trend": trail["trend"],
    })


@pytest.fixture(scope="module", params=[("SPY", "2y", "1d"), ("BTC-USD", "5d", "5m")], ids=["spy_1d", "btc_5m"])
def market(request) -> pd.DataFrame:
    return generate_mock_ohlcv(request.param[0], period=request.param[1], interval=request.param[2])


def test_nan_only_during_warmup(market):
    out = _all(market)
    assert set(out.columns) == set(FIRST_VALID)
    for col, first in FIRST_VALID.items():
        assert out[col].iloc[:first].isna().all(), col
        assert out[col].iloc[first:].notna().all(), col
        assert np.isfinite(out[col].iloc[first:].to_numpy()).all(), col
    # Intervalli dei valori.
    assert ((out["williams_r"].dropna() <= 0) & (out["williams_r"].dropna() >= -100)).all()
    for col in ("mfi", "plus_di", "minus_di", "adx"):
        assert out[col].dropna().between(0, 100).all(), col
    assert (out["atr"].dropna() > 0).all()
    bb, dc, close = out.iloc[19:], out.iloc[19:], market["close"].iloc[19:]
    assert ((bb["bb_lower"] <= bb["bb_middle"]) & (bb["bb_middle"] <= bb["bb_upper"])).all()
    assert ((dc["dc_lower"] <= close) & (close <= dc["dc_upper"])).all()


def test_value_at_t_uses_only_data_up_to_t(market):
    # L'indicatore calcolato su data[:t+1] vale fino alla barra t come sulla serie intera: ogni t fino a 90
    # (riscaldamenti: il più lungo è senkou_b di Ichimoku, prima barra 77) e poi uno ogni 9 fino a 400.
    data = market.iloc[:400]
    full = _all(data)
    for t in [*range(91), *range(91, len(data), 9), len(data) - 1]:
        part = _all(data.iloc[: t + 1])
        _close(part.to_numpy(), full.iloc[: t + 1].to_numpy())


def test_future_change_does_not_move_the_past(market):
    # Cambiare le barre dopo t (prezzi e volumi) non cambia nulla fino a t.
    data = market.iloc[:300].copy()
    base = _all(data)
    moved = data.copy()
    moved.iloc[200:, :] = moved.iloc[200:, :] * 1.7
    _close(_all(moved).iloc[:200].to_numpy(), base.iloc[:200].to_numpy())
    assert not np.allclose(_all(moved).iloc[200:].to_numpy(), base.iloc[200:].to_numpy(), equal_nan=True)


def test_plain_series_without_dates_and_float32():
    data = generate_mock_ohlcv("SPY", period="1y")
    plain = data.reset_index(drop=True).astype("float32")
    out = _all(plain)
    assert out.index.equals(plain.index)
    _close(out.to_numpy(), _all(data.astype("float32")).to_numpy())



# ------------------------------------------------- Revisione del giro 5 (correzioni minori)
def _windows(x: np.ndarray, n: int) -> np.ndarray:
    return np.array([x[i - n + 1: i + 1] for i in range(n - 1, len(x))])


@pytest.mark.parametrize("level", [1.1, 100.1, 1234.567])
def test_flat_prices_not_representable_in_binary(level):
    # 1.1, 100.1 e 1234.567 non sono esatti in binario: la media della finestra può non tornare il valore.
    s = pd.Series([level] * 30)
    assert (ind.cci(s, s, s).iloc[19:] == 0.0).all()
    band = ind.bollinger(s)
    for col in ("middle", "upper", "lower"):
        assert (band[col].iloc[19:] == level).all(), col
    # Un tratto fermo dopo un movimento: appena la finestra è tutta ferma, CCI 0 e bande chiuse.
    moved = pd.Series(list(np.linspace(level * 0.5, level * 2, 25)) + [level] * 30)
    assert (ind.cci(moved, moved, moved).iloc[25 + 19:] == 0.0).all()
    band = ind.bollinger(moved)
    assert (band["upper"].iloc[25 + 19:] == level).all() and (band["lower"].iloc[25 + 19:] == level).all()
    assert (ind.cci(moved, moved, moved).iloc[19:25 + 19] != 0).any()      # prima no: c'è movimento
    # Giro 8: SAR, stop ATR e Ichimoku esattamente sul livello, sempre lunghi.
    sar = ind.parabolic_sar(s, s)
    assert (sar["sar"].iloc[1:] == level).all() and (sar["trend"].iloc[1:] == 1.0).all()
    trail = ind.atr_trailing_stop(s, s, s)
    assert (trail["stop"].iloc[13:] == level).all() and (trail["trend"].iloc[13:] == 1.0).all()
    cloud = ind.ichimoku(s, s, tenkan=3, kijun=5, senkou=8, displacement=4)
    for col, first in {"tenkan": 2, "kijun": 4, "senkou_a": 8, "senkou_b": 11}.items():
        assert (cloud[col].iloc[first:] == level).all(), col
    # Rialzo fino al livello e poi tratto fermo: nessuna inversione, SAR mai sopra il livello e mai in discesa.
    rise = pd.Series(list(np.linspace(level * 0.5, level, 25)) + [level] * 30)
    out = ind.parabolic_sar(rise, rise)
    assert (out["trend"].iloc[1:] == 1.0).all()
    assert (out["sar"].iloc[1:] <= level).all() and (out["sar"].iloc[1:].diff().dropna() >= 0).all()


def test_bollinger_after_a_level_jump_matches_numpy():
    # Salto da 1e6 a 1: la media mobile «online» si porta dietro l'errore; qui ogni finestra si calcola da sé.
    x = np.r_[np.full(30, 1e6), np.full(30, 1.0), np.linspace(1.0, 2.0, 10)]
    out = ind.bollinger(pd.Series(x), window=20, k=2.0)
    win = _windows(x, 20)
    mean, sd = win.mean(axis=1), win.std(axis=1, ddof=0)
    _close(out["middle"].iloc[19:], mean)
    _close(out["upper"].iloc[19:], mean + 2 * sd)
    _close(out["lower"].iloc[19:], mean - 2 * sd)
    # Finestra tutta a 1: esattamente 1, σ esattamente 0.
    assert (out["middle"].iloc[49:60] == 1.0).all() and (out["upper"].iloc[49:60] == 1.0).all()


def test_bollinger_known_values_are_version_independent():
    # Valori attesi scritti a mano (non da pandas): uguali con pandas 2 e 3, quindi server e browser coincidono.
    x = pd.Series([2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0])       # media 5, σ della popolazione 2
    out = ind.bollinger(x, window=8, k=1.5)
    assert out.iloc[-1].tolist() == [5.0, 8.0, 2.0]


def test_cci_after_a_level_jump_matches_numpy():
    x = np.r_[np.full(25, 1e6), np.full(25, 1.0), np.linspace(1.0, 3.0, 10)]
    out = ind.cci(pd.Series(x), pd.Series(x), pd.Series(x), window=20)
    win = _windows(x, 20)
    mean = win.mean(axis=1)
    dev = np.abs(win - mean[:, None]).mean(axis=1)
    flat = win.max(axis=1) == win.min(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        expected = np.where(flat, 0.0, (x[19:] - mean) / (0.015 * dev))
    _close(out.iloc[19:], expected)


@pytest.mark.parametrize("call", [
    lambda s: ind.bollinger(s, window=3, k="2"),
    lambda s: ind.bollinger(s, window=3, k=True),
    lambda s: ind.bollinger(s, window=3, k=float("nan")),
    lambda s: ind.cci(s, s, s, window=3, constant="x"),
    lambda s: ind.cci(s, s, s, window=3, constant=True),
    lambda s: ind.cci(s, s, s, window=3, constant=-1),
])
def test_invalid_numbers_raise(call):
    with pytest.raises(ValueError):
        call(pd.Series([1.0, 2.0, 3.0]))


def test_adx_uses_one_mask_for_tr_and_directional_movement(bars):
    # high NaN alla barra 3: TR, +DM e −DM mancano tutti e tre alle barre 3 e 4 (la 4 confronta con la 3).
    long = pd.concat([bars] * 4, ignore_index=True)
    long["high"] = long["high"] + np.arange(len(long)) * 0.1
    holed = long.copy()
    holed.loc[10, "high"] = np.nan
    out = ind.adx(holed["high"], holed["low"], holed["close"], window=3)
    assert out[["plus_di", "minus_di"]].iloc[10:12].isna().all().all()
    assert out[["plus_di", "minus_di"]].iloc[12:].notna().all().all()
    # Riferimento indipendente: le stesse medie di Wilder sulle sole barre valide di tutti e tre.
    h, lo, c = (holed[k].to_numpy(dtype=float) for k in ("high", "low", "close"))
    up, down = h[1:] - h[:-1], lo[:-1] - lo[1:]
    tr = np.maximum.reduce([h[1:] - lo[1:], np.abs(h[1:] - c[:-1]), np.abs(lo[1:] - c[:-1])])
    pdm = np.where((up > down) & (up > 0), up, 0.0)
    mdm = np.where((down > up) & (down > 0), down, 0.0)
    ok = ~(np.isnan(up) | np.isnan(down) | np.isnan(tr))

    def rma(v):
        v = v[ok]
        out_ = [v[:3].mean()]
        for x in v[3:]:
            out_.append((out_[-1] * 2 + x) / 3)
        return np.array(out_)

    plus = 100 * rma(pdm) / rma(tr)
    minus = 100 * rma(mdm) / rma(tr)
    bars_ok = (np.flatnonzero(ok) + 1)[2:]                       # barre con i DI definiti
    _close(out["plus_di"].to_numpy()[bars_ok], plus)
    _close(out["minus_di"].to_numpy()[bars_ok], minus)


def test_obv_skips_bars_with_missing_close_or_volume():
    close = pd.Series([10.0, 11.0, np.nan, 12.0, 11.0, 11.5])
    vol = pd.Series([5.0, 7.0, 3.0, np.nan, 4.0, 2.0])
    # Barra 1: +7. Barra 2: close NaN -> NaN, nessun contributo. Barra 3: il close precedente manca ->
    # nessun contributo, e il volume manca -> NaN. Barra 4: −4. Barra 5: +2.
    _close(ind.obv(close, vol), [0, 7, NAN, NAN, 3, 5])
    first_nan = ind.obv(pd.Series([np.nan, 1.0, 2.0]), pd.Series([1.0, 1.0, 1.0]))
    _close(first_nan, [NAN, 0, 1])


# ================================================================ Giro 8 (voce 38, completamento)
# Parabolic SAR, Ichimoku (senza chikou) e stop ATR stop-and-reverse sul close. 27 barre: salita, discesa
# con una barra esterna (21), poi una barra esterna al rialzo (23).
H27 = [10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 20.5, 20, 19.5, 19, 18, 17, 16, 15, 14, 17.5, 17, 19, 20,
       19.5, 19]
L27 = [9, 9.5, 10.5, 11.5, 12.5, 13.5, 14.5, 15.5, 16.5, 17.5, 18.5, 19.5, 19, 18.5, 17, 16.5, 16, 15, 14, 13.5,
       12.5, 13, 12.8, 12, 18, 18.5, 18]
C27 = [9.5, 10.5, 11.5, 12.5, 13.5, 14.5, 15.5, 16.5, 17.5, 18.5, 19.5, 20.5, 19.5, 19, 17.5, 17, 16.5, 15.5, 14.5,
       14, 13, 17, 13, 18.5, 19.5, 19, 18.5]


@pytest.fixture
def bars27() -> pd.DataFrame:
    idx = pd.date_range("2025-01-06", periods=27, freq="B")
    return pd.DataFrame({"high": H27, "low": L27, "close": C27}, index=idx, dtype=float)


def _fr(x) -> Fraction:
    return Fraction(str(x)) if isinstance(x, str) else Fraction(float(x))


def _psar_ref(high, low, af_start="0.02", af_step="0.02", af_max="0.2"):
    """
    Riferimento in frazioni esatte (Wilder 1978), sulle sole barre con H e L validi. Controlla l'aritmetica
    esatta e il salto dei NaN; le regole (partenza, vincoli, inversione) sono coperte dai valori a mano.
    """
    h_all, l_all = np.asarray(high, dtype=float), np.asarray(low, dtype=float)
    keep = np.flatnonzero(~(np.isnan(h_all) | np.isnan(l_all)))
    h, lo = [_fr(v) for v in h_all[keep]], [_fr(v) for v in l_all[keep]]
    a0, step, top = _fr(af_start), _fr(af_step), _fr(af_max)
    sar, trend = [NAN] * len(h_all), [NAN] * len(h_all)
    if len(h) < 2:
        return sar, trend
    up = h[1] - h[0] >= lo[0] - lo[1]
    s, ep = (min(lo[0], lo[1]), max(h[0], h[1])) if up else (max(h[0], h[1]), min(lo[0], lo[1]))
    af = a0
    sar[keep[1]], trend[keep[1]] = float(s), 1.0 if up else -1.0
    for j in range(2, len(h)):
        if up:
            cand = min(s + af * (ep - s), lo[j - 1], lo[j - 2])
            if lo[j] < cand:
                s, up, ep, af = max(ep, h[j], h[j - 1]), False, lo[j], a0
            else:
                s = cand
                if h[j] > ep:
                    ep, af = h[j], min(af + step, top)
        else:
            cand = max(s + af * (ep - s), h[j - 1], h[j - 2])
            if h[j] > cand:
                s, up, ep, af = min(ep, lo[j], lo[j - 1]), True, h[j], a0
            else:
                s = cand
                if lo[j] < ep:
                    ep, af = lo[j], min(af + step, top)
        sar[keep[j]], trend[keep[j]] = float(s), 1.0 if up else -1.0
    return sar, trend


def _atr_ref(high, low, close, window):
    """ATR di Wilder in frazioni esatte (TR della barra 0 = H − L), senza NaN."""
    h, lo, c = ([_fr(v) for v in x] for x in (high, low, close))
    tr = [h[0] - lo[0]] + [max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1])) for i in range(1, len(h))]
    out = [None] * len(h)
    if len(h) >= window:
        m = sum(tr[:window]) / window
        out[window - 1] = m
        for i in range(window, len(h)):
            m = (m * (window - 1) + tr[i]) / window
            out[i] = m
    return out


def _atr_stop_ref(close, atr_values, k):
    """
    Stop-and-reverse sul close in frazioni esatte; salta le barre con close o ATR mancanti. Controlla
    l'aritmetica esatta e il salto dei NaN; le regole (partenza, trascinamento, inversione) sono coperte
    dai valori a mano.
    """
    k = _fr(k)
    stop, trend = [NAN] * len(close), [NAN] * len(close)
    level, up = None, True
    for i, (c, a) in enumerate(zip(close, atr_values)):
        if c is None or a is None or (isinstance(c, float) and math.isnan(c)) or \
                (isinstance(a, float) and math.isnan(a)):
            continue
        c, a = _fr(c), (a if isinstance(a, Fraction) else _fr(a))
        if level is None:
            level, up = c - k * a, True
        elif up:
            if c < level:
                level, up = c + k * a, False
            else:
                level = max(level, c - k * a)
        else:
            if c > level:
                level, up = c - k * a, True
            else:
                level = min(level, c + k * a)
        stop[i], trend[i] = float(level), 1.0 if up else -1.0
    return stop, trend


def test_parabolic_sar_by_hand(bars27):
    # Partenza sulle barre 0 e 1: H1 − H0 = 1 ≥ L0 − L1 = −0,5 -> lunga, SAR = min(L0, L1) = 9, EP = 11, AF 0,02.
    # Barra 2: 9 + 0,02·(11 − 9) = 9,04, vincolo min(L1, L0) = 9 -> 9; nuovo massimo 12, AF 0,04.
    # Barra 3: 9 + 0,04·(12 − 9) = 9,12. AF sale di 0,02 a ogni nuovo massimo e alla barra 10 arriva a 0,2,
    # poi resta al tetto. Barra 14: L 17 < 17,23810… + 0,2·(21 − 17,23810…) -> inversione al vecchio EP,
    # max(21, H14, H13) = 21; EP 17, AF 0,02. Barra 15: 21 + 0,02·(17 − 21) = 20,92.
    # Barra 22: il SAR calcolato (17,0…) sta sotto il massimo della barra 21: vincolo corto max(H21, H20) = 17,5.
    # Barra 23 (esterna): H 19 > 17,5 -> inversione a min(EP 12,5; L23 12; L22 12,8) = 12; EP 19, AF 0,02.
    # Barre 24 e 25: 12 + 0,02·(19 − 12) = 12,14 e oltre, ma il vincolo sui minimi (12) tiene il SAR a 12.
    # Barra 26: EP 20 con AF 0,04 -> 12 + 0,04·(20 − 12) = 12,32.
    out = ind.parabolic_sar(bars27["high"], bars27["low"])
    assert list(out.columns) == ["sar", "trend"] and out.index.equals(bars27.index)
    expected = [NAN, 9, 9, 9.12, 9.3528, 9.724576, 10.2521184, 10.941864192, 11.79000320512, 12.7836026923008,
                13.902554207686656, 15.122043366149326, 16.29763469291946, 17.23810775433557, 21, 20.92, 20.7432,
                20.458608, 20.02191936, 19.419727424, 18.70936013312, 17.8400497144832, 17.5, 12, 12, 12, 12.32]
    _close(out["sar"], expected)
    _close(out["trend"], [NAN] + [1.0] * 13 + [-1.0] * 9 + [1.0] * 4)
    ref_sar, ref_trend = _psar_ref(H27, L27)
    _close(ref_sar, expected)                                     # il riferimento a frazioni conferma i numeri
    _close(ref_trend, out["trend"])


def test_parabolic_sar_other_params_by_hand(bars27):
    # af_start 0,1, af_step 0,05, af_max 0,15. Barre 0 e 1: lunga, SAR = min(9; 9,5) = 9, EP = 11, AF 0,1.
    # Barra 2: 9 + 0,1·(11 − 9) = 9,2, vincolo min(L1 9,5; L0 9) = 9 -> 9; nuovo massimo 12, AF 0,15 (tetto).
    # Barra 3: 9 + 0,15·(12 − 9) = 9,45 (sotto L2 10,5 e L1 9,5); EP 13, AF resta 0,15.
    # Barra 4: 9,45 + 0,15·(13 − 9,45) = 9,9825. Barra 5: 9,9825 + 0,15·(14 − 9,9825) = 10,585125.
    out = ind.parabolic_sar(bars27["high"], bars27["low"], af_start=0.1, af_step=0.05, af_max=0.15)
    _close(out["sar"].iloc[:6], [NAN, 9, 9, 9.45, 9.9825, 10.585125])
    _close(out["trend"].iloc[:6], [NAN, 1, 1, 1, 1, 1])


@pytest.mark.parametrize("params", [("0.1", "0.05", "0.15"), ("0.02", "0.02", "0.2"), ("0.05", "0.1", "0.5")])
def test_parabolic_sar_other_params(bars27, params):
    a0, step, top = params
    out = ind.parabolic_sar(bars27["high"], bars27["low"], af_start=float(a0), af_step=float(step),
                            af_max=float(top))
    ref_sar, ref_trend = _psar_ref(H27, L27, a0, step, top)
    _close(out["sar"], ref_sar)
    _close(out["trend"], ref_trend)


def test_parabolic_sar_invariants(market):
    out = ind.parabolic_sar(market["high"], market["low"])
    sar, trend = out["sar"].iloc[1:], out["trend"].iloc[1:]
    assert set(trend.unique()) <= {1.0, -1.0}
    assert (sar[trend == 1.0] <= market["low"].iloc[1:][trend == 1.0]).all()
    assert (sar[trend == -1.0] >= market["high"].iloc[1:][trend == -1.0]).all()
    assert (trend.diff().fillna(0) != 0).sum() > 3                 # su dati veri il SAR si inverte
    # Senza inversione il SAR è monotono: sale nei tratti lunghi, scende in quelli corti.
    step = sar.diff().iloc[1:]
    same = (trend == trend.shift(1)).iloc[1:]
    assert (step[same & (trend.iloc[1:] == 1.0)] >= 0).all()
    assert (step[same & (trend.iloc[1:] == -1.0)] <= 0).all()
    ref_sar, ref_trend = _psar_ref(market["high"], market["low"])
    _close(out["sar"], ref_sar)
    _close(out["trend"], ref_trend)


def test_atr_trailing_stop_by_hand(bars27):
    # ATR 3 di Wilder: TR = 1; 1,5; 1,5; … -> ATR alla barra 2 = 4/3. Partenza lunga: stop = 11,5 − 2·4/3 = 53/6.
    # Da lunghi lo stop sale a max(stop prima, C − 2·ATR); barre 12 e 13: il close scende, lo stop resta 17,5087….
    # Barra 14: close 17,5 < 17,5087… -> corti, stop = 17,5 + 2·ATR = 21,164…; da corti scende a min(stop, C + 2·ATR).
    # Barra 21: close 17 > 16,4589… -> lunghi, stop = 17 − 2·ATR = 11,694…; barre 22 e 23 fermo, poi sale.
    out = ind.atr_trailing_stop(bars27["high"], bars27["low"], bars27["close"], window=3, k=2.0)
    assert list(out.columns) == ["stop", "trend"] and out.index.equals(bars27.index)
    expected = [NAN, NAN, 8.833333333333334, 9.722222222222221, 10.648148148148149, 11.598765432098766,
                12.565843621399177, 13.543895747599452, 14.529263831732967, 15.519509221155312, 16.513006147436876,
                17.508670764957916, 17.508670764957916, 17.508670764957916, 21.16409755112358, 21.10939836741572,
                20.572932244943814, 19.54862149662921, 18.53241433108614, 17.68827622072409, 16.458850813816063,
                11.694099457455959, 11.694099457455959, 11.694099457455959, 12.238992431838803,
                13.492661621225869, 14.161774414150578]
    _close(out["stop"], expected)
    _close(out["trend"], [NAN, NAN] + [1.0] * 12 + [-1.0] * 7 + [1.0] * 6)
    ref_stop, ref_trend = _atr_stop_ref(C27, _atr_ref(H27, L27, C27, 3), 2)
    _close(ref_stop, expected)                                    # il riferimento a frazioni conferma i numeri
    _close(ref_trend, out["trend"])


def test_atr_trailing_stop_defaults_and_ratchet(market):
    h, lo, c = market["high"], market["low"], market["close"]
    out = ind.atr_trailing_stop(h, lo, c)
    ref_stop, ref_trend = _atr_stop_ref(c.tolist(), ind.atr(h, lo, c, 14).tolist(), 3)
    _close(out["stop"], ref_stop)
    _close(out["trend"], ref_trend)
    stop, trend, close = out["stop"].iloc[13:], out["trend"].iloc[13:], c.iloc[13:]
    assert ((trend == 1.0) | (trend == -1.0)).all()
    assert (stop[trend == 1.0] <= close[trend == 1.0]).all()
    assert (stop[trend == -1.0] >= close[trend == -1.0]).all()
    same = (trend == trend.shift(1)).iloc[1:]
    step = stop.diff().iloc[1:]
    assert (step[same & (trend.iloc[1:] == 1.0)] >= 0).all()      # da lunghi lo stop non scende
    assert (step[same & (trend.iloc[1:] == -1.0)] <= 0).all()     # da corti non sale
    # Inversione solo se il close passa lo stop della barra prima.
    flip = (trend != trend.shift(1)).iloc[1:]
    prev_stop, prev_trend = stop.shift(1).iloc[1:], trend.shift(1).iloc[1:]
    now = close.iloc[1:]
    assert (now[flip & (prev_trend == 1.0)] < prev_stop[flip & (prev_trend == 1.0)]).all()
    assert (now[flip & (prev_trend == -1.0)] > prev_stop[flip & (prev_trend == -1.0)]).all()
    assert (now[~flip & (prev_trend == 1.0)] >= prev_stop[~flip & (prev_trend == 1.0)]).all()
    assert (now[~flip & (prev_trend == -1.0)] <= prev_stop[~flip & (prev_trend == -1.0)]).all()
    assert flip.sum() > 3


def test_ichimoku_by_hand(bars27):
    # tenkan 3, kijun 5, senkou 8, spostamento 4. Linea = (massimo dei massimi + minimo dei minimi)/2 sulla finestra.
    # Barra 2: tenkan (12 + 9)/2 = 10,5. Barra 4: kijun (14 + 9)/2 = 11,5. senkou_a alla barra 8 = (tenkan + kijun)/2
    # della barra 4 = (12,25 + 11,5)/2 = 11,875. senkou_b alla barra 11 = linea a 8 barre della barra 7 = (17 + 9)/2 = 13.
    out = ind.ichimoku(bars27["high"], bars27["low"], tenkan=3, kijun=5, senkou=8, displacement=4)
    assert list(out.columns) == ["tenkan", "kijun", "senkou_a", "senkou_b"] and "chikou" not in out.columns
    assert out.index.equals(bars27.index)
    _close(out["tenkan"], [NAN, NAN, 10.5, 11.25, 12.25, 13.25, 14.25, 15.25, 16.25, 17.25, 18.25, 19.25, 19.75,
                           19.75, 18.75, 18.25, 17.75, 17, 16, 15.25, 14.25, 15, 15, 15.5, 16, 16, 19])
    _close(out["kijun"], [NAN] * 4 + [11.5, 12.25, 13.25, 14.25, 15.25, 16.25, 17.25, 18.25, 18.75, 19.25, 19, 18.75,
                                      18.25, 17.5, 16.75, 16.25, 15.25, 15, 15, 15.5, 16, 16, 16])
    _close(out["senkou_a"], [NAN] * 8 + [11.875, 12.75, 13.75, 14.75, 15.75, 16.75, 17.75, 18.75, 19.25, 19.5, 18.875,
                                         18.5, 18, 17.25, 16.375, 15.75, 14.75, 15, 15])
    _close(out["senkou_b"], [NAN] * 11 + [13, 13.75, 14.75, 15.75, 16.75, 17.25, 17.75, 18.25, 18.75, 18.5, 18, 17.5,
                                          17, 16.25, 16, 15.75])


def test_ichimoku_cloud_is_a_past_value(bars27):
    # La nube alla barra t è la linea calcolata con i soli dati fino a t − spostamento (ultima riga di quel tratto).
    h, lo = bars27["high"], bars27["low"]
    d = 4
    out = ind.ichimoku(h, lo, tenkan=3, kijun=5, senkou=8, displacement=d)
    assert len(out) == len(bars27) and out.index.equals(bars27.index)
    assert out[["senkou_a", "senkou_b"]].iloc[:d].isna().all().all()
    for t in range(d, len(bars27)):
        ph, pl = h.iloc[: t - d + 1], lo.iloc[: t - d + 1]
        tk = ind.donchian(ph, pl, 3)["middle"].iloc[-1]
        kj = ind.donchian(ph, pl, 5)["middle"].iloc[-1]
        sb = ind.donchian(ph, pl, 8)["middle"].iloc[-1]
        _close([out["senkou_a"].iloc[t], out["senkou_b"].iloc[t]], [(tk + kj) / 2, sb])
    # Spostamento 0: i valori «di testa», cioè le linee della barra stessa.
    head = ind.ichimoku(h, lo, tenkan=3, kijun=5, senkou=8, displacement=0)
    _close(head["senkou_a"], (head["tenkan"] + head["kijun"]) / 2)
    _close(head["senkou_b"], ind.donchian(h, lo, 8)["middle"])
    _close(head["senkou_a"].shift(d), out["senkou_a"])
    _close(head["senkou_b"].shift(d), out["senkou_b"])


def _reads_future(fn, data: pd.DataFrame, times) -> list:
    """Barre t per cui cambiare le barre dopo t (in NaN o in 1e9) sposta una colonna fino a t."""
    base = fn(data)
    bad = []
    for t in times:
        for filler in (np.nan, 1e9):
            moved = data.copy()
            moved.iloc[t + 1:, :] = filler
            got = fn(moved)
            if not np.array_equal(got.iloc[: t + 1].to_numpy(), base.iloc[: t + 1].to_numpy(), equal_nan=True):
                bad.append(t)
                break
    return bad


def test_ichimoku_never_reads_future_bars(market):
    data = market.iloc[:400]
    times = [*range(0, 120), *range(120, len(data) - 1, 7)]

    def cloud(df):
        return ind.ichimoku(df["high"], df["low"])

    assert _reads_future(cloud, data, times) == []

    # Controllo negativo: un chikou ingenuo (close spostato indietro di 26) legge il futuro e viene scoperto.
    def naive_chikou(df):
        return pd.DataFrame({"chikou": df["close"].shift(-26)})

    assert len(_reads_future(naive_chikou, data, times)) > 0


def test_round8_nan_inputs(bars27):
    h, lo, c = bars27["high"].copy(), bars27["low"].copy(), bars27["close"].copy()
    # PSAR con buchi (iniziale, in mezzo, solo in H): uguale a dropna + reindex, e al riferimento.
    hh, ll = h.copy(), lo.copy()
    hh.iloc[[0, 9, 15]] = np.nan
    ll.iloc[[9, 22]] = np.nan
    out = ind.parabolic_sar(hh, ll)
    pair = pd.DataFrame({"h": hh, "l": ll}).dropna()
    dense = ind.parabolic_sar(pair["h"], pair["l"]).reindex(bars27.index)
    pd.testing.assert_frame_equal(out, dense)
    ref_sar, ref_trend = _psar_ref(hh, ll)
    _close(out["sar"], ref_sar)
    _close(out["trend"], ref_trend)
    assert out.iloc[[0, 9, 15, 22]].isna().all().all() and out.iloc[1].isna().all()   # 1 è la prima barra valida
    # Stop ATR con close NaN alla barra 10: NaN alle barre 10 e 11 (manca il close precedente per il TR),
    # poi uguale al riferimento che salta le barre mancanti con lo stato invariato.
    cc = c.copy()
    cc.iloc[10] = np.nan
    trail = ind.atr_trailing_stop(h, lo, cc, window=3, k=2.0)
    assert trail.iloc[10:12].isna().all().all() and trail.iloc[12:].notna().all().all()
    a = ind.atr(h, lo, cc, 3)
    ref_stop, ref_trend = _atr_stop_ref(cc.tolist(), a.tolist(), 2)
    _close(trail["stop"], ref_stop)
    _close(trail["trend"], ref_trend)
    # Ichimoku con un massimo NaN alla barra 10: ogni linea è NaN finché la sua finestra lo contiene.
    hh = h.copy()
    hh.iloc[10] = np.nan
    cloud = ind.ichimoku(hh, lo, tenkan=3, kijun=5, senkou=8, displacement=4)
    assert cloud["tenkan"].iloc[10:13].isna().all() and cloud["tenkan"].iloc[13:].notna().all()
    assert cloud["kijun"].iloc[10:15].isna().all() and cloud["kijun"].iloc[15:].notna().all()
    assert cloud["senkou_a"].iloc[14:19].isna().all() and cloud["senkou_a"].iloc[19:].notna().all()
    assert cloud["senkou_b"].iloc[14:22].isna().all() and cloud["senkou_b"].iloc[22:].notna().all()
    assert cloud["tenkan"].iloc[2:10].notna().all() and cloud["senkou_b"].iloc[11:14].notna().all()


def test_atr_trailing_stop_keeps_short_state_across_a_nan(bars27):
    # Close NaN alla barra 16, in pieno tratto corto (corti dalla barra 14, stop 21,1094… alla 15).
    # Barre 16 e 17 NaN (alla 17 manca il close precedente per il true range). Alla barra 18 lo stato è
    # quello della 15: close 14,5 non supera 21,1094… -> restano corti, stop = min(21,1094…, 14,5 + 2·ATR_18)
    # = 18,5486…. Uno stato azzerato dopo il NaN ripartirebbe lungo (14,5 − 2·ATR) e qui fallirebbe.
    h, lo, c = bars27["high"], bars27["low"], bars27["close"].copy()
    c.iloc[16] = np.nan
    trail = ind.atr_trailing_stop(h, lo, c, window=3, k=2.0)
    assert trail.iloc[16:18].isna().all().all() and trail.iloc[18:].notna().all().all()
    _close(trail["trend"].iloc[14:16], [-1.0, -1.0])
    _close(trail["trend"].iloc[18:21], [-1.0, -1.0, -1.0])
    a18 = ind.atr(h, lo, c, 3).iloc[18]
    assert trail["stop"].iloc[18] == pytest.approx(min(trail["stop"].iloc[15], 14.5 + 2 * a18), rel=1e-12)
    assert trail["stop"].iloc[18] < trail["stop"].iloc[15]
    ref_stop, ref_trend = _atr_stop_ref(c.tolist(), ind.atr(h, lo, c, 3).tolist(), 2)
    _close(trail["stop"], ref_stop)
    _close(trail["trend"], ref_trend)


@pytest.mark.parametrize("call", [
    lambda s: ind.parabolic_sar(s, s, af_start=0),
    lambda s: ind.parabolic_sar(s, s, af_step=-0.02),
    lambda s: ind.parabolic_sar(s, s, af_max=0.01),                 # tetto sotto il valore iniziale 0,02
    lambda s: ind.parabolic_sar(s, s, af_start="x"),
    lambda s: ind.parabolic_sar(s, s, af_step=True),
    lambda s: ind.parabolic_sar(s, s, af_max=float("nan")),
    lambda s: ind.ichimoku(s, s, tenkan=0),
    lambda s: ind.ichimoku(s, s, kijun=2.5),
    lambda s: ind.ichimoku(s, s, senkou=True),
    lambda s: ind.ichimoku(s, s, displacement=-1),
    lambda s: ind.ichimoku(s, s, displacement=2.5),
    lambda s: ind.atr_trailing_stop(s, s, s, window=0),
    lambda s: ind.atr_trailing_stop(s, s, s, k=0),
    lambda s: ind.atr_trailing_stop(s, s, s, k=True),
    lambda s: ind.atr_trailing_stop(s, s, s, k=-3),
])
def test_round8_invalid_params_raise(call):
    with pytest.raises(ValueError):
        call(pd.Series([1.0, 2.0, 3.0]))


def test_round8_short_series_are_all_nan():
    one = pd.Series([5.0])
    sar = ind.parabolic_sar(one, one)
    assert list(sar.columns) == ["sar", "trend"] and len(sar) == 1 and sar.isna().all().all()
    empty = ind.parabolic_sar(pd.Series([], dtype=float), pd.Series([], dtype=float))
    assert list(empty.columns) == ["sar", "trend"] and len(empty) == 0
    s = pd.Series(np.arange(1.0, 26.0))
    cloud = ind.ichimoku(s, s)                                      # 25 barre: tenkan sì, il resto no
    assert cloud[["kijun", "senkou_a", "senkou_b"]].isna().all().all() and cloud["tenkan"].iloc[8:].notna().all()
    assert ind.ichimoku(s.iloc[:8], s.iloc[:8]).isna().all().all()
    trail = ind.atr_trailing_stop(s.iloc[:13], s.iloc[:13], s.iloc[:13])
    assert list(trail.columns) == ["stop", "trend"] and trail.isna().all().all()


def test_round8_inputs_are_not_modified(bars27):
    before = bars27.copy()
    h, lo, c = bars27["high"], bars27["low"], bars27["close"]
    ind.parabolic_sar(h, lo)
    ind.ichimoku(h, lo, tenkan=3, kijun=5, senkou=8, displacement=4)
    ind.atr_trailing_stop(h, lo, c, window=3, k=2.0)
    pd.testing.assert_frame_equal(bars27, before)
