"""
Integrazione del giro 10 (voci 72 e 37, contratti I21, I22 e I23; Lotto C): strategia per nome (Lotto B), lente
nell'API e nel sito (Lotto A) e uscite della strategia nel bot (Lotto D) insieme.

- Con i predefiniti bot, /api/status, /api/backtest e il sito senza server sono quelli di prima del giro (1cd0334):
  impronta di riferimento qui sotto, calcolata con il codice di 1cd0334 (git archive) e con questo sugli stessi
  dati mock con le date fisse; l'unica chiave nuova di /api/status è `strategy_exits` (null).
- STRATEGY=rsi_macd_fuzzy con STOP_LOSS_PCT/TAKE_PROFIT_PCT: il bot usa RSI/MACD e applica gli stop con la regola
  del backtest a eventi con `execution="close"`, ordine per ordine.
- /api/backtest con strategy=rsi_macd_fuzzy, stop e lens=5m su dati mock = static_api, motivo «non di mercato».
- /api/strategies = static_api.strategies(); i file del sito statico senza import da server.

Solo dati mock o costruiti: nessuna chiamata di rete. Le importazioni del progetto stanno dentro le funzioni: così
`fingerprint()` gira anche sul codice di 1cd0334 (vedi il suo docstring) per rifare l'impronta.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent

# ------------------------------------------------ Impronta dei predefiniti (1cd0334)
REF_NOW = pd.Timestamp("2026-12-11 15:00:00")
REF_QUERY = {"symbol": "SPY", "interval": "1d", "period": "2y", "short_window": "20", "long_window": "50",
             "initial_capital": "10000", "fee_bps": "5", "slippage_bps": "0", "execution": "next_open",
             "position_size_pct": "100"}
VARIANTS = {
    "vectorized": {},
    "events": {"engine": "events"},
    "fixed": {"engine": "events", "trade_quantity": "3"},
    "stops": {"stop_loss_pct": "3", "take_profit_pct": "6", "trailing_pct": "4"},
    "stops_events": {"stop_loss_pct": "3", "take_profit_pct": "6", "engine": "events"},
    "size60": {"position_size_pct": "60", "slippage_bps": "5"},
    "breakdown": {"costs_breakdown": "true", "stop_loss_pct": "2"},
}
METRIC_KEYS = ("total_return_pct", "cagr_pct", "sharpe_ratio", "max_drawdown_pct", "final_equity", "num_trades",
               "buy_and_hold_return_pct")
STATUS_VALUES = ("strategy", "strategy_params", "params")
# Giro 11 (contratti I24, I25, I26): chiavi nuove fuori dall'impronta, i campi di prima restano quelli di 1cd0334.
ROUND11_KEYS = ("relative_metrics", "risk_profile", "monthly_summary")


def _before_round11(body: dict) -> dict:
    """La risposta di /api/backtest senza le chiavi nuove del giro 11 (ROUND11_KEYS) e di assumptions.approvals (voce 104)."""
    out = {k: v for k, v in body.items() if k not in ROUND11_KEYS}
    if isinstance(out.get("assumptions"), dict):
        out["assumptions"] = {k: v for k, v in out["assumptions"].items() if k != "approvals"}
    return out


def _canon(x):
    """
    Numeri a 10 cifre significative e a 8 decimali al massimo (pandas e numpy di altre versioni), chiavi ordinate. `dataset_sha256` si
    sostituisce con un segnaposto (deve però essere un'impronta di 64 cifre esadecimali): è l'hash dei byte
    esatti dei dati finti, e numpy calcola exp con istruzioni diverse a seconda della CPU (AVX512 o AVX2), quindi
    l'ultimo bit cambia da una macchina all'altra. L'algoritmo dell'impronta ha il suo test su dati scritti a mano
    (GOLDEN_SHA256 in tests/test_backtest_api.py).
    """
    if isinstance(x, dict):
        return {str(k): ("<sha256>" if k == "dataset_sha256" and isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)
                         else _canon(v)) for k, v in sorted(x.items(), key=lambda kv: str(kv[0]))}
    if isinstance(x, (list, tuple)):
        return [_canon(v) for v in x]
    if isinstance(x, float):
        # Anche a 8 decimali: i residui nell'ordine di 1e-5 (la cassa a fine corsa) cambiano alla settima cifra con l'ultimo bit.
        return x if not math.isfinite(x) else float(f"{round(x, 8):.10g}")
    return x


def _digest(x) -> str:
    return hashlib.sha256(json.dumps(_canon(x), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class _Replay:
    """Dati fino alla barra `t`, scaricati «adesso» per l'orologio del motore (come `_ReplayFetcher`)."""

    def __init__(self, data, clock):
        self.data, self.t, self.clock, self.last_source_used = data, 0, clock, "mock"

    def get_ohlcv_with_info(self, symbol, period, interval):
        from utils.data_fetcher import DataInfo

        df = self.data.iloc[: self.t + 1].copy()
        return df, DataInfo(symbol=symbol, interval=interval, requested_source="mock", source="mock", rows=len(df),
                            last_bar=df.index[-1].isoformat(),
                            fetched_at=(self.clock() - pd.Timestamp(0)).total_seconds())


def _bot_cycles(cfg, data, strategy=None, risk=None):
    """Un ciclo per candela giornaliera chiusa, motore costruito dalla configurazione (strategia compresa)."""
    from core.engine import TradingEngine
    from execution.broker import PaperBroker

    now = {"t": data.index[0]}
    fetcher = _Replay(data, lambda: now["t"])
    broker = PaperBroker(initial_cash=cfg.initial_capital, fee_bps=cfg.fee_bps, slippage_bps=cfg.slippage_bps)
    extra = {"risk": risk} if risk is not None else {}
    eng = TradingEngine(cfg, strategy=strategy, fetcher=fetcher, broker=broker, clock=lambda: now["t"], **extra)
    signals = []
    for t in range(eng.strategy.warmup_bars(), len(data)):
        fetcher.t = t
        now["t"] = data.index[t] + pd.Timedelta(days=1, minutes=2)
        signals.append(eng.run_cycle())
    return eng, broker, signals


CONTROL_STATUS_KEYS = {"uncertain_symbols", "kill_switch"}      # voci 99/102: campi di /api/status oltre a quelli del giro 10


def _stable_signal(s: dict) -> dict:
    """Il segnale senza ora del calcolo, id e ora dell'ordine, impronta del codice della strategia e hash delle chiusure nella chiave."""
    out = {k: v for k, v in s.items() if k != "evaluated_at"}
    if isinstance(out.get("order"), dict):
        # client_id (voci 99/102): identificativo come id e timestamp, i suoi valori li provano i test nuovi.
        out["order"] = {k: v for k, v in out["order"].items() if k not in ("id", "timestamp", "client_id")}
    if isinstance(out.get("signal_key"), dict):
        # `closes` è l'hash dei byte esatti delle chiusure: come `dataset_sha256`, cambia con la CPU (vedi _canon).
        out["signal_key"] = {k: v for k, v in out["signal_key"].items() if k not in ("code", "closes")}
    return out


def fingerprint() -> dict:
    """
    Impronta dei predefiniti: bot (ordini, cassa, posizione, chiavi e segnali per ciclo, stato), /api/status
    (chiavi e valori della strategia), /api/backtest e /api/backtest/costs sulle varianti di VARIANTS e gli stessi
    calcoli di web/static_api, con `utc_now` = REF_NOW. Per rifarla sul codice di un altro commit:
        git archive <commit> | tar -x -C /tmp/vecchio
        python -c "import runpy, sys; sys.path.insert(0, '/tmp/vecchio'); runpy.run_path('/tmp/vecchio/tests/conftest.py');
                   import json; print(json.dumps(runpy.run_path('tests/test_round10_integration.py')['fingerprint']()))"
    (da lanciare in /tmp/vecchio dopo averci copiato questo file in tests/).
    """
    from fastapi.testclient import TestClient

    import main
    import utils.data_fetcher as df_mod
    from config import Settings
    from utils.data_fetcher import generate_mock_ohlcv
    from web import static_api

    real_now = df_mod.utc_now
    df_mod.utc_now = lambda: REF_NOW
    main.engine.fetcher.clear_cache()
    try:
        data = generate_mock_ohlcv("SPY", "1y", "1d")
        cfg = replace(Settings(), symbol="SPY", data_source="mock", data_interval="1d", data_period="1y", short_window=20,
                      long_window=50, fee_bps=5.0, slippage_bps=5.0, initial_capital=10000.0, position_size_pct=100.0,
                      trade_quantity=0.0)
        eng, broker, signals = _bot_cycles(cfg, data)
        st = eng.status()
        bot = {"orders": [[o.side, o.price, o.quantity, o.reason] for o in broker.orders], "cash": broker.cash,
               "position": broker.get_position("SPY"),
               "signal_keys": sorted(set().union(*(set(s) for s in signals))),
               "signals": _digest([_stable_signal(s) for s in signals]),
               "status_keys": sorted(st), "status": {k: st.get(k) for k in STATUS_VALUES}}
        out = {"bot": bot, "api": {}, "site": {}}
        with TestClient(main.app) as client:
            status = client.get("/api/status").json()
            out["status"] = {"keys": sorted(status), **{k: status.get(k) for k in STATUS_VALUES}}
            for name, q in VARIANTS.items():
                # Giro 11: chiavi nuove fuori dall'impronta, i campi di prima restano quelli di 1cd0334.
                body = _before_round11(client.get("/api/backtest", params={**REF_QUERY, **q}).json())
                out["api"][name] = {"digest": _digest(body), "metrics": {k: body["metrics"].get(k) for k in METRIC_KEYS},
                                    "keys": sorted(body), "assumption_keys": sorted(body["assumptions"])}
                out["site"][name] = _digest(_before_round11(static_api.backtest({**REF_QUERY, **q}, None)))
            costs = client.get("/api/backtest/costs", params=REF_QUERY).json()
            out["api"]["costs"] = {"digest": _digest(costs)}
            out["site"]["costs"] = _digest(static_api.costs(REF_QUERY, None))
        return out
    finally:
        df_mod.utc_now = real_now
        main.engine.fetcher.clear_cache()


# Calcolata con fingerprint() sul codice di 1cd0334 (git archive, questo file copiato in tests/) e uguale a quella di
# questo codice salvo la chiave nuova strategy_exits di /api/status e di status() del bot (contratto I23).
REFERENCE = json.loads(r"""{
 "api": {
  "breakdown": {
   "assumption_keys": [
     "annualization", "bars", "candle_quality", "data_source", "data_start", "data_warning", "dataset_rows",
     "dataset_sha256", "engine", "execution", "fee_bps", "initial_capital", "period_end", "period_start",
     "sizing", "slippage_bps", "stops", "warmup_bars"
   ],
   "digest": "25f47a3d550806c18e1e503977e8128a7329dd120b563f544e272f712407f17d",
   "keys": [
     "assumptions", "bars", "benchmark_metrics", "costs_breakdown", "data_source", "equity_curve", "interval",
     "metrics", "monthly_returns", "period", "round_trips", "symbol", "trades", "warmup"
   ],
   "metrics": {
    "buy_and_hold_return_pct": 13.96,
    "cagr_pct": -5.7,
    "final_equity": 8994.11,
    "max_drawdown_pct": -10.06,
    "num_trades": 10,
    "sharpe_ratio": -2.201,
    "total_return_pct": -10.06
   }
  },
  "costs": {
   "digest": "9c9db21074b97cd57bc5bb46bbea1a676aa4620221b5e1636bce9e1058724ef8"
  },
  "events": {
   "assumption_keys": [
     "annualization", "bars", "candle_quality", "data_source", "data_start", "data_warning", "dataset_rows",
     "dataset_sha256", "engine", "execution", "fee_bps", "initial_capital", "period_end", "period_start",
     "sizing", "slippage_bps", "stops", "warmup_bars"
   ],
   "digest": "645efc0c7d39c4781bcd0641a7d570d84a712dae58d4dbbf2df5f97a3114dd2e",
   "keys": [
     "assumptions", "bars", "benchmark_metrics", "costs_breakdown", "data_source", "equity_curve", "interval",
     "metrics", "monthly_returns", "period", "rejected", "rejected_total", "round_trips", "skipped",
     "skipped_total", "symbol", "trades", "warmup"
   ],
   "metrics": {
    "buy_and_hold_return_pct": 13.96,
    "cagr_pct": 0.59,
    "final_equity": 10106.38,
    "max_drawdown_pct": -14.48,
    "num_trades": 9,
    "sharpe_ratio": 0.112,
    "total_return_pct": 1.06
   }
  },
  "fixed": {
   "assumption_keys": [
     "annualization", "bars", "candle_quality", "data_source", "data_start", "data_warning", "dataset_rows",
     "dataset_sha256", "engine", "execution", "fee_bps", "initial_capital", "period_end", "period_start",
     "sizing", "slippage_bps", "stops", "warmup_bars"
   ],
   "digest": "a40de0f298aad0a993e1b75f90cc6fe65a778010b810a7687e781566e149011a",
   "keys": [
     "assumptions", "bars", "benchmark_metrics", "costs_breakdown", "data_source", "equity_curve", "interval",
     "metrics", "monthly_returns", "period", "rejected", "rejected_total", "round_trips", "skipped",
     "skipped_total", "symbol", "trades", "warmup"
   ],
   "metrics": {
    "buy_and_hold_return_pct": 13.96,
    "cagr_pct": 0.03,
    "final_equity": 10004.82,
    "max_drawdown_pct": -0.48,
    "num_trades": 9,
    "sharpe_ratio": 0.066,
    "total_return_pct": 0.05
   }
  },
  "size60": {
   "assumption_keys": [
     "annualization", "bars", "candle_quality", "data_source", "data_start", "data_warning", "dataset_rows",
     "dataset_sha256", "engine", "execution", "fee_bps", "initial_capital", "period_end", "period_start",
     "sizing", "slippage_bps", "stops", "warmup_bars"
   ],
   "digest": "a4ec32620fc775a85ffcb19c4eef9e58863d440683aab8ab3ceeaa1e5133effc",
   "keys": [
     "assumptions", "bars", "benchmark_metrics", "costs_breakdown", "data_source", "equity_curve", "interval",
     "metrics", "monthly_returns", "period", "round_trips", "symbol", "trades", "warmup"
   ],
   "metrics": {
    "buy_and_hold_return_pct": 13.9,
    "cagr_pct": 0.26,
    "final_equity": 10047.78,
    "max_drawdown_pct": -9.21,
    "num_trades": 9,
    "sharpe_ratio": 0.073,
    "total_return_pct": 0.48
   }
  },
  "stops": {
   "assumption_keys": [
     "annualization", "bars", "candle_quality", "data_source", "data_start", "data_warning", "dataset_rows",
     "dataset_sha256", "engine", "execution", "fee_bps", "initial_capital", "period_end", "period_start",
     "sizing", "slippage_bps", "stops", "warmup_bars"
   ],
   "digest": "46cac9419d3dea3b81415638ffe29fb814dbe0563a9577283fc23a2340fbc483",
   "keys": [
     "assumptions", "bars", "benchmark_metrics", "costs_breakdown", "data_source", "equity_curve", "interval",
     "metrics", "monthly_returns", "period", "round_trips", "symbol", "trades", "warmup"
   ],
   "metrics": {
    "buy_and_hold_return_pct": 13.96,
    "cagr_pct": -3.64,
    "final_equity": 9352.31,
    "max_drawdown_pct": -8.86,
    "num_trades": 10,
    "sharpe_ratio": -0.676,
    "total_return_pct": -6.48
   }
  },
  "stops_events": {
   "assumption_keys": [
     "annualization", "bars", "candle_quality", "data_source", "data_start", "data_warning", "dataset_rows",
     "dataset_sha256", "engine", "execution", "fee_bps", "initial_capital", "period_end", "period_start",
     "sizing", "slippage_bps", "stops", "warmup_bars"
   ],
   "digest": "dba8dc3e630b9680a558dfee94951f3458f8ca7d2b118a8f0aae9c68f56a6299",
   "keys": [
     "assumptions", "bars", "benchmark_metrics", "costs_breakdown", "data_source", "equity_curve", "interval",
     "metrics", "monthly_returns", "period", "rejected", "rejected_total", "round_trips", "skipped",
     "skipped_total", "symbol", "trades", "warmup"
   ],
   "metrics": {
    "buy_and_hold_return_pct": 13.96,
    "cagr_pct": -3.73,
    "final_equity": 9337.3,
    "max_drawdown_pct": -9.01,
    "num_trades": 10,
    "sharpe_ratio": -0.691,
    "total_return_pct": -6.63
   }
  },
  "vectorized": {
   "assumption_keys": [
     "annualization", "bars", "candle_quality", "data_source", "data_start", "data_warning", "dataset_rows",
     "dataset_sha256", "engine", "execution", "fee_bps", "initial_capital", "period_end", "period_start",
     "sizing", "slippage_bps", "stops", "warmup_bars"
   ],
   "digest": "0685bd7daeff791f7757403549a243aa101664f635c2e6dcc6263a6ad2794769",
   "keys": [
     "assumptions", "bars", "benchmark_metrics", "costs_breakdown", "data_source", "equity_curve", "interval",
     "metrics", "monthly_returns", "period", "round_trips", "symbol", "trades", "warmup"
   ],
   "metrics": {
    "buy_and_hold_return_pct": 13.96,
    "cagr_pct": 0.59,
    "final_equity": 10106.37,
    "max_drawdown_pct": -14.48,
    "num_trades": 9,
    "sharpe_ratio": 0.112,
    "total_return_pct": 1.06
   }
  }
 },
 "bot": {
  "cash": 2.961431528092362e-05,
  "orders": [
   ["BUY", 87.06136347993788, 114.804111, null],
   ["SELL", 83.05004135455529, 114.804111, null],
   ["BUY", 92.23147985735154, 103.272294, null],
   ["SELL", 91.46494246519502, 103.272294, null],
   ["BUY", 97.52232125448, 96.760959, null]
  ],
  "position": 96.760959,
  "signal_keys": [
    "action", "close", "crossover", "data_source", "evaluated_at", "order", "orders_blocked", "signal",
    "signal_bar_close", "signal_key", "signal_reused", "skipped", "sma_long", "sma_short", "timestamp"
  ],
  "signals": "0a94a5c5ba629b5055d856605c9b21f2cb05371500a90605278e76f391f7f6d9",
  "status": {
   "params": {
    "atr_mult": 2.0,
    "atr_window": 14,
    "fee_bps": 5.0,
    "initial_capital": 10000.0,
    "interval": "1d",
    "long_window": 50,
    "period": "1y",
    "position_size_pct": 100.0,
    "risk_pct": 1.0,
    "short_window": 20,
    "sizer": "percent",
    "slippage_bps": 5.0,
    "trade_quantity": 0.0
   },
   "strategy": "moving_average_crossover",
   "strategy_params": {
    "execution": "next_open",
    "fee_bps": 5.0,
    "initial_capital": 10000.0,
    "long_window": 50,
    "position_size_pct": 100.0,
    "risk_free_rate": 0.0,
    "short_window": 20,
    "slippage_bps": 5.0,
    "stop_loss_pct": null,
    "take_profit_pct": null,
    "trailing_pct": null
   }
  },
  "status_keys": [
    "account", "cycles", "data", "data_interval", "data_period", "data_source", "last_data_source_used",
    "last_error", "last_run_at", "last_signal", "loop_interval_seconds", "params", "rating_filter", "risk",
    "running", "started_at", "state_db", "strategy", "strategy_params", "symbol"
  ]
 },
 "site": {
  "breakdown": "25f47a3d550806c18e1e503977e8128a7329dd120b563f544e272f712407f17d",
  "costs": "9c9db21074b97cd57bc5bb46bbea1a676aa4620221b5e1636bce9e1058724ef8",
  "events": "645efc0c7d39c4781bcd0641a7d570d84a712dae58d4dbbf2df5f97a3114dd2e",
  "fixed": "a40de0f298aad0a993e1b75f90cc6fe65a778010b810a7687e781566e149011a",
  "size60": "a4ec32620fc775a85ffcb19c4eef9e58863d440683aab8ab3ceeaa1e5133effc",
  "stops": "46cac9419d3dea3b81415638ffe29fb814dbe0563a9577283fc23a2340fbc483",
  "stops_events": "dba8dc3e630b9680a558dfee94951f3458f8ca7d2b118a8f0aae9c68f56a6299",
  "vectorized": "0685bd7daeff791f7757403549a243aa101664f635c2e6dcc6263a6ad2794769"
 },
 "status": {
  "keys": [
    "account", "cycles", "data", "data_interval", "data_period", "data_source", "last_data_source_used",
    "last_error", "last_run_at", "last_signal", "loop_interval_seconds", "params", "rating_filter", "risk",
    "running", "started_at", "state_db", "strategy", "strategy_params", "symbol"
  ],
  "params": {
   "atr_mult": 2.0,
   "atr_window": 14,
   "fee_bps": 5.0,
   "initial_capital": 10000.0,
   "interval": "5m",
   "long_window": 50,
   "period": "5d",
   "position_size_pct": 100.0,
   "risk_pct": 1.0,
   "short_window": 20,
   "sizer": "percent",
   "slippage_bps": 0.0,
   "trade_quantity": 0.0
  },
  "strategy": "moving_average_crossover",
  "strategy_params": {
   "execution": "next_open",
   "fee_bps": 5.0,
   "initial_capital": 10000.0,
   "long_window": 50,
   "position_size_pct": 100.0,
   "risk_free_rate": 0.0,
   "short_window": 20,
   "slippage_bps": 0.0,
   "stop_loss_pct": null,
   "take_profit_pct": null,
   "trailing_pct": null
  }
 }
}
""")


def _close(a, b, path=""):
    if isinstance(a, dict):
        assert isinstance(b, dict) and set(a) == set(b), (path, sorted(set(a) ^ set(b or {})))
        for k in a:
            _close(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, list):
        assert isinstance(b, list) and len(a) == len(b), (path, a, b)
        for i, (x, y) in enumerate(zip(a, b)):
            _close(x, y, f"{path}[{i}]")
    elif isinstance(a, float) and isinstance(b, (int, float)) and not isinstance(b, bool):
        assert math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-9), (path, a, b)
    else:
        assert a == b, (path, a, b)


