"""
core/state_store.py
===================
Archivio facoltativo del bot (voce 14 del Piano): un file SQLite (`sqlite3` della libreria
standard) con conto, ordini, equity e segnali, così un riavvio del processo non azzera il paper
broker. Si accende con `STATE_DB_PATH` (vuota = spento: stato solo in memoria, come sempre).

Tabelle (versione 1, in `meta`):

* `meta(key, value)`: `version` = 1.
* `snapshots`: una riga sola: `broker_state` (JSON di `PaperBroker.to_state()`, riscritto solo
  quando cambia), `signal_history`, `last_signal`, `risk_state` (protezioni, o NULL),
  `last_rejection`, `cycles`, `saved_at`.
* `orders`: un ordine per riga (eseguiti e rifiutati), chiave l'id dell'ordine. A ogni scrittura
  si aggiungono tutti gli ordini dello stato del conto non ancora archiviati: un ciclo la cui
  scrittura non è riuscita non perde i suoi ordini.
* `equity_snapshots`: una riga per ciclo su dati veri (come `equity.csv` del bot senza VM); le
  righe più vecchie di `EQUITY_KEEP_DAYS` giorni si cancellano (una volta ogni `PRUNE_EVERY` scritture).
  `order_reason` (giro 5) è il motivo di un ordine eseguito che non viene dal segnale (`risk_stop_loss`):
  in un archivio di prima la colonna si aggiunge all'apertura (vuota nelle righe vecchie). Si legge con
  `equity_rows` (GET /api/bot/equity).
* `signals`: una riga solo quando cambiano chiave del segnale, azione, ordini sospesi o nota
  delle protezioni (sulla VM, un ciclo al minuto, è circa una riga per candela).

Regole:

* **Una transazione per ciclo** (`record_cycle`): o tutto il ciclo è scritto, o niente. Giornale
  WAL con `synchronous=NORMAL`: chi legge non blocca chi scrive; dopo un'interruzione di corrente
  si possono perdere gli ultimi cicli, mai avere un file corrotto. Il WAL non funziona su
  filesystem di rete (NFS, SMB): il file va su un disco locale. Copia di sicurezza con `.backup`
  di `sqlite3`, non copiando il file mentre il bot scrive.
* **Un solo proprietario**: un lock esclusivo (`flock`, o `msvcrt` su Windows) su `<file>.lock`
  per tutta la vita del processo. Un secondo processo sullo stesso archivio non lo apre: ordini
  sospesi con il motivo.
* **Il file è quello aperto**: prima di ogni scrittura si confrontano dispositivo e inode del
  percorso con quelli dell'apertura. Se il file manca o è stato sostituito, la scrittura non si fa
  (andrebbe su un file scollegato e il riavvio ripartirebbe da un conto nuovo): errore in stato e
  ordini sospesi.
* **Un errore di scrittura non ferma il bot**: `record_cycle` solleva l'errore vero (il ROLLBACK
  si fa solo se la transazione è ancora aperta), il motore lo registra nei log e in
  `/api/status["state_db"]` (`last_error`, `failed_writes`) e il ciclo resta valido.
* **Un archivio illeggibile non si sostituisce mai con un conto nuovo**: `open`/`load` sollevano
  `StateStoreError` e il motore sospende gli ordini con quel motivo, senza scrivere sul file. Vale
  anche per un file vuoto (0 byte) che esisteva già e per un archivio senza istantanea ma con
  ordini, equity o segnali: è nuovo solo il file creato da `open` o un archivio con tutte le
  tabelle vuote (creato dal bot, che si è fermato prima del primo ciclo).

I testi pubblici (`status`, motivi di sospensione) dicono solo il nome del file, non il percorso.
Il modulo non importa `config` né il motore; il motore lo importa solo con l'archivio acceso.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
LOST_ARCHIVE_WARNING = "archivio mancante ma lock presente: possibile perdita dell'archivio"
EQUITY_KEEP_DAYS = 365          # righe di equity_snapshots tenute (sulla VM ~525 000 righe l'anno)
PRUNE_EVERY = 1_000             # pulizia di equity_snapshots ogni tante scritture (e alla prima)
_monotonic = time.monotonic     # orologio dei tempi di lettura dei mesi (i test lo sostituiscono)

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
        cycles INTEGER NOT NULL,
        kill_switch INTEGER NOT NULL DEFAULT 0,
        uncertain_symbols TEXT,
        approvals TEXT)""",
    """CREATE TABLE IF NOT EXISTS orders (
        id TEXT PRIMARY KEY,
        timestamp TEXT, symbol TEXT, side TEXT, quantity REAL, price REAL, status TEXT,
        reason TEXT, reference_price REAL, fee_bps REAL, raw TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS equity_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT, price REAL, cash REAL, equity REAL, position REAL, action TEXT,
        data_source TEXT, orders_blocked TEXT, order_reason TEXT)""",
    "CREATE INDEX IF NOT EXISTS equity_snapshots_timestamp ON equity_snapshots (timestamp)",
    """CREATE TABLE IF NOT EXISTS signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        evaluated_at TEXT, bar TEXT, signal INTEGER, action TEXT, orders_blocked TEXT,
        risk_note TEXT, payload TEXT NOT NULL)""",
)
_HISTORY_TABLES = ("orders", "equity_snapshots", "signals")
EQUITY_COLUMNS = ("timestamp", "price", "cash", "equity", "position", "action", "data_source", "orders_blocked",
                  "order_reason")


