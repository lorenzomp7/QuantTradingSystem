"""
Contratti del giro 5 fra server e pagina (I12, I13, I14): forme JSON che la dashboard legge.

* I12: /api/status["standby"] (solo sul server di riserva) con gate_skips e last_gate_at; /health["standby"]
  resta {active, primary_ok} perché lo legge la sentinella.
* I13: GET /api/bot/equity?limit= → {"symbol", "initial_capital", "source", "rows": [...]}; source è
  "memory", "state_db" o "state_db+memory" (archivio con scritture fallite completato dalla memoria).
* I14: utils.candle_checks.validate_ohlcv(data, interval, market) → dizionario della qualità delle candele;
  in /api/status["data"]["quality"] con in più block e window (e error se il controllo è fallito).
"""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from config import Settings
from core.engine import EQUITY_ROW_FIELDS, TradingEngine
from core.standby import StandbyOptions, StandbyRelay
from utils.candle_checks import validate_ohlcv
from utils.data_fetcher import DataInfo, generate_mock_ohlcv

ROOT = Path(__file__).resolve().parent.parent

I12_KEYS = {
    # chiavi di main (giro 4)
    "active", "checks", "takes", "releases", "primary_ok", "last_error", "check_seconds", "down_seconds",
    "up_seconds",
    # giro 5: gli orari della staffetta sono su un orologio monotono (*_mono, secondi utili solo come
    # differenze) e in ISO UTC (*_at); last_check, last_ok, fail_since e ok_since non ci sono più
    "last_check_mono", "last_ok_mono", "fail_since_mono", "ok_since_mono",
    "last_check_at", "last_ok_at", "fail_since_at", "ok_since_at",
    "gate_skips", "last_gate_at", "manual_stop", "probe_error", "take_in_seconds", "release_in_seconds",
}
I13_KEYS = {"symbol", "initial_capital", "source", "rows"}
I14_KEYS = {"ok", "bars", "interval", "market", "gaps", "nonpositive_prices", "high_below_low", "zero_volume",
            "last_bad_bar", "errors", "warnings"}


class _Engine:
    is_running = False

    async def start(self):
        self.is_running = True

    async def stop(self):
        self.is_running = False


# ------------------------------------------------------------------ I12
def test_i12_standby_status_shape():
    relay = StandbyRelay("https://vm.example/health", _Engine(), StandbyOptions(), probe=lambda u, t: False)
    st = relay.status()
    assert set(st) == I12_KEYS
    assert st["gate_skips"] == 0 and st["last_gate_at"] is None and st["manual_stop"] is False
    json.dumps(st)


def test_i12_times_iso_and_monotonic():
    import asyncio

    answers = iter([False, False, True])
    now = [100.0]
    relay = StandbyRelay("https://vm.example/health", _Engine(), StandbyOptions(down_seconds=3600),
                         probe=lambda u, t: next(answers), clock=lambda: now[0])
    st = relay.status()
    assert st["last_check_at"] is None and st["last_check_mono"] is None
    asyncio.run(relay.check_once())
    now[0] += 60
    asyncio.run(relay.check_once())
    st = relay.status()
    assert st["fail_since_mono"] == 100.0 and st["last_check_mono"] == 160.0 and st["last_ok_mono"] is None
    first_fail = st["fail_since_at"]
    assert pd.Timestamp(first_fail) <= pd.Timestamp(st["last_check_at"])
    assert st["ok_since_at"] is None and st["last_ok_at"] is None
    now[0] += 60
    asyncio.run(relay.check_once())                      # VM su
    st = relay.status()
    assert st["fail_since_at"] is None and st["fail_since_mono"] is None
    assert st["ok_since_at"] == st["last_ok_at"] == st["last_check_at"] and st["ok_since_mono"] == 220.0


def test_i12_gate_counts_skips_and_time():
    relay = StandbyRelay("https://vm.example/health", _Engine(), StandbyOptions(), probe=lambda u, t: True)
    assert relay.gate() == "VM attiva: ordini solo sulla VM"
    st = relay.status()
    assert st["gate_skips"] == 1 and isinstance(st["last_gate_at"], str)
    pd.Timestamp(st["last_gate_at"])          # ISO leggibile
    down = StandbyRelay("https://vm.example/health", _Engine(), StandbyOptions(), probe=lambda u, t: False)
    assert down.gate() is None and down.status()["gate_skips"] == 0


def test_i12_health_standby_unchanged_for_the_sentinel(monkeypatch):
    """La sentinella (sentinella.yml) legge /health["standby"]: deve restare {active, primary_ok}."""
    import main

    fake = StandbyRelay("https://vm.example/health", main.engine,
                        StandbyOptions(check_seconds=3600, down_seconds=3600, up_seconds=3600, timeout_seconds=1),
                        probe=lambda u, t: True)
    monkeypatch.setattr(main, "relay", fake)
    with TestClient(main.app) as client:
        h = client.get("/health").json()
        assert set(h["standby"]) == {"active", "primary_ok"}
        assert set(client.get("/api/status").json()["standby"]) == I12_KEYS


# ------------------------------------------------------------------ I13
class _Reveal:
    last_source_used = "mock"

    def __init__(self, full, k):
        self.full, self.k = full, k

    def pin(self, *a):
        pass

    def now(self):
        return self.full.index[self.k - 1] + pd.Timedelta(minutes=30)

    def get_ohlcv_with_info(self, symbol, period, interval):
        df = self.full.iloc[: self.k].copy()
        fetched = (self.now() - pd.Timestamp(0)).total_seconds()
        return df, DataInfo(symbol=symbol, interval=interval, requested_source="mock", source="mock",
                            rows=len(df), last_bar=df.index[-1].isoformat(), fetched_at=fetched)


