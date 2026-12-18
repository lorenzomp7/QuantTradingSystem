"""
core/standby.py
===============
Staffetta del bot fra il server principale (VM Oracle) e quello di riserva (Render), come standby.js di BoatRadar.

Su Render il bot non parte all'avvio (AUTO_START_BOT=false): il relay controlla ogni minuto il /health della VM
(STANDBY_PRIMARY_URL, scritto su Render dal workflow «Staffetta del bot su Render» dal secret VM_HOST) e avvia il bot
quando la VM non risponde da 3 minuti; lo ferma quando la VM risponde di nuovo da 2 minuti. Così, a VM giù, il bot
continua a girare su Render, e a VM tornata ce n'è uno solo. Render resta sveglio durante il guasto perché la
sentinella (sentinella.yml) lo chiama ogni 3 minuti.

L'indirizzo della VM contiene il suo IP: non va mai nei log né nello stato pubblico (/health, /api/status). Dei
guasti della sonda si scrive solo il nome del tipo d'errore (TimeoutError, URLError(gaierror), HTTP 502).

Ordini doppi (D1 del giro 5): mentre il bot gira qui, prima di ogni ordine il motore chiama `gate()`, una sonda
fresca e sincrona della VM; se la VM risponde l'ordine non parte (`signal["skipped"]`), così nei 2 minuti fra il
ritorno della VM e il RELEASE (o con una VM che oscilla) gli ordini restano solo sulla VM.

Stop a mano durante il guasto: `hold()` (lo chiama /api/bot/stop) e la riconciliazione non riavvia più il bot,
finché non arriva /api/bot/start (`resume()`) o la VM torna (RELEASE). Si vede in `status()["manual_stop"]`. Vive
solo nella memoria del processo: un riavvio del server di riserva (deploy di Render a ogni push su main) lo perde.

Kill_switch (voce 102): la VM lo espone in /health (`kill_switch`, fuori da `standby`); la sonda lo legge e, alla
presa, lo si copia nel motore di questo server (solo da spento ad acceso, mai il contrario). Se questo server si
riavvia mentre la VM è già giù, non lo sa.

`status()` (contratto I12, /api/status["standby"]): active, checks, takes, releases, primary_ok, last_error,
check_seconds, down_seconds, up_seconds e, dal giro 5:

* `last_check_mono`, `last_ok_mono`, `fail_since_mono`, `ok_since_mono` (float o None): gli orari di
  `Standby.stats()` sull'orologio monotono del processo, in secondi; utili solo come differenze fra loro. Fino
  al giro 4 si chiamavano last_check, last_ok, fail_since e ok_since ed erano secondi dell'orologio di sistema;
* `last_check_at`, `last_ok_at`, `fail_since_at`, `ok_since_at` (str ISO UTC o None): gli stessi orari come date;

* `gate_skips` (int): ordini non inviati perché la VM rispondeva;
* `last_gate_at` (str ISO UTC o None): ultima sonda del cancello degli ordini;
* `manual_stop` (bool): bot fermato a mano durante il guasto, la staffetta non lo riavvia;
* `probe_error` (str o None): perché l'ultima sonda è fallita, solo il nome del tipo d'errore;
* `take_in_seconds` (float o None): fra quanto il bot parte qui se la VM resta giù (None se non conta);
* `release_in_seconds` (float o None): fra quanto il bot si ferma qui se la VM resta su (None se non conta).
"""

from __future__ import annotations

import asyncio
import json
import math
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Union

from utils.logger import get_logger

logger = get_logger(__name__)

TAKE = "take"
RELEASE = "release"
# Motivo scritto in signal["skipped"] quando un ordine non parte perché la VM risponde.
GATE_SKIP = "VM attiva: ordini solo sulla VM"


