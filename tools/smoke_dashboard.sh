#!/usr/bin/env bash
# tools/smoke_dashboard.sh — prova della dashboard in un browser vero (agent-browser).
#
#   bash tools/smoke_dashboard.sh                  # avvia uvicorn con dati mock e prova
#   PAGES=1 bash tools/smoke_dashboard.sh          # come GitHub Pages: pagina e API su origini diverse
#   BASE_URL=https://… API_KEY=… bash tools/smoke_dashboard.sh   # prova una dashboard già online
#   BASE_URL=https://lorenzomp7.github.io/QuantTradingSystem/ API_URL=https://quant.….sslip.io \
#     API_KEY=… bash tools/smoke_dashboard.sh      # dashboard pubblicata su Pages + API sulla VM
#
# Per due finestre (1280×800 e 390×844): apre la dashboard, aspetta il backtest,
# controlla che il grafico abbia dati e che la pagina non abbia errori, confronta la scheda
# del backtest con la risposta di /api/backtest (periodo valutato, regola d'esecuzione, altre
# statistiche, campione piccolo, tabella dei trade, barra d'uscita nel grafico, niente
# scorrimento laterale della pagina), prova due backtest con le risposte fuori ordine (la
# prima trattenuta 4 secondi non deve sostituire la seconda), il modulo del backtest (punto 7:
# periodi non ammessi per le candele scelte non selezionabili, backtest intraday BTC-USD 5m/5d
# con data e ora nelle etichette e avviso «dati simulati» se la fonte è mock, pulsante «Usa la
# configurazione del bot» che porta nel modulo i valori di /api/status e lancia il backtest,
# valori sbagliati fermati nel browser con l'errore in italiano, «5,5» letto come 5.5), un backtest
# con quota investita 50% e stop (Piano 13 e 37: motivo d'uscita nella tabella, nota «solo nel
# backtest», BUY e SELL sulla stessa barra con un marcatore combinato, «Opzioni avanzate» aperte a
# 390 px senza scorrimento laterale; il server locale gira con POSITION_SIZE_PCT=50, STOP_LOSS_PCT=5 e TAKE_PROFIT_PCT=10,
# così «Usa la configurazione del bot» porta nel modulo una quota diversa da 100 e gli stop del bot),
# poi prova Avvia/Ferma senza chiave (deve dare 401) e con la chiave («Ferma» chiede conferma con le
# posizioni aperte: Annulla non ferma nulla) e il doppio tocco su «Esegui un ciclo» (Piano 54: doppio
# clic e due tocchi a 150 e 300 ms, una sola richiesta, con Idempotency-Key; Avvia e Ferma restano attivi). Per finestra controlla anche ipotesi del backtest, confronto con il
# Buy & Hold e «Mostra altre metriche» (Piano 20, 51 e 57), costi e log aperti a 1280 e chiusi a
# 390 px, e a 390 px quanto si scorre dall'inizio della scheda alla fine del grafico. Salva gli screenshot.
# In mezzo prova le sezioni indipendenti (punto 53 del Piano): /api/logs che risponde 500
# (solo i Log in errore, «Riprova» li ricarica dal clic), browser offline (avviso in alto, comando
# non inviato, ricarica al ritorno della rete) e bot in ritardo (badge IN RITARDO).
# Esce con 0 se tutto passa, con 1 al primo controllo fallito.
#
# Giro 4: grafico dei prezzi con Lightweight Charts (candele, medie, un segno per ordine, drawdown, clic su una
# riga dei trade che porta il grafico su quel tratto), Subresource Integrity sui due script del CDN (una copia
# alterata viene rifiutata dal browser) e un backtest con il motore a eventi uguale a /api/backtest?engine=events.
# Giro 6: storico dei backtest nel browser (voce 21), per finestra: due backtest con SMA diverse, confronto di due
# prove con tabella e grafico, storico ancora presente alla seconda finestra, pagina che non scorre di lato.
# Giro 7: studi come calcoli in background (voce 22: una POST /api/jobs per studio, con l'esito di ognuno; «Annulla» vero su
# uno studio lungo a 390 e 1280 px, con /api/status che risponde e «Esegui un ciclo» che passa durante il calcolo; la POST da
# un'altra origine senza preflight), «Rifai con gli stessi dati» e «Rifai» dallo storico con dataset=… e le stesse metriche,
# un'impronta inventata con il testo 404 dell'API (voce 24), il calendario NYSE/Nasdaq nella qualità delle candele (voce 25).
# Giro 9: riquadro «Consenso tecnico» (tre badge col testo uguali a /api/rating, niente scorrimento laterale a 390 px), 7 linee
# dei pivot classici sul grafico dei prezzi e un backtest col rischio fisso per trade (sizer=volatility) uguale all'API.
# Giro 10: menu «Strategia» uguale a /api/strategies (anche il CORS di quella GET), backtest RSI/MACD uguale a
# /api/backtest?strategy=rsi_macd_fuzzy…, training/test e griglia bloccati con RSI e Monte Carlo che risponde, lente 5m
# (sul server mock: riga «Lente» col motivo dell'API), riga «Uscite della strategia» da /api/status, storico con una prova
# RSI e una con le medie mobili confrontate, 1280 e 390 px senza scorrimento laterale.
# Giro 11: caselle «Rispetto al Buy & Hold», riga e tabella del profilo di rischio con le soglie e grafico dei mesi (barre,
# mesi parziali, media dei mesi interi) uguali alla stessa risposta di /api/backtest; «Mesi del bot» uguali a
# GET /api/bot/equity/monthly dopo un ciclo (sul server locale) e un caso della fixture condivisa con pausa e dati simulati
# (risposta sostituita nel browser); CORS della GET nuova con PAGES=1; 1280 e 390 px senza scorrimento laterale.
# Richiede agent-browser (npm i -g agent-browser && agent-browser install --with-deps).
# Variabili: PORT (10123), API_KEY (smoke-key), OUT_DIR (/tmp/qts-smoke),
# ALLOW_NO_CHARTJS=1 per non fallire se Chart.js non arriva dal CDN (rete chiusa),
# oppure CHARTJS_FILE=…/chart.umd.js per servirlo da un file locale (npm pack chart.js@4.4.1);
# allo stesso modo ALLOW_NO_LWC=1 o LWC_FILE=…/lightweight-charts.standalone.production.js
# (npm pack lightweight-charts@5.3.0). Le copie locali si caricano con lo stesso integrity dei tag della
# pagina: il browser verifica l'hash (vedi .claude/references/librerie-cdn.md).
# Con BASE_URL lo script non avvia il server e non cambia lo stato del bot remoto: con
# API_KEY prova Avvia solo se il bot è già acceso (risposta "già in esecuzione"), mai
# Ferma. ALLOW_CONTROL=1 dà il consenso ad avviarlo e fermarlo (esegue un ciclo vero sul
# registro paper). Senza API_URL l'indirizzo dell'API si legge da BASE_URL/config.js.
# Quando pagina e API sono su origini diverse (PAGES=1 o API_URL) controlla anche
# config.js, gli header CORS, il preflight di X-API-Key e Idempotency-Key e il rifiuto di un'altra origine.

set -euo pipefail
cd "$(dirname "$0")/.."

