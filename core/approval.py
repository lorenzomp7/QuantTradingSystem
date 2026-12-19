"""
core/approval.py
================
Ordini in attesa di approvazione (voce 104, BOT_MODE=approval). Modulo puro: nessuna rete, nessun orologio
proprio (l'ora arriva da chi chiama), nessun import del resto del progetto. Non fa parte del sito statico.

Ciclo di vita di un ordine preparato (`PendingApproval.status`):

    pending_approval -> sending -> sent | rejected | refused      («Procedi»: claim, ricontrollo, invio)
    pending_approval -> canceled                                  («Lascia stare»)
    pending_approval -> expired                                   (scadenza raggiunta)

`Approvals.claim` passa da pending_approval a sending sotto un lock: due tocchi su «Procedi» non possono
avere entrambi successo (un solo ordine). Un'attesa sola per simbolo. Dopo una scadenza o un «Lascia stare»
la stessa proposta non si rifà a ogni ciclo: `declined[simbolo]` ricorda il lato, finché il segnale non cambia
lato o l'utente non scrive /riproponi.
"""
from __future__ import annotations

import logging
import secrets
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("quant.approval")

PENDING, SENDING, SENT = "pending_approval", "sending", "sent"
REJECTED, REFUSED, CANCELED, EXPIRED = "rejected", "refused", "canceled", "expired"
STATUSES = (PENDING, SENDING, SENT, REJECTED, REFUSED, CANCELED, EXPIRED)
SIDES = ("BUY", "SELL")
EXPIRED_TEXT = "scaduta"
HISTORY_MAX = 20


def to_dt(value) -> datetime:
    """Istante come `datetime` UTC senza fuso: accetta datetime, pandas.Timestamp o testo ISO 8601."""
    if isinstance(value, str):
        text = value.strip()
        value = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    elif hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime(warn=False)
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def iso(value) -> str:
    return to_dt(value).isoformat(timespec="seconds")


@dataclass
class PendingApproval:
    """Un ordine preparato, non ancora inviato. Il `client_id` è il nome fisso della voce 99."""

    id: str
    client_id: str
    symbol: str
    side: str
    quantity: float
    bar_price: float
    bar: str
    reason: str
    created_at: str
    expires_at: str
    status: str = PENDING
    simulation: bool = True

    def to_dict(self) -> dict:
        return {"id": self.id, "client_id": self.client_id, "symbol": self.symbol, "side": self.side,
                "quantity": self.quantity, "bar_price": self.bar_price, "bar": self.bar, "reason": self.reason,
                "created_at": self.created_at, "expires_at": self.expires_at, "status": self.status,
                "simulation": self.simulation}

    def public(self) -> dict:
        """Per /api/status: tutto tranne il nome fisso interno."""
        out = self.to_dict()
        out.pop("client_id", None)
        return out


def _text(value, name):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} deve essere un testo")
    return value


def _number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0 or value == float("inf"):
        raise ValueError(f"{name} deve essere un numero maggiore di 0")
    return float(value)


def parse_approval(raw) -> PendingApproval:
    """Un ordine in attesa dallo stato salvato; `ValueError` se la forma è sbagliata."""
    if not isinstance(raw, dict):
        raise ValueError("non è un oggetto")
    side = raw.get("side")
    if side not in SIDES:
        raise ValueError(f"side {side!r} non valido")
    if raw.get("status") not in (PENDING, SENDING):
        raise ValueError(f"status {raw.get('status')!r} non valido")
    created, expires = _text(raw.get("created_at"), "created_at"), _text(raw.get("expires_at"), "expires_at")
    to_dt(created), to_dt(expires)                      # ValueError se non sono date
    return PendingApproval(
        id=_text(raw.get("id"), "id"), client_id=_text(raw.get("client_id"), "client_id"),
        symbol=_text(raw.get("symbol"), "symbol"), side=side, quantity=_number(raw.get("quantity"), "quantity"),
        bar_price=_number(raw.get("bar_price"), "bar_price"), bar=_text(raw.get("bar"), "bar"),
        reason=_text(raw.get("reason"), "reason"), created_at=created, expires_at=expires, status=PENDING,
        simulation=bool(raw.get("simulation", True)))


