"""
main.py
=======
Entry point di QuantTradingSystem.

Avvia un server FastAPI che espone:
    GET  /                    -> dashboard web (stato bot, segnali, backtest, log)
    GET  /health              -> health check (usato dal deploy e da Docker)
    GET  /config.js           -> indirizzo dell'API per la dashboard (vuoto: stesso server)
    GET  /api/status          -> stato del bot, ultimo segnale, account
    POST /api/bot/start       -> avvia il loop di trading        (protetto)
    POST /api/bot/stop        -> ferma il loop di trading        (protetto)
    POST /api/bot/run-once    -> esegue un singolo ciclo         (protetto; Idempotency-Key facoltativo)
    POST /api/bot/flatten     -> vende la posizione, ferma il bot, kill_switch (protetto; Idempotency-Key facoltativo)
    POST /api/bot/resume      -> toglie il kill_switch, non riavvia il bot (protetto)
    POST /api/bot/unblock     -> toglie un simbolo da uncertain_symbols (?symbol=, protetto; voce 99)
    GET  /api/signals         -> storico dei segnali generati
    GET  /api/bot/equity      -> andamento del conto del bot, una riga per ciclo (limit=)
    GET  /api/bot/equity/monthly -> mesi del conto paper del bot, Buy & Hold e medie dei mesi interi (reserve)
    GET  /api/backtest        -> backtest della strategia (senza parametri: configurazione del bot;
                                 engine=events: backtest a eventi con il PaperBroker)
    GET  /api/backtest/costs  -> stesso backtest con commissioni ×1/×2/×3 e slippage 0/5 bps
    GET  /api/backtest/holdout       -> parametri scelti sul training, verifica sul test   (503 se occupato)
    GET  /api/backtest/monte-carlo   -> trade chiusi rimescolati o ricampionati, bande     (503 se occupato)
    GET  /api/backtest/signal-study  -> rendimento a 1/5/20 barre dopo ogni ingresso       (503 se occupato)
    GET  /api/backtest/grid          -> griglia SMA in campione (≤ 400 celle) e Buy & Hold  (503 se occupato)
    GET  /api/backtest/multi         -> stesso backtest su 1–6 simboli, con Buy & Hold e media (503 se occupato)
                                 dataset=<impronta> (backtest, costi e studi tranne multi): stessi dati di una
                                 prova precedente, senza scaricarli; 404 se non più disponibili (contratto I17)
    POST /api/jobs?kind=…     -> calcolo in background (stessi parametri della GET), 202 con l'id (contratto I16)
    GET  /api/jobs/{id}       -> stato, avanzamento, errore o risultato (JSON identico alla GET)
    POST /api/jobs/{id}/cancel -> annulla il calcolo (ferma il processo figlio; il download dei dati finisce prima)
    GET  /api/jobs/stats      -> lavori accesi, runner, in corso e in coda (nessun id)
    GET  /api/logs            -> ultimi log applicativi
    GET  /api/data-health     -> provenienza ed età dei dati (503 se mock di ripiego o vecchi)
    GET  /docs                -> documentazione OpenAPI interattiva (Swagger)

Gli endpoint "protetti" richiedono l'header `X-API-Key` se la variabile
d'ambiente CONTROL_API_KEY è impostata (fortemente consigliato in produzione,
dato che il servizio è pubblicamente raggiungibile).

La dashboard può stare anche su GitHub Pages: CORS_ORIGINS elenca le origini
autorizzate a chiamare l'API dal browser.

Avvio locale:
    uvicorn main:app --reload --port 10000
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response

from config import settings
from core.engine import CycleBusy, TradingEngine
from core.standby import StandbyOptions, StandbyRelay
from core.telegram_bot import TelegramBot, TelegramClient   # voce 104: fuori da PY_FILES (usa la rete)
from strategy.quant_model import (
    DEFAULT_STRATEGY,
    resolve_position_size,
    strategy_from_params,
)
from utils.data_fetcher import (
    BACKTEST_INTERVALS,
    BACKTEST_PERIODS,
    backtest_bars_per_year,
    check_bar_count,
    max_period,
    resolve_backtest_range,
)
from utils.dataset_store import DatasetStore
from utils.logger import get_logger, memory_handler, setup_logging
from web.jobs import error_for
from web.report import (
    LENS_EMPTY_REASON,
    LENS_ERROR_CHARS,
    LENS_FETCH_REASON,
    LENS_INCOMPLETE_REASON,
    LENS_MOCK_REASON,
    DatasetUnavailableError,
    LensSpec,
    backtest_response,
    check_dataset,
    check_lens_request,
    dataset_sha256,
    lens_frame,
    lens_levels,
    lens_spec as make_lens_spec,
    parse_dataset,
    parse_strategy_query,
    strategies_response,
)

__version__ = "1.0.0"

setup_logging(settings.log_level)
logger = get_logger("quant.main")

engine = TradingEngine(settings)


def make_relay(cfg, eng) -> StandbyRelay | None:
    """
    Staffetta solo sul server di riserva: STANDBY_PRIMARY_URL impostata e bot non avviato all'avvio.
    Il cancello degli ordini (`eng.order_gate = relay.gate`) lo collega il lifespan, non questa funzione:
    così un relay creato e mai avviato (i test lo fanno con main.engine) non tocca il motore.
    """
    if not cfg.standby_primary_url:
        if cfg.render and not cfg.auto_start_bot:
            logger.warning("Server di riserva (Render) senza STANDBY_PRIMARY_URL e con AUTO_START_BOT=false: "
                           "se la VM si ferma il bot non parte qui. Rilancia il workflow «Staffetta del bot "
                           "su Render».")
        return None
    if cfg.auto_start_bot:
        logger.error("STANDBY_PRIMARY_URL ignorata: con AUTO_START_BOT=true il bot gira già sempre qui")
        return None
    opts = StandbyOptions.from_values(cfg.standby_check_seconds, cfg.standby_down_seconds, cfg.standby_up_seconds)
    return StandbyRelay(cfg.standby_primary_url, eng, opts)


relay = make_relay(settings, engine)


def make_telegram(cfg, eng, rel) -> TelegramBot | None:
    """
    Canale Telegram dell'approvazione (voce 104): solo con TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID, che restano nelle
    variabili d'ambiente (mai nei log, nei messaggi o nelle API). Collega `eng.notify`. Il polling lo avvia il
    lifespan e lo fa solo il bot attivo (VM, o Render dopo la presa della staffetta).
    """
    if not (cfg.telegram_bot_token and cfg.telegram_chat_id):
        if cfg.bot_mode == "approval":
            logger.error("BOT_MODE=approval senza TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID: nessun nuovo ordine della "
                         "strategia finché Telegram non è configurato (protezioni e uscite attive)")
        elif cfg.telegram_bot_token or cfg.telegram_chat_id:
            logger.warning("Telegram non attivo: servono insieme TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID")
        return None
    tg = TelegramBot(TelegramClient(cfg.telegram_bot_token), cfg.telegram_chat_id, eng, relay=rel,
                     stop_all=lambda command_id: _flatten(command_id), ttl_minutes=cfg.approval_ttl_minutes)
    eng.notify = tg.notify
    logger.info("Telegram configurato (BOT_MODE=%s, scadenza %d minuti)", cfg.bot_mode, cfg.approval_ttl_minutes)
    return tg


telegram = make_telegram(settings, engine, relay)
# Dati delle ultime prove per `dataset=` (voce 24, contratto I17): archivio in /tmp, non persistente.
dataset_store = DatasetStore.from_settings(settings)
logger.info(dataset_store.describe())
DASHBOARD_HTML = (Path(__file__).parent / "templates" / "dashboard.html").read_text(encoding="utf-8")


# ------------------------------------------------------------- Lifecycle
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Avvio/arresto ordinato: il bot si ferma pulito quando il container si riavvia."""
    logger.info(
        "Avvio %s v%s (env=%s, broker=%s, data=%s, symbol=%s, candele=%s)",
        settings.app_name, __version__, settings.environment,
        settings.broker, settings.data_source, settings.symbol, settings.data_interval,
    )
    if not settings.control_api_key:
        logger.warning("CONTROL_API_KEY non impostata: gli endpoint di controllo sono pubblici!")
        if settings.jobs_require_api_key:
            logger.error("JOBS_REQUIRE_API_KEY=true senza CONTROL_API_KEY: i calcoli in background restano "
                         "chiusi (503) finché la chiave non è impostata")
    if settings.auto_start_bot:
        await engine.start()
    gated = relay
    if gated is not None:
        logger.info("Server di riserva: il bot parte qui solo se la VM non risponde (staffetta)")
        # prima di ogni ordine una sonda fresca della VM: con la VM su l'ordine non parte (D1, giro 5)
        engine.order_gate = gated.gate
        gated.start()
    if telegram is not None:
        await telegram.start()

    yield

    if telegram is not None:
        await telegram.stop()
    if gated is not None:
        await gated.stop()
    # Calcoli in background: annulla la coda e ferma il processo figlio prima di fermare il bot.
    await asyncio.to_thread(jobs.shutdown)
    await engine.stop()
    if gated is not None and engine.order_gate == gated.gate:
        engine.order_gate = None
    logger.info("Shutdown completato.")


