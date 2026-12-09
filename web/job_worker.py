"""
web/job_worker.py
=================
Processo figlio dei calcoli in background (voce 22, contratto I16): `python -m web.job_worker`.

Solo server: NON è in `PY_FILES`. Il padre (`web.jobs.JobManager`) scrive su stdin un payload
pickle `{"func": "modulo:nome", "args", "kwargs", "what"}` e legge da stdout la risposta pickle
`{"ok": True, "result", "log"}` oppure `{"ok": False, "status_code", "detail", "log"}`, con le regole
d'errore di `main.run_job` (`web.jobs.error_for`). `log` porta i traceback degli errori inattesi, che
il padre scrive nel suo log (lo stderr del figlio finisce nel log solo se il figlio muore).

Il nome della funzione non arriva mai dalla richiesta HTTP (il padre mappa `kind` → funzione); qui si
ricontrolla comunque l'elenco fisso `ALLOWED_FUNCS`, per difesa in profondità. I test aggiungono le loro
funzioni di prova con la variabile `QTS_JOBS_EXTRA_FUNCS`, che il padre imposta solo se gliele passano.

La risposta va su una copia del descrittore 1, che durante il calcolo punta allo stderr: una `print` o
una scrittura in C di una libreria non sporca la risposta.
"""

from __future__ import annotations

import contextvars
import importlib
import os
import pickle
import signal
import sys
import threading
import time
import traceback

from web.jobs import error_for

ALLOWED_FUNCS = frozenset({
    "web.report:backtest_response",
    "strategy.research:cost_sensitivity",
    "web.studies:run_holdout",
    "web.studies:run_monte_carlo",
    "web.studies:run_signal_study",
    "web.studies:run_grid",
    "web.job_worker:run_multi_preloaded",
})
EXTRA_FUNCS_ENV = "QTS_JOBS_EXTRA_FUNCS"
PARENT_PID_ENV = "QTS_JOBS_PARENT_PID"
REFUSED_DETAIL = "Funzione non ammessa nei calcoli in background: {func!r}"

_LOG: contextvars.ContextVar[list | None] = contextvars.ContextVar("qts_job_log", default=None)


class PreloadedError(ValueError):
    """
    Errore di un simbolo già caricato (e già registrato) dal padre, con il testo finale della riga
    (`studies._error_text`). È un ValueError: `run_multi` ne ripete il testo così com'è e non lo
    registra una seconda volta.
    """


def preloaded_error(exc: BaseException) -> PreloadedError:
    """Il testo della riga per un simbolo che il padre non è riuscito a caricare (picklable sempre)."""
    from web.studies import _error_text

    return PreloadedError(_error_text(exc))


def run_multi_preloaded(params, options: dict, frames: dict) -> dict:
    """
    `studies.run_multi` con i dati già caricati dal padre: `frames` = {simbolo: (dati, barre per anno,
    fonte) oppure PreloadedError}. Gli errori inattesi del calcolo finiscono nel log come nella GET.
    """
    from web.studies import run_multi

    def load(symbol: str):
        entry = frames[symbol]
        if isinstance(entry, BaseException):
            raise entry
        return entry

    def on_error(symbol: str, exc: Exception) -> None:
        log = _LOG.get()
        if log is not None:
            log.append(f"Backtest su più simboli: {symbol} non riuscito\n{traceback.format_exc()}")

    return run_multi(params, options, load, on_error=on_error)


def execute(payload: dict, extra_allowed=()) -> dict:
    """Esegue il payload in questo processo (runner `thread`, o `main()` nel figlio) e restituisce la risposta."""
    log: list[str] = []
    func = payload.get("func")
    what = str(payload.get("what") or "Calcolo")
    if func not in ALLOWED_FUNCS and func not in set(extra_allowed):
        return {"ok": False, "status_code": 502, "detail": REFUSED_DETAIL.format(func=func), "log": log}
    token = _LOG.set(log)
    try:
        module, _, name = func.partition(":")
        fn = getattr(importlib.import_module(module), name)
        result = fn(*payload.get("args", ()), **payload.get("kwargs", {}))
        return {"ok": True, "result": result, "log": log}
    except Exception as exc:  # noqa: BLE001 — stesse regole di main.run_job
        code, detail = error_for(exc, what)
        if code == 502:
            log.append(f"{what} non riuscito\n{traceback.format_exc()}")
        return {"ok": False, "status_code": code, "detail": detail, "log": log}
    finally:
        _LOG.reset(token)


