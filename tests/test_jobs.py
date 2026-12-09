"""
Calcoli in background con stato e annullamento (voce 22, contratto I16 del giro 7).

Le attese hanno sempre una scadenza (`wait_for`), niente sleep fissi; i processi figli si
fermano dentro ogni test (annullamento, scadenza o `shutdown` del manager) e alla fine si
controlla che nessun `web.job_worker` resti in vita.
"""

from __future__ import annotations

import logging
import os
import pickle
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from tests import job_helpers
from web import job_worker
from web import jobs as jobs_mod
from web.jobs import JobManager, JobsFull, JobSpec, error_for

ROOT = Path(__file__).resolve().parent.parent
AUTH = {"X-API-Key": "test-key"}
BASE = {"symbol": "SPY", "period": "5y", "short_window": "10", "long_window": "30"}
GET_PATHS = {"backtest": "/api/backtest", "costs": "/api/backtest/costs", "holdout": "/api/backtest/holdout",
             "monte-carlo": "/api/backtest/monte-carlo", "signal-study": "/api/backtest/signal-study",
             "grid": "/api/backtest/grid", "multi": "/api/backtest/multi"}


# ----------------------------------------------------------------------------- aiuti
class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def wait_for(pred, timeout: float = 30.0, step: float = 0.02, what: str = "condizione"):
    """Attende che `pred()` sia vero, con scadenza: niente sleep fissi."""
    deadline = time.monotonic() + timeout
    while True:
        value = pred()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"tempo scaduto in attesa di: {what}")
        time.sleep(step)


def worker_children() -> list[int]:
    """Processi figli `web.job_worker` ancora in vita (Linux; altrove lista vuota)."""
    task_dir = Path(f"/proc/{os.getpid()}/task")
    if not task_dir.exists():
        return []
    pids = set()
    for task in task_dir.iterdir():
        try:
            pids |= {int(p) for p in (task / "children").read_text().split()}
        except OSError:
            continue
    alive = []
    for pid in pids:
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ")
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            continue
        if b"web.job_worker" in cmd and state != "Z":
            alive.append(pid)
    return alive


def spec(func: str, *args, what: str = "Prova", load=None, finish=None, **kwargs) -> JobSpec:
    return JobSpec(what=what, func=func, load=load or (lambda ctx: (args, kwargs)), finish=finish)


def done(mgr: JobManager, job_id: str, timeout: float = 30.0) -> dict:
    def finished():
        st = mgr.status(job_id)
        return st if st and st["finished_at"] else None
    return wait_for(finished, timeout=timeout, what=f"fine del lavoro {job_id[:6]}")


def blocking_load(event: threading.Event, started: threading.Event | None = None, result=((1, 2), {})):
    def load(ctx):
        if started is not None:
            started.set()
        assert event.wait(30), "evento di prova mai arrivato"
        return result
    return load


@pytest.fixture
def mgr_factory():
    made = []

    def make(**kwargs) -> JobManager:
        kwargs.setdefault("runner", "thread")
        kwargs.setdefault("gate", threading.Lock())
        kwargs.setdefault("extra_funcs", job_helpers.FUNCS)
        kwargs.setdefault("poll_seconds", 0.02)
        mgr = JobManager(**kwargs)
        made.append(mgr)
        return mgr

    yield make
    for mgr in made:
        mgr.shutdown()
    assert wait_for(lambda: not worker_children(), timeout=10, what="nessun figlio in vita") or True


@pytest.fixture
def api_jobs(monkeypatch):
    """main.jobs sostituito da un manager `thread` (o quello chiesto) con lo stesso posto degli studi."""
    import main

    made = []

    def make(**kwargs) -> JobManager:
        kwargs.setdefault("runner", "thread")
        kwargs.setdefault("gate", main._STUDY_GATE)
        kwargs.setdefault("extra_funcs", job_helpers.FUNCS)
        kwargs.setdefault("poll_seconds", 0.02)
        mgr = JobManager(**kwargs)
        monkeypatch.setattr(main, "jobs", mgr)
        made.append(mgr)
        return mgr

    yield make
    for mgr in made:
        mgr.shutdown()
    assert not main._STUDY_GATE.locked()
    assert not worker_children()


def post_job(client, kind: str, params: dict, headers=None):
    return client.post("/api/jobs", params={"kind": kind, **params}, headers=headers or {})


