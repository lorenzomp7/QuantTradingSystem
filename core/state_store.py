"""
core/state_store.py
===================
Archivio facoltativo del bot (voce 14 del Piano): un file SQLite (`sqlite3` della libreria
standard) con conto, ordini, equity e segnali, così un riavvio del processo non azzera il paper
broker. Si accende con `STATE_DB_PATH` (vuota = spento: stato solo in memoria, come sempre).

Tabelle (versione 1, in `meta`):

* `meta(key, value)`: `version` = 1.
* `snapshots`: una riga sola, riscritta a ogni ciclo: `broker_state` (JSON di
  `PaperBroker.to_state()`), `signal_history`, `last_signal`, `risk_state` (protezioni, o NULL),
  `last_rejection`, `cycles`, `saved_at`.
* `orders`: un ordine per riga (eseguiti e rifiutati del ciclo), chiave l'id dell'ordine.
* `equity_snapshots`: una riga per ciclo su dati veri (come `equity.csv` del bot senza VM).
* `signals`: una riga per ciclo con il segnale completo in JSON.

Regole:

* **Una transazione per ciclo** (`record_cycle`): o tutto il ciclo è scritto, o niente.
  Giornale WAL: chi legge (per esempio una copia di sicurezza) non blocca chi scrive.
* **Un errore di scrittura non ferma il bot**: `record_cycle` solleva, il motore lo registra nei
  log e in `/api/status["state_db"]` (`last_error`, `failed_writes`) e il ciclo resta valido.
* **Un archivio illeggibile non si sostituisce mai con un conto nuovo**: `load` solleva
  `StateStoreError` e il motore sospende gli ordini con quel motivo, senza scrivere sul file.

Il modulo non importa `config` né il motore; `sqlite3` si importa qui, e il motore importa questo
modulo solo quando l'archivio è acceso.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = 1

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS snapshots (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        saved_at TEXT NOT NULL,
        broker_state TEXT NOT NULL,
        signal_history TEXT NOT NULL,
        last_signal TEXT,
        risk_state TEXT,
        last_rejection TEXT,
        cycles INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS orders (
        id TEXT PRIMARY KEY,
        timestamp TEXT, symbol TEXT, side TEXT, quantity REAL, price REAL, status TEXT,
        reason TEXT, reference_price REAL, fee_bps REAL, raw TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS equity_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT, price REAL, cash REAL, equity REAL, position REAL, action TEXT,
        data_source TEXT, orders_blocked TEXT)""",
    """CREATE TABLE IF NOT EXISTS signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        evaluated_at TEXT, bar TEXT, signal INTEGER, action TEXT, orders_blocked TEXT,
        risk_note TEXT, payload TEXT NOT NULL)""",
)