PORT="${PORT:-10123}"
OUT_DIR="${OUT_DIR:-/tmp/qts-smoke}"
SESSION="qts-smoke-$$"
REMOTE=0
PAGES="${PAGES:-0}"
if [[ -n "${BASE_URL:-}" ]]; then
  REMOTE=1
  API_KEY="${API_KEY:-}"
  PAGE_URL="${BASE_URL%/}"
  [[ "$PAGES" == 1 ]] && echo "! PAGES=1 ignorato: con BASE_URL si prova la pagina indicata"
  if [[ -z "${API_URL:-}" ]]; then
    # Come la dashboard: se config.js indica un'API (GitHub Pages), si prova quella.
    API_URL="$(curl -fs --max-time 15 "$PAGE_URL/config.js" \
      | sed -n 's/.*window\.QTS_API *= *"\([^"]*\)".*/\1/p' | head -1 || true)"
    API_URL="${API_URL:-$PAGE_URL}"
  fi
else
  API_KEY="${API_KEY:-smoke-key}"
  API_URL="http://127.0.0.1:${PORT}"
  PAGE_URL="$API_URL"
  [[ "$PAGES" == 1 ]] && PAGE_URL="http://127.0.0.1:$((PORT + 2))"
fi
API_URL="${API_URL%/}"
origin_of() { python3 -c 'import sys,urllib.parse as u; p=u.urlsplit(sys.argv[1]); print(f"{p.scheme}://{p.netloc}")' "$1"; }
PAGE_ORIGIN="$(origin_of "$PAGE_URL")"
CROSS_ORIGIN=0
[[ "$PAGE_ORIGIN" != "$(origin_of "$API_URL")" ]] && CROSS_ORIGIN=1
mkdir -p "$OUT_DIR"

command -v agent-browser >/dev/null || { echo "agent-browser non trovato: npm i -g agent-browser" >&2; exit 1; }

SERVER_PID=""
PAGES_PID=""
CHART_PID=""
cleanup() {
  agent-browser --session "$SESSION" close >/dev/null 2>&1 || true
  for pid in "$SERVER_PID" "$PAGES_PID" "$CHART_PID"; do
    [[ -n "$pid" ]] && kill "$pid" 2>/dev/null || true
  done
  # Aspetta che i server si chiudano davvero: una prova subito dopo riusa le stesse porte.
  for pid in "$SERVER_PID" "$PAGES_PID" "$CHART_PID"; do
    [[ -n "$pid" ]] && wait "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT

fail() { echo "✗ $*" >&2; exit 1; }
ok() { echo "✓ $*"; }
ab() { agent-browser --session "$SESSION" "$@"; }
# Valore JS come JSON su stdout.
js() { ab --json eval "$1" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps(d["data"]["result"]) if d.get("success") else sys.exit("eval fallito: %s" % d.get("error")))'; }
msg_after_click() {  # testo di #msg dopo il clic su un pulsante (selettore: #ctl-start, #ctl-stop, #ctl-run-once)
  # Per id e non per testo: «avvia» è anche in «Bot avviato» dei log, che a 390 px stanno nel riquadro chiuso.
  ab eval 'document.getElementById("msg").textContent = ""' >/dev/null
  ab wait --fn "!document.querySelector('$1').getAttribute('aria-disabled')" >/dev/null || true
  ab click "$1" >/dev/null
  for _ in $(seq 1 120); do   # fino a 30 s: Avvia e Ferma aspettano un ciclo completo
    local m; m="$(ab get text '#msg' 2>/dev/null || true)"
    [[ -n "$m" && "$m" != *"…" ]] && { echo "$m"; return; }   # «Avvia: …» = in corso
    sleep 0.25
  done
  echo ""
}

# ------------------------------------------------------------ Server locale
if [[ "$REMOTE" == 0 ]]; then
  for port in "$PORT" "$((PORT + 1))" "$((PORT + 2))"; do
    ! curl -s -o /dev/null --max-time 2 "http://127.0.0.1:$port/" \
      || fail "la porta $port è già in uso: chiudi l'altro server o usa PORT=…"
  done
  # POSITION_SIZE_PCT=50: «Usa la configurazione del bot» deve portare nel modulo una quota diversa da 100; STOP_LOSS_PCT e
  # TAKE_PROFIT_PCT (giro 10, I23): gli stop del bot, che il pulsante porta nel modulo e /api/status dice in strategy_exits.
  DATA_SOURCE=mock CONTROL_API_KEY="$API_KEY" AUTO_START_BOT=false LOG_LEVEL=WARNING POSITION_SIZE_PCT=50 STOP_LOSS_PCT=5 TAKE_PROFIT_PCT=10 \
    CORS_ORIGINS="$PAGE_ORIGIN" \
    python -m uvicorn main:app --host 127.0.0.1 --port "$PORT" >"$OUT_DIR/uvicorn.log" 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 40); do
    curl -fs "$API_URL/health" >/dev/null 2>&1 && break
    sleep 0.25
  done
  curl -fs "$API_URL/health" >/dev/null || fail "il server non risponde (log: $OUT_DIR/uvicorn.log)"
  ok "server mock su $API_URL"
  if [[ "$PAGES" == 1 ]]; then
    # Stesso sito che costruisce .github/workflows/pages.yml: index.html + config.js.
    SITE="$OUT_DIR/site"
    mkdir -p "$SITE"
    cp templates/dashboard.html "$SITE/index.html"
    printf 'window.QTS_API = "%s";\n' "$API_URL" > "$SITE/config.js"
    python -m http.server "$((PORT + 2))" --bind 127.0.0.1 --directory "$SITE" >"$OUT_DIR/pages.log" 2>&1 &
    PAGES_PID=$!
    for _ in $(seq 1 20); do curl -fs -o /dev/null "$PAGE_URL/" && break; sleep 0.25; done
    curl -fs -o /dev/null "$PAGE_URL/" || fail "il server della pagina non risponde (log: $OUT_DIR/pages.log)"
    ok "pagina come GitHub Pages su $PAGE_URL (API su $API_URL)"
  fi
fi

# Calcoli in background (giro 7, I16): accesi sul server? (404 da un server di prima, enabled false con JOBS_ENABLED=false)
jobs_on="$(curl -fs --max-time 15 "$API_URL/api/jobs/stats" 2>/dev/null | python3 -c 'import json,sys; print(int(json.load(sys.stdin).get("enabled") is True))' 2>/dev/null || echo 0)"

# --------------------------------------------------------------- CORS
if [[ "$CROSS_ORIGIN" == 1 ]]; then
  header() {  # valore di un header della risposta (minuscole), vuoto se assente
    curl -s --max-time 15 -o /dev/null -D - "${@:2}" | tr -d '\r' | awk -v h="$1" 'tolower($1)==h":" {sub(/^[^:]*: /,""); print}'
  }
  got="$(header access-control-allow-origin -H "Origin: $PAGE_ORIGIN" "$API_URL/api/status")"
  [[ "$got" == "$PAGE_ORIGIN" ]] || fail "CORS: /api/status non autorizza $PAGE_ORIGIN (ricevuto: '$got')"
  got="$(header access-control-allow-headers -X OPTIONS -H "Origin: $PAGE_ORIGIN" \
    -H "Access-Control-Request-Method: POST" -H "Access-Control-Request-Headers: x-api-key" "$API_URL/api/bot/start")"
  [[ "${got,,}" == *x-api-key* ]] || fail "CORS: il preflight di POST con X-API-Key non è autorizzato ('$got')"
  got="$(header access-control-allow-headers -X OPTIONS -H "Origin: $PAGE_ORIGIN" -H "Access-Control-Request-Method: POST" \
    -H "Access-Control-Request-Headers: x-api-key, idempotency-key" "$API_URL/api/bot/run-once")"
  [[ "${got,,}" == *idempotency-key* ]] || fail "CORS: il preflight di «Esegui un ciclo» con Idempotency-Key non è autorizzato ('$got')"
  got="$(header access-control-allow-origin -H "Origin: https://example.com" "$API_URL/api/status")"
  [[ -z "$got" ]] || fail "CORS: anche un'origine estranea è autorizzata ('$got')"
  # Giro 10 (I21): il catalogo delle strategie si legge da un'altra origine come lo stato.
  got="$(header access-control-allow-origin -H "Origin: $PAGE_ORIGIN" "$API_URL/api/strategies")"
  [[ "$got" == "$PAGE_ORIGIN" ]] || fail "CORS: /api/strategies non autorizza $PAGE_ORIGIN (ricevuto: '$got')"
  # Giro 11 (I27): i mesi del bot si leggono da un'altra origine come l'andamento (GET semplice, nessun preflight).
  got="$(header access-control-allow-origin -H "Origin: $PAGE_ORIGIN" "$API_URL/api/bot/equity/monthly")"
  [[ "$got" == "$PAGE_ORIGIN" ]] || fail "CORS: /api/bot/equity/monthly non autorizza $PAGE_ORIGIN (ricevuto: '$got')"
  ok "CORS: $PAGE_ORIGIN autorizzata (anche il preflight di X-API-Key e Idempotency-Key, GET /api/strategies e /api/bot/equity/monthly), https://example.com no"
  if [[ "$jobs_on" == 1 ]]; then
    # La POST dei lavori dalla pagina è una «simple request» (nessun header proprio, nessun corpo): niente preflight, e la
    # risposta 202 ha l'header CORS; con X-API-Key il preflight è autorizzato. Il lavoro di prova si annulla subito.
    jbody="$(curl -s --max-time 15 -D "$OUT_DIR/jobs-cors.txt" -X POST -H "Origin: $PAGE_ORIGIN" "$API_URL/api/jobs?kind=holdout&symbol=SPY&interval=1d&period=2y")"
    jcode="$(tr -d '\r' <"$OUT_DIR/jobs-cors.txt" | awk 'NR==1 {print $2}')"
    jallow="$(tr -d '\r' <"$OUT_DIR/jobs-cors.txt" | awk 'tolower($1)=="access-control-allow-origin:" {print $2}')"
    [[ "$jcode" == 202 && "$jallow" == "$PAGE_ORIGIN" ]] || fail "CORS: POST /api/jobs dalla pagina: $jcode, allow-origin '$jallow'"
    jid="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["id"])' "$jbody")"
    curl -s -o /dev/null --max-time 15 -X POST -H "Origin: $PAGE_ORIGIN" "$API_URL/api/jobs/$jid/cancel"
    got="$(header access-control-allow-headers -X OPTIONS -H "Origin: $PAGE_ORIGIN" -H "Access-Control-Request-Method: POST" \
      -H "Access-Control-Request-Headers: x-api-key" "$API_URL/api/jobs?kind=holdout")"
    [[ "${got,,}" == *x-api-key* ]] || fail "CORS: il preflight di POST /api/jobs con X-API-Key non è autorizzato ('$got')"
    ok "CORS: POST /api/jobs senza preflight (202 con allow-origin $PAGE_ORIGIN), preflight con X-API-Key autorizzato"
  fi
fi

# Scheda del backtest (punti 2, 4, 6, 7, 20, 33, 35, 51 e 57 del Piano): cosa mostra la pagina, come JSON.
# Apre «Altre statistiche» (chiusa all'apertura della pagina) per leggerla e fotografarla.
# Questo blocco, fino alla fine di check_backtest_card, è uguale in tools/smoke_dashboard.sh e
# in tools/smoke_static.sh: tests/test_dashboard_page.py controlla che le due copie coincidano.
BT_LOOK="$(cat <<'EOF'
(() => {
  const $ = (id) => document.getElementById(id);
  const shown = (id) => !$(id).hidden && $(id).offsetParent !== null;
  const text = (id) => $(id).textContent.trim();
  const details = $("more-stats"), wasOpen = details.open;
  details.open = true;
  const stats = Object.fromEntries([...document.querySelectorAll("#more-stats-body .stat")].map(e =>
    [e.dataset.field, { value: e.querySelector("b").textContent, cls: e.className, text: e.textContent }]));
  // Metriche (anche quelle dietro «Mostra altre N metriche», Piano 57) con il confronto con il Buy & Hold (Piano 51).
  const tiles = Object.fromEntries([...document.querySelectorAll("#metrics .metric")].map(e => {
    const vs = e.querySelector(".vs");
    return [e.querySelector("small").textContent, { value: e.querySelector("b").textContent, text: e.textContent,
      folded: e.dataset.more === "1", hidden: e.hidden, visible: e.offsetParent !== null,
      badge: vs ? { kind: [...vs.classList].filter(c => c !== "vs").join(" "), text: vs.textContent, color: getComputedStyle(vs).color } : null }]; }));
  // Ipotesi del backtest (Piano 20 e 24): lette senza aprire il riquadro, che resta chiuso.
  const assumptions = { shown: !$("bt-assumptions").hidden, open: $("bt-assumptions").open,
    fields: Object.fromEntries([...document.querySelectorAll("#bt-assumptions-body [data-field]")].map(e => [e.dataset.field, e.textContent])) };
  const rows = [...document.querySelectorAll("#trades tbody tr")].map(r =>
    ({ open: r.classList.contains("open"), cells: [...r.cells].map(c => c.textContent), tones: [...r.cells].map(c => c.className) }));
  const c = window.Chart && Chart.getChart("chart");
  let chart = null;
  if (c) {
    const ds = c.config.data.datasets[0], tip = c.config.options.plugins.tooltip.callbacks;
    const labels = c.config.data.labels;
    chart = { markers: ds.pointRadius.filter(r => r > 0).length, exit: 0, exitGrey: 0, movingFlat: 0, flat: 0, orders: 0,
              both: ds.pointStyle.filter(x => x === "rectRot").length, stopExits: 0,
              points: labels.length, distinct: new Set(labels).size, first: labels[0], last: labels[labels.length - 1],
              title: tip.title([{ label: labels[0] }]), axis: c.config.options.scales.x.title.display ? c.config.options.scales.x.title.text : "",
              label: tip.label({ dataset: { label: "x" }, parsed: { y: 9589.57 } }), aria: $("chart").getAttribute("aria-label") };
    // Un ordine per riga del tooltip («Trade: …»): BUY e SELL sulla stessa barra sono due righe e un marcatore.
    for (let i = 0; i < ds.data.length; i++) chart.orders += tip.afterBody([{ dataIndex: i }]).filter(l => l.startsWith("Trade: ")).length;
    for (let i = 1; i < ds.data.length; i++) {
      const lines = tip.afterBody([{ dataIndex: i }]).join(" "), grey = ds.segment.borderColor({ p1DataIndex: i }) !== undefined;
      if (/uscita per (stop loss|take profit|trailing stop)/.test(lines)) chart.stopExits++;
      if (lines.includes("uscita")) { chart.exit++; if (grey) chart.exitGrey++; }
      if (grey) chart.flat++;
      if ((grey || lines.includes("liquidità")) && ds.data[i] !== ds.data[i - 1]) chart.movingFlat++;
    }
  }
  // Grafico dei prezzi (Piano 19 e 45, Lightweight Charts): candele, segni degli ordini, drawdown, logo di TradingView.
  const pc = typeof priceChart !== "undefined" && priceChart ? priceChart : null;
  let price = null;
  if (pc) {
    const data = pc.candles.data(), pbox = $("price-box");
    price = { candles: data.length, increasing: data.every((x, i) => !i || x.time > data[i - 1].time),
      first: data.length ? data[0].time : null, last: data.length ? data[data.length - 1].time : null,
      markers: pc.markers.markers().length, buys: pc.markers.markers().filter(x => x.shape === "arrowUp").length,
      drawdown: pc.drawdown.data().length, ddMin: Math.min(0, ...pc.drawdown.data().map(x => x.value)), panes: pc.chart.panes().length,
      height: pbox.clientHeight, width: pbox.clientWidth, overflow: pbox.scrollWidth - pbox.clientWidth,
      canvases: [...pbox.querySelectorAll("canvas")].filter(c => c.width > 0 && c.height > 0).length,
      logo: !!pbox.querySelector('a[href*="tradingview.com"]'), rows: document.querySelectorAll("#trades tbody tr[data-trip]").length };
  }
  const root = document.documentElement, box = $("trades");
  return { price, priceNote: shown("price-note") ? text("price-note") : "", params: shown("bt-params") ? text("bt-params") : "", mock: shown("bt-mock") ? text("bt-mock") : "",
    mockClass: $("bt-mock").className, assumptions, staticSite: !!window.QTS_STATIC, benchNote: shown("bt-bench-note") ? text("bt-bench-note") : "",
    metricsMore: shown("metrics-more") ? { text: text("metrics-more"), expanded: $("metrics-more").getAttribute("aria-expanded") } : null,
    live: [$("bt-params").getAttribute("aria-live"), $("metrics").getAttribute("aria-live")],
    cardBusy: $("metrics").closest("section").getAttribute("aria-busy"), advancedOpen: $("bt-advanced").open,
    period: shown("bt-period-note") ? text("bt-period-note") : "", execution: shown("bt-execution") ? text("bt-execution") : "",
    stops: shown("bt-stops") ? text("bt-stops") : "",
    pending: shown("bt-pending") ? text("bt-pending") : "", sample: shown("bt-sample") ? text("bt-sample") : "",
    closedAtFirst: !wasOpen, statsShown: $("more-stats-body").offsetParent !== null, stats, tiles,
    rows, heads: [...document.querySelectorAll("#trades thead th")].map(h => h.textContent),
    summary: text("trades-summary"), more: shown("trades-more") ? text("trades-more") : "",
    busy: $("bt-run").getAttribute("aria-disabled") === "true", button: text("bt-run"),
    focusable: [box.tabIndex, $("costs").tabIndex],
    chart, pageOverflow: root.scrollWidth - root.clientWidth, tradesOverflow: box.scrollWidth - box.clientWidth,
    tradesScrolls: getComputedStyle(box).overflowX, card: $("metrics").closest("section").innerText };
})()
EOF
)"
# check_backtest_card <etichetta> <JSON di BT_LOOK> <file con la risposta di /api/backtest>
check_backtest_card() {
  python3 - "$2" "$3" <<'EOF' || fail "$1 scheda del backtest diversa dai dati di $3 (su una dashboard con dati vivi può essere arrivata una barra nuova tra la pagina e il confronto: riprova): $2"
import json, re, sys
g, body = json.loads(sys.argv[1]), json.load(open(sys.argv[2]))
m, trips = body["metrics"], body["round_trips"]
it = lambda s: float(s.replace(".", "").replace(",", ".").replace("+", ""))   # numeri scritti all'italiana
# Date come le scrive la pagina: «2025-03-03» resta com'è, «2026-11-27T13:35:00» (intraday) diventa «2026-11-27 13:35».
when = lambda s: re.sub(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}).*$", r"\1 \2", s)
intraday = "T" in m["end"]
# Colore, segno e parole seguono il numero come è mostrato (arrotondato), non quello grezzo:
# qui si controlla che il mostrato sia l'arrotondamento del dato e che il resto segua il mostrato.
near = lambda text, value, digits: abs(it(text) - value) <= 0.5 * 10 ** -digits + 1e-9
tone = lambda text: "pos" if it(text) > 0 else "neg" if it(text) < 0 else ""
for word in ("null", "NaN", "undefined", "Infinity", "[object"):
    assert not re.search(rf"(?<![A-Za-z]){re.escape(word)}(?![A-Za-z])", g["card"]), "nella scheda c'è «%s»" % word
assert g["pageOverflow"] <= 0, "la pagina scorre in orizzontale di %s px" % g["pageOverflow"]
assert g["tradesScrolls"] == "auto", "la tabella dei trade deve scorrere nel suo riquadro"
assert g["focusable"] == [0, 0], "i riquadri che scorrono (trade e costi) si raggiungono da tastiera"
assert not g["busy"] and g["button"] == "Esegui backtest", (g["busy"], g["button"])
# A quali parametri si riferiscono i numeri (punto 7): simbolo, candele e periodo della risposta, SMA, capitale e costi.
p = m["params"]
assert g["params"].startswith("Risultati per %s · candele %s · periodo %s · SMA %d/%d · capitale " % (
    body["symbol"], body["interval"], body["period"], p["short_window"], p["long_window"])), g["params"]
costs = re.search(r"capitale ([\d.,]+) · commissione ([\d.,]+) bps · slippage ([\d.,]+) bps(?: · quota investita ([\d.,]+)%)?\.$", g["params"])
assert costs and [it(x) for x in costs.groups()[:3]] == [p["initial_capital"], p["fee_bps"], p["slippage_bps"]], g["params"]
# Quota investita (Piano 13): scritta solo se non è 100 e se il backtest non compra una quantità fissa (motore a eventi).
size = p.get("position_size_pct", 100.0)
fixed = m.get("sizing") == "fixed"
assert (costs.group(4) is None) == (size == 100 or fixed) and (costs.group(4) is None or it(costs.group(4)) == size), (g["params"], size)
# Stop attivi (Piano 37): la nota c'è se e solo se l'API ne ha usato almeno uno, con i loro valori.
active = [(k, label) for k, label in (("stop_loss_pct", "stop loss"), ("take_profit_pct", "take profit"), ("trailing_pct", "trailing stop")) if p.get(k) is not None]
assert bool(g["stops"]) == bool(active), (g["stops"], active)
if active:
    assert "Nel bot valgono solo se impostati (STOP_LOSS_PCT, TAKE_PROFIT_PCT, TRAILING_PCT), dalla candela dopo quella dell'acquisto." in g["stops"], g["stops"]
    for k, label in active:
        assert re.search(r"%s ([\d.,]+)%%" % label, g["stops"]) and it(re.search(r"%s ([\d.,]+)%%" % label, g["stops"]).group(1)) == p[k], (k, g["stops"])
# Si annuncia la riga breve, non le metriche; finito il calcolo la scheda non è più «occupata».
assert g["live"] == ["polite", None] and g["cardBusy"] == "false", (g["live"], g["cardBusy"])
# Dati simulati: l'avviso rosso c'è se e solo se la fonte è la serie mock (anche di ripiego: data_warning).
a = body.get("assumptions")
assert bool(g["mock"]) == (body["data_source"] == "mock" or bool(a and a["data_warning"])), (g["mock"], body["data_source"])
assert "danger" in g["mockClass"].split(), g["mockClass"]
if g["mock"]:
    assert "Dati simulati, non di mercato" in g["mock"], g["mock"]
# Ipotesi del backtest (Piano 20 e 24): riquadro chiuso, una riga per ipotesi, impronta intera.
assert g["assumptions"]["shown"] == bool(a) and not g["assumptions"]["open"], g["assumptions"]
if a:
    f = g["assumptions"]["fields"]
    # (l'ordine delle righe lo provano i test della pagina: qui il JSON arriva con le chiavi in ordine alfabetico)
    # Giro 5: qualità delle candele (I14) e riscaldamento degli indicatori (I8), se la risposta li ha.
    assert set(f) == {"data_source", "period", "data_start", "execution", "fee_bps", "slippage_bps", "sizing", "stops",
                      "annualization", "initial_capital", "engine", "dataset_sha256"} | \
        ({"candle_quality"} if a.get("candle_quality") else set()) | ({"warmup"} if body.get("warmup") else set()) | \
        ({"approvals"} if a.get("approvals") else set()), sorted(f)
    if a.get("candle_quality"):
        q = a["candle_quality"]
        assert ("nessun problema" in f["candle_quality"]) == (not q["errors"] and not q["warnings"]), f["candle_quality"]
    assert re.fullmatch(r"[0-9a-f]{64}", a["dataset_sha256"]) and re.match(r"[0-9a-f]{64} · [\d.]+ barre$", f["dataset_sha256"]), f
    # L'impronta è dei byte dei dati: con dati veri (snapshot, Yahoo) è la stessa nel browser e nel Python
    # locale; la serie mock generata da Pyodide può differire all'ultima cifra (libm di WebAssembly).
    if not (g["staticSite"] and a["data_source"] == "mock"):
        assert f["dataset_sha256"].startswith(a["dataset_sha256"]), (f["dataset_sha256"], a["dataset_sha256"])
    assert (a["period_start"], a["period_end"], a["data_start"], a["bars"]) == (m["start"], m["end"], m["data_start"], m["bars"]), a
    assert f["period"].startswith("dal %s al %s" % (when(a["period_start"]), when(a["period_end"]))), f["period"]
    assert a["execution"]["mode"] == p["execution"] and a["execution"]["rule"] in f["execution"], f["execution"]
    assert (": dati simulati" in f["data_source"]) == a["data_warning"] == (body["data_source"] == "mock"), f["data_source"]
    assert a["annualization"]["bars_per_year"] == m["bars_per_year"] and ("dal mercato" in f["annualization"]) == (a["annualization"]["method"] == "market"), f
    assert (a["fee_bps"], a["slippage_bps"], a["initial_capital"]) == (p["fee_bps"], p["slippage_bps"], p["initial_capital"]), a
# Confronto con il Buy & Hold sotto ogni metrica (Piano 51): parola e colore secondo il numero mostrato.
bm = body.get("benchmark_metrics")
assert bool(g["benchNote"]) == bool(bm) and (not bm or "sul periodo testato" in g["benchNote"]), g["benchNote"]
vs = {"Rendimento %": ("total_return_pct", 2, "higher"), "CAGR %": ("cagr_pct", 2, "higher"), "Sharpe": ("sharpe_ratio", 3, "higher"),
      "Volatilità annua %": ("annual_volatility_pct", 2, "lower"), "Max DD %": ("max_drawdown_pct", 2, "drawdown")}
if bm:
    assert bm["total_return_pct"] == m["buy_and_hold_return_pct"], (bm, m["buy_and_hold_return_pct"])
for label, tile in g["tiles"].items():
    if not bm or label not in vs:
        assert tile["badge"] is None, (label, tile)
        continue
    field, digits, mode = vs[label]
    mine, ref, b = m[field], bm[field], tile["badge"]
    assert b and "Buy & Hold" in b["text"] and near(re.search(r"\(([-+\d.,]+)\)$", b["text"]).group(1), ref, digits), (label, b, ref)
    if abs(mine - ref) > 10 ** -digits:   # sul filo dell'arrotondamento il «pari» dipende da come si arrotonda: non si giudica
        better = abs(mine) < abs(ref) if mode == "drawdown" else mine < ref if mode == "lower" else mine > ref
        assert b["kind"] == ("better" if better else "worse"), (label, b, mine, ref)
    elif round(mine, digits) == round(ref, digits) and mine == ref:
        assert b["kind"] == "equal" and b["text"].startswith("pari al Buy & Hold"), (label, b)
    words = {"better": ("sopra", "meno profondo", "più bassa"), "worse": ("sotto", "più profondo", "più alta"), "equal": ("pari",)}[b["kind"]]
    assert b["text"].startswith(words), (label, b)
    assert b["color"] == {"better": "rgb(34, 197, 94)", "worse": "rgb(248, 113, 113)", "equal": "rgb(139, 149, 161)"}[b["kind"]], (label, b)
assert g["tiles"]["Dati"]["value"].startswith(body["data_source"]), g["tiles"]["Dati"]
assert (" al " in g["tiles"]["Dati"]["value"]) == (body["data_source"] == "snapshot"), g["tiles"]["Dati"]
# Periodo valutato e riscaldamento (punto 4), regola d'esecuzione e ordine in attesa (punto 2).
# Con candele intraday le date hanno l'ora, scritta in modo leggibile (mai la stringa ISO),
# e la pagina dice che è UTC: nella nota, nelle colonne dei trade e nel grafico.
utc = " (ora UTC)" if intraday else ""
assert g["period"].startswith("Valutato dal %s al %s%s: " % (when(m["start"]), when(m["end"]), utc)), g["period"]
assert ("UTC" in g["card"]) == intraday, "«UTC» si scrive solo con candele intraday"
assert not re.search(r"\dT\d", g["card"]), "nella scheda resta una data ISO con la T"
if m["warmup_bars"]:
    assert "%d barr" % m["warmup_bars"] in g["period"].replace(".", "") and "riscaldamento" in g["period"] and when(m["data_start"]) in g["period"], g["period"]
rule = {"next_open": "apertura della barra successiva", "close": "close della barra del segnale"}[p["execution"]]
assert rule in g["execution"], g["execution"]
assert (m["pending_order"] or "") in g["pending"] and bool(g["pending"]) == bool(m["pending_order"]), g["pending"]
# Metriche principali: «Trade» conta i trade completi (chiusi e aperti), come la tabella.
t = g["tiles"]
assert len(t) == 9, sorted(t)
# Prima l'essenziale (Piano 57): quattro metriche, le altre cinque dietro «Mostra altre 5 metriche».
folded = sorted(k for k, v in t.items() if v["folded"])
assert folded == ["CAGR %", "Dati", "Sharpe", "Volatilità annua %", "Win rate %"], folded
mm = g["metricsMore"]
assert mm and mm["expanded"] in ("true", "false"), mm
opened = mm["expanded"] == "true"
assert mm["text"] == ("Mostra solo le metriche principali" if opened else "Mostra altre 5 metriche"), mm
assert all(t[k]["visible"] == opened and t[k]["hidden"] == (not opened) for k in folded), t
assert all(v["visible"] for k, v in t.items() if k not in folded), t
for label, field, digits in (("Rendimento %", "total_return_pct", 2), ("Buy&Hold %", "buy_and_hold_return_pct", 2),
                             ("CAGR %", "cagr_pct", 2), ("Sharpe", "sharpe_ratio", 3), ("Max DD %", "max_drawdown_pct", 2)):
    assert near(t[label]["value"], m[field], digits), (label, t[label], m[field])
assert it(t["Trade"]["value"]) == m["round_trips"] + m["open_trades"] == len(trips), (t["Trade"], len(trips))
# Campione piccolo e intervalli di confidenza (punto 35).
assert bool(g["sample"]) == bool(m["sample_warning"]), g["sample"]
if m["sample_warning"]:
    assert "campione piccolo" in g["sample"] and "meno di 30 trade chiusi (%d)" % m["round_trips"] in g["sample"], g["sample"]
assert ("IC 95%" in t["Win rate %"]["text"]) == bool(m.get("win_rate_ci95_pct")), t["Win rate %"]
assert ("IC 95%" in g["stats"]["expectancy_pct"]["text"]) == bool(m.get("expectancy_ci95_pct")), g["stats"]["expectancy_pct"]
# Altre statistiche (punti 6 e 33): chiuse all'apertura della pagina, con i campi dell'API.
assert g["closedAtFirst"], "«Altre statistiche» deve essere chiusa all'apertura della pagina"
assert g["statsShown"], "aperta «Altre statistiche», le caselle devono vedersi"
fields = {"expectancy_pct": 2, "profit_factor": 2, "accuracy_magnitude_pct": 2, "accuracy_frequency_pct": 2,
          "fragility_ratio": 2, "best_trade_pct": 2, "worst_trade_pct": 2, "max_consecutive_wins": 0, "max_consecutive_losses": 0,
          "exposure_pct": 2, "calmar_ratio": 3, "max_drawdown_duration_bars": 0, "num_trades": 0}
# Motivi d'uscita (Piano 37): la casella c'è se l'API dà exit_reasons (con gli stop attivi).
reasons_it = {"signal": "segnale", "stop_loss": "stop loss", "take_profit": "take profit", "trailing_stop": "trailing stop"}
assert set(g["stats"]) == set(fields) | ({"exit_reasons"} if "exit_reasons" in m else set()), sorted(g["stats"])
if "exit_reasons" in m:
    want = " · ".join("%s %d" % (reasons_it[r], n) for r, n in m["exit_reasons"].items() if n > 0) or "nessuna"
    assert g["stats"]["exit_reasons"]["value"] == want, (g["stats"]["exit_reasons"], m["exit_reasons"])
for field, digits in fields.items():
    value = m[field]
    assert g["stats"][field]["value"] == "—" if value is None else near(g["stats"][field]["value"], value, digits), (field, g["stats"][field], value)
s = g["stats"]["expectancy_pct"]
if m["expectancy_pct"] is not None:
    negative = it(s["value"]) < 0
    assert ("neg" in s["cls"].split()) == negative == s["value"].startswith("-") == ("negativa" in s["text"]), s
s = g["stats"]["profit_factor"]
if m["profit_factor"] is not None:
    good = it(s["value"]) >= 1.5
    assert ("pos" in s["cls"].split()) == good == ("≥ 1,5" in s["text"]) and ("sotto 1" in s["text"]) == (it(s["value"]) < 1), s
# Tabella dei trade (punto 6): prima il più recente, al massimo 10 righe, il trade aperto si riconosce.
zone = " (UTC)" if intraday and trips else ""
assert g["heads"] == ["Ingresso" + zone, "Uscita" + zone, "Barre", "Netto %", "P&L", "Commissioni", "Stato", "Motivo"], g["heads"]
assert len(g["rows"]) == min(len(trips), 10), (len(g["rows"]), len(trips))
assert bool(g["more"]) == (len(trips) > 10), g["more"]
for row, trip in zip(g["rows"], reversed(trips)):
    c, is_open = row["cells"], trip["status"] == "open"
    assert c[0] == when(trip["entry_time"]) and it(c[2]) == trip["bars"], (row, trip)
    assert c[1] == ("— (ultimo close)" if is_open else when(trip["exit_time"])), (row, trip)
    assert (re.search(r" \d\d:\d\d$", c[0]) is not None) == intraday, "l'ora nella tabella dei trade solo in intraday: %r" % c[0]
    assert near(c[3], trip["net_pct"], 2) and near(c[4], trip["pnl"], 2) and near(c[5], trip["fees"], 2), (row, trip)
    assert row["open"] == is_open and c[6] == ("aperto" if is_open else "chiuso"), (row, trip)
    assert c[7] == ("—" if is_open else reasons_it[trip["exit_reason"]]), (row, trip)
    for i in (3, 4):
        assert row["tones"][i] == tone(c[i]) and c[i].startswith("+") == (it(c[i]) > 0), (i, row)
# Grafico (punto 2): un marker per barra con esecuzioni e una riga del tooltip per esecuzione (BUY e
# SELL sulla stessa barra: un rombo, due righe); la barra d'uscita non è «liquidità» né grigia,
# e dove il grafico dice liquidità l'equity è davvero ferma. Tooltip con i numeri all'italiana.
c = g["chart"]
if c:
    closed = sum(t["status"] == "closed" for t in trips)
    dates = [t["date"] for t in body["trades"]]
    assert len(body["trades"]) == m["num_trades"], (len(body["trades"]), m["num_trades"])
    assert c["markers"] == len(set(dates)) and c["orders"] == m["num_trades"], (c, m["num_trades"])
    assert c["both"] == sum(dates.count(d) > 1 for d in set(dates)), (c["both"], dates)
    assert c["stopExits"] == sum(t["status"] == "closed" and t["exit_reason"] != "signal" for t in trips), c
    assert c["exit"] == closed and c["exitGrey"] == 0 and c["movingFlat"] == 0, (c, closed)
    assert c["label"] == "x: 9.589,57" and body["symbol"] in c["aria"], c
    # Asse e tooltip: una etichetta per barra, tutte diverse (in intraday con l'ora).
    curve = body["equity_curve"]
    assert c["points"] == c["distinct"] == len(curve), (c["points"], c["distinct"], len(curve))
    assert c["first"] == when(curve[0]["date"]) and c["last"] == when(curve[-1]["date"]), (c["first"], c["last"])
    assert c["first"] in c["aria"] and c["last"] in c["aria"], c["aria"]
    assert c["title"] == c["first"] + (" UTC" if intraday else "") and c["axis"] == ("Ora UTC" if intraday else ""), (c["title"], c["axis"])
    assert ("(ora UTC)" in c["aria"]) == intraday, c["aria"]
# Grafico dei prezzi (Piano 19 e 45): una candela per barra della risposta, tempi UTC in secondi strettamente
# crescenti, un segno per ordine eseguito, drawdown in un secondo riquadro, logo di TradingView (licenza),
# righe dei trade cliccabili. Senza la libreria la riga sotto il riquadro lo dice.
pc = g["price"]
if pc:
    from datetime import datetime, timezone

    def utc(d):
        dt = datetime.fromisoformat(d if "T" in d else d + "T00:00:00")
        return int((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp())

    bars = body["bars"]
    assert pc["candles"] == len(bars) == len(body["equity_curve"]) and pc["increasing"], pc
    assert (pc["first"], pc["last"]) == (utc(bars[0]["date"]), utc(bars[-1]["date"])), (pc, bars[0]["date"], bars[-1]["date"])
    assert pc["markers"] == len(body["trades"]) and pc["buys"] == sum(t["side"] == "BUY" for t in body["trades"]), (pc, len(body["trades"]))
    assert pc["drawdown"] == len(body["equity_curve"]) and pc["panes"] == 2 and pc["ddMin"] <= 0, pc
    assert pc["canvases"] > 0 and pc["height"] >= 300 and pc["width"] > 200 and pc["overflow"] <= 0 and pc["logo"], pc
    assert pc["rows"] == len(g["rows"]), (pc["rows"], len(g["rows"]))
else:
    assert g["priceNote"].startswith("Grafico dei prezzi non disponibile: "), g["priceNote"]
EOF
}

# ------------------------------------------------------------- Pagina e grafico
# Copie locali delle librerie (rete chiusa): servite con CORS, perché la pagina le chiede con crossorigin e
# integrity come i suoi tag del CDN; lwc-alterato.js è la stessa libreria con un byte in più (SRI deve rifiutarla).
CHARTJS_URL=""
LWC_URL=""
LIBS="$OUT_DIR/libs"
if [[ -n "${CHARTJS_FILE:-}${LWC_FILE:-}" ]]; then
  mkdir -p "$LIBS"
  LIB_BASE="http://127.0.0.1:$((PORT + 1))"
  if [[ -n "${CHARTJS_FILE:-}" ]]; then
    [[ -f "$CHARTJS_FILE" ]] || fail "CHARTJS_FILE non trovato: $CHARTJS_FILE"
    cp "$CHARTJS_FILE" "$LIBS/chart.umd.js"
    { cat "$CHARTJS_FILE"; echo "/* copia alterata */"; } > "$LIBS/chart-alterato.js"
    CHARTJS_URL="$LIB_BASE/chart.umd.js"
  fi
  if [[ -n "${LWC_FILE:-}" ]]; then
    [[ -f "$LWC_FILE" ]] || fail "LWC_FILE non trovato: $LWC_FILE"
    cp "$LWC_FILE" "$LIBS/lwc.js"
    { cat "$LWC_FILE"; echo "/* copia alterata */"; } > "$LIBS/lwc-alterato.js"
    LWC_URL="$LIB_BASE/lwc.js"
  fi
  python3 - "$LIBS" "$((PORT + 1))" >"$OUT_DIR/libs-server.log" 2>&1 <<'EOF' &
import functools, http.server, sys
class Handler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[2])), functools.partial(Handler, directory=sys.argv[1])).serve_forever()
EOF
  CHART_PID=$!
  for _ in $(seq 1 20); do curl -fs -o /dev/null "$LIB_BASE/" && break; sleep 0.25; done
  ok "librerie servite in locale da $LIB_BASE (Chart.js: ${CHARTJS_URL:-no}, Lightweight Charts: ${LWC_URL:-no})"
