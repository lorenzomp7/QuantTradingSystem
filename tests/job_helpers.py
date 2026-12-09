"""
Funzioni di prova per i calcoli in background (tests/test_jobs.py, voce 22).

Il processo figlio (`python -m web.job_worker`) le esegue solo se il JobManager dei test le
aggiunge all'elenco delle funzioni ammesse (`extra_funcs`): in produzione non sono ammesse.
"""

from __future__ import annotations

import os
import time

NAMES = ("add", "sleep", "crash", "env", "fail_value", "fail_runtime", "big", "noisy", "unpicklable", "nan")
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


def big(n: int):
    """Un risultato grande (qualche MB di JSON), come un backtest intraday con curva e trade."""
    return {"values": [i * 0.5 for i in range(n)], "note": "è grande"}


def noisy():
    """Scrive su stdout da Python e dal C (fd 1): la risposta al padre non deve sporcarsi."""
    print("rumore da print")
    os.write(1, b"rumore sul descrittore 1\n")
    return {"ok": True}


def unpicklable():
    """Un risultato che pickle non sa serializzare: il figlio risponde 502 con il nome del calcolo."""
    return {"f": lambda: None}


def nan():
    """Un risultato con NaN: la codifica JSON rigida (allow_nan=False) lo rifiuta."""
    return {"x": float("nan")}
