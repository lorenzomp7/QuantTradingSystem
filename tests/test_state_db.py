"""
Archivio facoltativo del bot (voce 14 del Piano): `core/state_store.py`, SQLite della libreria standard.

Si accende con STATE_DB_PATH (vuota = spento, il bot di sempre). Una transazione per ciclo;
all'avvio il conto torna con `PaperBroker.from_state` (riconciliato), solo con il broker paper.
Un errore di scrittura non ferma il ciclo; un archivio illeggibile non si sostituisce mai con un
conto nuovo: ordini sospesi con un motivo chiaro e file lasciato com'è.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace

import pandas as pd
import pytest

from config import Settings
from core.engine import TradingEngine
from execution.broker import PaperBroker
from utils.data_fetcher import DataInfo, generate_mock_ohlcv


class _Reveal:
    """Dati fissi con una candela in più a ogni `step`; l'ultima è in formazione."""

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


FULL = generate_mock_ohlcv("X", "60d", "1h")


def _cfg(path, **changes):
    base = dict(data_source="mock", symbol="X", data_interval="1h", data_period="60d", fee_bps=5.0,
                slippage_bps=0.0, broker="paper", state_db_path=str(path))
    return replace(Settings(), **{**base, **changes})


def _engine(path, monkeypatch, k=60, signals=None, **changes):
    """Motore come in main.py (senza broker passato), segnale che segue `signals` ciclo per ciclo."""
    cfg = _cfg(path, **changes)
    fetcher = _Reveal(FULL, k)
    eng = TradingEngine(cfg, fetcher=fetcher, clock=fetcher.now)
    seq = list(signals or [1, 1, 0, 0, 1])

    def latest(data):
        value = seq[min(eng.cycles, len(seq) - 1)]
        return {"timestamp": data.index[-1].isoformat(), "close": float(data["close"].iloc[-1]),
                "signal": value, "action": "HOLD"}

    monkeypatch.setattr(eng.strategy, "latest_signal", latest)
    return eng, fetcher


def _cycles(eng, fetcher, n):
    out = []
    for _ in range(n):
        out.append(eng.run_cycle())
        fetcher.k += 1
    return out


def _rows(path, sql):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("STATE_DB_PATH", raising=False)
    eng = TradingEngine(replace(Settings(), data_source="mock"))
    assert eng.state_store is None and eng.status()["state_db"] is None
    eng.run_cycle()
    assert not list(tmp_path.iterdir())


def test_cycles_are_archived_one_transaction_each(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch)
    sigs = _cycles(eng, fetcher, 5)
    assert [s["action"] for s in sigs] == ["BUY", "HOLD", "SELL", "HOLD", "BUY"]
    assert _rows(db, "PRAGMA journal_mode")[0][0] == "wal"
    assert _rows(db, "SELECT value FROM meta WHERE key = 'version'") == [("1",)]
    snap = _rows(db, "SELECT broker_state, signal_history, last_signal, risk_state, cycles FROM snapshots")
    assert len(snap) == 1
    broker_state, history, last_signal, risk_state, cycles = snap[0]
    assert json.loads(broker_state) == json.loads(json.dumps(eng.broker.to_state()))
    assert cycles == 5 and json.loads(last_signal)["evaluated_at"] == eng.last_signal["evaluated_at"]
    assert len(json.loads(history)) == 5 and risk_state is None
    orders = _rows(db, "SELECT id, side, quantity, price, status FROM orders ORDER BY rowid")
    assert [(o.id, o.side, o.quantity, o.price, o.status) for o in eng.broker.orders] == orders
    assert len(_rows(db, "SELECT * FROM equity_snapshots")) == 5
    signals = _rows(db, "SELECT action, orders_blocked FROM signals ORDER BY id")
    assert [a for a, _ in signals] == ["BUY", "HOLD", "SELL", "HOLD", "BUY"]
    st = eng.status()["state_db"]
    assert st["path"] == str(db) and st["writes"] == 5 and st["last_error"] is None
    assert st["suspended"] is None and st["loaded"] is False


def test_restart_reloads_the_reconciled_account(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch, risk_stop_loss_pct=50.0)
    _cycles(eng, fetcher, 4)
    before = eng.broker.to_state()
    again, fetcher2 = _engine(db, monkeypatch, k=fetcher.k, risk_stop_loss_pct=50.0)
    assert again.broker.to_state() == json.loads(json.dumps(before))
    assert again.cycles == 4 and again.last_signal == json.loads(json.dumps(eng.last_signal, default=str))
    assert len(again.signal_history) == 4 and again._last_rejection == eng._last_rejection
    assert again.protection.to_state() == eng.protection.to_state()
    st = again.status()["state_db"]
    assert st["loaded"] is True and st["loaded_cycles"] == 4 and st["suspended"] is None
    _cycles(again, fetcher2, 1)
    assert again.cycles == 5 and _rows(db, "SELECT cycles FROM snapshots") == [(5,)]


def test_restart_uses_the_configured_costs_for_new_orders(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch)
    _cycles(eng, fetcher, 2)
    again, _ = _engine(db, monkeypatch, k=fetcher.k, fee_bps=9.0)
    assert again.broker.fee_bps == 9.0 and again.broker.orders[0].fee_bps == 5.0


