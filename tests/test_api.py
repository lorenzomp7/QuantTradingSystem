from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main

AUTH = {"X-API-Key": "test-key"}


def test_health_and_dashboard():
    with TestClient(main.app) as client:
        assert client.get("/health").json()["status"] == "ok"
        assert "QuantTradingSystem" in client.get("/").text


def test_control_requires_api_key():
    with TestClient(main.app) as client:
        assert client.post("/api/bot/start").status_code == 401
        assert client.post("/api/bot/run-once", headers={"X-API-Key": "wrong"}).status_code == 401


def test_run_once_and_status():
    with TestClient(main.app) as client:
        r = client.post("/api/bot/run-once", headers=AUTH)
        assert r.status_code == 200, r.text
        assert r.json()["action"] in {"BUY", "SELL", "HOLD"}
        status = client.get("/api/status").json()
        assert status["cycles"] >= 1
        assert status["last_data_source_used"] == "mock"
        assert len(client.get("/api/signals").json()) >= 1


def test_start_stop():
    with TestClient(main.app) as client:
        assert client.post("/api/bot/start", headers=AUTH).json()["started"] is True
        assert client.get("/health").json()["bot_running"] is True
        assert client.post("/api/bot/stop", headers=AUTH).json()["stopped"] is True


def test_backtest_endpoint():
    with TestClient(main.app) as client:
        r = client.get("/api/backtest", params={"symbol": "SPY", "short_window": 10, "long_window": 30})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["metrics"]["strategy"] == "moving_average_crossover"
        assert body["equity_curve"]
        bad = client.get("/api/backtest", params={"short_window": 60, "long_window": 30})
        assert bad.status_code == 422


def test_logs_endpoint():
    with TestClient(main.app) as client:
        logs = client.get("/api/logs", params={"limit": 10}).json()
        assert isinstance(logs, list) and logs


def test_buy_sizing_works_with_expensive_asset():
    # Con BTC a ~100k e 10k di capitale una quantità fissa di 10 fallirebbe:
    # il sizing percentuale compra una frazione senza superare la liquidità.
    from core.engine import TradingEngine
    from config import Settings
    from execution.broker import PaperBroker

    eng = TradingEngine(Settings(), broker=PaperBroker(initial_cash=10_000, fee_bps=5))
    qty = eng._buy_quantity(100_000.0)
    assert 0 < qty < 0.1
    eng.broker.submit_order("BTC-USD", "BUY", qty, 100_000.0)
    assert eng.broker.get_account()["cash"] >= 0


def test_backtest_endpoint_annualizes_by_market():
    # BTC è aperto 24/7: 365 barre giornaliere l'anno; SPY segue la borsa: 252.
    with TestClient(main.app) as client:
        # Con il solo periodo le candele sono giornaliere; senza né periodo né intervallo
        # varrebbe la configurazione del bot (punto 7 del Piano).
        btc = client.get("/api/backtest", params={"symbol": "BTC-USD", "period": "2y"}).json()["metrics"]
        spy = client.get("/api/backtest", params={"symbol": "SPY", "period": "2y"}).json()["metrics"]
        assert btc["bars_per_year"] == 365
        assert spy["bars_per_year"] == 252