fi
STUDY_LOOK='(() => { const look = (id) => { const b = document.getElementById(id + "-body");
    return { table: !!b.querySelector("table"), busy: document.getElementById(id).getAttribute("aria-busy") === "true", text: b.textContent,
             rows: b.querySelectorAll("tbody tr").length }; };
  return { q: studyQuery ? studyQuery.toString() : "", ho: look("study-holdout"), mc: look("study-mc"), sig: look("study-signal"),
           jobs: window.__jobs || null, method: document.getElementById("mc-method").value,
           horizons: document.getElementById("sig-horizons").value }; })()'
# Carica le copie locali delle librerie che il CDN non ha dato, con l'integrity del tag della pagina, e rifà il backtest.
load_local_libs() {
  js "(async () => {
    const want = [['Chart', 'chart.js@', '$CHARTJS_URL'], ['LightweightCharts', 'lightweight-charts@', '$LWC_URL']];
    const loaded = [];
    for (const [name, pkg, url] of want) {
      if (!url || window[name]) continue;
      const tag = document.querySelector('script[src*=\"/npm/' + pkg + '\"]');
      await new Promise((res, rej) => { const s = document.createElement('script');
        s.integrity = tag.integrity; s.crossOrigin = 'anonymous'; s.src = url;
        s.onload = () => res(true); s.onerror = () => rej('copia locale di ' + name + ' rifiutata o mancante');
        document.head.appendChild(s); });
      loaded.push(name);
    }
    if (loaded.length) await backtest();
    return loaded;
  })()"
}
# Storico dei backtest nel browser (giro 6, voce 21): due backtest con SMA diverse chiesti come dal pulsante (si salvano
# solo quelli), riquadro aperto, le due prove più recenti spuntate; salvate in localStorage, confronto affiancato con la
# prima colonna e i nomi dei gruppi fermi, grafico con una linea per prova e il Buy & Hold, pagina che non scorre di lato, pulsanti a tutta larghezza sotto i 480 px. Alla seconda finestra
# lo storico c'è ancora (la pagina è stata riaperta). Alla fine toglie le spunte, chiude il riquadro e rifà il backtest
# con SMA 20. Questo blocco, fino alla fine di check_history, è uguale in tools/smoke_dashboard.sh e in
# tools/smoke_static.sh: tests/test_dashboard_page.py controlla che le due copie coincidano.
HISTORY_LOOK='(async () => {
  const set = (id, v) => { const e = document.getElementById(id); e.value = v; e.dispatchEvent(new Event("change", { bubbles: true })); };
  const stored = () => { try { const v = JSON.parse(localStorage.getItem("qts_backtest_history_v1")); return Array.isArray(v) ? v.length : -1; } catch (e) { return -1; } };
  const before = stored();
  set("bt-short", "12"); await backtest(true);
  set("bt-short", "15"); await backtest(true);
  const box = document.getElementById("history-box"); box.open = true;
  for (let k = 0; k < 2; k++) { const b = document.querySelectorAll("#history-table input[data-hid]")[k]; if (b && !b.checked) b.click(); }
  await new Promise(r => setTimeout(r, 400));
  const cmp = document.getElementById("history-cmp"), canvas = document.getElementById("history-chart");
  const ch = window.Chart && Chart.getChart ? Chart.getChart(canvas) : null;
  const hint = cmp.querySelector(".scroll-hint"), rowHead = cmp.querySelector("tbody th[scope=row]"), grp = cmp.querySelector("tr.grp th");
  const out = { before, after: stored(), rows: document.querySelectorAll("#history-table tbody tr").length,
    shown: !document.getElementById("history-compare").hidden, heads: [...cmp.querySelectorAll("thead th")].map(t => t.textContent),
    lib: !!window.Chart, lines: ch ? ch.data.datasets.length : 0, spanGaps: ch ? ch.data.datasets.every(d => d.spanGaps === true) : null,
    height: canvas.clientHeight, aria: canvas.getAttribute("aria-label"), chartNote: document.getElementById("history-chart-note").textContent,
    note: document.getElementById("history-note").textContent, scrollWidth: document.documentElement.scrollWidth, innerWidth,
    buttons: [...document.querySelectorAll("#history-actions button")].map(b => Math.round(b.getBoundingClientRect().width)),
    actions: Math.round(document.getElementById("history-actions").getBoundingClientRect().width),
    hint: hint ? getComputedStyle(hint).display : null, sticky: rowHead ? getComputedStyle(rowHead).position : null,
    grpSticky: grp ? getComputedStyle(grp).position : null };
  for (let k = 0; k < 10; k++) { const c = document.querySelector("#history-table input[data-hid]:checked"); if (!c) break; c.click(); }
  box.open = false;
  set("bt-short", "20"); await backtest(true);
  return out;
})()'
check_history() {   # check_history <etichetta> <larghezza della finestra> <1 se è la seconda finestra>
  local label="$1" width="$2" again="$3" got
  got="$(AGENT_BROWSER_DEFAULT_TIMEOUT=180000 js "$HISTORY_LOOK")" || fail "$label storico dei backtest: prova non eseguita"
  python3 - "$got" "$width" "$again" "${ALLOW_NO_CHARTJS:-0}" <<'EOF' || fail "$label storico dei backtest: $got"
import json, sys
g, wide, again, allow = json.loads(sys.argv[1]), int(sys.argv[2]) >= 600, sys.argv[3] == "1", sys.argv[4] == "1"
assert g["after"] >= 2 and g["rows"] == g["after"], "prove salvate in localStorage e mostrate: %s" % g
assert not again or g["before"] >= 2, "riaperta la pagina lo storico deve esserci ancora: %s" % g
assert g["note"] == "", g["note"]
assert g["shown"] and len(g["heads"]) == 3, g["heads"]
assert g["heads"][1].startswith("Prova 1") and "SMA 15/50" in g["heads"][1] and "SMA 12/50" in g["heads"][2], g["heads"]
if g["lib"]:
    assert g["lines"] >= 3 and g["spanGaps"] and g["height"] >= 200 and "Prova 1" in g["aria"], g
elif not allow:
    sys.exit("Chart.js non caricato dal CDN (ALLOW_NO_CHARTJS=1 o CHARTJS_FILE=…)")
else:
    assert g["chartNote"].startswith("Grafico del confronto non disponibile"), g
assert g["scrollWidth"] <= g["innerWidth"], "la pagina scorre di lato: %s" % g
assert g["sticky"] == g["grpSticky"] == "sticky" and g["hint"] == ("none" if wide else "block"), g
if int(sys.argv[2]) <= 480:
    assert g["buttons"] and all(b >= g["actions"] - 2 for b in g["buttons"]), "pulsanti a tutta larghezza: %s" % g
print("%d prove nel browser, confronto di 2 con %d linee nel grafico, la pagina non scorre di lato" % (g["after"], g["lines"]))
EOF
  ok "$label storico dei backtest: $(python3 -c 'import json,sys; g=json.loads(sys.argv[1]); print("%d prove salvate, 2 confrontate, %d linee, larghezza %d su %d px" % (g["after"], g["lines"], g["scrollWidth"], g["innerWidth"]))' "$got")"
}
# Dati ripetibili (giro 7, voce 24, contratto I17): «Rifai con gli stessi dati» dalle ipotesi del backtest e «Rifai» sulla
# prova più recente dello storico rifanno il backtest con dataset=<impronta> (in lastBq) e danno le stesse metriche; un'impronta
# inventata dà il 404 del server (o di Python nel browser) con «Rifai con i dati di oggi», che rifà il backtest senza impronta.
# Nelle ipotesi la qualità delle candele di SPY usa il calendario NYSE/Nasdaq (voce 25, contratto I18). Il testo del 404 resta
# in SAME_DATA_GOT per chi lo confronta con l'API. Questo blocco, fino alla fine di check_same_data, è uguale in
# tools/smoke_dashboard.sh e in tools/smoke_static.sh: tests/test_dashboard_page.py controlla che le due copie coincidano.
SAME_DATA_LOOK='(async () => {
  const until = async (f) => { for (let i = 0; i < 1200 && !f(); i++) await new Promise(r => setTimeout(r, 100)); return f(); };
  const metrics = () => [...document.querySelectorAll("#metrics .metric")].map(e => e.textContent).join("|");
  const asked = () => (lastBq ? lastBq.get("dataset") : null);
  const quality = () => { const q = document.querySelector("#bt-assumptions-body [data-field=candle_quality]"); return q ? q.textContent : ""; };
  await backtest(true);
  const first = { metrics: metrics(), sha: lastMetricsBody && lastMetricsBody.assumptions ? lastMetricsBody.assumptions.dataset_sha256 : null, quality: quality() };
  const box = document.getElementById("bt-assumptions"), same = document.getElementById("bt-same");
  box.open = true;
  const sameShown = !same.hidden && same.getBoundingClientRect().width > 0;
  same.click(); await until(() => !btBusy);
  const viaSame = { metrics: metrics(), dataset: asked(), params: document.getElementById("bt-params").textContent };
  box.open = false;
  const hist = document.getElementById("history-box"); hist.open = true;
  const redo = document.querySelector("#history-table button[data-redo]");
  if (redo) { redo.click(); await until(() => !btBusy); }
  const viaHistory = { found: !!redo, metrics: metrics(), dataset: asked() };
  hist.open = false;
  nextDataset = "0".repeat(64); await backtest(true);
  const today = document.getElementById("bt-today");
  const gone = { text: document.getElementById("bt-params").textContent, today: !today.hidden };
  today.click(); await until(() => !btBusy);
  return { first, sameShown, viaSame, viaHistory, gone, after: { metrics: metrics(), dataset: asked() },
           scrollWidth: document.documentElement.scrollWidth, innerWidth };
})()'
SAME_DATA_GOT=""
check_same_data() {   # check_same_data <etichetta>
  local label="$1" got
  got="$(AGENT_BROWSER_DEFAULT_TIMEOUT=240000 js "$SAME_DATA_LOOK")" || fail "$label dati ripetibili: prova non eseguita"
  SAME_DATA_GOT="$got"
  python3 - "$got" <<'EOF' || fail "$label dati ripetibili: $got"
import json, re, sys
g = json.loads(sys.argv[1])
f = g["first"]
assert re.fullmatch(r"[0-9a-f]{64}", f["sha"] or ""), f
assert "calendario NYSE/Nasdaq" in f["quality"], "qualità delle candele senza il calendario: %r" % f["quality"]
assert g["sameShown"], "«Rifai con gli stessi dati» non si vede nelle ipotesi aperte"
assert g["viaSame"]["dataset"] == f["sha"] and g["viaSame"]["metrics"] == f["metrics"], g["viaSame"]
assert ("Stessi dati della prova scelta (impronta %s)." % f["sha"][:8]) in g["viaSame"]["params"], g["viaSame"]["params"]
assert g["viaHistory"]["found"] and g["viaHistory"]["dataset"] == f["sha"] and g["viaHistory"]["metrics"] == f["metrics"], g["viaHistory"]
t = g["gone"]["text"]
assert t.startswith("Errore: Dati con impronta 000000000000… non disponibili per SPY 1d 2y: "), t
assert t.endswith("Rifai il backtest senza dataset per usare i dati di oggi.") and g["gone"]["today"], g["gone"]
assert g["after"]["dataset"] is None and g["after"]["metrics"] == f["metrics"], g["after"]
assert g["scrollWidth"] <= g["innerWidth"], "la pagina scorre di lato: %s" % g
EOF
  ok "$label dati ripetibili: «Rifai con gli stessi dati» e «Rifai» dallo storico (dataset=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["first"]["sha"][:12])' "$got")…) danno le stesse metriche; impronta inventata: 404 e «Rifai con i dati di oggi»; calendario NYSE/Nasdaq"
}
# Giro 9 (voci 39 e 42). Consenso tecnico: tre badge con il testo («15m · acquisto», non solo il colore), role listitem, uguali a
# GET /api/rating (cache di 300 s sul server: la stessa risposta), e la pagina che non scorre di lato. Pivot: 7 linee tratteggiate
# sulle candele con i prezzi di /api/rating?symbol=SPY&timeframes=1d e la legenda. Rischio fisso per trade: «Dimensionamento» →
# «Rischio fisso per trade (ATR)» porta il motore a eventi, il backtest chiede sizer=volatility e dà gli stessi numeri e le stesse
# ipotesi dell'API; poi il modulo torna alla quota della cassa e al motore vettorizzato.
check_round9() {   # check_round9 <etichetta>
  local label="$1" rating pivots vol
  ab wait --fn 'document.querySelectorAll("#rating-badges li").length === 3' >/dev/null \
    || fail "$label consenso tecnico: badge non comparsi: $(ab get text '#rating-card' 2>/dev/null)"
  rating="$(js '({ badges: [...document.querySelectorAll("#rating-badges li")].map(li => li.textContent.trim()),
    roles: [...document.querySelectorAll("#rating-badges li")].map(li => li.getAttribute("role")),
    details: document.getElementById("rating-details").textContent, note: document.getElementById("rating-note").textContent,
    overflow: document.documentElement.scrollWidth - innerWidth })')"
  curl -fs --max-time 60 "$API_URL/api/rating" -o "$OUT_DIR/rating.json" || fail "$label $API_URL/api/rating non risponde"
  python3 - "$rating" "$OUT_DIR/rating.json" <<'PYEOF' || fail "$label consenso tecnico diverso da /api/rating: $rating"
import json, sys
u, api = json.loads(sys.argv[1]), json.load(open(sys.argv[2]))
def badge(tf, f):
    if not f.get("available"):
        return f"{tf} · non disponibile"
    return f"{tf} · " + (f["label_text"] if f.get("label") else "dati insufficienti")