app = FastAPI(
    title=settings.app_name,
    version=__version__,
    description="Sistema di trading quantitativo con dashboard di monitoraggio.",
    lifespan=lifespan,
)

# Risposte compresse quando il browser le accetta: un backtest intraday (curva, trade e barre del
# grafico) arriva a qualche MB di JSON, che compresso diventa una frazione.
app.add_middleware(GZipMiddleware, minimum_size=1024)

# La dashboard pubblicata su GitHub Pages chiama l'API da un'altra origine.
if settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST"],
        # Idempotency-Key: «Esegui un ciclo» della dashboard (Piano 54); le origini restano quelle di CORS_ORIGINS.
        allow_headers=["X-API-Key", "Idempotency-Key"],
    )


async def run_job(job, what: str):
    """
    Esegue un calcolo bloccante in un thread e traduce gli errori in risposte HTTP.

    ValueError (parametri o dati non validi) -> 422; ogni altra eccezione -> 502
    con il nome dell'errore. Un 500 grezzo uscirebbe senza header CORS e la
    dashboard su GitHub Pages vedrebbe solo "Failed to fetch".
    """
    try:
        return await asyncio.to_thread(job)
    except HTTPException:
        raise
    except Exception as exc:  # rete, Yahoo, bug: va comunque raccontato al client
        # Stesse regole dei calcoli in background (web/jobs.py): ValueError → 422, il resto → 502.
        code, detail = error_for(exc, what)
        if code == 502:
            logger.exception("%s non riuscito", what)
        raise HTTPException(status_code=code, detail=detail) from exc


# ------------------------------------------------------------ Sicurezza
def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    """Dependency che protegge gli endpoint di controllo."""
    expected = settings.control_api_key
    if not expected:
        return
    if not x_api_key or not secrets.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API key mancante o non valida")


# ------------------------------------------------------------- Endpoints
@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def dashboard() -> str:
    return DASHBOARD_HTML


@app.get("/config.js", include_in_schema=False)
async def dashboard_config() -> Response:
    # Su GitHub Pages questo file imposta window.QTS_API; qui l'API è sullo stesso server.
    return Response("// API sullo stesso server della dashboard\n", media_type="text/javascript")


@app.get("/health", tags=["system"])
async def health() -> dict:
    out = {"status": "ok", "version": __version__, "bot_running": engine.is_running,
           # voce 102: la staffetta di Render lo legge alla presa (fuori da `standby`, che legge la sentinella)
           "kill_switch": bool(engine.kill_switch)}
    if relay is not None:
        # letto dalla sentinella e dalla dashboard: il bot è di Render perché la VM è giù?
        out["standby"] = {"active": relay.standby.active, "primary_ok": relay.primary_ok}
    return out


def approval_block(eng, tg, cfg) -> dict | None:
    """
    /api/status["approval"] (voce 104): modalità, scadenza, stato di Telegram e ordini in attesa. Mai il token né
    l'id della chat. None (chiave assente) con BOT_MODE=auto e Telegram non configurato: la risposta resta quella di sempre.
    """
    if eng.approvals is None and tg is None:
        return None
    base = eng.approval_status() or {"mode": "auto", "ttl_minutes": cfg.approval_ttl_minutes, "pending": []}
    base["telegram"] = tg.status() if tg is not None else {
        "configured": False, "active_reader": False, "ok": None, "last_error": None, "last_ok_at": None}
    return {"mode": base["mode"], "ttl_minutes": base["ttl_minutes"], "telegram": base["telegram"],
            "pending": base["pending"]}


@app.get("/api/status", tags=["bot"])
async def get_status() -> dict:
    out = engine.status()
    out.update(engine.controls_status())       # voci 99 e 102: simboli bloccati (e kill_switch)
    if relay is not None:
        out["standby"] = relay.status()
    block = approval_block(engine, telegram, settings)
    if block is not None:                      # voce 104: solo con BOT_MODE=approval o Telegram configurato
        out["approval"] = block
    return out


RESERVE_BUSY_DETAIL = "Server di riserva: il bot gira sulla VM, qui parte da solo solo se la VM non risponde"


def _reserve_conflict() -> None:
    """409 sul server di riserva con la VM su: il bot gira là, un secondo bot avrebbe un conto suo."""
    if relay is not None and not relay.standby.active:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=RESERVE_BUSY_DETAIL)


@app.post("/api/bot/start", tags=["bot"], dependencies=[Depends(require_api_key)])
async def start_bot() -> dict:
    _reserve_conflict()
    if relay is not None:
        relay.resume()                 # durante il guasto: toglie lo stop a mano
    started = await engine.start()
    return {"started": started, "running": engine.is_running,
            "detail": "Bot avviato" if started else "Bot già in esecuzione"}


@app.post("/api/bot/stop", tags=["bot"], dependencies=[Depends(require_api_key)])
async def stop_bot() -> dict:
    """
    Ferma il bot. Sul server di riserva durante il guasto della VM lo stop vale come stop a mano: la staffetta
    non lo riavvia (lo si vede in /api/status["standby"]["manual_stop"]) finché non arriva start o la VM torna.
    Lo stop a mano vive nella memoria del processo: un riavvio di Render (deploy a ogni push su main) lo perde.
    """
    held = relay is not None and relay.standby.active
    if held:
        relay.hold()
    stopped = await engine.stop()
    detail = "Bot fermato" if stopped else "Bot non in esecuzione"
    if held:
        detail += ("; server di riserva con la VM giù: la staffetta non lo riavvia finché non premi Avvia, "
                   "la VM torna o Render si riavvia (per esempio a ogni push su main)")
    return {"stopped": stopped, "running": engine.is_running, "detail": detail}


_SYMBOL_PATTERN = r"^[A-Za-z0-9.^=_-]+$"


@app.post("/api/bot/unblock", tags=["bot"], dependencies=[Depends(require_api_key)])
async def unblock_symbol(symbol: str = Query(..., min_length=1, max_length=32, pattern=_SYMBOL_PATTERN)) -> dict:
    """
    Toglie `symbol` da `uncertain_symbols` (voce 99): un ordine dall'esito incerto lo aveva bloccato e chi
    sblocca ha controllato a mano il broker. Il simbolo va nella query (non nel corpo: CORS non ammette
    `Content-Type`). 404 se il simbolo non è bloccato.
    """
    _reserve_conflict()
    try:
        out = engine.unblock(symbol)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"{symbol} non è bloccato per esito incerto") from None
    return out


# «Esegui un ciclo» a prova di doppio tocco (Piano 54). La dashboard manda un header
# Idempotency-Key nuovo a ogni comando: una seconda richiesta con la stessa chiave entro 30 s
# dalla fine del ciclo riceve la risposta della prima (anche un 502) senza eseguire un altro
# ciclo, e se il primo è ancora in corso ne aspetta l'esito invece di ricevere 409. Il ciclo gira
# in un task staccato dalla richiesta: se la richiesta viene annullata (client che chiude) il
# ciclo, che nel suo thread potrebbe inviare un ordine, resta legato alla chiave e chi riprova
# riceve il suo esito vero. Il 409 «ciclo già in esecuzione» non ha effetti e libera la chiave.
# Memoria nel processo, al massimo 100 chiavi (le più vecchie già concluse escono per prime).
# Senza header tutto come prima. La chiave si guarda solo dopo il controllo di X-API-Key.
IDEMPOTENCY_TTL_SECONDS = 30.0
IDEMPOTENCY_MAX_KEYS = 100
_IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9-]{1,64}")
_clock = time.monotonic   # sostituibile nei test


class _OnceEntry:
    """Un comando con la sua chiave: il task del ciclo e, quando è finito, l'esito (status, corpo)."""

    __slots__ = ("done_at", "task", "result")

    def __init__(self, task: asyncio.Future) -> None:
        self.done_at: float | None = None
        self.task = task
        self.result: tuple[int, dict] | None = None


_idempotency: OrderedDict[str, _OnceEntry] = OrderedDict()


async def _cycle() -> tuple[int, dict]:
    """Un ciclo del bot come (status HTTP, corpo): 409 se un ciclo è già in corso (`CycleBusy`), 502 se fallisce."""
    try:
        return 200, await asyncio.to_thread(engine.run_cycle)
    except CycleBusy as exc:   # solo «ciclo già in esecuzione»: NotImplementedError e altri RuntimeError sono 502
        return status.HTTP_409_CONFLICT, {"detail": str(exc)}
    except Exception as exc:
        return status.HTTP_502_BAD_GATEWAY, {"detail": f"Ciclo fallito: {exc}"}


