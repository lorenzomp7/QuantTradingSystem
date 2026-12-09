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
    # /api/status è pubblico: solo il nome del file, non il percorso.
    assert st["path"] == "bot.db" and st["writes"] == 5 and st["last_error"] is None
    assert st["suspended"] is None and st["loaded"] is False


def test_restart_reloads_the_reconciled_account(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch, risk_stop_loss_pct=50.0)
    _cycles(eng, fetcher, 4)
    before = eng.broker.to_state()
    eng.state_store.close()                       # un solo proprietario per volta (lock)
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
    eng.state_store.close()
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
    assert str(db.parent) not in st["suspended"]          # niente percorsi nei testi pubblici
    account = eng.status()["account"]
    assert "cash" not in account and "archivio" in account["detail"]   # non un conto nuovo da 10 000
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
    assert st["suspended"] and "archivio" in st["suspended"] and str(tmp_path) not in st["suspended"]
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



# ------------------------------------------------- Correzioni dopo QA e revisione
class _FailingCommit:
    """Connessione finta: COMMIT fallisce come con il disco pieno (SQLite annulla da sé la transazione)."""

    def __init__(self, con):
        self.con = con

    @property
    def in_transaction(self):
        return self.con.in_transaction

    def execute(self, sql, *args):
        if sql == "COMMIT":
            self.con.execute("ROLLBACK")
            raise sqlite3.OperationalError("database or disk is full")
        return self.con.execute(sql, *args)

    def close(self):
        self.con.close()


def test_a_failed_commit_reports_the_real_error(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch)
    _cycles(eng, fetcher, 1)
    store = eng.state_store
    store._con = _FailingCommit(store._con)
    _cycles(eng, fetcher, 1)
    st = eng.status()["state_db"]
    assert st["failed_writes"] == 1 and "disk is full" in st["last_error"], st
    store._con = store._con.con
    _cycles(eng, fetcher, 1)
    assert eng.status()["state_db"]["last_error"] is None


def test_orders_of_a_failed_write_are_archived_with_the_next_one(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch, signals=[1, 1, 0, 0, 1])

    def broken(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as m:
        m.setattr(eng.state_store, "_insert_signal", broken)
        assert _cycles(eng, fetcher, 1)[0]["action"] == "BUY"         # il BUY non arriva nel file
    assert _rows(db, "SELECT COUNT(*) FROM orders") == [(0,)]
    _cycles(eng, fetcher, 2)                                          # HOLD, poi SELL: scritture riuscite
    ids = [i for (i,) in _rows(db, "SELECT id FROM orders ORDER BY rowid")]
    assert ids == [o.id for o in eng.broker.orders] and len(ids) == 2


def test_archive_deleted_while_running_suspends_the_orders(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch, signals=[1, 1, 0, 0, 1, 1])
    _cycles(eng, fetcher, 2)
    for f in tmp_path.glob("bot.db*"):
        f.unlink()
    sig = _cycles(eng, fetcher, 1)[0]                     # il SELL parte; la scrittura no
    st = eng.status()["state_db"]
    assert st["failed_writes"] == 1 and st["writes"] == 2 and "archivio" in st["suspended"]
    assert "manca" in st["last_error"] or "cambiato" in st["last_error"]
    assert not db.exists()
    sig = _cycles(eng, fetcher, 2)[-1]
    assert sig["order"] is None and st["suspended"] in sig["orders_blocked"]
    assert eng.status()["data"]["orders_blocked"]


def test_archive_replaced_while_running_suspends_the_orders(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch)
    _cycles(eng, fetcher, 2)
    other = tmp_path / "altro.db"
    sqlite3.connect(other).close()
    other.replace(db)                                     # stesso nome, file diverso
    _cycles(eng, fetcher, 1)
    st = eng.status()["state_db"]
    assert st["suspended"] and st["failed_writes"] == 1


def test_empty_file_or_snapshot_missing_with_history_suspends(tmp_path, monkeypatch):
    empty = tmp_path / "vuoto.db"
    empty.write_bytes(b"")
    eng, fetcher = _engine(empty, monkeypatch)
    st = eng.status()["state_db"]
    assert st["suspended"] and "vuoto" in st["suspended"] and empty.read_bytes() == b""
    assert eng.run_cycle()["order"] is None
    eng.state_store.close()
    # Istantanea cancellata ma ordini ed equity presenti: non è un archivio nuovo.
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch)
    _cycles(eng, fetcher, 3)
    eng.state_store.close()
    con = sqlite3.connect(db)
    with con:
        con.execute("DELETE FROM snapshots")
    con.close()
    again, _ = _engine(db, monkeypatch, k=fetcher.k)
    st = again.status()["state_db"]
    assert st["suspended"] and "istantanea" in st["suspended"]
    again.state_store.close()