want = [badge(tf, api["timeframes"][tf]) for tf in ("15m", "1h", "1d")]
assert u["badges"] == want, (u["badges"], want)
assert u["roles"] == ["listitem"] * 3, u["roles"]
assert u["note"] == "", u["note"]
assert u["overflow"] <= 0, "la pagina scorre di lato di %d px" % u["overflow"]
print(" · ".join(u["badges"]))
PYEOF
  ok "$label consenso tecnico: $(python3 -c 'import json,sys; print(" | ".join(json.loads(sys.argv[1])["badges"]))' "$rating"), nessuno scorrimento laterale"
  if [[ "$(js '!!window.LightweightCharts')" == true ]]; then
    ab wait --fn '!!(priceChart && priceChart.pivotLines && priceChart.pivotLines.length === 7)' >/dev/null \
      || fail "$label pivot: linee non disegnate: $(ab get text '#price-pivots-note' 2>/dev/null)"
    pivots="$(js '({ prices: priceChart.pivotLines.map(l => l.options().price), styles: priceChart.pivotLines.map(l => l.options().lineStyle),
      titles: priceChart.pivotLines.map(l => l.options().title), legend: document.getElementById("price-pivots-note").textContent,
      choice: document.getElementById("price-pivots").value })')"
    curl -fs --max-time 60 "$API_URL/api/rating?symbol=SPY&timeframes=1d" -o "$OUT_DIR/rating-1d.json" || fail "$label /api/rating?timeframes=1d non risponde"
    python3 - "$pivots" "$OUT_DIR/rating-1d.json" "$label" <<'PYEOF' || fail "$label pivot diversi da /api/rating: $pivots"
import json, sys
u, api, label = json.loads(sys.argv[1]), json.load(open(sys.argv[2])), sys.argv[3]
c = api["pivots"]["classic"]
assert u["choice"] == "classic", u["choice"]
# Lightweight Charts può cambiare l'ultima cifra del prezzo della linea: si confronta entro 1e-12 relativo.
want = [c[k] for k in ("R3", "R2", "R1", "P", "S1", "S2", "S3")]
assert len(u["prices"]) == 7 and all(abs(a - b) <= 1e-12 * max(1.0, abs(b)) for a, b in zip(u["prices"], want)), (u["prices"], c)
assert set(u["styles"]) == {2}, "linee tratteggiate (LineStyle.Dashed)"
narrow = "390" in label
assert u["titles"] == ([""] * 7 if narrow else ["R3", "R2", "R1", "P", "S1", "S2", "S3"]), u["titles"]
assert u["legend"].startswith("Pivot classici dalla candela giornaliera del "), u["legend"]
PYEOF
    ok "$label pivot classici: 7 linee tratteggiate con i prezzi di /api/rating ($(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["legend"])' "$pivots"))"
  fi
  vol="$(js '(async () => {
    const set = (id, v) => { const e = document.getElementById(id); e.value = v; e.dispatchEvent(new Event("change", { bubbles: true })); };
    document.getElementById("bt-advanced").open = true;
    set("bt-size", "100"); set("bt-qty", "0"); set("bt-sizer", "volatility");
    const engine = document.getElementById("bt-engine").value, fields = !document.getElementById("bt-vol-fields").hidden;
    set("bt-risk-pct", "1"); set("bt-atr-mult", "2"); set("bt-atr-window", "14");
    await backtest(true);
    const out = { engine, fields, query: lastBq ? lastBq.toString() : "", sizing: (document.querySelector("#bt-assumptions-body [data-field=sizing]") || {}).textContent,
      used: document.getElementById("bt-engine-used").textContent, ret: lastMetricsBody ? lastMetricsBody.metrics.total_return_pct : null,
      overflow: document.documentElement.scrollWidth - innerWidth };
    set("bt-sizer", "percent"); set("bt-engine", "vectorized"); document.getElementById("bt-advanced").open = false;
    await backtest(true);
    return out; })()')"
  local vq; vq="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["query"])' "$vol")"
  curl -fs --max-time 60 "$API_URL/api/backtest?$vq" -o "$OUT_DIR/backtest-volatility.json" || fail "$label /api/backtest?$vq non risponde"
  python3 - "$vol" "$OUT_DIR/backtest-volatility.json" <<'PYEOF' || fail "$label rischio fisso per trade diverso da /api/backtest: $vol"
import json, sys
u, api = json.loads(sys.argv[1]), json.load(open(sys.argv[2]))
assert u["engine"] == "events" and u["fields"], u
for part in ("engine=events", "sizer=volatility", "risk_pct=1", "atr_mult=2", "atr_window=14", "trade_quantity=0"):
    assert part in u["query"].split("&"), (part, u["query"])
assert u["sizing"] == "rischio 1% della cassa per trade, stop teorico a 2 × ATR(14) della candela del segnale, al massimo 100% della cassa", u["sizing"]
assert api["assumptions"]["sizing"]["sizer"] == "volatility", api["assumptions"]["sizing"]
assert u["ret"] == api["metrics"]["total_return_pct"], (u["ret"], api["metrics"]["total_return_pct"])
assert "rischio fisso per trade" in u["used"], u["used"]
assert u["overflow"] <= 0, u["overflow"]
PYEOF
  ok "$label rischio fisso per trade: motore a eventi, ipotesi «$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["sizing"])' "$vol")», rendimento uguale a /api/backtest"
}

# Giro 10 (voci 72 e 37, contratti I21, I22, I23). Menu «Strategia» uguale a GET /api/strategies; scelta RSI/MACD: campi del
# catalogo (5 in vista, gli altri in «Altri parametri della strategia»), le SMA nascoste, richiesta con strategy e senza SMA, e
# metriche uguali a /api/backtest con la stessa richiesta; training/test e griglia bloccati (nessuna richiesta), Monte Carlo
# che risponde; lente 5m con take profit e stop: sul server mock la riga «Lente» delle ipotesi dice il motivo dell'API; riga
# «Uscite della strategia» dello stato uguale a exitsText(/api/status); storico con una prova RSI e una con le medie mobili
# confrontate; nessuno scorrimento laterale. Alla fine il modulo torna alle medie mobili, senza stop né lente.
R10_LOOK="$(cat <<'EOF'
(async () => {
  const $ = (id) => document.getElementById(id);
  const set = (id, v, ev = "change") => { const e = $(id); e.value = v; e.dispatchEvent(new Event(ev, { bubbles: true })); };
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const sent = [], realFetch = window.fetch;
  window.fetch = (u, o) => { sent.push(String(u)); return realFetch(u, o); };
  const out = {};
  try {
    for (let i = 0; i < 100 && strategyState === "loading"; i++) await sleep(100);
    out.state = strategyState;
    out.menu = [...$("bt-strategy").options].map(o => [o.value, o.textContent]);
    set("bt-strategy", "rsi_macd_fuzzy");
    $("bt-strategy-more").open = true;
    out.fields = { main: $("bt-strategy-main").querySelectorAll("input").length, more: $("bt-strategy-more-fields").querySelectorAll("input").length,
      labels: [...$("bt-strategy-main").querySelectorAll("label")].map(l => [l.htmlFor, l.textContent.trim()]),
      sma: $("bt-short-box").hidden && $("bt-long-box").hidden, overflow: document.documentElement.scrollWidth - innerWidth };
    await backtest(true);
    const m = lastMetricsBody ? lastMetricsBody.metrics : {};
    out.rsi = { q: lastBq ? lastBq.toString() : "", params: $("bt-params").textContent, ret: m.total_return_pct, sharpe: m.sharpe_ratio,
      trades: m.num_trades, strategy: m.strategy };
    out.locks = Object.fromEntries(["holdout", "grid", "mc"].map(s => [s, { disabled: $(`study-${s}-summary`).getAttribute("aria-disabled"),
      lock: $(`study-${s}-lock`).hidden ? "" : $(`study-${s}-lock`).textContent }]));
    $("study-holdout").open = true; $("study-grid").open = true; $("study-mc").open = true;
    await sleep(300);
    for (let i = 0; i < 900 && !($("study-mc").getAttribute("aria-busy") !== "true" && ($("study-mc-body").querySelector("table") || /Errore/.test($("study-mc-body").textContent))); i++) await sleep(200);
    out.mc = { table: !!$("study-mc-body").querySelector("table"), text: $("study-mc-body").textContent.slice(0, 200),
               holdout: $("study-holdout-body").textContent, grid: $("study-grid-body").textContent };
    for (const id of ["study-holdout", "study-grid", "study-mc"]) $(id).open = false;
    $("bt-advanced").open = true;
    set("bt-target", "10", "input"); set("bt-stop", "5", "input");
    set("bt-lens", "5m");
    out.lensOn = !$("bt-lens").disabled;
    await backtest(true);
    out.lens = { q: lastBq ? lastBq.toString() : "", row: ($("bt-assumptions-body").querySelector("[data-field=lens]") || {}).textContent || null,
                 more: ($("more-stats-body").querySelector("[data-field=lens]") || {}).textContent || null };
    const rows = [...$("status").querySelectorAll("span")], kv = {};
    for (let i = 0; i + 1 < rows.length; i += 2) kv[rows[i].textContent] = rows[i + 1].textContent;
    out.status = { strategy: kv["Strategia"] ?? null, exits: kv["Uscite della strategia"] ?? null,
                   want: lastStatus && "strategy_exits" in lastStatus ? exitsText(lastStatus.strategy_exits) : null };
    const rsiE = historyList.find(e => e.strategy === "rsi_macd_fuzzy"), maE = historyList.find(e => !e.strategy);
    if (rsiE && maE) {
      $("history-box").open = true; historyPicked = [rsiE.id, maE.id]; drawHistory();
      await sleep(200);
      out.history = { text: $("history-cmp").textContent, overflow: document.documentElement.scrollWidth - innerWidth };
      historyPicked = []; drawHistory(); $("history-box").open = false;
    } else out.history = null;
    out.overflow = Math.max(out.fields.overflow, document.documentElement.scrollWidth - innerWidth);
    out.sent = sent.filter(u => /\/api\/(backtest\/holdout|backtest\/grid)|kind=(holdout|grid)/.test(u));
  } finally {
    window.fetch = realFetch;
    set("bt-strategy", "moving_average_crossover"); $("bt-strategy-more").open = false;
    set("bt-target", "", "input"); set("bt-stop", "", "input"); set("bt-lens", "off"); $("bt-advanced").open = false;
    await backtest();
  }
  return out;
})()
EOF
)"
check_round10() {   # check_round10 <etichetta>
  local label="$1" got rq lq
  curl -fs --max-time 30 "$API_URL/api/strategies" -o "$OUT_DIR/strategies.json" || fail "$label $API_URL/api/strategies non risponde"
  curl -fs --max-time 30 "$API_URL/api/status" -o "$OUT_DIR/status-r10.json" || fail "$label $API_URL/api/status non risponde"
  got="$(AGENT_BROWSER_DEFAULT_TIMEOUT=240000 js "$R10_LOOK")" || fail "$label giro 10: prova non eseguita"
  rq="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["rsi"]["q"])' "$got")"
  lq="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["lens"]["q"])' "$got")"
  curl -fs --max-time 120 "$API_URL/api/backtest?$rq" -o "$OUT_DIR/backtest-rsi.json" || fail "$label /api/backtest?$rq non risponde"
  curl -fs --max-time 120 "$API_URL/api/backtest?$lq" -o "$OUT_DIR/backtest-lens.json" || fail "$label /api/backtest?$lq non risponde"
  python3 - "$got" "$OUT_DIR/strategies.json" "$OUT_DIR/backtest-rsi.json" "$OUT_DIR/backtest-lens.json" "$OUT_DIR/status-r10.json" "$REMOTE" <<'PYEOF' \
    || fail "$label giro 10: $got"
import json, sys, urllib.parse as up
g, cat, rsi, lens, st, remote = (json.loads(sys.argv[1]), *(json.load(open(f)) for f in sys.argv[2:6]), sys.argv[6] == "1")
assert g["state"] == "ok" and g["menu"] == [[s["name"], s["label"]] for s in cat["strategies"]], (g["menu"], cat)
spec = next(s for s in cat["strategies"] if s["name"] == "rsi_macd_fuzzy")
n = len(spec["params"])
assert g["fields"]["main"] == min(5, n) and g["fields"]["more"] == max(0, n - 5) and g["fields"]["sma"], g["fields"]
assert [l[1] for l in g["fields"]["labels"]] == [p["label"] for p in spec["params"][:5]], g["fields"]["labels"]
q = dict(up.parse_qsl(g["rsi"]["q"]))
assert q["strategy"] == "rsi_macd_fuzzy" and "short_window" not in q and "long_window" not in q, q
assert set(q) >= {p["name"] for p in spec["params"]}, q
m = rsi["metrics"]
assert m["strategy"] == g["rsi"]["strategy"] == "rsi_macd_fuzzy", (m["strategy"], g["rsi"]["strategy"])
assert (g["rsi"]["ret"], g["rsi"]["sharpe"], g["rsi"]["trades"]) == (m["total_return_pct"], m["sharpe_ratio"], m["num_trades"]), (g["rsi"], m)
assert ("strategia " + spec["label"] + " (RSI ") in g["rsi"]["params"], g["rsi"]["params"]
lock = "Solo per «Incrocio di medie mobili»: cerca coppie di medie."
assert g["locks"]["holdout"] == g["locks"]["grid"] == {"disabled": "true", "lock": lock}, g["locks"]
assert g["locks"]["mc"] == {"disabled": None, "lock": ""}, g["locks"]
assert g["sent"] == [], "studi bloccati che hanno mandato richieste: %s" % g["sent"]
assert g["mc"]["table"] and "Errore" not in g["mc"]["text"], g["mc"]
assert g["mc"]["holdout"] == lock and g["mc"]["grid"] == lock, g["mc"]
assert g["lensOn"] and "lens=5m" in g["lens"]["q"].split("&"), g["lens"]
api_lens = lens["assumptions"]["lens"]
if api_lens["used"]:
    assert g["lens"]["row"].startswith("5 minuti, ") and g["lens"]["more"], g["lens"]
else:
    assert g["lens"]["row"] == api_lens["reason"], (g["lens"]["row"], api_lens)
if not remote:
    assert not api_lens["used"] and api_lens["reason"].startswith("Lente non usata: le candele 5m non sono di mercato"), api_lens
if "strategy_exits" in st:
    assert g["status"]["exits"] == g["status"]["want"] and g["status"]["exits"], g["status"]
if not remote:
    assert g["status"]["exits"].startswith("stop 5% · target 10% · trailing spento"), g["status"]
    assert g["status"]["strategy"] == "Incrocio di medie mobili (SMA) · SMA %s / %s" % (st["params"]["short_window"], st["params"]["long_window"]), g["status"]
h = g["history"]
assert h and spec["label"] in h["text"] and "Incrocio di medie mobili (SMA)" in h["text"] and "Parametri della strategia" in h["text"], h
assert g["overflow"] <= 0 and h["overflow"] <= 0, "la pagina scorre di lato: %s" % g
PYEOF
  ok "$label giro 10: $(python3 -c 'import json,sys; g=json.loads(sys.argv[1]); print("strategie %d · RSI %s%% · lente «%s» · uscite «%s»" % (len(g["menu"]), g["rsi"]["ret"], g["lens"]["row"], g["status"]["exits"]))' "$got"); studi MA bloccati con RSI, Monte Carlo risponde, storico RSI e SMA confrontati"
}

# Giro 11 (voci 30, 44 e 60; contratti I24-I27). Scheda del backtest: caselle «Rispetto al Buy & Hold» uguali a
# relative_metrics della stessa risposta (con la virgola), riga #bt-risk e tabella del profilo con le classi di risk_profile e
# il testo delle soglie (rules); grafico dei mesi con una barra per mese e serie, i mesi parziali di monthly_summary
# tratteggiati e l'etichetta della media dei mesi interi. Riquadro del bot: «Mesi del bot» uguali a GET /api/bot/equity/monthly
# (sul server locale dopo un ciclo: 1 mese, parziale e simulato, DATA_SOURCE=mock), poi la risposta sostituita con un caso della
# fixture condivisa (tests/fixtures/bot_months.json) con un mese dopo una pausa e uno simulato. 390 px senza scorrimento laterale.
R11_LOOK="$(cat <<'EOF'
(async () => {
  const $ = (id) => document.getElementById(id), wait = (ms) => new Promise(r => setTimeout(r, ms));
  const until = async (f, ms = 30000) => { const end = Date.now() + ms; while (Date.now() < end) { if (f()) return true; await wait(100); } return false; };
  await backtest();
  $("more-stats").open = true;
  const out = { q: formQuery().toString(), relHidden: $("more-stats-relative").hidden, riskHidden: $("more-stats-risk").hidden,
    tiles: Object.fromEntries([...document.querySelectorAll("#more-stats-relative-body [data-field]")].map(e => [e.dataset.field, e.querySelector("b").textContent])),
    btRisk: $("bt-risk").hidden ? null : $("bt-risk").textContent,
    riskWords: [...document.querySelectorAll("#bt-risk .risk-word")].map(e => [e.className, e.textContent]),
    riskRows: Object.fromEntries([...document.querySelectorAll("#more-stats-risk-body tr[data-field]")].map(r => [r.dataset.field, [...r.querySelectorAll("td")].map(c => c.textContent)])),
    rules: $("more-stats-risk-rules").textContent,
    chart: { hidden: $("monthly-chart").hidden, bars: document.querySelectorAll("#monthly-chart .mb-bar").length,
      partial: [...new Set([...document.querySelectorAll('#monthly-chart .mb-bar[data-partial="1"]')].map(e => e.dataset.month))],
      months: [...new Set([...document.querySelectorAll("#monthly-chart .mb-bar")].map(e => e.dataset.month))],
      mean: ($("monthly-chart").querySelector('.mb-mean-label[data-series="s"]') || {}).textContent || null,
      scroll: $("monthly-chart").scrollWidth - $("monthly-chart").clientWidth },
    overflow: document.documentElement.scrollWidth - innerWidth };
  $("more-stats").open = false;
  // Riquadro del bot: andamento, poi i mesi.
  const box = $("boteq-box");
  if (!box.open) { box.open = true; await wait(50); }
  delete $("boteq-months-body").dataset.loaded;
  loadBotEquity();
  await until(() => !botMonthsPending && !boteqPending && ($("boteq-months-body").dataset.loaded === "1" || /Mesi non disponibili/.test($("boteq-months-note").textContent)));
  await until(() => !botMonthsPending, 5000);
  const bot = () => ({ loaded: $("boteq-months-body").dataset.loaded === "1", note: $("boteq-months-note").textContent,
    body: $("boteq-months-body").textContent, sim: !!document.querySelector("#boteq-months-body .badge.danger"),
    rows: [...document.querySelectorAll("#boteq-months-table tbody tr")].map(r => [...r.querySelectorAll("th, td")].map(c => c.textContent)),
    bars: document.querySelectorAll("#boteq-months-chart .mb-bar").length,
    partial: document.querySelectorAll('#boteq-months-chart .mb-bar[data-partial="1"]').length,
    simulated: document.querySelectorAll('#boteq-months-chart .mb-bar[data-simulated="1"]').length,
    mean: ($("boteq-months-chart") && $("boteq-months-chart").querySelector('.mb-mean-label[data-series="s"]') || {}).textContent || null,
    overflow: document.documentElement.scrollWidth - innerWidth });
  out.bot = bot();
  return out;
})()
EOF
)"
R11_MOCKED="$(cat <<'EOF'
(async () => {
  const $ = (id) => document.getElementById(id), wait = (ms) => new Promise(r => setTimeout(r, ms));
  await loadBotMonths();
  await wait(100);
  return { note: $("boteq-months-note").textContent, sim: !!document.querySelector("#boteq-months-body .badge.danger"),
    rows: [...document.querySelectorAll("#boteq-months-table tbody tr")].map(r => [...r.querySelectorAll("th, td")].map(c => c.textContent)),
    bars: document.querySelectorAll("#boteq-months-chart .mb-bar").length,
    partial: [...document.querySelectorAll('#boteq-months-chart .mb-bar[data-partial="1"]')].map(e => e.dataset.month),
    simulated: [...document.querySelectorAll('#boteq-months-chart .mb-bar[data-simulated="1"]')].map(e => e.dataset.month),
    mean: ($("boteq-months-chart").querySelector('.mb-mean-label[data-series="s"]') || {}).textContent || null,
    scroll: $("boteq-months-chart").scrollWidth - $("boteq-months-chart").clientWidth,
    overflow: document.documentElement.scrollWidth - innerWidth };
})()
EOF
)"
# Numeri come li scrive la pagina (num() e signed() con i decimali fissi, all'italiana), per i controlli in Python.
R11_FORMAT='
def it(v, d=2, sign=False):
    if v is None:
        return "—"
    r = float(f"{v:.{d}f}")
    s = f"{abs(r):,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return ("+" if sign and r > 0 else "-" if r < 0 else "") + s
