"""
Integrazione del giro 7 (piano, sezione 2): calcoli in background (voce 22, I16), dati ripetibili con
`dataset=` (voce 24, I17) e blocco per i buchi recenti (voce 25, I18) insieme.

* Un lavoro `kind=backtest&dataset=<impronta>` dà lo stesso JSON di GET /api/backtest?dataset=<impronta>, dai
  dati salvati e senza scaricarli; lo stesso per un holdout, anche con il runner `process` (processo figlio vero).
* Un lavoro con un'impronta che non c'è più finisce `failed` con l'errore 404 e il testo della GET.
* /api/data-health con un buco recente e DATA_QUALITY_BLOCK=true dà 503, con `block_reasons`, anche mentre i lavori
  sono accesi.

Niente rete: dati mock, ora ferma (`frozen_now`), fetcher finto (`Spy`) che cambia i dati di oggi.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pandas as pd
from fastapi.testclient import TestClient

import main
from tests.test_datasets import BASE, Spy, _gone, frozen_now, no_store, store  # noqa: F401 (fixture)
from tests.test_jobs import api_jobs, poll_done, post_job, worker_children  # noqa: F401 (fixture)
from utils.data_fetcher import DataInfo, generate_mock_ohlcv, utc_now

HOLDOUT = {**BASE, "short_windows": "5,10", "long_windows": "30,50"}


def _same_json(job: dict, get) -> None:
    assert job["status"] == "done", job
    assert get.status_code == 200, get.text
    assert json.dumps(job["result"], sort_keys=True) == json.dumps(get.json(), sort_keys=True)


def test_backtest_job_with_dataset_equals_the_get_and_reads_the_saved_data(store, api_jobs, monkeypatch):
    api_jobs()
    with TestClient(main.app) as client:
        first = client.get("/api/backtest", params=BASE)
        sha = first.json()["assumptions"]["dataset_sha256"]
        spy = Spy()   # i dati di oggi sono cambiati: il dataset deve venire dall'archivio
        monkeypatch.setattr(main.engine.fetcher, "get_ohlcv_with_info", spy)
        get = client.get("/api/backtest", params={**BASE, "dataset": sha})
        r = post_job(client, "backtest", {**BASE, "dataset": sha})
        assert r.status_code == 202, r.text
        job = poll_done(client, r.json()["id"])
    _same_json(job, get)
    assert get.content == first.content, "stessi dati: risposta identica a quella della prima prova"
    assert job["result"]["assumptions"]["dataset_sha256"] == sha
    assert spy.calls == 0, "né la GET né il lavoro hanno scaricato i dati"


def test_job_with_a_gone_dataset_fails_with_the_404_of_the_get(no_store, api_jobs, monkeypatch):
    api_jobs()
    with TestClient(main.app) as client:
        sha = client.get("/api/backtest", params=BASE).json()["assumptions"]["dataset_sha256"]
        monkeypatch.setattr(main.engine.fetcher, "get_ohlcv_with_info", Spy())
        get = client.get("/api/backtest", params={**BASE, "dataset": sha})
        jobs = {kind: poll_done(client, post_job(client, kind, {**(HOLDOUT if kind == "holdout" else BASE), "dataset": sha}).json()["id"])
                for kind in ("backtest", "costs", "holdout")}
    assert get.status_code == 404 and get.json() == {"detail": _gone(sha)}
    for kind, job in jobs.items():
        assert job["status"] == "failed" and job["result"] is None, (kind, job)
        assert job["error"] == {"status_code": 404, "detail": _gone(sha)}, kind


def test_holdout_job_with_dataset_equals_the_get(store, api_jobs, monkeypatch):
    api_jobs()
    with TestClient(main.app) as client:
        first = client.get("/api/backtest/holdout", params=HOLDOUT)
        sha = client.get("/api/backtest", params=BASE).json()["assumptions"]["dataset_sha256"]
        monkeypatch.setattr(main.engine.fetcher, "get_ohlcv_with_info", Spy())
        get = client.get("/api/backtest/holdout", params={**HOLDOUT, "dataset": sha})
        job = poll_done(client, post_job(client, "holdout", {**HOLDOUT, "dataset": sha}).json()["id"])
    _same_json(job, get)
    assert get.content == first.content


def test_holdout_job_with_dataset_in_a_real_child_process_equals_the_get(store, api_jobs, monkeypatch):
    api_jobs(runner="process")
    with TestClient(main.app) as client:
        sha = client.get("/api/backtest", params=BASE).json()["assumptions"]["dataset_sha256"]
        monkeypatch.setattr(main.engine.fetcher, "get_ohlcv_with_info", Spy())
        get = client.get("/api/backtest/holdout", params={**HOLDOUT, "dataset": sha})
        job = poll_done(client, post_job(client, "holdout", {**HOLDOUT, "dataset": sha}).json()["id"], timeout=120)
    _same_json(job, get)
    assert not worker_children()


def test_multi_job_refuses_a_dataset_like_the_get(store, api_jobs):
    api_jobs()
    sha = "a" * 64
    with TestClient(main.app) as client:
        get = client.get("/api/backtest/multi", params={**BASE, "symbols": "SPY,QQQ", "dataset": sha})
        post = post_job(client, "multi", {**BASE, "symbols": "SPY,QQQ", "dataset": sha})
    assert get.status_code == post.status_code == 422
    assert post.json() == get.json()


def test_data_health_is_503_with_a_recent_gap_and_the_block_on_while_jobs_are_on(monkeypatch, api_jobs):
    api_jobs()
    cfg = main.engine.cfg
    data = generate_mock_ohlcv(cfg.symbol, cfg.data_period, cfg.data_interval)
    data = data.drop(data.index[-2])   # un buco subito prima dell'ultima candela
    info = DataInfo(symbol=cfg.symbol, interval=cfg.data_interval, requested_source="mock", source="mock",
                    rows=len(data), last_bar=data.index[-1].isoformat(),
                    fetched_at=(utc_now() - pd.Timestamp(0)).total_seconds())
    monkeypatch.setattr(main.engine.fetcher, "get_ohlcv_with_info", lambda *a, **k: (data.copy(), info))
    with TestClient(main.app) as client:
        assert client.get("/api/jobs/stats").json()["enabled"] is True
        monkeypatch.setattr(main.engine, "cfg", replace(cfg, data_quality_block=True))
        r = client.get("/api/data-health")
    body = r.json()
    assert r.status_code == 503 and body["ok"] is False
    q = body["quality"]
    assert q["block_reasons"] == ["recent_gaps"] and q["blocked_since"].endswith("+00:00")
    assert q["window"]["recent_gaps"]["gaps"] == 1 and "calendar" in q
    assert "buchi nelle candele dell'ultima ora" in body["orders_blocked"]


def test_holdout_job_with_min_round_trips_equals_the_get(store, api_jobs):
    # Voce 88: le opzioni nuove passano dal lavoro in background come dalla GET.
    api_jobs()
    params = {**HOLDOUT, "min_round_trips": "3"}
    with TestClient(main.app) as client:
        get = client.get("/api/backtest/holdout", params=params)
        job = poll_done(client, post_job(client, "holdout", params).json()["id"])
    _same_json(job, get)
    assert job["result"]["min_round_trips"] == 3


def test_holdout_job_with_strategies_and_select_equals_the_get(store, api_jobs):
    # Voce 76: `strategies` passa dal lavoro in background come dalla GET (e con parametri RSI nella richiesta).
    api_jobs()
    params = {**HOLDOUT, "strategies": "moving_average_crossover,rsi_macd_fuzzy", "min_round_trips": "3"}
    with TestClient(main.app) as client:
        get = client.get("/api/backtest/holdout", params=params)
        job = poll_done(client, post_job(client, "holdout", params).json()["id"])
    _same_json(job, get)
    assert job["result"]["chosen_strategy"] in ("moving_average_crossover", "rsi_macd_fuzzy")


def test_holdout_strategies_ignore_the_rsi_params_of_the_request(store, api_jobs):
    # Voce 76: con `strategies` la `strategy` della richiesta dà solo i campi comuni, non rsi_window.
    api_jobs()
    params = {**HOLDOUT, "strategies": "rsi_macd_fuzzy"}
    with TestClient(main.app) as client:
        plain = client.get("/api/backtest/holdout", params=params)
        asked = client.get("/api/backtest/holdout", params={**{k: v for k, v in params.items() if k not in ("short_window", "long_window")},
                                                          "strategy": "rsi_macd_fuzzy", "rsi_window": "7"})
    assert plain.status_code == asked.status_code == 200
    a, b = plain.json(), asked.json()
    a.pop("base_params"), b.pop("base_params")      # l'eco della richiesta cambia, il risultato no
    assert a == b
    assert "rsi_window" not in json.dumps(a) or '"rsi_window": 7' not in json.dumps(b)