@pytest.fixture
def ref_now(monkeypatch):
    """Serie mock con le date dell'impronta; la cache dei dati dell'API si svuota prima e dopo."""
    import main
    import utils.data_fetcher as df_mod

    monkeypatch.setattr(df_mod, "utc_now", lambda: REF_NOW)
    main.engine.fetcher.clear_cache()
    yield REF_NOW
    main.engine.fetcher.clear_cache()


# ------------------------------------------------ 1. Predefiniti: come prima del giro (1cd0334)
def test_defaults_bot_status_backtest_and_site_are_the_same_as_before_round_10():
    from fastapi.testclient import TestClient

    import main

    got = fingerprint()
    # Unica differenza ammessa: la chiave strategy_exits (null con gli stop spenti) in /api/status e in status().
    for where in (("status", "keys"), ("bot", "status_keys")):
        ref_keys, new_keys = REFERENCE[where[0]][where[1]], got[where[0]][where[1]]
        # Voci 99/102: /api/status ha in più anche i campi dei comandi d'emergenza (engine.status() no).
        extra = {"strategy_exits"} | (CONTROL_STATUS_KEYS if where == ("status", "keys") else set())
        assert set(new_keys) - set(ref_keys) == extra and not set(ref_keys) - set(new_keys), where
        got[where[0]][where[1]] = ref_keys
    _close(REFERENCE, got)
    # API e sito senza server: stessa risposta (a 10 cifre significative) per ogni variante, costi compresi.
    assert got["site"] == {k: v["digest"] for k, v in got["api"].items()}
    with TestClient(main.app) as client:
        assert client.get("/api/status").json()["strategy_exits"] is None
    assert main.engine.exits is None and main.engine.status()["strategy_exits"] is None