@dataclass(frozen=True)
class StandbyOptions:
    check_seconds: float = 60      # ogni quanto si controlla la VM
    down_seconds: float = 180      # VM giù da 3 min → il bot parte qui
    up_seconds: float = 120        # VM di nuovo su da 2 min → il bot si ferma qui
    timeout_seconds: float = 10    # tempo massimo di un controllo

    @classmethod
    def from_values(cls, check=None, down=None, up=None, timeout=None) -> "StandbyOptions":
        """Valori dalle variabili d'ambiente: vuoti, non numerici o negativi → predefiniti."""
        d = cls()

        def pick(value, default):
            try:
                v = float(value)
            except (TypeError, ValueError):
                return default
            return v if math.isfinite(v) and v >= 0 else default

        return cls(
            # almeno 5 s fra due controlli: con 0 la sonda chiamerebbe la VM senza pausa
            check_seconds=max(5.0, pick(check, d.check_seconds)),
            down_seconds=pick(down, d.down_seconds),
            up_seconds=pick(up, d.up_seconds),
            timeout_seconds=pick(timeout, d.timeout_seconds),
        )


class Standby:
    """Parte pura, senza timer né rete: check(ok, now) dopo ogni controllo della VM → TAKE, RELEASE o None."""

    def __init__(self, opts: StandbyOptions = StandbyOptions()) -> None:
        self.o = opts
        self.active = False           # True = il bot è di Render
        self.ok_since: float | None = None
        self.fail_since: float | None = None
        self.checks = 0
        self.last_check: float | None = None
        self.last_ok: float | None = None
        self.takes = 0
        self.releases = 0

    def check(self, ok: bool, now: float) -> str | None:
        if not isinstance(now, (int, float)) or not math.isfinite(now):
            return None
        self.checks += 1
        self.last_check = now
        if ok:
            self.last_ok = now
            self.fail_since = None
            if self.ok_since is None:
                self.ok_since = now
            if self.active and now - self.ok_since >= self.o.up_seconds:
                self.active = False
                self.releases += 1
                return RELEASE
            return None
        self.ok_since = None
        if self.fail_since is None:
            self.fail_since = now
        if not self.active and now - self.fail_since >= self.o.down_seconds:
            self.active = True
            self.takes += 1
            return TAKE
        return None

    def stats(self) -> dict:
        return {
            "active": self.active, "checks": self.checks, "last_check": self.last_check, "last_ok": self.last_ok,
            "fail_since": self.fail_since, "ok_since": self.ok_since, "takes": self.takes, "releases": self.releases,
        }


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _error_name(exc: BaseException) -> str:
    """Nome del tipo d'errore, senza il messaggio (che può contenere il nome host o l'IP della VM)."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {int(exc.code)}"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        return f"URLError({type(reason).__name__})" if isinstance(reason, BaseException) else "URLError"
    return type(exc).__name__


def http_check(url: str, timeout: float) -> tuple[bool, str | None]:
    """(True, None) se la VM risponde 2xx; altrimenti (False, motivo) con il solo nome del tipo d'errore."""
    req = urllib.request.Request(url, headers={"User-Agent": "QuantTradingSystem-standby"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = int(getattr(resp, "status", 0))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, _error_name(exc)
    return (True, None) if 200 <= code < 300 else (False, f"HTTP {code}")


def http_check_flags(url: str, timeout: float) -> tuple[bool, str | None, dict]:
    """
    Come `http_check`, in più legge dal corpo di /health della VM il campo `kill_switch` (voce 102):
    (ok, motivo, {"kill_switch": True | False | None}). None se il corpo non c'è, non è JSON o il campo
    non è un booleano: nessun errore in più, la sonda resta quella di prima.
    """
    req = urllib.request.Request(url, headers={"User-Agent": "QuantTradingSystem-standby"})
    flags: dict = {"kill_switch": None}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = int(getattr(resp, "status", 0))
            if 200 <= code < 300:
                try:
                    value = json.loads(resp.read(65536)).get("kill_switch")
                    flags["kill_switch"] = value if isinstance(value, bool) else None
                except Exception:                 # noqa: BLE001 - corpo assente o non JSON: nessun dato
                    pass
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, _error_name(exc), flags
    return (True, None, flags) if 200 <= code < 300 else (False, f"HTTP {code}", flags)


def http_probe(url: str, timeout: float) -> bool:
    """True se la VM risponde 2xx. Ogni errore (rete, timeout, 5xx) vale come VM giù."""
    return http_check(url, timeout)[0]


# Una sonda restituisce True/False, oppure (ok, motivo) come http_check; se solleva, la VM è giù.
Probe = Callable[[str, float], Union[bool, tuple]]


class StandbyRelay:
    """Collega Standby al motore: avvia il bot su TAKE, lo ferma su RELEASE."""

    def __init__(
        self,
        url: str,
        engine,
        opts: StandbyOptions = StandbyOptions(),
        probe: Probe = http_check_flags,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url = url            # contiene l'IP della VM: mai nei log né nello stato
        self.engine = engine
        self.opts = opts
        self.standby = Standby(opts)
        self._probe = probe
        self._clock = clock
        self._task: asyncio.Task | None = None
        self.primary_ok: bool | None = None
        self.last_error: str | None = None
        self.probe_error: str | None = None     # solo il nome del tipo d'errore, mai l'indirizzo
        self.manual_stop = False                # bot fermato a mano durante il guasto: non si riavvia
        self.vm_kill_switch = False             # ultimo kill_switch visto nel /health della VM (voce 102)
        self.gate_skips = 0
        self.last_gate_at: str | None = None
        # Gli orari di Standby come date (ISO UTC), per /api/status: Standby conta su un orologio monotono.
        self._at: dict[str, str | None] = {"last_check": None, "last_ok": None, "fail_since": None, "ok_since": None}

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _probe_once(self) -> tuple[bool, str | None]:
        """Una sonda sincrona della VM: (risponde?, motivo del guasto). Una sonda che solleva = VM giù."""
        try:
            res = self._probe(self._url, self.opts.timeout_seconds)
        except Exception as exc:
            return False, _error_name(exc)
        if isinstance(res, tuple):
            ok = bool(res[0])
            if ok and len(res) > 2 and isinstance(res[2], dict) and isinstance(res[2].get("kill_switch"), bool):
                self.vm_kill_switch = res[2]["kill_switch"]      # sempre l'ultimo valore letto, anche False
            return ok, (None if ok else (str(res[1]) if len(res) > 1 and res[1] else "VM giù"))
        return bool(res), (None if res else "VM giù")

    async def check_once(self) -> str | None:
        ok, why = await asyncio.to_thread(self._probe_once)
        if ok != self.primary_ok:
            if ok:
                logger.info("Staffetta: la VM risponde")
            else:
                logger.info("Staffetta: la VM non risponde (%s)", why)
        self.primary_ok = ok
        self.probe_error = why
        mono, wall = self._clock(), _utc_iso()
        action = self.standby.check(ok, mono)
        self._stamp(mono, wall)
        try:
            if action == TAKE:
                logger.warning("Staffetta: VM giù da %ds, il bot parte su questo server di riserva",
                               int(self.opts.down_seconds))
            elif action == RELEASE:
                logger.warning("Staffetta: VM di nuovo su da %ds, il bot si ferma su questo server di riserva",
                               int(self.opts.up_seconds))
                if self.manual_stop:
                    logger.info("Staffetta: guasto finito, tolto lo stop a mano")
                self.manual_stop = False
            # riconciliazione a ogni controllo, non solo ai cambi: un bot avviato a mano qui con la VM su si
            # ferma, e un bot morto durante il guasto riparte (non uno fermato a mano: manual_stop)
            if action == TAKE:
                self._copy_kill_switch()        # solo alla presa: «Riprendi» su questo server non si annulla
            if self.standby.active and not self.engine.is_running and not self.manual_stop:
                if action != TAKE:
                    logger.warning("Staffetta: VM ancora giù e bot fermo su questo server: lo riavvio")
                await self.engine.start()
            elif not self.standby.active and self.engine.is_running:
                if action != RELEASE:
                    logger.warning("Staffetta: la VM ha il suo bot, fermo quello acceso qui")
                await self.engine.stop()
            self.last_error = None
        except Exception as exc:  # il relay non deve morire per un errore del motore
            self.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            logger.exception("Staffetta: azione %s non riuscita", action)
        return action

    def _copy_kill_switch(self) -> None:
        """Voce 102: con il bot di questo server al posto della VM, il kill_switch della VM vale anche qui."""
        if self.vm_kill_switch and not getattr(self.engine, "kill_switch", True):
            self.engine.kill_switch = True
            logger.warning("Staffetta: la VM aveva il kill_switch attivo (Chiudi tutto e ferma): nessun nuovo BUY "
                           "su questo server di riserva finché non si preme Riprendi")

    def _stamp(self, mono: float, wall: str) -> None:
        """Date (ISO UTC) degli orari di Standby che il controllo appena fatto ha impostato o tolto."""
        st = self.standby
        for name in self._at:
            value = getattr(st, name)
            if value is None:
                self._at[name] = None
            elif value == mono:
                self._at[name] = wall

    # ------------------------------------------------ Cancello degli ordini e stop a mano
    def gate(self) -> str | None:
        """
        Da chiamare (sincrona, nel thread del ciclo) subito prima di ogni ordine: sonda fresca della VM.
        Se la VM risponde restituisce `GATE_SKIP` (l'ordine non parte), altrimenti None. Non cambia
        `primary_ok` né i tempi della staffetta: presa e rilascio restano quelli del controllo periodico.
        """
        self.last_gate_at = _utc_iso()
        ok, _why = self._probe_once()
        if not ok:
            return None
        self.gate_skips += 1
        logger.warning("Staffetta: la VM risponde, ordine non inviato da questo server di riserva")
        return GATE_SKIP

    def hold(self) -> None:
        """Stop a mano durante il guasto: la riconciliazione non riavvia il bot (fino a resume o RELEASE)."""
        if self.standby.active and not self.manual_stop:
            self.manual_stop = True
            logger.warning("Staffetta: bot fermato a mano durante il guasto della VM; non lo riavvio finché "
                           "non arriva start o la VM torna")

    def resume(self) -> None:
        """Start a mano: toglie lo stop a mano."""
        if self.manual_stop:
            logger.info("Staffetta: bot riavviato a mano, tolto lo stop a mano")
        self.manual_stop = False

    async def _loop(self) -> None:
        while True:
            await self.check_once()
            await asyncio.sleep(self.opts.check_seconds)

    def start(self) -> None:
        if not self.running:
            self._task = asyncio.create_task(self._loop(), name="standby-relay")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    def _countdowns(self) -> tuple[float | None, float | None]:
        """(secondi alla presa, secondi al rilascio) se la VM resta com'è; None dove non si conta."""
        s, now = self.standby, self._clock()
        take = release = None
        if not s.active and s.fail_since is not None:
            take = round(max(0.0, self.opts.down_seconds - (now - s.fail_since)), 1)
        if s.active and s.ok_since is not None:
            release = round(max(0.0, self.opts.up_seconds - (now - s.ok_since)), 1)
        return take, release

    def status(self) -> dict:
        take, release = self._countdowns()
        stats = self.standby.stats()
        times = {}
        for name in self._at:
            times[f"{name}_mono"] = stats.pop(name)
            times[f"{name}_at"] = self._at[name]
        return {**stats, **times, "primary_ok": self.primary_ok, "last_error": self.last_error,
                "check_seconds": self.opts.check_seconds, "down_seconds": self.opts.down_seconds,
                "up_seconds": self.opts.up_seconds, "gate_skips": self.gate_skips,
                "last_gate_at": self.last_gate_at, "manual_stop": self.manual_stop,
                "probe_error": self.probe_error, "take_in_seconds": take, "release_in_seconds": release}