class StateStoreError(RuntimeError):
    """Archivio non apribile o illeggibile: gli ordini restano sospesi, il file non si tocca."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dumps(value: Any) -> str:
    # Come status.json del bot senza VM: default=str per i tipi non JSON, NaN ammesso (lo rilegge json).
    return json.dumps(value, default=str, ensure_ascii=False)


def _loads(name: str, raw: Any, kind: type | tuple | None = None) -> Any:
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise StateStoreError(f"archivio illeggibile: {name} non è un JSON valido ({exc})") from exc
    if kind is not None and value is not None and not isinstance(value, kind):
        raise StateStoreError(f"archivio illeggibile: {name} di tipo {type(value).__name__}")
    return value


class StateStore:
    """
    Un file SQLite per il bot. `open` crea le tabelle se il file è nuovo; `load` restituisce
    l'ultima istantanea (None se l'archivio è vuoto); `record_cycle` scrive un ciclo in una
    transazione. Lo stato delle scritture (`status`) si legge senza toccare il file.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self._con: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self.loaded = False
        self.loaded_cycles: int | None = None
        self.writes = 0
        self.failed_writes = 0
        self.last_write_at: str | None = None
        self.last_error: str | None = None
        self.suspended: str | None = None

    # ------------------------------------------------------------ Apertura
    def open(self) -> None:
        """Apre (o crea) il file e controlla la versione. `StateStoreError` se non si può."""
        try:
            # Il ciclo gira in un thread di asyncio.to_thread, non sempre lo stesso: il lock basta.
            con = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        except sqlite3.Error as exc:
            raise StateStoreError(f"archivio non apribile ({self.path}): {exc}") from exc
        try:
            # Prima si guarda che cosa c'è (un file non SQLite solleva già qui), poi si passa a WAL:
            # un file SQLite che non è del bot non deve cambiare nemmeno nell'intestazione.
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if "meta" in tables:
                row = con.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
                if row is None or row[0] != str(SCHEMA_VERSION):
                    raise StateStoreError(f"archivio di una versione non supportata: {row[0] if row else None!r} "
                                          f"(attesa {SCHEMA_VERSION})")
            elif tables:
                raise StateStoreError(f"il file non è un archivio del bot (tabelle {sorted(tables)})")
            mode = con.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise StateStoreError(f"archivio senza giornale WAL (modo {mode!r}): {self.path}")
            con.execute("PRAGMA synchronous=NORMAL")
            if not tables:
                con.execute("BEGIN")
                for sql in _SCHEMA:
                    con.execute(sql)
                con.execute("INSERT INTO meta (key, value) VALUES ('version', ?)", (str(SCHEMA_VERSION),))
                con.execute("COMMIT")
        except StateStoreError:
            con.close()
            raise
        except sqlite3.Error as exc:
            con.close()
            raise StateStoreError(f"archivio illeggibile ({self.path}): {exc}") from exc
        self._con = con

    def close(self) -> None:
        with self._lock:
            if self._con is not None:
                self._con.close()
                self._con = None

    # ------------------------------------------------------------ Lettura
    def load(self) -> dict | None:
        """
        Ultima istantanea: {broker_state, signal_history, last_signal, risk_state, last_rejection,
        cycles, saved_at}, o None se l'archivio è vuoto. `StateStoreError` se è illeggibile.
        Il conto si verifica con `PaperBroker.from_state` (lo fa chi chiama).
        """
        if self._con is None:
            raise StateStoreError("archivio non aperto")
        try:
            row = self._con.execute(
                "SELECT broker_state, signal_history, last_signal, risk_state, last_rejection, cycles, saved_at "
                "FROM snapshots WHERE id = 1").fetchone()
        except sqlite3.Error as exc:
            raise StateStoreError(f"archivio illeggibile ({self.path}): {exc}") from exc
        if row is None:
            return None
        broker_state, history, last_signal, risk_state, rejection, cycles, saved_at = row
        if isinstance(cycles, bool) or not isinstance(cycles, int) or cycles < 0:
            raise StateStoreError(f"archivio illeggibile: cycles={cycles!r}")
        snap = {
            "broker_state": _loads("broker_state", broker_state, dict),
            "signal_history": _loads("signal_history", history, list),
            "last_signal": _loads("last_signal", last_signal, dict),
            "risk_state": _loads("risk_state", risk_state, dict),
            "last_rejection": _loads("last_rejection", rejection, list),
            "cycles": cycles,
            "saved_at": saved_at,
        }
        if snap["broker_state"] is None or snap["signal_history"] is None:
            raise StateStoreError("archivio illeggibile: istantanea senza conto o senza storico dei segnali")
        if not all(isinstance(s, dict) for s in snap["signal_history"]):
            raise StateStoreError("archivio illeggibile: signal_history con elementi che non sono oggetti")
        return snap

    # ------------------------------------------------------------ Scrittura
    def record_cycle(self, *, broker_state: dict, signal: dict, signal_history: list, risk_state: dict | None,
                     last_rejection: tuple | None, cycles: int, symbol: str, account: dict | None,
                     equity_row: bool) -> None:
        """
        Scrive un ciclo in una transazione: istantanea, ordine del ciclo, equity (se `equity_row`:
        solo su dati veri) e segnale. Solleva l'errore di SQLite (o di JSON) dopo il ROLLBACK;
        chi chiama lo registra (`failed`) senza fermare il ciclo.
        """
        if self._con is None:
            raise StateStoreError("archivio non aperto")
        with self._lock:
            con = self._con
            con.execute("BEGIN IMMEDIATE")
            try:
                self._write_snapshot(con, broker_state, signal_history, signal, risk_state, last_rejection, cycles)
                order = signal.get("order")
                if isinstance(order, dict) and order.get("id"):
                    self._insert_order(con, order)
                if equity_row and account is not None:
                    self._insert_equity(con, signal, account, symbol)
                self._insert_signal(con, signal)
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
        self.writes += 1
        self.last_write_at = _now()
        self.last_error = None

    def failed(self, exc: BaseException) -> None:
        """Registra una scrittura non riuscita (si vede in `status`)."""
        self.failed_writes += 1
        self.last_error = f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _write_snapshot(con, broker_state, history, last_signal, risk_state, rejection, cycles) -> None:
        con.execute(
            "INSERT INTO snapshots (id, saved_at, broker_state, signal_history, last_signal, risk_state, "
            "last_rejection, cycles) VALUES (1, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET saved_at = excluded.saved_at, broker_state = excluded.broker_state, "
            "signal_history = excluded.signal_history, last_signal = excluded.last_signal, "
            "risk_state = excluded.risk_state, last_rejection = excluded.last_rejection, cycles = excluded.cycles",
            (_now(), _dumps(broker_state), _dumps(list(history)), _dumps(last_signal),
             None if risk_state is None else _dumps(risk_state),
             None if rejection is None else _dumps(list(rejection)), int(cycles)))

    @staticmethod
    def _insert_order(con, order: dict) -> None:
        con.execute(
            "INSERT OR IGNORE INTO orders (id, timestamp, symbol, side, quantity, price, status, reason, "
            "reference_price, fee_bps, raw) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (order.get("id"), order.get("timestamp"), order.get("symbol"), order.get("side"), order.get("quantity"),
             order.get("price"), order.get("status"), order.get("reason"), order.get("reference_price"),
             order.get("fee_bps"), _dumps(order)))

    @staticmethod
    def _insert_equity(con, signal: dict, account: dict, symbol: str) -> None:
        position = (account.get("positions") or {}).get(symbol, 0)
        con.execute(
            "INSERT INTO equity_snapshots (timestamp, price, cash, equity, position, action, data_source, "
            "orders_blocked) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (signal.get("evaluated_at"), signal.get("close"), account.get("cash"), account.get("equity"), position,
             signal.get("action"), signal.get("data_source"), signal.get("orders_blocked")))

    @staticmethod
    def _insert_signal(con, signal: dict) -> None:
        value = signal.get("signal")
        con.execute(
            "INSERT INTO signals (evaluated_at, bar, signal, action, orders_blocked, risk_note, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (signal.get("evaluated_at"), signal.get("timestamp"),
             value if isinstance(value, int) and not isinstance(value, bool) else None,
             signal.get("action"), signal.get("orders_blocked"), signal.get("risk_note"), _dumps(signal)))

    # ------------------------------------------------------------ Stato
    def status(self) -> dict:
        """Per `/api/status["state_db"]`: dove, cosa è stato caricato, scritture riuscite e non."""
        return {"enabled": True, "path": self.path, "loaded": self.loaded, "loaded_cycles": self.loaded_cycles,
                "writes": self.writes, "failed_writes": self.failed_writes, "last_write_at": self.last_write_at,
                "last_error": self.last_error, "suspended": self.suspended}