'
check_round11() {   # check_round11 <etichetta>
  local label="$1" got q mocked case_body
  if [[ "$REMOTE" == 0 ]]; then   # un ciclo del bot sul server locale (registro paper, dati mock): il primo mese del bot
    curl -fs --max-time 60 -o /dev/null -X POST -H "X-API-Key: $API_KEY" "$API_URL/api/bot/run-once" || fail "$label run-once non riuscito"
  fi
  got="$(AGENT_BROWSER_DEFAULT_TIMEOUT=240000 js "$R11_LOOK")" || fail "$label giro 11: prova non eseguita"
  q="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["q"])' "$got")"
  curl -fs --max-time 120 "$API_URL/api/backtest?$q" -o "$OUT_DIR/backtest-r11.json" || fail "$label /api/backtest?$q non risponde"
  months_code="$(curl -s --max-time 60 -o "$OUT_DIR/bot-months.json" -w '%{http_code}' "$API_URL/api/bot/equity/monthly")"
  python3 - "$got" "$OUT_DIR/backtest-r11.json" "$OUT_DIR/bot-months.json" "$months_code" "$REMOTE" <<PYEOF || fail "$label giro 11: $got"
import json, sys
$R11_FORMAT
g, body, code, remote = json.loads(sys.argv[1]), json.load(open(sys.argv[2])), sys.argv[4], sys.argv[5] == "1"
rel, risk, summ, rows = body["relative_metrics"], body["risk_profile"], body["monthly_summary"], body["monthly_returns"]
assert not g["relHidden"] and not g["riskHidden"], g
assert g["tiles"] == {"beta": it(rel["beta"], 4), "alpha_annual_pct": it(rel["alpha_annual_pct"], 2, True),
                      "correlation": it(rel["correlation"], 4), "tracking_error_pct": it(rel["tracking_error_pct"], 2),
                      "information_ratio": it(rel["information_ratio"], 3, True)}, (g["tiles"], rel)
word = lambda p: p["level"] or "non classificato"
assert g["btRisk"] == "Profilo di rischio: %s · Buy & Hold: %s · recupero del drawdown peggiore: %s" % (
    word(risk["strategy"]), word(risk["benchmark"]), risk["strategy"]["recovery"] or "non classificato"), (g["btRisk"], risk)
assert all(cls == "risk-word risk-" + w for cls, w in g["riskWords"]), g["riskWords"]
assert g["riskRows"]["level"] == [risk["strategy"]["level_text"], risk["benchmark"]["level_text"]], g["riskRows"]
assert g["riskRows"]["recovery_factor"] == [it(risk["strategy"]["recovery_factor"], 3), it(risk["benchmark"]["recovery_factor"], 3)]
assert g["rules"] == risk["rules"] and g["rules"].startswith("Soglie nostre"), g["rules"]
c = g["chart"]
assert not c["hidden"] and c["months"] == [r["month"] for r in rows], c
assert c["bars"] == sum((r["return_pct"] is not None) + (r["benchmark_pct"] is not None) for r in rows) == 2 * len(rows), (c["bars"], len(rows))
assert c["partial"] == summ["partial_months"], (c["partial"], summ["partial_months"])
assert c["mean"] == ("media mesi interi " + it(summ["mean_full_pct"], 2, True) + "%" if summ["mean_full_pct"] is not None else None), (c["mean"], summ)
assert g["overflow"] <= 0, "la pagina scorre di lato: %s" % g["overflow"]
b = g["bot"]
if code == "404":
    assert remote and b["note"].startswith("Mesi non disponibili: il server non ha ancora /api/bot/equity/monthly."), b
else:
    api = json.load(open(sys.argv[3]))
    assert code == "200" and b["loaded"], (code, b)
    assert b["note"].startswith(api["rule"]) and ("Conto di riserva (Render)" in b["note"]) == bool(api["reserve"]), b["note"]
    def tags(m):
        t = ["parziale: dopo una pausa" if m["gap_before"] else "parziale" if m["partial"] else "",
             ("dati simulati (%s %s)" % (it(m["mock_cycles"], 0), "ciclo" if m["mock_cycles"] == 1 else "cicli")) if m["simulated"] else ""]
        return " · ".join(x for x in t if x) or "intero"
    want = [[m["month"], it(m["return_pct"], 2, True), it(m["buy_hold_pct"], 2, True), it(m["cycles"], 0), tags(m)] for m in api["months"]]
    assert b["rows"] == want, (b["rows"], want)
    assert b["sim"] == (api["summary"]["simulated_months"] > 0) and b["partial"] == sum((m["return_pct"] is not None) + (m["buy_hold_pct"] is not None)
                                                                         for m in api["months"] if m["partial"]), b
    if not remote:   # dopo «Esegui un ciclo» su dati mock: almeno un mese, l'ultimo parziale e simulato
        assert api["months"] and api["months"][-1]["partial"] and api["months"][-1]["simulated"] and b["sim"], api
    if not api["months"]:
        assert b["body"].startswith("Nessun ciclo registrato"), b["body"]
assert b["overflow"] <= 0, "la pagina scorre di lato col riquadro del bot aperto: %s" % b["overflow"]
PYEOF
  # Un caso della fixture condivisa al posto della risposta del server: mesi dopo una pausa e simulati, in parole e nel grafico.
  case_body="$(python3 - <<'PYEOF'
import json
from core.bot_months import BOT_MONTHS_RULE
cases = json.load(open("tests/fixtures/bot_months.json"))
c = next(c for c in cases if any(m["gap_before"] for m in c["expected"]["months"]) and any(m["simulated"] for m in c["expected"]["months"]))
print(json.dumps({"symbol": "SPY", "initial_capital": 10000.0, "source": "state_db", "reserve": False, "rule": BOT_MONTHS_RULE,
                  **c["expected"], "notes": []}))
PYEOF
)" || fail "$label giro 11: fixture tests/fixtures/bot_months.json senza un caso con pausa e dati simulati"
  if [[ "$CROSS_ORIGIN" == 1 ]]; then
    ab network route "**/api/bot/equity/monthly*" --body "$case_body" --allow-origin "$PAGE_ORIGIN" >/dev/null
  else
    ab network route "**/api/bot/equity/monthly*" --body "$case_body" >/dev/null
  fi
  mocked="$(js "$R11_MOCKED")" || { ab network unroute >/dev/null; fail "$label giro 11: mesi della fixture non mostrati"; }
  ab network unroute >/dev/null
  python3 - "$mocked" "$case_body" <<PYEOF || fail "$label giro 11: mesi della fixture: $mocked"
import json, sys
$R11_FORMAT
g, api = json.loads(sys.argv[1]), json.loads(sys.argv[2])
ms, s = api["months"], api["summary"]
assert [r[0] for r in g["rows"]] == [m["month"] for m in ms], g["rows"]
assert g["bars"] == sum((m["return_pct"] is not None) + (m["buy_hold_pct"] is not None) for m in ms), g["bars"]
assert sorted(set(g["simulated"])) == [m["month"] for m in ms if m["simulated"]] and g["sim"], g
assert sorted(set(g["partial"])) == [m["month"] for m in ms if m["partial"]], g
assert any("dopo una pausa" in r[4] for r in g["rows"]) and any("dati simulati" in r[4] for r in g["rows"]), g["rows"]
assert g["mean"] == ("media mesi interi " + it(s["mean_full_pct"], 2, True) + "%" if s["mean_full_pct"] is not None else None), (g["mean"], s)
assert g["overflow"] <= 0, "la pagina scorre di lato: %s" % g["overflow"]
PYEOF
  js 'loadBotMonths().then(() => true)' >/dev/null   # di nuovo i mesi veri del server
  ok "$label giro 11: $(python3 -c 'import json,sys; g=json.loads(sys.argv[1]); print("beta %s, IR %s · «%s» · grafico dei mesi %d barre (parziali %s, %s) · mesi del bot %d" % (g["tiles"]["beta"], g["tiles"]["information_ratio"], g["btRisk"], g["chart"]["bars"], ", ".join(g["chart"]["partial"]), g["chart"]["mean"], len(g["bot"]["rows"])))' "$got"); fixture con pausa e dati simulati mostrata in parole e nel grafico"
}

for vp in "1280 800" "390 844"; do
  read -r W H <<<"$vp"
  ab set viewport "$W" "$H" >/dev/null
  ab errors --clear >/dev/null 2>&1 || true
  ab console --clear >/dev/null 2>&1 || true
  ab open "$PAGE_URL/" >/dev/null
  ab wait --text "Rendimento" >/dev/null || fail "[$W×$H] il backtest non mostra le metriche"
  # CDN non raggiungibile: le copie locali, con lo stesso integrity, e il backtest ridisegnato.
  [[ -n "$CHARTJS_URL$LWC_URL" ]] && { load_local_libs >/dev/null || fail "[$W×$H] copie locali delle librerie non caricate"; }
  sri="$(js '[...document.querySelectorAll("script[src]")].filter(s => /^https?:/.test(s.getAttribute("src")))
    .map(s => [s.getAttribute("src"), /^sha384-/.test(s.integrity), s.crossOrigin])')"
  python3 -c 'import json,sys; t=json.loads(sys.argv[1]); assert sum("cdn.jsdelivr.net/npm/" in u for u, _, _ in t) == 2 and all(i and c == "anonymous" for _, i, c in t), t' "$sri" \
    || fail "[$W×$H] script del CDN senza integrity o crossorigin: $sri"

  metrics="$(js 'document.querySelectorAll("#metrics .metric").length')"
  # La tabella dei costi può stare nel riquadro chiuso (a 390 px): si aspetta che esista, non che si veda.
  ab wait --fn '!!document.querySelector("#costs table")' >/dev/null || fail "[$W×$H] la tabella dei costi non compare: $(ab get text '#costs' 2>/dev/null)"
  api="$(js '(window.QTS_API || "").replace(/\/$/, "")')"
  if [[ "$CROSS_ORIGIN" == 1 || "$api" != '""' ]]; then
    [[ "$api" == "\"$API_URL\"" ]] || fail "[$W×$H] config.js: window.QTS_API = $api, atteso \"$API_URL\""
  fi
  [[ "$metrics" -ge 9 ]] || fail "[$W×$H] metriche mostrate: $metrics (attese 9)"

  chart="$(js '(() => { const c = window.Chart && Chart.getChart("chart");
    return { lib: !!window.Chart, points: c ? c.data.datasets[0].data.length : 0,
             filled: c ? c.data.datasets[0].data.filter(v => Number.isFinite(v)).length : 0 }; })()')"
  read -r lib points filled < <(python3 -c 'import json,sys; c=json.loads(sys.argv[1]); print(int(c["lib"]), c["points"], c["filled"])' "$chart")
  if [[ "$lib" == 0 ]]; then
    [[ "${ALLOW_NO_CHARTJS:-0}" == 1 ]] || fail "[$W×$H] Chart.js non caricato dal CDN: il grafico resta vuoto (ALLOW_NO_CHARTJS=1 per ignorare)"
    echo "! [$W×$H] Chart.js non disponibile (rete chiusa): grafico non verificato"
  else
    [[ "$points" -gt 0 && "$filled" == "$points" ]] || fail "[$W×$H] grafico vuoto o con valori non numerici ($filled/$points)"
    ok "[$W×$H] grafico con $points punti"
  fi
  if [[ "$(js '!!window.LightweightCharts')" == false ]]; then
    [[ "${ALLOW_NO_LWC:-0}" == 1 ]] || fail "[$W×$H] Lightweight Charts non caricato dal CDN: niente grafico dei prezzi (ALLOW_NO_LWC=1 per ignorare, o LWC_FILE=…)"
    echo "! [$W×$H] Lightweight Charts non disponibile (rete chiusa): grafico dei prezzi non verificato"
  fi

  # La scheda del backtest contro la risposta dell'API agli stessi parametri della pagina. È
  # una seconda chiamata, fatta con curl dopo quella della pagina: con BASE_URL su una
  # dashboard con dati vivi una barra nuova arrivata tra le due dà un errore a torto (riprova).
  query="$(js 'formQuery().toString()' | python3 -c 'import json,sys; print(json.load(sys.stdin))')"
  # All'apertura il backtest è SPY, candele giornaliere, 2 anni, con intervallo e periodo espliciti.
  [[ "$query" == "symbol=SPY&interval=1d&period=2y&short_window=20&long_window=50&initial_capital=10000&fee_bps=5&slippage_bps=0&execution=next_open&position_size_pct=100" ]] \
    || fail "[$W×$H] richiesta del backtest all'apertura: $query"
  curl -fs --max-time 60 "$API_URL/api/backtest?$query" -o "$OUT_DIR/backtest.json" || fail "[$W×$H] $API_URL/api/backtest?$query non risponde"
  card="$(js "$BT_LOOK")"
  check_backtest_card "[$W×$H]" "$card" "$OUT_DIR/backtest.json"
  python3 -c 'import json,sys; assert not json.loads(sys.argv[1])["advancedOpen"]' "$card" \
    || fail "[$W×$H] «Opzioni avanzate» deve essere chiusa all'apertura della pagina"
  if [[ "$(js '!!window.LightweightCharts')" == true ]]; then
    # Clic vero sulla prima riga della tabella (il trade più recente): il grafico dei prezzi va su quel tratto.
    ab scrollintoview "#trades tbody tr[data-trip]" >/dev/null
    ab click "#trades tbody tr[data-trip]" >/dev/null
    sleep 0.5
    trip="$(js '(() => { const r = priceChart.chart.timeScale().getVisibleRange(), i = Number(document.querySelector("#trades tbody tr[data-trip]").dataset.trip);
      return { range: r, want: tripWindow(lastTrips[i], priceChart.times), trip: lastTrips[i] }; })()')"
    python3 -c 'import json,sys; u=json.loads(sys.argv[1]); assert u["want"] and u["range"] == u["want"], u' "$trip" \
      || fail "[$W×$H] clic sulla riga del trade: il grafico dei prezzi non mostra quel tratto: $trip"
    ab screenshot "$OUT_DIR/prezzi-${W}x${H}.png" >/dev/null
    ok "[$W×$H] grafico dei prezzi: $(python3 -c 'import json,sys; p=json.loads(sys.argv[1])["price"]; print("%d candele, %d segni (uno per ordine), drawdown fino a %.2f%%, logo TradingView;" % (p["candles"], p["markers"], p["ddMin"]))' "$card") clic sulla riga → tratto del trade ($OUT_DIR/prezzi-${W}x${H}.png)"
  fi
  ok "[$W×$H] backtest: $(python3 -c 'import json,sys; g=json.loads(sys.argv[1]); print(g["period"], g["execution"], g["summary"], "«campione piccolo»." if g["sample"] else "", "Tabella dei trade: %d px oltre il suo riquadro; la pagina non scorre di lato." % g["tradesOverflow"])' "$card")"

  check_history "[$W×$H]" "$W" "$([[ "$W" -lt 600 ]] && echo 1 || echo 0)"
  # Errori in console prima dei dati ripetibili: dopo, l'impronta inventata lascia di proposito un 404 in console.
  console_err="$(ab --json console | python3 -c '
import json, sys
msgs = json.load(sys.stdin)["data"]["messages"]
print(len([m for m in msgs if m.get("type") == "error" and "401" not in m.get("text", "")]))')"
  [[ "$console_err" == 0 ]] || { ab console; fail "[$W×$H] errori in console: $console_err"; }
  check_same_data "[$W×$H]"
  ab console --clear >/dev/null 2>&1 || true
  # Il 404 di un'impronta inventata è quello dell'API, parola per parola.
  zeros="$(printf '0%.0s' $(seq 1 64))"
  gone_code="$(curl -s --max-time 60 -o "$OUT_DIR/dataset-gone.json" -w '%{http_code}' "$API_URL/api/backtest?$query&dataset=$zeros")"
  python3 - "$SAME_DATA_GOT" "$OUT_DIR/dataset-gone.json" "$gone_code" <<'PYEOF' || fail "[$W×$H] 404 dell'impronta inventata diverso dall'API ($gone_code)"
import json, sys
g, api, code = json.loads(sys.argv[1]), json.load(open(sys.argv[2])), sys.argv[3]
assert code == "404" and g["gone"]["text"] == "Errore: " + api["detail"], (code, g["gone"]["text"], api)
PYEOF
  check_round9 "[$W×$H]"
  check_round10 "[$W×$H]"
  check_round11 "[$W×$H]"

  # Prima l'essenziale (Piano 57): costi e log aperti su schermi larghi, chiusi sotto i 600 px; a 390 px
  # dall'inizio della scheda del backtest alla fine del grafico si scorre al massimo due schermate.
  # «Altre statistiche» (aperta da BT_LOOK) si chiude per la misura, come all'apertura della pagina.
  folds="$(js '(() => { const r = (id) => document.getElementById(id).getBoundingClientRect();
    const stats = document.getElementById("more-stats"), was = stats.open; stats.open = false;
    try { return { costs: document.getElementById("costs-box").open, logs: document.getElementById("logs-box").open,
             toChart: Math.round(r("chart").bottom - document.getElementById("metrics").closest("section").getBoundingClientRect().top), screen: innerHeight }; } finally { stats.open = was; } })()')"
  python3 - "$folds" "$W" <<'PYEOF' || fail "[$W×$H] riquadri di costi e log o posizione del grafico: $folds"
import json, sys
u, wide = json.loads(sys.argv[1]), int(sys.argv[2]) >= 600
assert u["costs"] == wide and u["logs"] == wide, u
if not wide:
    assert u["toChart"] <= 2 * u["screen"], "dall'inizio della scheda alla fine del grafico più di due schermate: %s" % u
print("costi e log %s; fine del grafico a %d px dall'inizio della scheda (schermata %d px)"
      % ("aperti" if wide else "chiusi", u["toChart"], u["screen"]))
PYEOF
  errors="$(ab --json errors | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["data"]["errors"]))')"
  [[ "$errors" == 0 ]] || { ab errors; fail "[$W×$H] errori JavaScript nella pagina: $errors"; }
  console_err="$(ab --json console | python3 -c '
import json, sys
msgs = json.load(sys.stdin)["data"]["messages"]
bad = [m for m in msgs if m.get("type") == "error" and "401" not in m.get("text", "")]
print(len(bad))')"
  [[ "$console_err" == 0 ]] || { ab console; fail "[$W×$H] errori in console: $console_err"; }
  ab screenshot "$OUT_DIR/dashboard-${W}x${H}.png" >/dev/null
  ab screenshot --full "$OUT_DIR/dashboard-${W}x${H}-full.png" >/dev/null   # pagina intera, con «Altre statistiche» aperta
  ok "[$W×$H] pagina senza errori, screenshot in $OUT_DIR/dashboard-${W}x${H}.png (pagina intera: …-full.png)"
done

# ------------------------------------------- Subresource Integrity (Piano 66)
# Una copia alterata di Lightweight Charts con l'integrity della pagina: il browser non la esegue.
if [[ -n "$LWC_URL" ]]; then
  rejected="$(js "new Promise(res => { const tag = document.querySelector('script[src*=\"/npm/lightweight-charts@\"]');
    const s = document.createElement('script'); s.integrity = tag.integrity; s.crossOrigin = 'anonymous';
    s.src = '${LWC_URL%/lwc.js}/lwc-alterato.js'; s.onload = () => res('eseguita'); s.onerror = () => res('rifiutata');
    document.head.appendChild(s); })")"
  [[ "$rejected" == '"rifiutata"' ]] || fail "SRI: la copia alterata di Lightweight Charts è stata $rejected"
  ab console --clear >/dev/null 2>&1 || true   # il rifiuto lascia un errore in console: voluto
  ok "SRI attivo: la copia alterata di Lightweight Charts (un commento in più) è rifiutata dal browser, quella del pacchetto npm no"
