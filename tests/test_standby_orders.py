"""
Staffetta senza ordini doppi (D1 del giro 5).

Sul server di riserva (Render) il bot non deve mai mandare ordini mentre la VM risponde:

* /api/bot/run-once risponde 409 con la VM su, prima di guardare la Idempotency-Key, senza un ciclo;
* `TradingEngine.order_gate` (sulla riserva `StandbyRelay.gate`) si controlla subito prima di ogni ordine
  (BUY, SELL, `risk_stop_loss`): VM su → niente ordine e `signal["skipped"]`, mai `orders_blocked`;
* /api/bot/stop durante il guasto: stop a mano rispettato dalla staffetta finché non arriva start;
* l'indirizzo della VM non compare mai in risposte e log.
"""

from __future__ import annotations

import asyncio
import io
import logging
import socket
import urllib.error
import urllib.request
from dataclasses import replace

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from config import Settings
from core import standby
from core.engine import TradingEngine
from core.standby import GATE_SKIP, StandbyOptions, StandbyRelay
from strategy.quant_model import StrategyParams
from tests.conftest import FixedSignal
from utils.data_fetcher import DataInfo, generate_mock_ohlcv

HOST = "vm-secret-host.example"
URL = f"https://{HOST}/health"
KEY = {"X-API-Key": "test-key"}


# ------------------------------------------------------------------ motore con il cancello
class _Reveal:
    """Dati fissi con una candela in più a ogni ciclo; l'ultima è in formazione."""

    last_source_used = "mock"

    def __init__(self, full, k):
        self.full, self.k = full, k

    def pin(self, *a):
        pass

    def now(self):
        return self.full.index[self.k - 1] + pd.Timedelta(minutes=30)

    def get_ohlcv_with_info(self, symbol, period, interval):
        df = self.full.iloc[: self.k].copy()
        self.k += 1
        fetched = (self.now() - pd.Timestamp(0)).total_seconds()
        return df, DataInfo(symbol=symbol, interval=interval, requested_source="mock", source="mock",
                            rows=len(df), last_bar=df.index[-1].isoformat(), fetched_at=fetched)


def _engine(signals, **cfg_changes):
    """Motore con FixedSignal: `signals` è il segnale di ogni candela (la colonna `sig`)."""
    full = generate_mock_ohlcv("X", "60d", "1h").iloc[: len(signals)].copy()
    full["sig"] = signals
    cfg = replace(Settings(), symbol="X", data_interval="1h", data_period="60d", broker="paper",
                  state_db_path="", **cfg_changes)
    fetcher = _Reveal(full, 4)
    strategy = FixedSignal(StrategyParams(short_window=1, long_window=2, fee_bps=cfg.fee_bps))
    return TradingEngine(cfg, strategy=strategy, fetcher=fetcher, clock=lambda: fetcher.now()), fetcher


def _relay(probe):
    return StandbyRelay(URL, object(), StandbyOptions(), probe=probe)


def test_vm_su_nessun_buy_e_skipped_scritto():
    eng, _ = _engine([1] * 10)
    relay = _relay(lambda u, t: True)
    eng.order_gate = relay.gate
    sig = eng.run_cycle()
    assert sig["signal"] == 1 and sig["action"] == "HOLD" and sig["order"] is None
    assert sig["skipped"] == GATE_SKIP and sig["orders_blocked"] is None
    assert eng.broker.orders == [] and eng.broker.get_position("X") == 0
    assert relay.status()["gate_skips"] == 1


def test_vm_giu_buy_inviato():
    eng, _ = _engine([1] * 10)
    eng.order_gate = _relay(lambda u, t: False).gate
    sig = eng.run_cycle()
    assert sig["action"] == "BUY" and sig["skipped"] is None and eng.broker.get_position("X") > 0


def test_sonda_che_solleva_vale_vm_giu():
    def probe(url, timeout):
        raise OSError(f"connect to {HOST} failed")

    eng, _ = _engine([1] * 10)
    relay = _relay(probe)
    eng.order_gate = relay.gate
    assert eng.run_cycle()["action"] == "BUY"
    assert relay.status()["gate_skips"] == 0


