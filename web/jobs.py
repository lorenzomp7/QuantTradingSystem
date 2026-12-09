"""
web/jobs.py
===========
Calcoli in background con stato e annullamento (voce 22, contratto I16 del giro 7).

Solo server: NON è in `PY_FILES` (tools/build_static_site.py) e importa solo la libreria
standard (niente FastAPI, niente `config`). Il calcolo vero gira in un processo figlio
(`python -m web.job_worker`), uno alla volta, con una coda corta: durante il calcolo l'annullamento
e la scadenza fermano il processo figlio (SIGTERM, poi SIGKILL dopo 2 s), anche dentro una lunga
chiamata numpy, e il bot asincrono, nello stesso processo dell'API, non contende il GIL con il calcolo.
Il caricamento dei dati (download da Yahoo, cache) gira invece nel thread del manager e non si
interrompe: annullamento e scadenza valgono appena il download finisce, prima di avviare il figlio. Il figlio gira con `nice 10` e un solo
thread BLAS. Gli endpoint GET degli studi restano sincroni e identici e condividono lo stesso
«posto» (`main._STUDY_GATE`).

Contratto I16 (main.py). `kind` e parametri viaggiano nella query, come nelle GET: stessa
validazione e stessi testi d'errore; la POST da GitHub Pages resta una «simple request» CORS.

POST /api/jobs?kind=<kind>&<parametri della GET corrispondente>
    kind = backtest | costs | holdout | monte-carlo | signal-study | grid | multi
    (per backtest anche engine, trade_quantity e costs_breakdown, controllati come GET /api/backtest
    e con lo stesso 422; gli altri kind li ignorano, come le loro GET. Unica differenza: se anche un
    parametro comune è malformato, il 422 elenca solo quello, mentre la GET li elencherebbe insieme)
    -> 202 {"id", "kind", "status": "queued", "queue_position", "created_at", "timeout_seconds",
            "poll_after_seconds": 1, "status_url": "/api/jobs/<id>", "cancel_url": "/api/jobs/<id>/cancel"}
    id: 22 caratteri [A-Za-z0-9_-] (`secrets.token_urlsafe(16)`), vale da capability: chi lo conosce
    legge e annulla il calcolo. queue_position: 0 = il prossimo. created_at: ISO UTC.
    Errori: 422 kind sbagliato (`KIND_DETAIL`) o parametri (testo identico alla GET);
            503 + Retry-After: 5 coda piena (`full_detail`); 404 `JOBS_OFF_DETAIL` con JOBS_ENABLED=false;
            401 solo con JOBS_REQUIRE_API_KEY=true (X-API-Key, come gli endpoint di controllo);
            503 `KEY_MISSING_DETAIL` con JOBS_REQUIRE_API_KEY=true e CONTROL_API_KEY vuota (chiusi, mai aperti).

GET /api/jobs/{id}
    -> 200 {"id", "kind", "status": "queued"|"running"|"done"|"failed"|"cancelled",
            "phase": "queued"|"waiting"|"loading"|"computing"|null, "queue_position": int|null,
            "created_at", "started_at": ISO|null, "finished_at": ISO|null, "elapsed_seconds": float|null,
            "timeout_seconds", "progress": null | {"done", "total", "unit": "simboli"},
            "error": null | {"status_code", "detail"}, "result": null | <JSON identico alla GET>,
            "expires_at": ISO|null, "poll_after_seconds": 1}
    phase "waiting": il lavoro è il prossimo ma il posto è tenuto da uno studio GET (status "queued").
    404 `JOB_UNKNOWN_DETAIL`, anche per un id malformato. Ogni GET conta come «interesse»: un lavoro
    in coda o in corso che nessuno interroga per `ABANDON_SECONDS` si annulla (errore 410).

POST /api/jobs/{id}/cancel
    -> 200 {"id", "status", "cancelled": bool}; idempotente: su un lavoro finito cancelled=false con lo
    status finale. Durante il caricamento dei dati risponde subito con cancelled=true e status "running"
    (anche "running" durante il calcolo, se il figlio non si ferma entro 3 s): il client continua a
    interrogare GET /api/jobs/{id} finché status è "cancelled" (o un altro stato finale). 404 come sopra. Protetto come la POST con JOBS_REQUIRE_API_KEY=true.

GET /api/jobs/stats
    -> 200 {"enabled", "runner", "running": bool, "queued": int, "max_queued", "timeout_seconds",
            "result_ttl_seconds"}; nessun id. Serve alla pagina per sapere se il server ha i lavori.

GET /api/jobs (elenco) non esiste: 405.

`error` di un lavoro (stesso codice e testo della GET corrispondente):
    422 ValueError (testo della GET); 404 HTTPException di `req.load` (dataset assente, voce 24);
    502 errore inatteso: "<what> non riuscito: <Tipo>: <testo, 200 caratteri>" (come `main.run_job`);
    502 risultato non convertibile in JSON (`encode_detail`, errore del server e non della richiesta);
    502 figlio uscito con codice 0 ma senza risposta leggibile (`garbled_detail`);
    504 scadenza (`timeout_detail`): si conta dall'inizio del caricamento, ma ferma solo il calcolo
        (il figlio); un download più lungo non si interrompe e il lavoro finisce 504 subito dopo; 502 figlio chiuso senza risposta (`crash_detail`);
    410 abbandono (`abandoned_detail`, status "cancelled").
Un annullamento a mano dà status "cancelled" ed error null.

Ritenzione: un lavoro finito resta fino a `RESULT_TTL_SECONDS` (10 minuti), ma solo finché è fra gli
ultimi `KEEP_FINISHED` (5) lavori finiti: i più vecchi escono prima (404);
tutto vive nella memoria del processo e si perde a ogni riavvio. Nei log solo i primi 6 caratteri
dell'id (`/api/logs` è pubblico): l'id intero darebbe a chi legge i log il controllo dei calcoli.
"""

