"""Voce 102: «Chiudi tutto e ferma» e kill_switch (nessun nuovo BUY, anche dopo un riavvio o la staffetta)."""
from __future__ import annotations

import json
import sqlite3

import pytest

from execution.broker import PaperBroker
from tests.test_bot_exits import Bot, _candles, _params
from tests.test_state_db import _cycles, _engine
from tools import bot_once

UP = [(100, 101, 99, 100, 1)] * 6


def _bot(rows=UP, **kw):
    return Bot(_candles(rows), _params(), **kw)


# ------------------------------------------------------------------ 32
def test_kill_switch_blocks_buys_but_lets_sells_and_stops_pass():
    from core.engine import KILL_SWITCH_TEXT

    # solo BUY bloccato
    bot = _bot()
    bot.engine.kill_switch = True
    signal = bot.cycle(0)
    assert signal["order"] is None and signal["skipped"] == KILL_SWITCH_TEXT and bot.broker.orders == []
    # SELL da segnale: passa
    rows = [(100, 101, 99, 100, 1), (100, 101, 99, 100, 0), (100, 101, 99, 100, 0)]
    bot = Bot(_candles(rows), _params())
    bot.cycle(0)
    bot.engine.kill_switch = True
    assert bot.cycle(1)["action"] == "SELL"
    # uscita della strategia (stop loss) passa
    rows = [(100, 101, 99, 100, 1), (100, 102, 98, 101, 1), (100, 101, 90, 92, 1)]
    bot = Bot(_candles(rows), _params(stop_loss_pct=5.0))
    bot.cycle(0)
    bot.engine.kill_switch = True
    bot.cycle(1)
    out = bot.cycle(2)
    assert out["order"]["side"] == "SELL" and out["order"]["reason"] == "stop_loss"
    # stop delle protezioni passa
    bot = Bot(_candles(rows), _params(), risk=None, risk_stop_loss_pct=3.0)
    bot.cycle(0)
    bot.engine.kill_switch = True
    bot.cycle(1)
    out = bot.cycle(2)
    assert out["order"] and out["order"]["side"] == "SELL"


# ------------------------------------------------------------------ 33
def test_restart_from_the_archive_never_buys_with_kill_switch(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    a, fa = _engine(path, monkeypatch, signals=[0])
    a.kill_switch = True
    _cycles(a, fa, 1)
    a.state_store.close()
    con = sqlite3.connect(path)
    assert con.execute("SELECT kill_switch FROM snapshots").fetchone()[0] == 1
    con.close()
    b, fb = _engine(path, monkeypatch, signals=[1])
    assert b.kill_switch is True and b.controls_status()["kill_switch"] is True
    out = _cycles(b, fb, 2)
    assert all(s["order"] is None for s in out) and b.broker.orders == []


# ------------------------------------------------------------------ 34
def _bot_once_env(monkeypatch):
    import core.engine as engine_mod

    for k, v in (("DATA_SOURCE", "mock"), ("SYMBOL", "BTC-USD"), ("DATA_INTERVAL", "1h"), ("DATA_PERIOD", "60d")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(engine_mod.MovingAverageCrossover, "latest_signal",
                        lambda self, data: {"timestamp": "t", "close": 1.0, "signal": 1, "action": "BUY"})


def test_bot_once_kill_switch_survives_between_runs(tmp_path, monkeypatch):
    _bot_once_env(monkeypatch)
    env = tmp_path / "state"
    (env).mkdir()
    (env / "status.json").write_text(json.dumps({"cycles": 1, "kill_switch": True}))
    for _ in range(2):
        assert bot_once.main(["--state-dir", str(env)]) == 0
        status = json.loads((env / "status.json").read_text())
        assert status["kill_switch"] is True and status["last_signal"]["order"] is None
        assert PaperBroker.from_state(json.loads((env / "broker.json").read_text())).orders == []
    status["kill_switch"] = "si"
    (env / "status.json").write_text(json.dumps(status))
    before = (env / "broker.json").read_bytes()
    assert bot_once.main(["--state-dir", str(env)]) == 1
    assert (env / "broker.json").read_bytes() == before
    assert "kill_switch" in json.loads((env / "status.json").read_text())["last_error"]


# ------------------------------------------------------------------ 45
def test_kill_switch_off_leaves_the_bot_as_before(monkeypatch):
    from tests.test_risk import test_default_settings_keep_the_bot_identical

    assert _bot().engine.kill_switch is False
    assert _bot().engine.controls_status()["kill_switch"] is False
    test_default_settings_keep_the_bot_identical(monkeypatch)