def poll_done(client, job_id: str, timeout: float = 60.0) -> dict:
    def ready():
        body = client.get(f"/api/jobs/{job_id}").json()
        return body if body.get("status") in ("done", "failed", "cancelled") else None
    return wait_for(ready, timeout=timeout, what="fine del lavoro via API")


# ---------------------------------------------------------------- JobManager (thread)
def test_job_goes_from_queued_to_done_with_its_result(mgr_factory):
    mgr = mgr_factory()
    view = mgr.submit("backtest", spec("tests.job_helpers:add", 2, 3))
    assert tuple(view) == jobs_mod.SUBMIT_KEYS
    assert view["status"] == "queued" and view["queue_position"] == 0 and view["kind"] == "backtest"
    assert view["status_url"] == f"/api/jobs/{view['id']}" and view["cancel_url"] == f"/api/jobs/{view['id']}/cancel"
    assert view["poll_after_seconds"] == 1 and view["timeout_seconds"] == 120
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", view["created_at"])
    st = done(mgr, view["id"])
    assert tuple(st) == jobs_mod.STATUS_KEYS
    assert st["status"] == "done" and st["result"] == {"sum": 5} and st["error"] is None and st["phase"] is None
    assert st["started_at"] and st["expires_at"] and st["elapsed_seconds"] >= 0 and st["queue_position"] is None


def test_fifo_order_and_queue_position(mgr_factory):
    mgr = mgr_factory()
    release, started = threading.Event(), threading.Event()
    order = []

    def recording(tag):
        def load(ctx):
            order.append(tag)
            return (1, 1), {}
        return load

    first = mgr.submit("holdout", spec("tests.job_helpers:add", load=blocking_load(release, started)))
    assert started.wait(10)
    second = mgr.submit("grid", spec("tests.job_helpers:add", load=recording("b")))
    third = mgr.submit("multi", spec("tests.job_helpers:add", load=recording("c")))
    assert second["queue_position"] == 0 and third["queue_position"] == 1
    st = mgr.status(first["id"])
    assert st["status"] == "running" and st["phase"] == "loading" and st["queue_position"] is None
    assert mgr.status(third["id"])["queue_position"] == 1 and mgr.waiting() == 2
    release.set()
    for view in (first, second, third):
        assert done(mgr, view["id"])["status"] == "done"
    assert order == ["b", "c"] and mgr.waiting() == 0


def test_queue_full_raises_jobs_full(mgr_factory):
    mgr = mgr_factory(max_queued=1)
    release, started = threading.Event(), threading.Event()
    mgr.submit("holdout", spec("tests.job_helpers:add", load=blocking_load(release, started)))
    assert started.wait(10)
    mgr.submit("grid", spec("tests.job_helpers:add", 1, 1))
    with pytest.raises(JobsFull) as exc:
        mgr.submit("grid", spec("tests.job_helpers:add", 1, 1))
    assert str(exc.value) == jobs_mod.full_detail(1) == \
        "Coda dei calcoli piena (uno in corso e 1 in attesa): riprova tra qualche secondo."
    release.set()


def test_finished_jobs_expire_after_the_ttl(mgr_factory):
    clock = FakeClock()
    mgr = mgr_factory(clock=clock)
    view = mgr.submit("backtest", spec("tests.job_helpers:add", 1, 2))
    st = done(mgr, view["id"])
    assert st["expires_at"] == jobs_mod._iso(clock.t + 600)
    clock.advance(599)
    assert mgr.status(view["id"])["status"] == "done"
    clock.advance(2)
    assert mgr.status(view["id"]) is None


def test_only_the_last_finished_jobs_are_kept(mgr_factory):
    mgr = mgr_factory(max_queued=10)
    ids = [mgr.submit("backtest", spec("tests.job_helpers:add", i, 0))["id"] for i in range(jobs_mod.KEEP_FINISHED + 1)]
    for job_id in ids[1:]:
        wait_for(lambda j=job_id: mgr._jobs.get(j) is None or mgr._jobs[j].finished_at, what="fine")
    assert mgr.status(ids[0]) is None
    assert [mgr.status(j)["result"]["sum"] for j in ids[1:]] == list(range(1, jobs_mod.KEEP_FINISHED + 1))


def test_ids_are_22_urlsafe_characters_and_all_different(mgr_factory):
    mgr = mgr_factory(max_queued=10)
    ids = {mgr.submit("backtest", spec("tests.job_helpers:add", 1, 1))["id"] for _ in range(8)}
    assert len(ids) == 8 and all(re.fullmatch(jobs_mod.ID_PATTERN, i) for i in ids)
    assert mgr.status("x" * 22) is None and mgr.status("../../etc") is None and mgr.cancel("nope") is None