# Mesi del bot (voce 60, I27; regola in core/bot_months.py): righe valide come `STAMP_RE` e i numeri di
# `month_digests`. Timestamp testo `AAAA-MM-GGTHH:MM:SS` con mese 01-12, poi una coda che, tolto `Z` o `+00:00`
# finale, è vuota o una frazione `.` + 1-9 cifre; equity numero finito >= 0, prezzo numero finito > 0 (NaN in
# SQLite è NULL, 9e999 è +Inf). Per ogni mese prima e ultima riga valida (per id) in una sola riga di risultato.
_MONTHS_SQL = """
WITH stamped AS (
    SELECT id, timestamp, data_source,
           CASE WHEN substr(timestamp, 20) GLOB '*Z' THEN substr(timestamp, 20, length(timestamp) - 20)
                WHEN substr(timestamp, 20) GLOB '*+00:00' THEN substr(timestamp, 20, length(timestamp) - 25)
                ELSE substr(timestamp, 20) END AS frac
    FROM equity_snapshots
    WHERE typeof(timestamp) = 'text'
      AND timestamp GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]*'
      AND substr(timestamp, 6, 2) BETWEEN '01' AND '12'
      AND typeof(equity) IN ('integer', 'real') AND equity >= 0 AND equity < 9e999
      AND typeof(price) IN ('integer', 'real') AND price > 0 AND price < 9e999
),
months AS (
    SELECT substr(timestamp, 1, 7) AS m, MIN(id) AS lo, MAX(id) AS hi, COUNT(*) AS n,
           SUM(CASE WHEN data_source = 'mock' THEN 1 ELSE 0 END) AS mock
    FROM stamped
    WHERE frac = '' OR (length(frac) BETWEEN 2 AND 10 AND substr(frac, 1, 1) = '.'
                        AND NOT substr(frac, 2) GLOB '*[^0-9]*')
    GROUP BY m
)
SELECT months.m, months.n, months.mock, a.timestamp, a.equity, a.price, b.timestamp, b.equity, b.price
FROM months JOIN equity_snapshots AS a ON a.id = months.lo JOIN equity_snapshots AS b ON b.id = months.hi
ORDER BY months.m"""


class StateStoreError(RuntimeError):
    """Archivio non apribile, illeggibile o non più quello aperto: ordini sospesi, file intatto."""