def _forget_old_keys(now: float) -> None:
    """Toglie le chiavi concluse da più di 30 s e, oltre il tetto, le più vecchie concluse."""
    expired = [k for k, e in _idempotency.items()
               if e.done_at is not None and now - e.done_at > IDEMPOTENCY_TTL_SECONDS]
    for key in expired:
        del _idempotency[key]
    done = [k for k, e in _idempotency.items() if e.done_at is not None]
    while len(_idempotency) >= IDEMPOTENCY_MAX_KEYS and done:
        del _idempotency[done.pop(0)]


def _cycle_done(key: str, entry: _OnceEntry, task: asyncio.Future) -> None:
    """Fine del ciclo di una chiave: esito e ora di fine (da qui contano i 30 s); col 409 la chiave si libera."""
    result = (status.HTTP_503_SERVICE_UNAVAILABLE, {"detail": "Ciclo interrotto: riprova."}) if task.cancelled() \
        else task.result()
    if task.cancelled() or result[0] == status.HTTP_409_CONFLICT:
        if _idempotency.get(key) is entry:
            del _idempotency[key]
        return
    entry.result, entry.done_at = result, _clock()


async def _cycle_once(key: str, work=_cycle) -> tuple[int, dict]:
    """Esegue `work` (un ciclo; per «Chiudi tutto» la vendita d'emergenza) una sola volta per `key`."""
    _forget_old_keys(_clock())
    entry = _idempotency.get(key)
    if entry is not None:
        logger.info("run-once ripetuto con la stessa Idempotency-Key: nessun nuovo ciclo")
        if entry.result is not None:
            return entry.result
    elif len(_idempotency) >= IDEMPOTENCY_MAX_KEYS:   # 100 cicli ancora in corso: non succede con un bot solo
        return status.HTTP_503_SERVICE_UNAVAILABLE, {"detail": "Troppi comandi in corso: riprova tra poco."}
    else:
        task = asyncio.ensure_future(work())          # staccato dalla richiesta: un annullamento non lo ferma
        entry = _idempotency[key] = _OnceEntry(task)
        task.add_done_callback(lambda t, k=key, e=entry: _cycle_done(k, e, t))
    try:
        return await asyncio.shield(entry.task)
    except asyncio.CancelledError:
        logger.warning("run-once annullato mentre il ciclo era in corso: il ciclo continua e chi riprova "
                       "con la stessa Idempotency-Key riceve il suo esito")
        raise