@pytest.mark.parametrize("name", ["vectorized", "events"])
def test_defaults_have_the_round_11_keys_equal_on_the_api_and_the_site(ref_now, name):
    from fastapi.testclient import TestClient

    import main
    from web import static_api

    q = {**REF_QUERY, **VARIANTS[name]}
    with TestClient(main.app) as client:
        api = client.get("/api/backtest", params=q).json()
    site = static_api.backtest(q, None)
    for key in ROUND11_KEYS:
        assert isinstance(api.get(key), dict) and api[key] == site[key], key


# ------------------------------------------------ 2. Bot con RSI/MACD e stop della strategia = backtest a eventi
TUNED = {"rsi_window": 7, "macd_fast": 5, "macd_slow": 13, "macd_signal": 5, "sto_k": 9, "sto_smooth": 2, "norm_window": 20,
         "sigma": 1.3, "threshold": 0.05}


def test_bot_with_rsi_and_strategy_stops_matches_the_event_backtest_order_by_order(monkeypatch, ref_now):
    from fastapi.testclient import TestClient

    import main
    from backtest.event_driven import run_event_backtest
    from config import Settings
    from core.pipeline import BOT_EXIT_REASONS
    from strategy.rsi_macd import RsiMacdFuzzy, RsiMacdParams
    from utils.data_fetcher import generate_mock_ohlcv

    monkeypatch.setenv("STRATEGY", "rsi_macd_fuzzy")
    monkeypatch.setenv("STRATEGY_PARAMS", json.dumps(TUNED))
    monkeypatch.setenv("STOP_LOSS_PCT", "3")
    monkeypatch.setenv("TAKE_PROFIT_PCT", "6")
    cfg = replace(Settings(), symbol="SPY", data_source="mock", data_interval="1d", data_period="1y", fee_bps=5.0,
                  slippage_bps=5.0, initial_capital=10000.0, position_size_pct=100.0, trade_quantity=0.0)
    assert cfg.strategy == "rsi_macd_fuzzy" and cfg.strategy_params == TUNED
    assert (cfg.stop_loss_pct, cfg.take_profit_pct, cfg.trailing_pct) == (3.0, 6.0, None)
    data = generate_mock_ohlcv("SPY", "1y", "1d")
    eng, broker, signals = _bot_cycles(cfg, data)          # strategia e stop dalla sola configurazione
    want = RsiMacdParams(**TUNED, initial_capital=10000.0, fee_bps=5.0, slippage_bps=5.0, stop_loss_pct=3.0,
                         take_profit_pct=6.0)
    assert type(eng.strategy) is RsiMacdFuzzy and eng.strategy.params == want and eng.exits is not None
    st = eng.status()
    assert st["strategy"] == "rsi_macd_fuzzy" and st["strategy_exits"]["stop_loss_pct"] == 3.0
    assert st["strategy_exits"]["take_profit_pct"] == 6.0 and st["strategy_exits"]["trailing_pct"] is None
    # Il gemello del bot: backtest a eventi con execution="close" (ordine al close della candela del segnale, stop
    # dalla candela dopo quella dell'acquisto), stessi parametri, rifatto barra per barra (strict).
    ev = run_event_backtest(RsiMacdFuzzy(replace(want, execution="close")), data, symbol="SPY", strict=True)
    bars = [s["timestamp"] for s in signals for _ in ([s["order"]] if s.get("order") and s["order"]["status"] == "filled" else [])]
    orders = [o for o in broker.orders]
    assert len(orders) == len(bars)
    pending = ev.metrics["pending_order"]
    n = len(ev.trades)
    assert len(orders) == n + (1 if pending else 0) and (not pending or orders[-1].side == pending)
    assert bars[:n] == [i.isoformat() for i in ev.trades.index]
    assert [o.side for o in orders[:n]] == ev.trades["side"].tolist()
    assert [o.price for o in orders[:n]] == ev.trades["price"].tolist()
    assert [o.quantity for o in orders[:n]] == ev.trades["quantity"].tolist()
    assert [o.reason or "signal" for o in orders[:n]] == ev.trades["reason"].tolist()
    fired = {r for r in ev.trades["reason"] if r in BOT_EXIT_REASONS}
    assert fired, "nessuna uscita della strategia: il test non prova nulla"
    # Come fa la pagina («Usa la configurazione del bot»): strategia, campi e stop dello stato rimandati a /api/backtest.
    q = {"symbol": "SPY", "interval": "1d", "period": "1y", "strategy": st["strategy"], "fee_bps": "5", "slippage_bps": "5",
         "initial_capital": "10000", "stop_loss_pct": "3", "take_profit_pct": "6",
         **{k: str(st["strategy_params"][k]) for k in TUNED}}
    with TestClient(main.app) as client:
        r = client.get("/api/backtest", params=q)
    assert r.status_code == 200, r.text
    params = r.json()["metrics"]["params"]
    assert {k: params[k] for k in TUNED} == TUNED and params["stop_loss_pct"] == 3.0 and params["take_profit_pct"] == 6.0


