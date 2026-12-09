"""
Funzioni di prova per i calcoli in background (tests/test_jobs.py, voce 22).

Il processo figlio (`python -m web.job_worker`) le esegue solo se il JobManager dei test le
aggiunge all'elenco delle funzioni ammesse (`extra_funcs`): in produzione non sono ammesse.
"""

from __future__ import annotations

import os
import time

NAMES = ("add", "sleep", "crash", "env", "fail_value", "fail_runtime")
FUNCS = tuple(f"tests.job_helpers:{name}" for name in NAMES)


def add(a, b):
    return {"sum": a + b}


def sleep(seconds: float):
    time.sleep(seconds)
    return {"slept": seconds}


def crash(code: int):
    os._exit(code)


def env():
    """Variabili e priorità viste dal figlio (nice = None dove os.nice non c'è, come su Windows)."""
    keys = ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
            "PYTHONDONTWRITEBYTECODE", "CONTROL_API_KEY", "STANDBY_PRIMARY_URL")
    return {"env": {k: os.environ.get(k) for k in keys},
            "nice": os.nice(0) if hasattr(os, "nice") else None, "pid": os.getpid()}


def fail_value(text: str):
    raise ValueError(text)


def fail_runtime(text: str):
    raise RuntimeError(text)