@app.post("/api/bot/run-once", tags=["bot"], dependencies=[Depends(require_api_key)])
async def run_once(idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict:
    # Prima della Idempotency-Key: sul server di riserva con la VM su nessun ciclo (e nessun ordine) qui.
    _reserve_conflict()
    if idempotency_key is None:
        code, body = await _cycle()
    elif not _IDEMPOTENCY_KEY.fullmatch(idempotency_key):
        raise HTTPException(status_code=422,
                            detail="Idempotency-Key: da 1 a 64 caratteri tra lettere, cifre e trattini.")
    else:
        code, body = await _cycle_once(idempotency_key)
    if code != 200:
        raise HTTPException(status_code=code, detail=body["detail"])
    return body


FLATTEN_LOCK_TIMEOUT = 60.0     # secondi di attesa di un ciclo in corso prima di rinunciare alla vendita


async def _flatten(command_id: str | None = None) -> tuple[int, dict]:
    """
    «Chiudi tutto e ferma» (voce 102) come (status HTTP, corpo): kill_switch subito, bot fermato, poi in un
    thread la vendita (`engine.flatten`). Sul server di riserva durante il guasto vale come «Ferma».
    """
    if relay is not None and relay.standby.active:
        relay.hold()
    engine.kill_switch = True          # subito: il ciclo in corso o il prossimo non comprano
    was_running = await engine.stop()
    try:
        out = await asyncio.to_thread(engine.flatten, FLATTEN_LOCK_TIMEOUT, command_id)
    except Exception as exc:
        logger.exception("Chiudi tutto e ferma non riuscito")
        return status.HTTP_502_BAD_GATEWAY, {"detail": "Chiudi tutto e ferma non riuscito: il kill_switch è attivo, "
                                                       "controlla la posizione e i log del server"}
    if out["busy"]:
        return status.HTTP_409_CONFLICT, {"detail": f"{out['skipped']} (kill_switch già attivo, bot fermo)"}
    if out["order"] is not None:
        detail = f"Venduto {out['order']['quantity']} {out['order']['symbol']}; bot fermo, kill_switch attivo"
    else:
        detail = f"Nessuna vendita ({out['skipped']}); bot fermo, kill_switch attivo"
    return 200, {"stopped": was_running, "running": engine.is_running, "kill_switch": True, "order": out["order"],
                 "skipped": out["skipped"], "saved": out["saved"], "detail": detail}


@app.post("/api/bot/flatten", tags=["bot"], dependencies=[Depends(require_api_key)])
async def flatten_bot(idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict:
    """
    «Chiudi tutto e ferma» (voce 102): vende l'intera posizione al prezzo dell'ultimo ciclo (motivo
    `manual_flatten`), ferma il bot e salva kill_switch = true nello stato: nessun nuovo BUY, anche dopo un
    riavvio o la presa della staffetta, finché POST /api/bot/resume non lo toglie. Idempotency-Key come
    run-once (stessa memoria, chiave prefissata): un doppio tocco vende una volta. 409 sul server di riserva
    con la VM su, o se un ciclo non finisce entro il tempo di attesa (il kill_switch resta attivo).
    """
    _reserve_conflict()
    if idempotency_key is None:
        code, body = await _flatten()
    elif not _IDEMPOTENCY_KEY.fullmatch(idempotency_key):
        raise HTTPException(status_code=422,
                            detail="Idempotency-Key: da 1 a 64 caratteri tra lettere, cifre e trattini.")
    else:
        code, body = await _cycle_once("flatten:" + idempotency_key, work=lambda: _flatten(idempotency_key))
    if code != 200:
        raise HTTPException(status_code=code, detail=body["detail"])
    return body


@app.post("/api/bot/resume", tags=["bot"], dependencies=[Depends(require_api_key)])
async def resume_bot() -> dict:
    """Toglie il kill_switch (voce 102): i nuovi BUY tornano possibili. Non riavvia il bot: serve Avvia."""
    _reserve_conflict()
    out = engine.resume_buys()
    return {**out, "running": engine.is_running,
            "detail": "kill_switch tolto: i nuovi BUY sono di nuovo possibili" +
                      ("" if engine.is_running else "; il bot è fermo, premi Avvia")}


@app.get("/api/signals", tags=["bot"])
async def get_signals(limit: int = Query(50, ge=1, le=200)) -> list[dict]:
    return list(engine.signal_history)[-limit:]


@app.get("/api/bot/equity", tags=["bot"])
async def get_bot_equity(limit: int = Query(500, ge=1, le=5000)) -> dict:
    """
    Andamento del conto del bot (voce 65, contratto I13): una riga per ciclo su dati veri, dalla più vecchia.
    `source` = "state_db" se letta dall'archivio (STATE_DB_PATH), "state_db+memory" se l'archivio ha scritture
    fallite completate dalla memoria, altrimenti "memory" (si azzera al riavvio).
    """
    return await run_job(lambda: engine.equity(limit), "Storia dell'equity")


@app.get("/api/bot/equity/monthly", tags=["bot"])
async def get_bot_equity_monthly() -> dict:
    """
    Mesi del conto paper del bot (voce 60, contratto I27): rendimento di ogni mese (UTC) dall'ultimo ciclo del mese
    contro l'ultimo del mese prima con cicli, Buy & Hold dal prezzo, mesi parziali e simulati segnalati, medie
    dei soli mesi interi su dati veri (regola in `rule`, core/bot_months.py). `source` = "state_db" (tutti i cicli
    dell'archivio) o "memory" (ultimi cicli del processo); cache di 60 s. `reserve` = questo è il server di
    riserva (Render): i mesi sono quelli del suo conto, non della VM.
    """
    body = await run_job(engine.equity_months, "Mesi del bot")
    return {**body, "reserve": relay is not None}


def _strategy_defaults() -> dict:
    """
    Predefiniti dei campi delle strategie nell'API (contratto I21, decisione 9): finestre SHORT_WINDOW e
    LONG_WINDOW per le medie mobili, STRATEGY_PARAMS per la strategia del bot se è un'altra.
    """
    out = {DEFAULT_STRATEGY: {"short_window": settings.short_window, "long_window": settings.long_window}}
    if settings.strategy != DEFAULT_STRATEGY:
        out[settings.strategy] = dict(settings.strategy_params)
    return out


class BacktestRequest:
    """
    Parametri comuni a /api/backtest e /api/backtest/costs.

    Ciò che manca nella richiesta si prende dalla configurazione del bot
    (`settings`: simbolo, finestre, capitale, commissioni e slippage), così il
    backtest senza parametri è quello della strategia che gira. `position_size_pct`
    è la quota della cassa investita a ogni BUY: senza, vale `POSITION_SIZE_PCT`
    del bot limitata a [0, 100]; se il bot non investe (0) va indicata (422).
    `stop_loss_pct`, `take_profit_pct` e `trailing_pct` (predefinito: spenti) sono gli
    stop della strategia nel backtest; nel bot valgono solo se impostati (STOP_LOSS_PCT,
    TAKE_PROFIT_PCT, TRAILING_PCT, contratto I23), dalla candela chiusa dopo quella
    dell'acquisto con la regola del backtest a eventi `close`. `strategy` (contratto I21) sceglie la
    strategia per nome, con i suoi campi nella query (elenco in /api/strategies); senza è
    `moving_average_crossover` anche se il bot usa un'altra strategia, e i campi di un'altra strategia
    sono un 422. Periodo e
    intervallo seguono `resolve_backtest_range`: senza nessuno dei due valgono
    quelli del bot; con il solo periodo le candele sono giornaliere (come prima
    che esistesse `interval`); con il solo intervallo il periodo è quello del
    bot, ridotto a ciò che la fonte dà per quell'intervallo. Una combinazione
    chiesta in modo esplicito e non valida è un errore 422.
    """

    def __init__(
        self,
        # La richiesta (FastAPI la inietta): serve a leggere i campi della strategia scelta (contratto I21).
        request: Request,
        symbol: str | None = Query(None, min_length=1, max_length=20, description="Predefinito: simbolo del bot"),
        short_window: int | None = Query(None, ge=1, le=400, description="Predefinito: SHORT_WINDOW del bot"),
        long_window: int | None = Query(None, ge=2, le=500, description="Predefinito: LONG_WINDOW del bot"),
        period: str | None = Query(None, max_length=10,
                                   description=f"Uno di {', '.join(BACKTEST_PERIODS)}. Predefinito: periodo del bot"
                                               " (ridotto se troppo lungo per l'intervallo)"),
        interval: str | None = Query(None, max_length=10,
                                     description=f"Uno di {', '.join(BACKTEST_INTERVALS)}. Predefinito: 1d se c'è"
                                                 " period, altrimenti intervallo del bot"),
        initial_capital: float | None = Query(None, ge=1, le=1e12, description="Predefinito: capitale del bot"),
        fee_bps: float | None = Query(None, ge=0, le=500, description="Predefinito: FEE_BPS del bot"),
        execution: str = Query(default="next_open", pattern=r"^(next_open|close)$"),
        slippage_bps: float | None = Query(None, ge=0, le=500, description="Predefinito: SLIPPAGE_BPS del bot"),
        stop_loss_pct: float | None = Query(None, gt=0, lt=100, description="Stop loss in % dal prezzo"
                                            " d'ingresso eseguito (nel bot solo con STOP_LOSS_PCT)"),
        take_profit_pct: float | None = Query(None, gt=0, le=1000, description="Take profit in % dal prezzo"
                                              " d'ingresso eseguito (nel bot solo con TAKE_PROFIT_PCT)"),
        trailing_pct: float | None = Query(None, gt=0, lt=100, description="Trailing stop in % dal massimo"
                                           " delle barre precedenti del trade (nel bot solo con TRAILING_PCT)"),
        position_size_pct: float | None = Query(None, gt=0, le=100,
                                                description="Quota della cassa investita a ogni BUY, in %."
                                                            " Predefinito: POSITION_SIZE_PCT del bot"),
        # Niente pattern/max_length: il 422 deve avere lo stesso testo del sito senza server (parse_dataset).
        dataset: str | None = Query(None, description="Impronta assumptions.dataset_sha256 di una prova: rifà il"
                                                      " calcolo sugli stessi dati (404 se non più disponibili)"),
        # Niente max_length: il 422 deve avere lo stesso testo (troncato) del sito senza server. Il valore si
        # legge da `request.query_params` (parse_strategy_query, con i campi della strategia): qui per la doc.
        strategy: str | None = Query(None, description="moving_average_crossover (predefinita) o rsi_macd_fuzzy:"
                                                       " elenco e parametri in /api/strategies"),
    ) -> None:
        cfg = settings
        # Spazi ai bordi tolti, come nel sito senza server (la risposta riporta il simbolo pulito).
        self.symbol = (cfg.symbol if symbol is None else symbol).strip()
        try:
            if not self.symbol:
                raise ValueError("Il simbolo deve avere da 1 a 20 caratteri.")
            self.period, self.interval = resolve_backtest_range(period, interval, cfg.data_period, cfg.data_interval)
            common = {
                "initial_capital": cfg.initial_capital if initial_capital is None else initial_capital,
                "fee_bps": cfg.fee_bps if fee_bps is None else fee_bps,
                "execution": execution,
                "slippage_bps": cfg.slippage_bps if slippage_bps is None else slippage_bps,
                "position_size_pct": resolve_position_size(position_size_pct, cfg.position_size_pct),
                "stop_loss_pct": stop_loss_pct,
                "take_profit_pct": take_profit_pct,
                "trailing_pct": trailing_pct,
            }
            # Strategia scelta (contratto I21) e suoi campi, letti dalla query con la funzione del sito; le
            # finestre SMA arrivano già convertite dai Query. Senza `strategy`: le medie mobili di sempre.
            self.params = parse_strategy_query(dict(request.query_params), common,
                                               mapped={"short_window": short_window, "long_window": long_window},
                                               defaults=_strategy_defaults())
            # Dopo i parametri del backtest, come static_api._run (stesso ordine degli errori).
            self.dataset = parse_dataset(dataset)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    def load(self):
        """
        Dati, barre per anno e campi comuni della risposta (da chiamare nel thread del calcolo).

        Con `dataset` (contratto I17): 1) i dati dell'archivio con quell'impronta, stesso simbolo,
        intervallo e periodo, senza scaricare nulla; 2) altrimenti i dati di oggi, se hanno quell'impronta;
        3) altrimenti 404. I dati caricati si salvano nell'archivio (un tentativo: mai un errore).
        """
        symbol = self.symbol.upper()
        stored = dataset_store.load(self.dataset, symbol, self.interval, self.period) if self.dataset else None
        if stored is not None:
            data, meta = stored
            source = meta["data_source"]
            check_bar_count(len(data), self.period, self.interval)
        else:
            data, info = engine.fetcher.get_ohlcv_with_info(self.symbol, self.period, self.interval)
            source = info.source
            check_bar_count(len(data), self.period, self.interval)
            try:
                check_dataset(self.dataset, data, symbol, self.interval, self.period)
            except DatasetUnavailableError as exc:
                raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
            _save_dataset(data, {"symbol": symbol, "interval": self.interval, "period": self.period,
                                 "data_source": source})
        bpy = backtest_bars_per_year(self.symbol, self.interval, source)
        tail = {"symbol": symbol, "interval": self.interval, "period": self.period, "data_source": source}
        return data, bpy, tail


_dataset_save_errors: set[str] = set()      # tipi d'errore del salvataggio già scritti nel log (uno per tipo)


def _save_dataset(data, meta: dict) -> None:
    """Salva i dati della prova per `dataset=`; un errore finisce nel log (una volta per tipo), mai nella risposta."""
    if not dataset_store.enabled:
        return
    try:
        dataset_store.save(data, dataset_sha256(data), meta)
    except Exception as exc:
        kind = type(exc).__name__
        if kind not in _dataset_save_errors:
            _dataset_save_errors.add(kind)
            logger.warning("Dati del backtest non salvati per dataset= (%s: %s); il backtest prosegue "
                           "(altri errori dello stesso tipo non si ripetono nel log)", kind, str(exc)[:200])


def _bot_market(req: BacktestRequest) -> bool:
    """Simbolo e candele della richiesta sono quelli del bot (2 BTC non sono 2 azioni SPY)."""
    return req.symbol.upper() == settings.symbol.strip().upper() and req.interval == settings.data_interval


def _backtest_quantity(req: BacktestRequest, engine: str, trade_quantity: float | None,
                       sizer: str | None = None) -> float:
    """
    `trade_quantity` del backtest: senza, quella del bot solo con engine=events su simbolo e candele del bot,
    e solo se la richiesta non chiede un dimensionamento che la esclude (sizer=percent o volatility).
    """
    if trade_quantity is not None:
        return trade_quantity
    if sizer is not None and sizer not in ("auto", "fixed"):
        return 0.0
    return max(settings.trade_quantity, 0.0) if engine == "events" and _bot_market(req) else 0.0


def _backtest_sizing(req: BacktestRequest, engine: str, sizer: str | None, risk_pct: float | None,
                     atr_mult: float | None, atr_window: int | None, trade_quantity: float | None = None) -> dict:
    """
    Dimensionamento chiesto (contratto I19), da controllare con `web.report.check_sizing`. Senza `sizer`:
    `volatility` solo con engine=events su simbolo e candele del bot che usa SIZER=volatility (la regola di
    `_backtest_quantity`) e senza una `trade_quantity` > 0 nella richiesta, altrimenti `auto`. È la regola
    simmetrica di `_backtest_quantity`: ciò che la richiesta dice (quantità o sizer) vince su ciò che il bot
    usa, così engine=events&trade_quantity=2 resta una quantità fissa anche con un bot a volatilità. I numeri
    mancanti sono i SIZER_* del bot.
    """
    if sizer is None:
        asked_quantity = trade_quantity is not None and trade_quantity > 0
        own = (engine == "events" and _bot_market(req) and settings.sizer == "volatility"
               and not asked_quantity)
        sizer = "volatility" if own else "auto"
    return {"sizer": sizer,
            "risk_pct": settings.sizer_risk_pct if risk_pct is None else risk_pct,
            "atr_mult": settings.sizer_atr_mult if atr_mult is None else atr_mult,
            "atr_window": settings.sizer_atr_window if atr_window is None else atr_window}


def _check_lens(req: BacktestRequest, lens: str | None) -> None:
    """`check_lens_request` prima di caricare i dati: 422 con lo stesso testo del sito senza server."""
    try:
        check_lens_request(lens, req.interval, lens_levels(req.params))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _lens_spec(req: BacktestRequest, lens: str | None) -> LensSpec | None:
    """
    `LensSpec` della lente chiesta (contratto I22), nel thread del calcolo dopo `req.load()`: None senza lente o con
    `off`; con un motivo di `check_lens_request` (nessuna barra può essere ambigua) lo spec col motivo, senza
    scaricare nulla; altrimenti le candele della lente (`_load_lens`).
    """
    lens_interval, reason = check_lens_request(lens, req.interval, lens_levels(req.params))
    if lens_interval is None and reason is None:
        return None
    if lens_interval is None:
        return make_lens_spec(lens, max_period(req.period, lens), reason=reason)
    return _load_lens(req, lens_interval)


def _load_lens(req: BacktestRequest, lens_interval: str) -> LensSpec:
    """
    Candele `lens_interval` del simbolo della richiesta per il periodo più lungo che la fonte dà entro quello del
    backtest (`max_period`). Anche con `dataset=` si scaricano oggi (decisione 7 del giro 10). Mai un errore: un
    download fallito (`LENS_FETCH_REASON`), la serie simulata (chiesta o di ripiego), nessuna candela o candele
    scaricate senza high e low numerici o con un indice di date illeggibile (`lens_frame`;
    `LENS_INCOMPLETE_REASON`, senza dettagli interni) danno lo spec col
    motivo, e il backtest usa la regola prudente (stop). Nel log simbolo ed errore vanno con %r (niente righe finte).
    """
    period = max_period(req.period, lens_interval)
    try:
        frame, info = engine.fetcher.get_ohlcv_with_info(req.symbol, period, lens_interval)
    except Exception as exc:  # noqa: BLE001 — rete, Yahoo: la lente non si usa
        error = f"{type(exc).__name__}: {exc}"[:LENS_ERROR_CHARS]
        logger.warning("Lente %s per %r non scaricata (%r): regola prudente", lens_interval, req.symbol, error)
        return make_lens_spec(lens_interval, period, reason=LENS_FETCH_REASON.format(lens=lens_interval, error=error))
    if info.source == "mock" or info.fallback:
        return make_lens_spec(lens_interval, period, reason=LENS_MOCK_REASON.format(lens=lens_interval))
    if frame is None or not len(frame):
        return make_lens_spec(lens_interval, period, reason=LENS_EMPTY_REASON.format(lens=lens_interval))
    try:
        frame = lens_frame(frame)
    except ValueError as exc:
        logger.warning("Lente %s per %r: %s, regola prudente", lens_interval, req.symbol, exc)
        return make_lens_spec(lens_interval, period, reason=LENS_INCOMPLETE_REASON.format(lens=lens_interval))
    return make_lens_spec(lens_interval, period, frame, data_source=info.source)


@app.get("/api/backtest", tags=["strategy"])
async def run_backtest(
    req: BacktestRequest = Depends(),
    engine: str = Query("auto", max_length=20,
                        description="Motore: auto (predefinito: events se c'è una trade_quantity > 0, altrimenti "
                                    "vectorized), vectorized o events (ordini veri del PaperBroker, come il bot; "
                                    "stop, target e trailing compresi)"),
    trade_quantity: float | None = Query(None, description="Quantità fissa per ogni BUY (0 = quota della cassa; "
                                                           "> 0 non con engine=vectorized). Predefinito con "
                                                           "engine=events: TRADE_QUANTITY del bot, se simbolo e "
                                                           "candele sono quelli del bot; altrimenti 0"),
    costs_breakdown: bool = Query(False, description="true: dettaglio dei costi (lordo, commissioni, slippage), "
                                                     "che costa fino a due backtest in più; senza, null"),
    # Dimensionamento (contratto I19): nessun limite qui, così il 422 ha lo stesso testo del sito senza server.
    sizer: str | None = Query(None, max_length=20,
                              description="auto (predefinito: quantità fissa con trade_quantity > 0, altrimenti quota "
                                          "della cassa), percent, fixed o volatility (rischio fisso per trade con "
                                          "l'ATR della candela del segnale; solo col motore a eventi). Predefinito "
                                          "con engine=events: SIZER del bot, se simbolo e candele sono quelli del "
                                          "bot"),
    risk_pct: float | None = Query(None, description="Rischio per trade in % della cassa (0 < x <= 100). "
                                                     "Predefinito: SIZER_RISK_PCT del bot"),
    atr_mult: float | None = Query(None, description="Stop teorico in multipli dell'ATR (0 < x <= 100). "
                                                     "Predefinito: SIZER_ATR_MULT del bot"),
    atr_window: int | None = Query(None, description="Candele dell'ATR di Wilder (1-500). "
                                                     "Predefinito: SIZER_ATR_WINDOW del bot"),
    lens: str | None = Query(None, max_length=10,
                             description="Candele più fini per le barre ambigue (stop e target nella stessa candela): "
                                         "off, 1m, 5m, 15m, 30m o 1h. Servono take profit e stop o trailing; senza, "
                                         "regola prudente (stop)"),
) -> dict:
    """
    Backtest della strategia; senza parametri usa la configurazione del bot, anche intraday.

    `engine` e `trade_quantity` valgono solo qui: `/api/backtest/costs` e gli studi restano
    vettorizzati. `engine=auto` (predefinito) usa il motore a eventi solo se la richiesta porta una
    quantità > 0: senza parametri tutto come prima, e i `params` di /api/status (che hanno
    `trade_quantity`) sono una richiesta valida. Con `engine=events` senza quantità vale quella del
    bot (`TRADE_QUANTITY`, <= 0 = quota) solo se simbolo e candele sono quelli del bot: 2 BTC non
    sono 2 azioni. Con `engine=vectorized` una quantità > 0 è un 422.

    `sizer`, `risk_pct`, `atr_mult`, `atr_window` (contratto I19, `web.report.check_sizing`): con
    sizer=volatility il backtest a eventi compra rischiando `risk_pct`% della cassa con uno stop teorico a
    `atr_mult` × ATR(`atr_window`) della candela del segnale, al massimo `position_size_pct`% della cassa.

    `lens` (contratto I22, `web.report.check_lens_request`): candele più fini (off, 1m, 5m, 15m, 30m, 1h) che
    decidono le sole barre in cui una candela tocca stop e target; senza, o con `off`, risposta di prima. Una scelta
    sconosciuta o una lente non più fine delle candele è un 422, prima di caricare i dati. Si scaricano per il periodo
    più lungo che la fonte dà entro quello del backtest; con la serie simulata, un download fallito, nessuna candela
    o senza take profit e stop (o trailing) la lente non si usa: 200, regola prudente e motivo in
    `assumptions.lens.reason`. Le varianti di `costs_breakdown` usano la stessa lente.
    """
    sizing = _backtest_sizing(req, engine, sizer, risk_pct, atr_mult, atr_window, trade_quantity)
    trade_quantity = _backtest_quantity(req, engine, trade_quantity, sizer)
    _check_lens(req, lens)

    def _job() -> dict:
        data, bpy, tail = req.load()
        lens_spec = _lens_spec(req, lens)      # None senza lente, altrimenti LensSpec (download o motivo)
        # Motore, quantità, ipotesi, impronta dei dati, Buy & Hold e barre del grafico (web/report.py, come il sito statico).
        return backtest_response(strategy_from_params(req.params), data, bpy, tail, engine, trade_quantity,
                                 costs_breakdown, sizing, lens=lens_spec)

    return await run_job(_job, "Backtest")


@app.get("/api/backtest/costs", tags=["strategy"])
async def backtest_costs(req: BacktestRequest = Depends()) -> dict:
    """Sensibilità ai costi: commissioni ×1/×2/×3 e slippage di 0 o 5 bps in più sul prezzo d'esecuzione."""
    from strategy.research import cost_sensitivity

    def _job() -> dict:
        data, bpy, tail = req.load()
        out = cost_sensitivity(strategy_from_params(req.params), data, bars_per_year=bpy)
        out.update(tail)
        return out

    return await run_job(_job, "Backtest dei costi")


# ------------------------------------------- Studi fuori campione (punti 16, 17 e 34 del Piano)
# Stessi parametri del backtest (BacktestRequest) più le opzioni dello studio, lette dalla query
# con le funzioni di web/studies.py, le stesse del sito senza server: un'opzione non valida, un
# parametro ripetuto con valori diversi o uno sconosciuto che somiglia a un parametro noto danno
# 422 con lo stesso testo (`studies.check_query`). Endpoint pubblici e pesanti su una VM da 1 GB: oltre ai limiti di
# web/studies.py (holdout 40 candidati, oppure con method=genetic e seed al massimo 176 valutazioni sul
# training; Monte Carlo n ≤ 2000, bande solo se n·(trade+1) ≤ 2 000 000; segnale 5 orizzonti ≤ 250;
# griglia ≤ 400 celle a blocchi di 1 000 000 di elementi, ≤ 40 celle e 800 000 celle × barre con quota
# < 100% o uscite, almeno 30 barre valutate; multi ≤ 6 simboli, scaricati dentro la coda)
# gira uno studio alla volta nel processo; mentre uno è in corso gli altri ricevono 503 «occupato»
# con Retry-After. Il blocco si prende e si rilascia nel thread del calcolo: una richiesta annullata
# non lo libera prima che il calcolo finisca. Import qui per tenere il blocco separato dal resto.
import threading  # noqa: E402

from fastapi import Request  # noqa: E402

from web import studies  # noqa: E402

_STUDY_GATE = threading.Lock()
STUDY_BUSY_DETAIL = "Studio occupato: ne è già in corso un altro, riprova tra qualche secondo."


def _study_options(request: Request, parse) -> dict:
    """Opzioni dello studio dalla query (`studies.check_query` più `parse`); 422 con lo stesso testo del sito."""
    try:
        return parse(studies.check_query(studies.query_items(request.query_params.multi_items())))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _check_study_strategy(kind: str, req: BacktestRequest) -> None:
    """Training/test e griglia solo per le medie mobili (contratto I21): 422 prima delle opzioni dello studio."""
    try:
        studies.check_study_strategy(kind, req.params)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _run_study(req: BacktestRequest, request: Request, parse, study, what: str, kind: str) -> dict:
    _check_study_strategy(kind, req)
    options = _study_options(request, parse)

    def _work() -> dict:
        data, bpy, tail = req.load()
        out = study(req.params, data, bpy, options)
        out.update(tail)
        return out

    return await run_job(lambda: _gated(_work), what)


def _gated(work):
    """
    Esegue `work` (nel thread del calcolo) solo se nessun altro studio è in corso e nessun calcolo in
    background aspetta il posto (equità: GET ripetute non affamano la coda di /api/jobs); altrimenti 503.
    """
    if jobs.waiting() > 0 or not _STUDY_GATE.acquire(blocking=False):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=STUDY_BUSY_DETAIL,
                            headers={"Retry-After": "5"})
    try:
        return work()
    finally:
        _STUDY_GATE.release()


@app.get("/api/backtest/holdout", tags=["strategy"])
async def backtest_holdout(request: Request, req: BacktestRequest = Depends()) -> dict:
    """
    Un taglio training/test (punto 16): candidati `short_windows` × `long_windows` (corta < lunga, max 40)
    scelti solo sul training, verifica sul test. Opzioni: train_frac (0,5–0,9; 0,7), objective
    (jesse|sharpe|total_return), degrade_threshold (0,5), method (grid|genetic; grid). Con method=genetic
    (contratto I15) le liste danno gli intervalli min–max e la ricerca genetica sceglie solo sul training
    (16 individui × 10 generazioni, al massimo 176 valutazioni; seed 0–4294967295, predefinito 12345);
    la risposta ha "method" e "genetic". Uno studio alla volta (503 se occupato). Rilanciarlo dopo aver
    visto il test equivale a scegliere sul test.
    """
    return await _run_study(req, request, studies.parse_holdout_options, studies.run_holdout, "Studio holdout",
                            "holdout")


@app.get("/api/backtest/monte-carlo", tags=["strategy"])
async def backtest_monte_carlo(request: Request, req: BacktestRequest = Depends()) -> dict:
    """
    Monte Carlo sui trade chiusi del backtest (punto 17): n (1–2000; 1000), seed (12345), method
    (shuffle|bootstrap), bands (true): percentili dell'equity dopo ogni trade, al massimo 200 punti.
    """
    return await _run_study(req, request, studies.parse_mc_options, studies.run_monte_carlo, "Monte Carlo",
                            "monte-carlo")


@app.get("/api/backtest/signal-study", tags=["strategy"])
async def backtest_signal_study(request: Request, req: BacktestRequest = Depends()) -> dict:
    """
    Rendimento a orizzonte fisso dopo ogni ingresso del segnale (punto 34): horizons (max 5, ≤ 250;
    1,5,20), entry (close|next_open; predefinito: execution). Qualità del segnale, non un rendimento.
    """
    return await _run_study(req, request, studies.parse_signal_options, studies.run_signal_study,
                            "Studio del segnale", "signal-study")


@app.get("/api/backtest/grid", tags=["strategy"])
async def backtest_grid(request: Request, req: BacktestRequest = Depends()) -> dict:
    """
    Griglia SMA in campione (voce 15, contratto I10): `short_windows` × `long_windows` (coppie corta < lunga,
    al massimo 400 celle, altrimenti 422) con `metric` (sharpe|total_return|cagr|max_drawdown). Tutte le
    celle sullo stesso periodo, con il Buy & Hold di quel periodo; la migliore è una scelta in campione,
    da verificare in «Training e test» (/api/backtest/holdout).
    """
    return await _run_study(req, request, studies.parse_grid_options, studies.run_grid, "Griglia", "grid")


def _multi_load(req: BacktestRequest, symbol: str):
    """Come BacktestRequest.load, per un simbolo di multi: stessi dati, controllo delle barre e annualizzazione."""
    data, info = engine.fetcher.get_ohlcv_with_info(symbol, req.period, req.interval)
    check_bar_count(len(data), req.period, req.interval)
    return data, backtest_bars_per_year(symbol, req.interval, info.source), info.source


def _log_symbol_error(symbol: str, exc: Exception) -> None:
    """Nella risposta solo il tipo dell'errore; il dettaglio con il traceback resta nel log del server."""
    logger.exception("Backtest su più simboli: %s non riuscito", symbol)


@app.get("/api/backtest/multi", tags=["strategy"])
async def backtest_multi(request: Request, req: BacktestRequest = Depends()) -> dict:
    """
    Stesso backtest su più simboli (voce 18, contratto I11): `symbols` (1–6, separati da virgole) con i
    parametri del backtest (`symbol` non conta). Una riga per simbolo con le metriche di /api/backtest, il
    suo Buy & Hold e lo scarto, più la media semplice; un simbolo che fallisce ha `error` e non ferma gli altri.
    """
    _check_study_strategy("multi", req)
    options = _study_options(request, studies.parse_multi_options)

    def _work() -> dict:
        out = studies.run_multi(req.params, options, lambda symbol: _multi_load(req, symbol),
                                on_error=_log_symbol_error)
        out.update({"interval": req.interval, "period": req.period})
        return out

    return await run_job(lambda: _gated(_work), "Backtest su più simboli")


# ------------------------------------------------ Calcoli in background (voce 22, contratto I16)
# POST /api/jobs con `kind` e gli stessi parametri della GET corrispondente: stessa validazione e stessi
# testi (BacktestRequest, `studies.check_query` e i `parse_*`), poi il calcolo gira in un processo figlio
# (web/jobs.py, web/job_worker.py), uno alla volta, sullo stesso posto degli studi GET. Il nome della
# funzione da eseguire non arriva mai dalla richiesta: JOB_KINDS mappa kind → (testo, preparazione).
# Parametri in query e nessun corpo: dalla dashboard su GitHub Pages è una «simple request» CORS.
import json  # noqa: E402
from typing import Annotated  # noqa: E402

from fastapi.encoders import jsonable_encoder  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from pydantic import Field, TypeAdapter, ValidationError  # noqa: E402

from web import jobs as jobs_api  # noqa: E402
from web.jobs import JobManager, JobsFull, JobsOff, JobSpec  # noqa: E402

def _encode_result(result) -> str:
    """Il risultato come lo codifica FastAPI per la GET (jsonable_encoder più JSONResponse), una volta sola."""
    return json.dumps(jsonable_encoder(result), ensure_ascii=False, allow_nan=False, indent=None,
                      separators=(",", ":"))


jobs = JobManager(gate=_STUDY_GATE, runner=settings.jobs_runner, timeout_seconds=settings.job_timeout_seconds,
                  max_queued=settings.jobs_max_queued, enabled=settings.jobs_enabled,
                  encode_result=_encode_result)


def _with_tail(state: dict):
    """`finish` dei lavori che aggiungono i campi comuni (simbolo, intervallo, periodo, fonte) come le GET."""
    def finish(out: dict) -> dict:
        out.update(state["tail"])
        return out
    return finish


def _prepare_backtest(req: BacktestRequest, request: Request, bt: dict) -> JobSpec:
    from web.report import check_sizing

    sizing = _backtest_sizing(req, bt["engine"], bt["sizer"], bt["risk_pct"], bt["atr_mult"], bt["atr_window"],
                              bt["trade_quantity"])
    quantity = _backtest_quantity(req, bt["engine"], bt["trade_quantity"], bt["sizer"])
    _check_lens(req, bt["lens"])                           # come la GET: prima del dimensionamento e dei dati
    try:
        check_sizing(bt["engine"], quantity, **sizing)     # stesso 422 della GET, ma prima di caricare i dati
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    def load(ctx):
        data, bpy, tail = req.load()
        lens_spec = _lens_spec(req, bt["lens"])            # le candele della lente vanno al figlio col pickle
        return (strategy_from_params(req.params), data, bpy, tail, bt["engine"], quantity,
                bt["costs_breakdown"]), {"sizing": sizing, "lens": lens_spec}

    return JobSpec(what="Backtest", func="web.report:backtest_response", load=load)


def _prepare_costs(req: BacktestRequest, request: Request, bt: dict) -> JobSpec:
    state: dict = {}

    def load(ctx):
        data, bpy, state["tail"] = req.load()
        return (strategy_from_params(req.params), data), {"bars_per_year": bpy}

    return JobSpec(what="Backtest dei costi", func="strategy.research:cost_sensitivity", load=load,
                   finish=_with_tail(state))


def _study_kind(parse, func: str, what: str, kind: str):
    def prepare(req: BacktestRequest, request: Request, bt: dict) -> JobSpec:
        _check_study_strategy(kind, req)          # 422 sincrono, niente lavoro in coda
        options = _study_options(request, parse)
        state: dict = {}

        def load(ctx):
            data, bpy, state["tail"] = req.load()
            return (req.params, data, bpy, options), {}

        return JobSpec(what=what, func=func, load=load, finish=_with_tail(state))
    return prepare


def _prepare_multi(req: BacktestRequest, request: Request, bt: dict) -> JobSpec:
    from web.job_worker import preloaded_error

    _check_study_strategy("multi", req)
    options = _study_options(request, studies.parse_multi_options)

    def load(ctx):
        # I dati si caricano qui, un simbolo alla volta (avanzamento in `progress`); il figlio fa solo i conti.
        symbols, frames = options["symbols"], {}
        for i, symbol in enumerate(symbols):
            ctx.check()
            ctx.progress(i, len(symbols))
            try:
                frames[symbol] = _multi_load(req, symbol)
            except Exception as exc:  # noqa: BLE001 — come run_multi: un simbolo che fallisce non ferma gli altri
                if not isinstance(exc, ValueError):
                    _log_symbol_error(symbol, exc)
                frames[symbol] = preloaded_error(exc)
        ctx.progress(len(symbols), len(symbols))
        return (req.params, options, frames), {}

    def finish(out: dict) -> dict:
        out.update({"interval": req.interval, "period": req.period})
        return out

    return JobSpec(what="Backtest su più simboli", func="web.job_worker:run_multi_preloaded", load=load,
                   finish=finish)


JOB_KINDS = {
    "backtest": _prepare_backtest,
    "costs": _prepare_costs,
    "holdout": _study_kind(studies.parse_holdout_options, "web.studies:run_holdout", "Studio holdout", "holdout"),
    "monte-carlo": _study_kind(studies.parse_mc_options, "web.studies:run_monte_carlo", "Monte Carlo",
                               "monte-carlo"),
    "signal-study": _study_kind(studies.parse_signal_options, "web.studies:run_signal_study", "Studio del segnale",
                                "signal-study"),
    "grid": _study_kind(studies.parse_grid_options, "web.studies:run_grid", "Griglia", "grid"),
    "multi": _prepare_multi,
}


def _jobs_key(x_api_key: str | None = Header(default=None)) -> None:
    """
    X-API-Key per creare e annullare i lavori solo con JOBS_REQUIRE_API_KEY=true (predefinito: pubblici).
    Con la chiave richiesta ma CONTROL_API_KEY vuota i lavori restano chiusi (503), non aperti a tutti.
    """
    if settings.jobs_require_api_key:
        if not settings.control_api_key:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=jobs_api.KEY_MISSING_DETAIL)
        require_api_key(x_api_key)