def test_function_outside_the_allowed_list_is_refused_by_the_parent(mgr_factory):
    mgr = mgr_factory()
    with pytest.raises(ValueError, match="non ammessa"):
        mgr.submit("backtest", spec("os:getcwd"))
    with pytest.raises(ValueError, match="non ammessa"):
        mgr_factory(extra_funcs=()).submit("backtest", spec("tests.job_helpers:add", 1, 1))


def test_function_outside_the_allowed_list_is_refused_by_the_child():
    reply = job_worker.execute({"func": "os:getcwd", "args": (), "kwargs": {}, "what": "Prova"})
    assert reply["ok"] is False and reply["status_code"] == 502 and "non ammessa" in reply["detail"]
    payload = pickle.dumps({"func": "tests.job_helpers:add", "args": (1, 2), "kwargs": {}, "what": "Prova"})
    env = {k: v for k, v in os.environ.items() if k != job_worker.EXTRA_FUNCS_ENV}
    out = subprocess.run([sys.executable, "-m", "web.job_worker"], input=payload, capture_output=True,
                         cwd=ROOT, env=env, timeout=60, check=False)
    reply = pickle.loads(out.stdout)
    assert out.returncode == 0 and reply["ok"] is False and "non ammessa" in reply["detail"]


def test_value_error_and_unexpected_error_texts_match_run_job(mgr_factory, caplog):
    mgr = mgr_factory()
    bad = done(mgr, mgr.submit("holdout", spec("tests.job_helpers:fail_value", "train_frac fuori dai limiti",
                                               what="Studio holdout"))["id"])
    assert bad["status"] == "failed" and bad["error"] == {"status_code": 422, "detail": "train_frac fuori dai limiti"}
    with caplog.at_level(logging.ERROR):
        boom = done(mgr, mgr.submit("grid", spec("tests.job_helpers:fail_runtime", "x" * 300, what="Griglia"))["id"])
    assert boom["error"] == {"status_code": 502, "detail": "Griglia non riuscito: RuntimeError: " + "x" * 200}
    assert any("Traceback" in r.getMessage() and "RuntimeError" in r.getMessage() for r in caplog.records)


def test_error_for_has_the_rules_of_run_job():
    assert error_for(ValueError("dati corti"), "Backtest") == (422, "dati corti")
    assert error_for(HTTPException(status_code=404, detail="dataset sparito"), "Backtest") == (404, "dataset sparito")
    assert error_for(KeyError("k" * 300), "Monte Carlo") == \
        (502, "Monte Carlo non riuscito: KeyError: " + str(KeyError("k" * 300))[:200])


def test_load_errors_have_the_texts_of_the_get(mgr_factory):
    mgr = mgr_factory()

    def gone(ctx):
        raise HTTPException(status_code=404, detail="Dataset non disponibile")

    st = done(mgr, mgr.submit("backtest", spec("tests.job_helpers:add", load=gone, what="Backtest"))["id"])
    assert st["status"] == "failed" and st["error"] == {"status_code": 404, "detail": "Dataset non disponibile"}


def test_cancel_is_idempotent_and_a_queued_job_never_starts(mgr_factory):
    mgr = mgr_factory()
    release, started = threading.Event(), threading.Event()
    ran = []
    first = mgr.submit("holdout", spec("tests.job_helpers:add", load=blocking_load(release, started)))
    assert started.wait(10)
    second = mgr.submit("grid", spec("tests.job_helpers:add", load=lambda ctx: ran.append(1) or ((1, 1), {})))
    out = mgr.cancel(second["id"])
    assert tuple(out) == jobs_mod.CANCEL_KEYS and out == {"id": second["id"], "status": "cancelled", "cancelled": True}
    assert mgr.cancel(second["id"]) == {"id": second["id"], "status": "cancelled", "cancelled": False}
    release.set()
    assert done(mgr, first["id"])["status"] == "done"
    assert mgr.cancel(first["id"]) == {"id": first["id"], "status": "done", "cancelled": False}
    st = mgr.status(second["id"])
    assert st["status"] == "cancelled" and st["error"] is None and st["started_at"] is None and ran == []