# ------------------------------------------------ 3. RSI/MACD con la lente: API = sito, motivo «non di mercato»
@pytest.mark.parametrize("engine", ["vectorized", "events"])
def test_rsi_backtest_with_the_lens_on_mock_data_is_the_same_on_the_api_and_the_site(ref_now, engine):
    from fastapi.testclient import TestClient

    import main
    from web import static_api
    from web.report import LENS_MOCK_REASON

    q = {**{k: v for k, v in REF_QUERY.items() if k not in ("short_window", "long_window")}, "strategy": "rsi_macd_fuzzy",
         **{k: str(v) for k, v in TUNED.items()}, "stop_loss_pct": "2", "take_profit_pct": "2", "lens": "5m", "engine": engine}
    with TestClient(main.app) as client:
        r = client.get("/api/backtest", params=q)
    assert r.status_code == 200, r.text
    body = r.json()
    assert static_api.backtest(q, None) == body
    lens = body["assumptions"]["lens"]
    assert lens["requested"] == "5m" and lens["used"] is False and lens["reason"] == LENS_MOCK_REASON.format(lens="5m")
    assert body["metrics"]["strategy"] == "rsi_macd_fuzzy" and body["metrics"]["params"]["rsi_window"] == 7
    # Regola prudente: stessi risultati della stessa richiesta senza lente (che non ha la chiave lens).
    without = static_api.backtest({k: v for k, v in q.items() if k != "lens"}, None)
    assert "lens" not in without["assumptions"]
    assert {k: v for k, v in body["metrics"].items() if k != "lens"} == without["metrics"]


