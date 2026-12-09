"""
Indicatori di strategy/indicators.py (giro 5, voce 38).

Per ognuno: valori calcolati a mano su sei barre con finestra 3 (frazioni esatte nei commenti), NaN nel
riscaldamento e nessun look-ahead: il valore alla barra t calcolato su data[:t+1] è quello calcolato
sulla serie intera, per ogni t. I test girano con pandas 2 e 3 (Pyodide ha pandas 3).
"""

import math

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
               "adx": 27, "mfi": 14}


def _all(df: pd.DataFrame) -> pd.DataFrame:
    h, lo, c, v = df["high"], df["low"], df["close"], df["volume"]
    bb = ind.bollinger(c)                          # predefiniti: 20 barre, 2σ
    dc = ind.donchian(h, lo)                       # predefinito: 20 barre
    dmi = ind.adx(h, lo, c, WINDOW)
    return pd.DataFrame({
        "atr": ind.atr(h, lo, c, WINDOW),
        "bb_middle": bb["middle"], "bb_upper": bb["upper"], "bb_lower": bb["lower"],
        "dc_upper": dc["upper"], "dc_lower": dc["lower"], "dc_middle": dc["middle"],
        "williams_r": ind.williams_r(h, lo, c, WINDOW),
        "cci": ind.cci(h, lo, c),                  # predefinito: 20 barre
        "obv": ind.obv(c, v),
        "plus_di": dmi["plus_di"], "minus_di": dmi["minus_di"], "adx": dmi["adx"],
        "mfi": ind.mfi(h, lo, c, v, WINDOW),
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
    # L'indicatore calcolato su data[:t+1] vale fino alla barra t come sulla serie intera: ogni t fino a 60
    # (riscaldamenti: il più lungo è l'ADX, prima barra 27) e poi uno ogni 9 fino a 400.
    data = market.iloc[:400]
    full = _all(data)
    for t in [*range(61), *range(61, len(data), 9), len(data) - 1]:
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