def test_cancel_while_waiting_for_the_gate(mgr_factory):
    gate = threading.Lock()
    mgr = mgr_factory(gate=gate)
    assert gate.acquire(blocking=False)
    try:
        view = mgr.submit("holdout", spec("tests.job_helpers:add", 1, 1))
        wait_for(lambda: mgr.status(view["id"])["phase"] == "waiting", what="fase waiting")
        st = mgr.status(view["id"])
        assert st["status"] == "queued" and st["queue_position"] == 0 and mgr.waiting() == 1
        assert mgr.cancel(view["id"])["cancelled"] is True
        assert done(mgr, view["id"])["status"] == "cancelled"
    finally:
        gate.release()
    assert mgr.waiting() == 0


def test_unpolled_jobs_are_abandoned_with_410(mgr_factory):
    clock = FakeClock()
    gate = threading.Lock()
    mgr = mgr_factory(clock=clock, gate=gate)
    assert gate.acquire(blocking=False)
    try:
        first = mgr.submit("holdout", spec("tests.job_helpers:add", 1, 1))
        second = mgr.submit("grid", spec("tests.job_helpers:add", 1, 1))
        wait_for(lambda: mgr.status(first["id"])["phase"] == "waiting", what="fase waiting")
        clock.advance(100)
        assert mgr.status(first["id"])["status"] == "queued"      # interrogato: resta
        clock.advance(30)                                          # second: 130 s senza interrogazioni
        st = mgr.status(second["id"])
        assert st["status"] == "cancelled" and st["error"] == {"status_code": 410,
                                                               "detail": jobs_mod.abandoned_detail(120)}
        assert st["error"]["detail"] == "Annullato: nessuno ha chiesto lo stato del calcolo per 120 s."
        clock.advance(121)
        st = done(mgr, first["id"])
        assert st["status"] == "cancelled" and st["error"]["status_code"] == 410
    finally:
        gate.release()


def test_multi_progress_is_reported_during_loading(mgr_factory):
    mgr = mgr_factory()
    step = threading.Event()
    seen = threading.Event()

    def load(ctx):
        ctx.progress(1, 3)
        seen.set()
        assert step.wait(10)
        ctx.progress(3, 3)
        return (1, 1), {}

    view = mgr.submit("multi", spec("tests.job_helpers:add", load=load))
    assert seen.wait(10)
    assert mgr.status(view["id"])["progress"] == {"done": 1, "total": 3, "unit": "simboli"}
    step.set()
    assert done(mgr, view["id"])["progress"] == {"done": 3, "total": 3, "unit": "simboli"}


def test_stats_have_exact_keys_and_no_ids(mgr_factory):
    mgr = mgr_factory()
    stats = mgr.stats()
    assert tuple(stats) == jobs_mod.STATS_KEYS
    assert stats == {"enabled": True, "runner": "thread", "running": False, "queued": 0, "max_queued": 3,
                     "timeout_seconds": 120, "result_ttl_seconds": 600}


def test_shutdown_restarts_cleanly(mgr_factory):
    mgr = mgr_factory()
    first = mgr.submit("backtest", spec("tests.job_helpers:add", 1, 1))
    done(mgr, first["id"])
    mgr.shutdown()
    assert mgr.status(first["id"]) is None
    assert done(mgr, mgr.submit("backtest", spec("tests.job_helpers:add", 2, 2))["id"])["result"] == {"sum": 4}


def test_runner_and_limits_are_checked():
    with pytest.raises(ValueError):
        JobManager(runner="fork")
    with pytest.raises(ValueError):
        JobManager(max_queued=-1)
    with pytest.raises(ValueError):
        JobManager(timeout_seconds=0)


# ------------------------------------------------------------- runner `process`
def _proc_of(mgr: JobManager, job_id: str):
    return wait_for(lambda: getattr(mgr._jobs[job_id], "proc", None), timeout=30, what="processo figlio")


def test_process_cancel_stops_the_child_and_frees_the_gate(mgr_factory):
    gate = threading.Lock()
    mgr = mgr_factory(runner="process", gate=gate)
    view = mgr.submit("holdout", spec("tests.job_helpers:sleep", 30))
    proc = _proc_of(mgr, view["id"])
    wait_for(lambda: mgr.status(view["id"])["phase"] == "computing", what="fase computing")
    t0 = time.monotonic()
    out = mgr.cancel(view["id"])
    assert out["cancelled"] is True and out["status"] == "cancelled"
    wait_for(lambda: proc.returncode is not None, timeout=3, what="figlio terminato")
    assert time.monotonic() - t0 < 3
    assert done(mgr, view["id"])["error"] is None
    wait_for(lambda: not gate.locked(), timeout=3, what="posto libero")
    assert proc.pid not in worker_children()