def test_i13_equity_shape_two_cycles_two_rows():
    full = generate_mock_ohlcv("X", "60d", "1h")
    cfg = replace(Settings(), symbol="X", data_interval="1h", data_period="60d", broker="paper", state_db_path="")
    fetcher = _Reveal(full, 80)
    eng = TradingEngine(cfg, fetcher=fetcher, clock=fetcher.now)
    for _ in range(2):
        eng.run_cycle()
        fetcher.k += 1
    out = eng.equity(500)
    assert set(out) == I13_KEYS and out["source"] == "memory" and out["symbol"] == "X"
    assert out["initial_capital"] == cfg.initial_capital
    assert len(out["rows"]) == 2 and all(set(r) == set(EQUITY_ROW_FIELDS) for r in out["rows"])
    assert out["rows"][-1]["equity"] == eng.broker.get_account()["equity"]
    assert eng.equity(1)["rows"] == out["rows"][-1:]
    json.dumps(out)


def test_i13_endpoint(monkeypatch):
    import main

    with TestClient(main.app) as client:
        r = client.get("/api/bot/equity", params={"limit": 3})
        assert r.status_code == 200 and set(r.json()) == I13_KEYS
        assert client.get("/api/bot/equity", params={"limit": 0}).status_code == 422


# ------------------------------------------------------------------ I14
def test_i14_shape_clean_series():
    data = generate_mock_ohlcv("BTC-USD", "5d", "5m")
    q = validate_ohlcv(data, "5m", "crypto")
    assert set(q) == I14_KEYS | {"calendar", "suspicious_bars", "last_suspicious_bar"}                   # giro 7: I18 aggiunge il calendario
    assert q["ok"] is True and q["bars"] == len(data) and q["errors"] == []
    json.dumps(q)


def test_i14_errors_and_warnings():
    data = generate_mock_ohlcv("BTC-USD", "5d", "1h").iloc[:50].copy()
    data.iloc[10, data.columns.get_loc("close")] = 0.0
    data.iloc[20, data.columns.get_loc("high")] = data["low"].iloc[20] - 1
    data.iloc[30, data.columns.get_loc("volume")] = 0
    data = data.drop(data.index[40])
    q = validate_ohlcv(data, "1h", "crypto")
    assert q["ok"] is False
    assert (q["nonpositive_prices"], q["high_below_low"], q["zero_volume"], q["gaps"]) == (1, 1, 1, 1)
    assert len(q["errors"]) == 2 and len(q["warnings"]) == 2
    assert q["last_bad_bar"] == data.index[20].isoformat()


def test_i14_is_pure_module():
    """Finisce nel sito statico (Pyodide): niente rete, config o FastAPI a livello di modulo."""
    tree = ast.parse((ROOT / "utils" / "candle_checks.py").read_text(encoding="utf-8"))
    names = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add((node.module or "").split(".")[0])
    assert names <= {"__future__", "re", "numpy", "pandas"}, names


def test_i14_in_status_with_block_and_window(monkeypatch):
    """/api/status["data"]["quality"]: chiavi I14 più block (DATA_QUALITY_BLOCK) e window (candele che decidono
    gli ordini: {bars, ok, errors}); se il controllo fallisce, scheletro I14 con ok None più error."""
    full = generate_mock_ohlcv("X", "60d", "1h")
    cfg = replace(Settings(), symbol="X", data_interval="1h", data_period="60d", broker="paper", state_db_path="")
    fetcher = _Reveal(full, 80)
    eng = TradingEngine(cfg, fetcher=fetcher, clock=fetcher.now)
    eng.run_cycle()
    q = eng.status()["data"]["quality"]
    # giro 7 (I18): calendar, block_reasons, blocked_since e window.recent_gaps in più
    assert set(q) == I14_KEYS | {"calendar", "suspicious_bars", "last_suspicious_bar", "block", "window", "block_reasons", "blocked_since"}
    assert set(q["window"]) == {"bars", "ok", "errors", "recent_gaps", "suspicious_bar"}     # voce 100
    import core.engine as ce

    monkeypatch.setattr(ce, "validate_ohlcv", lambda *a: 1 / 0)
    fetcher.k += 1
    eng.run_cycle()
    q = eng.status()["data"]["quality"]
    assert set(q) == I14_KEYS | {"calendar", "suspicious_bars", "last_suspicious_bar", "block", "window", "error", "block_reasons", "blocked_since"}
    assert q["ok"] is None and q["block_reasons"] == [] and q["window"]["recent_gaps"] is None


@pytest.mark.parametrize("bad", ["crypt", None])
def test_i14_unknown_market(bad):
    with pytest.raises(ValueError):
        validate_ohlcv(pd.DataFrame({"close": [1.0]}, index=pd.DatetimeIndex(["2024-01-01"])), "1d", bad)


def test_i14_nan_counts_as_bad_price():
    idx = pd.date_range("2024-01-01", periods=3, freq="D")
    df = pd.DataFrame({"open": [1, np.nan, 1], "high": [2, 2, 2], "low": [1, 1, 1], "close": [1, 1, 1],
                       "volume": [5, 5, 5]}, index=idx)
    q = validate_ohlcv(df, "1d", "crypto")
    assert q["ok"] is False and q["nonpositive_prices"] == 1