from __future__ import annotations

import json
import logging
import os
import pickle
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------- Contratto I16
KINDS = ("backtest", "costs", "holdout", "monte-carlo", "signal-study", "grid", "multi")
STATUSES = ("queued", "running", "done", "failed", "cancelled")
PHASES = ("queued", "waiting", "loading", "computing")

POLL_AFTER_SECONDS = 1
RESULT_TTL_SECONDS = 600
KEEP_FINISHED = 5
ABANDON_SECONDS = 120
TIMEOUT_SECONDS_DEFAULT = 120
MAX_QUEUED_DEFAULT = 3
LOG_ID_CHARS = 6                     # caratteri dell'id nei log (pubblici): mai l'id intero
ID_PATTERN = r"[A-Za-z0-9_-]{22}"

SUBMIT_KEYS = ("id", "kind", "status", "queue_position", "created_at", "timeout_seconds",
               "poll_after_seconds", "status_url", "cancel_url")
STATUS_KEYS = ("id", "kind", "status", "phase", "queue_position", "created_at", "started_at", "finished_at",
               "elapsed_seconds", "timeout_seconds", "progress", "error", "result", "expires_at",
               "poll_after_seconds")
CANCEL_KEYS = ("id", "status", "cancelled")
STATS_KEYS = ("enabled", "runner", "running", "queued", "max_queued", "timeout_seconds", "result_ttl_seconds")

KIND_DETAIL = "kind deve essere uno di " + ", ".join(KINDS) + ", ricevuto {received}"
JOBS_OFF_DETAIL = "Calcoli in background spenti su questo server: usa gli endpoint GET."
KEY_MISSING_DETAIL = ("Calcoli in background protetti da chiave (JOBS_REQUIRE_API_KEY=true), ma CONTROL_API_KEY "
                      "non è impostata sul server: lavori non disponibili, usa gli endpoint GET.")
JOB_UNKNOWN_DETAIL = ("Calcolo sconosciuto o scaduto: i risultati restano 10 minuti e si perdono a ogni "
                      "riavvio del server.")


def full_detail(max_queued: int = MAX_QUEUED_DEFAULT) -> str:
    """503 della POST con la coda piena (uno in corso e `max_queued` in attesa)."""
    return f"Coda dei calcoli piena (uno in corso e {max_queued} in attesa): riprova tra qualche secondo."


def timeout_detail(seconds: int = TIMEOUT_SECONDS_DEFAULT) -> str:
    """Errore 504 di un lavoro scaduto (la scadenza conta dall'inizio del caricamento dei dati)."""
    return f"Tempo scaduto: il calcolo ha superato {seconds} s ed è stato interrotto."


def crash_detail(code) -> str:
    """Errore 502 di un processo figlio uscito senza risposta (codice d'uscita; negativo = segnale)."""
    return f"Il processo del calcolo si è chiuso senza risposta (codice {code}): forse memoria esaurita."