def test_archive_created_by_the_bot_and_never_written_is_a_fresh_start(tmp_path, monkeypatch):
    from core.state_store import StateStore

    db = tmp_path / "bot.db"
    store = StateStore(str(db))
    store.open()                                           # tabelle create, nessun ciclo scritto
    store.close()
    eng, fetcher = _engine(db, monkeypatch)
    st = eng.status()["state_db"]
    assert st["suspended"] is None and st["loaded"] is False
    assert _cycles(eng, fetcher, 1)[0]["action"] == "BUY"


def test_a_second_process_on_the_same_archive_suspends_its_orders(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    first, f1 = _engine(db, monkeypatch)
    _cycles(first, f1, 2)
    second, f2 = _engine(db, monkeypatch, k=f1.k)
    st = second.status()["state_db"]
    assert st["suspended"] and "altro processo" in st["suspended"]
    sig = second.run_cycle()
    assert sig["order"] is None and st["suspended"] in sig["orders_blocked"]
    _cycles(first, f1, 1)
    assert first.status()["state_db"]["writes"] == 3 and _rows(db, "SELECT cycles FROM snapshots") == [(3,)]
    first.state_store.close()
    third, _ = _engine(db, monkeypatch, k=f1.k)
    assert third.status()["state_db"]["suspended"] is None and third.cycles == 3


def test_a_second_process_really_in_another_process(tmp_path):
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    from core.state_store import StateStore

    db = tmp_path / "bot.db"
    store = StateStore(str(db))
    store.open()
    code = textwrap.dedent(f"""
        import sys; sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})
        from core.state_store import StateStore, StateStoreError
        s = StateStore({str(db)!r})
        try:
            s.open(); print("aperto")
        except StateStoreError as exc:
            print("rifiutato:", exc)
    """)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.startswith("rifiutato:") and "altro processo" in out
    store.close()
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.startswith("aperto")


def test_archive_growth_is_bounded(tmp_path, monkeypatch):
    # Una riga in `signals` solo quando cambiano chiave, azione, ordini sospesi o nota; il conto si
    # riscrive solo se è cambiato; equity_snapshots si pulisce oltre un anno.
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch, signals=[1, 1, 1, 1, 1, 1])
    eng.run_cycle()                                        # BUY
    for _ in range(4):
        eng.run_cycle()                                    # stessa candela, segnale riusato
    assert eng.status()["state_db"]["writes"] == 5
    assert _rows(db, "SELECT action FROM signals") == [("BUY",), ("HOLD",)]
    assert _rows(db, "SELECT cycles FROM snapshots") == [(5,)]
    store = eng.state_store
    assert store.broker_writes == 1                        # dopo il BUY il conto non è cambiato
    con = sqlite3.connect(db)
    with con:
        con.executemany("INSERT INTO equity_snapshots (timestamp, equity) VALUES (?, ?)",
                        [("2020-01-01T00:00:00+00:00", 1.0), ("2020-06-01T00:00:00+00:00", 2.0)])
    con.close()
    assert store.prune_equity(now="2026-12-01T00:00:00+00:00") == 2
    assert _rows(db, "SELECT COUNT(*) FROM equity_snapshots WHERE timestamp < '2025'") == [(0,)]


def test_unreadable_risk_state_in_the_archive_is_visible(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch, risk_stop_loss_pct=5.0)
    _cycles(eng, fetcher, 2)
    eng.state_store.close()
    con = sqlite3.connect(db)
    with con:
        con.execute("""UPDATE snapshots SET risk_state = '{"version": 9}'""")
    con.close()
    again, _ = _engine(db, monkeypatch, k=fetcher.k, risk_stop_loss_pct=5.0)
    assert again.status()["state_db"]["suspended"] is None
    assert "risk_state" in again.status()["risk"]["last_note"]


# ------------------------------------------------- Rifiniture dopo la verifica di chiusura
def test_second_engine_in_the_same_process_says_the_archive_is_in_use(tmp_path, monkeypatch):
    db = tmp_path / "bot.db"
    first, _ = _engine(db, monkeypatch)
    second, _ = _engine(db, monkeypatch)
    st = second.status()["state_db"]
    assert "già in uso" in st["suspended"] and "non supporta" not in st["suspended"]
    first.state_store.close()


def test_filesystem_without_locks_has_its_own_message(tmp_path, monkeypatch):
    import errno

    fcntl = pytest.importorskip("fcntl")

    def no_locks(fd, op):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "flock", no_locks)
    eng, _ = _engine(tmp_path / "bot.db", monkeypatch)
    st = eng.status()["state_db"]
    assert "il filesystem non supporta il lock" in st["suspended"] and "già in uso" not in st["suspended"]
    assert eng.run_cycle()["order"] is None