def test_vm_su_blocca_anche_il_sell():
    eng, _ = _engine([1, 1, 1, 1, 0, 0, 0, 0, 0, 0])
    assert eng.run_cycle()["action"] == "BUY"           # bot di Render durante il guasto
    eng.order_gate = _relay(lambda u, t: True).gate      # la VM torna prima del RELEASE
    sig = eng.run_cycle()
    assert sig["signal"] == 0 and sig["action"] == "HOLD" and sig["skipped"] == GATE_SKIP
    assert sig["orders_blocked"] is None and eng.broker.get_position("X") > 0
    assert [o.side for o in eng.broker.orders] == ["BUY"]


def test_vm_su_blocca_anche_lo_stop_delle_protezioni():
    eng, fetcher = _engine([1] * 12, risk_stop_loss_pct=0.0001)
    first = eng.run_cycle()
    assert first["action"] == "BUY"
    eng.order_gate = _relay(lambda u, t: True).gate
    # prezzo giù: lo stop delle protezioni chiederebbe un SELL "risk_stop_loss"
    fetcher.full.iloc[fetcher.k - 1:, fetcher.full.columns.get_loc("close")] = first["close"] * 0.5
    sig = eng.run_cycle()
    assert sig["action"] == "HOLD" and sig["skipped"] == GATE_SKIP and sig["orders_blocked"] is None
    assert [o.side for o in eng.broker.orders] == ["BUY"]
    # VM di nuovo giù: lo stop parte
    eng.order_gate = _relay(lambda u, t: False).gate
    sig = eng.run_cycle()
    assert sig["action"] == "SELL" and sig["order"]["reason"] == "risk_stop_loss"


def test_cancello_spento_sulla_vm():
    eng, _ = _engine([1] * 10)
    assert eng.order_gate is None
    assert eng.run_cycle()["action"] == "BUY"


def test_cancello_che_solleva_non_ferma_il_ciclo():
    eng, _ = _engine([1] * 10)

    def broken():
        raise RuntimeError("bug")

    eng.order_gate = broken
    assert eng.run_cycle()["action"] == "BUY"


def test_cancello_solo_quando_c_e_un_ordine():
    calls = []
    eng, _ = _engine([0] * 10)
    eng.order_gate = lambda: calls.append(1)
    eng.run_cycle()
    eng.run_cycle()
    assert calls == []          # nessun ordine dovuto, nessuna sonda


# ------------------------------------------------------------------ API sul server di riserva
@pytest.fixture
def reserve(monkeypatch):
    """main con una staffetta finta: `state["ok"]` è la risposta della VM."""
    import main

    state = {"ok": True}
    fake = StandbyRelay(URL, main.engine,
                        StandbyOptions(check_seconds=3600, down_seconds=0, up_seconds=0, timeout_seconds=1),
                        probe=lambda u, t: state["ok"])
    monkeypatch.setattr(main, "relay", fake)
    return main, fake, state


def test_run_once_409_con_la_vm_su_senza_ciclo(reserve):
    main, fake, _ = reserve
    with TestClient(main.app) as client:
        before = main.engine.cycles
        for headers in (KEY, {**KEY, "Idempotency-Key": "abc-1"}, {**KEY, "Idempotency-Key": "non valida!"}):
            r = client.post("/api/bot/run-once", headers=headers)
            assert r.status_code == 409 and "VM" in r.json()["detail"], r.text
        assert main.engine.cycles == before
        # la chiave non viene ricordata: niente voce nella memoria della Idempotency-Key
        assert "abc-1" not in main._idempotency
        # la chiave API resta il primo controllo
        assert client.post("/api/bot/run-once").status_code == 401


def test_lifespan_collega_il_cancello(reserve):
    main, fake, _ = reserve
    with TestClient(main.app):
        assert main.engine.order_gate == fake.gate
    assert main.engine.order_gate is None


def test_stop_durante_il_guasto_rispettato_finche_non_arriva_start(reserve):
    main, fake, state = reserve
    state["ok"] = False
    with TestClient(main.app) as client:
        for _ in range(100):                     # primo controllo: VM giù, down 0 s → il bot parte
            if client.get("/health").json()["bot_running"]:
                break
            asyncio.run(asyncio.sleep(0.01))
        assert fake.standby.active and main.engine.is_running
        r = client.post("/api/bot/stop", headers=KEY)
        assert r.status_code == 200 and r.json()["stopped"] is True
        assert "staffetta" in r.json()["detail"].lower()
        assert client.get("/api/status").json()["standby"]["manual_stop"] is True
        # un altro controllo della staffetta (VM ancora giù) non lo riavvia
        client.portal.call(fake.check_once)
        assert main.engine.is_running is False
        assert client.get("/health").json()["standby"] == {"active": True, "primary_ok": False}
        # start lo riavvia e toglie lo stop a mano
        r = client.post("/api/bot/start", headers=KEY)
        assert r.status_code == 200 and main.engine.is_running
        assert client.get("/api/status").json()["standby"]["manual_stop"] is False