def _read_only(exc: BaseException) -> bool:
    """Errore di SQLite per un file (o un disco) in sola lettura."""
    name = str(getattr(exc, "sqlite_errorname", "") or "")
    return name.startswith("SQLITE_READONLY") or "readonly database" in str(exc).lower()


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
        raise StateStoreError(f"{name} non è un JSON valido ({exc})") from exc
    if kind is not None and value is not None and not isinstance(value, kind):
        raise StateStoreError(f"{name} di tipo {type(value).__name__}")
    return value


def _lenient_loads(raw: Any) -> Any:
    """JSON di un campo non essenziale (ordini in attesa, voce 104): illeggibile = assente, mai un archivio sospeso."""
    try:
        return json.loads(raw) if raw is not None else None
    except (TypeError, ValueError):
        logger.warning("approvals dell'archivio illeggibile: scartato")
        return None


# Errori del lock che vogliono dire «occupato» (gli altri: il filesystem non lo supporta, ENOLCK...).
_BUSY = {errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK)}


def _lock_file(fh) -> str | None:
    """
    Lock esclusivo non bloccante su `fh`: None se preso, "busy" se lo tiene già qualcun altro,
    altrimenti il testo dell'errore (filesystem senza lock: ENOLCK, ENOTSUP, ...).
    """
    try:
        import fcntl
    except ImportError:                                   # Windows
        import msvcrt
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return None
        except OSError as exc:
            return "busy" if exc.errno in _BUSY else f"{exc.strerror or exc} (errno {exc.errno})"
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return None
    except OSError as exc:
        # Su Linux flock dà EWOULDBLOCK (= EAGAIN) anche per un altro descrittore dello stesso processo.
        return "busy" if exc.errno in _BUSY else f"{exc.strerror or exc} (errno {exc.errno})"


def _signal_mark(signal: dict) -> str:
    """Ciò che rende «nuovo» un segnale per la tabella `signals`."""
    return _dumps([signal.get("signal_key"), signal.get("action"), signal.get("orders_blocked"),
                   signal.get("risk_note")])