def parse_approvals(raw) -> dict:
    """
    Stato salvato -> {"pending": [PendingApproval], "declined": {simbolo: lato}}. Voci con la forma sbagliata
    si scartano con un WARNING (mai un errore: un archivio con un'attesa illeggibile non ferma il bot); `None`
    o assente = vuoto. Un ordine che era in invio («sending») torna in attesa: scadrà o sarà ritoccato, e il
    nome fisso (voce 99) impedisce comunque un doppio ordine.
    """
    out: dict = {"pending": [], "declined": {}}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        logger.warning("approvals dello stato salvato scartato: non è un oggetto")
        return out
    pending = raw.get("pending", [])
    if not isinstance(pending, list):
        logger.warning("approvals.pending scartato: non è una lista")
        pending = []
    for i, item in enumerate(pending):
        try:
            out["pending"].append(parse_approval(item))
        except (ValueError, TypeError) as exc:
            logger.warning("ordine in attesa n. %d scartato dallo stato salvato: %s", i, exc)
    declined = raw.get("declined", {})
    if isinstance(declined, dict):
        for sym, side in declined.items():
            if isinstance(sym, str) and sym and side in SIDES:
                out["declined"][sym] = side
            else:
                logger.warning("approvals.declined: voce scartata (forma sbagliata)")
    else:
        logger.warning("approvals.declined scartato: non è un oggetto")
    return out