def test_rsi_backtest_with_a_real_looking_lens_uses_it(monkeypatch, ref_now):
    """Candele 5m costruite e dichiarate di mercato: con RSI/MACD la lente decide le barre ambigue (target prima)."""
    from fastapi.testclient import TestClient

    import main
    from strategy.rsi_macd import RsiMacdFuzzy, RsiMacdParams
    from utils.data_fetcher import DataInfo, generate_mock_ohlcv

    daily = generate_mock_ohlcv("SPY", "2y", "1d")
    # Per ogni giorno due candele 5m: prima il massimo, poi il minimo (complete e coerenti con la candela del giorno).
    rows = []
    for day, bar in daily.iterrows():
        rows.append((day + pd.Timedelta(hours=14), bar["high"], bar["high"]))
        rows.append((day + pd.Timedelta(hours=14, minutes=5), bar["low"], bar["low"]))
    lens = pd.DataFrame({"high": [r[1] for r in rows], "low": [r[2] for r in rows]}, index=pd.DatetimeIndex([r[0] for r in rows]))
    lens["open"], lens["close"], lens["volume"] = lens["high"], lens["low"], 1.0

    def fetch(symbol, period="2y", interval="1d", use_cache=True):
        frame = daily if interval == "1d" else lens
        return frame.copy(), DataInfo(symbol=symbol.upper(), interval=interval, requested_source="yahoo", source="yahoo",
                                      rows=len(frame), last_bar=None, fetched_at=0.0)

    monkeypatch.setattr(main.engine.fetcher, "get_ohlcv_with_info", fetch)
    q = {**{k: v for k, v in REF_QUERY.items() if k not in ("short_window", "long_window")}, "strategy": "rsi_macd_fuzzy",
         **{k: str(v) for k, v in TUNED.items()}, "stop_loss_pct": "2", "take_profit_pct": "2", "lens": "5m"}
    with TestClient(main.app) as client:
        body = client.get("/api/backtest", params=q).json()
        plain = client.get("/api/backtest", params={k: v for k, v in q.items() if k != "lens"}).json()
    m, a = body["metrics"], body["assumptions"]["lens"]
    assert a["used"] is True and a["data_source"] == "yahoo" and a["rows"] > 0, a
    assert m["lens"]["used"] is True and m["lens"]["ambiguous_bars"] >= 1, m["lens"]
    assert m["lens"]["resolved"] == m["lens"]["ambiguous_bars"] and m["lens"]["unresolved"] == 0, m["lens"]
    # Le barre ambigue decise dalla lente (target prima) cambiano le uscite rispetto alla regola prudente.
    reasons = lambda b: [t["exit_reason"] for t in b["round_trips"]]
    assert reasons(body).count("take_profit") > reasons(plain).count("take_profit")
    # Stesso calcolo della strategia diretta con la stessa lente.
    strat = RsiMacdFuzzy(RsiMacdParams(**TUNED, fee_bps=5.0, slippage_bps=0.0, stop_loss_pct=2.0, take_profit_pct=2.0))
    # lens_interval è l'intervallo delle candele del backtest (durata nominale della barra, come tail["interval"]).
    direct = strat.backtest(daily, bars_per_year=m["bars_per_year"], lens=lens[["high", "low"]], lens_interval="1d")
    assert direct.metrics["lens"] == m["lens"]
    assert math.isclose(direct.metrics["total_return_pct"], m["total_return_pct"], rel_tol=1e-9, abs_tol=1e-9)