def test_lock_left_without_its_archive_is_reported_but_not_blocking(tmp_path, monkeypatch, caplog):
    import logging

    db = tmp_path / "bot.db"
    eng, fetcher = _engine(db, monkeypatch)
    _cycles(eng, fetcher, 2)
    eng.state_store.close()
    for extra in ("", "-wal", "-shm"):
        (tmp_path / f"bot.db{extra}").unlink(missing_ok=True)
    assert (tmp_path / "bot.db.lock").exists()
    with caplog.at_level(logging.WARNING):
        again, f2 = _engine(db, monkeypatch, k=fetcher.k)
    st = again.status()["state_db"]
    assert st["warning"] == "archivio mancante ma lock presente: possibile perdita dell'archivio"
    assert st["suspended"] is None and st["loaded"] is False
    assert any("possibile perdita" in r.getMessage() and r.levelname == "WARNING" for r in caplog.records)
    assert _cycles(again, f2, 1)[0]["orders_blocked"] is None
    again.state_store.close()
    # Primo avvio vero (nessun lock): nessun avviso.
    fresh, _ = _engine(tmp_path / "nuovo.db", monkeypatch)
    assert fresh.status()["state_db"]["warning"] is None


# ------------------------------------- Percorsi relativi nei messaggi (revisione dell'integrazione)
# public() toglie dal messaggio solo il percorso dell'archivio (com'è scritto, assoluto o la sua cartella
# con il separatore), mai la cartella da sola: con STATE_DB_PATH=./bot.db (l'esempio di .env.example)
# sparivano tutti i punti, con data/bot.db «database» diventava «base».
@pytest.mark.parametrize("rel", ["./bot.db", "data/bot.db"])
def test_relative_path_second_engine_message_is_intact(tmp_path, monkeypatch, rel):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    first, _ = _engine(rel, monkeypatch)
    second, _ = _engine(rel, monkeypatch)
    st = second.status()["state_db"]
    assert "archivio bot.db già in uso da un altro processo" in st["suspended"], st["suspended"]
    assert "botdb" not in st["suspended"]
    first.state_store.close()


@pytest.mark.parametrize("rel", ["./bot.db", "data/bot.db"])
def test_relative_path_empty_file_message_is_intact(tmp_path, monkeypatch, rel):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / rel).write_bytes(b"")
    eng, _ = _engine(rel, monkeypatch)
    st = eng.status()["state_db"]
    assert "il file bot.db esiste ma è vuoto (0 byte)" in st["suspended"], st["suspended"]


@pytest.mark.parametrize("rel", ["./bot.db", "data/bot.db"])
def test_relative_path_keeps_the_word_database(tmp_path, monkeypatch, rel):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / rel).write_bytes(b"questo non e' un database sqlite" * 50)
    eng, _ = _engine(rel, monkeypatch)
    st = eng.status()["state_db"]
    assert "file is not a database" in st["suspended"], st["suspended"]


def test_public_replaces_only_the_whole_path(tmp_path, monkeypatch):
    import os

    from core.state_store import StateStore

    monkeypatch.chdir(tmp_path)
    store = StateStore("data/bot.db")
    full = os.path.abspath("data/bot.db")
    assert store.public(f"unable to open {full}: database disk image is malformed") == \
        "unable to open bot.db: database disk image is malformed"
    assert store.public("errore in data/bot.db-journal e in data/altro") == "errore in bot.db-journal e in altro"
    assert store.public("metadata del database") == "metadata del database"
    assert StateStore("./bot.db").public("v1.2 di ./bot.db: database.") == "v1.2 di bot.db: database."
    assert StateStore("bot.db").public("x.y bot.db") == "x.y bot.db"


@pytest.mark.parametrize("path", ["data/bot.db", "data\\bot.db"])
def test_public_on_windows_removes_the_folder_with_either_separator(monkeypatch, path):
    # Su Windows os.sep è «\\» e os.altsep «/»: la cartella sparisce con tutti e due i separatori.
    import ntpath
    from types import SimpleNamespace

    import core.state_store as state_store

    monkeypatch.setattr(state_store, "os", SimpleNamespace(path=ntpath, sep="\\", altsep="/"))
    store = state_store.StateStore(path)
    assert store.name == "bot.db"
    assert store.public("errore in data/altro e in data\\altro") == "errore in altro e in altro"
    assert store.public(f"unable to open {path}: database disk image is malformed") == \
        "unable to open bot.db: database disk image is malformed"
    assert store.public("metadata del database") == "metadata del database"
