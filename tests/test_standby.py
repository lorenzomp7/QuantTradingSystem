"""Staffetta del bot fra la VM Oracle (principale) e Render (riserva), come standby.js di BoatRadar.

Render avvia il bot solo quando la VM non risponde da 3 minuti e lo ferma quando la VM risponde di nuovo da
2 minuti: mai due bot accesi insieme per più del tempo di un controllo.
"""
import asyncio

import pytest

from core.standby import Standby, StandbyOptions, StandbyRelay

OPTS = StandbyOptions(check_seconds=60, down_seconds=180, up_seconds=120, timeout_seconds=10)


def test_principale_su_nessuna_azione():
    s = Standby(OPTS)
    for t in range(0, 1000, 60):
        assert s.check(True, t) is None
    assert s.active is False


def test_prende_il_bot_dopo_3_minuti_di_guasto():
    s = Standby(OPTS)
    assert s.check(False, 0) is None
    assert s.check(False, 60) is None
    assert s.check(False, 179) is None
    assert s.check(False, 180) == "take"
    assert s.active is True
    # una sola presa per guasto
    assert s.check(False, 240) is None


def test_un_controllo_riuscito_azzera_il_conto_del_guasto():
    s = Standby(OPTS)
    s.check(False, 0)
    s.check(False, 120)
    s.check(True, 150)            # la VM risponde: si ricomincia a contare
    assert s.check(False, 200) is None
    assert s.check(False, 379) is None
    assert s.check(False, 380) == "take"


def test_lascia_il_bot_dopo_2_minuti_di_vm_di_nuovo_su():
    s = Standby(OPTS)
    s.check(False, 0)
    assert s.check(False, 180) == "take"
    assert s.check(True, 300) is None
    assert s.check(True, 360) is None
    assert s.check(True, 420) == "release"
    assert s.active is False
    st = s.stats()
    assert st["takes"] == 1 and st["releases"] == 1


def test_vm_che_oscilla_non_lascia_il_bot():
    s = Standby(OPTS)
    s.check(False, 0)
    s.check(False, 180)
    s.check(True, 240)
    s.check(False, 300)           # ricade: si riparte da capo con i 2 minuti
    assert s.check(True, 360) is None
    assert s.check(True, 420) is None
    assert s.check(True, 480) == "release"


def test_tempo_non_valido_ignorato():
    s = Standby(OPTS)
    assert s.check(False, float("nan")) is None
    assert s.stats()["checks"] == 0


def test_opzioni_non_valide_tornano_ai_valori_predefiniti():
    o = StandbyOptions.from_values(check="x", down="-5", up="", timeout=None)
    assert (o.check_seconds, o.down_seconds, o.up_seconds, o.timeout_seconds) == (60, 180, 120, 10)
    o = StandbyOptions.from_values(check="5", down="30", up="20", timeout="3")
    assert (o.check_seconds, o.down_seconds, o.up_seconds, o.timeout_seconds) == (5, 30, 20, 3)


class FakeEngine:
    def __init__(self):
        self.is_running = False
        self.starts = 0
        self.stops = 0

    async def start(self):
        self.starts += 1
        started = not self.is_running
        self.is_running = True
        return started

    async def stop(self):
        self.stops += 1
        stopped = self.is_running
        self.is_running = False
        return stopped


def _relay(answers, engine, clock):
    """Relay con sonda e orologio finti: answers è la sequenza delle risposte della VM."""
    it = iter(answers)
    return StandbyRelay("https://vm.example/health", engine, OPTS, probe=lambda url, timeout: next(it), clock=clock)


def test_relay_avvia_e_ferma_il_bot():
    engine = FakeEngine()
    now = [0.0]
    relay = _relay([False] * 4 + [True] * 3, engine, lambda: now[0])

    async def run():
        for _ in range(7):
            await relay.check_once()
            now[0] += 60

    asyncio.run(run())
    assert engine.starts == 1 and engine.stops == 1
    assert engine.is_running is False
    st = relay.status()
    assert st["active"] is False and st["takes"] == 1 and st["releases"] == 1
    assert st["primary_ok"] is True
    # l'indirizzo della VM (con l'IP) non esce mai dallo stato pubblico
    assert "vm.example" not in repr(st)


def test_relay_errore_della_sonda_conta_come_vm_giu():
    engine = FakeEngine()
    now = [0.0]

    def probe(url, timeout):
        raise OSError("rete")

    relay = StandbyRelay("https://vm.example/health", engine, OPTS, probe=probe, clock=lambda: now[0])

    async def run():
        for _ in range(4):
            await relay.check_once()
            now[0] += 60

    asyncio.run(run())
    assert engine.is_running is True and relay.status()["primary_ok"] is False