fi
# Chart.js alterato: rifiutato, e la pagina dice che il grafico dell'equity non c'è; poi la copia buona lo ridisegna.
if [[ -n "$CHARTJS_URL" ]]; then
  refused="$(js "(async () => { const real = window.Chart; window.Chart = undefined;
    const tag = document.querySelector('script[src*=\"/npm/chart.js@\"]');
    const loaded = await new Promise(res => { const s = document.createElement('script'); s.integrity = tag.integrity;
      s.crossOrigin = 'anonymous'; s.src = '${CHARTJS_URL%/chart.umd.js}/chart-alterato.js';
      s.onload = () => res('eseguita'); s.onerror = () => res('rifiutata'); document.head.appendChild(s); });
    await backtest();
    const note = document.getElementById('chart-note'), seen = { loaded, note: note.hidden ? '' : note.textContent };
    window.Chart = real; await backtest();
    return { ...seen, after: document.getElementById('chart-note').hidden, chart: !!Chart.getChart('chart') }; })()")"
  python3 -c 'import json,sys; u=json.loads(sys.argv[1]); assert u["loaded"] == "rifiutata" and u["note"].startswith("Grafico dell\u0027equity non disponibile: la libreria Chart.js non si è caricata") and u["after"] and u["chart"], u' "$refused" \
    || fail "SRI di Chart.js: $refused"
  ab console --clear >/dev/null 2>&1 || true
  ok "SRI attivo anche per Chart.js: copia alterata rifiutata, la pagina dice «$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["note"])' "$refused")»"
fi

# ------------------------------------------- Motore a eventi (giro 4)
# «Opzioni avanzate»: motore a eventi con quantità fissa 3; la scheda deve dire esattamente ciò che dà
# /api/backtest con gli stessi parametri, e la tabella dei costi resta quella del motore vettorizzato.
ab set viewport 1280 800 >/dev/null
js '(() => { document.getElementById("bt-advanced").open = true; return true; })()' >/dev/null
ab select "#bt-engine" "events" >/dev/null
ab fill "#bt-qty" "3" >/dev/null
ab fill "#bt-stop" "1" >/dev/null      # stop col motore a eventi (integrazione del giro 4): motivi d'uscita in pagina
ab fill "#bt-target" "5" >/dev/null
ab click "#bt-run" >/dev/null
ab wait --fn '!document.getElementById("bt-engine-used").hidden && !!document.querySelector("#costs table")' >/dev/null \
  || fail "motore a eventi: la scheda non arriva: $(ab get text '#bt-params' 2>/dev/null)"
query="$(js 'readForm().bq.toString()' | python3 -c 'import json,sys; print(json.load(sys.stdin))')"
# Giro 9 (I19): col motore a eventi la pagina manda sempre il dimensionamento (fixed con la quantità fissa).
[[ "$query" == *"engine=events&trade_quantity=3&sizer=fixed" ]] || fail "motore a eventi: richiesta $query"
costs_q="$(js 'readForm().q.toString()' | python3 -c 'import json,sys; print(json.load(sys.stdin))')"
[[ "$costs_q" != *engine* ]] || fail "i costi non devono ricevere il motore: $costs_q"
curl -fs --max-time 60 "$API_URL/api/backtest?$query" -o "$OUT_DIR/backtest-events.json" || fail "$API_URL/api/backtest?$query non risponde"
js 'document.getElementById("more-stats").open = false' >/dev/null   # BT_LOOK la riapre: il controllo la vuole chiusa all'inizio
card="$(js "$BT_LOOK")"
check_backtest_card "[eventi]" "$card" "$OUT_DIR/backtest-events.json"
events="$(js '({ note: document.getElementById("bt-engine-used").textContent,
  engine: document.querySelector("#bt-assumptions-body [data-field=engine]").textContent,
  sizing: document.querySelector("#bt-assumptions-body [data-field=sizing]").textContent })')"
python3 - "$events" "$OUT_DIR/backtest-events.json" <<'EOF' || fail "motore a eventi: note diverse dalla risposta: $events"
import json, sys
u, body = json.loads(sys.argv[1]), json.load(open(sys.argv[2]))
assert body["assumptions"]["engine"] == "events" and body["metrics"]["trade_quantity"] == 3.0, body["assumptions"]
assert {t["quantity"] for t in body["trades"]} == {3.0} and all("order_id" not in t for t in body["trades"])
assert u["note"].startswith("Motore a eventi: ordini veri del PaperBroker, quantità fissa 3 a ogni acquisto; ordini rifiutati %d, saltati %d."
                            % (body["rejected_total"], body["skipped_total"])), u["note"]
m = body["metrics"]
assert (m["params"]["stop_loss_pct"], m["params"]["take_profit_pct"]) == (1, 5) and sum(m["exit_reasons"].values()) > 0, m.get("exit_reasons")
assert u["engine"].startswith("backtest a eventi") and u["sizing"] == "quantità fissa 3 a ogni acquisto (TRADE_QUANTITY)", u
EOF
ab screenshot "$OUT_DIR/eventi-1280x800.png" >/dev/null
ok "motore a eventi con stop 1% e target 5%: scheda uguale a /api/backtest?…&engine=events&trade_quantity=3, motivi d'uscita $(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["metrics"]["exit_reasons"])' "$OUT_DIR/backtest-events.json") ($(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["note"])' "$events")); costi senza motore"
# Si torna al motore predefinito per le prove dopo.
ab select "#bt-engine" "vectorized" >/dev/null
ab fill "#bt-qty" "0" >/dev/null
ab fill "#bt-stop" "" >/dev/null
ab fill "#bt-target" "" >/dev/null
js '(() => { document.getElementById("bt-advanced").open = false; return backtest().then(() => true); })()' >/dev/null

# ------------------------------------------- Studi via i calcoli in background (Piano 16, 17 e 34; giro 7, voce 22, I16)
# Uno studio pesante chiesto direttamente all'API (GET) tiene occupato il posto degli studi; intanto si aprono i tre riquadri e
# si lancia un nuovo backtest. Con i lavori accesi (/api/jobs/stats) la pagina manda un lavoro per studio (POST /api/jobs),
# uno alla volta: il primo aspetta il posto («In attesa che finisca un altro studio…», fase waiting) e intanto le GET pesanti
# ricevono 503 (equità con chi aspetta). Si contano le POST e l'esito di ogni lavoro. Senza lavori (server di prima o
# JOBS_ENABLED=false) la pagina usa le GET e nessuna POST parte. Alla fine ogni riquadro ha la sua tabella, uguale all'API GET
# agli stessi parametri.
js '(() => { window.__jobs = { posts: 0, accepted: 0, final: [], phases: [] }; const real = window.fetch;
  window.fetch = async (u, o) => { const r = await real(u, o), url = String(u);
    if (/\/api\/jobs\?/.test(url) && o && o.method === "POST") { window.__jobs.posts++; if (r.status === 202) window.__jobs.accepted++; }
    else if (/\/api\/jobs\/[A-Za-z0-9_-]+$/.test(url) && r.ok) r.clone().json().then(b => { window.__jobs.phases.push(b.phase);
      if (["done", "failed", "cancelled"].includes(b.status)) window.__jobs.final.push(b.status); }).catch(() => {});
    return r; };
  return true; })()' >/dev/null
HEAVY="$API_URL/api/backtest/monte-carlo?symbol=BTC-USD&interval=5m&period=60d&n=2000&method=bootstrap&short_window=2&long_window=3"
BUSY_STOP="$OUT_DIR/busy.stop"
rm -f "$BUSY_STOP"
busy_loop() { local end=$((SECONDS + 30)); while (( SECONDS < end )) && [[ ! -e "$BUSY_STOP" ]]; do curl -s -o /dev/null --max-time 60 "$HEAVY"; sleep 0.2; done; }
busy_loop & HEAVY_PID=$!
sleep 0.1; busy_loop & HEAVY_PID2=$!
sleep 0.4
js '(() => { for (const id of ["study-holdout", "study-mc", "study-signal"]) document.getElementById(id).open = true; backtest(); return true; })()' >/dev/null
busy_end=$((SECONDS + 30))
while (( SECONDS < busy_end )); do
  [[ "$(js '(window.__jobs.phases.includes("waiting") || (window.__jobs.posts === 0 && document.getElementById("study-holdout-body").querySelector("table"))) ? 1 : 0')" == 1 ]] && break
  sleep 0.25
done
touch "$BUSY_STOP"
AGENT_BROWSER_DEFAULT_TIMEOUT=240000 ab wait --fn '["study-holdout","study-mc","study-signal"].every(id => { const b = document.getElementById(id + "-body"); return document.getElementById(id).getAttribute("aria-busy") !== "true" && (!!b.querySelector("table") || /Errore/.test(b.textContent)); })' >/dev/null || fail "studi: i riquadri non finiscono: $(js "$STUDY_LOOK")"
wait "$HEAVY_PID" "$HEAVY_PID2" 2>/dev/null || true
study="$(js "$STUDY_LOOK")"
sq="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["q"])' "$study")"
# Stesse opzioni della pagina: metodo «shuffle» e orizzonti 1,5,20 (i predefiniti del modulo).
curl -fs --max-time 120 "$API_URL/api/backtest/holdout?$sq" -o "$OUT_DIR/study-holdout.json" || fail "holdout dall'API non risponde"
curl -fs --max-time 120 "$API_URL/api/backtest/monte-carlo?$sq&method=shuffle" -o "$OUT_DIR/study-monte-carlo.json" || fail "Monte Carlo dall'API non risponde"
curl -fs --max-time 120 "$API_URL/api/backtest/signal-study?$sq&horizons=1,5,20" -o "$OUT_DIR/study-signal-study.json" || fail "studio del segnale dall'API non risponde"
summary="$(python3 - "$study" "$OUT_DIR/study-holdout.json" "$OUT_DIR/study-monte-carlo.json" "$OUT_DIR/study-signal-study.json" <<'PYEOF'
import json, sys
u, ho, mc, sig = (json.loads(sys.argv[1]), *(json.load(open(f)) for f in sys.argv[2:5]))
for name in ("ho", "mc", "sig"):
    assert u[name]["table"] and not u[name]["busy"] and "Errore" not in u[name]["text"], (name, u[name])
assert ("scelto SMA %d/%d" % (ho["chosen"]["short_window"], ho["chosen"]["long_window"])) in u["ho"]["text"], (u["ho"]["text"][:300], ho["chosen"])
assert ("Candidati: %d;" % ho["candidates_count"]) in u["ho"]["text"]
assert ("%s scenari" % format(mc["simulations"], ",").replace(",", ".")) in u["mc"]["text"] and ("su %d trade chiusi" % mc["trades"]) in u["mc"]["text"]
total = sig.get("events_total", len(sig["events"]))
assert ("%d passaggi del segnale da 0 a 1" % total) in u["sig"]["text"] and u["sig"]["rows"] == len(sig["horizons"]), (u["sig"], total)
print("holdout: scelto SMA %d/%d su %d candidati; Monte Carlo: %d scenari su %d trade; segnale: %d passaggi, %d orizzonti" % (
    ho["chosen"]["short_window"], ho["chosen"]["long_window"], ho["candidates_count"], mc["simulations"], mc["trades"], total, len(sig["horizons"])))
PYEOF
)" || fail "studi diversi dall'API: $study"
jobs_seen="$(python3 - "$study" "$jobs_on" <<'PYEOF'
import json, sys
j, on = json.loads(sys.argv[1])["jobs"], sys.argv[2] == "1"
if on:
    assert j["posts"] >= 3 and j["accepted"] == j["posts"], "una POST /api/jobs accettata (202) per studio: %s" % j
    assert j["final"].count("done") >= 3 and "failed" not in j["final"], "ogni lavoro finito bene: %s" % j
    print("%d lavori (POST /api/jobs), tutti finiti; attesa del posto %s" % (j["posts"], "vista" if "waiting" in j["phases"] else "non vista (studio GET già finito)"))
else:
    assert j["posts"] == 0, "lavori spenti: la pagina doveva usare le GET: %s" % j
    print("lavori spenti sul server: studi con le GET")
PYEOF
)" || fail "studi: lavori in background inattesi: $study"
ab scrollintoview "#study-holdout" >/dev/null
ab screenshot --full "$OUT_DIR/studi-1280x800-full.png" >/dev/null
ok "studi: $jobs_seen; $summary"
js '(() => { for (const id of ["study-holdout", "study-mc", "study-signal"]) document.getElementById(id).open = false; return true; })()' >/dev/null

# ------------------------------------------- «Annulla» di un calcolo lungo, bot che continua (giro 7, voce 22, I16)
# Griglia lenta (quota 50%: ogni cella è un backtest; 40 celle) su BTC-USD 5m 60 giorni come lavoro in background; se finisce
# prima di poterlo annullare, holdout con la ricerca genetica. Mentre calcola, a 390 e a 1280 px: la pagina non scorre di lato,
# «Annulla» si vede (a tutta larghezza sul telefono), /api/status risponde in meno di 2 s e, sul server locale con la chiave,
# «Esegui un ciclo» (POST /api/bot/run-once) dà 200: il bot continua. Poi il clic vero su «Annulla»: «Calcolo annullato.» e
# /api/jobs/stats senza calcoli in corso entro 5 s (il processo figlio è fermato davvero).
if [[ "$jobs_on" == 1 ]]; then
  js '(async () => { const set = (id, v) => { document.getElementById(id).value = v; };
    set("bt-symbol", "BTC-USD"); set("bt-interval", "5m"); syncPeriods(); set("bt-period", "60d"); set("bt-size", "50");
    await backtest(true); return true; })()' >/dev/null || fail "annulla: backtest BTC-USD 5m non eseguito"
  for vp in "390 844" "1280 800"; do
    read -r W H <<<"$vp"
    ab set viewport "$W" "$H" >/dev/null
    cancelled=""
    for study in grid holdout; do
      box="study-$study"
      js "(() => { if ('$study' === 'grid') { document.getElementById('grid-short').value = '2,3,4,5,6,7,8,9';
          document.getElementById('grid-long').value = '10,20,30,40,50'; }
        else { document.getElementById('ho-method').value = 'genetic'; syncHoldoutSeed(); }
        const b = document.getElementById('$box'); b.open = false; b.open = true; queueStudy('$study'); return true; })()" >/dev/null
      AGENT_BROWSER_DEFAULT_TIMEOUT=60000 ab wait --fn "!!document.querySelector('#$box-body .job-cancel') || !!document.querySelector('#$box-body table') || /Errore/.test(document.getElementById('$box-body').textContent)" >/dev/null \
        || fail "[$W×$H] annulla: il lavoro dello studio $study non parte"
      during="$(js "(() => { const c = document.querySelector('#$box-body .job-cancel'); if (!c) return null; c.scrollIntoView({ block: 'center' });
        const r = c.getBoundingClientRect(), body = document.getElementById('$box-body').getBoundingClientRect();
        return { width: Math.round(r.width), body: Math.round(body.width), visible: r.width > 0 && r.height > 0,
                 text: document.getElementById('$box-body').textContent, scrollWidth: document.documentElement.scrollWidth, innerWidth }; })()")"
      [[ "$during" == null ]] && { echo "! [$W×$H] lo studio $study è finito prima di poterlo annullare: provo il successivo"; continue; }
      status_time="$(curl -s -o /dev/null --max-time 10 -w '%{time_total}' "$API_URL/api/status")"
      run_once=""
      if [[ -n "$API_KEY" && ( "$REMOTE" == 0 || "${ALLOW_CONTROL:-0}" == 1 ) ]]; then
        run_once="$(curl -s -o /dev/null --max-time 30 -w '%{http_code}' -X POST -H "X-API-Key: $API_KEY" "$API_URL/api/bot/run-once")"
      fi
      ab screenshot "$OUT_DIR/annulla-${W}x${H}.png" >/dev/null
      ab click "#$box-body .job-cancel" >/dev/null
      AGENT_BROWSER_DEFAULT_TIMEOUT=30000 ab wait --fn "document.getElementById('$box-body').textContent.includes('Calcolo annullato.') || !!document.querySelector('#$box-body table')" >/dev/null \
        || fail "[$W×$H] annulla: lo studio $study non finisce: $(js "document.getElementById('$box-body').textContent")"
      after="$(js "document.getElementById('$box-body').textContent")"
      if [[ "$after" != *"Calcolo annullato."* ]]; then echo "! [$W×$H] lo studio $study è finito prima dell'annullamento: provo il successivo"; continue; fi
      idle=0
      for _ in $(seq 1 20); do
        [[ "$(curl -fs --max-time 5 "$API_URL/api/jobs/stats" | python3 -c 'import json,sys; print(int(json.load(sys.stdin)["running"] is False))')" == 1 ]] && { idle=1; break; }
        sleep 0.25
      done
      [[ "$idle" == 1 ]] || fail "[$W×$H] annulla: /api/jobs/stats dice ancora un calcolo in corso dopo 5 s"
      python3 - "$during" "$status_time" "$run_once" "$W" <<'PYEOF' || fail "[$W×$H] annulla: $during, /api/status ${status_time}s, run-once $run_once"
import json, sys
d, t, run_once, w = json.loads(sys.argv[1]), float(sys.argv[2]), sys.argv[3], int(sys.argv[4])
assert d["visible"] and d["scrollWidth"] <= d["innerWidth"], "«Annulla» visibile e pagina senza scorrimento laterale: %s" % d
assert w > 480 or d["width"] >= d["body"] - 2, "sul telefono «Annulla» a tutta larghezza: %s" % d
assert t < 2, "/api/status durante il calcolo: %.2f s" % t
assert run_once in ("", "200"), "«Esegui un ciclo» durante il calcolo: %s" % run_once
PYEOF
      cancelled="$study"
      ok "[$W×$H] «Annulla» sullo studio $study: «Calcolo annullato.», nessun calcolo in corso; durante il calcolo /api/status in ${status_time}s$([[ -n "$run_once" ]] && echo ", «Esegui un ciclo» $run_once"); pagina senza scorrimento laterale"
      break
    done
    [[ -n "$cancelled" ]] || fail "[$W×$H] annulla: nessuno studio è durato abbastanza da poterlo annullare"
    js '(() => { for (const id of ["study-grid", "study-holdout"]) document.getElementById(id).open = false;
      document.getElementById("ho-method").value = "grid"; syncHoldoutSeed(); return true; })()' >/dev/null
  done
  js '(async () => { const set = (id, v) => { document.getElementById(id).value = v; };
    set("bt-symbol", "SPY"); set("bt-interval", "1d"); syncPeriods(); set("bt-period", "2y"); set("bt-size", "100");
    document.getElementById("grid-short").value = document.getElementById("grid-short").defaultValue;
    document.getElementById("grid-long").value = document.getElementById("grid-long").defaultValue;
    await backtest(); return true; })()' >/dev/null
  ab set viewport 1280 800 >/dev/null
else
  echo "! lavori in background spenti sul server: «Annulla» non provato"
fi

# ------------------------------------------- Backtest: risposte fuori ordine
# Due backtest uno dopo l'altro, con la risposta del primo (periodo 2y) trattenuta 4 secondi:
# arriva dopo quella del secondo (1y) e non deve sostituirla, né nei numeri né nei costi.
# Durante il calcolo il pulsante è occupato e un clic non avvia un altro backtest.
stale="$(js "$(cat <<'EOF'
(async () => {
  const $ = (id) => document.getElementById(id), real = window.fetch, wait = (ms) => new Promise(r => setTimeout(r, ms));
  let first = true, sent = 0;
  window.fetch = async (u, o) => {
    const url = String(u), slow = url.includes("/api/backtest?") && first;
    if (url.includes("/api/backtest?")) { first = false; sent++; }
    const r = await real(u, o);
    if (slow) await wait(4000);
    return r;
  };
  const look = () => ({ params: $("bt-params").hidden ? "" : $("bt-params").textContent, metrics: $("metrics").textContent,
    costs: $("costs").textContent, period: $("bt-period-note").textContent,
    chart: window.Chart ? !!Chart.getChart("chart") : null });
  const period = $("bt-period"), was = period.value;
  period.value = "2y"; const a = backtest();
  const busy = { disabled: $("bt-run").getAttribute("aria-disabled"), label: $("bt-run").textContent };
  $("bt-run").click();                                   // clic durante il calcolo: ignorato
  const clicks = sent;
  period.value = "1y"; await backtest();
  await wait(1000);                                      // i costi del secondo
  const early = look();
  await a; await wait(500);                              // intanto è arrivata la risposta trattenuta (4 s)
  const late = look();
  window.fetch = real;
  period.value = was; await backtest();
  return { busy, clicks, sent, early, late, after: { disabled: $("bt-run").getAttribute("aria-disabled"), label: $("bt-run").textContent } };
})()
EOF
)")"
python3 - "$stale" <<'EOF' || fail "backtest con risposte fuori ordine: $stale"
import json, sys
u = json.loads(sys.argv[1])
assert u["busy"] == {"disabled": "true", "label": "Calcolo…"}, u["busy"]
assert u["clicks"] == 1 and u["sent"] == 2, "un clic durante il calcolo non deve avviare un altro backtest: %s" % u
assert "periodo 1y" in u["early"]["params"], u["early"]
assert u["late"] == u["early"], "la risposta lenta del primo backtest ha cambiato la scheda"
assert u["early"]["costs"] not in ("", "—") and "Errore" not in u["early"]["costs"] and "Calcolo" not in u["early"]["costs"], u["early"]["costs"]
assert u["early"]["chart"] in (True, None)
assert u["after"] == {"disabled": None, "label": "Esegui backtest"}, u["after"]
EOF
ok "backtest: la risposta del primo, arrivata 4 s dopo quella del secondo, non la sostituisce ($(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["late"]["params"])' "$stale")); pulsante occupato durante il calcolo"