def test_stop_a_mano_finisce_con_il_ritorno_della_vm():
    class Eng:
        is_running = True

        async def start(self):
            self.is_running = True

        async def stop(self):
            self.is_running = False

    answers = iter([False, False, True, False])
    eng = Eng()
    relay = StandbyRelay(URL, eng, StandbyOptions(check_seconds=60, down_seconds=0, up_seconds=0),
                         probe=lambda u, t: next(answers))
    asyncio.run(relay.check_once())           # presa
    asyncio.run(eng.stop())
    relay.hold()
    asyncio.run(relay.check_once())           # VM giù: non si riavvia
    assert eng.is_running is False and relay.manual_stop
    asyncio.run(relay.check_once())           # VM su: rilascio, stop a mano finito
    assert relay.manual_stop is False
    asyncio.run(relay.check_once())           # guasto nuovo: il bot riparte
    assert eng.is_running is True


def test_hold_con_la_vm_su_non_fa_nulla():
    relay = _relay(lambda u, t: True)
    relay.hold()
    assert relay.manual_stop is False


# ------------------------------------------------------------------ sonda HTTP
def _urlopen_raising(exc):
    def fake(req, timeout):
        raise exc
    return fake


@pytest.mark.parametrize("exc,name", [
    (socket.timeout(f"timed out {HOST}"), "TimeoutError"),
    (TimeoutError(f"timed out {HOST}"), "TimeoutError"),
    (urllib.error.URLError(socket.gaierror(-2, f"Name or service not known: {HOST}")), "URLError(gaierror)"),
    (urllib.error.URLError(f"no host {HOST}"), "URLError"),
    (ConnectionRefusedError(111, f"refused {HOST}"), "ConnectionRefusedError"),
    (urllib.error.HTTPError(URL, 503, f"down {HOST}", {}, None), "HTTP 503"),
])
def test_sonda_timeout_e_urlerror(monkeypatch, exc, name):
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen_raising(exc))
    assert standby.http_probe(URL, 1) is False
    ok, why = standby.http_check(URL, 1)
    assert ok is False and why == name and HOST not in why


def test_sonda_passa_il_timeout(monkeypatch):
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout):
        seen["timeout"] = timeout
        return Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert standby.http_check(URL, 7) == (True, None) and seen["timeout"] == 7


# ------------------------------------------------------------------ niente indirizzo della VM
def test_nessun_indirizzo_della_vm_in_risposte_e_log(monkeypatch, caplog):
    import main
    from utils.logger import memory_handler

    def probe(url, timeout):
        raise urllib.error.URLError(socket.gaierror(-2, f"Name or service not known: {url}"))

    fake = StandbyRelay(URL, main.engine,
                        StandbyOptions(check_seconds=3600, down_seconds=0, up_seconds=0, timeout_seconds=1),
                        probe=probe)
    monkeypatch.setattr(main, "relay", fake)
    caplog.set_level(logging.DEBUG)
    with TestClient(main.app) as client:
        for _ in range(100):
            if client.get("/health").json()["bot_running"]:
                break
            asyncio.run(asyncio.sleep(0.01))
        fake.gate()
        client.post("/api/bot/stop", headers=KEY)
        client.post("/api/bot/run-once", headers=KEY)
        texts = [client.get(p).text for p in ("/health", "/api/status", "/api/logs?limit=500",
                                               "/api/signals", "/api/bot/equity")]
        assert client.get("/api/status").json()["standby"]["probe_error"] == "URLError(gaierror)"
    texts.append(caplog.text)
    texts.append(repr(memory_handler.get_logs(limit=500)))
    for text in texts:
        assert HOST not in text


# ------------------------------------------------------------------ avviso su Render
def test_avviso_se_manca_l_indirizzo_della_vm_su_render(caplog):
    import main

    base = Settings()
    caplog.set_level(logging.WARNING)
    assert main.make_relay(replace(base, standby_primary_url="", auto_start_bot=False, render=True),
                           main.engine) is None
    assert "STANDBY_PRIMARY_URL" in caplog.text
    caplog.clear()
    # sulla VM o in locale nessun avviso
    main.make_relay(replace(base, standby_primary_url="", auto_start_bot=True, render=True), main.engine)
    main.make_relay(replace(base, standby_primary_url="", auto_start_bot=False, render=False), main.engine)
    assert "STANDBY_PRIMARY_URL" not in caplog.text