def test_dashboard_on_github_pages_can_call_the_api():
    """La dashboard su GitHub Pages è su un'altra origine: servono CORS e il preflight per X-API-Key."""
    pages = main.settings.cors_origins[0]   # da config: non dipende da un .env locale
    with TestClient(main.app) as client:
        r = client.get("/api/status", headers={"Origin": pages})
        assert r.headers["access-control-allow-origin"] == pages
        pre = client.options("/api/bot/start", headers={
            "Origin": pages, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-api-key"})
        assert pre.status_code == 200
        assert "x-api-key" in pre.headers["access-control-allow-headers"].lower()
        other = client.get("/api/status", headers={"Origin": "https://example.com"})
        assert "access-control-allow-origin" not in other.headers
        cfg = client.get("/config.js")
        assert cfg.status_code == 200 and "javascript" in cfg.headers["content-type"]
        assert "QTS_API" not in cfg.text


def test_dashboard_calls_go_through_the_api_address():
    # Su GitHub Pages un percorso relativo ("/api/...") andrebbe a github.io, non alla VM.
    import re

    html = (Path(main.__file__).parent / "templates" / "dashboard.html").read_text(encoding="utf-8")
    # La regola sulle fetch (quante sono e con quali indirizzi) è in
    # tests/test_dashboard_page.py::test_every_fetch_goes_through_api_base_or_site_file: l'unica
    # eccezione all'indirizzo dell'API è siteFile(), per i file del sito statico. fetch(url, …) è
    # dentro fetchT(), che riceve sempre l'indirizzo di un server dell'elenco (b.url).
    for arg in re.findall(r"fetchT\(\s*([^,)]+)", html):
        assert arg.strip().startswith(("b.url", "url")), f"fetchT senza l'indirizzo di un server: {arg}"
    assert html.count("new URL(name, document.baseURI") == 1
    # Pyodide tratta una globale `API` come il proprio runtime e non si avvia: va evitata.
    assert not re.search(r"\b(const|let|var)\s+API\b", html)
    for name in re.findall(r"siteFile\(\s*([^)]+)\)", html):
        assert name.strip().startswith(('"state/', '"py/', '"data/', "name")), f"file del sito inatteso: {name}"


def test_tests_run_without_the_standby_relay():
    # conftest svuota STANDBY_PRIMARY_URL: nessuna staffetta che sondi la VM in rete durante i test,
    # e /health e /api/status non hanno la chiave standby (la VM non ce l'ha).
    import os

    assert os.environ["STANDBY_PRIMARY_URL"] == "" and main.relay is None
    with TestClient(main.app) as client:
        assert "standby" not in client.get("/health").json()
        assert "standby" not in client.get("/api/status").json()


@pytest.mark.parametrize("path", ["/api/backtest", "/api/backtest/costs", "/api/data-health"])
def test_unexpected_errors_return_502_with_cors(monkeypatch, path):
    # Su GitHub Pages un 500 senza header CORS arriva al browser solo come "Failed to fetch".
    def boom(*_a, **_k):
        raise RuntimeError("guasto inatteso")

    monkeypatch.setattr(main.engine.fetcher, "get_ohlcv", boom)
    monkeypatch.setattr(main.engine.fetcher, "get_ohlcv_with_info", boom)
    origin = main.settings.cors_origins[0]
    with TestClient(main.app, raise_server_exceptions=False) as client:
        r = client.get(path, headers={"Origin": origin})
        assert r.status_code == 502
        assert r.headers["access-control-allow-origin"] == origin
        assert "RuntimeError" in r.json()["detail"]


# --------------------------------------- «Esegui un ciclo» a prova di doppio tocco (Piano 54)
@pytest.fixture
def counted_cycles(monkeypatch):
    """run_cycle finto che conta le chiamate (e può durare `delay` secondi o fallire con `error`)."""
    import time

    calls = {"n": 0, "delay": 0.0, "error": None}

    def fake_cycle():
        calls["n"] += 1
        n = calls["n"]
        time.sleep(calls["delay"])
        if calls["error"]:
            raise calls["error"]
        return {"action": "HOLD", "close": 100.0 + n, "cycle": n}

    monkeypatch.setattr(main.engine, "run_cycle", fake_cycle)
    main._idempotency.clear()
    yield calls
    main._idempotency.clear()


def test_run_once_with_the_same_key_runs_one_cycle(counted_cycles):
    with TestClient(main.app) as client:
        first = client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": "chiave-1"})
        again = client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": "chiave-1"})
        other = client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": "chiave-2"})
    assert first.status_code == again.status_code == other.status_code == 200
    assert again.json() == first.json() == {"action": "HOLD", "close": 101.0, "cycle": 1}
    assert other.json()["cycle"] == 2 and counted_cycles["n"] == 2


def test_run_once_without_a_key_works_as_before(counted_cycles):
    with TestClient(main.app) as client:
        a = client.post("/api/bot/run-once", headers=AUTH)
        b = client.post("/api/bot/run-once", headers=AUTH)
    assert (a.json()["cycle"], b.json()["cycle"]) == (1, 2) and counted_cycles["n"] == 2


@pytest.mark.parametrize("key", ["", "x" * 65, "con spazi", "accentà", "a_b", "a/b", "a.b"])
def test_run_once_rejects_a_malformed_key(counted_cycles, key):
    with TestClient(main.app) as client:
        r = client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": key.encode("utf-8")})
        # Senza la chiave dell'API vince il 401: la memoria delle chiavi non si riempie da fuori.
        anon = client.post("/api/bot/run-once", headers={"Idempotency-Key": key.encode("utf-8")})
    assert r.status_code == 422 and "Idempotency-Key" in r.json()["detail"]
    assert anon.status_code == 401 and counted_cycles["n"] == 0 and not main._idempotency


def test_run_once_accepts_a_uuid_and_64_characters(counted_cycles):
    with TestClient(main.app) as client:
        for key in ("3f2b8c1e-6a0d-4c7e-9b1a-2d4e6f8a0b1c", "A" * 64, "x"):
            assert client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": key}).status_code == 200
    assert counted_cycles["n"] == 3


def test_run_once_key_is_forgotten_after_30_seconds(counted_cycles, monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(main, "_clock", lambda: now["t"])
    with TestClient(main.app) as client:
        def post():
            return client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": "k"}).json()["cycle"]

        assert post() == 1
        now["t"] += 29.9
        assert post() == 1
        now["t"] += 0.2                                          # 30,1 s dalla fine del primo ciclo
        assert post() == 2
    assert counted_cycles["n"] == 2


def test_run_once_memory_keeps_at_most_100_keys(counted_cycles):
    with TestClient(main.app) as client:
        for i in range(101):
            client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": f"k{i}"})
        assert len(main._idempotency) == main.IDEMPOTENCY_MAX_KEYS == 100
        assert "k0" not in main._idempotency and "k100" in main._idempotency
        # La più vecchia è stata dimenticata: con la sua chiave parte un ciclo nuovo.
        assert client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": "k0"}).json()["cycle"] == 102


def test_run_once_errors_are_repeated_not_rerun(counted_cycles):
    # 502 (ciclo fallito): può aver fatto qualcosa, quindi la stessa chiave riceve lo stesso errore.
    counted_cycles["error"] = ValueError("rete")
    with TestClient(main.app) as client:
        a = client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": "k"})
        b = client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": "k"})
    assert a.status_code == b.status_code == 502 and a.json() == b.json() and "Ciclo fallito" in a.json()["detail"]
    assert counted_cycles["n"] == 1


def test_run_once_409_frees_the_key(counted_cycles):
    # 409 «Un ciclo è già in esecuzione»: nessun effetto, chi riprova con la stessa chiave deve poter eseguire.
    from core.engine import CycleBusy

    counted_cycles["error"] = CycleBusy("Un ciclo è già in esecuzione.")
    with TestClient(main.app) as client:
        a = client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": "k"})
        assert "k" not in main._idempotency
        counted_cycles["error"] = None
        b = client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": "k"})
    assert a.status_code == 409 and b.status_code == 200 and b.json()["cycle"] == 2
    assert counted_cycles["n"] == 2


def test_run_once_key_expires_30_seconds_after_the_end_of_the_cycle(counted_cycles, monkeypatch):
    # Ciclo lungo: l'orologio avanza di 40 s durante il ciclo. La scadenza conta dalla fine, non dall'inizio.
    now = {"t": 1000.0}
    monkeypatch.setattr(main, "_clock", lambda: now["t"])
    real = main.engine.run_cycle

    def long_cycle():
        now["t"] += 40.0
        return real()

    monkeypatch.setattr(main.engine, "run_cycle", long_cycle)
    with TestClient(main.app) as client:
        def post():
            return client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": "lungo"}).json()["cycle"]

        assert post() == 1                     # finito a t = 1040
        now["t"] = 1069.0                      # 29 s dalla fine (69 dall'inizio): ancora la stessa risposta
        assert post() == 1
        now["t"] = 1070.5                      # 30,5 s dalla fine
        assert post() == 2
    assert counted_cycles["n"] == 2


def test_run_once_cancelled_request_does_not_start_a_second_cycle(counted_cycles, caplog):
    # La prima richiesta viene annullata (client che chiude) mentre il ciclo gira nel suo thread: il ciclo
    # continua e resta legato alla chiave. Chi aspettava e chi riprova ricevono il suo esito vero.
    import asyncio
    import logging

    counted_cycles["delay"] = 0.3

    async def scenario():
        first = asyncio.ensure_future(main._cycle_once("annullata"))
        await asyncio.sleep(0.05)
        waiting = asyncio.ensure_future(main._cycle_once("annullata"))
        await asyncio.sleep(0.05)
        first.cancel()
        try:
            await first
        except asyncio.CancelledError:
            pass
        retry = await main._cycle_once("annullata")
        return first.cancelled(), await waiting, retry

    with caplog.at_level(logging.WARNING, logger="quant.main"):
        cancelled, waited, retried = asyncio.run(scenario())
    assert cancelled
    assert waited == retried == (200, {"action": "HOLD", "close": 101.0, "cycle": 1})
    assert counted_cycles["n"] == 1
    assert any("annullat" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


def test_run_once_second_request_waits_for_the_first_instead_of_409(counted_cycles):
    # Doppio tocco: la seconda richiesta arriva mentre il primo ciclo è ancora in corso.
    import asyncio

    import httpx

    counted_cycles["delay"] = 0.3

    async def both():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://api.test") as client:
            post = lambda key: client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": key})  # noqa: E731
            same = await asyncio.gather(post("doppio"), post("doppio"))
            different = await asyncio.gather(post("uno"), post("due"))
            return same, different

    (a, b), (c, d) = asyncio.run(both())
    assert a.status_code == b.status_code == 200 and a.json() == b.json()
    # Con chiavi diverse sono due comandi: il secondo, a ciclo in corso, ha il 409 di sempre
    # (qui il finto run_cycle non ha il lucchetto: i cicli partono entrambi).
    assert c.json() != d.json()
    assert counted_cycles["n"] == 3


def test_cors_preflight_allows_the_idempotency_key():
    pages = main.settings.cors_origins[0]
    with TestClient(main.app) as client:
        pre = client.options("/api/bot/run-once", headers={
            "Origin": pages, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-api-key, idempotency-key"})
    assert pre.status_code == 200
    allowed = pre.headers["access-control-allow-headers"].lower()
    assert "x-api-key" in allowed and "idempotency-key" in allowed


@pytest.mark.parametrize("error", [NotImplementedError("broker non implementato"), RuntimeError("altro guasto")])
def test_run_once_other_runtime_errors_are_502_and_kept(counted_cycles, error):
    # Solo CycleBusy è un 409: NotImplementedError (broker segnaposto) e gli altri RuntimeError sono
    # guasti del ciclo, 502, e con la stessa chiave si ripete la stessa risposta senza un altro ciclo.
    counted_cycles["error"] = error
    with TestClient(main.app) as client:
        a = client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": "rt"})
        b = client.post("/api/bot/run-once", headers={**AUTH, "Idempotency-Key": "rt"})
        plain = client.post("/api/bot/run-once", headers=AUTH)
    assert a.status_code == b.status_code == plain.status_code == 502 and a.json() == b.json()
    assert "rt" in main._idempotency and counted_cycles["n"] == 2
