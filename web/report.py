"""
web/report.py
=============
Ciò che la risposta di `/api/backtest` dice oltre ai numeri della strategia:

* `assumptions` (Piano 20 e 24): con quali ipotesi è stato calcolato il
  risultato (fonte e periodo dei dati, regola d'esecuzione, costi,
  dimensionamento, stop, annualizzazione, capitale) e l'impronta SHA-256 dei
  dati usati, per riconoscere due prove fatte sugli stessi dati;
* `benchmark_metrics` (Piano 51): rendimento, CAGR, volatilità, Sharpe e max
  drawdown del Buy & Hold dello stesso periodo, calcolati con le stesse
  funzioni delle metriche della strategia.

Modulo puro (solo numpy e pandas): lo usano sia main.py sia web/static_api.py
nel browser (Pyodide), così API e sito senza server danno la stessa risposta.
Lavora sul `BacktestResult` e sui dati, non sul JSON già arrotondato.
"""

from __future__ import annotations

import hashlib

import numpy as np
import pandas as pd

from strategy.quant_model import BacktestResult, compute_metrics

OHLCV = ("open", "high", "low", "close", "volume")
ENGINE = "vectorized"
EXECUTION_RULES = {
    "next_open": "Segnale calcolato al close della barra; ordine eseguito all'apertura della barra successiva "
                 "(nessun look-ahead), con commissione e slippage a ogni cambio di posizione.",
    "close": "Ordine eseguito al close della barra del segnale: nella realtà non si può, serve solo per confronto.",
}
BENCHMARK_KEYS = ("total_return_pct", "cagr_pct", "annual_volatility_pct", "sharpe_ratio", "max_drawdown_pct")
_FINGERPRINT_VERSION = b"qts-ohlcv-v1\n"


def dataset_sha256(data: pd.DataFrame) -> str:
    """
    Impronta SHA-256 dei dati OHLCV, uguale con pandas 2 e 3 (anche in Pyodide).

    Forma canonica: un'intestazione con le colonne presenti tra open, high,
    low, close e volume (in quest'ordine, le altre si ignorano), poi l'indice
    come interi a 64 bit in nanosecondi (`as_unit("ns").asi8`: l'unità
    dell'indice, us con pandas 3 e ns con pandas 2, non conta) e i valori come
    float64 little-endian, colonna dopo colonna. NaN e -0.0 si scrivono in un
    solo modo. Niente `hash_pandas_object`, che dipende dalla versione.

    Fuso orario: con un indice con fuso l'impronta è quella degli istanti UTC
    (lo stesso istante in due fusi dà la stessa impronta); un indice senza fuso
    è trattato come se fosse già in UTC (le sue ore si prendono così come sono).
    """
    cols = [c for c in OHLCV if c in data.columns]
    index = data.index
    if isinstance(index, pd.DatetimeIndex):
        stamps = index.as_unit("ns").asi8.astype("<i8")
        kind = b"ns"
    else:                                    # indice non temporale (serie costruite a mano nei test)
        stamps = np.asarray(index, dtype="<f8")
        kind = b"f8"
    h = hashlib.sha256(_FINGERPRINT_VERSION)
    h.update(kind + b"|" + ",".join(cols).encode() + b"|" + str(len(data)).encode() + b"\n")
    h.update(np.ascontiguousarray(stamps).tobytes())
    for col in cols:
        values = data[col].to_numpy(dtype="float64", na_value=np.nan) + 0.0       # + 0.0: -0.0 diventa 0.0
        values = np.where(np.isnan(values), np.nan, values).astype("<f8")        # un solo NaN
        h.update(np.ascontiguousarray(values).tobytes())
    return h.hexdigest()


def backtest_assumptions(result: BacktestResult, tail: dict, bars_per_year: int | None, data: pd.DataFrame) -> dict:
    """
    Le ipotesi del backtest, dalla risposta del calcolo (`result`), dai campi
    comuni della risposta (`tail`: almeno `data_source`), dal fattore di
    annualizzazione chiesto (`bars_per_year`; None = misurato dalle date) e
    dai dati passati al backtest (`data`, riscaldamento compreso).

    `data_warning` è vero quando i dati sono la serie simulata (`mock`),
    chiesta o usata come ripiego perché Yahoo non risponde.
    """
    m = result.metrics
    p = m.get("params", {})
    execution = p.get("execution", "next_open")
    source = tail.get("data_source")
    return {
        "data_source": source,
        "data_warning": source == "mock",
        "period_start": m.get("start"),
        "period_end": m.get("end"),
        "data_start": m.get("data_start"),
        "warmup_bars": m.get("warmup_bars"),
        "bars": m.get("bars"),
        "execution": {"mode": execution, "rule": EXECUTION_RULES.get(execution, execution)},
        "fee_bps": p.get("fee_bps"),
        "slippage_bps": p.get("slippage_bps"),
        "sizing": {"position_size_pct": p.get("position_size_pct", 100.0), "trade_quantity_modeled": False},
        "stops": {k: p.get(k) for k in ("stop_loss_pct", "take_profit_pct", "trailing_pct")},
        "annualization": {"bars_per_year": m.get("bars_per_year"), "method": "market" if bars_per_year else "measured"},
        "initial_capital": m.get("initial_capital"),
        "engine": ENGINE,
        "dataset_sha256": dataset_sha256(data),
        "dataset_rows": int(len(data)),
    }


def benchmark_metrics(result: BacktestResult) -> dict:
    """
    Metriche del Buy & Hold dello stesso periodo, capitale e costi (`benchmark_curve`
    del risultato), calcolate da `compute_metrics` come quelle della strategia e con
    lo stesso fattore di annualizzazione (`metrics["bars_per_year"]`).
    """
    m = result.metrics
    curve = result.benchmark_curve
    capital = float(m["initial_capital"])
    if curve is None:                                    # risultato costruito a mano, senza benchmark
        close = result.signals["close"].iloc[-len(result.equity_curve):]
        curve = capital * close / close.iloc[0]
    curve = curve.astype(float)
    # Rendimenti per barra dalla curva; la prima barra parte dal capitale iniziale.
    prev = curve.shift(1)
    prev.iloc[0] = capital
    returns = curve / prev - 1
    params = m.get("params", {})
    out = compute_metrics(
        strategy_returns=returns,
        asset_returns=returns,
        equity=curve,
        trades=result.trades.iloc[0:0],
        initial_capital=capital,
        risk_free_rate=params.get("risk_free_rate", 0.0),
        bars_per_year=m["bars_per_year"],
    )
    return {k: out[k] for k in BENCHMARK_KEYS}


def report(result: BacktestResult, tail: dict, bars_per_year: int | None, data: pd.DataFrame) -> dict:
    """I campi da aggiungere alla risposta di `/api/backtest` (API e sito senza server)."""
    return {"assumptions": backtest_assumptions(result, tail, bars_per_year, data),
            "benchmark_metrics": benchmark_metrics(result)}
