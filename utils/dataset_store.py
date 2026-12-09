"""
utils/dataset_store.py
======================
Archivio dei dati delle ultime prove (giro 7, voce 24, contratto I17): con `dataset=<impronta>` un
backtest o uno studio rifà la prova sugli stessi dati senza scaricarli di nuovo.

Solo server (non è in `PY_FILES` del sito statico). Un file per impronta, `<sha>.npz` in una cartella
con permessi 0700, scritto con `np.savez_compressed` e letto con `np.load(allow_pickle=False)`: niente
pickle, quindi un file manomesso non può eseguire codice. Contenuto:

* `index_ns`: l'indice come interi a 64 bit in nanosecondi (int64);
* le colonne OHLCV presenti, in float64, come array `col_<nome>`;
* `meta`: stringa JSON {"v": 1, "sha256", "symbol", "interval", "period", "data_source", "rows",
  "first", "last", "saved_at", "columns", "index_name", "index_unit"}.

La chiave è l'impronta (`dataset_sha256`): un file si usa solo se i suoi metadati hanno lo stesso
simbolo (senza distinzione di maiuscole), intervallo e periodo già risolti della richiesta. Con metadati
diversi il file non si usa, anche se i dati sarebbero gli stessi (per esempio `period=max` contro `10y`
quando Yahoo dà la stessa storia): si passa ai dati di oggi e, se l'impronta non coincide, al 404.

Sicurezza e limiti:

* l'archivio considera solo i suoi file, `<64 esadecimali>.npz` e `<64 esadecimali>.<16 esadecimali>.tmp`
  (stessa regex per lettura, pulizia e scorrimento): gli altri file della cartella non si toccano mai;
* la cartella: se non c'è la crea l'archivio con permessi 0700; una cartella che esiste già si usa solo se
  è una cartella vera (non un link), dell'utente del processo e senza permessi per gruppo e altri
  (`mode & 0o077 == 0`), altrimenti l'archivio si spegne con il motivo nel log e i permessi non si cambiano.
  Se la cartella sparisce mentre il server gira, il salvataggio dopo la ricrea con la stessa regola;
* il nome del file nasce solo da un'impronta che passa `DATASET_RE` (64 caratteri 0-9 a-f): nessun
  percorso scelto da chi chiama; il file deve stare proprio nella cartella e non essere un link simbolico;
* scrittura atomica (`<sha>.<token>.tmp` poi `os.replace`) sotto un lock: i backtest girano in thread
  concorrenti; se il file c'è già e si legge bene si aggiorna solo l'ora (LRU), altrimenti si riscrive;
* lettura: metadati diversi (simbolo, intervallo, periodo) → None; impronta ricalcolata diversa, file
  illeggibile o metadati non validi (per esempio `data_source` non è un testo da 1 a 40 caratteri tra
  lettere, cifre, spazi e `()._-`) → file tolto, WARNING, None;
* una cartella rifiutata durante un salvataggio scrive un WARNING solo quando il motivo cambia; un
  salvataggio riuscito azzera il motivo, così un guasto nuovo torna nel log;
* dopo ogni salvataggio si tolgono i file usati meno di recente finché si è oltre `max_files` o
  `max_bytes`; il file appena scritto non si tocca. All'avvio si tolgono i `*.tmp` più vecchi di un'ora.

I dati non sono persistenti: la cartella predefinita è temporanea (`/tmp/qts-datasets` nel container) e
si perde a ogni deploy. Un errore dell'archivio non fa mai fallire una richiesta: `save` restituisce False
e `load` None.
"""

from __future__ import annotations

import json
import os
import re
import stat
import secrets
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd

from utils.logger import get_logger
from web.report import DATASET_RE, OHLCV, dataset_sha256

logger = get_logger("quant.datasets")