@dataclass
class Approvals:
    """Ordini in attesa, con un lock: i comandi di Telegram arrivano da un thread diverso da quello del ciclo."""

    ttl_minutes: int = 10
    pending: dict = field(default_factory=dict)         # id -> PendingApproval (pending_approval o sending)
    declined: dict = field(default_factory=dict)        # simbolo -> lato
    history: deque = field(default_factory=lambda: deque(maxlen=HISTORY_MAX))
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # ------------------------------------------------------------ Preparazione
    def prepare(self, *, symbol: str, side: str, quantity: float, bar_price: float, bar: str, reason: str,
                client_id: str, now, simulation: bool = True) -> PendingApproval | None:
        """
        Ordine nuovo in attesa, o None se per il simbolo c'è già un'attesa o la stessa proposta è stata
        lasciata cadere (`declined`) e il segnale non è cambiato.
        """
        with self._lock:
            if any(p.symbol == symbol for p in self.pending.values()):
                return None
            if self.declined.get(symbol) == side:
                return None
            start = to_dt(now)
            item = PendingApproval(
                id=secrets.token_hex(4), client_id=client_id, symbol=symbol, side=side, quantity=float(quantity),
                bar_price=float(bar_price), bar=str(bar), reason=reason, created_at=iso(start),
                expires_at=iso(start + timedelta(minutes=self.ttl_minutes)), simulation=simulation)
            self.pending[item.id] = item
            return item

    def waiting(self, symbol: str) -> PendingApproval | None:
        with self._lock:
            return next((p for p in self.pending.values() if p.symbol == symbol), None)

    def get(self, approval_id: str) -> PendingApproval | None:
        with self._lock:
            return self.pending.get(approval_id)

    # ------------------------------------------------------------ Scadenza e tocchi
    def expire(self, now) -> list[PendingApproval]:
        """Chiude le attese scadute (status expired) e le restituisce, per il messaggio «scaduta»."""
        moment, out = to_dt(now), []
        with self._lock:
            for item in list(self.pending.values()):
                if item.status == PENDING and moment >= to_dt(item.expires_at):
                    self._close(item, EXPIRED)
                    self.declined[item.symbol] = item.side
                    out.append(item)
        return out

    def claim(self, approval_id: str, now) -> tuple[PendingApproval | None, str | None]:
        """
        «Procedi»: (ordine, None) se era in attesa e non scaduto (passa a `sending`, una sola volta); altrimenti
        (ordine o None, «scaduta»): sconosciuto, già chiuso, già in invio (doppio tocco) o scaduto adesso.
        """
        moment = to_dt(now)
        with self._lock:
            item = self.pending.get(approval_id)
            if item is None or item.status != PENDING:
                return None, EXPIRED_TEXT
            if moment >= to_dt(item.expires_at):
                self._close(item, EXPIRED)
                self.declined[item.symbol] = item.side
                return item, EXPIRED_TEXT
            item.status = SENDING
            return item, None

    def release(self, approval_id: str) -> None:
        """Rimette in attesa un ordine preso ma non lavorato (ciclo occupato): si può ritoccare."""
        with self._lock:
            item = self.pending.get(approval_id)
            if item is not None and item.status == SENDING:
                item.status = PENDING

    def close(self, approval_id: str, status: str) -> PendingApproval | None:
        """Chiude un ordine preso (sent, rejected o refused)."""
        with self._lock:
            item = self.pending.get(approval_id)
            if item is not None:
                self._close(item, status)
            return item

    def decline(self, approval_id: str) -> PendingApproval | None:
        """«Lascia stare»: annullato se era ancora in attesa; None se non c'era (già chiuso, scaduto, in invio)."""
        with self._lock:
            item = self.pending.get(approval_id)
            if item is None or item.status != PENDING:
                return None
            self._close(item, CANCELED)
            self.declined[item.symbol] = item.side
            return item

    def cancel_all(self) -> list[PendingApproval]:
        """Annulla tutte le attese non in invio (Chiudi tutto e ferma)."""
        with self._lock:
            out = [p for p in self.pending.values() if p.status == PENDING]
            for item in out:
                self._close(item, CANCELED)
            return out

    def sync_declined(self, symbol: str, wanted_side: str | None) -> None:
        """Il segnale è cambiato lato (o non vuole più un ordine): la proposta lasciata cadere si può rifare."""
        with self._lock:
            if self.declined.get(symbol) not in (None, wanted_side):
                del self.declined[symbol]

    def forget_declined(self, symbol: str) -> bool:
        with self._lock:
            return self.declined.pop(symbol, None) is not None

    def _close(self, item: PendingApproval, status: str) -> None:
        item.status = status
        self.pending.pop(item.id, None)
        self.history.append(item)

    # ------------------------------------------------------------ Stato
    def to_state(self) -> dict:
        with self._lock:
            return {"pending": [p.to_dict() for p in self.pending.values()], "declined": dict(self.declined)}

    def load_state(self, raw) -> list[PendingApproval]:
        """Carica lo stato salvato; restituisce le attese caricate (da far scadere o lasciare approvabili)."""
        parsed = parse_approvals(raw)
        with self._lock:
            self.pending = {p.id: p for p in parsed["pending"]}
            self.declined = dict(parsed["declined"])
            return list(self.pending.values())

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [p.public() for p in self.pending.values()]


# ---------------------------------------------------------------- Testi dei messaggi (testo semplice)
SIMULATION_TEXT = "SIMULAZIONE (broker paper): nessun ordine reale"


def details_text(item: PendingApproval, *, protections: str, account: str) -> str:
    """Primo messaggio: i dettagli dell'ordine proposto."""
    lines = [f"Ordine proposto: {item.side} {item.quantity:g} {item.symbol}",
             f"Prezzo della candela: {item.bar_price:.4f} (candela {item.bar})",
             f"Motivo: {item.reason}",
             f"Protezioni: {protections}",
             f"Conto: {account}"]
    if item.simulation:
        lines.insert(0, SIMULATION_TEXT)
    return "\n".join(lines)


def short_text(item: PendingApproval) -> str:
    """Secondo messaggio (con i tasti): una riga con la scadenza."""
    return f"{item.side} {item.symbol}: rispondi entro le {to_dt(item.expires_at):%H:%M} UTC (codice {item.id})"
