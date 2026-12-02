"""
core/standby.py
===============
Staffetta del bot fra il server principale (VM Oracle) e quello di riserva (Render), come standby.js di BoatRadar.

Su Render il bot non parte all'avvio (AUTO_START_BOT=false): il relay controlla ogni minuto il /health della VM
(STANDBY_PRIMARY_URL, scritto su Render dal workflow «Staffetta del bot su Render» dal secret VM_HOST) e avvia il bot
quando la VM non risponde da 3 minuti; lo ferma quando la VM risponde di nuovo da 2 minuti. Così, a VM giù, il bot
continua a girare su Render, e a VM tornata ce n'è uno solo. Render resta sveglio durante il guasto perché la
sentinella (sentinella.yml) lo chiama ogni 3 minuti.

L'indirizzo della VM contiene il suo IP: non va mai nei log né nello stato pubblico (/health, /api/status).
"""

from __future__ import annotations

import asyncio
import math
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable

from utils.logger import get_logger

logger = get_logger(__name__)

TAKE = "take"
RELEASE = "release"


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


def http_probe(url: str, timeout: float) -> bool:
    """True se la VM risponde 2xx. Ogni errore (rete, timeout, 5xx) vale come VM giù."""
    req = urllib.request.Request(url, headers={"User-Agent": "QuantTradingSystem-standby"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= int(getattr(resp, "status", 0)) < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


class StandbyRelay:
    """Collega Standby al motore: avvia il bot su TAKE, lo ferma su RELEASE."""

    def __init__(
        self,
        url: str,
        engine,
        opts: StandbyOptions = StandbyOptions(),
        probe: Callable[[str, float], bool] = http_probe,
        clock: Callable[[], float] = time.time,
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

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def check_once(self) -> str | None:
        try:
            ok = bool(await asyncio.to_thread(self._probe, self._url, self.opts.timeout_seconds))
        except Exception:  # una sonda che solleva conta come VM giù
            ok = False
        if ok != self.primary_ok:
            logger.info("Staffetta: la VM %s", "risponde" if ok else "non risponde")
        self.primary_ok = ok
        action = self.standby.check(ok, self._clock())
        try:
            if action == TAKE:
                logger.warning("Staffetta: VM giù da %ds, il bot parte su questo server di riserva",
                               int(self.opts.down_seconds))
            elif action == RELEASE:
                logger.warning("Staffetta: VM di nuovo su da %ds, il bot si ferma su questo server di riserva",
                               int(self.opts.up_seconds))
            # riconciliazione a ogni controllo, non solo ai cambi: un bot avviato a mano qui con la VM su si
            # ferma, e un bot fermato (o morto) durante il guasto riparte
            if self.standby.active and not self.engine.is_running:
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

    def status(self) -> dict:
        return {**self.standby.stats(), "primary_ok": self.primary_ok, "last_error": self.last_error,
                "check_seconds": self.opts.check_seconds, "down_seconds": self.opts.down_seconds,
                "up_seconds": self.opts.up_seconds}