WATCH_OS_NAME = os.name                  # sostituibile nei test per simulare Windows


def _alive(pid: int) -> bool:
    """Il processo `pid` esiste? (solo POSIX: su Windows os.kill(pid, 0) lo terminerebbe)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:                # esiste, ma di un altro utente
        return True
    except OSError:
        return False
    return True


def _watch_reference(expected: int | None, start: int, alive=_alive) -> int:
    """
    Il pid da sorvegliare. `expected` è il pid scritto dal padre (QTS_JOBS_PARENT_PID), `start` il padre
    diretto all'avvio. Di norma coincidono. Se il padre era già morto all'avvio (`expected` non esiste più)
    si sorveglia `expected`, e il figlio esce subito. Se c'è un lanciatore intermedio vivo (per esempio uno
    shim che rilancia l'interprete) si sorveglia il padre diretto, che altrimenti farebbe uscire il figlio
    a ogni lavoro.
    """
    if expected is None:
        return start
    if start != expected and alive(expected):
        return start
    return expected


def _watch_parent(parent: int, every: float = 1.0) -> None:
    """Se il padre muore (SIGKILL, OOM) il figlio non resta orfano a consumare CPU: esce da solo."""
    while True:
        if os.getppid() != parent:
            os._exit(1)
        time.sleep(every)


def _start_parent_watch(os_name: str | None = None) -> threading.Thread | None:
    """
    Avvia la sorveglianza del padre solo su POSIX. Su Windows `getppid()` non cambia quando il padre muore
    e, in un venv, il padre diretto è il redirector `Scripts\\python.exe`, non il server: il controllo
    farebbe uscire il figlio a ogni lavoro (502). Lì il figlio lo ferma il padre (terminate/kill).
    """
    if (os_name or WATCH_OS_NAME) != "posix":
        return None
    try:
        expected = int(os.environ.get(PARENT_PID_ENV, ""))
    except ValueError:
        expected = None
    parent = _watch_reference(expected, os.getppid())
    thread = threading.Thread(target=_watch_parent, args=(parent,), name="qts-job-parent", daemon=True)
    thread.start()
    return thread


def main() -> int:
    # Ctrl-C (o un SIGINT al gruppo) non deve uccidere il calcolo con un traceback: lo ferma il padre,
    # che chiude il lavoro come annullato (lifespan → JobManager.shutdown).
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    _start_parent_watch()
    try:
        os.nice(10)                       # dopo il bot e gli altri progetti sulle 2 OCPU condivise
    except (AttributeError, OSError):     # Windows o permessi
        pass
    data = sys.stdin.buffer.read()
    # La risposta va su una copia del descrittore 1; poi l'1 diventa lo stderr: una print o una scrittura
    # di una libreria in C durante il calcolo finisce nello stderr e non sporca la risposta pickle.
    sys.stdout.flush()
    answer = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    extra = [f for f in os.environ.get(EXTRA_FUNCS_ENV, "").split(",") if f]
    what = "Calcolo"
    try:
        payload = pickle.loads(data)
        what = str(payload.get("what") or what)
        reply = execute(payload, extra_allowed=extra)
    except Exception as exc:  # noqa: BLE001 — payload illeggibile
        reply = {"ok": False, "status_code": 502, "detail": f"{what} non riuscito: {type(exc).__name__}",
                 "log": [traceback.format_exc()]}
    try:
        blob = pickle.dumps(reply, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception as exc:  # noqa: BLE001 — risultato non serializzabile
        blob = pickle.dumps({"ok": False, "status_code": 502,
                             "detail": f"{what} non riuscito: {type(exc).__name__}: {str(exc)[:200]}",
                             "log": [f"{what} non riuscito\n{traceback.format_exc()}"]})
    answer.write(blob)
    answer.flush()
    answer.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