def _jobs_on() -> None:
    if not jobs.enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=jobs_api.JOBS_OFF_DETAIL)


# Come i Query di GET /api/backtest (engine e sizer max 20 caratteri, trade_quantity, risk_pct e atr_mult float,
# costs_breakdown bool, atr_window int, lens max 10 caratteri), nello stesso ordine: stessa validazione di FastAPI (pydantic in modalità
# python) e stesso corpo del 422.
_BACKTEST_EXTRAS = {
    "engine": (TypeAdapter(Annotated[str, Field(max_length=20)]), "auto"),
    "trade_quantity": (TypeAdapter(float | None), None),
    "costs_breakdown": (TypeAdapter(bool), False),
    "sizer": (TypeAdapter(Annotated[str, Field(max_length=20)]), None),
    "risk_pct": (TypeAdapter(float | None), None),
    "atr_mult": (TypeAdapter(float | None), None),
    "atr_window": (TypeAdapter(int | None), None),
    "lens": (TypeAdapter(Annotated[str, Field(max_length=10)]), None),
}


def _backtest_extras(engine: str | None, trade_quantity: str | None, costs_breakdown: str | None,
                     sizer: str | None = None, risk_pct: str | None = None, atr_mult: str | None = None,
                     atr_window: str | None = None, lens: str | None = None) -> dict:
    """Parametri del solo backtest, letti come testo e convertiti come FastAPI fa per la GET (422 identico)."""
    raw = {"engine": engine, "trade_quantity": trade_quantity, "costs_breakdown": costs_breakdown,
           "sizer": sizer, "risk_pct": risk_pct, "atr_mult": atr_mult, "atr_window": atr_window, "lens": lens}
    out, errors = {}, []
    for name, (adapter, default) in _BACKTEST_EXTRAS.items():
        if raw[name] is None:
            out[name] = default
            continue
        try:
            out[name] = adapter.validate_python(raw[name], from_attributes=True)
        except ValidationError as exc:
            errors += [{**err, "loc": ("query", name, *err.get("loc", ()))} for err in exc.errors(include_url=False)]
    if errors:
        raise RequestValidationError(errors)
    return out


