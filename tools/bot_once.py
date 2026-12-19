"""
tools/bot_once.py
=================
Un ciclo del bot con stato su disco: è il bot quando gira su GitHub Actions
(senza VM), una volta ogni ora.

    python -m tools.bot_once --state-dir state

Legge da `state/` il registro del paper broker e lo stato precedente, esegue un
ciclo di `TradingEngine` (dati -> segnale -> ordine), poi riscrive:

* `broker.json`  stato completo del PaperBroker (verificato al caricamento)
* `status.json`  come `/api/status`, più `mode` e il numero totale di cicli
* `logs.json`    ultimi log, come `/api/logs`
* `equity.csv`   una riga per ciclo: ora, prezzo, equity, posizione, azione

La dashboard su GitHub Pages pubblica questi file. Con `BOT_ENABLED=false` il
ciclo si salta ma lo stato si riscrive (badge STOPPED). Esce con 1 se il ciclo
fallisce, dopo aver salvato lo stato con l'errore.

Ordini sospesi a lungo (punto 64): `blocked_cycles` in status.json conta i cicli
di fila con ordini sospesi (dati mock di ripiego o vecchi, dati insufficienti) e
torna a 0 al primo ciclo valido. Quando arriva a `BLOCKED_CYCLES_LIMIT` (6), e poi
ogni `BLOCKED_REPEAT_EVERY` (24) cicli, salvato lo stato il programma scrive una riga
`::error::` ed esce con `BLOCKED_EXIT_CODE` (3), così la run diventa rossa e GitHub
manda l'e-mail; negli altri cicli ancora sospesi scrive solo `::warning::`. Un errore
(1) ha la precedenza. Un `blocked_cycles` non valido riparte da 0 con un avviso.

Protezioni (voce 23, `RISK_*`): il loro stato (picco, pausa, stop scattato) passa da una run
all'altra in `status.json` (`risk_state`, solo se accese). Uno `risk_state` illeggibile non
ferma il bot: le protezioni ripartono da zero (picco dall'equity attuale, nessuna pausa) con un
`::warning::` nella run e un avviso nei log. Una pausa non conta mai tra i cicli sospesi.

Blocco dei nuovi BUY per la qualità delle candele (giro 7, `DATA_QUALITY_BLOCK=true`): da quando dura
(`quality_blocked_since`) e l'ultimo avviso (`quality_alerted_at`) passano da una run all'altra in
`status.json`, come `entry_await_cross`, e ci sono solo con il blocco acceso. Se i nuovi BUY restano sospesi
da più di 2 ore il bot scrive un `::warning::` (avviso giallo, non una run rossa), poi ogni 2 ore. Non conta
mai tra i cicli sospesi (`blocked_cycles`): le uscite passano. Valori illeggibili ripartono da zero con un
`::warning::`.

Tutto ciò che il ciclo scrive su stdout (log compresi) sta tra `::stop-commands::`
e il token che riattiva i comandi di GitHub Actions: un testo nei log non può
diventare un comando. Le annotazioni del bot si scrivono dopo.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.logger import InMemoryLogHandler, get_logger, setup_logging  # noqa: E402

# `config.py` valida la configurazione già all'import (`settings = Settings()`): un valore
# sbagliato (per esempio SLIPPAGE_BPS=abc) non deve far morire il processo prima di aver
# scritto l'errore in status.json, altrimenti la pagina mostra l'ultimo stato buono.
# Solo l'errore di `config` è «configurazione non valida»: un ValueError che nasce importando
# il motore o il broker è un difetto del codice e deve emergere com'è.
_CONFIG_ERROR: Exception | None = None
try:
    from config import Settings  # noqa: E402
except ValueError as _exc:
    Settings = TradingEngine = PaperBroker = strategy_log_line = parse_uncertain_symbols = None  # type: ignore[assignment,misc]
    _CONFIG_ERROR = _exc
if _CONFIG_ERROR is None:
    from core.engine import TradingEngine, strategy_log_line  # noqa: E402
    from core.pipeline import parse_uncertain_symbols  # noqa: E402
    from execution.broker import PaperBroker  # noqa: E402

logger = get_logger("bot_once")
MAX_LOGS = 300
BLOCKED_CYCLES_LIMIT = 6      # 6 cicli orari di fila con ordini sospesi = 6 ore senza operare
BLOCKED_EXIT_CODE = 3
BLOCKED_REPEAT_EVERY = 24     # dopo la prima, una run rossa (e un'e-mail) al giorno finché dura
EQUITY_FIELDS = ["timestamp", "price", "cash", "equity", "position", "action", "data_source", "orders_blocked"]
# Motivo dell'ordine eseguito quando non è il segnale (stop delle protezioni, "risk_stop_loss", I7):
# colonna in fondo, aggiunta al file solo la prima volta che serve (con le protezioni spente il file
# resta quello di sempre).
EQUITY_REASON = "order_reason"


def _append_equity(path: Path, row: dict) -> None:
    """
    Aggiunge una riga a equity.csv. Le colonne sono quelle del file (o `EQUITY_FIELDS` per un file
    nuovo); se la riga ha un `order_reason` e il file non ha ancora la colonna, il file si riscrive
    una volta con la colonna in fondo (vuota nelle righe di prima).
    """
    reason = row.get(EQUITY_REASON) or ""
    fields = list(EQUITY_FIELDS)
    rows: list[dict] | None = None
    if path.exists():
        with path.open(newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            fields = list(reader.fieldnames or EQUITY_FIELDS)
            if reason and EQUITY_REASON not in fields:
                rows = list(reader)
    if reason and EQUITY_REASON not in fields:
        fields.append(EQUITY_REASON)
    if rows is not None:                                   # migrazione: una volta sola
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", newline="", encoding="utf-8") as fh:
            # extrasaction="ignore": una riga più lunga dell'intestazione (chiave None) non blocca.
            w = csv.DictWriter(fh, fieldnames=fields, restval="", extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        tmp.replace(path)
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, restval="", extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow({**row, EQUITY_REASON: reason})


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _read_logs(state_dir: Path) -> tuple[list, str | None]:
    """
    Log salvati e, se `logs.json` non è leggibile o non è un elenco, il motivo:
    in quel caso si riparte da un registro vuoto (i log sono solo un diario).
    """
    try:
        logs = _read_json(state_dir / "logs.json", [])
        if not isinstance(logs, list):
            raise ValueError(f"atteso un elenco, trovato {type(logs).__name__}")
        return logs, None
    except ValueError as exc:      # JSONDecodeError e UnicodeDecodeError sono ValueError
        return [], f"{type(exc).__name__}: {exc}"


def _count(prev: dict, name: str) -> int:
    """Contatore non negativo di status.json (0 se manca: stato di una versione precedente)."""
    value = prev.get(name, 0)
    if not (isinstance(value, int) and not isinstance(value, bool) and value >= 0):
        raise ValueError(f"status.json: {name} deve essere un intero non negativo, trovato {value!r}")
    return value


def _saved_quality_reasons(prev: dict) -> tuple[list | None, str | None]:
    """
    Ultimi motivi del blocco della qualità (`data.quality.block_reasons`) salvati in status.json e, se la forma
    è sbagliata, il problema. Campi assenti (stato di prima o nessun ciclo) non sono un problema.
    """
    from core.engine import QUALITY_BLOCK_REASONS

    data = prev.get("data")
    if data is None:
        return None, None
    if not isinstance(data, dict):
        return None, f"data deve essere un oggetto, trovato {type(data).__name__}"
    quality = data.get("quality")
    if quality is None:
        return None, None
    if not isinstance(quality, dict):
        return None, f"data.quality deve essere un oggetto, trovato {type(quality).__name__}"
    reasons = quality.get("block_reasons")
    if reasons is None:
        return None, None
    if not (isinstance(reasons, list) and all(r in QUALITY_BLOCK_REASONS for r in reasons)):
        return None, f"data.quality.block_reasons non valido ({reasons!r})"
    return reasons, None


def _annotation(text: str) -> str:
    """Testo sicuro per un comando di GitHub Actions (`::error::`): niente a capo né `%` grezzi."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _saved_exits_status(engine, saved) -> dict | None:
    """
    `strategy_exits` di /api/status ricalcolato dallo stato delle uscite che resta su disco (`saved`, il
    `strategy_exit` dell'ultimo segnale salvato), quando broker.json non si riscrive e lo stato in memoria
    (un'uscita mai salvata) non vale.
    """
    from core.pipeline import StrategyExits

    exits = StrategyExits.from_params(engine.strategy.params)
    if exits is None:
        return None
    state = saved.get("state") if isinstance(saved, dict) else None
    if state is not None:
        try:
            exits.load_state(state)
        except ValueError as exc:
            exits.note = f"stato delle uscite della strategia illeggibile ({exc}): si ricostruisce"
    return exits.status()


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, default=str, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def _fail_before_cycle(state_dir: Path, handler: InMemoryLogHandler, error: str) -> int:
    """
    Ciclo non eseguito (configurazione o stato non validi): il conto non si
    tocca, l'errore va in status.json e nei log della pagina, la run esce con 1.
    """
    logger.error(error)
    logging.getLogger().removeHandler(handler)
    try:
        prev = json.loads((state_dir / "status.json").read_text(encoding="utf-8"))
        assert isinstance(prev, dict)
    except Exception:
        prev = {}
    prev.update({"mode": "github-actions", "running": False, "last_error": error,
                 "written_at": datetime.now(timezone.utc).isoformat()})
    _write_json(state_dir / "status.json", prev)
    logs, _ = _read_logs(state_dir)
    _write_json(state_dir / "logs.json", (logs + handler.get_logs(limit=MAX_LOGS))[-MAX_LOGS:])
    return 1