def test_a_write_error_does_not_stop_the_cycle(tmp_path, monkeypatch, caplog):
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch)
    _cycles(eng, fetcher, 1)

    def broken(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(eng.state_store, "_insert_signal", broken)
    sig = _cycles(eng, fetcher, 1)[0]
    assert sig["action"] == "HOLD" and eng.last_error is None and eng.cycles == 2
    st = eng.status()["state_db"]
    assert "disk I/O error" in st["last_error"] and st["failed_writes"] == 1 and st["writes"] == 1
    assert any("archivio" in r.message.lower() and r.levelname == "ERROR" for r in caplog.records)
    # Una transazione per ciclo: niente di quel ciclo è rimasto a metà.
    assert _rows(db, "SELECT cycles FROM snapshots") == [(1,)]
    assert len(_rows(db, "SELECT * FROM equity_snapshots")) == 1
    monkeypatch.undo()
    monkeypatch.setattr(eng.strategy, "latest_signal",
                        lambda data: {"timestamp": "t", "close": 1.0, "signal": 1, "action": "HOLD"})
    _cycles(eng, fetcher, 1)
    st = eng.status()["state_db"]
    assert st["writes"] == 2 and st["failed_writes"] == 1 and st["last_error"] is None
    assert _rows(db, "SELECT cycles FROM snapshots") == [(3,)]


def _suspended(eng, fetcher, db_bytes, db):
    st = eng.status()["state_db"]
    assert st["suspended"] and "archivio" in st["suspended"]
    sig = eng.run_cycle()
    fetcher.k += 1
    assert sig["order"] is None and sig["action"] == "HOLD"
    assert st["suspended"] in sig["orders_blocked"]
    assert st["suspended"] in eng.status()["data"]["orders_blocked"]
    assert eng.broker.orders == []
    assert db.read_bytes() == db_bytes                    # il file non si tocca


@pytest.mark.parametrize("damage", ["garbage", "tampered", "version", "json"])
def test_unreadable_archive_suspends_orders_and_is_never_replaced(tmp_path, monkeypatch, damage):
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch)
    _cycles(eng, fetcher, 2)
    eng.state_store.close()
    if damage == "garbage":
        db.write_bytes(b"questo non e' un database sqlite" * 50)
    else:
        con = sqlite3.connect(db)
        with con:
            if damage == "tampered":
                state = json.loads(con.execute("SELECT broker_state FROM snapshots").fetchone()[0])
                state["cash"] += 1_000                    # cassa che non torna con gli ordini
                con.execute("UPDATE snapshots SET broker_state = ?", (json.dumps(state),))
            elif damage == "version":
                con.execute("UPDATE meta SET value = '99' WHERE key = 'version'")
            else:
                con.execute("UPDATE snapshots SET last_signal = '{rotto'")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
    for extra in ("-wal", "-shm"):
        (tmp_path / f"bot.db{extra}").unlink(missing_ok=True)
    data = db.read_bytes()
    again, fetcher2 = _engine(db, monkeypatch, k=fetcher.k)
    _suspended(again, fetcher2, data, db)


def test_missing_directory_suspends_orders(tmp_path, monkeypatch):
    eng, fetcher = _engine(tmp_path / "manca" / "bot.db", monkeypatch)
    st = eng.status()["state_db"]
    assert st["suspended"] and "archivio" in st["suspended"]
    sig = eng.run_cycle()
    assert sig["order"] is None and st["suspended"] in sig["orders_blocked"]
    assert not (tmp_path / "manca").exists()


def test_only_the_paper_broker_and_only_when_the_engine_builds_it(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    # Broker passato da fuori (tools/bot_once.py, test): il suo stato è altrove, l'archivio non si apre.
    eng = TradingEngine(_cfg(db), fetcher=_Reveal(FULL, 60), broker=PaperBroker())
    assert eng.state_store is None and eng.status()["state_db"] is None and not db.exists()
    # Broker che non è il paper: l'archivio non si accende e lo stato lo dice.
    monkeypatch.setattr("core.engine.create_broker", lambda cfg: type("Fake", (), {
        "name": "alpaca", "get_position": lambda self, s: 0.0,
        "get_account": lambda self: {"cash": 0.0}})())
    other = TradingEngine(_cfg(db, broker="alpaca"), fetcher=_Reveal(FULL, 60))
    st = other.status()["state_db"]
    assert other.state_store is None and st["enabled"] is False and "paper" in st["reason"]
    assert not db.exists()


def test_signals_table_keeps_the_risk_note(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch, signals=[1, 1, 1], risk_stop_loss_pct=0.0001)
    fetcher.full = FULL.copy()
    _cycles(eng, fetcher, 3)
    notes = [n for (n,) in _rows(db, "SELECT risk_note FROM signals ORDER BY id")]
    assert len(notes) == 3 and all(n is None or isinstance(n, str) for n in notes)
    assert _rows(db, "SELECT risk_state FROM snapshots")[0][0] is not None