def _kind_text(kind: str | None) -> str:
    return repr(kind if kind is None or len(kind) <= 40 else kind[:40] + "…")


@app.post("/api/jobs", tags=["jobs"], status_code=status.HTTP_202_ACCEPTED,
          dependencies=[Depends(_jobs_on), Depends(_jobs_key)])
async def submit_job(
    request: Request,
    req: BacktestRequest = Depends(),
    kind: str | None = Query(None, description="backtest, costs, holdout, monte-carlo, signal-study, grid o multi"),
    engine: str | None = Query(None, description="Solo kind=backtest, come GET /api/backtest (predefinito auto)"),
    trade_quantity: str | None = Query(None, description="Solo kind=backtest, come GET /api/backtest"),
    costs_breakdown: str | None = Query(None, description="Solo kind=backtest, come GET /api/backtest"),
    sizer: str | None = Query(None, description="Solo kind=backtest, come GET /api/backtest (contratto I19)"),
    risk_pct: str | None = Query(None, description="Solo kind=backtest, come GET /api/backtest"),
    atr_mult: str | None = Query(None, description="Solo kind=backtest, come GET /api/backtest"),
    atr_window: str | None = Query(None, description="Solo kind=backtest, come GET /api/backtest"),
    lens: str | None = Query(None, description="Solo kind=backtest, come GET /api/backtest (contratto I22)"),
) -> JSONResponse:
    """
    Calcolo in background (contratto I16): 202 con l'id, poi GET /api/jobs/{id} fino a done, failed o
    cancelled; il risultato è il JSON della GET corrispondente. 503 con Retry-After se la coda è piena.
    `engine`, `trade_quantity`, `costs_breakdown` e il dimensionamento (`sizer`, `risk_pct`, `atr_mult`,
    `atr_window`) e la lente (`lens`) arrivano come testo e si controllano solo con kind=backtest, con le regole e gli errori della
    GET; gli altri kind li ignorano, come le loro GET.
    """
    prepare = JOB_KINDS.get(kind) if isinstance(kind, str) else None
    if prepare is None:
        raise HTTPException(status_code=422, detail=jobs_api.KIND_DETAIL.format(received=_kind_text(kind)))
    bt = (_backtest_extras(engine, trade_quantity, costs_breakdown, sizer, risk_pct, atr_mult, atr_window, lens)
          if kind == "backtest" else {})
    spec = prepare(req, request, bt)
    try:
        view = jobs.submit(kind, spec)
    except JobsOff as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except JobsFull as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc),
                            headers={"Retry-After": "5"}) from exc
    return JSONResponse(view, status_code=status.HTTP_202_ACCEPTED)