def test_relay_loop_si_ferma_pulito():
    engine = FakeEngine()
    relay = StandbyRelay("https://vm.example/health", engine,
                         StandbyOptions(check_seconds=0.01, down_seconds=0, up_seconds=0, timeout_seconds=1),
                         probe=lambda url, timeout: False)

    async def run():
        relay.start()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if engine.is_running:
                break
        await relay.stop()

    asyncio.run(run())
    assert engine.starts == 1
    assert relay.running is False


@pytest.mark.parametrize("code,ok", [(200, True), (204, True), (301, False), (502, False)])
def test_sonda_http(monkeypatch, code, ok):
    import urllib.error
    import urllib.request

    from core import standby

    class Resp:
        status = code

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        if code >= 400:
            raise urllib.error.HTTPError(req.full_url, code, "x", {}, None)
        return Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert standby.http_probe("https://vm.example/health", 5) is ok


def test_make_relay_solo_sul_server_di_riserva():
    import dataclasses

    import main
    from config import Settings

    base = Settings()
    assert main.make_relay(dataclasses.replace(base, standby_primary_url="", auto_start_bot=False), main.engine) is None
    # sulla VM (bot sempre acceso) la staffetta non ha senso: ignorata
    assert main.make_relay(dataclasses.replace(base, standby_primary_url="https://vm.example/health",
                                               auto_start_bot=True), main.engine) is None
    r = main.make_relay(dataclasses.replace(base, standby_primary_url="https://vm.example/health",
                                            auto_start_bot=False, standby_down_seconds="30"), main.engine)
    assert isinstance(r, StandbyRelay) and r.opts.down_seconds == 30 and r.opts.check_seconds == 60


def test_api_mostra_la_staffetta_senza_indirizzo(monkeypatch):
    from fastapi.testclient import TestClient

    import main

    fake = StandbyRelay("https://vm.example/health", main.engine,
                        StandbyOptions(check_seconds=3600, down_seconds=0, up_seconds=0, timeout_seconds=1),
                        probe=lambda url, timeout: False)
    monkeypatch.setattr(main, "relay", fake)
    with TestClient(main.app) as client:
        # il primo controllo (VM giù, down 0 s) avvia il bot su questo server
        for _ in range(50):
            h = client.get("/health").json()
            if h["bot_running"]:
                break
            import time
            time.sleep(0.02)
        assert h["bot_running"] is True
        assert h["standby"] == {"active": True, "primary_ok": False}
        st = client.get("/api/status").json()
        assert st["standby"]["takes"] == 1
        assert "vm.example" not in client.get("/api/status").text + client.get("/health").text
    assert fake.running is False


def test_senza_staffetta_health_invariato():
    from fastapi.testclient import TestClient

    import main

    assert main.relay is None
    with TestClient(main.app) as client:
        assert "standby" not in client.get("/health").json()
        assert "standby" not in client.get("/api/status").json()


def test_riconciliazione_ferma_un_bot_acceso_a_mano_con_la_vm_su():
    engine = FakeEngine()
    now = [0.0]
    relay = _relay([True, True], engine, lambda: now[0])
    engine.is_running = True                     # avviato a mano su Render mentre la VM gira
    asyncio.run(relay.check_once())
    assert engine.is_running is False and engine.stops == 1


def test_riconciliazione_riavvia_il_bot_fermato_durante_il_guasto():
    engine = FakeEngine()
    now = [0.0]
    relay = _relay([False] * 6, engine, lambda: now[0])

    async def run():
        for _ in range(4):                       # t=0..180: presa
            await relay.check_once()
            now[0] += 60
        engine.is_running = False                # fermato a mano o morto
        await relay.check_once()

    asyncio.run(run())
    assert engine.is_running is True and engine.starts == 2


def test_controllo_minimo_5_secondi():
    assert StandbyOptions.from_values(check="0").check_seconds == 5


def test_avvio_a_mano_rifiutato_sul_server_di_riserva_con_la_vm_su(monkeypatch):
    from fastapi.testclient import TestClient

    import main

    fake = StandbyRelay("https://vm.example/health", main.engine, OPTS, probe=lambda url, timeout: True)
    monkeypatch.setattr(main, "relay", fake)
    with TestClient(main.app) as client:
        r = client.post("/api/bot/start", headers={"X-API-Key": "test-key"})
        assert r.status_code == 409 and "VM" in r.json()["detail"]
        assert client.get("/health").json()["bot_running"] is False


def test_stop_non_perde_una_task_partita_nel_frattempo():
    import main
    from core.engine import TradingEngine

    eng = TradingEngine(main.settings)

    async def run():
        old = asyncio.get_running_loop().create_future()   # la task vecchia, non ancora finita
        eng._task, eng._stop_event = old, asyncio.Event()
        stop = asyncio.create_task(eng.stop())
        await asyncio.sleep(0)                               # stop aspetta la task vecchia
        new = asyncio.create_task(asyncio.sleep(10))         # start partito nel frattempo
        eng._task = new
        old.set_result(None)
        await stop
        assert eng._task is new, "stop ha perso la task nuova: un bot che nessuno può più fermare"
        new.cancel()

    asyncio.run(run())