# ------------------------------------------ Modulo del backtest (punto 7 del Piano)
# wait_backtest <testo atteso nella riga «Risultati per…»>: aspetta la fine del calcolo e dei costi.
wait_backtest() {
  ab wait --fn "(() => { const t = document.getElementById('bt-params').textContent, c = document.getElementById('costs');
    if (document.getElementById('bt-run').getAttribute('aria-disabled') === 'true' || !t) return false;
    return !t.includes('$1') || !!c.querySelector('table') || /Errore|non raggiungibile|non riuscito/.test(c.textContent); })()" >/dev/null \
    || fail "il backtest non finisce: $(ab get text '#bt-params' 2>/dev/null)"
  local row; row="$(ab get text '#bt-params')"
  [[ "$row" == *"$1"* ]] || fail "backtest: attesa la riga «$1», trovata: $row"
}
FORM='(() => { const v = (id) => document.getElementById(id).value;
  return { symbol: v("bt-symbol"), interval: v("bt-interval"), period: v("bt-period"), short_window: v("bt-short"), long_window: v("bt-long"),
           initial_capital: v("bt-capital"), fee_bps: v("bt-fee"), slippage_bps: v("bt-slippage"), execution: v("bt-exec"),
           position_size_pct: v("bt-size"), stop_loss_pct: v("bt-stop"), take_profit_pct: v("bt-target"), trailing_pct: v("bt-trailing"),
           off: [...document.getElementById("bt-period").options].filter(o => o.disabled).map(o => o.value) }; })()'
set_advanced() {  # set_advanced <capitale> <commissione> <slippage> <esecuzione> [quota stop target trailing]: «Opzioni avanzate»
  js "(() => { for (const [id, v] of [['bt-capital', '$1'], ['bt-fee', '$2'], ['bt-slippage', '$3'], ['bt-exec', '$4'],
    ['bt-size', '${5:-100}'], ['bt-stop', '${6:-}'], ['bt-target', '${7:-}'], ['bt-trailing', '${8:-}']]) document.getElementById(id).value = v; return true; })()" >/dev/null
}

# 1) Scelte le candele da 5 minuti, i periodi che l'API rifiuterebbe non si possono scegliere
#    e il periodo (2 anni) passa al più lungo ammesso; lo stesso con 1 minuto e 1 ora.
ab select '#bt-interval' --by value 5m >/dev/null
five="$(js "$FORM")"
moved="$(ab get text '#bt-period-auto')"
[[ "$moved" == "Periodo portato a 60 giorni: è il massimo con candele da 5 minuti." ]] \
  || fail "il cambio automatico del periodo non è detto in pagina: '$moved'"
# Un periodo disattivato non si sceglie: il browser rifiuta il comando e il modulo resta com'è.
ab select '#bt-period' --by value 1y >/dev/null 2>&1 || true
tried="$(js "$FORM")"
ab select '#bt-interval' --by value 1m >/dev/null; one="$(js "$FORM")"
ab select '#bt-interval' --by value 1h >/dev/null; hour="$(js "$FORM")"
ab select '#bt-interval' --by value 1d >/dev/null; day="$(js "$FORM")"
python3 - "$five" "$tried" "$one" "$hour" "$day" <<'EOF' || fail "periodi non ammessi per le candele scelte: 5m=$five dopo il tentativo=$tried 1m=$one 1h=$hour 1d=$day"
import json, sys
five, tried, one, hour, day = (json.loads(a) for a in sys.argv[1:6])
assert five["off"] == ["3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max"] and five["period"] == "60d", five
assert tried["period"] == "60d", "un periodo disattivato è stato scelto lo stesso: %s" % tried
assert one["off"] == ["1mo", "60d", "3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max"] and one["period"] == "7d", one
assert hour["off"] == ["5y", "10y", "max"] and hour["period"] == "7d", hour
assert day["off"] == [] and day["period"] == "7d", day
EOF
ok "modulo: con candele da 5m i periodi oltre 60 giorni non si possono scegliere (2y → 60d), con 1m oltre 7 giorni, con 1h oltre 2 anni"

# 2) Backtest intraday dal modulo: BTC-USD a 5 minuti su 5 giorni. La scheda si confronta con
#    l'API agli stessi parametri: date con l'ora (leggibili) in note, grafico e tabella dei trade.
ab fill '#bt-symbol' 'BTC-USD' >/dev/null
ab select '#bt-interval' --by value 5m >/dev/null
ab select '#bt-period' --by value 5d >/dev/null
ab click '#bt-run' >/dev/null
INTRADAY_ROW="Risultati per BTC-USD · candele 5m · periodo 5d"
wait_backtest "$INTRADAY_ROW"
query="$(js 'formQuery().toString()' | python3 -c 'import json,sys; print(json.load(sys.stdin))')"
curl -fs --max-time 60 "$API_URL/api/backtest?$query" -o "$OUT_DIR/backtest-intraday.json" || fail "$API_URL/api/backtest?$query non risponde"
js 'document.getElementById("more-stats").open = false' >/dev/null   # BT_LOOK la riapre: il controllo la vuole chiusa all'inizio
card="$(js "$BT_LOOK")"
check_backtest_card "[intraday]" "$card" "$OUT_DIR/backtest-intraday.json"
intraday="$(python3 - "$card" "$OUT_DIR/backtest-intraday.json" <<'EOF'
import json, re, sys
g, body = json.loads(sys.argv[1]), json.load(open(sys.argv[2]))
assert body["interval"] == "5m" and body["period"] == "5d" and "T" in body["metrics"]["end"], "la risposta non è intraday"
stamp = r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$"
c = g["chart"]
if c:
    assert re.match(stamp, c["first"]) and re.match(stamp, c["last"]), (c["first"], c["last"])
    assert c["distinct"] == c["points"] > 100, c
assert g["rows"] and all(re.match(stamp, r["cells"][0]) for r in g["rows"]), g["rows"][:2]
assert bool(g["mock"]) == (body["data_source"] == "mock"), (g["mock"], body["data_source"])
print("%s grafico da %s a %s (%s etichette, tutte diverse); %d righe di trade con l'ora; %s" % (
    g["period"], c["first"] if c else "?", c["last"] if c else "?", c["points"] if c else "?", len(g["rows"]),
    "avviso «%s»" % g["mock"].replace("dati simulati", "", 1) if g["mock"] else "dati %s, nessun avviso di dati simulati" % body["data_source"]))
EOF
)" || fail "backtest intraday: $card"
ab screenshot "$OUT_DIR/dashboard-intraday.png" >/dev/null
ab screenshot --full "$OUT_DIR/dashboard-intraday-full.png" >/dev/null
ok "backtest intraday BTC-USD 5m/5d: $intraday"

# 3) Valori del modulo controllati nel browser prima di chiedere il calcolo: «5,5» è cinque e
#    mezzo (all'API va 5.5); un capitale ambiguo, una SMA breve non minore della lunga e un
#    simbolo vuoto non partono e l'errore è in italiano, con i nomi dei campi.
js '(() => { window.__btSent = []; window.__btFetch = window.fetch;
  window.fetch = (u, o) => { if (String(u).includes("/api/backtest")) window.__btSent.push(String(u)); return window.__btFetch(u, o); };
  document.getElementById("bt-advanced").open = true; return true; })()' >/dev/null
ab fill '#bt-fee' '5,5' >/dev/null
ab click '#bt-run' >/dev/null
wait_backtest "commissione 5,5 bps"
ab fill '#bt-capital' '10.000' >/dev/null; ab fill '#bt-short' '60' >/dev/null; ab fill '#bt-symbol' '' >/dev/null
ab click '#bt-run' >/dev/null
ab wait --fn 'document.getElementById("bt-params").textContent.startsWith("Errore")' >/dev/null || fail "il modulo sbagliato non dà un errore: $(ab get text '#bt-params')"
ab screenshot --full "$OUT_DIR/dashboard-modulo-errore-full.png" >/dev/null   # 390×844, «Opzioni avanzate» aperte
checked="$(js '(() => { window.fetch = window.__btFetch; const $ = (id) => document.getElementById(id);
  return { sent: window.__btSent, error: $("bt-params").textContent, busy: $("bt-run").getAttribute("aria-disabled"),
           invalid: ["bt-symbol", "bt-short", "bt-long", "bt-capital", "bt-fee", "bt-slippage"].filter(id => $(id).getAttribute("aria-invalid") === "true"),
           focus: document.activeElement.id, tiles: document.querySelectorAll("#metrics .metric").length,
           overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth }; })()')"
python3 - "$checked" <<'EOF' || fail "controllo del modulo nel browser: $checked"
import json, sys, urllib.parse as up
u = json.loads(sys.argv[1])
assert len(u["sent"]) == 2, "attese solo le due richieste del backtest con «5,5» (backtest e costi): %s" % u["sent"]
for url in u["sent"]:
    assert dict(up.parse_qsl(up.urlsplit(url).query))["fee_bps"] == "5.5", url
assert u["error"] == ("Errore: Simbolo: scrivi un simbolo, per esempio SPY o BTC-USD. SMA breve deve essere minore di SMA lunga (ora 60 e 50). "
    "Capitale iniziale: «10.000» è ambiguo. Scrivi 10000 senza separatore delle migliaia, oppure usa la virgola per i decimali (10,5)."), u["error"]
assert u["invalid"] == ["bt-symbol", "bt-short", "bt-capital"] and u["focus"] == "bt-symbol", (u["invalid"], u["focus"])
assert u["busy"] is None and u["tiles"] == 0, "dopo l'errore il pulsante è libero e non restano i numeri di prima"
assert u["overflow"] <= 0, "con «Opzioni avanzate» aperte la pagina scorre di lato di %s px" % u["overflow"]
EOF
ok "modulo controllato nel browser: «5,5» parte come fee_bps=5.5; valori sbagliati non partono ($(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["error"][:70])' "$checked")…)"
js '(() => { document.getElementById("bt-advanced").open = false; return true; })()' >/dev/null

# 4) Quota investita e stop (Piano 13 e 37): SPY giornaliero su 2 anni con quota 50%, stop loss 1% e
#    take profit 5%, scritti in «Opzioni avanzate» (aperte, a 390×844). La scheda si confronta con
#    l'API agli stessi parametri: motivo d'uscita nella tabella, nota «solo nel backtest», uscite
#    nella barra d'ingresso con BUY e SELL sulla stessa barra (un rombo, due righe nel tooltip).
ab fill '#bt-symbol' 'SPY' >/dev/null; ab fill '#bt-short' '20' >/dev/null; ab fill '#bt-long' '50' >/dev/null
ab select '#bt-interval' --by value 1d >/dev/null; ab select '#bt-period' --by value 2y >/dev/null
js '(() => { document.getElementById("bt-advanced").open = true; return true; })()' >/dev/null
set_advanced 10000 5 0 next_open 50 1 5
ab click '#bt-run' >/dev/null
wait_backtest "quota investita 50%"
query="$(js 'formQuery().toString()' | python3 -c 'import json,sys; print(json.load(sys.stdin))')"
[[ "$query" == "symbol=SPY&interval=1d&period=2y&short_window=20&long_window=50&initial_capital=10000&fee_bps=5&slippage_bps=0&execution=next_open&position_size_pct=50&stop_loss_pct=1&take_profit_pct=5" ]] \
  || fail "richiesta con quota e stop: $query"
STOPS_JSON="$OUT_DIR/backtest-stops.json"
curl -fs --max-time 60 "$API_URL/api/backtest?$query" -o "$STOPS_JSON" || fail "$API_URL/api/backtest?$query non risponde"
js 'document.getElementById("more-stats").open = false' >/dev/null   # BT_LOOK la riapre: il controllo la vuole chiusa all'inizio
card="$(js "$BT_LOOK")"
check_backtest_card "[quota e stop]" "$card" "$STOPS_JSON"
stops="$(python3 - "$card" "$STOPS_JSON" <<'PYEOF'
import json, sys
g, body = json.loads(sys.argv[1]), json.load(open(sys.argv[2]))
m = body["metrics"]
assert m["params"]["position_size_pct"] == 50 and m["params"]["stop_loss_pct"] == 1 and m["params"]["take_profit_pct"] == 5, m["params"]
assert g["advancedOpen"] and g["pageOverflow"] <= 0, "con «Opzioni avanzate» aperte la pagina scorre di lato di %s px" % g["pageOverflow"]
assert g["stops"] == ("Stop attivi: stop loss 1% · take profit 5%. Nel bot valgono solo se impostati (STOP_LOSS_PCT, TAKE_PROFIT_PCT, "
                      "TRAILING_PCT), dalla candela dopo quella dell'acquisto."), g["stops"]
reasons = [r["cells"][7] for r in g["rows"]]
assert "stop loss" in reasons, reasons
dates = [t["date"] for t in body["trades"]]
same = sorted(d for d in set(dates) if dates.count(d) > 1)
c = g["chart"]
if c:
    assert c["both"] == len(same), (c["both"], same)
print("%s; motivi nella tabella: %s; exit_reasons %s; BUY e SELL sulla stessa barra: %s (marcatori combinati: %s)" % (
    g["stops"], ", ".join(sorted(set(reasons))), m["exit_reasons"], ", ".join(same) or "nessuna", c["both"] if c else "grafico non verificato"))
PYEOF
)" || fail "backtest con quota e stop: $card"
ab screenshot "$OUT_DIR/dashboard-stop-390.png" >/dev/null
ab screenshot --full "$OUT_DIR/dashboard-stop-390-full.png" >/dev/null   # 390×844, «Opzioni avanzate» aperte
ok "quota 50% e stop: $stops"
if [[ "$(js '!!(window.Chart && Chart.getChart("chart"))')" == true ]]; then
  # Tooltip della prima barra con BUY e SELL insieme: due righe «Trade:» e l'uscita con il suo motivo.
  tip="$(js '(() => { const c = Chart.getChart("chart"), ds = c.config.data.datasets[0], cb = c.config.options.plugins.tooltip.callbacks;
    const i = ds.pointStyle.indexOf("rectRot"); return i < 0 ? null : { date: c.config.data.labels[i], lines: cb.afterBody([{ dataIndex: i }]) }; })()')"
  python3 - "$tip" <<'PYEOF' || fail "tooltip della barra con BUY e SELL: $tip"
import json, sys
t = json.loads(sys.argv[1])
assert t, "nessun marcatore combinato nel grafico"
assert t["lines"][0].startswith("Posizione: uscita per ") and "all'apertura" not in t["lines"][0], t
assert t["lines"][1] == "Trade: BUY" and t["lines"][2].startswith("Trade: SELL ("), t
PYEOF
  ok "barra $(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["date"])' "$tip"): tooltip $(python3 -c 'import json,sys; print(" / ".join(json.loads(sys.argv[1])["lines"]))' "$tip")"
fi
js '(() => { document.getElementById("bt-advanced").open = false; return true; })()' >/dev/null

# 5) «Usa la configurazione del bot»: il modulo (portato prima su valori diversi) prende
#    simbolo e parametri di /api/status e il backtest parte con quelli, verso backtest e costi.
curl -fs --max-time 30 "$API_URL/api/status" -o "$OUT_DIR/status.json" || fail "$API_URL/api/status non risponde"
ab fill '#bt-symbol' 'SPY' >/dev/null; ab fill '#bt-short' '7' >/dev/null; ab fill '#bt-long' '13' >/dev/null
ab select '#bt-interval' --by value 1d >/dev/null; ab select '#bt-period' --by value 1y >/dev/null
set_advanced 123 9 9 close 75 2 4 3
js '(() => { window.__btSent = []; window.__btFetch = window.fetch;
  window.fetch = (u, o) => { if (String(u).includes("/api/backtest")) window.__btSent.push(String(u)); return window.__btFetch(u, o); };
  return true; })()' >/dev/null
ab wait --fn 'document.getElementById("bt-bot").getAttribute("aria-disabled") !== "true"' >/dev/null \
  || fail "«Usa la configurazione del bot» resta disattivato: $(ab get text '#bt-bot-note' 2>/dev/null)"
ab click '#bt-bot' >/dev/null
bot_symbol="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["symbol"].upper())' "$OUT_DIR/status.json")"
wait_backtest "Risultati per $bot_symbol · candele "
bot="$(js "(() => { const f = $FORM; window.fetch = window.__btFetch;
  return { form: f, sent: window.__btSent, note: document.getElementById('bt-bot-note').textContent, row: document.getElementById('bt-params').textContent }; })()")"
python3 - "$bot" "$OUT_DIR/status.json" $([[ "$REMOTE" == 1 ]] && echo REMOTE) <<'EOF' || fail "«Usa la configurazione del bot»: $bot (stato in $OUT_DIR/status.json)"
import json, sys, urllib.parse as up
u, s = json.loads(sys.argv[1]), json.load(open(sys.argv[2]))
p, f = s["params"], u["form"]
assert f["symbol"] == s["symbol"] and f["interval"] == p["interval"] and f["period"] == p["period"], f
for name in ("short_window", "long_window", "initial_capital", "fee_bps", "slippage_bps", "position_size_pct"):
    assert float(f[name].replace(",", ".")) == p[name], (name, f[name], p[name])   # nel modulo i decimali hanno la virgola
assert f["execution"] == "next_open", f
# Stop del bot (giro 10, I23: strategy_exits, o da uno stato di prima i campi della strategia): il clic porta quelli accesi
# e svuota gli altri (erano 2, 4 e 3); il server locale li ha a 5 e 10.
ex = s.get("strategy_exits") if isinstance(s.get("strategy_exits"), dict) else (s.get("strategy_params") or {})
bot_stops = {k: ex.get(k) for k in ("stop_loss_pct", "take_profit_pct", "trailing_pct") if isinstance(ex.get(k), (int, float)) and ex.get(k) > 0}
fmt = lambda v: ("%g" % v).replace(".", ",")
assert [f[k] for k in ("stop_loss_pct", "take_profit_pct", "trailing_pct")] == [fmt(bot_stops[k]) if k in bot_stops else ""
                                                                                for k in ("stop_loss_pct", "take_profit_pct", "trailing_pct")], (f, bot_stops)
if "REMOTE" not in sys.argv[3:]:
    assert bot_stops == {"stop_loss_pct": 5, "take_profit_pct": 10}, bot_stops
# Le due richieste partite dal clic (backtest e costi) portano i valori del modulo, quota del bot compresa.
assert len(u["sent"]) == 2 and "/api/backtest/costs?" in u["sent"][1], u["sent"]
# Nel modulo i decimali hanno la virgola (12,5), nella richiesta il punto (12.5).
want = {k: f[k] if k in ("symbol", "interval", "period", "execution") else str(float(f[k].replace(",", "."))).removesuffix(".0")
        for k in ("symbol", "interval", "period", "short_window", "long_window", "initial_capital", "fee_bps", "slippage_bps",
                  "execution", "position_size_pct")}
want.update({k: str(v).removesuffix(".0") for k, v in bot_stops.items()})
for url in u["sent"]:
    assert dict(up.parse_qsl(up.urlsplit(url).query, keep_blank_values=True)) == want, (url, want)
