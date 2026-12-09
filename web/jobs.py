"""
web/jobs.py
===========
Calcoli in background con stato e annullamento (voce 22, contratto I16 del giro 7).

Solo server: NON è in `PY_FILES` (tools/build_static_site.py) e importa solo la libreria
standard (niente FastAPI, niente `config`). Il calcolo vero gira in un processo figlio
(`python -m web.job_worker`), uno alla volta, con una coda corta: l'annullamento e la scadenza
fermano davvero il calcolo (SIGTERM, poi SIGKILL dopo 2 s) e il bot asincrono, nello stesso
processo dell'API, non contende il GIL con il calcolo. Il figlio gira con `nice 10` e un solo
thread BLAS. Gli endpoint GET degli studi restano sincroni e identici e condividono lo stesso
«posto» (`main._STUDY_GATE`).

Contratto I16 (main.py). `kind` e parametri viaggiano nella query, come nelle GET: stessa
validazione e stessi testi d'errore; la POST da GitHub Pages resta una «simple request» CORS.

POST /api/jobs?kind=<kind>&<parametri della GET corrispondente>
    kind = backtest | costs | holdout | monte-carlo | signal-study | grid | multi
    (per backtest anche engine, trade_quantity e costs_breakdown, come GET /api/backtest)
    -> 202 {"id", "kind", "status": "queued", "queue_position", "created_at", "timeout_seconds",
            "poll_after_seconds": 1, "status_url": "/api/jobs/<id>", "cancel_url": "/api/jobs/<id>/cancel"}
    id: 22 caratteri [A-Za-z0-9_-] (`secrets.token_urlsafe(16)`), vale da capability: chi lo conosce
    legge e annulla il calcolo. queue_position: 0 = il prossimo. created_at: ISO UTC.
    Errori: 422 kind sbagliato (`KIND_DETAIL`) o parametri (testo identico alla GET);
            503 + Retry-After: 5 coda piena (`full_detail`); 404 `JOBS_OFF_DETAIL` con JOBS_ENABLED=false;
            401 solo con JOBS_REQUIRE_API_KEY=true (X-API-Key, come gli endpoint di controllo).

GET /api/jobs/{id}
    -> 200 {"id", "kind", "status": "queued"|"running"|"done"|"failed"|"cancelled",
            "phase": "queued"|"waiting"|"loading"|"computing"|null, "queue_position": int|null,
            "created_at", "started_at": ISO|null, "finished_at": ISO|null, "elapsed_seconds": float|null,
            "timeout_seconds", "progress": null | {"done", "total", "unit": "simboli"},
            "error": null | {"status_code", "detail"}, "result": null | <JSON identico alla GET>,
            "expires_at": ISO|null, "poll_after_seconds": 1}
    phase "waiting": il lavoro è il prossimo ma il posto è tenuto da uno studio GET (status "queued").
    404 `JOB_UNKNOWN_DETAIL`, anche per un id malformato. Ogni GET conta come «interesse»: un lavoro
    in coda o in corso che nessuno interroga per `ABANDON_SECONDS` si annulla (errore 410).

POST /api/jobs/{id}/cancel
    -> 200 {"id", "status", "cancelled": bool}; idempotente: su un lavoro finito cancelled=false con lo
    status finale. 404 come sopra. Protetto come la POST con JOBS_REQUIRE_API_KEY=true.

GET /api/jobs/stats
    -> 200 {"enabled", "runner", "running": bool, "queued": int, "max_queued", "timeout_seconds",
            "result_ttl_seconds"}; nessun id. Serve alla pagina per sapere se il server ha i lavori.

GET /api/jobs (elenco) non esiste: 405.

`error` di un lavoro (stesso codice e testo della GET corrispondente):
    422 ValueError (testo della GET); 404 HTTPException di `req.load` (dataset assente, voce 24);
    502 errore inatteso: "<what> non riuscito: <Tipo>: <testo, 200 caratteri>" (come `main.run_job`);
    504 scadenza (`timeout_detail`); 502 figlio chiuso senza risposta (`crash_detail`);
    410 abbandono (`abandoned_detail`, status "cancelled").
Un annullamento a mano dà status "cancelled" ed error null.

Ritenzione: i lavori finiti restano `RESULT_TTL_SECONDS` (10 minuti), al massimo `KEEP_FINISHED`;
tutto vive nella memoria del processo e si perde a ogni riavvio. Nei log solo i primi 6 caratteri
dell'id (`/api/logs` è pubblico): l'id intero darebbe a chi legge i log il controllo dei calcoli.
"""

from __future__ import annotations

# ---------------------------------------------------------------- Contratto I16
KINDS = ("backtest", "costs", "holdout", "monte-carlo", "signal-study", "grid", "multi")
STATUSES = ("queued", "running", "done", "failed", "cancelled")
PHASES = ("queued", "waiting", "loading", "computing")

POLL_AFTER_SECONDS = 1
RESULT_TTL_SECONDS = 600
KEEP_FINISHED = 5
ABANDON_SECONDS = 120
TIMEOUT_SECONDS_DEFAULT = 120
MAX_QUEUED_DEFAULT = 3
LOG_ID_CHARS = 6                     # caratteri dell'id nei log (pubblici): mai l'id intero
ID_PATTERN = r"[A-Za-z0-9_-]{22}"

SUBMIT_KEYS = ("id", "kind", "status", "queue_position", "created_at", "timeout_seconds",
               "poll_after_seconds", "status_url", "cancel_url")
STATUS_KEYS = ("id", "kind", "status", "phase", "queue_position", "created_at", "started_at", "finished_at",
               "elapsed_seconds", "timeout_seconds", "progress", "error", "result", "expires_at",
               "poll_after_seconds")
CANCEL_KEYS = ("id", "status", "cancelled")
STATS_KEYS = ("enabled", "runner", "running", "queued", "max_queued", "timeout_seconds", "result_ttl_seconds")

KIND_DETAIL = "kind deve essere uno di " + ", ".join(KINDS) + ", ricevuto {received}"
JOBS_OFF_DETAIL = "Calcoli in background spenti su questo server: usa gli endpoint GET."
JOB_UNKNOWN_DETAIL = ("Calcolo sconosciuto o scaduto: i risultati restano 10 minuti e si perdono a ogni "
                      "riavvio del server.")


def full_detail(max_queued: int = MAX_QUEUED_DEFAULT) -> str:
    """503 della POST con la coda piena (uno in corso e `max_queued` in attesa)."""
    return f"Coda dei calcoli piena (uno in corso e {max_queued} in attesa): riprova tra qualche secondo."


def timeout_detail(seconds: int = TIMEOUT_SECONDS_DEFAULT) -> str:
    """Errore 504 di un lavoro scaduto (la scadenza conta dall'inizio del caricamento dei dati)."""
    return f"Tempo scaduto: il calcolo ha superato {seconds} s ed è stato interrotto."


def crash_detail(code) -> str:
    """Errore 502 di un processo figlio uscito senza risposta (codice d'uscita; negativo = segnale)."""
    return f"Il processo del calcolo si è chiuso senza risposta (codice {code}): forse memoria esaurita."


def abandoned_detail(seconds: int = ABANDON_SECONDS) -> str:
    """Errore 410 di un lavoro annullato perché nessuno ne ha chiesto lo stato per `seconds` secondi."""
    return f"Annullato: nessuno ha chiesto lo stato del calcolo per {seconds} s."