# ------------------------------------------------ 4. Catalogo delle strategie: API = sito
def test_strategies_endpoint_is_the_static_site_catalog():
    from fastapi.testclient import TestClient

    import main
    from strategy.quant_model import strategy_names
    from web import static_api

    with TestClient(main.app) as client:
        r = client.get("/api/strategies")
    assert r.status_code == 200 and r.json() == static_api.strategies()
    assert [s["name"] for s in r.json()["strategies"]] == list(strategy_names()) == ["moving_average_crossover", "rsi_macd_fuzzy"]


# ------------------------------------------------ 5. Sito senza server: nessun import da server
def test_static_site_files_have_no_server_imports_and_run_the_round_10_features():
    import ast

    from tools import build_static_site

    banned = {"fastapi", "yfinance", "uvicorn", "requests", "httpx", "config", "main", "aiohttp", "urllib3", "starlette"}
    for f in build_static_site.PY_FILES:
        tree = ast.parse((ROOT / f).read_text(encoding="utf-8"))
        top = {a.name.split(".")[0] for n in tree.body if isinstance(n, ast.Import) for a in n.names}
        top |= {n.module.split(".")[0] for n in tree.body if isinstance(n, ast.ImportFrom) and n.module}
        assert not top & banned, (f, top & banned)
    # In un interprete dove i moduli da server non si possono importare il sito dà catalogo, backtest RSI con stop e
    # lente (motivo «non di mercato») e il blocco degli studi che cercano coppie di medie.
    code = """
import sys
for name in ("config", "fastapi", "yfinance", "requests", "httpx", "uvicorn", "main", "starlette"):
    sys.modules[name] = None
from web import static_api
cat = static_api.strategies()
assert [s["name"] for s in cat["strategies"]] == ["moving_average_crossover", "rsi_macd_fuzzy"], cat
q = {"symbol": "SPY", "interval": "1d", "period": "2y", "strategy": "rsi_macd_fuzzy", "rsi_window": "7", "stop_loss_pct": "3", "take_profit_pct": "6",
     "lens": "5m", "engine": "events"}
bt = static_api.backtest(q, None)
assert bt["metrics"]["strategy"] == "rsi_macd_fuzzy" and bt["assumptions"]["lens"]["used"] is False, bt["assumptions"]
print("ok")
"""
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0 and out.stdout.strip().endswith("ok"), out.stderr[-2000:]