FORMAT_VERSION = 1
TMP_MAX_AGE_SECONDS = 3600.0
DEFAULT_DIR_NAME = "qts-datasets"
OFF_VALUES = ("", "off")
# I soli file dell'archivio: tutto il resto della cartella non si legge, non si pulisce e non si conta.
NPZ_NAME = re.compile(r"[0-9a-f]{64}\.npz")
TMP_NAME = re.compile(r"[0-9a-f]{64}\.[0-9a-f]{16}\.tmp")
# `data_source` di un file: finisce nella risposta e nei log, quindi solo un testo breve e semplice.
DATA_SOURCE_RE = re.compile(r"[A-Za-z0-9 ()._-]{1,40}")


class DatasetStore:
    """Archivio dei dati delle prove; `root` None = spento (`load` dà None, `save` non scrive)."""

    def __init__(self, root: Path | str | None, max_files: int, max_bytes: int, clock=time.time) -> None:
        self.max_files = int(max_files)
        self.max_bytes = int(max_bytes)
        self._clock = clock
        self._lock = threading.Lock()
        self._save_refused: str | None = None           # ultimo motivo scritto nel log (uno per motivo)
        self.root: Path | None = None
        self.disabled_reason: str | None = "archivio spento (DATASET_DIR vuoto o off)"
        if root is None:
            return
        root = Path(root)
        reason = self._prepare(root)
        if reason is None:
            try:
                probe = root / f".probe.{secrets.token_hex(4)}.tmp"
                probe.write_bytes(b"")                  # cartella scrivibile? meglio saperlo subito
                probe.unlink()
            except OSError as exc:
                reason = f"cartella {root} non utilizzabile ({type(exc).__name__}: {exc})"
        if reason is not None:
            self.disabled_reason = reason
            logger.warning("Archivio dei dati dei backtest spento: %s", reason)
            return
        self.root = root
        self.disabled_reason = None
        self._remove_old_tmp()

    @staticmethod
    def _prepare(root: Path) -> str | None:
        """
        Cartella pronta: None, altrimenti il motivo. Se manca la crea (0700); se c'è già deve essere una
        cartella vera, dell'utente del processo e senza permessi per gruppo e altri. Non cambia mai i
        permessi di una cartella che non ha creato.
        """
        try:
            root.parent.mkdir(parents=True, exist_ok=True)
            try:
                root.mkdir(mode=0o700)
                if os.name == "posix":
                    os.chmod(root, 0o700)               # l'ha creata l'archivio: 0700 qualunque sia la umask
                return None
            except FileExistsError:
                pass
            st = os.lstat(root)
        except OSError as exc:
            return f"cartella {root} non utilizzabile ({type(exc).__name__}: {exc})"
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return f"{root} non è una cartella (o è un link simbolico)"
        if os.name == "posix":
            if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
                return f"la cartella {root} è di un altro utente (uid {st.st_uid})"
            if st.st_mode & 0o077:
                return (f"la cartella {root} esiste già con permessi {stat.S_IMODE(st.st_mode):04o}: servono "
                        "0700 (solo l'utente del server); correggili o indica un'altra DATASET_DIR")
        return None

    @classmethod
    def from_settings(cls, cfg) -> DatasetStore:
        """DATASET_DIR: `auto` = cartella temporanea del sistema + qts-datasets; vuoto o `off` = spento."""
        raw = str(cfg.dataset_dir or "").strip()
        if raw.lower() in OFF_VALUES:
            root = None
        elif raw.lower() == "auto":
            root = Path(tempfile.gettempdir()) / DEFAULT_DIR_NAME
        else:
            root = Path(raw)
        return cls(root, int(cfg.dataset_max_files), int(cfg.dataset_max_mb) * 1024 * 1024)

    @property
    def enabled(self) -> bool:
        return self.root is not None

    def describe(self) -> str:
        """Riga per il log all'avvio."""
        if self.root is None:
            return f"Dati dei backtest non salvati: {self.disabled_reason}"
        return (f"Dati dei backtest salvati in {self.root} (al massimo {self.max_files} file e "
                f"{self.max_bytes / (1024 * 1024):g} MB; non persistenti: si perdono a ogni deploy)")

    # ------------------------------------------------------------------ percorsi
    def _path(self, sha) -> Path | None:
        """Percorso del file di un'impronta valida, altrimenti None (senza toccare il filesystem)."""
        if self.root is None or not isinstance(sha, str) or not DATASET_RE.fullmatch(sha):
            return None
        path = self.root / f"{sha}.npz"
        if path.parent != self.root:                    # non succede con DATASET_RE, ma costa nulla
            return None
        return path

    def _own(self, pattern: re.Pattern) -> list[Path]:
        """File della cartella con un nome dell'archivio (regex, non glob): gli altri non si toccano."""
        try:
            names = os.listdir(self.root)
        except OSError:
            return []
        return [self.root / name for name in names if pattern.fullmatch(name)]

    def _remove_old_tmp(self) -> None:
        limit = self._clock() - TMP_MAX_AGE_SECONDS
        for tmp in self._own(TMP_NAME):
            try:
                if not tmp.is_symlink() and tmp.is_file() and tmp.stat().st_mtime < limit:
                    tmp.unlink()
            except OSError:
                pass

    # ------------------------------------------------------------------ lettura
    def load(self, sha, symbol: str, interval: str, period: str) -> tuple[pd.DataFrame, dict] | None:
        """(dati, meta) dell'impronta per quel simbolo, intervallo e periodo; None se non c'è o non vale."""
        path = self._path(sha)
        if path is None:
            return None
        with self._lock:
            try:
                if path.is_symlink() or not path.is_file():
                    return None
                data, meta = self._read(path)
            except Exception as exc:                    # file rovinato o non npz: via, e si riscarica
                self._drop(path, sha, f"illeggibile ({type(exc).__name__})")
                return None
            if (str(meta.get("symbol", "")).upper() != str(symbol).upper() or meta.get("interval") != interval
                    or meta.get("period") != period):
                return None
            if meta.get("sha256") != sha or dataset_sha256(data) != sha:
                self._drop(path, sha, "impronta diversa da quella del nome")
                return None
            self._touch(path)
        return data, meta

    @staticmethod
    def _read(path: Path) -> tuple[pd.DataFrame, dict]:
        with np.load(path, allow_pickle=False) as z:
            meta = json.loads(str(z["meta"][()]))
            if not isinstance(meta, dict) or meta.get("v") != FORMAT_VERSION:
                raise ValueError("versione del file sconosciuta")
            source = meta.get("data_source")
            if not isinstance(source, str) or not source.strip() or not DATA_SOURCE_RE.fullmatch(source):
                raise ValueError("data_source mancante o non valida")
            columns = meta["columns"]
            if not isinstance(columns, list) or not set(columns) <= set(OHLCV):
                raise ValueError("colonne non valide")
            stamps = z["index_ns"]
            if stamps.dtype != np.int64:
                raise ValueError("indice non valido")
            index = pd.DatetimeIndex(stamps.astype("datetime64[ns]"), name=meta.get("index_name"))
            unit = meta.get("index_unit")
            if unit in ("s", "ms", "us", "ns") and unit != "ns":
                index = index.as_unit(unit)
            values = {}
            for name in columns:
                arr = z[f"col_{name}"]
                if arr.dtype != np.float64 or arr.shape != stamps.shape:
                    raise ValueError(f"colonna {name} non valida")
                values[name] = arr
        if meta.get("rows") != len(index):
            raise ValueError("righe diverse da quelle dichiarate")
        return pd.DataFrame(values, index=index, columns=columns), meta

    def _drop(self, path: Path, sha: str, why: str) -> None:
        logger.warning("Archivio dei dati: file %s… %s, tolto", sha[:12], why)
        try:
            path.unlink()
        except OSError:
            pass

    def _touch(self, path: Path) -> None:
        now = self._clock()
        try:
            os.utime(path, (now, now))
        except OSError:
            pass

    # ------------------------------------------------------------------ scrittura
    def save(self, data: pd.DataFrame, sha, meta: dict) -> bool:
        """
        Salva i dati con la loro impronta `sha` (= `dataset_sha256(data)`) e i metadati della richiesta
        (`symbol`, `interval`, `period`, `data_source`). True se il file c'è dopo la chiamata.
        Dati che non tornerebbero identici (indice non temporale o con fuso, colonne fuori da OHLCV)
        non si salvano.
        """
        path = self._path(sha)
        if path is None:
            return False
        if not self._storable(data):
            logger.debug("Archivio dei dati: %s… non salvato (indice non temporale o con fuso, o colonne "
                         "diverse da OHLCV in float64: non tornerebbe identico)", sha[:12])
            return False
        with self._lock:
            # Stessa regola dell'avvio a ogni salvataggio: se la cartella è sparita si ricrea (0700); se è
            # stata rifatta da altri, aperta o sostituita da un link, non si scrive.
            # WARNING solo quando il motivo cambia: /api/logs è pubblico e non va riempito a ogni backtest.
            reason = self._prepare(self.root)
            if reason is not None:
                if reason != self._save_refused:
                    self._save_refused = reason
                    logger.warning("Archivio dei dati: salvataggi sospesi: %s (avviso scritto una volta per "
                                   "motivo)", reason)
                return False
            if not path.is_symlink() and path.is_file() and self._valid(path, sha):
                self._touch(path)                       # già salvato e leggibile: solo più recente
                self._save_refused = None
                return True
            tmp = self.root / f"{sha}.{secrets.token_hex(8)}.tmp"
            try:
                self._write(tmp, data, sha, meta)
                os.replace(tmp, path)                   # su un link simbolico sostituisce il link, non il bersaglio
                self._touch(path)
            except Exception:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            self._evict(keep=path)
            self._save_refused = None                   # di nuovo a posto: un guasto nuovo torna nel log
        return True

    def _valid(self, path: Path, sha: str) -> bool:
        """Il file esistente si legge e ha l'impronta del nome? Altrimenti `save` lo riscrive."""
        try:
            data, meta = self._read(path)
        except Exception:
            return False
        return meta.get("sha256") == sha and dataset_sha256(data) == sha

    @staticmethod
    def _storable(data: pd.DataFrame) -> bool:
        index = data.index
        return (isinstance(index, pd.DatetimeIndex) and index.tz is None and len(data) > 0
                and list(data.columns) == [c for c in OHLCV if c in data.columns]
                and all(data[c].dtype == np.float64 for c in data.columns))

    def _write(self, tmp: Path, data: pd.DataFrame, sha: str, meta: dict) -> None:
        index = data.index
        info = {
            "v": FORMAT_VERSION, "sha256": sha, "symbol": str(meta.get("symbol", "")).upper(),
            "interval": meta.get("interval"), "period": meta.get("period"),
            "data_source": meta.get("data_source"), "rows": int(len(data)),
            "first": index[0].isoformat(), "last": index[-1].isoformat(), "saved_at": self._clock(),
            "columns": list(data.columns), "index_name": index.name if isinstance(index.name, str) else None,
            "index_unit": getattr(index, "unit", "ns"),
        }
        arrays = {"index_ns": np.asarray(index.as_unit("ns").asi8, dtype=np.int64),
                  "meta": np.array(json.dumps(info, ensure_ascii=False))}
        for name in data.columns:
            arrays[f"col_{name}"] = data[name].to_numpy(dtype=np.float64, copy=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            np.savez_compressed(fh, **arrays)

    def _evict(self, keep: Path) -> None:
        """Via i file usati meno di recente finché si è oltre i limiti; `keep` resta."""
        files = []
        for p in self._own(NPZ_NAME):
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                st = p.stat()
            except OSError:
                continue
            files.append((st.st_mtime, p.name, p, st.st_size))
        files.sort()
        count, total = len(files), sum(f[3] for f in files)
        for _, _, p, size in files:
            if count <= self.max_files and total <= self.max_bytes:
                break
            if p == keep:
                continue
            try:
                p.unlink()
            except OSError:
                continue
            count, total = count - 1, total - size