@app.get("/api/jobs/stats", tags=["jobs"])
async def jobs_stats() -> dict:
    """Lavori accesi, runner, in corso e in coda, limiti; nessun id (non esiste un elenco dei lavori)."""
    return jobs.stats()


@app.get("/api/jobs/{job_id}", tags=["jobs"])
def job_status(job_id: str) -> Response:
    """
    Stato del calcolo; ogni richiesta conta come interesse (senza per 120 s il calcolo si annulla).
    Sincrono (nel threadpool) e con il risultato già codificato alla fine del lavoro: un risultato di
    qualche MB non blocca il ciclo dell'evento del bot a ogni interrogazione.
    """
    body = jobs.status_json(job_id)
    if body is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=jobs_api.JOB_UNKNOWN_DETAIL)
    return Response(body, media_type="application/json")


@app.post("/api/jobs/{job_id}/cancel", tags=["jobs"], dependencies=[Depends(_jobs_key)])
async def job_cancel(job_id: str) -> dict:
    """
    Annulla il calcolo (idempotente). Durante il calcolo ferma il processo figlio; durante il download dei
    dati risponde subito con status "running" e il lavoro diventa "cancelled" appena il download finisce:
    il client continua a interrogare GET /api/jobs/{id}. Su un lavoro finito cancelled=false.
    """
    out = await asyncio.to_thread(jobs.cancel, job_id)
    if out is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=jobs_api.JOB_UNKNOWN_DETAIL)
    return out