def test_render_letto_dall_ambiente(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    assert Settings().render is True
    monkeypatch.delenv("RENDER")
    assert Settings().render is False


def test_orologio_monotono():
    import inspect
    import time

    assert inspect.signature(StandbyRelay).parameters["clock"].default is time.monotonic
    assert "time.time" not in inspect.getsource(standby)


def test_log_del_guasto_solo_con_il_tipo(caplog):
    def probe(url, timeout):
        raise TimeoutError(f"timed out {url}")

    relay = StandbyRelay(URL, type("E", (), {"is_running": False})(), StandbyOptions(down_seconds=3600),
                         probe=probe)
    caplog.set_level(logging.INFO)
    asyncio.run(relay.check_once())
    assert "non risponde (TimeoutError)" in caplog.text and HOST not in caplog.text
    stream = io.StringIO()
    stream.write(repr(relay.status()))
    assert HOST not in stream.getvalue()


# ------------------------------------------------------------------ parità con il backtest a eventi
def test_buy_tolto_dalle_protezioni_scritto_anche_in_skipped():
    """Come backtest/event_driven.py: un BUY tolto dalle protezioni è «saltato» con la nota, non un blocco."""
    eng, fetcher = _engine([1] * 12, risk_stop_loss_pct=0.0001)
    assert eng.run_cycle()["action"] == "BUY"
    fetcher.full.iloc[fetcher.k - 1:, fetcher.full.columns.get_loc("close")] = 1.0
    assert eng.run_cycle()["action"] == "SELL"            # stop delle protezioni
    sig = eng.run_cycle()                                  # segnale ancora a 1: niente rientro dopo lo stop
    assert sig["action"] == "HOLD" and sig["orders_blocked"] is None
    assert sig["skipped"] == sig["risk_note"] and "BUY non inviato" in sig["skipped"]


# ------------------------------------------------------------------ D4: ingresso solo dopo un incrocio nuovo
def test_ingresso_dopo_incrocio_nuovo_spento_per_predefinito():
    assert Settings().entry_after_new_cross is False
    eng, _ = _engine([1] * 10)
    assert eng.run_cycle()["action"] == "BUY"


def test_ingresso_solo_dopo_un_incrocio_nuovo():
    eng, _ = _engine([1, 1, 1, 1, 1, 0, 1, 1, 1, 1], entry_after_new_cross=True)
    first = eng.run_cycle()
    assert first["signal"] == 1 and first["action"] == "HOLD" and first["orders_blocked"] is None
    assert "incrocio nuovo" in first["skipped"]
    cycles = [first] + [eng.run_cycle() for _ in range(5)]
    signals = [s["signal"] for s in cycles]
    assert 0 in signals and signals[0] == 1
    zero = signals.index(0)
    # niente BUY prima dello 0; il primo 1 dopo lo 0 è l'incrocio nuovo e compra
    assert all(s["action"] == "HOLD" for s in cycles[: zero + 1])
    assert cycles[zero + 1]["signal"] == 1 and cycles[zero + 1]["action"] == "BUY"


def test_ingresso_dopo_incrocio_nuovo_si_riarma_a_ogni_avvio():
    eng, _ = _engine([1, 1, 1, 0, 1, 1, 1, 1, 1, 1], entry_after_new_cross=True)
    eng.run_cycle()
    eng.run_cycle()                                   # segnale 0: incrocio possibile
    assert eng._await_cross is False

    async def restart():
        await eng.start()
        await eng.stop()

    asyncio.run(restart())                            # avvio (o presa della staffetta): si riarma
    assert eng._await_cross is True


def test_risposta_dello_stop_dice_che_un_riavvio_lo_perde(reserve):
    main, fake, state = reserve
    state["ok"] = False
    with TestClient(main.app) as client:
        for _ in range(100):
            if client.get("/health").json()["bot_running"]:
                break
            asyncio.run(asyncio.sleep(0.01))
        detail = client.post("/api/bot/stop", headers=KEY).json()["detail"]
        assert "Render si riavvia" in detail and "push su main" in detail