class StateStore:
    """
    Un file SQLite per il bot. `open` prende il lock, crea le tabelle se il file è nuovo e controlla
    la versione; `load` restituisce l'ultima istantanea (None se l'archivio è nuovo); `record_cycle`
    scrive un ciclo in una transazione. Lo stato (`status`) si legge senza toccare il file.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self.name = os.path.basename(path) or path
        self._con: Any = None
        self._lock = threading.Lock()
        self._lock_fh = None
        self._identity: tuple[int, int] | None = None
        self._created = False
        self._known_orders: set[str] = set()
        self._last_broker_json: str | None = None
        self._last_signal_mark: str | None = None
        self.loaded = False
        self.loaded_cycles: int | None = None
        self.writes = 0
        self.broker_writes = 0
        self.failed_writes = 0
        # (attesa del lock, lettura con il lock tenuto) in secondi dell'ultimo equity_month_digests riuscito
        self.last_months_read: tuple[float, float] | None = None
        self.last_write_at: str | None = None
        self.last_error: str | None = None
        self.suspended: str | None = None
        self.warning: str | None = None          # avviso che non sospende gli ordini

    def public(self, exc: BaseException | str) -> str:
        """
        Testo per /api/status: il percorso dell'archivio (com'è scritto o assoluto) diventa il nome del
        file e la sua cartella seguita dal separatore sparisce. La cartella da sola non si tocca mai: con
        `./bot.db` sparirebbero tutti i punti, con `data/bot.db` «database» diventerebbe «base».
        """
        text = str(exc)
        for whole in sorted({os.path.abspath(self.path), self.path}, key=len, reverse=True):
            text = text.replace(whole, self.name)
        folder = os.path.dirname(self.path)
        if folder not in ("", "."):
            for sep in {os.sep, os.altsep or os.sep}:   # su Windows anche «/»
                text = text.replace(folder + sep, "")
        return text

    # ------------------------------------------------------------ Apertura
    def open(self) -> None:
        """
        Apre (o crea) il file. `StateStoreError` se non si può, se un altro processo lo usa, se è
        vuoto senza essere stato appena creato o se non è un archivio del bot di questa versione.
        """
        existed = os.path.exists(self.path)
        lock_path = self.path + ".lock"
        if not existed and os.path.exists(lock_path):
            # Il lock resta dopo ogni avvio: lock senza archivio = l'archivio c'era ed è sparito
            # (cancellato o spostato). Il file nuovo è legittimo, quindi gli ordini non si fermano,
            # ma va detto: il conto riparte dal capitale iniziale.
            self.warning = LOST_ARCHIVE_WARNING
            logger.warning("Archivio %s: %s (si riparte da un conto nuovo).", self.name, LOST_ARCHIVE_WARNING)
        if existed and os.path.isfile(self.path) and os.path.getsize(self.path) == 0:
            raise StateStoreError(f"il file {self.name} esiste ma è vuoto (0 byte): non è un archivio "
                                  "appena creato dal bot, potrebbe essere un conto perso")
        folder = os.path.dirname(self.path) or "."
        if not os.path.isdir(folder):
            raise StateStoreError(f"la cartella di {self.name} non esiste")
        # Un solo proprietario: lock esclusivo su un file accanto all'archivio (non sul file del
        # database: SQLite usa lock POSIX, che si perderebbero chiudendo un altro descrittore).
        try:
            fh = open(lock_path, "a+b")
        except OSError as exc:
            raise StateStoreError(f"lock di {self.name} non apribile: {self.public(exc)}") from exc
        problem = _lock_file(fh)
        if problem == "busy":
            fh.close()
            raise StateStoreError(f"archivio {self.name} già in uso da un altro processo o da un altro motore "
                                  "di questo processo (lock esclusivo occupato): un solo bot per archivio")
        if problem is not None:
            fh.close()
            raise StateStoreError(f"il filesystem non supporta il lock: {self.public(problem)}; senza lock due "
                                  f"bot potrebbero scrivere su {self.name} (serve un disco locale)")
        try:
            self._open_db(existed)
        except BaseException:
            fh.close()
            raise
        self._lock_fh = fh
        st = os.stat(self.path)
        self._identity = (st.st_dev, st.st_ino)

    def _open_db(self, existed: bool) -> None:
        try:
            # Il ciclo gira in un thread di asyncio.to_thread, non sempre lo stesso: basta il lock.
            con = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        except sqlite3.Error as exc:
            raise StateStoreError(f"archivio {self.name} non apribile: {self.public(exc)}") from exc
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
                raise StateStoreError(f"il file {self.name} non è un archivio del bot (tabelle {sorted(tables)})")
            mode = con.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise StateStoreError(f"archivio {self.name} senza giornale WAL (modo {mode!r})")
            con.execute("PRAGMA synchronous=NORMAL")
            if not tables:
                con.execute("BEGIN")
                for sql in _SCHEMA:
                    con.execute(sql)
                con.execute("INSERT INTO meta (key, value) VALUES ('version', ?)", (str(SCHEMA_VERSION),))
                con.execute("COMMIT")
                self._created = not existed
            else:
                # Archivi di prima delle voci 99 e 102: colonne kill_switch e uncertain_symbols aggiunte
                # (kill_switch 0 e nessun simbolo bloccato nelle righe di prima).
                snap_cols = {r[1] for r in con.execute("PRAGMA table_info(snapshots)")}
                if "snapshots" in tables and "kill_switch" not in snap_cols:
                    con.execute("ALTER TABLE snapshots ADD COLUMN kill_switch INTEGER NOT NULL DEFAULT 0")
                if "snapshots" in tables and "uncertain_symbols" not in snap_cols:
                    con.execute("ALTER TABLE snapshots ADD COLUMN uncertain_symbols TEXT")
                # Archivi di prima della voce 104: colonna approvals (ordini in attesa), vuota nelle righe di prima.
                if "snapshots" in tables and "approvals" not in snap_cols:
                    con.execute("ALTER TABLE snapshots ADD COLUMN approvals TEXT")
            if tables and "equity_snapshots" in tables:
                # Archivio del giro 4: colonna order_reason aggiunta (vuota nelle righe di prima).
                columns = {r[1] for r in con.execute("PRAGMA table_info(equity_snapshots)")}
                if "order_reason" not in columns:
                    con.execute("ALTER TABLE equity_snapshots ADD COLUMN order_reason TEXT")
        except StateStoreError:
            con.close()
            raise
        except sqlite3.Error as exc:
            con.close()
            if _read_only(exc):
                # Per esempio un archivio del giro 4 che va aggiornato (colonna order_reason) su un file o un
                # disco in sola lettura: si legge, ma il bot non potrebbe scriverci.
                raise StateStoreError(f"archivio {self.name} in sola lettura: il bot deve poterci scrivere "
                                      f"({self.public(exc)})") from exc
            raise StateStoreError(f"archivio {self.name} illeggibile: {self.public(exc)}") from exc
        self._con = con

    def close(self) -> None:
        with self._lock:
            if self._con is not None:
                self._con.close()
                self._con = None
            if self._lock_fh is not None:
                self._lock_fh.close()                     # rilascia il lock
                self._lock_fh = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    # ------------------------------------------------------------ Lettura
    def load(self) -> dict | None:
        """
        Ultima istantanea: {broker_state, signal_history, last_signal, risk_state, last_rejection,
        cycles, saved_at}, o None se l'archivio è nuovo. `StateStoreError` se è illeggibile o se
        manca l'istantanea ma ci sono ordini, equity o segnali. Il conto si verifica con
        `PaperBroker.from_state` (lo fa chi chiama).
        """
        if self._con is None:
            raise StateStoreError("archivio non aperto")
        try:
            row = self._con.execute(
                "SELECT broker_state, signal_history, last_signal, risk_state, last_rejection, cycles, saved_at, "
                "kill_switch, uncertain_symbols, approvals FROM snapshots WHERE id = 1").fetchone()
            history = {t: self._con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in _HISTORY_TABLES}
            known = {r[0] for r in self._con.execute("SELECT id FROM orders")}
        except sqlite3.Error as exc:
            raise StateStoreError(f"archivio {self.name} illeggibile: {self.public(exc)}") from exc
        if row is None:
            if any(history.values()):
                raise StateStoreError(f"archivio {self.name} senza istantanea del conto ma con storico "
                                      f"({', '.join(f'{t}: {n}' for t, n in history.items())}): non è un archivio "
                                      "nuovo")
            return None
        broker_state, hist, last_signal, risk_state, rejection, cycles, saved_at, kill_switch, uncertain, approvals = row
        if isinstance(cycles, bool) or not isinstance(cycles, int) or cycles < 0:
            raise StateStoreError(f"archivio illeggibile: cycles={cycles!r}")
        if kill_switch not in (0, 1) or isinstance(kill_switch, bool):
            raise StateStoreError(f"archivio illeggibile: kill_switch={kill_switch!r}")
        try:
            snap = {
                "broker_state": _loads("broker_state", broker_state, dict),
                "signal_history": _loads("signal_history", hist, list),
                "last_signal": _loads("last_signal", last_signal, dict),
                "risk_state": _loads("risk_state", risk_state, dict),
                "last_rejection": _loads("last_rejection", rejection, list),
                "cycles": cycles,
                "saved_at": saved_at,
                "kill_switch": bool(kill_switch),
                "uncertain_symbols": _loads("uncertain_symbols", uncertain, list) or [],
                "approvals": _lenient_loads(approvals),               # voce 104: None se mai scritto o illeggibile
            }
        except StateStoreError as exc:
            raise StateStoreError(f"archivio illeggibile: {exc}") from exc
        if snap["broker_state"] is None or snap["signal_history"] is None:
            raise StateStoreError("archivio illeggibile: istantanea senza conto o senza storico dei segnali")
        if not all(isinstance(s, dict) for s in snap["signal_history"]):
            raise StateStoreError("archivio illeggibile: signal_history con elementi che non sono oggetti")
        self._known_orders = known
        self._last_broker_json = _dumps(snap["broker_state"])
        if snap["last_signal"] is not None:
            self._last_signal_mark = _signal_mark(snap["last_signal"])
        return snap

    # ------------------------------------------------------------ Scrittura
    def _check_identity(self) -> None:
        """Il percorso deve essere ancora il file aperto (stesso dispositivo e inode)."""
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            problem = "il file manca (cancellato o spostato mentre il bot girava)"
        except OSError as exc:
            problem = f"il file non si legge ({self.public(exc)})"
        else:
            if (st.st_dev, st.st_ino) == self._identity:
                return
            problem = "il file è cambiato (sostituito da un altro mentre il bot girava)"
        self.suspended = (f"archivio {self.name}: {problem}; ordini sospesi finché non si controlla l'archivio "
                          "e si riavvia il bot")
        raise StateStoreError(problem)

    def record_cycle(self, *, broker_state: dict, signal: dict, signal_history: list, risk_state: dict | None,
                     last_rejection: tuple | None, cycles: int, symbol: str, account: dict | None,
                     equity_row: bool, kill_switch: bool = False, uncertain_symbols: list | None = None,
                     approvals: dict | None = None) -> None:
        """
        Scrive un ciclo in una transazione: istantanea (il conto solo se è cambiato), ordini non
        ancora archiviati, equity (se `equity_row`: solo su dati veri) e segnale (se è cambiato).
        Solleva l'errore vero di SQLite (o di JSON); chi chiama lo registra (`failed`) senza
        fermare il ciclo. Se il file non è più quello aperto, sospende gli ordini (`suspended`).
        """
        if self._con is None:
            raise StateStoreError("archivio non aperto")
        broker_json = _dumps(broker_state)
        mark = _signal_mark(signal)
        orders = [o for o in list(broker_state.get("orders", [])) + list(broker_state.get("rejected_orders", []))
                  if isinstance(o, dict) and o.get("id") and o["id"] not in self._known_orders]
        with self._lock:
            self._check_identity()
            con = self._con
            con.execute("BEGIN IMMEDIATE")
            try:
                self._write_snapshot(con, None if broker_json == self._last_broker_json else broker_json,
                                     signal_history, signal, risk_state, last_rejection, cycles,
                                     kill_switch, uncertain_symbols)
                self._write_approvals(con, approvals)
                for order in orders:
                    self._insert_order(con, order)
                if equity_row and account is not None:
                    self._insert_equity(con, signal, account, symbol)
                if mark != self._last_signal_mark:
                    self._insert_signal(con, signal)
                if self.writes % PRUNE_EVERY == 0:
                    self._prune(con, _now())
                con.execute("COMMIT")
            except BaseException:
                # Dopo un COMMIT fallito (disco pieno) SQLite può aver già annullato la transazione:
                # un ROLLBACK senza transazione solleverebbe e coprirebbe l'errore vero.
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise
        if broker_json != self._last_broker_json:
            self.broker_writes += 1
        self._last_broker_json = broker_json
        self._last_signal_mark = mark
        self._known_orders.update(o["id"] for o in orders)
        self.writes += 1
        self.last_write_at = _now()
        self.last_error = None

    def record_controls(self, *, broker_state: dict, kill_switch: bool, uncertain_symbols: list,
                        approvals: dict | None = None) -> None:
        """
        Scrittura fuori ciclo (voci 99 e 102: sblocco, vendita d'emergenza, riprendi): aggiorna in una
        transazione `kill_switch` e `uncertain_symbols` dell'istantanea e, se è cambiato, il conto con gli
        ordini nuovi. Il resto dell'istantanea (segnali, cicli) resta com'è; senza istantanea ne crea una vuota.
        """
        if self._con is None:
            raise StateStoreError("archivio non aperto")
        broker_json = _dumps(broker_state)
        orders = [o for o in list(broker_state.get("orders", [])) + list(broker_state.get("rejected_orders", []))
                  if isinstance(o, dict) and o.get("id") and o["id"] not in self._known_orders]
        flags = (int(bool(kill_switch)), _dumps(list(uncertain_symbols)))
        with self._lock:
            self._check_identity()
            con = self._con
            con.execute("BEGIN IMMEDIATE")
            try:
                if broker_json != self._last_broker_json or not self._has_snapshot(con):
                    if self._has_snapshot(con):
                        con.execute("UPDATE snapshots SET saved_at = ?, broker_state = ?, kill_switch = ?, "
                                    "uncertain_symbols = ? WHERE id = 1", (_now(), broker_json) + flags)
                    else:
                        con.execute("INSERT INTO snapshots (id, saved_at, broker_state, signal_history, cycles, "
                                    "kill_switch, uncertain_symbols) VALUES (1, ?, ?, '[]', 0, ?, ?)",
                                    (_now(), broker_json) + flags)
                else:
                    con.execute("UPDATE snapshots SET saved_at = ?, kill_switch = ?, uncertain_symbols = ? "
                                "WHERE id = 1", (_now(),) + flags)
                self._write_approvals(con, approvals)
                for order in orders:
                    self._insert_order(con, order)
                con.execute("COMMIT")
            except BaseException:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise
        if broker_json != self._last_broker_json:
            self.broker_writes += 1
        self._last_broker_json = broker_json
        self._known_orders.update(o["id"] for o in orders)
        self.writes += 1
        self.last_write_at = _now()
        self.last_error = None

    @staticmethod
    def _write_approvals(con, approvals: dict | None) -> None:
        """Ordini in attesa (voce 104), nella stessa transazione; con BOT_MODE=auto (None) la colonna non si tocca."""
        if approvals is not None:
            con.execute("UPDATE snapshots SET approvals = ? WHERE id = 1", (_dumps(approvals),))

    @staticmethod
    def _has_snapshot(con) -> bool:
        return con.execute("SELECT 1 FROM snapshots WHERE id = 1").fetchone() is not None

    def failed(self, exc: BaseException) -> None:
        """Registra una scrittura non riuscita (si vede in `status`)."""
        self.failed_writes += 1
        self.last_error = f"{type(exc).__name__}: {self.public(exc)}"

    def prune_equity(self, now: str | None = None) -> int:
        """Cancella le righe di equity più vecchie di `EQUITY_KEEP_DAYS` giorni; restituisce quante."""
        with self._lock:
            self._check_identity()
            con = self._con
            con.execute("BEGIN IMMEDIATE")
            try:
                removed = self._prune(con, now or _now())
                con.execute("COMMIT")
            except BaseException:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise
        return removed

    @staticmethod
    def _prune(con, now: str) -> int:
        cutoff = (datetime.fromisoformat(now) - timedelta(days=EQUITY_KEEP_DAYS)).isoformat()
        return con.execute("DELETE FROM equity_snapshots WHERE timestamp < ?", (cutoff,)).rowcount

    @staticmethod
    def _write_snapshot(con, broker_json, history, last_signal, risk_state, rejection, cycles,
                        kill_switch=False, uncertain_symbols=None) -> None:
        values = (_now(), _dumps(list(history)), _dumps(last_signal),
                  None if risk_state is None else _dumps(risk_state),
                  None if rejection is None else _dumps(list(rejection)), int(cycles),
                  int(bool(kill_switch)), _dumps(list(uncertain_symbols or [])))
        if broker_json is None:            # conto invariato: non si riscrive il JSON più grande
            cur = con.execute("UPDATE snapshots SET saved_at = ?, signal_history = ?, last_signal = ?, "
                              "risk_state = ?, last_rejection = ?, cycles = ?, kill_switch = ?, "
                              "uncertain_symbols = ? WHERE id = 1", values)
            if cur.rowcount == 1:
                return
            raise sqlite3.DatabaseError("istantanea mancante nell'archivio")
        con.execute(
            "INSERT INTO snapshots (id, saved_at, broker_state, signal_history, last_signal, risk_state, "
            "last_rejection, cycles, kill_switch, uncertain_symbols) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET saved_at = excluded.saved_at, broker_state = excluded.broker_state, "
            "signal_history = excluded.signal_history, last_signal = excluded.last_signal, "
            "risk_state = excluded.risk_state, last_rejection = excluded.last_rejection, cycles = excluded.cycles, "
            "kill_switch = excluded.kill_switch, uncertain_symbols = excluded.uncertain_symbols",
            (values[0], broker_json) + values[1:])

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
        order = signal.get("order") or {}
        # Solo il motivo di un ordine eseguito (quello di un rifiuto è un messaggio d'errore), come equity.csv.
        reason = order.get("reason") if order.get("status") == "filled" else None
        con.execute(
            "INSERT INTO equity_snapshots (timestamp, price, cash, equity, position, action, data_source, "
            "orders_blocked, order_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (signal.get("evaluated_at"), signal.get("close"), account.get("cash"), account.get("equity"), position,
             signal.get("action"), signal.get("data_source"), signal.get("orders_blocked"), reason))

    def equity_rows(self, limit: int) -> list[dict]:
        """Ultime `limit` righe di equity_snapshots, dalla più vecchia (StateStoreError se non si legge)."""
        if self._con is None:
            raise StateStoreError("archivio non aperto")
        try:
            with self._lock:
                rows = self._con.execute(
                    f"SELECT {', '.join(EQUITY_COLUMNS)} FROM equity_snapshots ORDER BY id DESC LIMIT ?",
                    (max(int(limit), 1),)).fetchall()
        except sqlite3.Error as exc:
            raise StateStoreError(f"archivio {self.name} illeggibile: {self.public(exc)}") from exc
        return [dict(zip(EQUITY_COLUMNS, r)) for r in reversed(rows)]

    def equity_month_digests(self) -> tuple[list[dict], int]:
        """
        Riassunto per mese di equity_snapshots per i mesi del bot (voce 60, I27): stessa forma e stessa regola di
        `core.bot_months.month_digests` su tutte le righe, ma con una query aggregata (sulla VM ~525 000 righe
        l'anno): una riga per mese con la prima e l'ultima riga valida (per id) più il conteggio totale, sotto il
        lock dell'archivio. Il GLOB non scarta le date impossibili (2026-02-30): il motore non le scrive.
        `last_months_read` = (attesa del lock, lettura con il lock tenuto) in secondi: solo la seconda blocca
        il ciclo che scrive. StateStoreError se non si legge.
        """
        if self._con is None:
            raise StateStoreError("archivio non aperto")
        try:
            asked = _monotonic()
            with self._lock:
                started = _monotonic()
                months = self._con.execute(_MONTHS_SQL).fetchall()
                total = self._con.execute("SELECT COUNT(*) FROM equity_snapshots").fetchone()[0]
                ended = _monotonic()
        except sqlite3.Error as exc:
            raise StateStoreError(f"archivio {self.name} illeggibile: {self.public(exc)}") from exc
        self.last_months_read = (started - asked, ended - started)
        digests = [{"month": m, "cycles": int(n), "mock_cycles": int(mock),
                    "first": {"timestamp": t0, "equity": float(e0), "price": float(p0)},
                    "last": {"timestamp": t1, "equity": float(e1), "price": float(p1)}}
                   for m, n, mock, t0, e0, p0, t1, e1, p1 in months]
        return digests, int(total) - sum(d["cycles"] for d in digests)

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
        """Per `/api/status["state_db"]`: nome del file, caricamento, scritture riuscite e non."""
        return {"enabled": True, "path": self.name, "loaded": self.loaded, "loaded_cycles": self.loaded_cycles,
                "writes": self.writes, "failed_writes": self.failed_writes, "last_write_at": self.last_write_at,
                "last_error": self.last_error, "suspended": self.suspended, "warning": self.warning}