def garbled_detail(code=0) -> str:
    """Errore 502 di un processo figlio uscito senza errori (codice 0) ma senza una risposta leggibile."""
    return (f"Il processo del calcolo è finito (codice {code}) senza una risposta leggibile: "
            "errore interno dei calcoli in background.")


def encode_detail(what: str, exc: BaseException) -> str:
    """Errore 502 di un risultato che non si riesce a convertire in JSON (per esempio un NaN): colpa del server."""
    return (f"{what} non riuscito: risultato non convertibile in JSON ({type(exc).__name__}: {str(exc)[:200]}): "
            "errore del server, la richiesta era valida.")


def abandoned_detail(seconds: int = ABANDON_SECONDS) -> str:
    """Errore 410 di un lavoro annullato perché nessuno ne ha chiesto lo stato per `seconds` secondi."""
    return f"Annullato: nessuno ha chiesto lo stato del calcolo per {seconds} s."


# ---------------------------------------------------------------- Implementazione
RUNNERS = ("process", "thread")
TIMEOUT_RANGE = (5, 600)             # JOB_TIMEOUT_SECONDS (config.py); il manager accetta da 1 per i test
MAX_QUEUED_RANGE = (0, 10)
KILL_GRACE_SECONDS = 2.0             # dopo SIGTERM, SIGKILL
STDERR_TAIL = 2048                   # byte dello stderr del figlio tenuti per il log
ROOT = Path(__file__).resolve().parent.parent
# Variabili del figlio: un solo thread BLAS (2 OCPU condivise con il bot e gli altri progetti).
CHILD_ENV = {"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
             "NUMEXPR_NUM_THREADS": "1", "PYTHONDONTWRITEBYTECODE": "1"}
# Il figlio non legge `config` e non ha bisogno di chiavi né dell'indirizzo della VM: fuori dal suo ambiente.
_SECRET_ENV = re.compile(r"KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|STANDBY_PRIMARY_URL|VM_HOST", re.IGNORECASE)
_ID = re.compile(ID_PATTERN)

logger = logging.getLogger("quant.jobs")


class JobsFull(RuntimeError):
    """La coda è piena: la POST risponde 503 con Retry-After."""


class JobsOff(RuntimeError):
    """Lavori spenti (JOBS_ENABLED=false): la POST risponde 404."""


class JobStopped(Exception):
    """Sollevata da `JobContext.check()` dentro `load`: lavoro annullato o scaduto durante il caricamento."""


def _iso(t: float | None) -> str | None:
    if t is None:
        return None
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def short_id(job_id: str) -> str:
    """L'id nei log: solo il prefisso (`/api/logs` è pubblico e l'id intero vale da capability)."""
    return job_id[:LOG_ID_CHARS]


def error_for(exc: BaseException, what: str) -> tuple[int, str]:
    """
    (status, detail) di un errore, con le regole di `main.run_job`: HTTPException → il suo status e
    detail (riconosciuta senza importare FastAPI: `status_code` intero e `detail`); ValueError → 422 con
    il testo; ogni altro errore → 502 "<what> non riuscito: <Tipo>: <testo, 200 caratteri>".
    """
    code = getattr(exc, "status_code", None)
    if isinstance(code, int) and not isinstance(code, bool) and hasattr(exc, "detail"):
        return code, exc.detail
    if isinstance(exc, ValueError):
        return 422, str(exc)
    return 502, f"{what} non riuscito: {type(exc).__name__}: {str(exc)[:200]}"


@dataclass
class JobSpec:
    """
    Un calcolo: `load(ctx)` gira nel thread del manager (dati, rete, cache) e restituisce
    (args, kwargs) per `func`; `func` ("modulo:nome") gira nel processo figlio e deve essere fra le
    funzioni ammesse (il nome non arriva mai dalla richiesta: `main.JOB_KINDS` mappa kind → funzione);
    `finish(result)`, nel thread del manager, completa il risultato (per esempio i campi comuni).
    `what` è il nome del calcolo nei testi d'errore, uguale alla GET.
    """

    what: str
    func: str
    load: object
    finish: object = None


class JobContext:
    """Passato a `JobSpec.load`: avanzamento (simboli caricati) e controllo di annullamento e scadenza."""

    def __init__(self, manager: JobManager, job: Job) -> None:
        self._manager, self._job = manager, job

    def progress(self, done: int, total: int) -> None:
        with self._manager._cond:
            self._job.progress = {"done": int(done), "total": int(total), "unit": "simboli"}

    def stopped(self) -> bool:
        return self._job.cancel_event.is_set() or self._manager._expired(self._job)

    def check(self) -> None:
        if self.stopped():
            raise JobStopped()