# Consenso tecnico: ogni richiesta può scaricare tre serie nello stesso pool di thread del bot. Al massimo
# RATING_MAX_CONCURRENT insieme; oltre, 503 con Retry-After (posto preso e lasciato nel thread del calcolo,
# come gli studi: una richiesta annullata non lo libera prima che i download finiscano).
from web.rating import RATING_BUSY_DETAIL, RATING_MAX_CONCURRENT  # noqa: E402

_RATING_GATE = threading.BoundedSemaphore(RATING_MAX_CONCURRENT)
_rating_errors: set[str] = set()     # tipi d'errore dei download del consenso già scritti nel log (uno per tipo)


@app.get("/api/rating", tags=["strategy"])
async def technical_rating(
    symbol: str | None = Query(None, description="Simbolo (1-20 caratteri). Predefinito: simbolo del bot"),
    timeframes: str | None = Query(None, description="15m, 1h e/o 1d separati da virgola. Vuoto: tutti"),
) -> dict:
    """
    Riepilogo tecnico a consenso (voce 42, contratto I20): 21 indicatori votano sull'ultima candela
    chiusa di ogni timeframe, più i pivot dall'ultima candela giornaliera chiusa. Calcolo leggero:
    fuori dal blocco degli studi, ma al massimo 2 richieste insieme (oltre: 503 con Retry-After). I dati
    vengono da un fetcher a parte (`engine.rating_fetcher`, cache di 5 minuti), così la fonte
    dell'ultimo download del bot non cambia. Un timeframe che non si scarica resta `available: false`
    con il motivo; parametri non validi → 422 con lo stesso testo del sito senza server (`web/rating.py`).
    """
    from strategy.rating import TIMEFRAME_PERIODS
    from web.rating import download_reason, parse_rating_query, rating_response

    def _job() -> dict:
        sym, wanted = parse_rating_query(symbol, timeframes, settings.symbol)
        if not _RATING_GATE.acquire(blocking=False):
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=RATING_BUSY_DETAIL,
                                headers={"Retry-After": "5"})
        try:
            return _rate(sym, wanted)
        finally:
            _RATING_GATE.release()

    def _rate(sym: str, wanted: list) -> dict:
        now = engine._now()
        frames: dict = {}
        for tf in wanted:
            period = TIMEFRAME_PERIODS[tf]
            try:
                data, info = engine.rating_fetcher.get_ohlcv_with_info(sym, period, tf)
                frames[tf] = (data, info.source, period, info.fetched_at)
            except Exception as exc:       # rete, Yahoo, dati illeggibili: solo quel timeframe manca
                kind = type(exc).__name__
                if kind not in _rating_errors:
                    # Un WARNING per tipo (endpoint pubblico, la pagina lo chiede ogni 5 minuti); simbolo e
                    # messaggio con %r: un a capo nel simbolo non crea righe finte in /api/logs.
                    _rating_errors.add(kind)
                    logger.warning("Consenso tecnico: %r %s non disponibile (%s: %r); altri errori dello stesso "
                                   "tipo non si ripetono nel log", sym.upper(), tf, kind, str(exc)[:200])
                frames[tf] = download_reason(exc)
        return rating_response(sym, frames, now)

    return await run_job(_job, "Consenso tecnico")


@app.get("/api/strategies", tags=["strategy"])
async def list_strategies() -> dict:
    """
    Strategie che il backtest, gli studi e il bot sanno usare (contratto I21): nome per il parametro
    `strategy`, etichetta, descrizione, studi che la accettano e parametri con tipo, limiti e predefinito
    (quelli del bot: SHORT_WINDOW e LONG_WINDOW, STRATEGY_PARAMS per la strategia del bot). Nessun calcolo.
    """
    return strategies_response(_strategy_defaults())


@app.get("/api/data-health", tags=["system"])
async def data_health() -> JSONResponse:
    """
    Da dove arrivano i dati del bot e quanto sono recenti.

    Risponde 503 quando il bot non invierebbe ordini: serie mock al posto di
    Yahoo, nessun dato, ultima candela troppo vecchia, dati insufficienti
    (meno di `engine.bars_needed` candele chiuse, contate sugli stessi dati con
    la regola del motore, `TradingEngine.data_readiness`) o archivio del bot
    illeggibile (`engine.store_block`). Il controllo dopo il deploy può quindi
    usare `curl -f`, che in quei casi fallisce.
    """
    from utils.data_fetcher import bar_age, max_bar_age, order_block_reason

    def _job() -> dict:
        data, info = engine.fetcher.get_ohlcv_with_info(
            settings.symbol, settings.data_period, settings.data_interval
        )
        age = bar_age(info.last_bar)
        closed, short = data.iloc[0:0], None
        if len(data):                     # senza dati il motivo lo dà già order_block_reason
            try:
                # Stessa regola del ciclo (TradingEngine.data_readiness): indice, candele chiuse, minimo.
                closed, short = engine.data_readiness(data, info)
            except ValueError as exc:     # indice non valido: il bot non valuterebbe questi dati
                short = str(exc)
        # Qualità delle candele (voce 25): sospende gli ordini solo con DATA_QUALITY_BLOCK, come nel ciclo.
        quality = engine.candle_quality(data, closed)
        # Anche l'archivio illeggibile (STATE_DB_PATH) sospende gli ordini: stesso motivo del ciclo.
        blocked = "; ".join(r for r in (order_block_reason(info), short, engine.store_block,
                                        engine.quality_block(quality)) if r) or None
        return {
            **info.to_dict(),
            "age_seconds": round(age.total_seconds()) if age is not None else None,
            "max_age_seconds": round(max_bar_age(info.interval).total_seconds()),
            "closed_bars": int(len(closed)),
            "bars_needed": engine.bars_needed,
            "orders_blocked": blocked,
            "ok": blocked is None,
            "quality": quality,
        }

    body = await run_job(_job, "Controllo dei dati")
    return JSONResponse(body, status_code=200 if body["ok"] else 503)


@app.get("/api/logs", tags=["system"])
async def get_logs(
    limit: int = Query(100, ge=1, le=500),
    level: str | None = Query(None, pattern=r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL)$"),
) -> list[dict]:
    return memory_handler.get_logs(limit=limit, level=level)


if __name__ == "__main__":  # avvio diretto: `python main.py`
    import os

    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