def test_process_timeout_gives_504_and_kills_the_child(mgr_factory):
    mgr = mgr_factory(runner="process", timeout_seconds=1)
    view = mgr.submit("grid", spec("tests.job_helpers:sleep", 30))
    proc = _proc_of(mgr, view["id"])
    st = done(mgr, view["id"], timeout=15)
    assert st["status"] == "failed" and st["error"] == {"status_code": 504, "detail": jobs_mod.timeout_detail(1)}
    assert st["error"]["detail"] == "Tempo scaduto: il calcolo ha superato 1 s ed è stato interrotto."
    assert proc.returncode is not None


def test_process_crash_gives_502_with_the_exit_code(mgr_factory, caplog):
    mgr = mgr_factory(runner="process")
    with caplog.at_level(logging.WARNING):
        st = done(mgr, mgr.submit("grid", spec("tests.job_helpers:crash", 3))["id"])
    assert st["status"] == "failed" and st["error"] == {"status_code": 502, "detail": jobs_mod.crash_detail(3)}
    assert "codice 3" in st["error"]["detail"]
    assert any(r.levelno == logging.WARNING and "codice 3" in r.getMessage() for r in caplog.records)


def test_process_value_error_gives_422(mgr_factory):
    mgr = mgr_factory(runner="process")
    st = done(mgr, mgr.submit("holdout", spec("tests.job_helpers:fail_value", "n deve essere tra 1 e 2000"))["id"])
    assert st["error"] == {"status_code": 422, "detail": "n deve essere tra 1 e 2000"}


def test_process_child_has_one_blas_thread_low_priority_and_no_secrets(mgr_factory, monkeypatch):
    monkeypatch.setenv("STANDBY_PRIMARY_URL", "http://vm.invalid/health")
    mgr = mgr_factory(runner="process")
    st = done(mgr, mgr.submit("backtest", spec("tests.job_helpers:env"))["id"])
    seen = st["result"]
    assert all(seen["env"][k] == "1" for k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
                                               "NUMEXPR_NUM_THREADS", "PYTHONDONTWRITEBYTECODE"))
    assert seen["env"]["CONTROL_API_KEY"] is None and seen["env"]["STANDBY_PRIMARY_URL"] is None
    assert seen["pid"] != os.getpid()
    if hasattr(os, "nice"):
        assert seen["nice"] >= 10


# ------------------------------------------------------------------------ config
JOB_ENV = ("JOBS_ENABLED", "JOBS_RUNNER", "JOB_TIMEOUT_SECONDS", "JOBS_MAX_QUEUED", "JOBS_REQUIRE_API_KEY")


def test_settings_defaults_are_the_production_values(monkeypatch):
    import config

    for name in JOB_ENV:
        monkeypatch.setenv(name, "")
    s = config.Settings()
    assert (s.jobs_enabled, s.jobs_runner, s.job_timeout_seconds, s.jobs_max_queued, s.jobs_require_api_key) == \
        (True, "process", 120, 3, False)
    for name in JOB_ENV:
        monkeypatch.delenv(name)
    s = config.Settings()
    assert (s.jobs_enabled, s.jobs_runner, s.job_timeout_seconds, s.jobs_max_queued, s.jobs_require_api_key) == \
        (True, "process", 120, 3, False)


@pytest.mark.parametrize(("name", "value"), [
    ("JOBS_RUNNER", "fork"), ("JOB_TIMEOUT_SECONDS", "4"), ("JOB_TIMEOUT_SECONDS", "601"),
    ("JOB_TIMEOUT_SECONDS", "dieci"), ("JOBS_MAX_QUEUED", "11"), ("JOBS_MAX_QUEUED", "-1"),
    ("JOBS_MAX_QUEUED", "1.5"),
])
def test_bad_settings_fail_at_startup(monkeypatch, name, value):
    import config

    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        config.Settings()


def test_settings_accept_the_other_values(monkeypatch):
    import config

    for name, value in (("JOBS_ENABLED", "false"), ("JOBS_RUNNER", "Thread"), ("JOB_TIMEOUT_SECONDS", "600"),
                        ("JOBS_MAX_QUEUED", "0"), ("JOBS_REQUIRE_API_KEY", "true")):
        monkeypatch.setenv(name, value)
    s = config.Settings()
    assert (s.jobs_enabled, s.jobs_runner, s.job_timeout_seconds, s.jobs_max_queued, s.jobs_require_api_key) == \
        (False, "thread", 600, 0, True)