class Job:
    __slots__ = ("id", "kind", "spec", "status", "phase", "created_at", "started_at", "finished_at",
                 "last_seen", "progress", "error", "result", "result_json", "cancel_event", "cancel_reason", "done_event", "proc")

    def __init__(self, job_id: str, kind: str, spec: JobSpec, now: float) -> None:
        self.id, self.kind, self.spec = job_id, kind, spec
        self.status, self.phase = "queued", "queued"
        self.created_at, self.started_at, self.finished_at = now, None, None
        self.last_seen = now
        self.progress = self.error = self.result = None
        self.result_json: str | None = None
        self.cancel_event, self.done_event = threading.Event(), threading.Event()
        self.cancel_reason: str | None = None
        self.proc: subprocess.Popen | None = None


def _check_int(name: str, value, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValueError(f"{name} deve essere un intero tra {lo} e {hi}, ricevuto {value!r}")
    return value


class JobManager:
    """
    Coda FIFO dei calcoli con un solo thread («qts-jobs», avviato al primo `submit`): un lavoro alla
    volta, al massimo `max_queued` in attesa. Il thread prende il posto degli studi (`gate`, lo stesso
    lock di `main._gated`) con attese brevi, così risponde all'annullamento anche mentre aspetta.

    runner "process" (predefinito): `func` gira in `python -m web.job_worker` con nice 10 e un thread
    BLAS; annullamento, scadenza, abbandono e spegnimento fermano il figlio (SIGTERM, SIGKILL dopo 2 s).
    runner "thread" (test, sviluppo, `JOBS_RUNNER=thread`): `func` gira nel thread del manager; un
    annullamento durante il calcolo scarta il risultato ma la CPU arriva comunque in fondo (limite noto).
    `clock` (secondi dall'epoca) è iniettabile nei test: misura TTL, abbandono, scadenza e date ISO.
    """

    def __init__(self, *, gate=None, runner: str = "process", timeout_seconds: int = TIMEOUT_SECONDS_DEFAULT,
                 max_queued: int = MAX_QUEUED_DEFAULT, enabled: bool = True, clock=time.time,
                 result_ttl_seconds: int = RESULT_TTL_SECONDS, keep_finished: int = KEEP_FINISHED,
                 abandon_seconds: int = ABANDON_SECONDS, poll_seconds: float = 0.2, extra_funcs=(),
                 encode_result=None) -> None:
        if runner not in RUNNERS:
            raise ValueError(f"runner deve essere uno di {list(RUNNERS)}, ricevuto {runner!r}")
        self.runner = runner
        self.timeout_seconds = _check_int("timeout_seconds", timeout_seconds, 1, TIMEOUT_RANGE[1])
        self.max_queued = _check_int("max_queued", max_queued, *MAX_QUEUED_RANGE)
        self.enabled = bool(enabled)
        self.gate = gate
        self.result_ttl_seconds = result_ttl_seconds
        self.keep_finished = keep_finished
        self.abandon_seconds = abandon_seconds
        self.poll_seconds = poll_seconds
        self.extra_funcs = tuple(extra_funcs)
        # Codifica JSON del risultato, fatta una volta nel thread del manager quando il lavoro finisce:
        # GET /api/jobs/{id} (`status_json`) non ricodifica qualche MB a ogni interrogazione.
        self.encode_result = encode_result
        from web.job_worker import ALLOWED_FUNCS

        self.allowed_funcs = frozenset(ALLOWED_FUNCS) | frozenset(self.extra_funcs)
        self._clock = clock
        self._cond = threading.Condition()
        self._jobs: dict[str, Job] = {}
        self._queue: deque[Job] = deque()
        self._current: Job | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    # ------------------------------------------------------------------ API pubblica
    def submit(self, kind: str, spec: JobSpec) -> dict:
        """Mette in coda un calcolo e restituisce la risposta 202 (`SUBMIT_KEYS`). JobsOff, JobsFull, ValueError."""
        if not self.enabled:
            raise JobsOff(JOBS_OFF_DETAIL)
        if spec.func not in self.allowed_funcs:
            raise ValueError(f"Funzione non ammessa nei calcoli in background: {spec.func!r}")
        with self._cond:
            now = self._clock()
            self._sweep(now)
            active = (self._current is not None) + len(self._queue)
            if active >= self.max_queued + 1:
                raise JobsFull(full_detail(self.max_queued))
            job_id = secrets.token_urlsafe(16)
            while job_id in self._jobs:          # pragma: no cover - 128 bit casuali
                job_id = secrets.token_urlsafe(16)
            job = Job(job_id, kind, spec, now)
            self._jobs[job_id] = job
            self._queue.append(job)
            position = self._position(job)
            self._ensure_thread()
            self._cond.notify_all()
        logger.info("Calcolo %s (%s) in coda, posizione %d", short_id(job_id), kind, position)
        return {"id": job_id, "kind": kind, "status": "queued", "queue_position": position,
                "created_at": _iso(job.created_at), "timeout_seconds": self.timeout_seconds,
                "poll_after_seconds": POLL_AFTER_SECONDS, "status_url": f"/api/jobs/{job_id}",
                "cancel_url": f"/api/jobs/{job_id}/cancel"}

    def status(self, job_id: str) -> dict | None:
        """Stato del lavoro (`STATUS_KEYS`), o None se sconosciuto o scaduto. Conta come interesse (abbandono)."""
        if not isinstance(job_id, str) or not _ID.fullmatch(job_id):
            return None
        with self._cond:
            now = self._clock()
            self._sweep(now)
            job = self._jobs.get(job_id)
            if job is None:
                return None
            job.last_seen = now
            return self._view(job, now)

    def status_json(self, job_id: str) -> str | None:
        """
        Lo stato come testo JSON (chiavi di `STATUS_KEYS`, in ordine), con il risultato già codificato da
        `encode_result`; None se sconosciuto. Conta come interesse, come `status`.
        """
        if not isinstance(job_id, str) or not _ID.fullmatch(job_id):
            return None
        with self._cond:
            now = self._clock()
            self._sweep(now)
            job = self._jobs.get(job_id)
            if job is None:
                return None
            job.last_seen = now
            view = self._view(job, now, decode=False)
            encoded = job.result_json
        parts = []
        for key, value in view.items():
            text = encoded if key == "result" and encoded is not None else _dumps(value)
            parts.append(f"{_dumps(key)}:{text}")
        return "{" + ",".join(parts) + "}"

    def cancel(self, job_id: str, wait: float = 3.0) -> dict | None:
        """
        Annulla il lavoro (`CANCEL_KEYS`); idempotente. In coda o in attesa del posto finisce subito.
        Nel calcolo (runner process) si aspetta fino a `wait` secondi che il figlio sia fermato. Nel
        caricamento dei dati si segna e si risponde subito con status "running": il download non si
        interrompe e il lavoro diventa "cancelled" appena finisce, senza avviare il figlio. None se sconosciuto.
        """
        if not isinstance(job_id, str) or not _ID.fullmatch(job_id):
            return None
        with self._cond:
            now = self._clock()
            self._sweep(now)
            job = self._jobs.get(job_id)
            if job is None:
                return None
            job.last_seen = now
            if job.finished_at is not None:
                return {"id": job.id, "status": job.status, "cancelled": False}
            self._request_cancel(job, "manual", now)
            if self.runner == "thread" and job.phase == "computing" and job.finished_at is None:
                self._finish(job, "cancelled", now=now)     # il calcolo in-process non si ferma: si scarta
            stopping_child = job.finished_at is None and job.phase == "computing"
        if stopping_child:                                  # SIGTERM e, dopo 2 s, SIGKILL: di solito subito
            job.done_event.wait(wait)
        with self._cond:
            return {"id": job.id, "status": job.status, "cancelled": True}

    def stats(self) -> dict:
        """Numeri della coda (`STATS_KEYS`), senza id."""
        with self._cond:
            self._sweep(self._clock())
            running = self._current is not None and self._current.status == "running"
            return {"enabled": self.enabled, "runner": self.runner, "running": running,
                    "queued": self._waiting(), "max_queued": self.max_queued,
                    "timeout_seconds": self.timeout_seconds, "result_ttl_seconds": self.result_ttl_seconds}

    def waiting(self) -> int:
        """Lavori in attesa (in coda o in attesa del posto): `main._gated` dà 503 alle GET se > 0."""
        with self._cond:
            return self._waiting()

    def shutdown(self, timeout: float = 5.0) -> None:
        """Annulla tutto, ferma il figlio e chiude il thread (lifespan). Dopo, il manager riparte vuoto."""
        with self._cond:
            stop, thread = self._stop, self._thread
            stop.set()
            now = self._clock()
            for job in list(self._jobs.values()):
                if job.finished_at is None:
                    self._request_cancel(job, "shutdown", now)
            self._cond.notify_all()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
            if thread.is_alive():                    # runner thread in pieno calcolo: non si interrompe
                logger.warning("Calcoli in background: il thread non si è fermato entro %.0f s", timeout)
        with self._cond:
            current = self._current
            if current is not None and current.proc is not None and current.proc.poll() is None:
                _stop_process(current.proc)
            self._jobs.clear()
            self._queue.clear()
            if thread is None or not thread.is_alive():
                self._current = None
            self._thread = None
            self._stop = threading.Event()

    # ------------------------------------------------------------------ interni
    def _waiting(self) -> int:
        current = self._current
        return len(self._queue) + (1 if current is not None and current.status == "queued" else 0)

    def _position(self, job: Job) -> int | None:
        if job.status != "queued":
            return None
        if job is self._current:
            return 0
        offset = 1 if self._current is not None and self._current.status == "queued" else 0
        try:
            return self._queue.index(job) + offset
        except ValueError:
            return None

    def _elapsed(self, job: Job, now: float) -> float | None:
        if job.started_at is None:
            return None
        end = job.finished_at if job.finished_at is not None else now
        return round(max(end - job.started_at, 0.0), 3)

    def _expired(self, job: Job) -> bool:
        return job.started_at is not None and self._clock() - job.started_at > self.timeout_seconds

    def _view(self, job: Job, now: float, decode: bool = True) -> dict:
        expires = job.finished_at + self.result_ttl_seconds if job.finished_at is not None else None
        return {"id": job.id, "kind": job.kind, "status": job.status, "phase": job.phase,
                "queue_position": self._position(job), "created_at": _iso(job.created_at),
                "started_at": _iso(job.started_at), "finished_at": _iso(job.finished_at),
                "elapsed_seconds": self._elapsed(job, now), "timeout_seconds": self.timeout_seconds,
                "progress": dict(job.progress) if job.progress else None,
                "error": dict(job.error) if job.error else None,
                "result": json.loads(job.result_json) if decode and job.result_json is not None else job.result,
                "expires_at": _iso(expires), "poll_after_seconds": POLL_AFTER_SECONDS}

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, args=(self._stop,), name="qts-jobs", daemon=True)
            self._thread.start()

    def _request_cancel(self, job: Job, reason: str, now: float) -> None:
        """Segna l'annullamento; un lavoro che non ha ancora il posto (in coda o in attesa) finisce subito."""
        if job.cancel_event.is_set():
            return
        job.cancel_reason = reason
        job.cancel_event.set()
        if job.status == "queued":
            if job in self._queue:
                self._queue.remove(job)
            self._finish_cancelled(job, now)

    def _finish_cancelled(self, job: Job, now: float) -> None:
        error = None
        if job.cancel_reason == "abandoned":
            error = {"status_code": 410, "detail": abandoned_detail(self.abandon_seconds)}
        self._finish(job, "cancelled", error=error, now=now)

    def _finish(self, job: Job, status: str, *, error: dict | None = None, result=None,
                now: float | None = None) -> None:
        """Chiude il lavoro (sotto `_cond`); una seconda chiamata non cambia nulla."""
        if job.finished_at is not None:
            return
        job.status, job.phase, job.error, job.result = status, None, error, result
        job.finished_at = self._clock() if now is None else now
        job.done_event.set()
        elapsed = self._elapsed(job, job.finished_at)
        outcome = status if error is None else f"{status} {error['status_code']}"
        logger.info("Calcolo %s (%s) finito: %s%s", short_id(job.id), job.kind, outcome,
                    "" if elapsed is None else f" in {elapsed:.1f} s")
        self._cond.notify_all()

    def _sweep(self, now: float) -> None:
        """Sotto `_cond`: abbandono dei lavori non interrogati, scadenza dei finiti, tetto dei finiti."""
        for job in list(self._jobs.values()):
            if job.finished_at is None:
                if now - job.last_seen > self.abandon_seconds and not job.cancel_event.is_set():
                    logger.warning("Calcolo %s (%s) annullato: nessuna richiesta di stato da %d s",
                                   short_id(job.id), job.kind, self.abandon_seconds)
                    self._request_cancel(job, "abandoned", now)
            elif now - job.finished_at > self.result_ttl_seconds:
                del self._jobs[job.id]
        finished = sorted((j for j in self._jobs.values() if j.finished_at is not None), key=lambda j: j.finished_at)
        for job in finished[:max(len(finished) - self.keep_finished, 0)]:
            del self._jobs[job.id]

    # ------------------------------------------------------------------ il thread
    def _loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            with self._cond:
                self._sweep(self._clock())
                if not self._queue:
                    self._cond.wait(self.poll_seconds)
                    continue
                job = self._queue.popleft()
                self._current = job
                job.phase = "waiting"
            try:
                self._process(job, stop)
            except Exception:                     # pragma: no cover - un bug non deve fermare la coda
                logger.exception("Calcolo %s (%s): errore interno dei calcoli in background",
                                 short_id(job.id), job.kind)
                with self._cond:
                    self._finish(job, "failed", error={"status_code": 502, "detail": crash_detail("interno")})
            finally:
                with self._cond:
                    if self._current is job:
                        self._current = None

    def _stopping(self, job: Job, stop: threading.Event) -> bool:
        return stop.is_set() or job.cancel_event.is_set() or job.finished_at is not None

    def _wait_gate(self, job: Job, stop: threading.Event) -> bool:
        """Prende il posto degli studi; False se il lavoro è stato annullato nel frattempo."""
        while True:
            if self._stopping(job, stop):
                return False
            if self.gate is None or self.gate.acquire(timeout=self.poll_seconds):
                with self._cond:
                    if job.finished_at is None and not job.cancel_event.is_set() and not stop.is_set():
                        return True
                if self.gate is not None:
                    self.gate.release()
                return False
            with self._cond:
                self._sweep(self._clock())

    def _process(self, job: Job, stop: threading.Event) -> None:
        if not self._wait_gate(job, stop):
            with self._cond:
                self._finish_cancelled(job, self._clock())
            return
        try:
            with self._cond:
                job.status, job.phase, job.started_at = "running", "loading", self._clock()
            logger.info("Calcolo %s (%s) iniziato", short_id(job.id), job.kind)
            self._run(job, stop)
        finally:
            if self.gate is not None:
                self.gate.release()

    def _stop_outcome(self, job: Job) -> None:
        """Annullato o scaduto: chiude il lavoro con l'esito giusto (sotto `_cond`)."""
        if job.cancel_event.is_set():
            self._finish_cancelled(job, self._clock())
        else:
            logger.warning("Calcolo %s (%s) interrotto: superati %d s", short_id(job.id), job.kind,
                           self.timeout_seconds)
            self._finish(job, "failed", error={"status_code": 504, "detail": timeout_detail(self.timeout_seconds)})

    def _fail(self, job: Job, exc: BaseException) -> None:
        code, detail = error_for(exc, job.spec.what)
        if code == 502:
            logger.error("%s non riuscito [calcolo %s]", job.spec.what, short_id(job.id), exc_info=exc)
        with self._cond:
            self._finish(job, "failed", error={"status_code": code, "detail": detail})

    def _run(self, job: Job, stop: threading.Event) -> None:
        ctx = JobContext(self, job)
        try:
            args, kwargs = job.spec.load(ctx)
        except JobStopped:
            with self._cond:
                self._stop_outcome(job)
            return
        except Exception as exc:  # noqa: BLE001 — stesso trattamento di main.run_job
            self._fail(job, exc)
            return
        with self._cond:
            if self._stopping(job, stop) or self._expired(job):
                if job.finished_at is None:
                    self._stop_outcome(job)
                return
            job.phase = "computing"
        payload = {"func": job.spec.func, "args": tuple(args), "kwargs": dict(kwargs), "what": job.spec.what}
        if self.runner == "thread":
            from web.job_worker import execute

            reply = execute(payload, extra_allowed=self.extra_funcs)
        else:
            reply = self._run_child(job, payload, stop)
            if reply is None:                     # annullato, scaduto o figlio senza risposta: già chiuso
                return
        for text in reply.get("log") or ():
            logger.error("%s [calcolo %s]\n%s", job.spec.what, short_id(job.id), text)
        with self._cond:
            if job.finished_at is not None:       # runner thread: annullato durante il calcolo, si scarta
                return
            if job.cancel_event.is_set():
                self._finish_cancelled(job, self._clock())
                return
        if not reply.get("ok"):
            with self._cond:
                self._finish(job, "failed", error={"status_code": reply["status_code"], "detail": reply["detail"]})
            return
        result, encoded = reply["result"], None
        try:
            if job.spec.finish is not None:
                result = job.spec.finish(result)
        except Exception as exc:  # noqa: BLE001
            self._fail(job, exc)
            return
        if self.encode_result is not None:
            try:
                encoded, result = self.encode_result(result), None
            except Exception as exc:  # noqa: BLE001 — un NaN o un tipo strano è un difetto del server: 502, mai 422
                logger.error("%s: risultato non convertibile in JSON [calcolo %s]", job.spec.what,
                             short_id(job.id), exc_info=exc)
                with self._cond:
                    self._finish(job, "failed", error={"status_code": 502,
                                                       "detail": encode_detail(job.spec.what, exc)})
                return
        with self._cond:
            job.result_json = encoded
            self._finish(job, "done", result=result)

    def _child_env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}
        env.update(CHILD_ENV)
        env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        from web.job_worker import EXTRA_FUNCS_ENV, PARENT_PID_ENV

        env.pop(EXTRA_FUNCS_ENV, None)
        env[PARENT_PID_ENV] = str(os.getpid())
        if self.extra_funcs:
            env[EXTRA_FUNCS_ENV] = ",".join(self.extra_funcs)
        return env

    def _run_child(self, job: Job, payload: dict, stop: threading.Event) -> dict | None:
        """Esegue il payload in `python -m web.job_worker`; None se il lavoro è già stato chiuso qui."""
        data = pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL)
        # Su POSIX in una sessione sua: il Ctrl-C del terminale (SIGINT al gruppo) non arriva al figlio, che
        # comunque lo ignora; lo ferma il padre con SIGTERM/SIGKILL e, se il padre muore, esce da solo.
        proc = subprocess.Popen([sys.executable, "-m", "web.job_worker"], cwd=str(ROOT), env=self._child_env(),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=os.name == "posix")
        with self._cond:
            job.proc = proc
        out: list[bytes] = []
        err = bytearray()

        def write() -> None:
            try:
                proc.stdin.write(data)
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

        def read_out() -> None:
            out.append(proc.stdout.read())

        def read_err() -> None:
            for chunk in iter(lambda: proc.stderr.read(4096), b""):
                err.extend(chunk)
                del err[:-STDERR_TAIL]

        threads = [threading.Thread(target=f, name=f"qts-jobs-{f.__name__}", daemon=True)
                   for f in (write, read_out, read_err)]
        for t in threads:
            t.start()
        stopped = False
        while proc.poll() is None:
            if self._stopping(job, stop) or self._expired(job):
                stopped = True
                _stop_process(proc)
                break
            job.cancel_event.wait(self.poll_seconds)
            with self._cond:
                self._sweep(self._clock())
        for t in threads:
            t.join(5)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                pipe.close()
            except (OSError, ValueError):         # pragma: no cover - già chiusa
                pass
        with self._cond:
            job.proc = None                       # niente riferimenti al processo finito nei lavori tenuti
        tail = bytes(err).decode("utf-8", "replace").strip()
        code = proc.returncode
        if stopped:
            logger.warning("Calcolo %s (%s): processo figlio fermato (codice %s)", short_id(job.id), job.kind, code)
            with self._cond:
                if job.finished_at is None:
                    self._stop_outcome(job)
            return None
        try:
            reply = pickle.loads(out[0]) if out and out[0] else None
        except Exception:  # noqa: BLE001 — risposta troncata o illeggibile
            reply = None
        if not isinstance(reply, dict) or "ok" not in reply:
            logger.warning("Calcolo %s (%s): processo figlio uscito con codice %s senza risposta; stderr: %s",
                           short_id(job.id), job.kind, code, tail[-STDERR_TAIL:] or "(vuoto)")
            detail = garbled_detail(code) if code == 0 else crash_detail(code)
            with self._cond:
                self._finish(job, "failed", error={"status_code": 502, "detail": detail})
            return None
        if code != 0:
            logger.warning("Calcolo %s (%s): processo figlio uscito con codice %s; stderr: %s",
                           short_id(job.id), job.kind, code, tail[-STDERR_TAIL:] or "(vuoto)")
        return reply


def _dumps(value) -> str:
    """JSON come la risposta di FastAPI (starlette JSONResponse): UTF-8, niente NaN, separatori compatti."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":"))


def _stop_process(proc: subprocess.Popen) -> None:
    """SIGTERM, poi SIGKILL dopo `KILL_GRACE_SECONDS`; aspetta sempre la fine (niente zombie)."""
    try:
        proc.terminate()
        try:
            proc.wait(KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    except OSError:                               # pragma: no cover - già finito
        pass