size = ", quota investita %s%%" % ("%g" % p["position_size_pct"]).replace(".", ",") if p["position_size_pct"] != 100 else ""
assert "Configurazione del bot caricata: %s, candele %s, periodo %s%s." % (s["symbol"], p["interval"], p["period"], size) in u["note"], u["note"]
names = {"stop_loss_pct": "stop loss", "take_profit_pct": "take profit", "trailing_pct": "trailing stop"}
stops_said = " · ".join("%s %s%%" % (names[k], fmt(v)) for k, v in bot_stops.items())
assert (" Stop del bot caricati: %s." % stops_said if bot_stops else " Stop svuotati: stop spenti nel bot.") in u["note"], u["note"]
assert "il backtest il 100%" not in u["note"], u["note"]
assert ("Il bot compra una quantità fissa" in u["note"]) == (p.get("trade_quantity", 0) > 0), u["note"]
if p["position_size_pct"] != 100:
    assert u["row"].endswith(" · quota investita %s%%." % ("%g" % p["position_size_pct"]).replace(".", ",")), u["row"]
assert ("candele %s · periodo %s" % (p["interval"], p["period"])) in u["row"], u["row"]
EOF
ok "«Usa la configurazione del bot»: $(python3 -c 'import json,sys; u=json.loads(sys.argv[1]); print(u["note"], "→", u["row"])' "$bot")"
# Il modulo torna com'era all'apertura.
ab fill '#bt-symbol' 'SPY' >/dev/null; ab fill '#bt-short' '20' >/dev/null; ab fill '#bt-long' '50' >/dev/null
ab select '#bt-interval' --by value 1d >/dev/null; ab select '#bt-period' --by value 2y >/dev/null
set_advanced 10000 5 0 next_open
js 'backtest().then(() => true)' >/dev/null

# ------------------------------------- Sezioni indipendenti, offline, ritardo
# Guasti finti dentro la pagina: il server non si può rompere a comando, e così la prova
# vale anche per una dashboard già online. window.__fault sceglie il guasto:
#   "logs500"            /api/logs risponde 500
#   { late, loop }       /api/status vero, ma con il bot acceso, ultimo ciclo `late` secondi fa
#                        e intervallo del ciclo di `loop` secondi
js "$(cat <<'EOF'
(() => {
  window.__realFetch = window.fetch;
  window.__logsCalls = 0;   // richieste a /api/logs partite dalla pagina
  window.fetch = async (u, o) => {
    const url = String(u), f = window.__fault;
    if (url.includes("/api/logs")) window.__logsCalls++;
    const json = (body, status) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    if (f === "logs500" && url.includes("/api/logs")) return json({ detail: "guasto di prova" }, 500);
    const r = await window.__realFetch(u, o);
    if (f && f.late && url.includes("/api/status")) {
      const t = new Date(Date.now() - f.late * 1000).toISOString();
      return json({ ...(await r.json()), running: true, started_at: t, last_run_at: t, loop_interval_seconds: f.loop }, 200);
    }
    return r;
  };
  window.__look = () => {
    const state = (id) => document.getElementById(id).closest("section").dataset.state;
    const note = (id) => { const n = document.getElementById(id + "-note"); const b = n.querySelector("button"); const t = n.querySelector("time.ago");
      return { hidden: n.hidden, text: n.textContent, alert: !!n.querySelector("[role=alert]"),
               button: b ? b.tagName + ":" + b.type + ":" + b.textContent : "", ago: t ? t.textContent : "", title: t ? t.title : "" }; };
    const banner = (id) => { const b = document.getElementById(id); return b.hidden ? "" : b.textContent; };
    return { badge: document.getElementById("badge").textContent, online: navigator.onLine,
             state: { status: state("status"), account: state("account"), logs: state("logs") },
             note: { status: note("status"), account: note("account"), logs: note("logs") },
             at: { status: sections.status.at, account: sections.account.at, logs: sections.logs.at },
             offline: banner("offline-banner"), stale: banner("stale-banner"),
             focus: document.activeElement ? document.activeElement.id || document.activeElement.tagName : "",
             logs: document.getElementById("logs").textContent.length };
  };
  return true;
})()
EOF
)" >/dev/null
expect() {  # expect <cosa> <JSON di __look()> <asserzioni Python su `u`>
  python3 -c 'import json,sys; u=json.loads(sys.argv[1]); exec(sys.argv[2])' "$2" "$3" || fail "$1: $2"
}
all_ok='["status","account","logs"].every(id => document.getElementById(id).closest("section").dataset.state === "ok")'

# 1) /api/logs risponde 500: solo i Log in errore, stato e account aggiornati.
# refresh(true): un caricamento nuovo anche se quello del giro periodico è ancora in corso
# (refresh() senza argomenti restituirebbe quello, partito prima del guasto).
# Prima si aspetta un eventuale caricamento dei log del giro periodico, poi, nello stesso passo, la foto di
# prima e il guasto: un giro che finisse dopo la foto cambierebbe i log «di prima» (prova instabile).
both="$(js '(async () => { if (sections.logs.pending) await sections.logs.pending;
  const before = __look(); window.__fault = "logs500";
  await new Promise(r => setTimeout(r, 20)); await refresh(true); return { before, look: __look() }; })()')"
before="$(python3 -c 'import json,sys; print(json.dumps(json.loads(sys.argv[1])["before"]))' "$both")"
look="$(python3 -c 'import json,sys; print(json.dumps(json.loads(sys.argv[1])["look"]))' "$both")"
expect "/api/logs in errore 500" "$look" '
assert u["state"] == {"status": "ok", "account": "ok", "logs": "error"}, u["state"]
n = u["note"]["logs"]
assert not n["hidden"] and n["alert"] and "errore 500" in n["text"] and "Log" in n["text"], n
assert n["button"] == "BUTTON:button:Riprova", n["button"]
assert n["ago"].startswith("Dati mostrati: aggiornati ") and n["title"], n
assert u["note"]["status"]["hidden"] and u["note"]["account"]["hidden"], u["note"]
'
python3 - "$before" "$look" <<'EOF' || fail "con /api/logs in errore stato e account dovevano aggiornarsi lo stesso: $look"
import json, sys
b, u = json.loads(sys.argv[1]), json.loads(sys.argv[2])
assert u["at"]["status"] > b["at"]["status"] and u["at"]["account"] > b["at"]["account"], (b["at"], u["at"])
assert u["at"]["logs"] == b["at"]["logs"] and u["logs"] == b["logs"], "i log caricati prima devono restare visibili"
EOF
ok "/api/logs 500: solo la sezione Log in errore con «Riprova», stato e account aggiornati"
# Guasto finito e clic su «Riprova» nello stesso passo. Il giro periodico rimetterebbe a posto
# i log da solo entro 10 secondi, anche con il pulsante rotto: per questo si conta, dentro lo
# stesso passo, la richiesta a /api/logs partita dal clic (la pagina la fa partire subito).
click="$(js '(() => { window.__fault = null;
  const b = document.querySelector("#logs-note button"), n = window.__logsCalls, s = sections.status.seq;
  b.focus(); b.click();
  return { started: window.__logsCalls - n, status: sections.status.seq - s, label: b.textContent,
           disabled: b.getAttribute("aria-disabled") === "true" || b.disabled, state: sections.logs.state }; })()')"
python3 -c 'import json,sys; u=json.loads(sys.argv[1])
assert u["started"] == 1, "il clic su «Riprova» non ha fatto partire la richiesta dei log"
assert u["status"] == 0, "«Riprova» dei log non deve ricaricare lo stato"
assert u["label"] == "Riprovo…" and u["disabled"] and u["state"] == "loading", u' "$click" \
  || fail "clic su «Riprova»: $click"
ab wait --fn "$all_ok" >/dev/null || fail "«Riprova» non ha ricaricato i log: $(js '__look()')"
look="$(js '__look()')"
expect "dopo «Riprova»" "$look" '
assert u["note"]["logs"]["hidden"] and u["at"]["logs"], u
assert u["focus"] == "logs", "sparito il pulsante il fuoco deve andare sui log, è su: %r" % u["focus"]
'
ok "«Riprova»: la richiesta parte dal clic, i log tornano, l'avviso sparisce e il fuoco va sui log"

# 2) Offline: avviso in alto, Avvia dice che il comando non è partito, poi tutto torna da solo.
ab fill '#apikey' '' >/dev/null     # se l'emulazione non funzionasse, Avvia darebbe solo un 401
ab set offline on >/dev/null
ab wait --fn '!document.getElementById("offline-banner").hidden' >/dev/null \
  || { ab set offline off >/dev/null; fail "offline: l'avviso in alto non compare"; }
m="$(msg_after_click "#ctl-start")"
look="$(js 'refresh().then(() => __look())')"
# L'aggiornamento periodico chiama la refresh() originale: questo contatore vede solo la
# chiamata fatta dall'evento "online".
js 'window.__onlineRefresh = 0; window.__refresh = window.refresh;
    window.refresh = function () { window.__onlineRefresh++; return window.__refresh.apply(this, arguments); }; true' >/dev/null
ab set offline off >/dev/null
[[ "$m" == *"Comando non inviato"* ]] || fail "Avvia offline doveva dire che il comando non è partito, ha detto: '$m'"
expect "offline" "$look" '
assert u["online"] is False and "offline" in u["offline"].lower(), u
assert u["state"] == {"status": "error", "account": "error", "logs": "error"}, u["state"]
assert all("sei offline" in u["note"][k]["text"] for k in u["note"]), u["note"]
assert u["badge"] == "—", u["badge"]
'
ok "offline: avviso in alto, sezioni con «Riprova», Avvia: $m"
ab wait --fn "document.getElementById('offline-banner').hidden && $all_ok" >/dev/null \
  || fail "tornata la rete l'avviso doveva sparire e i dati ricaricarsi: $(js '__look()')"
[[ "$(js 'window.refresh = window.__refresh; window.__onlineRefresh')" -ge 1 ]] \
  || fail "tornata la rete la pagina non ha ricaricato subito (ha aspettato l'aggiornamento periodico)"
ok "rete tornata: avviso sparito e sezioni ricaricate subito"

# 3) Bot in ritardo: ultimo ciclo 10 minuti fa con cicli da 60 s (soglia 3 minuti: due cicli più il margine).
look="$(js '(async () => { window.__fault = { late: 600, loop: 60 }; await refresh(true); return __look(); })()')"
expect "bot in ritardo" "$look" '
assert u["badge"] == "IN RITARDO" and u["state"]["status"] == "stale", u
assert "3 minuti" in u["stale"], u["stale"]
n = u["note"]["status"]
assert "10 minuti fa" in n["ago"] and n["title"] and not n["alert"], n
assert u["state"]["account"] == "ok" and u["state"]["logs"] == "ok", u["state"]
'
ok "ultimo ciclo 10 minuti fa, cicli da 60 s: badge IN RITARDO ($(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["stale"])' "$look"))"
# Lo stesso ritardo con cicli da un'ora (soglia 2 ore e mezza) non è un ritardo.
look="$(js '(async () => { window.__fault = { late: 600, loop: 3600 }; await refresh(true); return __look(); })()')"
expect "ciclo da un'ora" "$look" 'assert u["badge"] == "RUNNING" and u["state"]["status"] == "ok" and not u["stale"], u'
js 'window.__fault = null; window.fetch = window.__realFetch; refresh(true).then(() => true)' >/dev/null
ok "lo stesso ritardo con cicli da un'ora: RUNNING, nessun avviso"
errors="$(ab --json errors | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["data"]["errors"]))')"
[[ "$errors" == 0 ]] || { ab errors; fail "errori JavaScript durante le prove delle sezioni: $errors"; }

# ------------------------------------------------------------ Avvia / Ferma
ab fill '#apikey' '' >/dev/null
m="$(msg_after_click "#ctl-start")"
[[ "$m" == "Avvia: Errore 401"* ]] || fail "Avvia senza chiave doveva dare 401, ha dato: '$m'"
ok "Avvia senza chiave: $m"

bot_running() {
  local body
  body="$(curl -fs --max-time 15 "$API_URL/health")" || fail "$API_URL/health non risponde (API_URL giusto?)"
  python3 -c 'import json,sys; print(json.loads(sys.argv[1])["bot_running"])' "$body" 2>/dev/null \
    || fail "$API_URL/health non è la risposta dell'API: ${body:0:80}"
}

if [[ -n "$API_KEY" ]]; then
  was_running="$(bot_running)"
  if [[ "$REMOTE" == 1 && "$was_running" != True && "${ALLOW_CONTROL:-0}" != 1 ]]; then
    echo "! il bot remoto è fermo: Avvia non provato (farebbe un ciclo vero); ALLOW_CONTROL=1 per provarlo"
  else
    ab fill '#apikey' "$API_KEY" >/dev/null
    m="$(msg_after_click "#ctl-start")"
    [[ "$m" == *"avviato"* || "$m" == *"già in esecuzione"* ]] || fail "Avvia con chiave: '$m'"
    ok "Avvia con chiave: $m"
    [[ "$(bot_running)" == True ]] || fail "dopo Avvia /health dice che il bot è fermo"
    if [[ "$was_running" == True ]]; then
      echo "! il bot era già acceso: Ferma non provato, per non fermarlo"
    else
      # «Ferma» chiede conferma (Piano 54) con le posizioni aperte dell'ultimo stato: Annulla non manda nulla.
      ab eval 'document.getElementById("msg").textContent = ""' >/dev/null
      ab click '#ctl-stop' >/dev/null
      dialog="$(ab --json dialog status | python3 -c 'import json,sys; d=json.load(sys.stdin)["data"]; print(d.get("type", ""), d.get("message", ""), sep="|")')"
      [[ "$dialog" == "confirm|Fermare il bot?"* ]] || fail "«Ferma» doveva chiedere conferma, dialogo: '$dialog'"
      ab dialog dismiss >/dev/null
      sleep 1
      [[ "$(bot_running)" == True && -z "$(ab get text '#msg' 2>/dev/null)" ]] || fail "dopo Annulla il bot doveva restare acceso, senza comando inviato"
      ok "«Ferma» chiede conferma: ${dialog#confirm|} — Annulla: il bot resta acceso"
      ab click '#ctl-stop' >/dev/null
      ab dialog accept >/dev/null
      m=""
      for _ in $(seq 1 120); do
        m="$(ab get text '#msg' 2>/dev/null || true)"
        [[ -n "$m" && "$m" != *"…" ]] && break
        sleep 0.25
      done
      [[ "$m" == "Ferma: "*"fermato"* ]] || fail "Ferma con chiave: '$m'"
      ok "Ferma con chiave: $m (bot di nuovo fermo come all'inizio)"
    fi
  fi
else
  echo "! API_KEY non impostata: Avvia/Ferma con chiave non provati"
fi

# ------------------------------------------------ «Esegui un ciclo»: doppio tocco (Piano 54)
# Due clic nello stesso istante (dallo script della pagina, per leggere lo stato dei pulsanti), un doppio
# clic vero e due tocchi «umani» a 150 e a 300 ms: ogni volta una sola richiesta, con un Idempotency-Key
# che l'API accetta. Un ciclo mock dura pochi millisecondi: il secondo tocco arriva a risposta già
# ricevuta, e lo ferma il pulsante che resta disattivato almeno 800 ms. Durante il comando solo il
# pulsante premuto è disattivato: «Ferma» resta premibile. Esegue un ciclo vero: solo sul server locale
# o con ALLOW_CONTROL=1.
if [[ -n "$API_KEY" && ( "$REMOTE" == 0 || "${ALLOW_CONTROL:-0}" == 1 ) ]]; then
  ab fill '#apikey' "$API_KEY" >/dev/null
  # Il comando di prima (Ferma) tiene il suo pulsante disattivato per almeno 800 ms: si parte a pulsanti liberi.
  ab wait --fn '!["ctl-start", "ctl-stop", "ctl-run-once"].some(id => document.getElementById(id).getAttribute("aria-disabled"))' >/dev/null \
    || fail "i pulsanti dei comandi restano disattivati"
  js '(() => { window.__runOnce = []; window.__ctlFetch = window.fetch;
    window.fetch = (u, o) => { if (String(u).includes("/api/bot/run-once")) window.__runOnce.push((o && o.headers && o.headers["Idempotency-Key"]) || null);
      return window.__ctlFetch(u, o); };
    document.getElementById("msg").textContent = ""; return true; })()' >/dev/null
  released='(() => { const m = document.getElementById("msg").textContent; return m && !m.endsWith("…") && !document.getElementById("ctl-run-once").getAttribute("aria-disabled"); })()'
  busy="$(js '(() => { const b = document.getElementById("ctl-run-once"); b.click(); b.click();
    return { sent: window.__runOnce.length, text: b.textContent,
             disabled: ["ctl-start", "ctl-stop", "ctl-run-once"].map(id => document.getElementById(id).getAttribute("aria-disabled")) }; })()')"
  ab wait --fn "$released" >/dev/null || fail "«Esegui un ciclo» non ha risposto: $(ab get text '#msg' 2>/dev/null)"
  first="$(ab get text '#msg')"
  js 'document.getElementById("msg").textContent = ""; true' >/dev/null
  ab dblclick '#ctl-run-once' >/dev/null
  ab wait --fn "$released" >/dev/null || fail "doppio clic su «Esegui un ciclo»: nessuna risposta ($(ab get text '#msg' 2>/dev/null))"
  human="$(js '(async () => {
    const b = document.getElementById("ctl-run-once"), wait = (ms) => new Promise(r => setTimeout(r, ms)), out = [];
    for (const gap of [150, 300]) {
      document.getElementById("msg").textContent = "";
      const before = window.__runOnce.length;
      b.click(); await wait(gap);
      const answered = document.getElementById("msg").textContent, disabled = b.getAttribute("aria-disabled");
      b.click();
      for (let i = 0; i < 100 && (b.getAttribute("aria-disabled") || !document.getElementById("msg").textContent); i++) await wait(50);
      out.push({ gap, sent: window.__runOnce.length - before, answeredBeforeSecondTap: !!answered && !answered.endsWith("…"), disabled });
    }
    return out; })()')"
  sent="$(js '(() => { window.fetch = window.__ctlFetch; return { keys: window.__runOnce, msg: document.getElementById("msg").textContent,
    labels: ["ctl-start", "ctl-stop", "ctl-run-once"].map(id => document.getElementById(id).textContent) }; })()')"
  python3 - "$busy" "$sent" "$first" "$human" <<'PYEOF' || fail "doppio tocco su «Esegui un ciclo»: $busy $sent $human"
import json, re, sys
busy, sent, first, human = json.loads(sys.argv[1]), json.loads(sys.argv[2]), sys.argv[3], json.loads(sys.argv[4])
assert busy["sent"] == 1 and busy["text"] == "Ciclo in corso…", busy
assert busy["disabled"] == [None, None, "true"], "solo il pulsante premuto è disattivato: %s" % busy["disabled"]
for h in human:
    assert h["sent"] == 1 and h["disabled"] == "true", "due tocchi a %d ms: %s" % (h["gap"], h)
assert len(sent["keys"]) == 4, "quattro doppi tocchi dovevano mandare quattro richieste in tutto: %s" % sent["keys"]
assert all(k and re.fullmatch(r"[A-Za-z0-9-]{1,64}", k) for k in sent["keys"]) and len(set(sent["keys"])) == 4, sent["keys"]
# La riga dice il nome del comando (due comandi possono essere in corso insieme).
assert re.match(r"Esegui un ciclo: (BUY|SELL|HOLD) @ ", first) and re.match(r"Esegui un ciclo: (BUY|SELL|HOLD) @ ", sent["msg"]), (first, sent["msg"])
assert sent["labels"] == ["▶ Avvia", "■ Ferma", "⟳ Esegui un ciclo"], sent["labels"]
print("; ".join("tocchi a %d ms: 1 richiesta (risposta %s del secondo tocco)" % (h["gap"], "arrivata prima" if h["answeredBeforeSecondTap"] else "non ancora arrivata al momento")
                for h in human))
PYEOF
  ok "doppio tocco su «Esegui un ciclo»: una richiesta per doppio clic e per due tocchi a 150 e 300 ms, con Idempotency-Key; Avvia e Ferma restano attivi ($first)"
else
  echo "! «Esegui un ciclo» non provato (dashboard remota: ALLOW_CONTROL=1 per eseguire un ciclo vero)"
fi

echo "Smoke test della dashboard superato."