def run(state_dir: Path, enabled: bool, annotations: list | None = None) -> int:
    """
    Un ciclo con stato su disco; restituisce il codice d'uscita. Le annotazioni per GitHub
    Actions (livello, testo) vanno in `annotations` se c'è (le scrive `main`), altrimenti su stdout.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    handler = InMemoryLogHandler(capacity=MAX_LOGS)
    try:
        if _CONFIG_ERROR is not None:
            raise _CONFIG_ERROR
        cfg = Settings()
    except ValueError as exc:  # variabile d'ambiente non valida (FEE_BPS, SLIPPAGE_BPS)
        setup_logging("INFO")      # non LOG_LEVEL: potrebbe essere sbagliato anche quello
        logging.getLogger().addHandler(handler)
        return _fail_before_cycle(state_dir, handler, f"Configurazione non valida, ciclo non eseguito: {exc}")
    try:
        setup_logging(cfg.log_level)
        bad_level = None
    except (ValueError, TypeError):
        setup_logging("INFO")
        bad_level = cfg.log_level
    logging.getLogger().addHandler(handler)
    if bad_level is not None:
        logger.warning("LOG_LEVEL=%r non valido: uso INFO.", bad_level)

    try:
        prev = _read_json(state_dir / "status.json", {})
        # JSON valido ma di forma sbagliata ([1, 2], "cycles": "abc", "last_rejection": 5):
        # è uno stato non valido come gli altri, da scrivere sulla pagina, non un errore più avanti.
        if not isinstance(prev, dict):
            raise ValueError(f"status.json deve contenere un oggetto, trovato {type(prev).__name__}")
        prev_cycles = _count(prev, "cycles")
        try:
            prev_blocked = _count(prev, "blocked_cycles")
        except ValueError as exc:    # il contatore è solo un avviso: non deve fermare il bot
            logger.warning("%s: blocked_cycles riparte da 0.", exc)
            prev_blocked = 0
        # Simboli bloccati da un esito incerto (voce 99): forma sbagliata = stato non valido, ciclo non eseguito.
        prev_uncertain = parse_uncertain_symbols(prev.get("uncertain_symbols"))
        prev_kill = prev.get("kill_switch", False)      # voce 102: assente = spento, non booleano = errore
        if not isinstance(prev_kill, bool):
            raise ValueError(f"status.json: kill_switch deve essere true o false, trovato {prev_kill!r}")
        prev_rejection = prev.get("last_rejection") or None
        if prev_rejection is not None and not isinstance(prev_rejection, (list, tuple)):
            raise ValueError(f"status.json: last_rejection deve essere un elenco, trovato {prev_rejection!r}")
        # Conto nuovo solo se broker.json non c'è: un file che esiste si carica sempre, e uno
        # «vuoto» ({}, null, "") è uno stato non valido, non una ripartenza dal capitale iniziale.
        broker_path = state_dir / "broker.json"
        if broker_path.exists():
            broker = PaperBroker.from_state(json.loads(broker_path.read_text(encoding="utf-8")))
        else:
            broker = PaperBroker(initial_cash=cfg.initial_capital, fee_bps=cfg.fee_bps,
                                 slippage_bps=cfg.slippage_bps)
        loaded_state = broker.to_state()   # il conto com'è su disco (o nuovo), prima del ciclo
        # Per i prossimi ordini valgono commissione e slippage della configurazione, anche se
        # lo stato è nato con altri valori: gli ordini salvati non cambiano (vedi set_costs).
        for name, (old, new) in broker.set_costs(fee_bps=cfg.fee_bps, slippage_bps=cfg.slippage_bps).items():
            logger.info("Paper broker: %s da %s a %s bps per i prossimi ordini (%s).",
                        name, old, new, name.upper())
    except Exception as exc:  # JSON illeggibile, registro alterato o incoerente
        # Il conto non si tocca (niente ripartenza da zero): l'errore va sulla pagina e la run fallisce.
        return _fail_before_cycle(
            state_dir, handler, f"Stato salvato non valido, ciclo non eseguito: {type(exc).__name__}: {exc}")
    try:
        engine = TradingEngine(cfg, broker=broker)
    except Exception as exc:  # finestre incoerenti, DATA_SOURCE sconosciuta, ...
        return _fail_before_cycle(
            state_dir, handler,
            f"Configurazione non valida, ciclo non eseguito: {type(exc).__name__}: {exc}")
    # Come `_loop` del ciclo continuo: anche i log della modalità senza VM dicono quale strategia gira.
    logger.info("%s", strategy_log_line(engine))
    warnings: list[str] = []      # annotazioni ::warning:: da scrivere alla fine (comandi riattivati)
    risk_prev = prev.get("risk_state")
    if engine.protection is not None and risk_prev is not None:
        try:
            engine.protection.load_state(risk_prev)
        except (ValueError, TypeError) as exc:
            # Solo un diario delle protezioni: ripartire da zero è prudente (nessuna pausa in corso
            # va persa in silenzio: lo dicono l'avviso e i log), fermare il bot no.
            note = f"status.json: risk_state illeggibile ({exc}): le protezioni ripartono da zero."
            logger.warning("%s", note)
            warnings.append(note)
    engine.executor.uncertain_symbols = prev_uncertain
    engine.kill_switch = prev_kill
    if engine.approvals is not None:
        # Voce 104: ordini in attesa dal ciclo di prima (status.json); qui non c'è polling di Telegram, quindi nessun
        # tocco può arrivare: le scadute si chiudono (e il primo ciclo lo fa), nessuna parte da sola.
        engine.approvals.load_state(prev.get("approvals"))
        logger.warning("BOT_MODE=approval: sul bot a GitHub Actions non c'è il polling di Telegram, quindi nessun "
                       "nuovo ordine della strategia (BUY e vendite) viene proposto; protezioni e uscite delle "
                       "protezioni restano attive. L'approvazione funziona solo sulla VM o su Render.")
    engine.cycles = prev_cycles
    engine.started_at = prev.get("started_at") or datetime.now(timezone.utc).isoformat()
    engine.last_run_at = prev.get("last_run_at")
    engine.last_signal = prev.get("last_signal")
    if prev_rejection:
        engine._last_rejection = tuple(prev_rejection)
    if cfg.entry_after_new_cross:
        # ENTRY_AFTER_NEW_CROSS: ogni run è un processo nuovo, ma non un «avvio» del bot. L'attesa
        # dell'incrocio passa da status.json; in uno stato di prima, senza il campo, si deduce dall'ultimo
        # segnale salvato (uno 0 su dati buoni ha già armato l'incrocio). Senza stato è il primo avvio.
        saved = prev.get("entry_await_cross")
        if isinstance(saved, bool):
            engine._await_cross = saved
        elif isinstance(prev.get("last_signal"), dict):
            last = prev["last_signal"]
            engine._await_cross = not (last.get("signal") == 0 and not last.get("orders_blocked"))
    if cfg.data_quality_block:
        # Blocco per la qualità delle candele: da quando dura, ultimo avviso e ultimi motivi, da status.json (giro 7).
        # Valori di forma sbagliata non fermano il bot: si riparte da zero con un avviso.
        reasons, problem = _saved_quality_reasons(prev)
        try:
            note = engine.restore_quality_block(prev.get("quality_blocked_since"), prev.get("quality_alerted_at"),
                                                reasons)
        except Exception as exc:     # difesa: lo stato è solo un diario del blocco
            engine.restore_quality_block(None, None)
            note = f"{type(exc).__name__}: {exc}"
        note = "; ".join(n for n in (problem, note) if n)
        if note:
            note = f"status.json: {note}: il blocco della qualità delle candele riparte da zero."
            logger.warning("%s", note)
            warnings.append(note)
    # Letti prima del ciclo, con il raccoglitore dei log ancora attivo: se logs.json è rovinato
    # l'avviso finisce nel nuovo registro e la run non fallisce dopo aver già operato.
    old_logs, logs_problem = _read_logs(state_dir)
    if logs_problem:
        logger.warning("logs.json non leggibile (%s): il registro dei log riparte da vuoto.", logs_problem)

    code, error = 0, None
    try:
        if enabled:
            engine.run_cycle()
        else:
            logger.info("Bot disattivato (BOT_ENABLED=false): ciclo saltato.")
    except Exception as exc:
        code, error = 1, f"{type(exc).__name__}: {exc}"
        logger.error("Ciclo non riuscito: %s", error)
    # Cicli di fila con ordini sospesi: cambia solo se il ciclo è davvero girato (non con il bot
    # disattivato né con un ciclo fallito, che non dicono nulla sui dati).
    blocked_cycles, blocked_alert, red = prev_blocked, None, False
    if enabled and engine.cycles > prev_cycles:
        # Solo le sospensioni vere: il blocco della qualità delle candele (DATA_QUALITY_BLOCK) ferma solo i
        # nuovi BUY e lascia passare le uscite, quindi il bot opera e non è un ciclo «sospeso».
        reason = getattr(engine, "last_hard_block", (engine.last_signal or {}).get("orders_blocked"))
        blocked_cycles = prev_blocked + 1 if reason else 0
        if reason and blocked_cycles >= BLOCKED_CYCLES_LIMIT:
            # Run rossa (e-mail di GitHub) al sesto ciclo e poi ogni 24; negli altri solo un avviso.
            red = (blocked_cycles - BLOCKED_CYCLES_LIMIT) % BLOCKED_REPEAT_EVERY == 0
            blocked_alert = (f"Ordini sospesi da {blocked_cycles} cicli di fila: il bot non opera "
                             f"({reason}). Vedi «Stato del bot» nella pagina.")
            (logger.error if red else logger.warning)("%s", blocked_alert)
    if enabled and engine.cycles > prev_cycles and getattr(engine, "quality_alert", None):
        # Nuovi BUY sospesi da più di 2 ore (DATA_QUALITY_BLOCK): avviso giallo, il bot opera (le uscite passano).
        warnings.append(f"{engine.quality_alert}. Vedi «Stato del bot» nella pagina.")
    # Ultima difesa prima di sovrascrivere il conto: lo stato da salvare deve ricaricarsi. Se
    # non si ricarica, broker.json resta quello di prima e la run fallisce con l'errore sulla pagina.
    broker_state = None
    try:
        try:
            broker_state = broker.to_state()
            PaperBroker.from_state(json.loads(json.dumps(broker_state)))
        except Exception as exc:
            broker_state = None
            code = 1
            problem = f"Stato del broker non salvato (non si ricaricherebbe): {type(exc).__name__}: {exc}"
            sig = engine.last_signal if engine.cycles > prev_cycles else None
            order = (sig or {}).get("order")
            if order:
                # L'ordine di questo ciclo esiste solo in memoria: la pagina non deve darlo per fatto.
                outcome = {"filled": "eseguito", "rejected": "rifiutato"}.get(order.get("status"), "inviato")
                note = (f"{order.get('side')} {order.get('quantity')} {order.get('symbol')} "
                        f"{outcome} in memoria ma non salvato: stato del broker non valido")
                problem += f"; ordine di questo ciclo non salvato: {note}"
                # Niente ordine in pagina (non esiste su disco); `order_saved` dice perché manca.
                engine.last_signal = {**sig, "action": "HOLD", "skipped": note, "order": None,
                                      "order_saved": False}
            logger.error("%s", problem)
            error = f"{error}; {problem}" if error else problem
            # Lo stato si costruisce sul conto rimasto su disco (con i costi della configurazione,
            # come nel ciclo), non su quello in memoria mai salvato.
            try:
                saved = PaperBroker.from_state(loaded_state)
                saved.set_costs(fee_bps=cfg.fee_bps, slippage_bps=cfg.slippage_bps)
                engine.broker = saved
            except Exception as exc2:  # non dovrebbe succedere: lo stato caricato era valido
                logger.error("Conto su disco non ricaricabile per la pagina: %s: %s", type(exc2).__name__, exc2)

        try:
            status = engine.status()
        except Exception as exc:  # status.json e logs.json si scrivono comunque
            code = 1
            problem = f"Stato del bot non calcolabile: {type(exc).__name__}: {exc}"
            logger.error("%s", problem)
            error = f"{error}; {problem}" if error else problem
            status = {k: v for k, v in prev.items() if k not in {"last_error", "written_at"}}
            status.update({"cycles": engine.cycles, "last_run_at": engine.last_run_at,
                           "last_signal": engine.last_signal})
            try:
                status["account"] = PaperBroker.from_state(broker_state or loaded_state).get_account()
            except Exception:
                status["account"] = prev.get("account")
    finally:
        logging.getLogger().removeHandler(handler)

    # La memoria del BUY rifiutato va con il conto: se broker.json non si riscrive resta quella di
    # prima, altrimenti il prossimo ciclo salterebbe un BUY mai rifiutato dal conto su disco (o lo
    # ripeterebbe, se un BUY eseguito solo in memoria l'aveva azzerata).
    rejection = engine._last_rejection if broker_state is not None else prev_rejection
    # Lo stato delle protezioni va con il conto, come la memoria del rifiuto: se broker.json non si
    # riscrive (ordine solo in memoria, per esempio uno stop) resta quello di prima.
    status.pop("risk_state", None)
    if engine.protection is not None:
        risk_state = engine.protection.to_state() if broker_state is not None else risk_prev
        if risk_state is not None:
            status["risk_state"] = risk_state
    # Simboli bloccati (voce 99): sempre quelli del motore, non vanno con il conto: più blocco, mai meno.
    status.update(engine.controls_status())
    if engine.approvals is not None:
        status["approvals"] = engine.approvals.to_state()      # voce 104: come nell'archivio
    status.update({
        "running": enabled,
        "mode": "github-actions",
        "schedule": os.getenv("BOT_SCHEDULE", "ogni ora"),
        "last_error": error or status.get("last_error"),
        "last_rejection": list(rejection) if rejection else None,
        "blocked_cycles": blocked_cycles,
        "written_at": datetime.now(timezone.utc).isoformat(),
    })
    # Anche lo stato delle uscite della strategia (voce 37b) va con il conto: con broker.json riscritto è quello
    # vero del motore, anche se il ciclo è fallito dopo un'uscita; senza, resta quello dell'ultimo segnale salvato.
    sig = status.get("last_signal")
    if getattr(engine, "exits", None) is not None:
        if broker_state is not None:
            if engine.cycles == prev_cycles or not isinstance(sig, dict):
                # Ciclo non riuscito (o non eseguito): lo stato del motore, anche se last_signal era null (status.json
                # perso). Così uno stato ricostruito in questo ciclo non si ricostruisce di nuovo saltando una candela.
                engine._load_exits()
                base = sig if isinstance(sig, dict) else {}
                status["last_signal"] = {**base, "strategy_exit": {"state": engine.exits.to_state(), "fired": None}}
        else:
            old = prev.get("last_signal")
            old = old.get("strategy_exit") if isinstance(old, dict) else None
            if isinstance(sig, dict):
                sig = {k: v for k, v in sig.items() if k != "strategy_exit"}
                if old is not None:
                    sig["strategy_exit"] = old
                status["last_signal"] = sig
            # Anche `strategy_exits` in alto dice lo stato che si salva, non quello in memoria (uscita mai salvata).
            status["strategy_exits"] = _saved_exits_status(engine, old)
    status.pop("entry_await_cross", None)
    status.pop("quality_blocked_since", None)
    status.pop("quality_alerted_at", None)
    if cfg.data_quality_block:
        status["quality_blocked_since"] = engine._quality_blocked_since
        status["quality_alerted_at"] = engine._quality_alerted_at
    if cfg.entry_after_new_cross:
        status["entry_await_cross"] = bool(engine._await_cross)
    if status.get("data") is None and prev.get("data"):
        status["data"] = prev["data"]          # ciclo saltato: resta l'ultima provenienza nota
    # False: broker.json non è stato riscritto e `account` è il conto rimasto su disco.
    status["broker_saved"] = broker_state is not None
    if broker_state is not None:
        _write_json(state_dir / "broker.json", broker_state)
    _write_json(state_dir / "status.json", status)
    logs = old_logs + handler.get_logs(limit=MAX_LOGS)
    _write_json(state_dir / "logs.json", logs[-MAX_LOGS:])

    # Una riga per ciclo riuscito su dati veri: con la serie mock di ripiego il prezzo è finto.
    fallback = bool(engine.last_data_info and engine.last_data_info.fallback)
    if enabled and not error and not fallback:
        acct, sig = status["account"], status["last_signal"] or {}
        order = sig.get("order") or {}
        try:
            _append_equity(state_dir / "equity.csv", {
                "timestamp": status["last_run_at"], "price": sig.get("close"), "cash": acct.get("cash"),
                "equity": acct.get("equity"), "position": acct.get("positions", {}).get(cfg.symbol, 0),
                "action": sig.get("action"), "data_source": sig.get("data_source"),
                "orders_blocked": sig.get("orders_blocked") or "",
                # Solo il motivo di un ordine eseguito (quello di un rifiuto è un messaggio d'errore).
                EQUITY_REASON: order.get("reason") if order.get("status") == "filled" else "",
            })
        except (OSError, ValueError, csv.Error) as exc:   # UnicodeDecodeError è un ValueError
            # Conto e stato sono già salvati: la storia dell'equity è solo un diario. Niente riga
            # (né colonna order_reason) in questa run, un avviso nella run invece di una run rossa.
            note = (f"equity.csv illeggibile ({type(exc).__name__}: {exc}): riga di questa run non scritta; "
                    "conto e stato sono salvati. Controlla o rinomina il file.")
            logger.warning("%s", note)
            warnings.append(note)
    notes = [("warning", text) for text in warnings]
    if code == 0 and blocked_alert:
        # GitHub Actions la mostra nella run; con il codice 3 la run diventa rossa.
        notes.append(("error" if red else "warning", blocked_alert))
    for note in notes:
        if annotations is None:
            print(f"::{note[0]}::{_annotation(note[1])}", flush=True)
        else:
            annotations.append(note)
    if code == 0 and blocked_alert:
        return BLOCKED_EXIT_CODE if red else 0
    return code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Un ciclo del bot con stato su disco (GitHub Actions).")
    ap.add_argument("--state-dir", type=Path, default=Path("state"))
    args = ap.parse_args(argv)
    enabled = os.getenv("BOT_ENABLED", "true").strip().lower() not in {"false", "0", "no", "off"}
    # Comandi di GitHub Actions spenti mentre il ciclo scrive i log: un motivo con «\n::error::»
    # resta testo. Il token è casuale, quindi nessun log può riattivarli prima del tempo.
    token = secrets.token_hex(16)
    annotations: list = []
    print(f"::stop-commands::{token}", flush=True)
    try:
        code = run(args.state_dir, enabled, annotations)
    except Exception:
        # Traceback nei log ora, con i comandi ancora spenti: dopo «::<token>::» sarebbe attivo.
        logger.exception("Errore inatteso di bot_once: stato forse non scritto.")
        code = 1
    finally:
        sys.stderr.flush()
        print(f"::{token}::", flush=True)
    for level, text in annotations:
        print(f"::{level}::{_annotation(text)}", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
