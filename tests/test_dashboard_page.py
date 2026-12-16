"""Dashboard (templates/dashboard.html): ogni sezione si carica per conto suo (punto 53 del Piano).

Controlli statici sulla pagina e, se c'è node (altrimenti saltate): le funzioni pure (date
relative, soglia «in ritardo», testo degli errori) e lo script vero della pagina eseguito
con un finto DOM e una fetch comandata dalla prova (errori per sezione, «Riprova», risposte
fuori ordine, server lento, timeout). Nello stesso modo si prova la scheda del backtest
(punti 2, 4, 6, 33 e 35 del Piano): periodo valutato, regola d'esecuzione, ordine in attesa,
statistiche per trade, avviso di campione piccolo, tabella dei trade; e il modulo del backtest
(punto 7): candele e periodo ammessi, opzioni avanzate, «Usa la configurazione del bot», date
con l'ora in intraday, avviso dei dati simulati, tempo massimo. Il browser vero lo provano
tools/smoke_dashboard.sh e tools/smoke_static.sh.
"""

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

HTML = (Path(__file__).resolve().parent.parent / "templates" / "dashboard.html").read_text(encoding="utf-8")
# Lo script della pagina (l'ultimo: gli altri due sono Chart.js e config.js, senza corpo).
SCRIPT = re.findall(r"<script>(.*?)</script>", HTML, re.S)[-1]


def function_body(name: str) -> str:
    """Corpo di `function name(...) { ... }` nello script, contando le graffe."""
    m = re.search(rf"(?:async\s+)?function {re.escape(name)}\([^)]*\)\s*\{{", SCRIPT)
    assert m, f"funzione {name} non trovata"
    depth, i = 1, m.end()
    while depth:
        depth += {"{": 1, "}": -1}.get(SCRIPT[i], 0)
        i += 1
    return SCRIPT[m.end():i - 1]


# ------------------------------------------------------------ Sezioni
def test_load_section_has_the_five_states():
    code = function_body("loadSection") + function_body("setState")
    for state in ("idle", "loading", "ok", "error", "stale"):
        assert f'"{state}"' in code, f"stato {state} mancante"
    # Un errore non deve uscire da loadSection: fermerebbe le altre sezioni.
    assert "catch" in function_body("loadSection")


def test_status_account_and_logs_are_separate_sections():
    for section in ("status", "account", "logs"):
        assert f'loadSection("{section}"' in SCRIPT, f"la sezione {section} non passa da loadSection"
        assert f'id="{section}-note"' in HTML, f"manca lo spazio per l'avviso della sezione {section}"
    # refresh() non scarica e non disegna più nulla da sola, dentro un unico try.
    refresh = function_body("refresh")
    assert "try" not in refresh and "apiGet" not in refresh and "innerHTML" not in refresh
    assert "Errore di aggiornamento" not in HTML
    # Le due richieste stanno in funzioni diverse: se una fallisce l'altra non se ne accorge.
    assert '"/api/status"' in function_body("loadBot") and '"/api/logs"' not in function_body("loadBot")
    assert '"/api/logs"' in function_body("loadLogs") and '"/api/status"' not in function_body("loadLogs")


def test_refresh_is_global_and_returns_a_promise():
    # tools/smoke_static.sh fa `refresh().then(...)`.
    assert re.search(r"^function refresh\(", SCRIPT, re.M)
    assert "return Promise.all(" in function_body("refresh")
    assert re.search(r"setInterval\(refresh,", SCRIPT)


def test_failed_section_shows_an_alert_and_a_real_retry_button():
    code = function_body("setState")
    assert 'createElement("button")' in code and 'type = "button"' in code and '"Riprova"' in code
    assert '"role", "alert"' in code
    assert "retry(id)" in code and "RETRY[id]" in function_body("retry")
    for section in ("status", "account", "logs"):
        assert re.search(rf"RETRY\.{section}\s*=", SCRIPT), f"«Riprova» non sa cosa ricaricare per {section}"


# ------------------------------------------------------------ Offline
def test_offline_banner_and_listeners():
    assert re.search(r'<div id="offline-banner"[^>]*role="alert"[^>]*hidden', HTML)
    assert re.search(r'addEventListener\("offline",', SCRIPT)
    online = re.search(r'addEventListener\("online",(.*?)\);\n', SCRIPT, re.S)
    assert online and "refresh(true)" in online.group(1), "al ritorno della rete la pagina deve ricaricare"
    assert "navigator.onLine === false" in function_body("showOffline")
    assert "offline" in function_body("showOffline").lower()


# --------------------------------------------------------- Avvia / Ferma
def test_control_handles_network_errors():
    body = function_body("control")
    assert "try {" in body and "catch" in body
    assert body.index("try {") < body.index("fetch("), "la richiesta deve stare dentro il try"
    assert body.index("fetch(") < body.index("catch"), "la richiesta deve stare dentro il try"
    assert "Comando non inviato" in body
    assert "refresh(true)" in body
    assert re.search(r'<div id="msg"[^>]*(role="status"|aria-live)', HTML)


# ------------------------------------------------- Cose da non rompere
@pytest.mark.parametrize("element_id", [
    "badge", "status", "account", "logs", "msg", "metrics", "costs", "controls",
    "apikey-box", "static-controls", "chart",
])
def test_ids_used_by_the_smoke_tests_are_still_there(element_id):
    assert HTML.count(f'id="{element_id}"') == 1


def test_badge_texts_and_metric_labels_are_unchanged():
    for text in ('"ATTIVO"', '"IN RITARDO"', '"Rendimento %"', '"Trade"', '"Dati"'):
        assert text in SCRIPT, text
    assert 'class="metric"' in SCRIPT


def test_dates_are_relative_with_the_full_date_in_the_tooltip():
    assert 'title="${esc(fullDate(iso))}"' in function_body("ago")
    # Il title da solo si vede soltanto col mouse: la data si apre anche con il fuoco (tastiera, tocco).
    assert 'tabindex="0"' in function_body("ago")
    assert re.search(r"time\.ago:focus::after\s*\{[^}]*attr\(title\)", HTML)
    assert 'ago(s.written_at, "aggiornato ")' in function_body("drawStatus")
    assert '"Stato scritto": s.written_at' not in SCRIPT


# ------------------------------------------------------ Funzioni pure
PURE = re.search(r"// --- funzioni pure: inizio.*?\n(.*?)// --- funzioni pure: fine ---", SCRIPT, re.S)
NOW = "2026-11-28T12:00:00Z"


def run_js(expression: str):
    assert PURE, "blocco delle funzioni pure non trovato"
    code = PURE.group(1) + f"""
const NOW = Date.parse("{NOW}");
const back = (seconds) => new Date(NOW - seconds * 1000).toISOString();
console.log(JSON.stringify({expression}));
"""
    # Da un file e non con «node -e»: il blocco delle funzioni pure supera i 128 KB che un solo argomento può avere.
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as f:
        f.write(code)
    try:
        out = subprocess.run(["node", f.name], capture_output=True, text=True, timeout=30)
    finally:
        os.unlink(f.name)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node non installato")


@needs_node
@pytest.mark.parametrize("seconds, expected", [
    (0, "pochi secondi fa"), (59, "pochi secondi fa"),
    (60, "1 minuto fa"), (12 * 60, "12 minuti fa"), (3599, "59 minuti fa"),
    (3600, "1 ora fa"), (3 * 3600 + 300, "3 ore fa"), (24 * 3600 - 1, "23 ore fa"),
    (24 * 3600, "1 giorno fa"), (3 * 24 * 3600, "3 giorni fa"),
    (-300, "pochi secondi fa"),   # orologio del server avanti: non «tra 5 minuti»
])
def test_time_ago(seconds, expected):
    assert run_js(f"timeAgo(back({seconds}), NOW)") == expected


@needs_node
def test_time_ago_of_something_that_is_not_a_date():
    assert run_js('[timeAgo(null, NOW), timeAgo("", NOW), timeAgo("boh", NOW), timeAgo(undefined, NOW)]') == [None] * 4


@needs_node
def test_stale_limit():
    hour = 3600 * 1000
    assert run_js("""[
      staleLimitMs({ mode: "github-actions", loop_interval_seconds: 60 }),
      staleLimitMs({ loop_interval_seconds: 60 }),
      staleLimitMs({ loop_interval_seconds: 10 }),
      staleLimitMs({ loop_interval_seconds: 3600 }),
      staleLimitMs({}),
    ]""") == [3 * hour, 180_000, 120_000, 2.5 * hour, 120_000]
    # La soglia si dice per difetto: «da più di 12 minuti» resta vero anche per 12 e mezzo.
    assert run_js("[duration(3 * 3600e3), duration(120000), duration(7200e3), duration(5400e3), duration(750e3)]") == \
        ["3 ore", "2 minuti", "2 ore", "90 minuti", "12 minuti"]


@needs_node
def test_stale_without_a_server_is_three_hours_from_the_state_file():
    actions = '{ mode: "github-actions", running: true, last_run_at: back(60), written_at: back(%d) }'
    assert run_js(f"staleSince({actions % (3 * 3600 - 60)}, NOW)") is None
    late = run_js(f"staleSince({actions % (3 * 3600 + 1)}, NOW)")
    assert late["limitMs"] == 3 * 3600 * 1000 and late["at"] == run_js(f"back({3 * 3600 + 1})")
    # Bot spento (BOT_ENABLED=false): lo stato vecchio è normale.
    assert run_js('staleSince({ mode: "github-actions", running: false, written_at: back(99999) }, NOW)') is None
    assert run_js("[staleSince(null, NOW), staleSince({ running: true }, NOW)]") == [None, None]


@needs_node
def test_stale_with_the_server_is_two_cycles_since_the_last_one():
    server = "{ running: true, loop_interval_seconds: %d, last_run_at: %s, started_at: %s }"
    # Due intervalli più un margine: un ciclo che dura quanto l'intervallo (segni di vita ogni
    # 2 × 60 s) non deve far lampeggiare il badge.
    assert run_js(f"staleSince({server % (60, 'back(119)', 'back(9000)')}, NOW)") is None
    assert run_js(f"staleSince({server % (60, 'back(135)', 'back(9000)')}, NOW)") is None
    late = run_js(f"staleSince({server % (60, 'back(600)', 'back(9000)')}, NOW)")
    assert late["limitMs"] == 180_000 and late["at"] == run_js("back(600)")
    assert run_js(f"staleSince({server % (3600, 'back(600)', 'back(9000)')}, NOW)") is None
    # Appena riavviato: l'ultimo ciclo è vecchio, ma il primo del nuovo avvio deve ancora finire.
    assert run_js(f"staleSince({server % (60, 'back(9000)', 'back(30)')}, NOW)") is None
    assert run_js(f"staleSince({server % (60, 'null', 'back(30)')}, NOW)") is None
    assert run_js(f"staleSince({server % (60, 'null', 'back(600)')}, NOW)")["at"] == run_js("back(600)")
    assert run_js("staleSince({ running: false, loop_interval_seconds: 60, last_run_at: back(9000) }, NOW)") is None


@needs_node
def test_error_text():
    assert run_js("""[
      errorText({ kind: "network", message: "rete o server non raggiungibili" }),
      errorText({ kind: "network", message: "rete o server non raggiungibili" }, false),
      errorText({ kind: "timeout", message: "nessuna risposta entro 15 secondi" }),
      errorText({ kind: "timeout", message: "nessuna risposta entro 15 secondi" }, false),
      errorText({ kind: "http", message: "errore 500: guasto" }),
      errorText({ kind: "http", message: "errore 500" }, false),   // offline non nasconde un 500
      errorText(new TypeError("Cannot read properties of undefined (reading 'short_window')")),
      errorText("boh"),
    ]""") == ["rete o server non raggiungibili", "sei offline", "nessuna risposta entro 15 secondi", "sei offline",
              "errore 500: guasto", "errore 500", "risposta non valida", "risposta non valida"]


@needs_node
def test_page_script_is_valid_javascript(tmp_path):
    f = tmp_path / "dashboard.js"
    f.write_text(SCRIPT, encoding="utf-8")
    out = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr


# ------------------------------------------- La pagina vera, con un finto DOM
# Lo script della pagina gira in node dentro un contesto con un DOM minimo, una fetch le cui
# risposte arrivano quando lo decide la prova, e timer finti (il giro periodico è tick(), i
# timeout scattano con fireTimers()). Ogni prova è una funzione async che restituisce JSON.
HARNESS = r"""
const vm = require("vm");
const SCRIPT = require("fs").readFileSync(process.argv[2], "utf-8");
// Valori e attributi scritti nell'HTML della pagina (value dei campi, aria-label del canvas).
const DEFAULTS = JSON.parse(require("fs").readFileSync(require("path").join(require("path").dirname(process.argv[2]), "defaults.json"), "utf-8"));

function makePage({ online = true, staticSite = false, chartLib = true, lwcLib = true, wide = true, saved = {}, confirmAnswer = true, crypto = undefined, apis = null,
                   local = "empty", localSaved = {}, quotaChars = Infinity, jobs = "off" } = {}) {
  const els = {}, calls = [], timers = [], winListeners = {};
  let interval = null, now = Date.now(), timerId = 0;
  const net = { online, confirm: confirmAnswer };
  class El {
    constructor(tag, id = "") { Object.assign(this, { tagName: tag.toUpperCase(), id, children: [], _text: "", _html: "",
      attrs: {}, dataset: {}, hidden: false, className: "", value: "", style: {}, listeners: {}, type: "", disabled: false }); }
    get options() { return this.children; }   // <select>: le opzioni sono i figli aggiunti con append()
    get textContent() { return this.children.length ? this.children.map(c => c.textContent).join("") : this._html ? this._html.replace(/<[^>]*>/g, "") : this._text; }
    set textContent(v) { this.children = []; this._html = ""; this._text = String(v);
      if ([...(this.times || []), ...(this.inner || [])].includes(doc.activeElement)) doc.activeElement = null;
      this.times = []; this.inner = []; }
    get innerHTML() { return this._html; }
    set innerHTML(v) { this.children = []; this._text = ""; this._html = String(v); this.writes = (this.writes || 0) + 1;
      // l'elemento col fuoco non c'è più
      if ([...(this.times || []), ...(this.inner || [])].includes(doc.activeElement)) doc.activeElement = null;
      // Le date (<time class="ago">) del markup diventano elementi veri: servono al fuoco.
      this.times = [...this._html.matchAll(/<time class="ago"[^>]*datetime="([^"]*)"/g)].map(m => {
        const t = new El("time"); t.attrs.datetime = m[1]; return t; });
      // Anche gli elementi del markup con un id (nuovi a ogni scrittura, scrollLeft 0): servono a scorrimento e fuoco.
      this.inner = [...this._html.matchAll(/<(\w+)\b([^>]*)>/g)].filter(m => /\sid="[^"]*"/.test(m[2])).map(m => {
        const e = new El(m[1], m[2].match(/\sid="([^"]*)"/)[1]), cls = m[2].match(/\sclass="([^"]*)"/);
        e.className = cls ? cls[1] : ""; e.scrollLeft = 0; return e; }); }
    append(...kids) { this.children.push(...kids); }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
    removeAttribute(k) { delete this.attrs[k]; }
    addEventListener(type, f) { (this.listeners[type] = this.listeners[type] || []).push(f); }
    click() { (this.listeners.click || []).forEach(f => f({})); }
    focus() { doc.activeElement = this; }
    closest() { return this.section || (this.section = new El("section")); }
    contains(other) { return other === this || this.children.some(c => c.contains(other)) || (this.times || []).includes(other)
      || (this.inner || []).includes(other); }
    querySelector(sel) {
      const hit = (e) => sel === "button" ? e.tagName === "BUTTON" : sel === "[role=alert]" ? e.attrs.role === "alert" : false;
      for (const c of this.children) { if (hit(c)) return c; const deep = c.querySelector(sel); if (deep) return deep; }
      return null;
    }
    querySelectorAll(sel) { return sel === "time.ago" ? this.times || [] : sel === "[id]" ? this.inner || []
      : sel === ".scroll[id]" ? (this.inner || []).filter(e => /(^|\s)scroll(\s|$)/.test(e.className)) : []; }
  }
  const doc = { baseURI: "http://pagina.test/", activeElement: null, head: new El("head"), hidden: false, addEventListener() {},
    getElementById: (id) => els[id] || (els[id] = new El("div", id)),
    querySelectorAll: () => [], createElement: (tag) => new El(tag) };
  // sessionStorage vero (una mappa), con dentro `saved`; localStorage resta vuoto. window.confirm()
  // risponde `confirmAnswer` e ricorda le domande; matchMedia dice se lo schermo è largo (≥ 600 px).
  const memory = new Map(Object.entries(saved));
  const store = { getItem: (k) => (memory.has(k) ? memory.get(k) : null), setItem: (k, v) => memory.set(k, String(v)), removeItem: (k) => memory.delete(k) };
  const empty = { getItem: () => null, setItem() {}, removeItem() {} };
  // localStorage (storico dei backtest, voce 21): `local` "empty" (niente si conserva), "real" (una mappa con dentro
  // `localSaved`; oltre `quota.chars` caratteri setItem dà QuotaExceededError come il browser pieno) oppure
  // "denied" (leggere window.localStorage dà SecurityError, come con i cookie bloccati).
  const localMap = new Map(Object.entries(localSaved)), quota = { chars: quotaChars };
  const realLocal = { getItem: (k) => (localMap.has(k) ? localMap.get(k) : null), removeItem: (k) => localMap.delete(k),
    setItem: (k, v) => { v = String(v); if (v.length > quota.chars) { const e = new Error("quota"); e.name = "QuotaExceededError"; e.code = 22; throw e; }
      localMap.set(k, v); } };
  const asked = [];
  // Finto Chart.js: conserva la configurazione ricevuta, così le prove leggono marker,
  // colori dei segmenti e testi del tooltip che il grafico vero disegnerebbe.
  const charts = [];
  class FakeChart { constructor(canvas, config) { this.canvas = canvas; this.config = config; this.destroyed = false; charts.push(this); }
    destroy() { this.destroyed = true; } }
  // Finto Lightweight Charts: controlla ciò che la libreria vera rifiuterebbe (tempi non crescenti, marker fuori
  // ordine o su un tempo senza candela) e conserva serie, pannelli, marker e tratto visibile per le prove.
  const lwcCharts = [];
  // Linee orizzontali (pivot, giro 9): createPriceLine / removePriceLine come la libreria vera.
  const FakeLWC = { CandlestickSeries: "Candlestick", LineSeries: "Line", AreaSeries: "Area", LineStyle: { Solid: 0, Dotted: 1, Dashed: 2 },
    createChart(el, opts) {
      const c = { el, opts, series: [], removed: false, range: null, fitted: 0, factors: [],
        addSeries(type, o = {}, pane = 0) {
          const s = { type, opts: o, pane, data: [], markers: null, priceLines: [], setData(d) {
            d.forEach((x, i) => { if (!Number.isInteger(x.time) || (i && x.time <= d[i - 1].time)) throw new Error("tempi non strettamente crescenti"); });
            this.data = d; },
            createPriceLine(o) { if (!Number.isFinite(o.price)) throw new Error("prezzo non valido"); const l = { opts: o }; this.priceLines.push(l); return l; },
            removePriceLine(l) { const i = this.priceLines.indexOf(l); if (i < 0) throw new Error("linea sconosciuta"); this.priceLines.splice(i, 1); } };
          c.series.push(s); return s; },
        panes() { const n = Math.max(0, ...c.series.map(s => s.pane)) + 1;
          return Array.from({ length: n }, (_, i) => ({ setStretchFactor: (f) => { c.factors[i] = f; } })); },
        timeScale() { return { fitContent: () => { c.fitted++; }, setVisibleRange: (r) => { c.range = r; } }; },
        remove() { c.removed = true; } };
      lwcCharts.push(c); return c; },
    createSeriesMarkers(series, markers) {
      const times = new Set(series.data.map(x => x.time));
      markers.forEach((m, i) => { if (!times.has(m.time)) throw new Error("marker senza candela");
        if (i && m.time < markers[i - 1].time) throw new Error("marker fuori ordine"); });
      series.markers = markers;
      return { markers: () => markers, setMarkers: (m) => { series.markers = m; } }; } };
  const ctx = { ...(chartLib ? { Chart: FakeChart } : {}), ...(lwcLib ? { LightweightCharts: FakeLWC } : {}), document: doc, navigator: { get onLine() { return net.online; } }, localStorage: empty, sessionStorage: store,
    confirm: (text) => { asked.push(text); return net.confirm; }, crypto,
    matchMedia: (q) => ({ matches: q === "(min-width: 600px)" ? wide : false }),
    console, URL, URLSearchParams, AbortController,
    addEventListener: (type, f) => { (winListeners[type] = winListeners[type] || []).push(f); },
    setInterval: (f, ms) => { interval = { f, ms }; return 1; },
    setTimeout: (f, ms) => { timers.push({ f, ms, id: ++timerId }); return timerId; },
    clearTimeout: (id) => { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1); },
    fetch: (url, opts = {}) => new Promise((resolve, reject) => {
      const call = { url: String(url), opts, resolve, reject, done: false };
      calls.push(call);
      // Calcoli in background (giro 7, I16): con `jobs` "off" (predefinito) /api/jobs/stats risponde subito 404, come un
      // server di prima, e gli studi restano sulle GET; con "manual" la risposta la dà la prova.
      if (jobs === "off" && call.url.includes("/api/jobs/stats")) {
        call.done = true; resolve({ ok: false, status: 404, json: async () => ({ detail: "Not Found" }) }); return; }
      if (opts.signal) opts.signal.addEventListener("abort", () => {
        if (call.done) return;
        call.done = true; const e = new Error("aborted"); e.name = "AbortError"; reject(e); });
    }),
    __now: () => now };
  if (local === "real") ctx.localStorage = realLocal;
  if (local === "denied") Object.defineProperty(ctx, "localStorage", { get() { const e = new Error("accesso negato"); e.name = "SecurityError"; throw e; } });
  ctx.window = ctx;
  if (staticSite) ctx.QTS_STATIC = { pyodide: "http://pagina.test/pyodide/", actions_url: "" };
  if (apis) ctx.QTS_APIS = apis;   // più server (config.js in modalità VM): prima la VM, poi Render
  for (const [id, value] of Object.entries(DEFAULTS.values)) doc.getElementById(id).value = value;
  for (const [id, attrs] of Object.entries(DEFAULTS.attrs)) Object.assign(doc.getElementById(id).attrs, attrs);
  for (const id of DEFAULTS.hidden) doc.getElementById(id).hidden = true;
  vm.createContext(ctx);
  vm.runInContext("Date.now = () => __now();", ctx);
  vm.runInContext(SCRIPT, ctx);

  const settle = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r)); };
  const open = (part) => calls.filter(c => !c.done && c.url.includes(part));
  // Risponde alla più vecchia richiesta aperta verso `part` (o a quella di indice `nth`).
  const respond = async (part, status, body, { json = true, nth = 0 } = {}) => {
    const call = open(part)[nth];
    if (!call) throw new Error("nessuna richiesta aperta verso " + part);
    call.done = true;
    call.resolve({ ok: status >= 200 && status < 300, status, json: async () => { if (!json) throw new SyntaxError("Unexpected token <"); return body; } });
    await settle();
  };
  const fail = async (part) => {
    const call = open(part)[0];
    if (!call) throw new Error("nessuna richiesta aperta verso " + part);
    call.done = true; call.reject(new TypeError("Failed to fetch")); await settle();
  };
  const el = (id) => doc.getElementById(id);
  const note = (id) => { const n = el(id + "-note"), b = n.querySelector("button");
    return { hidden: n.hidden, text: n.textContent, alert: (n.querySelector("[role=alert]") || {}).textContent || "",
             button: b ? b.textContent : null, disabled: b ? b.getAttribute("aria-disabled") === "true" || !!b.disabled : null }; };
  const look = () => ({
    state: Object.fromEntries(["status", "account", "logs"].map(id => [id, vm.runInContext(`sections.${id} ? sections.${id}.state : "idle"`, ctx)])),
    shown: Object.fromEntries(["status", "account", "logs"].map(id => [id, el(id).closest().dataset.state])),
    note: Object.fromEntries(["status", "account", "logs"].map(id => [id, note(id)])),
    badge: el("badge").textContent, badgeClass: el("badge").className,
    stale: el("stale-banner").hidden ? "" : el("stale-banner").textContent,
    offline: el("offline-banner").hidden ? "" : el("offline-banner").textContent,
    status: el("status").textContent, statusHtml: el("status").innerHTML, account: el("account").textContent,
    logs: el("logs").textContent, msg: el("msg").textContent,
    focus: doc.activeElement ? doc.activeElement.id : null,
    focusTime: doc.activeElement && doc.activeElement.tagName === "TIME" ? doc.activeElement.getAttribute("datetime") : null,
    writes: Object.fromEntries(["status", "account"].map(id => [id, el(id).writes || 0])),
    sent: Object.fromEntries(["/api/status", "/api/logs", "state/status.json", "state/logs.json"].map(p => [p, calls.filter(c => c.url.includes(p)).length])),
    open: Object.fromEntries(["/api/status", "/api/logs"].map(p => [p, open(p).length])),
    markup: [...Object.values(els), ...Object.values(els).flatMap(e => e.children)].map(e => e.innerHTML).join("\n"),
  });
  // La scheda del backtest: testo, markup e visibilità di ogni suo pezzo.
  const BT_IDS = ["metrics", "bt-params", "bt-period-note", "bt-execution", "bt-stops", "bt-pending", "bt-sample", "more-stats-body",
                  "trades", "trades-summary", "trades-more", "costs", "bt-run", "bt-mock", "bt-bot", "bt-bot-note", "bt-period-auto",
                  "metrics-more", "bt-bench-note", "bt-assumptions", "bt-assumptions-body", "bt-engine-used", "price-note", "price-wrap",
                  "trades-hint"];
  const bt = () => ({ ...Object.fromEntries(BT_IDS.map(id => [id, { text: el(id).textContent, html: el(id).innerHTML, hidden: !!el(id).hidden,
    busy: el(id).getAttribute("aria-disabled") === "true", expanded: el(id).getAttribute("aria-expanded"), cls: el(id).className }])),
    cardBusy: el("metrics").closest().getAttribute("aria-busy") });
  // Il modulo del backtest: valore di ogni campo e periodi non selezionabili.
  const FORM = { symbol: "bt-symbol", interval: "bt-interval", period: "bt-period", short_window: "bt-short", long_window: "bt-long",
                 initial_capital: "bt-capital", fee_bps: "bt-fee", slippage_bps: "bt-slippage", execution: "bt-exec",
                 position_size_pct: "bt-size", stop_loss_pct: "bt-stop", take_profit_pct: "bt-target", trailing_pct: "bt-trailing",
                 engine: "bt-engine", trade_quantity: "bt-qty" };
  const form = () => ({ ...Object.fromEntries(Object.entries(FORM).map(([k, id]) => [k, el(id).value])),
    disabled: el("bt-period").options.filter(o => o.disabled).map(o => o.value),
    options: Object.fromEntries(["bt-interval", "bt-period", "bt-exec"].map(id => [id, el(id).options.map(o => [o.value, o.textContent])])) });
  // Parametri della richiesta numero `nth` (tra tutte, anche quelle già chiuse) verso `part`.
  const query = (part, nth = -1) => { const c = calls.filter(c => c.url.includes(part)).at(nth);
    return c ? Object.fromEntries(new URL(c.url, "http://api.test").searchParams.entries()) : null; };
  const change = (id, value) => { el(id).value = value; (el(id).listeners.change || []).forEach(f => f({})); };
  const input = (id, value) => { el(id).value = value; (el(id).listeners.input || []).forEach(f => f({})); };
  // Campi del modulo segnati come sbagliati (aria-invalid).
  const invalid = () => Object.entries(FORM).filter(([, id]) => el(id).getAttribute("aria-invalid") === "true").map(([k]) => k);
  // Il grafico in pagina (l'ultimo non distrutto), letto dalla configurazione data a Chart.
  const chart = () => {
    const mine = charts.filter(c => c.canvas === el("chart")), live = mine.filter(c => !c.destroyed);
    if (!live.length) return { live: 0, made: mine.length };
    const c = live[live.length - 1].config, d = c.data.datasets[0], o = c.options, n = d.data.length;
    const each = (f) => Array.from({ length: n }, (_, i) => f(i));
    return { live: live.length, made: charts.length, labels: c.data.labels, equity: d.data, benchmark: c.data.datasets[1].data,
      radius: d.pointRadius, style: d.pointStyle, rotation: d.pointRotation, fill: d.pointBackgroundColor, border: d.pointBorderColor,
      line: each(i => i === 0 ? null : d.segment.borderColor({ p1DataIndex: i }) ?? "blu"),
      dash: each(i => i === 0 ? null : !!d.segment.borderDash({ p1DataIndex: i })),
      tips: each(i => o.plugins.tooltip.callbacks.afterBody([{ dataIndex: i }])),
      title: o.plugins.tooltip.callbacks.title ? o.plugins.tooltip.callbacks.title([{ label: c.data.labels[0] }]) : null,
      xTitle: o.scales.x.title || null,
      label: o.plugins.tooltip.callbacks.label({ dataset: { label: "Strategia SPY" }, parsed: { y: 9589.57 } }),
      tick: o.scales.y.ticks.callback(13000), aria: el("chart").getAttribute("aria-label") };
  };
  // Risponde al backtest partito all'apertura della pagina (o a quello appena chiesto) e ai costi.
  const backtested = async (body, status = 200) => {
    await respond("/api/backtest", status, body);
    if (status === 200 && open("/api/backtest/costs").length) await respond("/api/backtest/costs", 200, { rows: [], break_even_brackets: [] });
    return bt();
  };
  // Il grafico dei prezzi in pagina (l'ultimo non rimosso), dalla configurazione data al finto Lightweight Charts.
  const lwc = () => {
    const live = lwcCharts.filter(c => !c.removed);
    if (!live.length) return { live: 0, made: lwcCharts.length };
    const c = live[live.length - 1], by = (t) => c.series.filter(s => s.type === t);
    const candles = by("Candlestick")[0];
    return { live: live.length, made: lwcCharts.length, opts: c.opts, range: c.range, fitted: c.fitted, factors: c.factors,
      candles: candles ? candles.data : [], markers: candles ? candles.markers : null,
      priceLines: candles ? candles.priceLines.map(l => l.opts) : [],
      lines: by("Line").map(s => ({ title: s.opts.title, pane: s.pane, data: s.data })),
      area: by("Area").map(s => ({ title: s.opts.title, pane: s.pane, data: s.data, tick: s.opts.priceFormat.formatter(-12.345) })),
      aria: el("price-box").getAttribute("aria-label") };
  };
  // Il grafico del confronto nello storico (canvas#history-chart): i dataset come li riceve Chart.js.
  const historyChart = () => {
    const mine = charts.filter(c => c.canvas === el("history-chart")), live = mine.filter(c => !c.destroyed);
    if (!live.length) return { live: 0, made: mine.length };
    const c = live[live.length - 1].config;
    return { live: live.length, made: mine.length, type: c.type, labels: c.data.labels,
      datasets: c.data.datasets.map(d => ({ label: d.label, data: d.data, color: d.borderColor, dash: d.borderDash, spanGaps: d.spanGaps, radius: d.pointRadius })),
      aria: el("history-chart").getAttribute("aria-label"), tick: c.options.scales.y.ticks.callback(-1.5),
      tip: c.options.plugins.tooltip.callbacks.label({ dataset: { label: "Prova 1" }, parsed: { y: 2.346 } }) };
  };
  return { ctx, el, look, respond, fail, settle, open, net, bt, backtested, chart, lwc, form, query, change, input, invalid, memory, asked, calls,
    localMap, quota, historyChart,
    // Linee dei pivot rimaste su ogni grafico dei prezzi fatto finora (anche quelli tolti).
    pivotLinesLeft: () => lwcCharts.map(c => { const k = c.series.find(x => x.type === "Candlestick"); return k ? k.priceLines.length : 0; }),
    sentTo: (part) => calls.filter(c => c.url.includes(part)).length,
    timers: () => timers.map(t => t.ms),
    run: (code) => vm.runInContext(code, ctx),
    // Backtest chiesto dalla persona (pulsante «Esegui backtest»), con la sua risposta e i costi.
    userRun: async (body, status = 200) => { el("bt-run").click(); await settle(); return backtested(body, status); },
    tick: async () => { interval.f(); await settle(); },
    intervalMs: () => interval.ms,
    fireTimers: async () => { for (const t of timers.splice(0)) t.f(); await settle(); },
    // Solo i timer di `ms` millisecondi (per esempio il tempo per tentativo, non il limite complessivo).
    fireTimersOf: async (ms) => { const due = timers.filter(t => t.ms === ms);
      for (const t of due) timers.splice(timers.indexOf(t), 1);
      for (const t of due) t.f(); await settle(); },
    advance: (seconds) => { now += seconds * 1000; },
    isoAgo: (seconds) => new Date(now - seconds * 1000).toISOString(),
    click: async (id) => { el(id + "-note").querySelector("button").click(); await settle(); },
    emit: async (type, ev = {}) => { (winListeners[type] || []).forEach(f => f(ev)); await settle(); } };
}

const STATUS = (extra = {}) => ({ running: false, symbol: "SPY", strategy: "moving_average_crossover",
  params: { short_window: 20, long_window: 50, fee_bps: 5 }, data_source: "mock", data_interval: "1d", data_period: "2y",
  last_data_source_used: "mock", data: {}, loop_interval_seconds: 60, started_at: null, last_run_at: null, cycles: 3,
  last_signal: null, last_error: null, account: { broker: "paper", cash: 10000, equity: 10000, positions: {}, orders: [] }, ...extra });
const LOGS = (message = "primo") => [{ timestamp: "2026-11-28T10:00:00+00:00", level: "INFO", message }];
// Risposta di /api/backtest con la forma vera (presa dall'API con dati mock), accorciata.
const TRIP = (extra = {}) => ({ entry_time: "2025-05-21", exit_time: "2025-06-16", entry_price: 86.6046, exit_price: 83.1577,
  bars: 18, gross_pct: -3.98, net_pct: -4.076, pnl: -407.6, fees: 9.8, quantity: 115.409617, mae_pct: -7.844, mfe_pct: 0.4934,
  status: "closed", exit_reason: "signal", ...extra });
const BT = (metrics = {}, extra = {}) => ({
  metrics: { start: "2025-03-03", end: "2026-11-27", bars: 455, bars_per_year: 252, initial_capital: 10000.0,
    final_equity: 10106.37, total_return_pct: 1.06, cagr_pct: 0.59, annual_volatility_pct: 13.87, sharpe_ratio: 0.112,
    sortino_ratio: 0.161, max_drawdown_pct: -14.48, max_drawdown_duration_bars: 185, calmar_ratio: 0.041, exposure_pct: 49.01,
    buy_and_hold_return_pct: 13.96, num_trades: 9, round_trips: 4, sample_warning: true, open_trades: 1, win_rate_pct: 25.0,
    avg_win_pct: 5.49, avg_loss_pct: -3.11, avg_trade_pct: -0.96, profit_loss_ratio: 1.7622, profit_factor: 0.5874,
    max_consecutive_losses: 2, max_consecutive_wins: 1, expectancy_pct: -0.9639, accuracy_magnitude_pct: 37.0,
    accuracy_frequency_pct: 25.0, best_trade_pct: 5.49, worst_trade_pct: -4.2, fragility_ratio: 0.0, avg_holding_bars: 38.5,
    warmup_bars: 49, data_start: "2024-12-24", pending_order: null, open_missing_bars: 0, strategy: "moving_average_crossover",
    params: { short_window: 20, long_window: 50, initial_capital: 10000.0, fee_bps: 5.0, risk_free_rate: 0.0,
              execution: "next_open", slippage_bps: 0.0 },
    expectancy_ci95_pct: [-4.1361, 3.0976], win_rate_ci95_pct: [0.0, 75.0], ...metrics },
  equity_curve: [{ date: "2025-03-03", equity: 10000.0, benchmark: 10000.0, in_market: 0 },
                 { date: "2025-03-04", equity: 9882.91, benchmark: 9999.46, in_market: 1 },
                 { date: "2025-03-05", equity: 9892.4, benchmark: 9990.0, in_market: 0 },
                 { date: "2025-03-06", equity: 9892.4, benchmark: 9995.0, in_market: 0 }],
  trades: [{ date: "2025-03-04", side: "BUY", price: 86.6046 }, { date: "2025-03-05", side: "SELL", price: 83.1577 }],
  round_trips: [TRIP(), TRIP({ entry_time: "2025-11-18", exit_time: "2026-03-06", bars: 74, net_pct: 5.4905, pnl: 520.86 }),
                TRIP({ entry_time: "2026-08-25", exit_time: "2026-11-27", bars: 68, net_pct: 5.3806, pnl: 516.02, status: "open", exit_reason: null })],
  symbol: "SPY", interval: "1d", period: "2y", data_source: "mock", ...extra });

// Barre del grafico dei prezzi per una risposta: una per punto della curva, con OHLC e medie.
const BARS = (curve, base = 100) => curve.map((p, i) => ({ date: p.date, open: base + i, high: base + i + 2, low: base + i - 2,
  close: base + i + 1, sma_short: base + i, sma_long: base + i - 1 }));

// Catalogo delle strategie (giro 10, I21) nella forma di GET /api/strategies (web/report.strategies_response).
const SPEC = (name, label, type, min, max, def, extra = {}) => ({ name, label, type, min, max, min_open: false, max_open: false, default: def, ...extra });
const CATALOG = () => ({ default: "moving_average_crossover", strategies: [
  { name: "moving_average_crossover", label: "Incrocio di medie mobili (SMA)", description: "Long quando la media mobile semplice breve è sopra quella lunga, altrimenti in liquidità; il segnale alla chiusura di una candela diventa un ordine sulla candela dopo.",
    studies: ["holdout", "monte-carlo", "signal-study", "grid", "multi"],
    params: [SPEC("short_window", "SMA breve", "int", 1, 400, 20), SPEC("long_window", "SMA lunga", "int", 2, 500, 50)] },
  { name: "rsi_macd_fuzzy", label: "RSI + MACD + stocastico (regole fuzzy)", description: "Long-only: entra quando la forza delle regole Buy (RSI, istogramma MACD normalizzato e stocastico con appartenenze gaussiane) supera quella delle Sell di più della soglia, esce nel caso opposto; senza tutti gli indicatori validi mantiene lo stato.",
    studies: ["monte-carlo", "signal-study", "multi"],
    params: [SPEC("rsi_window", "RSI (candele)", "int", 2, 200, 14), SPEC("macd_fast", "MACD veloce", "int", 2, 200, 12),
             SPEC("macd_slow", "MACD lenta", "int", 2, 400, 26), SPEC("macd_signal", "Segnale MACD", "int", 2, 200, 9),
             SPEC("sto_k", "Stocastico %K (candele)", "int", 2, 200, 14), SPEC("sto_smooth", "Smussatura dello stocastico", "int", 1, 50, 3),
             SPEC("norm_window", "Normalizzazione MACD (candele)", "int", 2, 500, 50),
             SPEC("rsi_low", "RSI basso", "float", 0, 100, 30), SPEC("rsi_med", "RSI medio", "float", 0, 100, 50),
             SPEC("rsi_high", "RSI alto", "float", 0, 100, 70), SPEC("sto_low", "Stocastico basso", "float", 0, 100, 20),
             SPEC("sto_med", "Stocastico medio", "float", 0, 100, 50), SPEC("sto_high", "Stocastico alto", "float", 0, 100, 80),
             SPEC("sigma", "Ampiezza delle gaussiane (σ)", "float", 0, 10, 1, { min_open: true }),
             SPEC("threshold", "Soglia tra Buy e Sell", "float", 0, 1, 0.1, { max_open: true })] }] });

// Pagina aperta con il primo caricamento già riuscito. Il riquadro del consenso tecnico (giro 9) chiede /api/rating
// all'apertura: gli si risponde con un consenso vuoto, salvo `{ rating: "manual" }` (la risposta la dà la prova). Il
// catalogo delle strategie (giro 10) arriva con CATALOG(), salvo `{ strategies: "manual" }`.
async function loaded(options, status = STATUS(), logs = LOGS()) {
  const page = makePage(options);
  await page.settle();
  await page.respond("/api/status", 200, status);
  await page.respond("/api/logs", 200, logs);
  if (!(options && options.rating === "manual") && page.open("/api/rating").length)
    await page.respond("/api/rating", 200, { symbol: "SPY", evaluated_at: "2026-12-09T14:35:12", method: "", timeframes: {}, pivots: null });
  if (!(options && options.strategies === "manual") && page.open("/api/strategies").length)
    await page.respond("/api/strategies", 200, CATALOG());
  return page;
}

(async () => {
  const scenario = new Function("makePage", "loaded", "STATUS", "LOGS", "BT", "TRIP", "BARS", "CATALOG", `return (async () => { ${process.argv[3]} })();`);
  console.log(JSON.stringify(await scenario(makePage, loaded, STATUS, LOGS, BT, TRIP, BARS, CATALOG)));
})().catch(e => { console.error(e); process.exit(1); });
"""


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    """Esegue uno scenario (JavaScript) contro lo script vero della pagina e ne restituisce il JSON."""
    if shutil.which("node") is None:
        pytest.skip("node non installato")
    d = tmp_path_factory.mktemp("pagina")
    (d / "harness.js").write_text(HARNESS, encoding="utf-8")
    (d / "dashboard.js").write_text(SCRIPT, encoding="utf-8")
    values = dict(re.findall(r'<input id="([\w-]+)"[^>]*\bvalue="([^"]*)"', HTML))
    label = re.search(r'<canvas id="chart"[^>]*aria-label="([^"]*)"', HTML).group(1)
    hidden = re.findall(r'<\w+[^>]*\bid="([\w-]+)"[^>]*\shidden(?=[\s>])', HTML)   # elementi nascosti all'apertura
    (d / "defaults.json").write_text(json.dumps({"values": values, "attrs": {"chart": {"aria-label": label}}, "hidden": hidden}), encoding="utf-8")

    def run(scenario: str):
        out = subprocess.run(["node", str(d / "harness.js"), str(d / "dashboard.js"), scenario],
                             capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr[-3000:]
        return json.loads(out.stdout)

    return run


ALL_OK = {"status": "ok", "account": "ok", "logs": "ok"}


def test_page_first_load(page):
    u = page("const p = await loaded(); return p.look();")
    assert u["state"] == ALL_OK and u["shown"] == ALL_OK
    assert u["badge"] == "STOPPED" and "SPY" in u["status"] and "paper" in u["account"]
    assert "primo" in u["logs"] and all(n["hidden"] for n in u["note"].values())
    assert u["sent"]["/api/status"] == 1, "stato e account: una sola richiesta"


def test_page_logs_500_only_breaks_the_logs_section(page):
    u = page("""
      const p = await loaded();
      await p.tick();
      await p.respond("/api/status", 200, STATUS({ cycles: 4 }));
      await p.respond("/api/logs", 500, { detail: "guasto di prova" });
      return p.look();
    """)
    assert u["state"] == {"status": "ok", "account": "ok", "logs": "error"} and u["shown"] == u["state"]
    assert "4" in u["status"], "lo stato deve aggiornarsi lo stesso"
    assert "primo" in u["logs"], "i log caricati prima restano visibili"
    n = u["note"]["logs"]
    assert n["alert"] == "Log: caricamento non riuscito (errore 500: guasto di prova)."
    assert n["button"] == "Riprova" and not n["disabled"] and "Dati mostrati" in n["text"]
    assert u["note"]["status"]["hidden"] and u["note"]["account"]["hidden"]
    assert u["badge"] == "STOPPED"


def test_page_retry_reloads_only_its_section_and_moves_focus(page):
    before, during, after = page("""
      const p = await loaded();
      await p.tick();
      await p.respond("/api/status", 200, STATUS());
      await p.respond("/api/logs", 500, {});
      const before = p.look();
      await p.click("logs");
      const during = p.look();
      await p.respond("/api/logs", 200, LOGS("secondo"));
      return [before, during, p.look()];
    """)
    assert during["sent"]["/api/logs"] == before["sent"]["/api/logs"] + 1, "«Riprova» deve ricaricare i log"
    assert during["sent"]["/api/status"] == before["sent"]["/api/status"], "…e solo quelli"
    assert during["note"]["logs"]["button"] == "Riprovo…" and during["note"]["logs"]["disabled"]
    assert after["state"] == ALL_OK and "secondo" in after["logs"] and after["note"]["logs"]["hidden"]
    assert after["focus"] == "logs", "sparito il pulsante, il fuoco va sul contenuto della sezione"


def test_page_retry_of_status_reloads_status_and_account_with_one_request(page):
    before, during, after = page("""
      const p = await loaded();
      await p.tick();
      await p.respond("/api/status", 500, {});
      await p.respond("/api/logs", 200, LOGS());
      const before = p.look();
      await p.click("account");
      const during = p.look();
      await p.respond("/api/status", 200, STATUS());
      return [before, during, p.look()];
    """)
    assert before["state"] == {"status": "error", "account": "error", "logs": "ok"}
    assert during["sent"]["/api/status"] == before["sent"]["/api/status"] + 1
    assert during["sent"]["/api/logs"] == before["sent"]["/api/logs"]
    assert after["state"] == ALL_OK and after["focus"] == "account"


def test_page_failed_retry_keeps_the_button_usable_and_focused(page):
    u = page("""
      const p = await loaded();
      await p.tick();
      await p.respond("/api/status", 200, STATUS());
      await p.respond("/api/logs", 500, {});
      p.el("logs-note").querySelector("button").focus();
      await p.click("logs");
      await p.fail("/api/logs");          // stavolta l'errore è un altro: l'avviso viene riscritto
      return p.look();
    """)
    n = u["note"]["logs"]
    assert u["state"]["logs"] == "error" and "non raggiungibili" in n["alert"]
    assert n["button"] == "Riprova" and not n["disabled"]
    assert u["focus"] == "", "il fuoco resta sul pulsante (quello nuovo, senza id)"


def test_page_periodic_refresh_does_not_touch_the_retry_button(page):
    u = page("""
      const p = await loaded();
      await p.tick();
      await p.respond("/api/status", 200, STATUS());
      await p.respond("/api/logs", 500, {});
      await p.tick();                      // giro periodico: richiesta in corso
      const during = p.look();
      await p.respond("/api/status", 200, STATUS());
      await p.respond("/api/logs", 500, {});
      return [during, p.look()];
    """)
    for moment in u:
        n = moment["note"]["logs"]
        assert n["button"] == "Riprova" and not n["disabled"], n
        assert moment["shown"]["logs"] == "error", "la sezione in errore non deve lampeggiare a ogni giro"


def test_page_old_response_does_not_overwrite_a_newer_one(page):
    new_first, meanwhile, old_first = page("""
      const out = [];
      for (const newFirst of [true, false]) {
        const p = await loaded();
        await p.tick();                                   // richiesta A (periodica), ancora aperta
        await p.respond("/api/status", 200, STATUS());
        p.run("loadLogs(true)");                          // richiesta B, partita dopo («Riprova»)
        await p.settle();
        if (newFirst) { await p.respond("/api/logs", 200, LOGS("nuovo"), { nth: 1 }); await p.respond("/api/logs", 200, LOGS("vecchio")); }
        else { await p.respond("/api/logs", 200, LOGS("vecchio")); out.push(p.look()); await p.respond("/api/logs", 200, LOGS("nuovo")); }
        out.push(p.look());
      }
      return out;
    """)
    assert "vecchio" in meanwhile["logs"], "in attesa della più recente, una risposta buona si mostra"
    assert "nuovo" in new_first["logs"] and "vecchio" not in new_first["logs"]
    assert "nuovo" in old_first["logs"] and "vecchio" not in old_first["logs"]
    assert new_first["state"] == ALL_OK and old_first["state"] == ALL_OK


def test_page_old_error_does_not_overwrite_a_newer_success(page):
    u = page("""
      const p = await loaded();
      await p.tick();
      await p.respond("/api/status", 200, STATUS());
      p.run("loadLogs(true)"); await p.settle();
      await p.respond("/api/logs", 200, LOGS("nuovo"), { nth: 1 });
      await p.respond("/api/logs", 500, {});
      return p.look();
    """)
    assert u["state"]["logs"] == "ok" and "nuovo" in u["logs"] and u["note"]["logs"]["hidden"]


def test_page_server_slower_than_the_refresh_interval_still_loads(page):
    # La regressione trovata da QA: ogni giro periodico scartava la risposta del precedente e
    # la sezione restava su «Caricamento…» per sempre.
    first, waiting, done, later = page("""
      const p = makePage();
      await p.settle();
      const first = p.look();
      for (let i = 0; i < 3; i++) await p.tick();        // tre giri prima che il server risponda
      const waiting = p.look();
      await p.respond("/api/status", 200, STATUS());
      await p.respond("/api/logs", 200, LOGS());
      const done = p.look();
      await p.tick();                                    // ora che ha finito, il giro dopo riparte
      return [first, waiting, done, p.look()];
    """)
    assert first["state"] == {"status": "loading", "account": "loading", "logs": "loading"}
    assert waiting["sent"]["/api/status"] == 1 and waiting["sent"]["/api/logs"] == 1, \
        "con una richiesta in corso il giro periodico non ne avvia un'altra"
    assert done["state"] == ALL_OK and done["shown"] == ALL_OK and "primo" in done["logs"]
    assert later["sent"]["/api/status"] == 2 and later["sent"]["/api/logs"] == 2


def test_page_slow_server_after_the_first_load_keeps_updating(page):
    u = page("""
      const p = await loaded();
      await p.tick(); await p.tick(); await p.tick();
      await p.respond("/api/status", 200, STATUS({ cycles: 77, running: true, started_at: p.isoAgo(5) }));
      await p.respond("/api/logs", 200, LOGS("fresco"));
      return p.look();
    """)
    assert u["state"] == ALL_OK and "77" in u["status"] and u["badge"] == "RUNNING" and "fresco" in u["logs"]


def test_page_request_that_never_answers_becomes_an_error_with_retry(page):
    waiting, timed_out, again = page("""
      const p = makePage();
      await p.settle();
      await p.tick();
      const waiting = p.look();
      await p.fireTimers();                              // scade il tempo massimo delle richieste
      const timedOut = p.look();
      await p.tick();
      return [waiting, timedOut, p.look()];
    """)
    assert set(waiting["state"].values()) == {"loading"}
    assert timed_out["state"] == {"status": "error", "account": "error", "logs": "error"}
    assert timed_out["shown"] == timed_out["state"]
    for n in timed_out["note"].values():
        assert "nessuna risposta entro" in n["alert"] and n["button"] == "Riprova", n
    assert timed_out["badge"] == "—" and timed_out["logs"] == "—"
    assert again["sent"]["/api/status"] == 2, "dopo il timeout il giro periodico riprova"


def test_page_status_error_resets_the_badge_and_hides_the_late_banner(page):
    late, broken = page("""
      const p = makePage();
      await p.settle();
      await p.respond("/api/status", 200, STATUS({ running: true, started_at: p.isoAgo(9000), last_run_at: p.isoAgo(600) }));
      await p.respond("/api/logs", 200, LOGS());
      const late = p.look();
      await p.tick();
      await p.respond("/api/status", 500, {});
      await p.respond("/api/logs", 200, LOGS());
      return [late, p.look()];
    """)
    assert late["badge"] == "IN RITARDO" and late["state"]["status"] == "stale" and "3 minuti" in late["stale"]
    assert not late["note"]["status"]["alert"], "dati vecchi: avviso, non errore"
    assert broken["state"] == {"status": "error", "account": "error", "logs": "ok"}
    assert broken["badge"] == "—" and broken["badgeClass"] == "badge off"
    assert broken["stale"] == "", "senza stato non si può dire «in ritardo»: il banner giallo va nascosto"


def test_page_lateness_is_rechecked_while_no_answer_arrives(page):
    fresh, later = page("""
      const p = makePage();
      await p.settle();
      await p.respond("/api/status", 200, STATUS({ running: true, started_at: p.isoAgo(9000), last_run_at: p.isoAgo(20) }));
      await p.respond("/api/logs", 200, LOGS());
      const fresh = p.look();
      p.advance(300);                                    // passano 5 minuti, il server non risponde
      await p.tick();
      return [fresh, p.look()];
    """)
    assert fresh["badge"] == "RUNNING" and fresh["stale"] == ""
    assert later["open"]["/api/status"] == 1
    assert later["badge"] == "IN RITARDO" and "in ritardo" in later["stale"].lower()


def test_page_server_fields_are_never_inserted_as_markup(page):
    evil = '<img src=x onerror="alert(1)">'
    u = page("""
      const evil = '<img src=x onerror="alert(1)">';
      const p = makePage();
      await p.settle();
      await p.respond("/api/status", 200, STATUS({ symbol: evil, strategy: evil, last_error: evil, data_source: evil,
        last_run_at: '"><img src=x onerror=alert(2)>', schedule: evil,
        account: { broker: evil, cash: evil, positions: { [evil]: 1 }, orders: [] } }));
      await p.respond("/api/logs", 200, LOGS(evil));
      const first = p.look();
      await p.tick();
      await p.respond("/api/status", 500, { detail: evil });
      await p.respond("/api/logs", 500, { detail: evil });
      return [first, p.look()];
    """)
    for moment in u:
        assert "<img" not in moment["markup"], moment["markup"]
    assert "&lt;img" in u[0]["statusHtml"]
    assert evil in u[0]["logs"], "nei log il testo resta testo"
    assert evil in u[1]["note"]["logs"]["alert"], "anche nell'avviso d'errore"


def test_page_error_messages_say_what_really_happened(page):
    u = page("""
      const out = {};
      let p = await loaded({ online: false });           // il browser si crede offline, ma il server risponde 500
      await p.tick();
      await p.respond("/api/status", 500, { detail: "guasto" });
      await p.respond("/api/logs", 500, null, { json: false });      // pagina d'errore HTML di un proxy
      out.offline500 = p.look();

      p = await loaded({ online: false });
      await p.tick(); await p.fail("/api/status"); await p.fail("/api/logs");
      out.offline = p.look();

      p = await loaded();
      await p.tick(); await p.fail("/api/status"); await p.fail("/api/logs");
      out.network = p.look();

      p = await loaded();
      await p.tick();
      await p.respond("/api/status", 200, { running: true });          // manca params
      await p.respond("/api/logs", 200, { detail: "non è una lista" });
      out.shape = p.look();

      p = await loaded();
      await p.tick();
      await p.respond("/api/status", 200, null, { json: false });
      await p.respond("/api/logs", 200, [{ level: "INFO" }]);         // riga senza timestamp
      out.unreadable = p.look();
      return out;
    """)
    a = u["offline500"]["note"]
    assert a["status"]["alert"] == "Stato del bot: caricamento non riuscito (errore 500: guasto)."
    assert a["logs"]["alert"] == "Log: caricamento non riuscito (errore 500)."
    assert all("sei offline" in n["alert"] for n in u["offline"]["note"].values())
    assert all("rete o server non raggiungibili" in n["alert"] for n in u["network"]["note"].values())
    for case in ("shape", "unreadable"):
        notes = u[case]["note"]
        assert notes["status"]["alert"] == "Stato del bot: caricamento non riuscito (risposta non valida).", notes
        assert notes["logs"]["alert"] == "Log: caricamento non riuscito (risposta non valida).", notes
        assert "primo" in u[case]["logs"], "restano i log di prima"
    assert u["shape"]["state"]["account"] == "ok", "l'account non dipende dai campi dello stato"


def test_page_static_site_reads_state_files_with_the_same_care(page):
    u = page("""
      const out = {};
      let p = makePage({ staticSite: true });
      await p.settle();
      await p.respond("state/status.json", 404, null, { json: false });
      await p.respond("state/logs.json", 404, null, { json: false });
      out.empty = p.look();
      out.interval = p.intervalMs();

      p = makePage({ staticSite: true });
      await p.settle();
      await p.respond("state/status.json", 200, null, { json: false });   // file troncato
      await p.respond("state/logs.json", 200, { not: "a list" });
      out.broken = p.look();

      p = makePage({ staticSite: true });
      await p.settle();
      await p.respond("state/status.json", 200, STATUS());
      await p.respond("state/logs.json", 200, null, { json: false });     // anche i log troncati
      out.cut = p.look();

      p = makePage({ staticSite: true });
      await p.settle();
      await p.respond("state/status.json", 503, null, { json: false });
      await p.fireTimers();                                              // i log non arrivano mai
      out.down = p.look();
      return out;
    """)
    assert u["interval"] == 60000
    assert u["empty"]["badge"] == "IN ATTESA" and u["empty"]["logs"] == "Nessun log"
    assert u["empty"]["state"] == ALL_OK
    for n in (u["broken"]["note"]["status"], u["broken"]["note"]["logs"], u["cut"]["note"]["logs"]):
        assert "risposta non valida" in n["alert"] and n["button"] == "Riprova", n
    assert "errore 503)." in u["down"]["note"]["status"]["alert"]
    assert "nessuna risposta entro" in u["down"]["note"]["logs"]["alert"]


def test_page_failed_command_message_goes_away_when_data_comes_back(page):
    failed, still, cleared, online = page("""
      const p = await loaded();
      p.run('control("start")'); await p.settle();
      await p.fail("/api/bot/start");
      await p.fail("/api/status"); await p.fail("/api/logs");
      const failed = p.look();
      await p.tick(); await p.fail("/api/status"); await p.fail("/api/logs");
      const still = p.look();
      await p.tick();
      await p.respond("/api/status", 200, STATUS()); await p.respond("/api/logs", 200, LOGS());
      const cleared = p.look();

      const q = await loaded({ online: false });
      q.run('control("stop")'); await q.settle();
      await q.fail("/api/bot/stop"); await q.fail("/api/status"); await q.fail("/api/logs");
      q.net.online = true;
      await q.emit("online");
      const online = q.look();
      return [failed, still, cleared, online];
    """)
    assert failed["msg"].startswith("Avvia: Comando non inviato (rete o server non raggiungibili)")
    assert "Comando non inviato" in still["msg"], "finché i dati non tornano il messaggio resta"
    assert cleared["msg"] == "" and cleared["state"] == ALL_OK
    assert online["msg"] == "" and online["offline"] == ""
    assert online["open"]["/api/status"] == 1, "tornata la rete parte subito un caricamento"


def test_page_command_result_is_not_wiped_by_the_next_refresh(page):
    u = page("""
      const p = await loaded();
      p.run('control("start")'); await p.settle();
      await p.respond("/api/bot/start", 401, { detail: "API key mancante o non valida" });
      await p.respond("/api/status", 200, STATUS()); await p.respond("/api/logs", 200, LOGS());
      await p.tick();
      await p.respond("/api/status", 200, STATUS()); await p.respond("/api/logs", 200, LOGS());
      return p.look();
    """)
    assert u["msg"] == "Avvia: Errore 401: API key mancante o non valida"


def test_page_offline_banner(page):
    off, back = page("""
      const p = await loaded();
      p.net.online = false; await p.emit("offline");
      const off = p.look();
      p.net.online = true; await p.emit("online");
      return [off, p.look()];
    """)
    assert "offline" in off["offline"].lower()
    assert back["offline"] == "" and back["sent"]["/api/status"] == off["sent"]["/api/status"] + 1


# ----------------------------------------- Più server: VM Oracle e riserva su Render
# config.js in modalità VM elenca prima la VM e poi Render (che dorme): la pagina passa a Render solo se la VM
# è giù davvero (anche /health), torna alla VM quando Render la vede di nuovo su, e i comandi vanno solo al
# server in uso. Indirizzi finti: nessun IP.
TWO = ('const APIS = [{ url: "https://vm.test", name: "VM Oracle", sleeps: false }, '
       '{ url: "https://render.test", name: "Render", sleeps: true }];\n')
# Prima apertura con la VM giù: stato e log falliscono sulla VM, /health pure; poi risponde Render.
VM_DOWN = TWO + """
  const p = makePage({ apis: APIS });
  await p.settle();
  await p.fail("vm.test/api/status"); await p.fail("vm.test/health");
  await p.fail("vm.test/api/logs"); await p.fail("vm.test/health");
  const waking = p.el("server").textContent;
"""
STANDBY = {"active": True, "primary_ok": False, "checks": 5, "takes": 1, "releases": 0}


@needs_node
def test_standby_text():
    assert run_js("""[standbyText(undefined), standbyText(null), standbyText("x"),
      standbyText({ active: true, primary_ok: false }), standbyText({ active: false, primary_ok: true }),
      standbyText({ active: false, primary_ok: false }), standbyText({ active: false })]""") == [
        None, None, None, "bot su questo server di riserva: la VM non risponde", "riserva in attesa: il bot è sulla VM",
        # Revisione del merge (punto 4): la VM non risponde ma la staffetta non ha ancora preso il bot.
        "riserva in attesa: la VM non risponde, il bot parte qui dopo pochi minuti", "riserva in attesa: il bot è sulla VM"]


def test_page_two_servers_move_to_render_when_the_vm_is_down(page):
    u = page(VM_DOWN + f"""
      await p.respond("render.test/api/status", 200, STATUS({{ standby: {json.dumps(STANDBY)} }}));
      await p.respond("render.test/api/logs", 200, LOGS());
      return {{ ...p.look(), waking, server: p.el("server").textContent, serverHidden: p.el("server").hidden,
               serverClass: p.el("server").className, idx: p.run("apiIdx") }};
    """)
    assert u["state"] == ALL_OK and u["idx"] == 1
    assert u["waking"].startswith("Sveglio Render")
    assert u["server"] == "Server di riserva (Render): la VM non risponde" and not u["serverHidden"]
    assert "backup" in u["serverClass"]
    assert "Staffetta" in u["status"] and "bot su questo server di riserva: la VM non risponde" in u["status"]
    assert "conto paper di Render, separato da quello della VM" in u["account"]


def test_page_goes_back_to_the_vm_as_soon_as_render_sees_it(page):
    u = page(VM_DOWN + f"""
      await p.respond("render.test/api/logs", 200, LOGS());
      await p.respond("render.test/api/status", 200, STATUS({{ standby: {json.dumps({**STANDBY, "active": False, "primary_ok": True})} }}));
      await p.respond("vm.test/health", 200, {{ status: "ok" }});
      await p.respond("vm.test/api/status", 200, STATUS());
      return {{ ...p.look(), server: p.el("server").textContent, idx: p.run("apiIdx") }};
    """)
    assert u["idx"] == 0 and u["server"] == "Server: VM Oracle"
    assert u["state"]["status"] == "ok" and "Staffetta" not in u["status"]
    assert "conto paper di Render" not in u["account"]


def test_page_vm_seen_by_render_but_not_by_the_browser_is_retried_once_a_minute(page):
    # Render vede la VM su (primary_ok) ma dal browser la VM non si raggiunge: la pagina resta su Render e
    # riprova la VM al più una volta ogni 60 s, non a ogni aggiornamento (10 s più 12 s di attesa di /health).
    up = json.dumps({**STANDBY, "active": False, "primary_ok": True})
    u = page(VM_DOWN + f"""
      const round = async () => {{
        await p.respond("render.test/api/status", 200, STATUS({{ standby: {up} }}));
        if (p.open("vm.test/health").length) await p.fail("vm.test/health");
        await p.respond("render.test/api/logs", 200, LOGS());
        return p.sentTo("vm.test/health");
      }};
      const first = await round();
      p.advance(10); await p.tick(); const after10 = await round();
      p.advance(40); await p.tick(); const after50 = await round();
      p.advance(15); await p.tick(); const after65 = await round();
      return {{ first, after10, after50, after65, idx: p.run("apiIdx") }};
    """)
    assert u["after10"] == u["first"] and u["after50"] == u["first"]
    assert u["after65"] == u["first"] + 1 and u["idx"] == 1


def test_page_reserve_waiting_says_whether_the_vm_answers(page):
    # Render risponde ma la sua staffetta non ha ancora preso il bot: la riga dice che la riserva aspetta e, se
    # nemmeno Render vede la VM (primary_ok false), che il bot partirà lì tra poco (non «il bot è sulla VM»).
    down, up = page(VM_DOWN + f"""
      await p.respond("render.test/api/status", 200, STATUS({{ standby: {json.dumps({**STANDBY, "active": False})} }}));
      const down = {{ ...p.look(), idx: p.run("apiIdx") }};
      await p.respond("render.test/api/logs", 200, LOGS());
      p.advance(10); await p.tick();
      await p.respond("render.test/api/status", 200, STATUS({{ standby: {json.dumps({**STANDBY, "active": False, "primary_ok": None})} }}));
      return [down, p.look()];
    """)
    assert down["idx"] == 1 and "riserva in attesa: la VM non risponde, il bot parte qui dopo pochi minuti" in down["status"]
    assert "il bot è sulla VM" not in down["status"]
    assert "riserva in attesa: il bot è sulla VM" in up["status"]


def test_page_command_goes_only_to_the_server_in_use(page):
    u = page(VM_DOWN + """
      await p.respond("render.test/api/status", 200, STATUS({ standby: { active: true, primary_ok: false } }));
      await p.respond("render.test/api/logs", 200, LOGS());
      p.run('control("start")'); await p.settle();
      await p.fail("/api/bot/start");
      return { ...p.look(), urls: p.calls.filter(c => c.url.includes("/api/bot/")).map(c => [c.url, c.opts.method]) };
    """)
    assert u["urls"] == [["https://render.test/api/bot/start", "POST"]]
    assert u["msg"].startswith("Avvia: Comando non inviato")


def test_page_503_with_the_vm_alive_does_not_change_server(page):
    # Uno studio occupato (503 con Retry-After) è un errore della richiesta, non un guasto della VM.
    u = page(TWO + """
      const p = makePage({ apis: APIS });
      await p.settle();
      const study = p.run('apiGet("/api/backtest/walk-forward", new URLSearchParams({ symbol: "SPY" }), 120000)');
      await p.settle();
      await p.respond("vm.test/api/backtest/walk-forward", 503, { detail: "Un altro studio è in corso" });
      await p.respond("vm.test/health", 200, { status: "ok" });
      const r = await study;
      return { r, idx: p.run("apiIdx"), render: p.sentTo("render.test") };
    """)
    assert u["r"]["status"] == 503 and u["idx"] == 0 and u["render"] == 0


def test_page_backtest_moves_to_render_when_the_vm_hangs_and_its_health_fails(page):
    # La VM resta appesa sul backtest: scade il tentativo (120 s), /health della VM fallisce, risponde Render.
    # Il limite complessivo del backtest (e di request) deve lasciare il tempo al passaggio: il risultato di
    # Render compare senza errore. Prima scadeva insieme al tentativo sulla VM.
    u = page(TWO + """
      const p = makePage({ apis: APIS });
      await p.settle();
      await p.respond("vm.test/api/status", 200, STATUS()); await p.respond("vm.test/api/logs", 200, LOGS());
      const limits = p.timers();
      await p.fireTimersOf(120000);
      await p.fail("vm.test/health");
      await p.respond("render.test/api/backtest?", 200, BT());
      if (p.open("render.test/api/backtest/costs").length)
        await p.respond("render.test/api/backtest/costs", 200, { rows: [], break_even_brackets: [] });
      return { limits, bt: p.bt(), idx: p.run("apiIdx"), left: p.timers() };
    """)
    assert 120000 in u["limits"] and 120000 + 2 * 12000 + 150000 in u["limits"]
    assert u["idx"] == 1
    assert "Errore" not in u["bt"]["metrics"]["text"] and "Rendimento" in u["bt"]["metrics"]["text"], u["bt"]["metrics"]
    assert "periodo" in u["bt"]["bt-params"]["text"]


def test_page_two_servers_body_that_never_ends_becomes_an_error(page):
    # Con più server il tempo per tentativo copre solo l'arrivo della risposta: se il corpo non finisce mai
    # di arrivare, il limite complessivo di request() porta comunque la sezione in errore con «Riprova».
    u = page(TWO + """
      const p = makePage({ apis: APIS });
      await p.settle();
      const call = p.open("vm.test/api/status")[0];
      call.done = true;
      call.resolve({ ok: true, status: 200, json: () => new Promise(() => {}) });
      await p.settle();
      await p.respond("vm.test/api/logs", 200, LOGS());
      const limits = p.timers();
      await p.fireTimersOf(15000 + 2 * 12000 + 150000);
      return { ...p.look(), limits };
    """)
    assert 15000 + 2 * 12000 + 150000 in u["limits"]
    assert u["state"]["status"] == "error" and "nessuna risposta entro 189 secondi" in u["note"]["status"]["text"]


def test_page_one_server_backtest_limit_is_unchanged(page):
    u = page("""
      const p = makePage();
      await p.settle();
      return { limits: p.timers(), sent: p.sentTo("/api/backtest") };
    """)
    assert u["sent"] == 1 and max(u["limits"]) == 120000


def test_page_two_servers_time_each_attempt_and_a_timeout_with_the_vm_alive_stays(page):
    u = page(TWO + """
      const p = makePage({ apis: APIS });
      await p.settle();
      const first = p.timers();
      await p.fireTimersOf(15000);   // il tempo per tentativo delle sezioni, non il limite complessivo
      const health = p.timers();
      await p.respond("vm.test/health", 200, { status: "ok" });
      await p.respond("vm.test/health", 200, { status: "ok" });
      return { ...p.look(), first, health, idx: p.run("apiIdx"), render: p.sentTo("render.test") };
    """)
    # sezioni: 15 s per tentativo sulla VM; backtest: 120 s; /health: 12 s
    assert 15000 in u["first"] and 120000 in u["first"] and 12000 in u["health"]
    assert u["idx"] == 0 and u["render"] == 0
    assert u["state"]["status"] == "error" and "nessuna risposta entro 15 secondi" in u["note"]["status"]["text"]


def test_page_one_server_keeps_the_section_time_and_never_checks_health(page):
    # Con un solo server la richiesta parte subito, nello stesso giro (come prima dei più server: lo
    # smoke dei backtest fuori ordine conta le fetch appena dopo backtest()).
    u = page("""
      const p = makePage();
      const now = p.sentTo("/api/status");
      await p.settle();
      const sent = p.calls.find(c => c.url.includes("/api/status"));
      await p.fail("/api/status");
      return { ...p.look(), now, signal: !!sent.opts.signal, health: p.sentTo("/health"), server: p.el("server").hidden };
    """)
    assert u["now"] == 1 and u["signal"] and u["health"] == 0 and u["server"] is True
    assert u["state"]["status"] == "error"


def test_page_static_site_never_asks_a_server(page):
    u = page("""
      const p = makePage({ staticSite: true });
      await p.settle();
      return { health: p.sentTo("/health"), api: p.sentTo("/api/"), server: p.el("server").hidden };
    """)
    assert u == {"health": 0, "api": 0, "server": True}


def test_page_retry_does_not_steal_focus_from_where_the_user_went(page):
    ok, failed = page("""
      const out = [];
      for (const good of [true, false]) {
        const p = await loaded();
        await p.tick();
        await p.respond("/api/status", 200, STATUS());
        await p.respond("/api/logs", 500, {});
        await p.click("logs");
        p.el("bt-symbol").focus();                        // nell'attesa la persona va su un campo del backtest
        if (good) await p.respond("/api/logs", 200, LOGS("secondo")); else await p.fail("/api/logs");
        out.push(p.look());
      }
      return out;
    """)
    assert ok["state"]["logs"] == "ok" and ok["focus"] == "bt-symbol"
    assert failed["state"]["logs"] == "error" and failed["focus"] == "bt-symbol"
    assert failed["note"]["logs"]["button"] == "Riprova" and not failed["note"]["logs"]["disabled"]


def test_page_periodic_refresh_keeps_the_open_date_tooltip(page):
    # La data completa si apre con il fuoco (Tab, tocco): il giro periodico non deve rifare
    # gli elementi a ogni passaggio e, quando il testo cambia, il fuoco torna sulla stessa data.
    first, same, changed = page("""
      const p = makePage();
      await p.settle();
      const at = p.isoAgo(30);
      const status = () => STATUS({ last_run_at: at });
      await p.respond("/api/status", 200, status());
      await p.respond("/api/logs", 200, LOGS());
      p.el("status").querySelectorAll("time.ago")[0].focus();
      const first = p.look();
      await p.tick();
      await p.respond("/api/status", 200, status()); await p.respond("/api/logs", 200, LOGS());
      const same = p.look();
      p.advance(120);                                     // «pochi secondi fa» diventa «2 minuti fa»
      await p.tick();
      await p.respond("/api/status", 200, status()); await p.respond("/api/logs", 200, LOGS());
      return [first, same, p.look(), at];
    """)[:3]
    assert first["focusTime"] and "pochi secondi fa" in first["status"]
    assert same["writes"] == first["writes"], "stessi dati: la sezione non va riscritta"
    assert same["focusTime"] == first["focusTime"]
    assert "2 minuti fa" in changed["status"] and changed["writes"]["status"] == first["writes"]["status"] + 1
    assert changed["focusTime"] == first["focusTime"], "il fuoco torna sulla stessa data"


def test_page_retry_does_not_wait_for_the_periodic_request(page):
    # «Riprova» ha la precedenza: con una richiesta del giro periodico ancora appesa il clic
    # ne avvia subito una sua, e la sua risposta basta a chiudere l'errore.
    before, during, after = page("""
      const p = await loaded();
      await p.tick();
      await p.respond("/api/status", 200, STATUS());
      await p.respond("/api/logs", 500, {});
      await p.tick();                                     // giro periodico: /api/logs resta appesa
      await p.respond("/api/status", 200, STATUS());
      const before = p.look();
      await p.click("logs");
      const during = p.look();
      await p.respond("/api/logs", 200, LOGS("dal clic"), { nth: 1 });
      return [before, during, p.look()];
    """)
    assert before["open"]["/api/logs"] == 1
    assert during["sent"]["/api/logs"] == before["sent"]["/api/logs"] + 1 and during["open"]["/api/logs"] == 2
    assert after["state"]["logs"] == "ok" and "dal clic" in after["logs"] and after["focus"] == "logs"


# ------------------------------------------------- Scheda del backtest (Piano 2, 4, 6, 33, 35)
BT_PARTS = ("bt-mock", "bt-bot-note", "metrics", "bt-params", "bt-period-note", "bt-execution", "bt-stops", "bt-pending", "bt-sample", "more-stats-body",
            "trades", "trades-summary", "trades-more", "costs", "bt-run")
ROOT = Path(__file__).resolve().parent.parent


def stat(view: dict, field: str) -> str:
    """Markup della casella di «Altre statistiche» che mostra `field` (nome del campo dell'API)."""
    m = re.search(rf'<div class="stat[^"]*" data-field="{field}">.*?</div>', view["more-stats-body"]["html"], re.S)
    assert m, f"{field} non è tra le altre statistiche: {view['more-stats-body']['html']}"
    return m.group(0)


def text_of(markup: str) -> str:
    return re.sub(r"<[^>]*>", " ", markup)


TILE = re.compile(r'<div class="metric"( data-more="1")?( hidden)?><small>(.*?)</small><b>(.*?)</b>(?:<small>(.*?)</small>)?'
                  r'(?:<span class="vs (\w+)">(.*?)</span>)?</div>')


def tiles(view: dict) -> dict:
    """Le metriche (anche quelle dietro «Mostra altre»): etichetta → [valore, testo sotto il valore]."""
    found = TILE.findall(view["metrics"]["html"])
    assert len(found) == view["metrics"]["html"].count('class="metric"')
    return {label: [value, extra] for _, _, label, value, extra, _, _ in found}


def badges(view: dict) -> dict:
    """Confronto con il Buy & Hold sotto le metriche (Piano 51): etichetta → [tipo, testo]; solo quelle che lo hanno."""
    return {label: [kind, text] for _, _, label, _, _, kind, text in TILE.findall(view["metrics"]["html"]) if kind}


def folded_tiles(view: dict) -> list:
    """Etichette delle metriche dietro «Mostra altre N metriche» (data-more), e se sono nascoste."""
    return [(label, bool(hidden)) for more, hidden, label, *_ in TILE.findall(view["metrics"]["html"]) if more]


def trade_rows(view: dict) -> list[list[str]]:
    body = re.search(r"<tbody>.*?</tbody>", view["trades"]["html"], re.S).group(0)
    return re.findall(r"<tr[^>]*>.*?</tr>", body, re.S)


def cells(row: str) -> list[str]:
    return [text_of(c).strip() for c in re.findall(r"<td[^>]*>.*?</td>", row)]


def test_backtest_card_has_the_new_places_once():
    for element_id in ("bt-params", "bt-period-note", "bt-execution", "bt-pending", "bt-sample", "more-stats",
                       "more-stats-body", "trades", "trades-summary", "trades-more", "bt-run"):
        assert HTML.count(f'id="{element_id}"') == 1, element_id
    # «Altre statistiche» si richiude da sola: <details>, non un'invenzione con JavaScript.
    assert re.search(r'<details id="more-stats"[^>]*>\s*<summary>Altre statistiche</summary>', HTML)
    # Le tabelle scorrono dentro il loro riquadro (a 390 px non deve scorrere la pagina) e il
    # riquadro si raggiunge da tastiera, con un nome per chi usa uno screen reader.
    for box in ("trades", "costs"):
        tag = re.search(rf'<div id="{box}"[^>]*>', HTML).group(0)
        assert 'class="scroll"' in tag and 'tabindex="0"' in tag and 'role="region"' in tag and "aria-label=" in tag, tag
    assert re.search(r"\.scroll\s*\{[^}]*overflow-x:\s*auto", HTML)
    # «Mostra tutti» dice cosa comanda; il grafico ha un nome. Si annuncia una riga breve
    # («Risultati per…» o l'errore), sempre in pagina, non tutte le metriche.
    assert re.search(r'<button id="trades-more"[^>]*aria-controls="trades"', HTML)
    assert "aria-live" not in re.search(r'<div[^>]*id="metrics"[^>]*>', HTML).group(0)
    row = re.search(r'<div[^>]*id="bt-params"[^>]*>', HTML).group(0)
    assert 'role="status"' in row and 'aria-live="polite"' in row and "hidden" not in row, row
    assert re.search(r'<canvas id="chart"[^>]*role="img"[^>]*aria-label="[^"]+"', HTML)


def _luminance(hex_color: str) -> float:
    rgb = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_trade_and_cost_table_colours_have_enough_contrast():
    card = re.search(r"--card:(#[0-9a-f]{6})", HTML).group(1)
    # La riga del trade aperto ha uno sfondo azzurro all'8% sopra quello della scheda.
    tint = re.search(r"table\.trades tr\.open td \{ background:rgba\((\d+),(\d+),(\d+),\.08\)", HTML)
    base = [int(card[i:i + 2], 16) for i in (1, 3, 5)]
    open_row = "#" + "".join(f"{round(0.08 * int(t) + 0.92 * b):02x}" for t, b in zip(tint.groups(), base))
    for tone in ("neg", "pos"):
        colour = re.search(rf"table\.trades td\.{tone} \{{ color:(#[0-9a-f]{{6}})", HTML).group(1)
        for background in (card, open_row):
            assert _contrast(colour, background) >= 4.5, (tone, colour, background, _contrast(colour, background))
        # La tabella dei costi ha gli stessi colori, con le stesse classi (niente stile in linea).
        cost = re.search(rf"table\.costs td\.{tone} \{{ color:(#[0-9a-f]{{6}})", HTML).group(1)
        assert cost == colour and _contrast(cost, card) >= 4.5, (tone, cost, _contrast(cost, card))
    assert "var(--red)" not in function_body("costs") and "style=" not in function_body("costs")
    # Anche la riga dell'errore del backtest si legge sulla scheda.
    error = re.search(r"#bt-params\.error \{ color:(#[0-9a-f]{6})", HTML).group(1)
    assert _contrast(error, card) >= 4.5, (error, _contrast(error, card))


def test_markers_and_legend_talk_about_the_execution_bar():
    assert "barra del segnale)" not in SCRIPT, "il commento sui marker è rimasto quello vecchio"
    assert "equity ferma" in HTML and "barra d'esecuzione" in HTML


def test_every_fetch_goes_through_api_base_or_site_file():
    # Le fetch della pagina sono quattro: siteFile(), le due strade di fetchT() (senza e con tempo per
    # tentativo), che ricevono sempre l'indirizzo di un server dell'elenco, e control(), che manda il
    # comando solo al server in uso. Gli altri controlli su indirizzi e siteFile() sono in
    # tests/test_api.py::test_dashboard_calls_go_through_the_api_address.
    calls = re.findall(r"(?<![A-Za-z])fetch\(\s*([^,)]*)", SCRIPT)
    assert len(calls) == 4, calls
    for arg in calls:
        assert arg.strip().startswith(("new URL(name", "url", "`${apiBase(")), arg
    assert SCRIPT.count("fetch(url,") == 2


def test_the_two_smoke_scripts_share_the_same_backtest_card_check():
    # BT_LOOK e check_backtest_card sono copiati nei due script (non hanno un file comune):
    # se si cambia una copia, l'altra deve seguirla.
    blocks = []
    for name in ("smoke_dashboard.sh", "smoke_static.sh"):
        text = (ROOT / "tools" / name).read_text(encoding="utf-8")
        m = re.search(r"^# Scheda del backtest \(punti.*?^check_backtest_card\(\) \{.*?^\}\n", text, re.S | re.M)
        assert m, f"blocco della scheda del backtest non trovato in {name}"
        blocks.append(m.group(0))
    assert blocks[0] == blocks[1]


@needs_node
def test_numbers_are_written_the_italian_way_and_missing_ones_as_a_dash():
    assert run_js("""[num(1.06, 2), num(10106.37, 2), num(-14.48, 2), num(9), num(0.112, 3), num(25, 2), num(38.5),
      num(-0.001, 2), signed(5.4905, 2), signed(-4.076, 2), signed(0, 2), num(9589.57, 2), num(13000), signed(1234.5, 2),
      signed(0.004, 2), signed(-0.004, 2)]""") == \
        ["1,06", "10.106,37", "-14,48", "9", "0,112", "25,00", "38,5", "0,00", "+5,49", "-4,08", "0,00",
         "9.589,57", "13.000", "+1.234,50", "0,00", "0,00"]
    assert run_js("""[num(null), num(undefined, 2), num(NaN, 2), num(Infinity), num("12", 2), num("<b>", 2), num({}, 2),
      signed(null, 2), signed("x", 2)]""") == ["—"] * 9
    # Il valore come viene mostrato: colore, segno e parole si decidono su questo, non sul numero grezzo.
    assert run_js("[shown(-0.004, 2), shown(1.4999, 2), shown(0.996, 2), shown(null, 2), shown('1', 2), shown(NaN, 2)]") == \
        [0, 1.5, 1, None, None, None]
    assert run_js("Object.is(shown(-0.004, 2), 0)") is True, "mai −0"


@needs_node
def test_bar_kinds_tell_the_exit_bar_from_cash():
    # in_market: 0 1 1 0 0 → sulla prima barra a 0 dopo una posizione l'equity si muove ancora
    # (close precedente → open con next_open, commissione di vendita con close): non è liquidità.
    assert run_js("barKinds([0, 1, 1, 0, 0, 1, 0].map(in_market => ({ in_market })))") == \
        ["flat", "long", "long", "exit", "flat", "long", "exit"]
    assert run_js("barKinds([])") == []
    assert run_js("""[positionText("long", "next_open"), positionText("flat", "next_open"),
      positionText("exit", "next_open"), positionText("exit", "close")]""") == [
        "Posizione: LONG", "Posizione: liquidità",
        "Posizione: uscita all'apertura (investito fino all'open)", "Posizione: uscita (commissione di vendita)"]
    assert "liquidità" not in run_js('positionText("exit", "boh")')
    # Uscite di stop, target e trailing (Piano 37): la barra dell'uscita è «uscita» anche quando in_market
    # resta 0 (entrata e uscita nella stessa barra) e il testo dice il motivo, non «all'apertura».
    assert run_js("barKinds([0, 0, 0, 1, 0].map(in_market => ({ in_market })), { 1: 'stop_loss' })") == \
        ["flat", "exit", "flat", "long", "exit"]
    assert run_js("barKinds([0, 1, 0].map(in_market => ({ in_market })), {})") == ["flat", "long", "exit"]
    assert run_js("""[positionText("exit", "next_open", "stop_loss"), positionText("exit", "close", "take_profit"),
      positionText("exit", "next_open", "trailing_stop"), positionText("exit", "next_open", "signal"),
      positionText("long", "next_open", "stop_loss")]""") == [
        "Posizione: uscita per stop loss", "Posizione: uscita per take profit", "Posizione: uscita per trailing stop",
        "Posizione: uscita all'apertura (investito fino all'open)", "Posizione: LONG"]
    assert run_js("""[reasonText("signal"), reasonText("stop_loss"), reasonText("take_profit"), reasonText("trailing_stop"),
      reasonText(null), reasonText(undefined), reasonText("toString"), reasonText("altro")]""") == \
        ["segnale", "stop loss", "take profit", "trailing stop", "—", "—", "toString", "altro"]


def test_backtest_main_tiles_show_each_metric_under_its_own_label(page):
    u, as_of, no_open = page("""
      const p = await loaded();
      const out = [await p.backtested(BT())];
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested(BT({}, { data_source: "snapshot", data_as_of: "2026-11-27T00:00:00" })));
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested(BT({ round_trips: 1, open_trades: 0 })));
      return out;
    """)
    assert tiles(u) == {
        "Rendimento %": ["1,06", ""], "Buy&amp;Hold %": ["13,96", ""], "CAGR %": ["0,59", ""], "Sharpe": ["0,112", ""],
        "Max DD %": ["-14,48", ""], "Volatilità annua %": ["13,87", ""],
        # «Trade» conta i trade completi (round trip), come la tabella: gli ordini eseguiti sono altrove.
        "Trade": ["5", "4 chiusi, 1 aperto"],
        "Win rate %": ["25,00", "IC 95%: da 0,00 a 75,00"], "Dati": ["mock", ""]}
    assert "<b>9</b>" in stat(u, "num_trades") and "Ordini eseguiti" in stat(u, "num_trades")
    assert tiles(as_of)["Dati"] == ["snapshot al 2026-11-27", ""]
    assert tiles(no_open)["Trade"] == ["1", "1 chiuso"]


def test_backtest_shows_the_evaluated_period_and_the_execution_rule(page):
    u, close, odd, no_warmup = page("""
      const p = await loaded();
      const out = [await p.backtested(BT())];
      for (const metrics of [{ params: { execution: "close" } }, { params: { execution: "boh" } }, { warmup_bars: 0, data_start: "2025-03-03" }]) {
        p.run("backtest()"); await p.settle();
        out.push(await p.backtested(BT(metrics)));
      }
      return out;
    """)
    note = u["bt-period-note"]
    assert not note["hidden"]
    assert note["text"] == "Valutato dal 2025-03-03 al 2026-11-27: 455 barre (49 barre di riscaldamento escluse, dati dal 2024-12-24)."
    assert "apertura della barra successiva" in u["bt-execution"]["text"] and "next_open" in u["bt-execution"]["text"]
    assert u["bt-pending"]["hidden"], "senza ordine in attesa la riga non si vede"
    assert "close della barra del segnale" in close["bt-execution"]["text"]
    assert "boh" in odd["bt-execution"]["text"] and "apertura" not in odd["bt-execution"]["text"]
    assert no_warmup["bt-period-note"]["text"] == "Valutato dal 2025-03-03 al 2026-11-27: 455 barre."
    assert u["metrics"]["html"].count('class="metric"') == 9


def test_backtest_says_which_parameters_the_numbers_belong_to(page):
    u, other, changed = page("""
      const p = await loaded();
      const first = await p.backtested(BT());
      // I campi cambiano dopo: la riga resta quella della risposta mostrata.
      p.change("bt-interval", "1wk"); p.el("bt-period").value = "10y"; p.el("bt-symbol").value = "QQQ"; p.el("bt-capital").value = "1";
      const later = p.bt();
      // Il modulo cambia tra la richiesta e la risposta: valgono simbolo, candele e periodo
      // della risposta (ciò che l'API ha usato), non ciò che c'è nel modulo quando arriva.
      p.run("backtest()"); await p.settle();
      p.change("bt-interval", "5m"); p.el("bt-symbol").value = "ALTRO";
      const answer = BT({ params: { short_window: 10, long_window: 30, initial_capital: 2500.5, fee_bps: 7.5, slippage_bps: 5, execution: "next_open" } },
                        { symbol: "QQQ", interval: "1wk", period: "10y" });
      return [first, later, { ...(await p.backtested(answer)), form: p.form() }];
    """)
    assert not u["bt-params"]["hidden"]
    assert u["bt-params"]["text"] == "Risultati per SPY · candele 1d · periodo 2y · SMA 20/50 · capitale 10.000 · commissione 5 bps · slippage 0 bps."
    assert other["bt-params"]["text"] == u["bt-params"]["text"]
    assert changed["form"]["interval"] == "5m" and changed["form"]["period"] == "60d" and changed["form"]["symbol"] == "ALTRO"
    assert changed["bt-params"]["text"] == \
        "Risultati per QQQ · candele 1wk · periodo 10y · SMA 10/30 · capitale 2.500,5 · commissione 7,5 bps · slippage 5 bps."


def test_backtest_old_answer_never_replaces_a_newer_one(page):
    waiting, new, late, mixed, costs = page("""
      const out = [];
      const view = (p) => ({ ...p.bt(), chart: p.chart() });
      // 1) La prima richiesta (A) è lenta; la seconda (B) risponde prima.
      let p = await loaded();
      p.run("backtest()"); await p.settle();                       // B: ora le richieste aperte sono due
      await p.respond("/api/backtest", 200, BT({}, { symbol: "VECCHIO" }));       // A arriva mentre B è in corso
      out.push(view(p));
      await p.respond("/api/backtest", 200, BT({ total_return_pct: 7.5 }, { symbol: "NUOVO" }));
      await p.respond("/api/backtest/costs", 200, { rows: [], break_even_brackets: [] });
      out.push(view(p));

      // 2) B risponde per prima, A dopo: A non deve toccare nulla, nemmeno chiedere i costi.
      p = await loaded();
      p.run("backtest()"); await p.settle();
      await p.respond("/api/backtest", 200, BT({ total_return_pct: 7.5 }, { symbol: "NUOVO" }), { nth: 1 });
      await p.respond("/api/backtest/costs", 200, { rows: [], break_even_brackets: [] });
      await p.respond("/api/backtest", 200, BT({}, { symbol: "VECCHIO" }));
      out.push({ ...view(p), openCosts: p.open("/api/backtest/costs").length });

      // 3) B fallisce con 422, poi arriva A: resta l'errore, non uno stato misto.
      p = await loaded();
      p.run("backtest()"); await p.settle();
      await p.respond("/api/backtest", 422, { detail: "parametri sbagliati" }, { nth: 1 });
      await p.respond("/api/backtest", 200, BT({}, { symbol: "VECCHIO" }));
      out.push(view(p));

      // 4) I costi di A arrivano dopo che B ha finito: restano quelli di B.
      p = await loaded();
      await p.respond("/api/backtest", 200, BT({}, { symbol: "VECCHIO" }));        // A: backtest sì, costi ancora no
      p.run("backtest()"); await p.settle();
      await p.respond("/api/backtest", 200, BT({}, { symbol: "NUOVO" }), { nth: 1 });
      const row = (v) => ({ rows: [{ fee_multiplier: 1, slippage_bps: 0, total_return_pct: v, sharpe_ratio: 1 }], break_even_brackets: [] });
      await p.respond("/api/backtest/costs", 200, row(22.22), { nth: 1 });
      await p.respond("/api/backtest/costs", 200, row(11.11));
      out.push(view(p));
      return out;
    """)
    assert "Calcolo in corso" in waiting["metrics"]["text"] and waiting["bt-params"]["text"] == "", \
        "la risposta della richiesta superata non si mostra"
    assert waiting["bt-run"]["busy"] and waiting["chart"]["live"] == 0
    for view in (new, late):
        assert "NUOVO" in view["bt-params"]["text"] and "VECCHIO" not in view["bt-params"]["text"]
        assert tiles(view)["Rendimento %"][0] == "7,50"
        assert not view["bt-run"]["busy"] and view["chart"]["live"] == 1
    assert late["openCosts"] == 0, "la risposta superata non deve far partire la richiesta dei costi"
    # Il «detail» del 422 è mostrato com'è, come testo (senza virgolette né markup), nella riga annunciata.
    assert mixed["bt-params"]["text"] == "Errore: parametri sbagliati" and mixed["bt-params"]["html"] == ""
    assert "error" in mixed["bt-params"]["cls"] and mixed["metrics"]["text"] == ""
    assert mixed["trades"]["text"] == "—" and mixed["chart"]["live"] == 0
    assert not mixed["bt-run"]["busy"]
    assert "22,22" in costs["costs"]["text"] and "11,11" not in costs["costs"]["text"]


def test_backtest_button_is_busy_while_it_computes_and_ignores_clicks(page):
    busy, clicked, done, again = page("""
      const p = await loaded();
      const sent = () => p.open("/api/backtest").length;
      const busy = { ...p.bt(), sent: sent() };
      p.el("bt-run").click(); await p.settle();
      const clicked = { ...p.bt(), sent: sent() };
      const done = await p.backtested(BT());
      p.el("bt-run").click(); await p.settle();
      return [busy, clicked, done, { ...p.bt(), sent: sent() }];
    """)
    assert busy["bt-run"]["busy"] and busy["bt-run"]["text"] == "Calcolo…" and busy["sent"] == 1
    assert clicked["sent"] == 1, "un clic durante il calcolo non avvia un secondo backtest"
    assert not done["bt-run"]["busy"] and done["bt-run"]["text"] == "Esegui backtest"
    assert again["sent"] == 1 and again["bt-run"]["busy"], "finito il calcolo il pulsante torna a funzionare"


def test_backtest_error_leaves_nothing_of_the_previous_result(page):
    before, failed, down = page("""
      const p = await loaded();
      const many = BT({}, { round_trips: Array.from({ length: 14 }, () => TRIP()) });
      await p.respond("/api/backtest", 200, many);
      await p.respond("/api/backtest/costs", 200, { rows: [{ fee_multiplier: 1, slippage_bps: 0, total_return_pct: 1.06, sharpe_ratio: 0.11 }], break_even_brackets: [] });
      p.el("trades-more").click();
      const before = { ...p.bt(), chart: p.chart() };
      p.run("backtest()"); await p.settle();
      await p.respond("/api/backtest", 422, { detail: "no" });
      const failed = { ...p.bt(), chart: p.chart(), all: p.run("showAllTrades") };
      p.run("backtest()"); await p.settle();
      await p.fail("/api/backtest");
      return [before, failed, { ...p.bt(), chart: p.chart() }];
    """)
    assert before["chart"]["live"] == 1 and "1,06" in before["costs"]["text"]
    assert before["trades-more"]["expanded"] == "true"
    for view in (failed, down):
        assert view["chart"]["live"] == 0, "il grafico del backtest di prima va tolto"
        assert view["costs"]["text"] == "—" and view["trades"]["text"] == "—" and view["more-stats-body"]["text"] == "—"
        for part in ("bt-mock", "bt-period-note", "bt-execution", "bt-pending", "bt-sample", "trades-more"):
            assert view[part]["hidden"], part
        assert not view["bt-run"]["busy"] and view["metrics"]["text"] == ""
    assert failed["all"] is False, "«Mostra tutti» riparte chiuso al backtest dopo"
    assert failed["bt-params"]["text"] == "Errore: no"
    assert down["bt-params"]["text"] == "API non raggiungibile: rete o server non raggiungibili"


def test_backtest_answer_with_an_unexpected_shape_is_an_error_not_an_endless_wait(page):
    views = page("""
      const p = await loaded();
      const out = [];
      const broken = [{ detail: "boh" }, (() => { const b = BT(); delete b.equity_curve; return b; })(), { ...BT(), metrics: null },
                      { ...BT(), equity_curve: [{ date: "2025-03-03" }, null] }, []];
      for (const body of broken) {
        if (out.length) { p.run("backtest()"); await p.settle(); }
        await p.respond("/api/backtest", 200, body);
        out.push({ ...p.bt(), chart: p.chart(), openCosts: p.open("/api/backtest/costs").length });
      }
      // I costi con una forma inattesa non rompono il resto.
      p.run("backtest()"); await p.settle();
      await p.respond("/api/backtest", 200, BT());
      await p.respond("/api/backtest/costs", 200, { righe: [] });
      out.push({ ...p.bt(), chart: p.chart() });
      return out;
    """)
    for view in views[:-1]:
        assert view["bt-params"]["text"] == "Errore: risposta non valida.", view["bt-params"]["text"]
        assert not view["bt-run"]["busy"] and view["chart"]["live"] == 0 and view["openCosts"] == 0
        assert view["metrics"]["text"] == "" and view["trades"]["text"] == "—"
    last = views[-1]
    assert last["costs"]["text"] == "Errore: risposta non valida." and tiles(last)["Rendimento %"][0] == "1,06"
    assert last["chart"]["live"] == 1


def test_backtest_pending_order(page):
    buy, sell, close, gone, odd = page("""
      const p = await loaded();
      const out = [];
      for (const metrics of [{ pending_order: "BUY" }, { pending_order: "SELL" },
                             { pending_order: "BUY", params: { execution: "close" } }, { pending_order: null },
                             { pending_order: { side: "BUY" } }, { pending_order: 1 }, { pending_order: "" }, { pending_order: true }]) {
        if (out.length) { p.run("backtest()"); await p.settle(); }
        out.push(await p.backtested(BT(metrics)));
      }
      return [...out.slice(0, 4), out.slice(4)];
    """)
    assert not buy["bt-pending"]["hidden"]
    assert buy["bt-pending"]["text"] == "Ordine in attesa: BUY all'apertura della prossima barra."
    assert sell["bt-pending"]["text"] == "Ordine in attesa: SELL all'apertura della prossima barra."
    assert close["bt-pending"]["text"].startswith("Ordine in attesa: BUY") and "apertura" not in close["bt-pending"]["text"]
    assert gone["bt-pending"]["hidden"], "il backtest dopo non ha ordini in attesa: la riga sparisce"
    for view in odd:   # un valore che non è un testo non è un ordine: niente «[object Object]»
        assert view["bt-pending"]["hidden"] and view["bt-pending"]["text"] == "", view["bt-pending"]


def test_backtest_expectancy_and_profit_factor_have_a_sign_or_a_word_besides_the_colour(page):
    bad, good = page("""
      const p = await loaded();
      const bad = await p.backtested(BT());
      p.run("backtest()"); await p.settle();
      return [bad, await p.backtested(BT({ expectancy_pct: 1.2512, profit_factor: 1.8, expectancy_ci95_pct: [0.2, 2.31] }))];
    """)
    e = stat(bad, "expectancy_pct")
    assert 'class="stat neg"' in e, e
    assert "-0,96" in e and "negativa" in e, "il rosso non basta: servono segno e parola"
    assert "netto medio per trade" in text_of(e), "expectancy e trade medio netto sono lo stesso numero: una casella sola"
    assert "IC 95%: da -4,14 a +3,10" in text_of(e)
    assert 'data-field="avg_trade_pct"' not in bad["more-stats-body"]["html"]
    pf = stat(bad, "profit_factor")
    assert 'class="stat"' in pf and "0,59" in pf and "sotto 1" in pf, pf
    e = stat(good, "expectancy_pct")
    assert 'class="stat"' in e and "+1,25" in e and "positiva" in e, e
    pf = stat(good, "profit_factor")
    assert 'class="stat pos"' in pf and "1,80" in pf and "≥ 1,5" in pf, pf
    # Le altre voci chieste dal Piano, con il nome del campo dell'API.
    expected = {"num_trades": "9", "accuracy_magnitude_pct": "37,00", "accuracy_frequency_pct": "25,00",
                "fragility_ratio": "0,00", "best_trade_pct": "+5,49", "worst_trade_pct": "-4,20",
                "max_consecutive_wins": "1", "max_consecutive_losses": "2", "exposure_pct": "49,01",
                "calmar_ratio": "0,041", "max_drawdown_duration_bars": "185"}
    for field, value in expected.items():
        assert f"<b>{value}</b>" in stat(bad, field), (field, stat(bad, field))
    assert bad["more-stats-body"]["html"].count('class="stat') == len(expected) + 2


def test_backtest_colour_sign_and_word_follow_the_number_as_it_is_shown(page):
    cases = {
        "limit": {"profit_factor": 1.5, "expectancy_pct": 0},
        "nearly": {"profit_factor": 1.4999, "expectancy_pct": -0.004},     # mostrati «1,50» e «0,00»
        "under": {"profit_factor": 1.4949, "expectancy_pct": 0.004},
        "one": {"profit_factor": 0.996, "expectancy_pct": -0.005001},      # «1,00»: non è «sotto 1»
        "no_loss": {"profit_factor": None, "expectancy_pct": 2.0, "round_trips": 3},
        "no_trade": {"profit_factor": None, "expectancy_pct": None, "round_trips": 0},
    }
    u = page("""
      const cases = %s, out = {};
      const p = await loaded();
      for (const [name, metrics] of Object.entries(cases)) {
        if (Object.keys(out).length) { p.run("backtest()"); await p.settle(); }
        out[name] = await p.backtested(BT(metrics));
      }
      return out;
    """ % json.dumps(cases))
    word = lambda view, field: re.findall(r"<small>(.*?)</small>", stat(view, field))[1:]   # dopo l'etichetta
    pf, e = stat(u["limit"], "profit_factor"), stat(u["limit"], "expectancy_pct")
    assert 'class="stat pos"' in pf and "<b>1,50</b>" in pf and "≥ 1,5" in pf, "1,5 esatto è già «≥ 1,5»"
    assert 'class="stat"' in e and "<b>0,00</b>" in e and "negativa" not in e and "positiva" not in e, e
    pf, e = stat(u["nearly"], "profit_factor"), stat(u["nearly"], "expectancy_pct")
    assert 'class="stat pos"' in pf and "<b>1,50</b>" in pf and "≥ 1,5" in pf, "mostrato 1,50: trattato come 1,50"
    assert 'class="stat"' in e and "<b>0,00</b>" in e and "negativa" not in e, "mostrata 0,00: né rossa né «negativa»"
    pf, e = stat(u["under"], "profit_factor"), stat(u["under"], "expectancy_pct")
    assert 'class="stat"' in pf and "<b>1,49</b>" in pf and word(u["under"], "profit_factor") == [], pf
    assert "<b>0,00</b>" in e and "positiva" not in e, e
    pf, e = stat(u["one"], "profit_factor"), stat(u["one"], "expectancy_pct")
    assert "<b>1,00</b>" in pf and "sotto 1" not in pf, pf
    assert 'class="stat neg"' in e and "<b>-0,01</b>" in e and "negativa" in e, e
    pf = stat(u["no_loss"], "profit_factor")
    assert "<b>—</b>" in pf and word(u["no_loss"], "profit_factor") == ["nessuna perdita"], pf
    assert word(u["no_trade"], "profit_factor") == [], "senza trade chiusi non c'è nulla da dire"


def test_backtest_small_sample_badge_and_confidence_intervals(page):
    small, big, no_ci = page("""
      const p = await loaded();
      const out = [await p.backtested(BT())];
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested(BT({ sample_warning: false, round_trips: 40 })));
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested(BT({ round_trips: 1, expectancy_ci95_pct: null, win_rate_ci95_pct: null })));
      return out;
    """)
    s = small["bt-sample"]
    assert not s["hidden"] and '<span class="badge warn">campione piccolo</span>' in s["html"]
    assert "meno di 30 trade chiusi (4)" in s["text"] and "poco affidabili" in s["text"]
    assert big["bt-sample"]["hidden"], "con 40 trade chiusi il badge non c'è"
    assert tiles(small)["Win rate %"] == ["25,00", "IC 95%: da 0,00 a 75,00"]
    assert "IC 95%" in stat(small, "expectancy_pct")
    assert "IC 95%" not in no_ci["metrics"]["text"] + no_ci["more-stats-body"]["text"], "senza intervallo non si scrive nulla"
    assert not no_ci["bt-sample"]["hidden"] and "(1)" in no_ci["bt-sample"]["text"]


def test_backtest_trade_table_marks_the_open_trade(page):
    u = page("""
      const p = await loaded();
      const body = BT();
      body.round_trips.splice(1, 0, TRIP({ entry_time: "2025-07-03", exit_time: "2025-09-15", net_pct: 0.3, pnl: -12.5, fees: 1234.5 }),
        TRIP({ entry_time: "2025-10-01", exit_time: "2025-10-02", net_pct: 0.004, pnl: -0.004 }));
      return p.backtested(body);
    """)
    table = u["trades"]["html"]
    assert not u["trades"]["hidden"]
    head = re.search(r"<thead>.*?</thead>", table, re.S).group(0)
    assert [text_of(h).strip() for h in re.findall(r"<th[^>]*>.*?</th>", head)] == \
        ["Ingresso", "Uscita", "Barre", "Netto %", "P&amp;L", "Commissioni", "Stato", "Motivo"]
    rows = trade_rows(u)
    assert len(rows) == 5
    # Prima il più recente: il trade aperto, riconoscibile dalla parola e non solo dal colore.
    # La sua «uscita» non è una vendita: è valorizzato all'ultimo close.
    assert 'class="open"' in rows[0]
    assert cells(rows[0]) == ["2026-08-25", "— (ultimo close)", "68", "+5,38", "+516,02", "9,80", "aperto", "—"]
    assert "open" not in rows[4]
    assert cells(rows[4]) == ["2025-05-21", "2025-06-16", "18", "-4,08", "-407,60", "9,80", "chiuso", "segnale"]
    tones = lambda row: re.findall(r"<td( class=\"(?:pos|neg)\")?>", row)
    assert tones(rows[0]) == ["", "", "", ' class="pos"', ' class="pos"', "", "", ""]
    assert tones(rows[4]) == ["", "", "", ' class="neg"', ' class="neg"', "", "", ""]
    # Netto % e P&L di segno diverso: ogni cella ha il colore del suo numero.
    assert cells(rows[3])[3:6] == ["+0,30", "-12,50", "1.234,50"]
    assert tones(rows[3])[3:5] == [' class="pos"', ' class="neg"']
    # Mostrati «0,00»: né segno né colore, anche se il numero grezzo non è zero.
    assert cells(rows[2])[3:5] == ["0,00", "0,00"] and tones(rows[2])[3:5] == ["", ""]
    assert u["trades-summary"]["text"] == "5 trade: 4 chiusi, 1 aperto (valorizzato all'ultimo close)."
    assert u["trades-more"]["hidden"], "con 5 trade «Mostra tutti» non serve"


def test_backtest_trade_table_is_cut_to_ten_rows_with_show_all(page):
    cut, full, back, again = page("""
      const p = await loaded();
      const trips = Array.from({ length: 14 }, (_, i) => TRIP({ entry_time: "2025-01-" + String(i + 1).padStart(2, "0") }));
      const many = BT({}, { round_trips: trips });
      const cut = await p.backtested(many);
      p.el("trades-more").click();
      const full = p.bt();
      p.el("trades-more").click();
      const back = p.bt();
      p.el("trades-more").click();
      p.run("backtest()"); await p.settle();
      return [cut, full, back, await p.backtested(many)];
    """)
    body = lambda v: re.search(r"<tbody>.*?</tbody>", v["trades"]["html"], re.S).group(0)
    assert body(cut).count("<tr") == 10 and "2025-01-14" in body(cut) and "2025-01-04" not in body(cut)
    assert not cut["trades-more"]["hidden"] and cut["trades-more"]["text"] == "Mostra tutti (14)"
    assert cut["trades-more"]["expanded"] == "false"
    assert body(full).count("<tr") == 14 and "2025-01-01" in body(full)
    assert full["trades-more"]["text"] == "Mostra solo gli ultimi 10" and full["trades-more"]["expanded"] == "true"
    assert body(back).count("<tr") == 10 and back["trades-more"]["text"] == "Mostra tutti (14)"
    assert body(again).count("<tr") == 10 and again["trades-more"]["expanded"] == "false", \
        "un backtest nuovo riparte dalle ultime 10 righe"


def test_backtest_missing_values_are_dashes(page):
    u, empty, none = page("""
      const p = await loaded();
      const nothing = Object.fromEntries(["cagr_pct", "sharpe_ratio", "max_drawdown_pct", "win_rate_pct", "avg_trade_pct",
        "profit_factor", "expectancy_pct", "accuracy_magnitude_pct", "accuracy_frequency_pct", "best_trade_pct",
        "worst_trade_pct", "fragility_ratio", "calmar_ratio", "exposure_pct", "max_drawdown_duration_bars",
        "max_consecutive_wins", "max_consecutive_losses", "expectancy_ci95_pct", "win_rate_ci95_pct", "start",
        "data_start", "warmup_bars", "buy_and_hold_return_pct", "num_trades", "open_trades"].map(k => [k, null]));
      const u = await p.backtested(BT({ ...nothing, round_trips: 0 }, { round_trips: [
        TRIP({ exit_time: null, exit_price: null, bars: null, net_pct: null, pnl: null, fees: null, status: "open" }), TRIP({ net_pct: undefined, pnl: NaN })] }));
      p.run("backtest()"); await p.settle();
      const body = BT({ round_trips: 0, win_rate_pct: null });
      delete body.round_trips; delete body.metrics.params; delete body.metrics.expectancy_ci95_pct; delete body.symbol;
      const empty = await p.backtested(body);
      p.run("backtest()"); await p.settle();
      return [u, empty, await p.backtested(BT({ round_trips: 0, open_trades: 0 }, { round_trips: [] }))];
    """)
    for view in (u, empty, none):
        for part in BT_PARTS:
            for word in ("null", "NaN", "undefined", "Infinity", "[object"):
                assert word not in view[part]["text"], (part, view[part]["text"])
    # open_trades manca: i trade aperti si contano dalla tabella (uno), i chiusi sono 0.
    assert tiles(u)["Win rate %"] == ["—", ""] and tiles(u)["Trade"] == ["1", "1 aperto"]
    for field in ("expectancy_pct", "profit_factor", "fragility_ratio", "calmar_ratio", "max_consecutive_wins", "num_trades"):
        s = stat(u, field)
        assert "<b>—</b>" in s and "neg" not in s and "pos" not in s and "negativa" not in s, s
    assert u["bt-period-note"]["text"] == "Valutato dal — al 2026-11-27: 455 barre."
    rows = trade_rows(u)
    assert cells(rows[1]) == ["2025-05-21", "—", "—", "—", "—", "—", "aperto", "—"]
    assert "neg" not in rows[0] and "pos" not in rows[0]
    # Risposta senza tabella dei trade (un'API più vecchia): la scheda lo dice, e non lo
    # confonde con un periodo senza trade.
    assert empty["trades"]["text"] == "Tabella dei trade non disponibile." and empty["trades-more"]["hidden"]
    assert empty["trades-summary"]["text"] == ""
    assert empty["bt-execution"]["hidden"] and empty["metrics"]["html"].count('class="metric"') == 9
    assert empty["bt-params"]["text"] == "Risultati per — · candele 1d · periodo 2y · SMA — · capitale — · commissione — bps · slippage — bps."
    assert none["trades"]["text"] == "Nessun trade nel periodo." and tiles(none)["Trade"] == ["0", ""]


def test_backtest_fields_are_never_inserted_as_markup(page):
    evil_text = '<img src=x onerror="alert(1)">'
    u = page("""
      const evil = '<img src=x onerror="alert(1)">';
      const p = await loaded();
      p.el("bt-period").value = evil;
      p.run("backtest()"); await p.settle();
      await p.respond("/api/backtest", 200, BT(), { nth: 0 });           // la richiesta dell'apertura, ormai superata
      await p.respond("/api/backtest", 200, BT({ start: evil, end: evil, data_start: evil, pending_order: evil, warmup_bars: evil,
        bars: evil, round_trips: evil, open_trades: evil, expectancy_pct: evil, profit_factor: evil, win_rate_pct: evil, total_return_pct: evil,
        num_trades: evil, max_consecutive_wins: evil, expectancy_ci95_pct: [evil, evil], win_rate_ci95_pct: evil,
        sample_warning: evil, exit_reasons: { [evil]: 2, stop_loss: evil, take_profit: 1 },
        params: { execution: evil, short_window: evil, long_window: evil, initial_capital: evil, fee_bps: evil, slippage_bps: evil,
                  position_size_pct: evil, stop_loss_pct: evil, take_profit_pct: 5, trailing_pct: evil } },
        { symbol: evil, interval: evil, period: evil, data_source: evil, data_as_of: evil,
          equity_curve: [{ date: evil, equity: 1, benchmark: 1, in_market: 0 }], trades: [{ date: evil, side: evil }],
          round_trips: [TRIP({ entry_time: evil, exit_time: evil, status: evil, bars: evil, net_pct: evil, pnl: evil, fees: evil, exit_reason: evil }),
                        TRIP({ exit_time: evil, exit_reason: evil })] }));
      await p.respond("/api/backtest/costs", 200, { rows: [{ fee_multiplier: evil, slippage_bps: evil, total_return_pct: evil, sharpe_ratio: evil }],
        break_even_brackets: [{ fee_multiplier_interval: [evil, evil], slippage_bps: evil }] });
      const first = { ...p.bt(), aria: p.chart().aria };
      p.run("backtest()"); await p.settle();
      const failed = await p.backtested({ detail: evil }, 422);
      p.run("backtest()"); await p.settle();
      const listed = await p.backtested({ detail: [{ loc: ["query", evil], msg: evil }] }, 422);   // l'elenco di FastAPI
      // Anche lo stato del bot può portare testo qualsiasi nel modulo e nella riga sotto il pulsante.
      const q = makePage(); await q.settle();
      await q.respond("/api/status", 200, STATUS({ symbol: evil, params: { interval: evil, period: evil, short_window: 5, long_window: 9 } }));
      await q.respond("/api/logs", 200, LOGS()); await q.backtested(BT());
      q.el("bt-bot").click(); await q.settle();
      return [first, failed, listed, q.bt(), p.look().markup + q.look().markup];
    """)
    assert evil_text in u[1]["bt-params"]["text"] and evil_text in u[2]["bt-params"]["text"]
    assert evil_text in u[3]["bt-bot-note"]["text"] and u[3]["bt-bot-note"]["html"] == ""
    u = [*u[:2], u[4], u[2], u[3]]
    for view in (u[0], u[1], u[3], u[4]):
        for part in BT_PARTS:
            assert "<img" not in view[part]["html"], (part, view[part]["html"])
    assert "<img" not in u[2]
    assert "&lt;img" in u[0]["trades"]["html"] and "&lt;img" in u[0]["metrics"]["html"]
    # Le note sono scritte come testo (textContent): il campo si legge com'è, senza diventare markup.
    for part in ("bt-pending", "bt-period-note", "bt-execution", "bt-params"):
        assert u[0][part]["html"] == "" and evil_text in u[0][part]["text"], part
    escaped = '&lt;img src=x onerror=&quot;alert(1)&quot;&gt;'
    assert f"<td>{escaped}</td></tr>" in u[0]["trades"]["html"], "motivo d'uscita sconosciuto: mostrato com'è, con l'escape"
    assert f"{escaped} 2" in u[0]["more-stats-body"]["html"], "exit_reasons: anche un motivo sconosciuto passa da esc()"
    assert u[0]["bt-stops"]["html"] == "" and not u[0]["bt-stops"]["hidden"], "la nota degli stop è testo"
    assert u[1]["bt-params"]["text"].startswith("Errore: ") and u[1]["bt-params"]["html"] == ""


def test_backtest_chart_marks_trades_on_the_execution_bar_and_keeps_the_exit_bar_blue(page):
    c, close = page("""
      const p = await loaded();
      await p.backtested(BT());
      const first = p.chart();
      p.run("backtest()"); await p.settle();
      await p.backtested(BT({ params: { execution: "close" } }));
      return [first, p.chart()];
    """)
    # Curva: in_market 0 1 0 0; BUY eseguito sulla seconda barra, SELL sulla terza.
    assert c["labels"] == ["2025-03-03", "2025-03-04", "2025-03-05", "2025-03-06"]
    assert c["equity"] == [10000.0, 9882.91, 9892.4, 9892.4]
    assert c["benchmark"] == [10000.0, 9999.46, 9990.0, 9995.0], "il Buy & Hold disegnato è quello dell'API"
    assert c["radius"] == [0, 5, 5, 0], "un marker per esecuzione, sulla barra della sua data"
    assert c["style"] == ["circle", "triangle", "triangle", "circle"]
    assert c["rotation"] == [0, 0, 180, 0], "il SELL è il triangolo capovolto"
    assert c["fill"] == ["transparent", "#22c55e", "#ef4444", "transparent"]
    # Il tratto che arriva alla barra d'uscita resta blu e pieno; grigio tratteggiato solo dopo.
    assert c["line"] == [None, "blu", "blu", "#6b7280"]
    assert c["dash"] == [None, False, False, True]
    assert c["tips"] == [["Posizione: liquidità"], ["Posizione: LONG", "Trade: BUY"],
                         ["Posizione: uscita all'apertura (investito fino all'open)", "Trade: SELL"], ["Posizione: liquidità"]]
    assert close["tips"][2] == ["Posizione: uscita (commissione di vendita)", "Trade: SELL"]
    # Tooltip e assi con gli stessi numeri del resto della scheda.
    assert c["label"] == "Strategia SPY: 9.589,57" and c["tick"] == "13.000"
    assert "SPY" in c["aria"] and "2025-03-03" in c["aria"] and "2025-03-06" in c["aria"]
    assert close["made"] == 2 and close["live"] == 1, "il grafico di prima viene distrutto"


def test_backtest_cost_table_shows_each_cell_in_its_place(page):
    u = page("""
      const p = await loaded();
      await p.respond("/api/backtest", 200, BT());
      const cell = (m, s, r, sh) => ({ fee_multiplier: m, slippage_bps: s, total_return_pct: r, sharpe_ratio: sh });
      await p.respond("/api/backtest/costs", 200, { rows: [cell(1, 0, 1234.5, 1.18), cell(2, 0, 0.61, 0.07), cell(1, 5, -0.29, -0.03), cell(2, 5, null, null)],
        break_even_brackets: [{ fee_multiplier_interval: [1, 2], slippage_bps: 5 }] });
      return p.bt();
    """)
    table = u["costs"]["html"]
    rows = re.findall(r"<tr>.*?</tr>", table, re.S)
    assert [text_of(c).strip() for c in re.findall(r"<th[^>]*>.*?</th>", rows[0])] == ["Slippage \\ Commissioni", "×1", "×2"]
    assert [text_of(c).strip() for c in re.findall(r"<t[hd][^>]*>.*?</t[hd]>", rows[1])] == ["0 bps", "1.234,50", "0,61"]
    assert [text_of(c).strip() for c in re.findall(r"<t[hd][^>]*>.*?</t[hd]>", rows[2])] == ["5 bps", "-0,29", "—"]
    tones = lambda row: re.findall(r'<td(?: class="(pos|neg)")? title="([^"]*)"', row)
    assert tones(rows[1]) == [("pos", "Sharpe 1,18"), ("pos", "Sharpe 0,07")]
    assert tones(rows[2]) == [("neg", "Sharpe -0,03"), ("", "Sharpe —")]
    assert "style=" not in table
    assert "Il rendimento cambia segno tra ×1 e ×2 (slippage 5 bps)." in u["costs"]["text"]


# ------------------------------------------- Modulo del backtest (punto 7 del Piano)
def test_backtest_form_has_its_fields_and_the_advanced_block():
    for element_id in ("bt-symbol", "bt-interval", "bt-period", "bt-short", "bt-long", "bt-advanced", "bt-capital", "bt-fee",
                       "bt-slippage", "bt-exec", "bt-exec-note", "bt-bot", "bt-bot-note", "bt-mock"):
        assert HTML.count(f'id="{element_id}"') == 1, element_id
    for select in ("bt-interval", "bt-period", "bt-exec"):
        assert re.search(rf'<label>[^<]+<select id="{select}"', HTML), f"{select} deve essere un elenco con la sua etichetta"
    # I campi meno usati stanno in un blocco richiudibile, chiuso all'apertura (sul telefono il modulo resta corto).
    block = re.search(r'<details id="bt-advanced"[^>]*>(.*?)</details>', HTML, re.S)
    assert block and "open" not in block.group(0).split(">")[0]
    assert re.search(r"<summary>Opzioni avanzate</summary>", block.group(1))
    for field in ("bt-capital", "bt-fee", "bt-slippage", "bt-exec", "bt-exec-note"):
        assert f'id="{field}"' in block.group(1), field
    for field in ("bt-symbol", "bt-interval", "bt-period", "bt-short", "bt-long", "bt-run", "bt-bot"):
        assert f'id="{field}"' not in block.group(1), field
    # «close» è solo per confronto, e lo dice la riga legata al campo.
    assert "solo per confronto" in re.search(r'<div[^>]*id="bt-exec-note"[^>]*>(.*?)</div>', HTML, re.S).group(1)
    assert re.search(r'<select id="bt-exec"[^>]*aria-describedby="bt-exec-note"', HTML)
    # All'apertura: SPY, candele giornaliere, 2 anni, con i costi di partenza del bot.
    for field, value in (("bt-symbol", "SPY"), ("bt-short", "20"), ("bt-long", "50"), ("bt-capital", "10000"), ("bt-fee", "5"), ("bt-slippage", "0")):
        assert re.search(rf'<input id="{field}"[^>]*value="{value}"', HTML), field
    assert 'fillSelect("bt-interval", BT_INTERVALS, "1d")' in SCRIPT and 'fillSelect("bt-period", BT_PERIODS, "2y")' in SCRIPT
    # Il pulsante del bot parte disattivato, con la spiegazione legata al pulsante.
    assert re.search(r'<button id="bt-bot"[^>]*aria-describedby="bt-bot-note"[^>]*aria-disabled="true"[^>]*>Usa la configurazione del bot</button>', HTML)
    assert "Dati simulati, non di mercato" in re.search(r'<div[^>]*id="bt-mock"[^>]*hidden>(.*?)</div>', HTML, re.S).group(1)


def test_position_size_and_stop_fields_are_in_the_advanced_block():
    # Piano 13 e 37: quota investita (100 all'apertura) e stop (vuoti = spenti), testo con la tastiera decimale.
    block = re.search(r'<details id="bt-advanced"[^>]*>(.*?)</details>', HTML, re.S).group(1)
    for field, label, value in (("bt-size", "Quota investita (%)", "100"), ("bt-stop", "Stop loss (%)", ""),
                                ("bt-target", "Take profit (%)", ""), ("bt-trailing", "Trailing stop (%)", "")):
        assert HTML.count(f'id="{field}"') == 1, field
        tag = re.search(rf'<label>{re.escape(label)}<input id="{field}"[^>]*>', block)
        assert tag, f"{field} deve stare in «Opzioni avanzate» con l'etichetta {label}"
        tag = tag.group(0)
        assert 'type="text"' in tag and 'inputmode="decimal"' in tag and f'value="{value}"' in tag, tag
        assert "bt-decimal-note" in tag and "bt-stops-help" in tag, tag
    help_text = re.search(r'<div[^>]*id="bt-stops-help"[^>]*>(.*?)</div>', block, re.S).group(1)
    # Giro 10 (I23): il bot applica gli stop se impostati, dalla candela dopo quella dell'acquisto.
    assert "vuoti" in help_text and "STOP_LOSS_PCT, TAKE_PROFIT_PCT, TRAILING_PCT" in help_text and "dopo quella dell'acquisto" in help_text, help_text
    assert "il bot non li applica" not in HTML
    # La nota del risultato con gli stop attivi è nella scheda, nascosta all'apertura, e non è una regione viva.
    tag = re.search(r'<div[^>]*id="bt-stops"[^>]*>', HTML).group(0)
    assert "hidden" in tag and "aria-live" not in tag and "role=" not in tag, tag


@needs_node
def test_backtest_intervals_and_periods_are_the_ones_the_api_accepts():
    from utils.data_fetcher import BACKTEST_INTERVALS, BACKTEST_PERIODS, check_backtest_range

    assert run_js("[Object.keys(BT_INTERVALS), Object.keys(BT_PERIODS)]") == [list(BACKTEST_INTERVALS), list(BACKTEST_PERIODS)]
    allowed = run_js("Object.fromEntries(Object.keys(BT_INTERVALS).map(i => [i, Object.keys(BT_PERIODS).filter(p => periodAllowed(i, p))]))")
    for interval in BACKTEST_INTERVALS:
        for period in BACKTEST_PERIODS:
            try:
                check_backtest_range(period, interval)
                ok = True
            except ValueError:
                ok = False
            assert (period in allowed[interval]) == ok, (interval, period, ok)
    assert allowed["1m"] == ["1d", "5d", "7d"] and allowed["5m"] == ["1d", "5d", "7d", "1mo", "60d"]
    assert allowed["1h"] == [p for p in BACKTEST_PERIODS if p not in ("5y", "10y", "max")] and allowed["1d"] == list(BACKTEST_PERIODS)
    assert run_js("Object.keys(BT_INTERVALS).map(longestPeriod)") == ["7d", "60d", "60d", "60d", "2y", "2y", "max", "max", "max"]
    assert run_js("""[periodAllowed("90m", "5d"), periodAllowed("1d", "3d"), periodAllowed("toString", "1d"), periodAllowed("1d", "constructor"),
      periodAllowed(null, undefined), longestPeriod("90m")]""") == [False, False, False, False, False, None]


@needs_node
def test_dates_with_the_time_are_readable_and_daily_ones_are_unchanged():
    assert run_js("""[when("2025-03-03"), when("2026-11-27T13:35:00"), when("2026-11-27T09:05:00.123456"), when("2026-11-27T13:35:00+00:00"),
      when("2026-11-27T13:35:00Z"), when("2026-11-27T13:35"), when(null), when(undefined), when(""), when("boh"), when(12), when("<b>T")]""") == \
        ["2025-03-03", "2026-11-27 13:35", "2026-11-27 09:05", "2026-11-27 13:35", "2026-11-27 13:35", "2026-11-27 13:35",
         "—", "—", "—", "boh", "12", "<b>T"]
    # I dati intraday arrivano in UTC senza offset (o con offset zero). Un offset diverso da zero
    # non è UTC: resta scritto accanto all'ora, e la pagina non lo chiama «UTC».
    assert run_js("""[when("2026-11-27T09:30:00-05:00"), when("2026-11-27T15:00:00+0530"), when("2026-11-27T13:35:00-00:00"),
      when("2026-11-27T13:35:00+0000")]""") == ["2026-11-27 09:30 -05:00", "2026-11-27 15:00 +05:30", "2026-11-27 13:35", "2026-11-27 13:35"]
    assert run_js("""[timeKind("2025-03-03"), timeKind("2026-11-27T13:35:00"), timeKind("2026-11-27T13:35:00Z"), timeKind("2026-11-27T13:35:00+00:00"),
      timeKind("2026-11-27T09:30:00-05:00"), timeKind(null), timeKind("boh"), timeKind(5)]""") == \
        ["date", "utc", "utc", "utc", "offset", None, None, None]


@needs_node
def test_api_error_detail_is_plain_text():
    assert run_js("""[detailText("Con candele da 5m la fonte dà al massimo 60 giorni di storico.", 422),
      detailText([{ type: "less_than_equal", loc: ["query", "fee_bps"], msg: "Input should be less than or equal to 500", input: "900" }], 422),
      detailText([{ loc: ["query", "a"], msg: "uno" }, { loc: ["query", "b"], msg: "due" }], 422),
      detailText(undefined, 503), detailText(null, 500), detailText("", 500), detailText({ a: 1 }, 400), detailText([null, "x"], 422), detailText([], 422)]""") == [
        "Con candele da 5m la fonte dà al massimo 60 giorni di storico.",
        "fee_bps: Input should be less than or equal to 500", "a: uno; b: due",
        "HTTP 503", "HTTP 500", "HTTP 500", '{"a":1}', "null; x", "HTTP 422"]


@needs_node
def test_bot_config_reads_the_status_with_fallbacks_for_an_old_state_file():
    full = {"symbol": "BTC-USD", "params": {"short_window": 20, "long_window": 50, "fee_bps": 5.0, "slippage_bps": 0.0,
            "initial_capital": 10000.0, "position_size_pct": 100.0, "interval": "5m", "period": "5d"},
            "data_interval": "1h", "data_period": "1mo"}
    got = run_js("botConfig(%s)" % json.dumps(full))
    assert got == {"symbol": "BTC-USD", "short_window": 20, "long_window": 50, "initial_capital": 10000, "fee_bps": 5,
                   "slippage_bps": 0, "position_size_pct": 100, "interval": "5m", "period": "5d"}
    # Quota limitata a [0, 100] come fa il bot (uno stato vecchio può avere il valore grezzo); quantità fissa solo se > 0.
    sized = lambda **p: run_js("botConfig(%s)" % json.dumps({"symbol": "SPY", "params": p}))
    assert sized(position_size_pct=150) == {"symbol": "SPY", "position_size_pct": 100}
    assert sized(position_size_pct=-3, trade_quantity=0) == {"symbol": "SPY", "position_size_pct": 0}
    assert sized(position_size_pct=40, trade_quantity=2.5) == {"symbol": "SPY", "position_size_pct": 40, "trade_quantity": 2.5}
    assert sized(position_size_pct="40", trade_quantity=-1) == {"symbol": "SPY"}
    # Stato scritto prima che esistessero i campi nuovi: candele e periodo dal primo livello.
    old = {"symbol": "SPY", "params": {"short_window": 10, "long_window": 30, "fee_bps": 5}, "data_interval": "1d", "data_period": "2y"}
    assert run_js("botConfig(%s)" % json.dumps(old)) == {"symbol": "SPY", "short_window": 10, "long_window": 30, "fee_bps": 5,
                                                         "interval": "1d", "period": "2y"}
    # Mancano anche quelli: restano i valori del modulo (nessuna chiave inventata).
    assert run_js('botConfig({ symbol: "SPY", params: { short_window: 10 } })') == {"symbol": "SPY", "short_window": 10}
    assert run_js('botConfig({ symbol: " ", params: { short_window: "10", fee_bps: null, interval: 5, period: "" } })') is None
    assert run_js("[botConfig(null), botConfig(undefined), botConfig({}), botConfig([]), botConfig('x'), botConfig({ params: 3 })]") == [None] * 6


FIRST_QUERY = {"symbol": "SPY", "interval": "1d", "period": "2y", "short_window": "20", "long_window": "50",
               "initial_capital": "10000", "fee_bps": "5", "slippage_bps": "0", "execution": "next_open",
               "position_size_pct": "100"}


def test_backtest_request_always_carries_interval_period_and_costs_and_costs_ask_the_same(page):
    first, costs, form, later, later_costs, static = page("""
      const p = await loaded();
      const first = p.query("/api/backtest?"), form = p.form();
      await p.respond("/api/backtest", 200, BT());
      const costs = p.query("/api/backtest/costs");
      await p.respond("/api/backtest/costs", 200, { rows: [], break_even_brackets: [] });
      // Modulo cambiato: tutto ciò che c'è nel modulo va nelle due richieste.
      p.el("bt-symbol").value = "BTC-USD"; p.change("bt-interval", "5m"); p.el("bt-period").value = "5d";
      p.el("bt-short").value = "5"; p.el("bt-long").value = "9"; p.el("bt-capital").value = "2500.5";
      p.el("bt-fee").value = "7.5"; p.el("bt-slippage").value = "5"; p.el("bt-exec").value = "close";
      p.el("bt-run").click(); await p.settle();
      const later = p.query("/api/backtest?");
      p.el("bt-symbol").value = "DOPO";          // cambiato durante il calcolo: i costi chiedono ciò che ha chiesto il backtest
      await p.respond("/api/backtest", 200, BT());
      const laterCosts = p.query("/api/backtest/costs");
      // Senza server: gli stessi parametri arrivano al Python nel browser.
      const s = makePage({ staticSite: true }); await s.settle();
      let got = null;
      s.ctx.__seen = (q) => { got = Object.fromEntries(q.entries()); };
      s.run("staticGet = async (path, q) => { __seen(q); return new Promise(() => {}); }");
      s.run("backtest()"); await s.settle();
      return [first, costs, form, later, laterCosts, got];
    """)
    assert first == FIRST_QUERY, "all'apertura: SPY, giornaliero, 2 anni, con intervallo e periodo espliciti"
    assert costs == first, "i costi si calcolano sugli stessi parametri del backtest"
    assert {k: form[k] for k in FIRST_QUERY} == FIRST_QUERY
    assert later == {"symbol": "BTC-USD", "interval": "5m", "period": "5d", "short_window": "5", "long_window": "9",
                     "initial_capital": "2500.5", "fee_bps": "7.5", "slippage_bps": "5", "execution": "close",
                     "position_size_pct": "100"}
    assert later_costs == later
    assert static == FIRST_QUERY
    # Elenchi: ogni opzione ha il codice dell'API come valore e un nome leggibile.
    assert form["options"]["bt-exec"][0][0] == "next_open" and form["options"]["bt-exec"][1][0] == "close"
    assert "solo per confronto" in form["options"]["bt-exec"][1][1]
    assert ["5m", "5 minuti (5m)"] in form["options"]["bt-interval"] and ["2y", "2 anni (2y)"] in form["options"]["bt-period"]


def test_periods_not_allowed_for_the_interval_cannot_be_chosen(page):
    daily, five, one, hour, back, kept, forced, picked = page("""
      const p = await loaded();
      const out = [p.form()];
      p.change("bt-interval", "5m"); out.push(p.form());      // era 2y: non ammesso → il più lungo ammesso
      p.change("bt-interval", "1m"); out.push(p.form());      // era 60d → 7d
      p.el("bt-period").value = "5d";
      p.change("bt-interval", "1h"); out.push(p.form());      // 5d resta: è ammesso
      p.change("bt-interval", "1d"); p.el("bt-period").value = "10y";
      p.change("bt-interval", "60m"); out.push(p.form());     // 10y → 2y
      p.change("bt-interval", "1wk"); out.push(p.form());     // tutto ammesso, 2y resta
      // Un periodo non ammesso messo nel modulo senza passare dall'elenco (valori rimessi dal
      // browser dopo un ricaricamento): la richiesta non lo porta.
      await p.backtested(BT());
      p.change("bt-interval", "5m"); p.el("bt-period").value = "1y";
      p.el("bt-run").click(); await p.settle();
      out.push({ ...p.form(), query: p.query("/api/backtest?") });
      p.change("bt-period", "max"); out.push(p.form());
      return out;
    """)

    assert daily["disabled"] == [] and daily["period"] == "2y"
    assert five["disabled"] == ["3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max"] and five["period"] == "60d"
    assert one["disabled"] == ["1mo", "60d", "3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max"] and one["period"] == "7d"
    assert hour["disabled"] == ["5y", "10y", "max"] and hour["period"] == "5d"
    assert back["disabled"] == ["5y", "10y", "max"] and back["period"] == "2y"
    assert kept["disabled"] == [] and kept["period"] == "2y"
    assert forced["query"]["interval"] == "5m" and forced["query"]["period"] == "60d" and forced["period"] == "60d"
    assert picked["period"] == "60d", "anche scelto a comando, un periodo disattivato non resta nel modulo"


def test_use_bot_config_fills_the_form_and_runs_the_backtest(page):
    before, after, old, partial = page("""
      const bot = { symbol: "BTC-USD", data_interval: "5m", data_period: "5d", params: { short_window: 12, long_window: 26, fee_bps: 7.5,
        slippage_bps: 5, initial_capital: 2500, position_size_pct: 50, interval: "5m", period: "5d" } };
      const p = await loaded({}, STATUS(bot));
      await p.backtested(BT());
      p.el("bt-exec").value = "close";
      const before = { ...p.bt(), form: p.form(), sent: p.open("/api/backtest").length };
      p.el("bt-bot").click(); await p.settle();
      const after = { ...p.bt(), form: p.form(), query: p.query("/api/backtest?"), sent: p.open("/api/backtest?").length };
      // Stato scritto da una versione precedente: senza interval e period in params.
      const q = await loaded({}, STATUS({ symbol: "QQQ", data_interval: "1h", data_period: "1mo", params: { short_window: 10, long_window: 30, fee_bps: 5 } }));
      await q.backtested(BT());
      q.el("bt-capital").value = "777";
      q.el("bt-bot").click(); await q.settle();
      const old = { ...q.bt(), form: q.form(), query: q.query("/api/backtest?") };
      // Mancano anche data_interval e data_period: candele e periodo restano quelli del modulo.
      const r = await loaded({}, STATUS({ symbol: "QQQ", data_interval: undefined, data_period: undefined, params: { short_window: 10, long_window: 30 } }));
      await r.backtested(BT());
      r.change("bt-interval", "1wk"); r.el("bt-period").value = "5y";
      r.el("bt-bot").click(); await r.settle();
      return [before, after, old, { ...r.bt(), form: r.form(), query: r.query("/api/backtest?") }];
    """)
    assert not before["bt-bot"]["busy"], "arrivato lo stato il pulsante è attivo"
    assert before["sent"] == 0
    want = {"symbol": "BTC-USD", "interval": "5m", "period": "5d", "short_window": "12", "long_window": "26",
            "initial_capital": "2500", "fee_bps": "7.5", "slippage_bps": "5", "execution": "next_open", "position_size_pct": "50"}
    assert after["query"] == want and after["sent"] == 1, "il backtest parte subito, con i valori dello stato"
    assert {k: after["form"][k] for k in want} == {**want, "fee_bps": "7,5"}, \
        "anche la quota investita del bot (Piano 13); i decimali con la virgola, come li scrive chi usa il modulo"
    assert after["form"]["disabled"] == ["3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max"], "i periodi seguono le candele del bot"
    assert after["bt-run"]["busy"] and after["bt-bot"]["busy"], "durante il calcolo i due pulsanti sono occupati"
    assert after["bt-bot-note"]["text"] == "Configurazione del bot caricata: BTC-USD, candele 5m, periodo 5d, quota investita 50%."
    assert "il backtest il 100%" not in SCRIPT, "l'avviso di prima non è più vero: il backtest usa la quota del bot"
    assert old["query"] == {"symbol": "QQQ", "interval": "1h", "period": "1mo", "short_window": "10", "long_window": "30",
                            "initial_capital": "777", "fee_bps": "5", "slippage_bps": "0", "execution": "next_open",
                            "position_size_pct": "100"}
    assert partial["query"]["interval"] == "1wk" and partial["query"]["period"] == "5y" and partial["query"]["symbol"] == "QQQ"
    # Stato con solo alcuni parametri: la riga dice quali sono stati caricati.
    assert partial["bt-bot-note"]["text"] == \
        "Configurazione del bot caricata in parte: solo simbolo, SMA breve e SMA lunga (lo stato del bot non dice altro). Il resto del modulo è rimasto com'era."
    assert old["bt-bot-note"]["text"] == \
        "Configurazione del bot caricata in parte: solo simbolo, candele, periodo, SMA breve, SMA lunga e commissione (lo stato del bot non dice altro). Il resto del modulo è rimasto com'era."


def test_use_bot_config_with_candles_or_periods_the_backtest_does_not_have(page):
    odd, long, busy = page("""
      // Candele da 90 minuti: il backtest non le ha. Il resto si carica, il backtest non parte da solo.
      const p = await loaded({}, STATUS({ symbol: "QQQ", params: { short_window: 10, long_window: 30, interval: "90m", period: "60d" } }));
      await p.backtested(BT());
      p.el("bt-bot").click(); await p.settle();
      const odd = { ...p.bt(), form: p.form(), sent: p.open("/api/backtest?").length };
      // Periodo più lungo di quanto la fonte dà per quelle candele: ridotto come fa il bot.
      const q = await loaded({}, STATUS({ symbol: "QQQ", params: { short_window: 10, long_window: 30, interval: "5m", period: "2y" } }));
      await q.backtested(BT());
      q.el("bt-bot").click(); await q.settle();
      const long = { ...q.bt(), query: q.query("/api/backtest?") };
      // Durante un calcolo il clic non fa nulla: né il modulo cambia né parte un'altra richiesta.
      const r = await loaded({}, STATUS({ symbol: "QQQ", params: { short_window: 10, long_window: 30, interval: "5m", period: "5d" } }));
      r.el("bt-bot").click(); await r.settle();
      return [odd, long, { ...r.bt(), form: r.form(), sent: r.open("/api/backtest?").length }];
    """)
    assert odd["sent"] == 0 and not odd["bt-run"]["busy"]
    assert odd["form"]["symbol"] == "QQQ" and odd["form"]["short_window"] == "10" and odd["form"]["interval"] == "1d" and odd["form"]["period"] == "2y"
    assert "90m" in odd["bt-bot-note"]["text"] and "scegli candele e periodo" in odd["bt-bot-note"]["text"]
    assert long["query"]["interval"] == "5m" and long["query"]["period"] == "60d"
    assert "il periodo 2y del bot non è disponibile con candele da 5m" in long["bt-bot-note"]["text"]
    assert busy["sent"] == 1 and busy["form"]["symbol"] == "SPY" and busy["bt-bot"]["busy"]


def test_use_bot_config_is_disabled_with_a_reason_when_the_status_is_missing(page):
    start, error, back, none, empty = page("""
      const p = makePage(); await p.settle();
      const start = { ...p.bt(), sent: p.open("/api/backtest?").length };
      await p.respond("/api/status", 500, { detail: "guasto" });
      await p.respond("/api/logs", 200, LOGS());
      await p.backtested(BT());
      p.el("bt-bot").click(); await p.settle();
      const error = { ...p.bt(), sent: p.open("/api/backtest?").length };
      await p.tick(); await p.respond("/api/status", 200, STATUS()); await p.respond("/api/logs", 200, LOGS());
      const back = p.bt();
      // Senza server, il bot non ha ancora scritto lo stato.
      const s = makePage({ staticSite: true }); await s.settle();
      await s.respond("state/status.json", 404, null); await s.respond("state/logs.json", 404, null);
      // Uno stato senza nulla di utilizzabile.
      const e = await loaded({}, STATUS({ symbol: null, params: {}, data_interval: null, data_period: null }));
      await e.backtested(BT());
      return [start, error, back, s.bt(), e.bt()];
    """)
    assert start["bt-bot"]["busy"], "prima che arrivi lo stato il pulsante è disattivato"
    assert error["bt-bot"]["busy"] and error["sent"] == 0, "senza stato il clic non fa partire nulla"
    assert error["bt-bot-note"]["text"] == "Configurazione del bot non disponibile: lo stato del bot non si carica (vedi «Stato del bot»)."
    assert not back["bt-bot"]["busy"] and "non disponibile" not in back["bt-bot-note"]["text"], "tornato lo stato, il pulsante torna attivo"
    assert none["bt-bot"]["busy"] and "non ha ancora scritto il suo stato" in none["bt-bot-note"]["text"]
    assert empty["bt-bot"]["busy"]
    assert empty["bt-bot-note"]["text"] == "Configurazione del bot non disponibile: lo stato del bot non contiene parametri utilizzabili."
    assert "non ha ancora scritto" not in empty["bt-bot-note"]["text"]


# Risposta vera di /api/backtest?symbol=BTC-USD&interval=5m&period=5d con dati mock, accorciata.
INTRADAY = """BT({ start: "2026-11-24T00:45:00", end: "2026-11-28T20:35:00", data_start: "2026-11-23T20:40:00", bars: 1391, bars_per_year: 105120 },
  { symbol: "BTC-USD", interval: "5m", period: "5d",
    equity_curve: [{ date: "2026-11-24T00:45:00", equity: 10000.0, benchmark: 10000.0, in_market: 0 },
                   { date: "2026-11-24T00:50:00", equity: 10026.24, benchmark: 10026.24, in_market: 1 },
                   { date: "2026-11-24T00:55:00", equity: 10011.1, benchmark: 10030.0, in_market: 0 }],
    trades: [{ date: "2026-11-24T00:50:00", side: "BUY", price: 100.0335 }, { date: "2026-11-24T00:55:00", side: "SELL", price: 99.7022 }],
    round_trips: [TRIP({ entry_time: "2026-11-24T00:50:00", exit_time: "2026-11-24T03:05:00" }),
                  TRIP({ entry_time: "2026-11-28T19:10:00", exit_time: "2026-11-28T20:35:00", status: "open" })] })"""


def test_intraday_backtest_shows_date_and_time_in_notes_chart_and_trades(page):
    u, c = page("""
      const p = await loaded();
      const view = await p.backtested(%s);
      return [view, p.chart()];
    """ % INTRADAY)
    assert u["bt-params"]["text"].startswith("Risultati per BTC-USD · candele 5m · periodo 5d · SMA 20/50")
    assert u["bt-period-note"]["text"] == \
        "Valutato dal 2026-11-24 00:45 al 2026-11-28 20:35 (ora UTC): 1.391 barre (49 barre di riscaldamento escluse, dati dal 2026-11-23 20:40)."
    # Asse e tooltip: le etichette del grafico hanno data e ora leggibili e sono tutte diverse.
    assert c["labels"] == ["2026-11-24 00:45", "2026-11-24 00:50", "2026-11-24 00:55"]
    # L'ora è UTC e la pagina lo dice: nel titolo del tooltip, sotto l'asse, nel nome del grafico e nelle colonne dei trade.
    assert c["title"] == "2026-11-24 00:45 UTC" and c["xTitle"] == {"display": True, "text": "Ora UTC", "color": "#8b95a1"}
    assert "(ora UTC)" in c["aria"]
    head = re.search(r"<thead>.*?</thead>", u["trades"]["html"], re.S).group(0)
    assert [text_of(h).strip() for h in re.findall(r"<th[^>]*>.*?</th>", head)][:3] == ["Ingresso (UTC)", "Uscita (UTC)", "Barre"]
    assert c["radius"] == [0, 5, 5] and c["rotation"] == [0, 0, 180], "i marker restano sulla barra d'esecuzione"
    assert "2026-11-24 00:45" in c["aria"] and "2026-11-24 00:55" in c["aria"] and "T00" not in c["aria"]
    rows = trade_rows(u)
    assert cells(rows[0])[:2] == ["2026-11-28 19:10", "— (ultimo close)"]
    assert cells(rows[1])[:2] == ["2026-11-24 00:50", "2026-11-24 03:05"]
    for part in BT_PARTS:
        assert not re.search(r"\dT\d", u[part]["text"]), (part, "resta una data ISO grezza")


def test_simulated_data_have_a_visible_warning_and_the_snapshot_date_only_for_snapshots(page):
    mock, real, snapshot, odd, failed = page("""
      const p = await loaded();
      const out = [await p.backtested(BT())];
      for (const extra of [{ data_source: "yahoo" }, { data_source: "snapshot", data_as_of: "2026-11-27T00:00:00" },
                           { data_source: "mock", data_as_of: "2026-11-27T00:00:00" }]) {
        p.run("backtest()"); await p.settle();
        out.push(await p.backtested(BT({}, extra)));
      }
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested({ detail: "no" }, 422));
      return out;
    """)
    assert not mock["bt-mock"]["hidden"], "con dati mock l'avviso si vede"
    assert real["bt-mock"]["hidden"] and tiles(real)["Dati"] == ["yahoo", ""]
    assert snapshot["bt-mock"]["hidden"] and tiles(snapshot)["Dati"] == ["snapshot al 2026-11-27", ""]
    # Senza server con candele non giornaliere il calcolo usa la serie mock: la data dello snapshot non c'entra.
    assert not odd["bt-mock"]["hidden"] and tiles(odd)["Dati"] == ["mock", ""]
    assert failed["bt-mock"]["hidden"], "dopo un errore l'avviso del backtest di prima sparisce"
    assert 'out.data_source === "snapshot"' in function_body("staticGet")


def test_backtest_errors_from_the_server_are_shown_as_they_arrive(page):
    text, listed, bare, costs = page("""
      const p = await loaded();
      const out = [];
      const detail = "Con candele da 5m la fonte dà al massimo 60 giorni di storico: period=1y non è disponibile (validi: 1d, 5d, 7d, 1mo, 60d).";
      out.push(await p.backtested({ detail }, 422));
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested({ detail: [{ type: "less_than_equal", loc: ["query", "fee_bps"], msg: "Input should be less than or equal to 500", input: "900" }] }, 422));
      p.run("backtest()"); await p.settle();
      await p.respond("/api/backtest", 502, null, { json: false });      // pagina HTML di un proxy
      out.push(p.bt());
      p.run("backtest()"); await p.settle();
      await p.respond("/api/backtest", 200, BT());
      await p.respond("/api/backtest/costs", 422, { detail });
      out.push(p.bt());
      return out;
    """)
    detail = "Con candele da 5m la fonte dà al massimo 60 giorni di storico: period=1y non è disponibile (validi: 1d, 5d, 7d, 1mo, 60d)."
    assert text["bt-params"]["text"] == "Errore: " + detail and text["bt-params"]["html"] == ""
    assert listed["bt-params"]["text"] == "Errore: fee_bps: Input should be less than or equal to 500"
    assert bare["bt-params"]["text"] == "Errore: HTTP 502"
    assert costs["costs"]["text"] == "Errore: " + detail and costs["costs"]["html"] == ""


# ---------------------------------------- Correzioni dal secondo giro di revisione
def test_backtest_request_that_never_answers_becomes_an_error_and_frees_the_button(page):
    waiting, late, again, costs, static = page("""
      const p = await loaded();
      const waiting = { ...p.bt(), timers: p.timers() };
      await p.fireTimers();                                   // passano i 120 secondi
      const late = { ...p.bt(), chart: p.chart(), open: p.open("/api/backtest").length };
      // Il pulsante funziona di nuovo; la risposta della prima richiesta, se mai arrivasse, non conta.
      p.el("bt-run").click(); await p.settle();
      const again = { ...(await p.backtested(BT())), sent: p.query("/api/backtest?") };
      // Anche i costi che non rispondono mai finiscono in un errore, senza toccare il resto.
      p.run("backtest()"); await p.settle();
      await p.respond("/api/backtest", 200, BT());
      const during = p.bt().costs.text;
      await p.fireTimers();
      const costs = { ...p.bt(), during };
      // Senza server, con Python che non finisce di caricarsi: limite più lungo, poi errore e si può riprovare.
      const s = makePage({ staticSite: true }); await s.settle();
      s.run("importPyodide = () => new Promise(() => {})");
      s.run("backtest()"); await s.settle();
      const timers = s.timers();
      await s.fireTimers();
      return [waiting, late, again, costs, { ...s.bt(), timers, pyReady: s.run("pyReady") }];
    """)
    assert waiting["bt-run"]["busy"] and waiting["bt-run"]["text"] == "Calcolo…" and waiting["cardBusy"] == "true"
    assert 120000 in waiting["timers"], "il backtest ha un tempo massimo di 120 secondi"
    assert late["bt-params"]["text"] == "Errore: nessuna risposta entro 120 secondi. Riprova."
    assert not late["bt-run"]["busy"] and late["bt-run"]["text"] == "Esegui backtest" and late["cardBusy"] == "false"
    assert late["metrics"]["text"] == "" and late["chart"]["live"] == 0 and late["costs"]["text"] == "—"
    assert late["open"] == 0, "la richiesta appesa viene interrotta"
    assert tiles(again)["Rendimento %"][0] == "1,06" and again["sent"] == FIRST_QUERY
    assert costs["during"] == "Calcolo in corso…", "mentre i costi arrivano la tabella lo dice"
    assert costs["costs"]["text"] == "Errore: nessuna risposta entro 120 secondi. Riprova."
    assert tiles(costs)["Rendimento %"][0] == "1,06" and not costs["bt-run"]["busy"]
    assert 300000 in static["timers"] and 120000 not in static["timers"], "durante il caricamento di Python il limite è più lungo"
    assert static["bt-params"]["text"] == \
        "Errore: Python non si è caricato nel browser entro 300 secondi. Riprova; se succede ancora, ricarica la pagina."
    assert not static["bt-run"]["busy"] and static["pyReady"] is None, "il prossimo tentativo ricarica Python da capo"


def test_backtest_late_answer_after_the_timeout_changes_nothing(page):
    u = page("""
      const p = makePage(); await p.settle();
      await p.respond("/api/status", 200, STATUS()); await p.respond("/api/logs", 200, LOGS());
      // La pagina in prova non interrompe la richiesta (fetch senza AbortController): la risposta arriva dopo il tempo massimo.
      const sent = p.open("/api/backtest")[0];
      sent.opts.signal = null;
      await p.fireTimers();
      const before = p.bt();
      sent.done = true;
      sent.resolve({ ok: true, status: 200, json: async () => BT() });
      await p.settle();
      return [before, p.bt(), p.open("/api/backtest/costs").length];
    """)
    assert u[0]["bt-params"]["text"].startswith("Errore: nessuna risposta entro 120 secondi")
    assert u[1]["bt-params"]["text"] == u[0]["bt-params"]["text"] and u[1]["metrics"]["text"] == ""
    assert not u[1]["bt-run"]["busy"]


def test_cost_table_colours_follow_the_number_as_it_is_shown(page):
    u = page("""
      const p = await loaded();
      await p.respond("/api/backtest", 200, BT());
      const cell = (m, r) => ({ fee_multiplier: m, slippage_bps: 0, total_return_pct: r, sharpe_ratio: 0 });
      await p.respond("/api/backtest/costs", 200, { rows: [cell(1, -0.004), cell(2, 0), cell(3, 0.004), cell(4, -0.005001), cell(5, 0.005), cell(6, "x")],
        break_even_brackets: [] });
      return p.bt();
    """)
    row = re.findall(r"<tr>.*?</tr>", u["costs"]["html"], re.S)[1]
    found = [(tone, text) for tone, text in re.findall(r'<td(?: class="(pos|neg)")?[^>]*>(.*?)</td>', row)]
    # −0,004 e 0 si leggono «0,00»: né colore né «-0,00».
    assert found == [("", "0,00"), ("", "0,00"), ("", "0,00"), ("neg", "-0,01"), ("pos", "0,01"), ("", "—")]


def test_the_short_row_is_announced_and_the_card_is_busy_while_computing(page):
    busy, done, failed = page("""
      const p = await loaded();
      const out = [p.bt()];
      out.push(await p.backtested(BT()));
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested({ detail: "no" }, 422));
      return out;
    """)
    assert busy["cardBusy"] == "true" and busy["bt-params"]["text"] == "", "durante il calcolo la riga è vuota: nessun annuncio a metà"
    assert done["cardBusy"] == "false" and done["bt-params"]["text"].startswith("Risultati per SPY")
    assert "error" not in done["bt-params"]["cls"] and not done["bt-params"]["hidden"]
    assert failed["cardBusy"] == "false" and failed["bt-params"]["text"] == "Errore: no" and "error" in failed["bt-params"]["cls"]
    assert not failed["bt-params"]["hidden"], "la riga annunciata resta sempre in pagina"
    assert 'setAttribute("aria-busy"' in function_body("setBusy")


def test_old_api_without_trade_counts_in_the_metrics(page):
    counted, unknown = page("""
      const p = await loaded();
      const old = BT(); delete old.metrics.round_trips; delete old.metrics.open_trades;
      const counted = await p.backtested(old);                // la tabella dei trade c'è: si contano le sue righe
      p.run("backtest()"); await p.settle();
      const none = BT(); delete none.metrics.round_trips; delete none.metrics.open_trades; delete none.round_trips;
      return [counted, await p.backtested(none)];
    """)
    assert tiles(counted)["Trade"] == ["3", "2 chiusi, 1 aperto"]
    assert "meno di 30 trade chiusi (2):" in counted["bt-sample"]["text"]
    assert tiles(unknown)["Trade"] == ["—", ""], "senza conteggio niente sottotitolo"
    assert "(—)" not in unknown["bt-sample"]["text"] and "meno di 30 trade chiusi:" in unknown["bt-sample"]["text"]


@needs_node
def test_num_without_digits_never_writes_minus_zero():
    assert run_js("[num(-0), num(-0.00001), num(-0.00004), num(-0.00005), num(0.00001), num(-1.23456), num(1234.5), num(-0, 2)]") == \
        ["0", "0", "0", "-0,0001", "0", "-1,2346", "1.234,5", "0,00"]


def test_canvas_name_describes_a_chart_only_when_one_is_drawn(page):
    drawn, cleared, without = page("""
      const p = await loaded();
      await p.backtested(BT());
      const drawn = p.el("chart").getAttribute("aria-label");
      p.run("backtest()"); await p.settle();
      await p.backtested({ detail: "no" }, 422);
      const cleared = p.el("chart").getAttribute("aria-label");
      const q = await loaded({ chartLib: false });           // Chart.js non caricato (CDN non raggiungibile)
      const view = await q.backtested(BT());
      return [drawn, cleared, { label: q.el("chart").getAttribute("aria-label"), tiles: view.metrics.html.split('class="metric"').length - 1 }];
    """)
    default = re.search(r'<canvas id="chart"[^>]*aria-label="([^"]*)"', HTML).group(1)
    assert "SPY" in drawn and "2025-03-03" in drawn
    assert cleared == default and "nessun grafico" in default
    assert without["label"] == default and without["tiles"] == 9, "senza Chart.js il resto della scheda c'è, e il canvas non descrive un grafico"


def test_answer_that_is_not_json_is_not_called_unreachable(page):
    bad, costs = page("""
      const p = await loaded();
      await p.respond("/api/backtest", 200, null, { json: false });
      const bad = p.bt();
      p.run("backtest()"); await p.settle();
      await p.respond("/api/backtest", 200, BT());
      await p.respond("/api/backtest/costs", 200, null, { json: false });
      return [bad, p.bt()];
    """)
    assert bad["bt-params"]["text"] == "Errore: risposta non valida." and not bad["bt-run"]["busy"]
    assert costs["costs"]["text"] == "Errore: risposta non valida."
    for view in (bad, costs):
        assert "non raggiungibile" not in view["bt-params"]["text"] + view["costs"]["text"]


# ------------------------------- Correzioni dopo QA e revisione del modulo (punto 7)
def test_daily_backtest_does_not_talk_about_utc(page):
    u, c, offset, oc = page("""
      const p = await loaded();
      const daily = await p.backtested(BT());
      const dc = p.chart();
      p.run("backtest()"); await p.settle();
      // Dati con un offset diverso da zero: non sono UTC, e l'offset resta visibile.
      const body = BT({ start: "2026-11-27T09:30:00-05:00", end: "2026-11-27T16:00:00-05:00", data_start: "2026-11-26T09:30:00-05:00" },
        { interval: "5m", period: "5d", equity_curve: [{ date: "2026-11-27T09:30:00-05:00", equity: 1, benchmark: 1, in_market: 0 }],
          trades: [], round_trips: [TRIP({ entry_time: "2026-11-27T09:35:00-05:00", exit_time: "2026-11-27T10:00:00-05:00" })] });
      return [daily, dc, await p.backtested(body), p.chart()];
    """)
    for part in BT_PARTS:
        assert "UTC" not in u[part]["text"], part
    assert c["title"] == "2025-03-03" and not (c["xTitle"] or {}).get("display") and "UTC" not in c["aria"]
    assert "UTC" not in offset["bt-period-note"]["text"] and "2026-11-27 09:30 -05:00" in offset["bt-period-note"]["text"]
    assert "(UTC)" not in offset["trades"]["html"] and "2026-11-27 09:35 -05:00" in offset["trades"]["html"]
    assert oc["title"] == "2026-11-27 09:30 -05:00" and not (oc["xTitle"] or {}).get("display")


def test_bot_note_says_how_the_bot_sizes_positions(page):
    # La quota investita del bot va nel modulo e nella richiesta (Piano 13); con una quantità fissa
    # (TRADE_QUANTITY) la riga lo dice; un bot senza stop (giro 10: STOP_LOSS_PCT… spenti) li svuota nel modulo.
    half, full, odd, fixed, none, old = page("""
      const out = [];
      const base = { short_window: 12, long_window: 26, fee_bps: 5, slippage_bps: 0, initial_capital: 10000, interval: "5m", period: "5d" };
      for (const extra of [{ position_size_pct: 50 }, { position_size_pct: 100, trade_quantity: 0 }, { position_size_pct: "x" },
                           { position_size_pct: 30, trade_quantity: 2.5 }, { position_size_pct: 0, trade_quantity: 0 },
                           { position_size_pct: 150 }]) {
        const p = await loaded({}, STATUS({ symbol: "BTC-USD", params: { ...base, ...extra } }));
        await p.backtested(BT());
        p.el("bt-size").value = "75"; p.el("bt-stop").value = "2"; p.el("bt-target").value = ""; p.el("bt-trailing").value = "3,5";
        p.el("bt-bot").click(); await p.settle();
        out.push({ ...p.bt(), query: p.query("/api/backtest?"), form: p.form(), sent: p.open("/api/backtest?").length });
      }
      return out;
    """)
    assert half["bt-bot-note"]["text"] == ("Configurazione del bot caricata: BTC-USD, candele 5m, periodo 5d, quota investita 50%. "
                                           "Stop svuotati: stop spenti nel bot.")
    assert half["query"]["position_size_pct"] == "50" and half["form"]["position_size_pct"] == "50"
    for view in (half, full, odd, fixed, none, old):
        assert view["sent"] == 1
        assert not {"stop_loss_pct", "take_profit_pct", "trailing_pct"} & set(view["query"]), view["query"]
        assert [view["form"][k] for k in ("stop_loss_pct", "take_profit_pct", "trailing_pct")] == ["", "", ""]
    assert full["bt-bot-note"]["text"] == "Configurazione del bot caricata: BTC-USD, candele 5m, periodo 5d. Stop svuotati: stop spenti nel bot."
    assert full["query"]["position_size_pct"] == "100"
    # Quota illeggibile: il resto è caricato, la quota del modulo resta com'era (75) e la riga lo dice.
    assert odd["query"]["position_size_pct"] == "75"
    assert odd["bt-bot-note"]["text"].startswith("Configurazione del bot caricata in parte: solo simbolo, candele, periodo, SMA breve, "
                                                 "SMA lunga, capitale, commissione e slippage (lo stato del bot non dice altro).")
    # Quantità fissa (giro 4): il backtest passa al motore a eventi con la quantità del bot; la quota resta nel modulo.
    assert fixed["query"]["position_size_pct"] == "30"
    assert fixed["query"]["engine"] == "events" and fixed["query"]["trade_quantity"] == "2.5"
    assert (fixed["form"]["engine"], fixed["form"]["trade_quantity"]) == ("events", "2,5")
    assert fixed["bt-bot-note"]["text"] == ("Configurazione del bot caricata: BTC-USD, candele 5m, periodo 5d. "
        "Il bot compra una quantità fissa (2,5): il backtest usa il motore a eventi, con gli ordini veri del PaperBroker. "
        "Stop svuotati: stop spenti nel bot.")
    # Senza quantità fissa il motore torna vettorizzato e la quantità a 0: la richiesta è quella di sempre.
    for view in (half, full, odd, none, old):
        assert "engine" not in view["query"] and "trade_quantity" not in view["query"], view["query"]
        assert (view["form"]["engine"], view["form"]["trade_quantity"]) == ("vectorized", "0")
    # Il bot non investe (quota 0): il backtest non può usare 0, resta la quota del modulo.
    assert none["query"]["position_size_pct"] == "75"
    assert none["bt-bot-note"]["text"] == ("Configurazione del bot caricata: BTC-USD, candele 5m, periodo 5d. "
        "Il bot non investe (quota 0%): il backtest usa la quota del modulo, 75%. Stop svuotati: stop spenti nel bot.")
    # Uno stato scritto prima che /api/status limitasse la quota (150): il bot investiva il 100%.
    assert old["query"]["position_size_pct"] == "100"


def test_bot_note_without_stops_to_clear_does_not_talk_about_them(page):
    u = page("""
      const p = await loaded({}, STATUS({ symbol: "SPY", params: { short_window: 20, long_window: 50, fee_bps: 5, slippage_bps: 0,
        initial_capital: 10000, position_size_pct: 100, trade_quantity: 0, interval: "1d", period: "2y" } }));
      await p.backtested(BT());
      p.el("bt-bot").click(); await p.settle();
      return p.bt();
    """)
    assert u["bt-bot-note"]["text"] == "Configurazione del bot caricata: SPY, candele 1d, periodo 2y."


def test_bot_period_the_backtest_does_not_have_loads_the_rest_and_does_not_run(page):
    u = page("""
      const p = await loaded({}, STATUS({ symbol: "QQQ", params: { short_window: 10, long_window: 30, interval: "1d", period: "3y" } }));
      await p.backtested(BT());
      p.change("bt-interval", "1wk");
      p.el("bt-bot").click(); await p.settle();
      return { ...p.bt(), form: p.form(), sent: p.open("/api/backtest?").length };
    """)
    assert u["sent"] == 0 and not u["bt-run"]["busy"], "non parte un backtest «max» al posto di quello del bot"
    assert u["form"]["symbol"] == "QQQ" and u["form"]["short_window"] == "10" and u["form"]["long_window"] == "30"
    assert u["form"]["interval"] == "1wk" and u["form"]["period"] == "2y", "candele e periodo restano quelli del modulo"
    assert "3y" in u["bt-bot-note"]["text"] and "scegli candele e periodo" in u["bt-bot-note"]["text"]


def test_bot_note_goes_back_to_neutral_when_the_form_is_edited(page):
    loaded_note, after_input, after_change, neutral = page("""
      const bot = { symbol: "BTC-USD", params: { short_window: 12, long_window: 26, fee_bps: 5, slippage_bps: 0, initial_capital: 10000,
        position_size_pct: 100, interval: "5m", period: "5d" } };
      const p = await loaded({}, STATUS(bot));
      await p.backtested(BT());
      const neutral = p.bt()["bt-bot-note"].text;
      p.el("bt-bot").click(); await p.settle(); await p.backtested(BT());
      const first = p.bt()["bt-bot-note"].text;
      await p.tick(); await p.respond("/api/status", 200, STATUS(bot)); await p.respond("/api/logs", 200, LOGS());
      const kept = p.bt()["bt-bot-note"].text;                 // il giro periodico non la cancella
      p.input("bt-symbol", "SPY");
      const afterInput = p.bt()["bt-bot-note"].text;
      p.el("bt-bot").click(); await p.settle(); await p.backtested(BT());
      p.change("bt-interval", "1d");
      return [[first, kept], afterInput, p.bt()["bt-bot-note"].text, neutral];
    """)
    assert loaded_note[0].startswith("Configurazione del bot caricata") and loaded_note[1] == loaded_note[0]
    assert after_input == neutral and after_change == neutral and "caricata" not in neutral


def test_hostile_bot_symbol_never_becomes_markup_in_the_bot_note(page):
    u, markup = page("""
      const evil = "<img onerror=a()>";
      const p = await loaded({}, STATUS({ symbol: evil, params: { short_window: 12, long_window: 26, fee_bps: 5, slippage_bps: 0,
        initial_capital: 10000, position_size_pct: 100, interval: "5m", period: "5d" } }));
      await p.backtested(BT());
      p.el("bt-bot").click(); await p.settle();
      return [{ ...p.bt(), query: p.query("/api/backtest?") }, p.look().markup];
    """)
    note = u["bt-bot-note"]
    assert note["text"] == "Configurazione del bot caricata: <img onerror=a()>, candele 5m, periodo 5d." and note["html"] == ""
    assert u["query"]["symbol"] == "<img onerror=a()>", "il simbolo va all'API com'è: è l'API a rispondere"
    assert "<img" not in markup
    assert "innerHTML" not in function_body("useBotConfig") and "innerHTML" not in function_body("syncBotButton")


def test_period_changed_by_the_page_is_said_in_a_visible_line_that_is_not_live(page):
    start, five, picked, hour, back = page("""
      const p = await loaded();
      const out = [p.bt()];
      p.change("bt-interval", "5m"); out.push(p.bt());        // 2y → 60d
      p.change("bt-period", "5d"); out.push(p.bt());          // scelta della persona: la riga sparisce
      p.el("bt-period").value = "10y"; p.change("bt-interval", "1h"); out.push(p.bt());
      p.change("bt-interval", "1d"); out.push(p.bt());        // nulla da cambiare: la riga sparisce
      return out;
    """)
    assert start["bt-period-auto"]["hidden"]
    assert not five["bt-period-auto"]["hidden"]
    assert five["bt-period-auto"]["text"] == "Periodo portato a 60 giorni: è il massimo con candele da 5 minuti."
    assert picked["bt-period-auto"]["hidden"] and picked["bt-period-auto"]["text"] == ""
    assert hour["bt-period-auto"]["text"] == "Periodo portato a 2 anni: è il massimo con candele da 1 ora."
    assert back["bt-period-auto"]["hidden"]
    tag = re.search(r'<div[^>]*id="bt-period-auto"[^>]*>', HTML).group(0)
    assert "aria-live" not in tag and "role=" not in tag and "hidden" in tag
    # Una sola regione viva per il backtest: la riga breve. L'altra è il riepilogo dello storico (voce 21), che cambia
    # solo dopo un'azione della persona (togliere o cancellare prove) e riceve il fuoco.
    card = re.search(r"<h2>Backtest.*?</section>", HTML, re.S).group(0)
    # Giro 7: anche gli esiti finali degli studi (annullamento, errori) si annunciano, da una regione che resta in pagina.
    assert re.findall(r'id="([\w-]+)"[^>]*(?:role="status"|aria-live)', card) == ["bt-params", "history-status", "studies-live"]
    assert "history-status" not in function_body("drawHistory") and "history-status" not in function_body("rememberBacktest")
    assert 'role="status"' not in re.search(r'<div[^>]*id="bt-pending"[^>]*>', HTML).group(0)


def test_status_shows_why_the_last_order_was_skipped(page):
    skipped, none, old, evil, odd = page("""
      const out = [];
      const why = "BUY saltato: quantità nulla per BTC-USD";
      for (const sig of [{ action: "BUY", close: 101.5, skipped: why }, { action: "HOLD", close: 101.5, skipped: null },
                         { action: "HOLD", close: 101.5 }, { action: "BUY", close: 1, skipped: '<img src=x onerror="alert(1)">' },
                         { action: "BUY", close: 1, skipped: { a: 1 } }]) {
        const p = await loaded({}, STATUS({ last_signal: sig }));
        out.push({ ...p.look(), html: p.el("status").innerHTML });
      }
      return out;
    """)
    assert "Ultimo ordine saltato" in skipped["status"] and "BUY saltato: quantità nulla per BTC-USD" in skipped["status"]
    assert "<span>Ultimo ordine saltato</span><span>BUY saltato: quantità nulla per BTC-USD</span>" in skipped["html"]
    for view in (none, old, odd):
        assert "saltato" not in view["status"], "senza motivo (o con uno stato vecchio) la riga non c'è"
        assert view["state"]["status"] == "ok"
    assert "<img" not in evil["html"] and "&lt;img" in evil["html"]


def test_no_timer_is_left_alive_after_an_answer(page):
    before, after, failed, costs_only = page("""
      const p = await loaded();
      const before = p.timers();
      await p.backtested(BT());
      const after = p.timers();
      p.run("backtest()"); await p.settle();
      await p.backtested({ detail: "no" }, 422);
      const failed = p.timers();
      p.run("backtest()"); await p.settle();
      await p.respond("/api/backtest", 200, BT());
      return [before, after, failed, p.timers()];
    """)
    assert before.count(120000) == 2, "richiesta e attesa hanno ciascuna il suo tempo massimo"
    assert after == [] and failed == [], "arrivata la risposta non resta nessun timer"
    assert costs_only.count(120000) == 2, "restano solo quelli dei costi, ancora in corso"


# ------------------------------------------------ Validazione nel browser, in italiano
VALID = {"symbol": "SPY", "short_window": "20", "long_window": "50", "initial_capital": "10000", "fee_bps": "5", "slippage_bps": "0",
         "position_size_pct": "100"}
NO_STOPS = {"stop_loss_pct": "", "take_profit_pct": "", "trailing_pct": ""}


def check_form(**changes):
    return run_js("checkValues(%s)" % json.dumps({**VALID, **changes}))


@needs_node
def test_form_values_are_checked_in_italian_before_sending():
    ok = check_form()
    assert ok["errors"] == [] and ok["values"] == {**VALID, **NO_STOPS, "trade_quantity": ""}
    one = lambda **c: [(e["field"], e["text"]) for e in check_form(**c)["errors"]]
    assert one(symbol="  ") == [("symbol", "Simbolo: scrivi un simbolo, per esempio SPY o BTC-USD.")]
    assert one(symbol="X" * 21) == [("symbol", "Simbolo: al massimo 20 caratteri.")]
    assert check_form(symbol=" spy ")["values"]["symbol"] == "spy"
    for bad in ("", "abc", "20.5", "0", "401", "-3", "1e2"):
        assert one(short_window=bad) == [("short_window", "SMA breve: scrivi un numero intero tra 1 e 400.")], bad
    for bad in ("", "1", "501", "50,0"):
        assert one(long_window=bad, short_window="1") == [("long_window", "SMA lunga: scrivi un numero intero tra 2 e 500.")], bad
    assert one(short_window="60") == [("short_window", "SMA breve deve essere minore di SMA lunga (ora 60 e 50).")]
    assert one(short_window="50") == [("short_window", "SMA breve deve essere minore di SMA lunga (ora 50 e 50).")]
    for bad in ("", "abc", "0", "0,5", "1000000000001", "-1", "1e3", "1.000,50", "1,2,3", "12 000"):
        assert one(initial_capital=bad) == [("initial_capital", "Capitale iniziale: scrivi un numero tra 1 e 1000000000000.")], bad
    for bad in ("", "x", "500,01", "-1", "501"):
        assert one(fee_bps=bad) == [("fee_bps", "Commissione (bps): scrivi un numero tra 0 e 500.")], bad
        assert one(slippage_bps=bad) == [("slippage_bps", "Slippage (bps): scrivi un numero tra 0 e 500.")], bad
    # Più errori insieme, nell'ordine dei campi.
    assert [f for f, _ in one(symbol="", short_window="x", fee_bps="x")] == ["symbol", "short_window", "fee_bps"]
    # Ciò che non è un testo (campo mancante) è un errore, non un'eccezione.
    assert len(run_js("checkValues({})")["errors"]) == 7 and len(run_js("checkValues(null)")["errors"]) == 7, \
        "gli stop vuoti sono spenti, non un errore; la quota investita invece serve"


@needs_node
def test_position_size_and_stops_are_checked_with_the_api_limits():
    # Stessi limiti di BacktestRequest: quota 0 < v ≤ 100; stop e trailing 0 < v < 100; target 0 < v ≤ 1000; stop vuoti = spenti.
    one = lambda **c: [(e["field"], e["text"]) for e in check_form(**c)["errors"]]
    got = check_form(position_size_pct="50,5", stop_loss_pct=" 2,5 ", take_profit_pct="1000", trailing_pct="99.9")
    assert got["errors"] == [] and got["values"] == {**VALID, "position_size_pct": "50.5", "stop_loss_pct": "2.5",
                                                     "take_profit_pct": "1000", "trailing_pct": "99.9", "trade_quantity": ""}
    assert check_form(position_size_pct="100", stop_loss_pct="   ")["values"]["stop_loss_pct"] == ""
    for bad in ("", "0", "0,0", "100,01", "101", "-5", "x", "1e2"):
        assert one(position_size_pct=bad) == [("position_size_pct",
            "Quota investita (%): scrivi un numero maggiore di 0 e al massimo 100.")], bad
    for field, label, what in (("stop_loss_pct", "Stop loss (%)", "lo stop loss"), ("trailing_pct", "Trailing stop (%)", "il trailing stop")):
        for bad in ("0", "100", "150", "-1", "abc", "5%"):
            assert one(**{field: bad}) == [(field, f"{label}: scrivi un numero maggiore di 0 e minore di 100, "
                                                   f"oppure lascia il campo vuoto per spegnere {what}.")], (field, bad)
    for bad in ("0", "1000,5", "1001", "-2"):
        assert one(take_profit_pct=bad) == [("take_profit_pct", "Take profit (%): scrivi un numero maggiore di 0 e al massimo 1000, "
                                                                "oppure lascia il campo vuoto per spegnere il take profit.")], bad
    # Ordine dei campi: quelli di «Opzioni avanzate» dopo gli altri, nell'ordine in cui compaiono.
    assert [f for f, _ in one(symbol="", trailing_pct="0", position_size_pct="0", stop_loss_pct="x")] == \
        ["symbol", "position_size_pct", "stop_loss_pct", "trailing_pct"]


@needs_node
def test_decimal_comma_is_accepted_and_a_thousands_separator_is_refused():
    got = check_form(fee_bps="5,5", slippage_bps=" 2.25 ", initial_capital="10000,50")
    assert got["errors"] == []
    assert (got["values"]["fee_bps"], got["values"]["slippage_bps"], got["values"]["initial_capital"]) == ("5.5", "2.25", "10000.5")
    assert check_form(initial_capital="1000000000000")["values"]["initial_capital"] == "1000000000000"
    assert check_form(fee_bps="0,0")["values"]["fee_bps"] == "0" and check_form(short_window=" 07 ")["values"]["short_window"] == "7"
    # «10.000» può voler dire diecimila o dieci: non si indovina, si chiede di riscriverlo.
    got = check_form(initial_capital="10.000")
    assert [(e["field"], e["text"]) for e in got["errors"]] == [("initial_capital",
        "Capitale iniziale: «10.000» è ambiguo. Scrivi 10000 senza separatore delle migliaia, oppure usa la virgola per i decimali (10,5).")]
    assert check_form(fee_bps="1.250")["errors"] == [] and check_form(fee_bps="1.250")["values"]["fee_bps"] == "1.25", \
        "1250 bps è fuori dal campo: «1.250» non è ambiguo"
    # Non ambigui: decimali con la virgola, meno o più di tre cifre dopo il punto, parte intera 0 o di quattro cifre.
    for text, value in (("10,000", "10"), ("10.5", "10.5"), ("10.0005", "10.0005"), ("0.125", "0.125"), ("1234.567", "1234.567")):
        got = check_form(initial_capital=text) if float(value) >= 1 else check_form(fee_bps=text)
        assert got["errors"] == [], text
        assert value in (got["values"]["initial_capital"], got["values"]["fee_bps"]), text


def test_decimal_fields_are_text_with_a_decimal_keyboard_and_say_how_to_write_numbers():
    for field in ("bt-capital", "bt-fee", "bt-slippage"):
        tag = re.search(rf'<input id="{field}"[^>]*>', HTML).group(0)
        assert 'type="text"' in tag and 'inputmode="decimal"' in tag and 'aria-describedby="bt-decimal-note"' in tag, tag
    note = re.search(r'<div[^>]*id="bt-decimal-note"[^>]*>(.*?)</div>', HTML, re.S).group(1)
    assert "virgola" in note and "10000" in note and "10.000" in note, note


def test_invalid_form_is_not_sent_and_the_error_is_in_italian(page):
    comma, bad, fixed, static = page("""
      const p = await loaded();
      await p.backtested(BT());
      const sent = () => p.sentTo("/api/backtest");
      // «5,5» è cinque e mezzo: all'API va 5.5 (non 55).
      p.el("bt-fee").value = "5,5"; p.el("bt-capital").value = "2500,50";
      p.el("bt-run").click(); await p.settle();
      const comma = { query: p.query("/api/backtest?"), invalid: p.invalid() };
      await p.respond("/api/backtest", 200, BT());
      const costsQuery = p.query("/api/backtest/costs");
      await p.respond("/api/backtest/costs", 200, { rows: [], break_even_brackets: [] });
      // Valori sbagliati: nessuna richiesta, errore in italiano con i nomi dei campi, numeri di prima tolti.
      const before = sent();
      p.el("bt-capital").value = "10.000"; p.el("bt-short").value = "60"; p.el("bt-symbol").value = "";
      p.el("bt-run").click(); await p.settle();
      const bad = { ...p.bt(), sent: sent() - before, invalid: p.invalid(), focus: p.look().focus, chart: p.chart().live, advanced: p.el("bt-advanced").open };
      p.el("bt-capital").value = "10000"; p.el("bt-short").value = "20"; p.el("bt-symbol").value = "SPY";
      p.el("bt-run").click(); await p.settle();
      const fixed = { invalid: p.invalid(), sent: sent() - before, busy: p.bt()["bt-run"].busy };
      // Senza server: stesse frasi, e Python non viene nemmeno caricato.
      const s = makePage({ staticSite: true }); await s.settle();
      let asked = 0;
      s.ctx.__asked = () => { asked++; };
      s.run("staticGet = async () => { __asked(); return new Promise(() => {}); }");
      s.el("bt-capital").value = "10.000"; s.el("bt-short").value = "60"; s.el("bt-symbol").value = "";
      s.run("backtest()"); await s.settle();
      return [{ ...comma, costsQuery }, bad, fixed, { ...s.bt(), asked }];
    """)
    assert comma["query"]["fee_bps"] == "5.5" and comma["query"]["initial_capital"] == "2500.5" and comma["invalid"] == []
    assert comma["costsQuery"] == comma["query"]
    assert bad["sent"] == 0 and not bad["bt-run"]["busy"] and bad["cardBusy"] == "false"
    assert bad["bt-params"]["text"] == ("Errore: Simbolo: scrivi un simbolo, per esempio SPY o BTC-USD. "
        "SMA breve deve essere minore di SMA lunga (ora 60 e 50). "
        "Capitale iniziale: «10.000» è ambiguo. Scrivi 10000 senza separatore delle migliaia, oppure usa la virgola per i decimali (10,5).")
    assert "error" in bad["bt-params"]["cls"] and bad["bt-params"]["html"] == ""
    assert bad["invalid"] == ["symbol", "short_window", "initial_capital"] and bad["focus"] == "bt-symbol"
    assert bad["advanced"] is True, "il campo sbagliato dentro «Opzioni avanzate» deve vedersi"
    assert bad["metrics"]["text"] == "" and bad["chart"] == 0 and bad["trades"]["text"] == "—"
    assert fixed["invalid"] == [] and fixed["sent"] == 1 and fixed["busy"]
    assert static["bt-params"]["text"] == bad["bt-params"]["text"] and static["asked"] == 0 and not static["bt-run"]["busy"]


# --------------------------------------- Senza server: Python caricato una volta sola
# Finto Pyodide: importPyodide() restituisce promesse che la prova chiude quando vuole.
FAKE_PYTHON = """
  const s = makePage({ staticSite: true }); await s.settle();
  const imports = [], made = [];
  const fakePy = (n) => ({ n, loadPackage: async () => {}, FS: { mkdirTree() {}, writeFile() {} }, runPython() {}, toPy: (x) => x,
    pyimport: (name) => name === "json" ? { dumps: (x) => JSON.stringify(x) }
      : { snapshot_name: (sym) => sym + ".csv", backtest: () => BT({}, { symbol: "PY" + n }), costs: () => ({ rows: [], break_even_brackets: [] }) } });
  s.ctx.__import = (url) => new Promise((resolve, reject) => imports.push({ url, reject,
    finish: () => resolve({ loadPyodide: async () => { const py = fakePy(made.length + 1); made.push(py); return py; } }) }));
  s.run("importPyodide = (url) => __import(url)");
  // I file del sito chiesti durante il caricamento (manifest dei moduli, indice degli snapshot).
  const files = async () => { for (let i = 0; i < 6; i++) { await s.settle();
    for (const part of ["py/manifest.json", "data/index.json"]) if (s.open(part).length) await s.respond(part, 200, part.startsWith("py") ? { packages: [], files: [] } : { symbols: {} }); } };
"""


def test_python_that_loads_after_the_timeout_is_adopted_and_not_loaded_twice(page):
    late, retried, adopted, final = page(FAKE_PYTHON + """
      s.run("backtest()"); await s.settle();
      await s.fireTimers();                                    // 300 secondi senza che Pyodide arrivi
      const late = { ...s.bt(), urls: imports.map(i => i.url), loaded: s.run("pyLoaded") };
      s.el("bt-run").click(); await s.settle();                // «riprova»: un secondo tentativo, con un indirizzo diverso
      const retried = { ...s.bt(), urls: imports.map(i => i.url) };
      imports[0].finish(); await files();                      // il primo carico, quello appeso, arriva in fondo
      const adopted = { ...s.bt(), made: made.length, loaded: s.run("pyLoaded") };
      imports[1].finish(); await files();                      // poi arriva anche il secondo: non serve più
      s.el("bt-run").click(); await files();
      return [late, retried, adopted, { ...s.bt(), made: made.length, urls: imports.length }];
    """)
    assert late["bt-params"]["text"].startswith("Errore: Python non si è caricato nel browser entro 300 secondi.")
    assert late["loaded"] is False and not late["bt-run"]["busy"]
    assert len(late["urls"]) == 1 and "/pyodide/pyodide.mjs" in late["urls"][0]
    assert len(retried["urls"]) == 2 and retried["urls"][1] != retried["urls"][0] and "pyodide.mjs?" in retried["urls"][1], \
        "il nuovo tentativo non riusa lo stesso import() appeso"
    assert retried["bt-run"]["busy"]
    assert adopted["loaded"] is True and adopted["made"] == 1
    assert adopted["bt-params"]["text"].startswith("Risultati per PY1"), "il backtest in attesa usa il Python arrivato per primo"
    assert final["made"] == 1, "il secondo carico, arrivato dopo, non crea un altro Python"
    assert final["bt-params"]["text"].startswith("Risultati per PY1") and final["urls"] == 2, "e i backtest dopo non ricaricano nulla"


def test_python_load_failure_can_be_retried_and_a_stale_failure_does_not_break_a_good_load(page):
    failed, again = page(FAKE_PYTHON + """
      s.run("backtest()"); await s.settle();
      imports[0].reject(new Error("rete")); await s.settle();
      const failed = { ...s.bt(), ready: s.run("pyReady") };
      s.el("bt-run").click(); await s.settle();
      imports[1].finish(); await files();
      return [failed, { ...s.bt(), made: made.length, loaded: s.run("pyLoaded") }];
    """)
    assert failed["bt-params"]["text"].startswith("Calcolo nel browser non riuscito: ") and "Pyodide non scaricabile" in failed["bt-params"]["text"]
    assert failed["ready"] is None and not failed["bt-run"]["busy"]
    assert again["loaded"] is True and again["made"] == 1 and again["bt-params"]["text"].startswith("Risultati per PY1")


# ------------------------------- Quota investita e stop nella dashboard (Piano 13 e 37)
# Risposta vera di /api/backtest (SPY 1d, dati mock) con quota 50 e stop loss 1%, accorciata: il primo trade
# entra ed esce sulla stessa barra (BUY e SELL con la stessa data), il secondo esce per trailing stop.
STOPS = """BT({ exit_reasons: { signal: 1, stop_loss: 1, take_profit: 0, trailing_stop: 1 }, round_trips: 3, open_trades: 0, num_trades: 6,
    params: { short_window: 20, long_window: 50, initial_capital: 10000.0, fee_bps: 5.0, risk_free_rate: 0.0, execution: "next_open",
              slippage_bps: 0.0, position_size_pct: 50.0, stop_loss_pct: 1.0, take_profit_pct: null, trailing_pct: 2.5 } },
  { equity_curve: [{ date: "2025-05-22", equity: 10000.0, benchmark: 10000.0, in_market: 0 },
                   { date: "2025-05-23", equity: 9945.05, benchmark: 9840.0, in_market: 0 },
                   { date: "2025-05-26", equity: 9945.05, benchmark: 9815.0, in_market: 0 },
                   { date: "2025-05-27", equity: 9930.0, benchmark: 9800.0, in_market: 1 },
                   { date: "2025-05-28", equity: 9920.0, benchmark: 9790.0, in_market: 0 },
                   { date: "2025-05-29", equity: 9920.0, benchmark: 9850.0, in_market: 0 },
                   { date: "2025-05-30", equity: 9940.0, benchmark: 9870.0, in_market: 1 },
                   { date: "2025-06-02", equity: 9950.0, benchmark: 9880.0, in_market: 0 }],
    trades: [{ date: "2025-05-23", side: "BUY", price: 86.6046 }, { date: "2025-05-23", side: "SELL", price: 85.7385 },
             { date: "2025-05-27", side: "BUY", price: 86.0 }, { date: "2025-05-28", side: "SELL", price: 85.5 },
             { date: "2025-05-30", side: "BUY", price: 86.2 }, { date: "2025-06-02", side: "SELL", price: 86.4 }],
    round_trips: [TRIP({ entry_time: "2025-05-23", exit_time: "2025-05-23", bars: 1, exit_reason: "stop_loss" }),
                  TRIP({ entry_time: "2025-05-27", exit_time: "2025-05-28", bars: 2, exit_reason: "trailing_stop" }),
                  TRIP({ entry_time: "2025-05-30", exit_time: "2025-06-02", bars: 2, exit_reason: "signal" })] })"""


def test_position_size_and_stops_go_to_backtest_costs_and_the_static_site(page):
    sent, costs, empty, static, again = page("""
      const p = await loaded();
      await p.backtested(BT());
      p.el("bt-size").value = "50"; p.el("bt-stop").value = "2,5"; p.el("bt-target").value = "10"; p.el("bt-trailing").value = "";
      p.el("bt-run").click(); await p.settle();
      const sent = p.query("/api/backtest?");
      await p.respond("/api/backtest", 200, BT());
      const costs = p.query("/api/backtest/costs");
      await p.respond("/api/backtest/costs", 200, { rows: [], break_even_brackets: [] });
      // Svuotati: gli stop non partono più (spenti); la quota resta.
      p.el("bt-stop").value = " "; p.el("bt-target").value = "";
      p.el("bt-run").click(); await p.settle();
      const empty = p.query("/api/backtest?");
      await p.backtested(BT());
      const s = makePage({ staticSite: true }); await s.settle();
      let got = null;
      s.ctx.__seen = (q) => { got = Object.fromEntries(q.entries()); };
      s.run("staticGet = async (path, q) => { __seen(q); return new Promise(() => {}); }");
      s.el("bt-size").value = "25"; s.el("bt-trailing").value = "3";
      s.run("backtest()"); await s.settle();
      // Un valore sbagliato in uno stop: nessuna richiesta, «Opzioni avanzate» si apre, il fuoco va sul campo.
      p.el("bt-advanced").open = false; p.el("bt-trailing").value = "100";
      const before = p.sentTo("/api/backtest");
      p.el("bt-run").click(); await p.settle();
      return [sent, costs, empty, got, { ...p.bt(), sent: p.sentTo("/api/backtest") - before, invalid: p.invalid(),
                                         focus: p.look().focus, advanced: p.el("bt-advanced").open }];
    """)
    assert sent == {**FIRST_QUERY, "position_size_pct": "50", "stop_loss_pct": "2.5", "take_profit_pct": "10"}
    assert costs == sent, "i costi si calcolano con la stessa quota e gli stessi stop"
    assert empty == {**FIRST_QUERY, "position_size_pct": "50"}
    assert static == {**FIRST_QUERY, "position_size_pct": "25", "trailing_pct": "3"}
    assert again["sent"] == 0 and again["invalid"] == ["trailing_pct"] and again["focus"] == "bt-trailing" and again["advanced"] is True
    assert again["bt-params"]["text"] == ("Errore: Trailing stop (%): scrivi un numero maggiore di 0 e minore di 100, "
                                          "oppure lascia il campo vuoto per spegnere il trailing stop.")


def test_stops_and_position_size_are_said_next_to_the_results(page):
    stops, plain, odd = page("""
      const p = await loaded();
      const stops = await p.backtested(%s);
      p.run("backtest()"); await p.settle();
      const plain = await p.backtested(BT());
      p.run("backtest()"); await p.settle();
      return [stops, plain, await p.backtested(BT({ params: { ...BT().metrics.params, position_size_pct: 99.999, stop_loss_pct: "2" } }))];
    """ % STOPS)
    assert stops["bt-params"]["text"] == ("Risultati per SPY · candele 1d · periodo 2y · SMA 20/50 · capitale 10.000 · "
                                          "commissione 5 bps · slippage 0 bps · quota investita 50%.")
    assert not stops["bt-stops"]["hidden"]
    assert stops["bt-stops"]["text"] == ("Stop attivi: stop loss 1% · trailing stop 2,5%. Nel bot valgono solo se impostati "
                                         "(STOP_LOSS_PCT, TAKE_PROFIT_PCT, TRAILING_PCT), dalla candela dopo quella dell'acquisto.")
    # Quota 100 e stop spenti: la riga resta quella di sempre e la nota sugli stop non c'è.
    assert plain["bt-params"]["text"].endswith("slippage 0 bps.") and plain["bt-stops"]["hidden"]
    assert "Gli stop" not in plain["bt-stops"]["text"]
    # Un valore che non è un numero non è uno stop attivo; 99,999 si scrive com'è (non «100%»).
    assert odd["bt-stops"]["hidden"] and odd["bt-params"]["text"].endswith("quota investita 99,999%.")


def test_trade_table_and_more_stats_say_why_each_trade_closed(page):
    u, plain = page("""
      const p = await loaded();
      const u = await p.backtested(%s);
      p.run("backtest()"); await p.settle();
      return [u, await p.backtested(BT())];
    """ % STOPS)
    rows = trade_rows(u)
    assert [cells(r)[0:2] + cells(r)[7:] for r in rows] == [["2025-05-30", "2025-06-02", "segnale"],
                                                          ["2025-05-27", "2025-05-28", "trailing stop"],
                                                          ["2025-05-23", "2025-05-23", "stop loss"]]
    box = stat(u, "exit_reasons")
    assert "Uscite per motivo" in box and text_of(box).split() == text_of(
        '<small>Uscite per motivo (trade chiusi)</small><b>segnale 1 · stop loss 1 · trailing stop 1</b>').split(), box
    # Senza stop l'API non dà exit_reasons: la casella non c'è (tutte le uscite sono per segnale, lo dice la tabella).
    assert 'data-field="exit_reasons"' not in plain["more-stats-body"]["html"]
    assert all(cells(r)[7] in ("segnale", "—") for r in trade_rows(plain))


def test_buy_and_sell_on_the_same_bar_both_show_on_the_chart(page):
    c = page("""
      const p = await loaded();
      await p.backtested(%s);
      return p.chart();
    """ % STOPS)
    # Barra 1: BUY e SELL (uscita nella barra d'ingresso con next_open): un marcatore combinato, non il SELL al posto del BUY.
    assert c["radius"] == [0, 6, 0, 5, 5, 0, 5, 5]
    assert c["style"] == ["circle", "rectRot", "circle", "triangle", "triangle", "circle", "triangle", "triangle"]
    assert c["rotation"] == [0, 0, 0, 0, 180, 0, 0, 180]
    assert c["fill"][1] == "#22c55e" and c["border"][1] == "#ef4444" and c["fill"][4] == "#ef4444"
    # Il tooltip elenca i due ordini; l'uscita per stop dice il suo motivo, non «all'apertura».
    assert c["tips"][1] == ["Posizione: uscita per stop loss", "Trade: BUY", "Trade: SELL (stop loss)"]
    assert c["tips"][4] == ["Posizione: uscita per trailing stop", "Trade: SELL (trailing stop)"]
    assert c["tips"][7] == ["Posizione: uscita all'apertura (investito fino all'open)", "Trade: SELL"]
    assert c["tips"][3] == ["Posizione: LONG", "Trade: BUY"]
    # La barra dell'uscita nella barra d'ingresso non è liquidità: l'equity si muove, quindi tratto blu.
    assert c["line"][1] == "blu" and c["dash"][1] is False
    assert c["line"][2] == "#6b7280"
    # Un marcatore per barra con ordini, un ordine per riga del tooltip: 6 ordini su 5 barre.
    assert sum(1 for r in c["radius"] if r) == 5 and sum(sum(t.startswith("Trade: ") for t in tips) for tips in c["tips"]) == 6


def test_chart_legend_explains_the_combined_marker():
    legend = re.search(r"<small[^>]*>Blu = investito.*?</small>", HTML, re.S).group(0)
    assert "BUY e SELL sulla stessa barra" in legend



# ------------------------------------------------ Correzioni dopo QA e revisione della fase 2
@needs_node
def test_a_dot_is_ambiguous_only_when_the_thousands_reading_fits_the_field():
    # Quota, stop loss e trailing non arrivano a mille: «12.125» è solo dodici virgola qualcosa.
    got = check_form(position_size_pct="12.125", stop_loss_pct="33.333", trailing_pct="2.125", take_profit_pct="12.125")
    assert got["errors"] == [], got["errors"]
    assert [got["values"][k] for k in ("position_size_pct", "stop_loss_pct", "trailing_pct", "take_profit_pct")] == \
        ["12.125", "33.333", "2.125", "12.125"]
    # Il take profit arriva a 1000: «1.000» resta ambiguo, e il messaggio dice come scriverlo (1000, come il limite).
    got = check_form(take_profit_pct="1.000")
    assert [(e["field"], e["text"]) for e in got["errors"]] == [("take_profit_pct",
        "Take profit (%): «1.000» è ambiguo. Scrivi 1000 senza separatore delle migliaia, oppure usa la virgola per i decimali (10,5).")]
    assert check_form(take_profit_pct="1000")["errors"] == [], "il limite scritto nel messaggio si può copiare nel campo"
    assert check_form(initial_capital="10.000")["errors"][0]["field"] == "initial_capital"


@needs_node
def test_plain_writes_every_digit_with_the_decimal_comma_and_no_exponent():
    assert run_js("""[plain(12.5), plain(33.333), plain(1e-7), plain(0.00001), plain(1e21), plain(1000), plain(1e12), plain(-0),
      plain(-2.5), plain(0.1 + 0.2), plain(5e-324 * 0), plain(NaN), plain(null), plain("3")]""") == \
        ["12,5", "33,333", "0,0000001", "0,00001", "1000000000000000000000", "1000", "1000000000000", "0",
         "-2,5", "0,30000000000000004", "0", "—", "—", "—"]
    # Ciò che plain() scrive è accettato da checkValues e torna allo stesso numero.
    got = check_form(position_size_pct=run_js("plain(1e-7)"), fee_bps=run_js("plain(12.5)"))
    assert got["errors"] == [] and float(got["values"]["position_size_pct"]) == 1e-7 and got["values"]["fee_bps"] == "12.5"


def test_use_bot_config_writes_the_bot_numbers_as_a_person_would(page):
    third, tiny = page("""
      const out = [];
      for (const extra of [{ position_size_pct: 33.333, fee_bps: 12.5, slippage_bps: 0.25 }, { position_size_pct: 1e-7 }]) {
        const p = await loaded({}, STATUS({ symbol: "SPY", params: { short_window: 20, long_window: 50, fee_bps: 5, slippage_bps: 0,
          initial_capital: 10000, interval: "1d", period: "2y", ...extra } }));
        await p.backtested(BT());
        p.el("bt-bot").click(); await p.settle();
        out.push({ ...p.bt(), query: p.query("/api/backtest?"), form: p.form(), invalid: p.invalid() });
      }
      return out;
    """)
    assert third["form"]["position_size_pct"] == "33,333" and third["form"]["fee_bps"] == "12,5" and third["form"]["slippage_bps"] == "0,25"
    assert third["query"]["position_size_pct"] == "33.333" and third["query"]["fee_bps"] == "12.5" and third["invalid"] == []
    assert third["bt-bot-note"]["text"] == "Configurazione del bot caricata: SPY, candele 1d, periodo 2y, quota investita 33,333%."
    # Una quota minuscola non diventa «1e-7» (rifiutato dal modulo) né «0%»: tutte le cifre.
    assert tiny["form"]["position_size_pct"] == "0,0000001" and tiny["invalid"] == []
    assert float(tiny["query"]["position_size_pct"]) == 1e-7
    assert tiny["bt-bot-note"]["text"] == "Configurazione del bot caricata: SPY, candele 1d, periodo 2y, quota investita 0,0000001%."


def test_tiny_position_size_is_never_shown_as_zero_next_to_the_results(page):
    u = page("""
      const p = await loaded();
      return p.backtested(BT({ params: { ...BT().metrics.params, position_size_pct: 0.00001, take_profit_pct: 1000 } }));
    """)
    assert u["bt-params"]["text"].endswith(" · quota investita 0,00001%."), u["bt-params"]["text"]
    assert "take profit 1000%" in u["bt-stops"]["text"], "il limite si legge come si scrive nel campo, senza punto delle migliaia"


def test_bot_note_with_candles_the_backtest_lacks_and_a_bot_that_does_not_invest(page):
    zero, bad, sized = page("""
      const out = [];
      for (const [pct, mine] of [[0, "75"], [0, "abc"], [40, "75"]]) {
        const p = await loaded({}, STATUS({ symbol: "QQQ", params: { short_window: 10, long_window: 30, fee_bps: 5, slippage_bps: 0,
          initial_capital: 10000, position_size_pct: pct, interval: "90m", period: "60d" } }));
        await p.backtested(BT());
        p.el("bt-size").value = mine;
        p.el("bt-bot").click(); await p.settle();
        out.push({ ...p.bt(), form: p.form(), sent: p.open("/api/backtest?").length });
      }
      return out;
    """)
    for view in (zero, bad, sized):
        assert view["sent"] == 0 and "scegli candele e periodo" in view["bt-bot-note"]["text"]
    # Quota 0: la quota non è tra le cose caricate, e la riga non si contraddice.
    assert zero["bt-bot-note"]["text"] == ("Il bot usa candele da 90m, che il backtest non ha: simbolo, SMA, capitale e costi sono caricati; "
        "scegli candele e periodo ed esegui il backtest. Il bot non investe (quota 0%): il backtest usa la quota del modulo, 75%.")
    # Una quota del modulo non valida non si riporta com'è.
    assert "abc" not in bad["bt-bot-note"]["text"] and bad["form"]["position_size_pct"] == "abc"
    assert bad["bt-bot-note"]["text"].endswith("Il bot non investe (quota 0%): il backtest usa la quota del modulo, che ora non è valida: correggila.")
    assert sized["form"]["position_size_pct"] == "40"
    assert sized["bt-bot-note"]["text"].startswith("Il bot usa candele da 90m, che il backtest non ha: simbolo, SMA, capitale, costi e quota sono caricati;")


def test_fixed_quantity_with_a_bot_that_has_no_share_uses_the_form_share(page):
    u = page("""
      const p = await loaded({}, STATUS({ symbol: "SPY", params: { short_window: 20, long_window: 50, fee_bps: 5, slippage_bps: 0,
        initial_capital: 10000, position_size_pct: 0, trade_quantity: 3, interval: "1d", period: "2y" } }));
      await p.backtested(BT());
      p.el("bt-size").value = "60";
      p.el("bt-bot").click(); await p.settle();
      return { ...p.bt(), query: p.query("/api/backtest?") };
    """)
    assert u["query"]["position_size_pct"] == "60"
    assert u["query"]["engine"] == "events" and u["query"]["trade_quantity"] == "3"
    assert u["bt-bot-note"]["text"] == ("Configurazione del bot caricata: SPY, candele 1d, periodo 2y. "
        "Il bot compra una quantità fissa (3): il backtest usa il motore a eventi, con gli ordini veri del PaperBroker.")


def test_chart_legend_says_the_combined_marker_is_for_next_open():
    legend = re.search(r"<small[^>]*>Blu = investito.*?</small>", HTML, re.S).group(0)
    assert "BUY e SELL sulla stessa barra (con next_open" in legend, legend



# ------------------------------------------------ Rifiniture dopo la revisione di chiusura
@needs_node
def test_range_check_and_ambiguity_use_the_same_comparator():
    # withinLimits è il controllo dei limiti del modulo, estremi esclusi compresi; l'«ambiguo» usa lo stesso.
    assert run_js("""[withinLimits(100, 0, 100, true, true), withinLimits(100, 0, 100, true, false), withinLimits(0, 0, 100, true, false),
      withinLimits(0, 0, 500, false, false), withinLimits(500, 0, 500, false, false), withinLimits(1000, 0, 1000, true, true),
      withinLimits(NaN, 0, 1, false, false)]""") == [False, True, False, True, True, False, False]
    assert "withinLimits(Number(t.replace(\".\", \"\")), min, max, minOut, maxOut)" in function_body("checkValues")
    assert "è rifiutato perché ambiguo" not in SCRIPT, "il commento di checkValues diceva che «10.000» è sempre rifiutato"


@needs_node
def test_share_text_is_readable_and_never_zero():
    assert run_js("""[shareText(33.33333333333333), shareText(0.00001), shareText(1e-7), shareText(12.5), shareText(50),
      shareText(99.99999), shareText(33.000001), shareText(0.000012345678)]""") == \
        ["33,3333", "0,00001", "0,0000001", "12,5", "50", "99,99999", "33,000001", "0,00001235"]


def test_results_row_shows_a_readable_share(page):
    long, tiny = page("""
      const p = await loaded();
      const out = [await p.backtested(BT({ params: { ...BT().metrics.params, position_size_pct: 100 / 3 } }))];
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested(BT({ params: { ...BT().metrics.params, position_size_pct: 0.00001 } })));
      return out;
    """)
    assert long["bt-params"]["text"].endswith(" · quota investita 33,3333%."), long["bt-params"]["text"]
    assert tiny["bt-params"]["text"].endswith(" · quota investita 0,00001%."), tiny["bt-params"]["text"]


def test_bot_share_of_zero_is_not_listed_as_loaded(page):
    partial, full = page("""
      const out = [];
      for (const params of [{ short_window: 10, long_window: 30, position_size_pct: 0 },
                            { short_window: 10, long_window: 30, fee_bps: 5, slippage_bps: 0, initial_capital: 10000,
                              position_size_pct: 0, interval: "1d", period: "2y" }]) {
        const p = await loaded({}, STATUS({ symbol: "QQQ", data_interval: undefined, data_period: undefined, params }));
        await p.backtested(BT());
        p.el("bt-bot").click(); await p.settle();
        out.push({ ...p.bt(), form: p.form() });
      }
      return out;
    """)
    # La quota 0 non viene scritta nel modulo (resta 100): non è tra le cose caricate.
    assert partial["form"]["position_size_pct"] == "100"
    assert partial["bt-bot-note"]["text"] == ("Configurazione del bot caricata in parte: solo simbolo, SMA breve e SMA lunga "
        "(lo stato del bot non dice altro). Il resto del modulo è rimasto com'era. "
        "Il bot non investe (quota 0%): il backtest usa la quota del modulo, 100%.")
    # Tutto il resto c'è: la configurazione è caricata, e la riga dice che il bot non investe.
    assert full["bt-bot-note"]["text"] == ("Configurazione del bot caricata: QQQ, candele 1d, periodo 2y. "
        "Il bot non investe (quota 0%): il backtest usa la quota del modulo, 100%.")


# ------------------------------------------- Confronto con il Buy & Hold (Piano 51)
BENCH = {"total_return_pct": 13.96, "cagr_pct": 7.62, "annual_volatility_pct": 18.4, "sharpe_ratio": 0.481, "max_drawdown_pct": -20.5}


@needs_node
def test_bench_compare_says_above_below_or_equal_on_the_number_as_shown():
    assert run_js("""[benchCompare(1.06, 1.06, 2), benchCompare(1.064, 1.061, 2), benchCompare(5, 3, 2), benchCompare(2, 3, 2),
      benchCompare(0.112, 0.481, 3)]""") == [
        {"kind": "equal", "text": "pari al Buy & Hold (1,06)"}, {"kind": "equal", "text": "pari al Buy & Hold (1,06)"},
        {"kind": "better", "text": "sopra il Buy & Hold (3,00)"}, {"kind": "worse", "text": "sotto il Buy & Hold (3,00)"},
        {"kind": "worse", "text": "sotto il Buy & Hold (0,481)"}]
    # Drawdown: il confronto è invertito, più piccolo in valore assoluto è meglio.
    assert run_js("""[benchCompare(-10, -20.5, 2, "drawdown"), benchCompare(-25, -20.5, 2, "drawdown"),
      benchCompare(-14.48, -14.48, 2, "drawdown"), benchCompare(0, -3, 2, "drawdown")]""") == [
        {"kind": "better", "text": "meno profondo del Buy & Hold (-20,50)"},
        {"kind": "worse", "text": "più profondo del Buy & Hold (-20,50)"},
        {"kind": "equal", "text": "pari al Buy & Hold (-14,48)"},
        {"kind": "better", "text": "meno profondo del Buy & Hold (-3,00)"}]
    assert run_js('[benchCompare(10, 15, 2, "lower"), benchCompare(20, 15, 2, "lower")]') == [
        {"kind": "better", "text": "più bassa del Buy & Hold (15,00)"}, {"kind": "worse", "text": "più alta del Buy & Hold (15,00)"}]
    assert run_js('[benchCompare(null, 1, 2), benchCompare(1, undefined, 2), benchCompare("1", 1, 2), benchCompare(1, NaN, 2)]') == [None] * 4


def test_page_badges_under_each_metric(page):
    same, better, old = page("""
      const p = await loaded();
      // Strategia sempre investita: stesse metriche del Buy & Hold, «pari» su rendimento e drawdown.
      const m = { total_return_pct: 13.96, cagr_pct: 7.62, annual_volatility_pct: 18.4, sharpe_ratio: 0.481, max_drawdown_pct: -20.5 };
      const out = [await p.backtested(BT(m, { benchmark_metrics: m }))];
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested(BT({ max_drawdown_pct: -14.48 }, { benchmark_metrics: m })));
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested(BT()));                      // API più vecchia: niente benchmark_metrics
      return out;
    """)
    assert badges(same) == {
        "Rendimento %": ["equal", "pari al Buy &amp; Hold (13,96)"], "Max DD %": ["equal", "pari al Buy &amp; Hold (-20,50)"],
        "CAGR %": ["equal", "pari al Buy &amp; Hold (7,62)"], "Sharpe": ["equal", "pari al Buy &amp; Hold (0,481)"],
        "Volatilità annua %": ["equal", "pari al Buy &amp; Hold (18,40)"]}
    b = badges(better)
    assert b["Max DD %"] == ["better", "meno profondo del Buy &amp; Hold (-20,50)"]
    assert b["Rendimento %"] == ["worse", "sotto il Buy &amp; Hold (13,96)"]
    assert b["Volatilità annua %"] == ["better", "più bassa del Buy &amp; Hold (18,40)"]
    assert not set(b) & {"Buy&amp;Hold %", "Trade", "Win rate %", "Dati"}, "solo le metriche che il Buy & Hold ha"
    assert not same["bt-bench-note"]["hidden"]
    assert "sul periodo testato" in re.search(r'<div class="bt-note" id="bt-bench-note" hidden>(.*?)</div>', HTML).group(1)
    assert badges(old) == {} and old["bt-bench-note"]["hidden"]


def test_badge_colours_have_enough_contrast():
    tile = re.search(r"\.metric \{ background:(#[0-9a-f]{6})", HTML).group(1)
    for kind in ("better", "worse"):
        colour = re.search(rf"\.metric \.vs\.{kind} \{{ color:(#[0-9a-f]{{6}})", HTML).group(1)
        assert _contrast(colour, tile) >= 4.5, (kind, colour)


# ------------------------------------------- Prima l'essenziale (Piano 57)
def test_page_shows_four_metrics_first_and_the_rest_on_request(page):
    first, opened, kept, failed = page("""
      const p = await loaded();
      const first = await p.backtested(BT({}, { benchmark_metrics: { total_return_pct: 1, cagr_pct: 1, annual_volatility_pct: 1, sharpe_ratio: 1, max_drawdown_pct: -1 } }));
      p.el("metrics-more").click(); await p.settle();
      const opened = p.bt();
      p.run("backtest()"); await p.settle();
      const kept = await p.backtested(BT());
      p.run("backtest()"); await p.settle();
      const failed = await p.backtested({ detail: "no" }, 422);
      return [first, opened, kept, failed];
    """)
    assert [t for t, _ in folded_tiles(first)] == ["CAGR %", "Sharpe", "Volatilità annua %", "Win rate %", "Dati"]
    assert all(hidden for _, hidden in folded_tiles(first)), "dietro «Mostra altre» le metriche sono nascoste"
    assert set(tiles(first)) - {t for t, _ in folded_tiles(first)} == {"Rendimento %", "Buy&amp;Hold %", "Max DD %", "Trade"}
    more = first["metrics-more"]
    assert not more["hidden"] and more["text"] == "Mostra altre 5 metriche" and more["expanded"] == "false"
    assert not any(hidden for _, hidden in folded_tiles(opened))
    assert opened["metrics-more"]["text"] == "Mostra solo le metriche principali" and opened["metrics-more"]["expanded"] == "true"
    assert not any(hidden for _, hidden in folded_tiles(kept)), "la scelta resta per il backtest dopo"
    assert failed["metrics-more"]["hidden"] and failed["bt-assumptions"]["hidden"]
    assert re.search(r'<button id="metrics-more"[^>]*aria-controls="metrics"[^>]*aria-expanded="false"[^>]*hidden', HTML)


@needs_node
def test_folds_are_open_on_wide_screens_and_closed_on_phones():
    assert run_js("[foldOpen(null, true), foldOpen(null, false), foldOpen('open', false), foldOpen('closed', true), foldOpen('boh', false)]") == \
        [True, False, True, False, False]


def test_page_costs_and_logs_fold_and_remember_the_choice(page):
    wide, phone, saved, choice, auto = page("""
      const open = (p) => ({ costs: p.el("costs-box").open, logs: p.el("logs-box").open });
      const out = [open(makePage({ wide: true })), open(makePage({ wide: false })),
                   open(makePage({ wide: true, saved: { "qts_fold_costs-box": "closed", "qts_fold_logs-box": "open" } }))];
      // Clic sul titolo (anche Invio o Spazio da tastiera fanno un click): l'apertura si ricorda.
      const p = makePage({ wide: false });
      const toggle = (id) => (p.el(id).listeners.toggle || []).forEach(f => f({}));
      p.el("costs-summary").click(); p.el("costs-box").open = true; toggle("costs-box");
      out.push(Object.fromEntries(p.memory));
      // Un cambio fatto dalla pagina, senza clic, non si ricorda.
      p.el("logs-box").open = true; toggle("logs-box");
      out.push(Object.fromEntries(p.memory));
      return out;
    """)
    assert wide == {"costs": True, "logs": True} and phone == {"costs": False, "logs": False}
    assert saved == {"costs": False, "logs": True}
    assert choice == {"qts_fold_costs-box": "open"} and auto == choice
    for box, summary, content in (("costs-box", "costs-summary", "costs"), ("logs-box", "logs-summary", "logs")):
        assert re.search(rf'<details id="{box}" class="fold"[^>]*>\s*<summary id="{summary}"><h2>', HTML), box
        inner = re.search(rf'<details id="{box}".*?</details>', HTML, re.S).group(0)
        assert f'id="{content}"' in inner
    # L'avviso dei log (con «Riprova») resta fuori dal riquadro: si vede anche a log chiusi.
    assert 'id="logs-note"' not in re.search(r'<details id="logs-box".*?</details>', HTML, re.S).group(0)


def test_page_retry_of_closed_logs_opens_them(page):
    u = page("""
      const p = await loaded({ wide: false });
      const closed = p.el("logs-box").open;
      await p.tick();
      await p.respond("/api/status", 200, STATUS());
      await p.respond("/api/logs", 500, {});
      await p.click("logs");
      await p.respond("/api/logs", 200, LOGS("secondo"));
      return { closed, open: p.el("logs-box").open, focus: p.look().focus, saved: Object.fromEntries(p.memory) };
    """)
    assert u["closed"] is False and u["open"] is True and u["focus"] == "logs"
    assert u["saved"] == {}, "l'apertura fatta dalla pagina non è una scelta da ricordare"


# ------------------------------------------- Ipotesi del backtest (Piano 20 e 24)
ASSUMPTIONS = {"data_source": "mock", "data_warning": True, "period_start": "2025-03-03", "period_end": "2026-11-27",
               "data_start": "2024-12-24", "warmup_bars": 49, "bars": 455,
               "execution": {"mode": "next_open", "rule": "Segnale calcolato al close della barra; ordine eseguito all'apertura della barra successiva."},
               "fee_bps": 5.0, "slippage_bps": 0.0, "sizing": {"position_size_pct": 40.0, "trade_quantity_modeled": False},
               "stops": {"stop_loss_pct": 3.0, "take_profit_pct": None, "trailing_pct": None},
               "annualization": {"bars_per_year": 252, "method": "market"}, "initial_capital": 10000.0, "engine": "vectorized",
               "dataset_sha256": "f42741c8714810ccf7d6fab085c7c0b4d14962abe7dde40203be9c44483fdda5", "dataset_rows": 504}


def test_page_shows_the_assumptions_next_to_the_results(page):
    shown, missing, hostile, warned = page(f"""
      const p = await loaded();
      const a = {json.dumps(ASSUMPTIONS)};
      const out = [await p.backtested(BT({{}}, {{ assumptions: a }}))];
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested(BT()));
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested(BT({{}}, {{ assumptions: {{ ...a, data_source: "<img src=x>", dataset_sha256: "<b>x</b>", engine: "<i>" }} }})));
      // Dati di ripiego segnalati solo da data_warning: l'avviso rosso c'è lo stesso.
      p.run("backtest()"); await p.settle();
      out.push(await p.backtested(BT({{}}, {{ data_source: "yahoo", assumptions: {{ ...a, data_source: "yahoo" }} }})));
      return out;
    """)
    assert not shown["bt-assumptions"]["hidden"]
    body = shown["bt-assumptions-body"]["html"]
    rows = dict(re.findall(r'<span>(.*?)</span><span data-field="([\w_]+)">', body))
    assert list(rows.values()) == ["data_source", "period", "data_start", "execution", "fee_bps", "slippage_bps", "sizing", "stops",
                                   "annualization", "initial_capital", "engine", "dataset_sha256"]
    text = html.unescape(text_of(body))
    for needle in ("mock: dati simulati, non di mercato", "dal 2025-03-03 al 2026-11-27: 455 barre",
                   "dal 2024-12-24 (le prime 49 barre servono a calcolare gli indicatori e non sono valutate)", "apertura della barra successiva", "5 bps a ogni cambio di posizione",
                   "40% della cassa a ogni acquisto; una quantità fissa (TRADE_QUANTITY) non è modellata in questo backtest", "stop loss 3%",
                   "252 barre l'anno (dal mercato e dalle candele)", "10.000", "backtest vettorizzato",
                   ASSUMPTIONS["dataset_sha256"]):
        assert needle in text, (needle, text)
    assert f"<code>{ASSUMPTIONS['dataset_sha256']}</code> · 504 barre" in body
    assert missing["bt-assumptions"]["hidden"], "un'API più vecchia non ha le ipotesi: niente riquadro vuoto"
    assert "<img" not in hostile["bt-assumptions-body"]["html"] and "&lt;img src=x&gt;" in hostile["bt-assumptions-body"]["html"]
    assert "<b>" not in hostile["bt-assumptions-body"]["html"] and "<i>" not in hostile["bt-assumptions-body"]["html"]
    assert not warned["bt-mock"]["hidden"], "data_warning accende l'avviso rosso anche se la fonte non si chiama mock"
    assert re.search(r'<details id="bt-assumptions" class="more" hidden>\s*<summary>Ipotesi del backtest</summary>', HTML)
    assert 'class="bt-alert danger" id="bt-mock"' in HTML


# ------------------------------------------- Comandi a prova di doppio tocco (Piano 54)
@needs_node
def test_idempotency_key_is_always_one_the_api_accepts():
    keys = run_js("""[newIdempotencyKey({ randomUUID: () => "3f2b8c1e-6a0d-4c7e-9b1a-2d4e6f8a0b1c" }),
      newIdempotencyKey({ getRandomValues: (a) => a.fill(171) }),
      newIdempotencyKey({ randomUUID() { throw new Error("contesto non sicuro"); }, getRandomValues: (a) => a.fill(1) }),
      newIdempotencyKey(undefined, () => 0.5), newIdempotencyKey(null, () => 0.999999)]""")
    assert keys == ["3f2b8c1e-6a0d-4c7e-9b1a-2d4e6f8a0b1c", "ab" * 16, "01" * 16, "80" * 16, "ff" * 16]
    assert all(re.fullmatch(r"[A-Za-z0-9-]{1,64}", k) for k in keys)
    assert run_js("newIdempotencyKey(undefined) !== newIdempotencyKey(undefined)") is True


@needs_node
def test_stop_confirmation_lists_the_open_positions():
    one, none, unknown = run_js("""[stopConfirmText({ account: { positions: { SPY: 12.5, QQQ: 0, "BTC-USD": 0.0123 } } }),
      stopConfirmText({ account: { positions: {} } }), stopConfirmText(null)]""")
    assert one.startswith("Fermare il bot?") and "SPY 12,5" in one and "BTC-USD 0,0123" in one and "QQQ" not in one
    # Una posizione piccola si scrive con tutte le cifre, mai «0».
    assert "ETH-USD 0,00001234" in run_js("stopConfirmText({ account: { positions: { 'ETH-USD': 0.00001234 } } })")
    assert "Restano aperte" in one
    assert "non ci sono posizioni aperte" in none
    assert "non sono note" in unknown and "non chiude le posizioni" in unknown


def test_page_run_once_double_tap_sends_one_request_with_a_key(page):
    u = page("""
      const p = await loaded({ crypto: { randomUUID: (() => { let n = 0; return () => `chiave-${++n}`; })() } });
      // Il finto DOM non legge l'HTML: i testi dei pulsanti si scrivono qui, come nella pagina.
      for (const [id, label] of [["ctl-start", "▶ Avvia"], ["ctl-stop", "■ Ferma"], ["ctl-run-once", "⟳ Esegui un ciclo"]]) p.el(id).textContent = label;
      const sent = () => p.calls.filter(c => c.url.includes("/api/bot/")).map(c => ({ url: c.url, key: c.opts.headers["Idempotency-Key"] ?? null }));
      const busy = () => Object.fromEntries(["ctl-start", "ctl-stop", "ctl-run-once"].map(id => [id, [p.el(id).getAttribute("aria-disabled"), p.el(id).textContent]]));
      // Tocco umano: il secondo arriva 150 ms dopo il primo.
      p.run('control("run-once")'); await p.settle(); p.advance(0.15); p.run('control("run-once")'); await p.settle();
      const during = { sent: sent(), busy: busy(), controls: p.el("controls").getAttribute("aria-busy") };
      // Il ciclo risponde subito (un ciclo mock dura pochi millisecondi) e arrivano anche stato e log:
      // fino a 800 ms dal tocco il pulsante resta disattivato, e un altro tocco a 300 ms non parte.
      await p.respond("/api/bot/run-once", 200, { action: "HOLD", close: 101 });
      await p.respond("/api/status", 200, STATUS()); await p.respond("/api/logs", 200, LOGS());
      p.advance(0.15); p.run('control("run-once")'); await p.settle();
      const after = { busy: busy(), msg: p.el("msg").textContent, sent: sent().length, timers: p.timers().filter(ms => ms < 100000) };
      p.advance(0.6); await p.fireTimers();
      const released = busy();
      p.run('control("run-once")'); await p.settle();
      return { during, after, released, sent: sent() };
    """)
    d = u["during"]
    assert d["sent"] == [{"url": "/api/bot/run-once", "key": "chiave-1"}], "due tocchi a 150 ms: una sola richiesta"
    assert d["busy"]["ctl-run-once"] == ["true", "Ciclo in corso…"]
    # Solo il pulsante premuto è bloccato: Avvia e Ferma restano premibili.
    assert d["busy"]["ctl-start"] == [None, "▶ Avvia"] and d["busy"]["ctl-stop"] == [None, "■ Ferma"]
    assert d["controls"] == "true"
    a = u["after"]
    assert a["msg"] == "Esegui un ciclo: HOLD @ 101" and a["sent"] == 1, "un tocco a 300 ms dal primo non parte"
    assert a["busy"]["ctl-run-once"] == ["true", "Ciclo in corso…"] and a["timers"] == [650]
    assert u["released"] == {"ctl-start": [None, "▶ Avvia"], "ctl-stop": [None, "■ Ferma"], "ctl-run-once": [None, "⟳ Esegui un ciclo"]}
    # Ogni comando ha la sua chiave.
    assert u["sent"] == [{"url": "/api/bot/run-once", "key": "chiave-1"}, {"url": "/api/bot/run-once", "key": "chiave-2"}]


def test_page_slow_refresh_keeps_the_button_busy_until_it_ends(page):
    u = page("""
      const p = await loaded();
      p.run('control("run-once")'); await p.settle();
      await p.respond("/api/bot/run-once", 200, { action: "HOLD", close: 101 });
      p.advance(2);                                  // oltre gli 800 ms, ma stato e log non sono ancora arrivati
      const waiting = p.el("ctl-run-once").getAttribute("aria-disabled");
      await p.respond("/api/status", 200, STATUS()); await p.respond("/api/logs", 200, LOGS());
      return { waiting, done: p.el("ctl-run-once").getAttribute("aria-disabled"), timers: p.timers().filter(ms => ms < 100000) };
    """)
    assert u == {"waiting": "true", "done": None, "timers": []}


def test_page_stop_stays_available_while_a_cycle_is_running(page):
    u = page("""
      const status = STATUS({ running: true, account: { broker: "paper", cash: 5000, equity: 10000, positions: { SPY: 10 }, orders: [] } });
      const p = await loaded({}, status);
      p.run('control("run-once")'); await p.settle();            // il ciclo è ancora in corso
      p.run('control("stop")'); await p.settle();
      p.run('control("stop")'); await p.settle();                // ripetizione dello stesso comando: non parte
      return { asked: p.asked.length, run: p.sentTo("/api/bot/run-once"), stop: p.sentTo("/api/bot/stop"),
               busy: ["ctl-start", "ctl-stop", "ctl-run-once"].map(id => p.el(id).getAttribute("aria-disabled")) };
    """)
    assert u == {"asked": 1, "run": 1, "stop": 1, "busy": [None, "true", "true"]}


def test_page_stop_asks_first_and_does_nothing_if_cancelled(page):
    cancelled, confirmed = page("""
      const status = STATUS({ running: true, account: { broker: "paper", cash: 5000, equity: 10000, positions: { SPY: 10 }, orders: [] } });
      const p = await loaded({ confirmAnswer: false }, status);
      p.run('control("stop")'); await p.settle();
      const cancelled = { asked: [...p.asked], sent: p.sentTo("/api/bot/stop"), busy: p.el("ctl-stop").getAttribute("aria-disabled"), msg: p.el("msg").textContent };
      p.net.confirm = true;
      p.run('control("stop")'); await p.settle();
      const confirmed = { asked: p.asked.length, sent: p.sentTo("/api/bot/stop"), busy: p.el("ctl-stop").textContent };
      return [cancelled, confirmed];
    """)
    assert len(cancelled["asked"]) == 1 and "SPY 10" in cancelled["asked"][0]
    assert cancelled["sent"] == 0 and cancelled["busy"] is None and cancelled["msg"] == ""
    assert confirmed == {"asked": 2, "sent": 1, "busy": "Arresto…"}


def test_control_buttons_have_ids_and_the_api_accepts_the_header():
    for action in ("start", "stop", "run-once"):
        assert re.search(rf'<button id="ctl-{action}" type="button"[^>]*onclick="control\(\'{action}\'\)"', HTML), action
    body = function_body("control")
    assert body.index("if (controlBusy[action]) return;") < body.index("fetch("), "il secondo tocco si ferma prima della richiesta"
    assert "CONTROL_MIN_MS" in body and re.search(r"const CONTROL_MIN_MS = 800;", SCRIPT)
    assert '"Idempotency-Key"' in body and "newIdempotencyKey(window.crypto)" in body
    assert "window.confirm(stopConfirmText(lastStatus))" in body


def test_page_two_commands_at_once_show_the_last_one_pressed(page):
    # «Ferma» premuto mentre «Esegui un ciclo» aspetta il suo ciclo: la riga dice il nome del comando, e
    # l'esito del ciclo che arriva dopo non sovrascrive «Ferma: Bot fermato» (l'ultimo comando premuto).
    u = page("""
      const p = await loaded({}, STATUS({ running: true }));
      p.run('control("run-once")'); await p.settle();
      const waiting = p.el("msg").textContent;
      p.run('control("stop")'); await p.settle();
      const stopping = p.el("msg").textContent;
      await p.respond("/api/bot/stop", 200, { stopped: true, running: false, detail: "Bot fermato" });
      const stopped = p.el("msg").textContent;
      await p.respond("/api/bot/run-once", 200, { action: "BUY", close: 101 });
      const late = p.el("msg").textContent;
      // Il ciclo che arriva dopo non riapre nemmeno un «Comando non inviato» vecchio.
      return { waiting, stopping, stopped, late };
    """)
    assert u == {"waiting": "Esegui un ciclo: …", "stopping": "Ferma: …", "stopped": "Ferma: Bot fermato",
                 "late": "Ferma: Bot fermato"}


def test_page_a_failed_older_command_does_not_mark_the_newer_one(page):
    u = page("""
      const p = await loaded({}, STATUS({ running: true }));
      p.run('control("run-once")'); await p.settle();
      p.run('control("stop")'); await p.settle();
      await p.respond("/api/bot/stop", 200, { detail: "Bot fermato" });
      await p.fail("/api/bot/run-once");                       // il ciclo, più vecchio, perde la rete
      return p.el("msg").textContent;
    """)
    assert u == "Ferma: Bot fermato"


# ------------------------------------------------- Giro 4: motore a eventi nella pagina
def test_engine_and_fixed_quantity_are_in_the_advanced_block():
    advanced = re.search(r'<details id="bt-advanced".*?</details>', HTML, re.S).group(0)
    for element_id in ("bt-engine", "bt-qty", "bt-engine-help"):
        assert f'id="{element_id}"' in advanced, element_id
    help_text = re.search(r'id="bt-engine-help">(.*?)</div>', HTML).group(1)
    assert "ordini veri del PaperBroker" in help_text and "sempre il motore vettorizzato" in help_text
    assert re.search(r'id="costs-engine-note"[^>]*>Sempre con il motore vettorizzato', HTML)


def test_events_engine_goes_only_to_the_backtest_request(page):
    first, sent, costs, static = page("""
      const p = await loaded();
      const first = p.query("/api/backtest?");
      await p.backtested(BT());
      p.change("bt-engine", "events"); p.el("bt-qty").value = "2,5";
      p.el("bt-run").click(); await p.settle();
      const sent = p.query("/api/backtest?");
      await p.respond("/api/backtest", 200, BT());
      const costs = p.query("/api/backtest/costs");
      const s = makePage({ staticSite: true }); await s.settle();
      let got = null;
      s.ctx.__seen = (path, q) => { if (path === "/api/backtest") got = Object.fromEntries(q.entries()); };
      s.run("staticGet = async (path, q) => { __seen(path, q); return new Promise(() => {}); }");
      s.el("bt-engine").value = "events"; s.el("bt-qty").value = "";
      s.run("backtest()"); await s.settle();
      return [first, sent, costs, got];
    """)
    assert "engine" not in first and "trade_quantity" not in first, "col motore predefinito la richiesta è quella di sempre"
    # Giro 9 (I19): col motore a eventi il dimensionamento va sempre esplicito (fixed con la quantità, altrimenti percent):
    # senza, l'API userebbe quello del bot (SIZER=volatility) e i numeri non sarebbero quelli del modulo.
    assert sent == {**FIRST_QUERY, "engine": "events", "trade_quantity": "2.5", "sizer": "fixed"}
    assert costs == FIRST_QUERY, "costi (e studi) restano vettorizzati: niente motore né quantità"
    assert static == {**FIRST_QUERY, "engine": "events", "trade_quantity": "0", "sizer": "percent"}, "quantità vuota = 0, detto esplicitamente"


def test_fixed_quantity_with_the_vectorized_engine_is_stopped_in_the_browser(page):
    u = page("""
      const p = await loaded();
      await p.backtested(BT());
      p.el("bt-advanced").open = false; p.el("bt-qty").value = "3";
      const before = p.sentTo("/api/backtest");
      p.el("bt-run").click(); await p.settle();
      return { ...p.bt(), sent: p.sentTo("/api/backtest") - before, invalid: p.invalid(), focus: p.look().focus,
               advanced: p.el("bt-advanced").open };
    """)
    assert u["sent"] == 0 and u["invalid"] == ["trade_quantity"] and u["focus"] == "bt-qty" and u["advanced"] is True
    assert u["bt-params"]["text"] == ("Errore: Quantità fissa: vale solo con il motore a eventi. Scegli «A eventi» in Motore "
                                      "del backtest, oppure scrivi 0.")


@needs_node
def test_fixed_quantity_is_checked_like_the_api():
    one = lambda **c: [(e["field"], e["text"]) for e in check_form(**c)["errors"]]
    assert check_form(trade_quantity="2,5", engine="events")["values"]["trade_quantity"] == "2.5"
    assert check_form(trade_quantity="0")["errors"] == [] and check_form(trade_quantity="")["errors"] == []
    for bad in ("-1", "x", "1e3", "1000000000001"):
        assert one(trade_quantity=bad, engine="events") == [("trade_quantity", "Quantità fissa: scrivi un numero tra 0 e "
            "1000000000000, oppure lascia il campo vuoto per spegnere la quantità fissa (resta la quota investita).")], bad


def test_events_answer_says_how_it_bought_and_the_orders_it_skipped(page):
    u = page("""
      const p = await loaded();
      p.change("bt-engine", "events"); p.el("bt-qty").value = "3";
      p.el("bt-run").click(); await p.settle();
      const ev = BT({ engine: "events", sizing: "fixed", trade_quantity: 3, position_size_pct: null, strict: false },
        { rejected: [{ date: "2025-03-04", side: "BUY", price: 1, quantity: 3, reason: "cassa" }], skipped: [],
          assumptions: { engine: "events", sizing: { position_size_pct: null, trade_quantity: 3, trade_quantity_modeled: true },
                         execution: { mode: "next_open", rule: "r" } } });
      const fixed = await p.backtested(ev);
      p.change("bt-qty", "0"); p.el("bt-run").click(); await p.settle();
      const share = await p.backtested(BT({ engine: "events", sizing: "percent", trade_quantity: 0, position_size_pct: 40 },
        { rejected: [], skipped: [{}, {}], assumptions: { engine: "events", sizing: { position_size_pct: 40, trade_quantity: 0,
          trade_quantity_modeled: true } } }));
      p.change("bt-engine", "vectorized"); p.el("bt-run").click(); await p.settle();
      const vec = await p.backtested(BT());
      return { fixed, share, vec };
    """)
    assert not u["fixed"]["bt-engine-used"]["hidden"]
    assert u["fixed"]["bt-engine-used"]["text"] == ("Motore a eventi: ordini veri del PaperBroker, quantità fissa 3 a ogni acquisto; "
        "ordini rifiutati 1, saltati 0. La sensibilità ai costi resta del motore vettorizzato.")
    rows = dict(re.findall(r'data-field="(\w+)">([^<]*)<', u["fixed"]["bt-assumptions-body"]["html"]))
    assert rows["engine"] == "backtest a eventi: ordini veri del PaperBroker, barra per barra come il bot"
    assert rows["sizing"] == "quantità fissa 3 a ogni acquisto (TRADE_QUANTITY)"
    assert u["share"]["bt-engine-used"]["text"].startswith("Motore a eventi: ordini veri del PaperBroker, quota 40% della cassa a "
                                                      "ogni acquisto; ordini rifiutati 0, saltati 2.")
    assert u["vec"]["bt-engine-used"]["hidden"] and u["vec"]["bt-engine-used"]["text"] == ""


# ------------------------------------------------------ Giro 4: grafico dei prezzi (Piano 19 e 45)
@needs_node
def test_api_dates_become_utc_seconds():
    assert run_js('[utcSeconds("2025-03-03"), utcSeconds("2026-11-27T13:35:00"), utcSeconds("2026-11-27T13:35"),'
                  ' utcSeconds("2026-11-27T09:35:00-04:00"), utcSeconds("2026-11-27T13:35:00Z"), utcSeconds("boh"), utcSeconds(null)]') == \
        [1740960000, 1795786500, 1795786500, 1795786500, 1795786500, None, None]


@needs_node
def test_drawdown_is_computed_from_the_equity():
    assert run_js("drawdownPct([100, 110, 99, 120, null, 90])") == [0, 0, pytest.approx(-10), 0, None, -25]


@needs_node
def test_price_series_and_markers():
    u = run_js("""(() => {
      const bars = [{ date: "2025-03-03", open: 1, high: 2, low: 0.5, close: 1.5, sma_short: 1.2, sma_long: null },
                    { date: "2025-03-04", open: null, high: null, low: null, close: 1.6, sma_short: 1.3, sma_long: 1.1 },
                    { date: "2025-03-04", open: 1, high: 2, low: 1, close: 1.7 },        // stessa data: saltata
                    { date: "boh", close: 1 },
                    { date: "2025-03-05", open: 1.6, high: 1.9, low: 1.4, close: 1.8, sma_short: 1.4, sma_long: 1.2 }];
      const s = priceSeries(bars);
      const m = priceMarkers([{ date: "2025-03-05", side: "SELL" }, { date: "2025-03-04", side: "BUY" },
                              { date: "2025-03-05", side: "BUY" }, { date: "2024-01-01", side: "BUY" }, { date: "2025-03-04", side: "X" }], s.index);
      return { s, m, w: tripWindow({ entry_time: "2025-03-04", exit_time: "2025-03-05", status: "closed" }, s.candles.map(c => c.time)),
               open: tripWindow({ entry_time: "2025-03-03", exit_time: null, status: "open" }, s.candles.map(c => c.time)),
               none: tripWindow({ entry_time: "2020-01-01" }, s.candles.map(c => c.time)) };
    })()""")
    s, m = u["s"], u["m"]
    assert [c["time"] for c in s["candles"]] == [1740960000, 1741046400, 1741132800] and s["skipped"] == 2
    assert s["candles"][1] == {"time": 1741046400, "open": 1.6, "high": 1.6, "low": 1.6, "close": 1.6}
    assert [x["time"] for x in s["short"]] == [1740960000, 1741046400, 1741132800] and len(s["long"]) == 2
    assert [(x["time"], x["text"], x["position"], x["shape"]) for x in m["markers"]] == [
        (1741046400, "BUY", "belowBar", "arrowUp"), (1741132800, "SELL", "aboveBar", "arrowDown"),
        (1741132800, "BUY", "belowBar", "arrowUp")]
    assert m["missing"] == 2
    assert u["w"] == {"from": 1740960000, "to": 1741132800} and u["open"]["to"] == 1741132800 and u["none"] is None


def _curve(n=40, start="2025-03-03"):
    import datetime
    d0 = datetime.date.fromisoformat(start)
    return [{"date": (d0 + datetime.timedelta(days=i)).isoformat(), "equity": 10000 + (i % 7) * 50 - i * 3,
             "benchmark": 10000 + i, "in_market": i % 2} for i in range(n)]


def test_price_chart_draws_candles_averages_markers_and_drawdown(page):
    curve = _curve()
    trades = [{"date": curve[5]["date"], "side": "BUY", "price": 1}, {"date": curve[9]["date"], "side": "SELL", "price": 1},
              {"date": curve[20]["date"], "side": "BUY", "price": 1}, {"date": curve[20]["date"], "side": "SELL", "price": 1},
              {"date": curve[30]["date"], "side": "BUY", "price": 1}]
    trips = [{"entry_time": curve[5]["date"], "exit_time": curve[9]["date"], "status": "closed", "bars": 4},
             {"entry_time": curve[20]["date"], "exit_time": curve[20]["date"], "status": "closed", "bars": 0},
             {"entry_time": curve[30]["date"], "exit_time": curve[39]["date"], "status": "open", "bars": 9}]
    u = page(f"""
      const p = await loaded();
      const curve = {json.dumps(curve)};
      const body = BT({{}}, {{ equity_curve: curve, trades: {json.dumps(trades)}, round_trips: {json.dumps(trips)}, bars: BARS(curve) }});
      const view = await p.backtested(body);
      const g = p.lwc();
      p.run("showTrip(0)"); const first = p.lwc().range;
      p.run("showTrip(2)"); const open = p.lwc().range;
      const rows = (view.trades.html.match(/<tr[^>]*data-trip="(\\d+)"/g) || []).map(r => r.match(/data-trip="(\\d+)"/)[1]);
      // Un nuovo backtest toglie il grafico di prima.
      p.el("bt-run").click(); await p.settle();
      const during = p.lwc();
      const utcHidden = p.el("price-utc").hidden;
      return {{ g, first, open, rows, view, during, utcHidden }};
    """)
    g = u["g"]
    assert g["live"] == 1 and g["opts"]["autoSize"] is True and g["opts"]["layout"]["attributionLogo"] is True
    assert len(g["candles"]) == len(curve) and g["fitted"] == 1
    times = [c["time"] for c in g["candles"]]
    assert times == sorted(set(times)) and times[0] == 1740960000, "secondi UTC, strettamente crescenti"
    assert [(x["title"], x["pane"], len(x["data"])) for x in g["lines"]] == [("SMA breve", 0, 40), ("SMA lunga", 0, 40)]
    assert len(g["markers"]) == len(trades), "un segno per ordine eseguito"
    assert [m["text"] for m in g["markers"]] == ["BUY", "SELL", "BUY", "SELL", "BUY"]
    (dd,) = g["area"]
    assert dd["pane"] == 1 and dd.get("title") is None and dd["tick"] == "-12,35%" and len(dd["data"]) == len(curve)
    assert dd["data"][0]["value"] == 0 and min(x["value"] for x in dd["data"]) < 0 and g["factors"] == [3, 1]
    assert "3 ordini" not in g["aria"] and "5 ordini eseguiti" in g["aria"] and "SPY" in g["aria"]
    # Clic sulle righe: il tratto del trade con margine; l'aperto arriva all'ultima candela.
    assert u["first"] == {"from": times[2], "to": times[12]} and u["open"]["to"] == times[-1]
    assert u["rows"] == ["2", "1", "0"], "data-trip: posizione in round_trips (la tabella parte dal più recente)"
    assert not u["view"]["trades-hint"]["hidden"] and u["view"]["price-note"]["hidden"]
    assert u["during"]["live"] == 0, "durante il nuovo calcolo non resta il grafico di prima"
    assert u["utcHidden"] is True, "con candele giornaliere la legenda non parla di UTC"


def test_price_chart_says_why_it_is_missing(page):
    u = page("""
      const out = {};
      const curve = BT().equity_curve;
      let p = await loaded({ lwcLib: false });
      out.nolib = { ...(await p.backtested(BT({}, { bars: BARS(curve) }))), lwc: p.lwc() };
      p = await loaded();
      out.old = { ...(await p.backtested(BT())), lwc: p.lwc() };
      return out;
    """)
    for key, why in (("nolib", "la libreria Lightweight Charts non si è caricata (CDN non raggiungibile o file rifiutato dal controllo d'integrità)"),
                     ("old", "la risposta dell'API non ha le candele (versione precedente)")):
        v = u[key]
        assert v["price-note"]["text"] == f"Grafico dei prezzi non disponibile: {why}." and not v["price-note"]["hidden"], v["price-note"]
        assert v["price-wrap"]["hidden"] and v["lwc"]["live"] == 0 and v["trades-hint"]["hidden"]
        assert "data-trip" not in v["trades"]["html"], "senza grafico le righe non promettono di mostrare nulla"


def test_intraday_price_chart_shows_the_time_in_utc(page):
    curve = [{"date": f"2026-11-27T{9 + i // 12:02d}:{(i % 12) * 5:02d}:00", "equity": 10000 - i, "benchmark": 10000, "in_market": 1}
             for i in range(30)]
    u = page(f"""
      const p = await loaded();
      const curve = {json.dumps(curve)};
      await p.backtested(BT({{ end: curve[29].date, start: curve[0].date }}, {{ equity_curve: curve, trades: [], round_trips: [],
        bars: BARS(curve), interval: "5m" }}));
      return {{ ...p.lwc(), utcHidden: p.el("price-utc").hidden }};
    """)
    assert u["opts"]["timeScale"]["timeVisible"] is True and u["candles"][1]["time"] - u["candles"][0]["time"] == 300
    assert u["candles"][0]["time"] == 1795770000 and "(ora UTC)" in u["aria"] and u["markers"] == []
    assert u["utcHidden"] is False


def test_price_chart_legend_credits_tradingview():
    legend = re.search(r'<div id="price-wrap">.*?</small>', HTML, re.S).group(0)
    assert 'href="https://www.tradingview.com/"' in legend and "Lightweight Charts" in legend and "UTC" in legend
    assert "attributionLogo: true" in function_body("drawPriceChart")


# ------------------------------------------------------ Giro 4: Subresource Integrity (Piano 66)
def test_every_external_script_has_subresource_integrity():
    tags = re.findall(r"<script\b[^>]*>", HTML)
    external = [t for t in tags if re.search(r'\bsrc="https?://', t)]
    assert len(external) == 2, external
    for tag in external:
        assert re.search(r'\bintegrity="sha384-[A-Za-z0-9+/]{64}"', tag), tag
        assert 'crossorigin="anonymous"' in tag, tag
        assert re.search(r'src="https://cdn\.jsdelivr\.net/npm/[a-z.-]+@\d+\.\d+\.\d+/dist/[\w.-]+\.js"', tag), \
            "versione esatta, file del pacchetto npm così com'è (l'hash vale per quei byte)"
    # Lo script della pagina resta l'unico <script> senza attributi (SCRIPT lo cerca così).
    assert tags.count("<script>") == 1
    assert 'src="https://cdn.jsdelivr.net/npm/lightweight-charts@5.3.0/dist/lightweight-charts.standalone.production.js"' in HTML


def test_cdn_hashes_match_the_npm_files_when_they_are_at_hand():
    # Con i pacchetti npm scaricati (vedi .claude/references/librerie-cdn.md) l'hash si ricalcola dai file.
    import base64
    import hashlib
    import os

    checked = 0
    for env, name in (("CHARTJS_FILE", "chart.js"), ("LWC_FILE", "lightweight-charts")):
        path = os.environ.get(env)
        if not path or not Path(path).is_file():
            continue
        digest = base64.b64encode(hashlib.sha384(Path(path).read_bytes()).digest()).decode()
        # i tag hanno anche `defer` (e altri attributi) prima di src
        m = re.search(rf'<script[^>]*\bsrc="[^"]*/npm/{re.escape(name)}@[^"]*"[^>]*>', HTML)
        assert m, f"tag <script> di {name} dal CDN non trovato"
        assert f'integrity="sha384-{digest}"' in m.group(0), (env, digest)
        checked += 1
    if not checked:
        pytest.skip("CHARTJS_FILE e LWC_FILE non impostate")


def test_every_id_in_the_page_is_unique():
    ids = re.findall(r'\bid="([^"]+)"', HTML)
    assert sorted({i for i in ids if ids.count(i) > 1}) == []


def test_price_markers_drop_the_words_on_phones(page):
    curve = _curve(12)
    trades = [{"date": curve[3]["date"], "side": "BUY", "price": 1}, {"date": curve[6]["date"], "side": "SELL", "price": 1}]
    u = page(f"""
      const out = {{}};
      for (const wide of [true, false]) {{
        const p = await loaded({{ wide }});
        await p.backtested(BT({{}}, {{ equity_curve: {json.dumps(curve)}, trades: {json.dumps(trades)}, round_trips: [], bars: BARS({json.dumps(curve)}) }}));
        out[wide ? "wide" : "phone"] = p.lwc().markers.map(m => [m.text, m.shape, m.color]);
      }}
      return out;
    """)
    assert u["wide"] == [["BUY", "arrowUp", "#22c55e"], ["SELL", "arrowDown", "#ef4444"]]
    assert u["phone"] == [["", "arrowUp", "#22c55e"], ["", "arrowDown", "#ef4444"]]


# ------------------------------------------- Giro 4: studi (Piano 16, 17 e 34), formati I4 e I5
TAIL = {"symbol": "SPY", "interval": "1d", "period": "2y", "data_source": "mock"}
_TRAIN = {"bars": 254, "total_return_pct": 7.06, "cagr_pct": 7.0, "sharpe_ratio": 0.493, "sortino_ratio": 0.746, "calmar_ratio": 0.516,
          "max_drawdown_pct": -13.57, "round_trips": 5, "num_trades": 10, "buy_and_hold_return_pct": 18.55}
HOLDOUT = {"objective": "jesse", "optimal_trades": 30, "jesse_ratio": "sharpe",
           "split": {"train_start": "2024-12-26", "training_evaluated_from": "2025-05-14", "train_end": "2026-05-04",
                     "test_start": "2026-05-05", "test_end": "2026-12-01", "train_bars": 353, "training_evaluated_bars": 254, "test_bars": 151},
           "candidates": [{"parameters": {"short_window": 5, "long_window": 50}, "score": 0.0001, "usable": False, "training": _TRAIN},
                          {"parameters": {"short_window": 20, "long_window": 100}, "score": 0.0001, "usable": False,
                           "training": {**_TRAIN, "total_return_pct": -0.3, "sharpe_ratio": 0.06}}],
           "usable": False, "usable_candidates": 0, "chosen_index": 0, "chosen_reason": "first_by_order",
           "chosen": {"short_window": 5, "long_window": 50}, "training": _TRAIN,
           "test": {**_TRAIN, "bars": 151, "total_return_pct": 8.63, "sharpe_ratio": 0.99}, "degraded": True,
           "degrade_reason": "below_threshold", "degrade_threshold": 0.5, "candidates_count": 2,
           "note": "un solo taglio training/test: rilanciarlo dopo aver visto il test equivale a scegliere sul test", **TAIL}
MC = {"method": "shuffle", "simulations": 200, "seed": 12345, "exposure": 1.0, "trades": 2, "level": "closed_trades", "sample_warning": True,
      "actual": {"final_return_pct": -4.0965, "max_drawdown_pct": -5.1045},
      "final_return_pct": {"p5": -4.0965, "p25": -4.0965, "p50": -4.0965, "p75": -4.0965, "p95": -4.0965},
      "max_drawdown_pct": {"p5": -9.0865, "p25": -9.0865, "p50": -9.0865, "p75": -5.2234, "p95": -5.1045},
      "note": "drawdown sull'equity a fine trade: sottostima quello per barra", "bands_note": None,
      "bands": {"step": [0, 1, 2], "p5": [0.0, -4.1962, -8.1012], "p25": [0.0, -4.0, -5.2], "p50": [0.0, -4.0, -5.1],
                "p75": [0.0, -1.0, 1.1], "p95": [0.0, 5.4888, 4.3577], "actual": [0.0, -4.076, -5.1045]}, **TAIL}
SIGNAL = {"entry": "next_open", "warmup_bars": 49, "bars": 504,
          "horizons": [{"horizon": 1, "events": 5, "excluded_events": 0, "positive_pct": 0.0, "mean_pct": -0.5187, "median_pct": -0.4331,
                        "worst_pct": -1.1215, "fragility_ratio": None, "baseline": {"bars": 454, "positive_pct": 48.24, "mean_pct": 0.0272,
                        "median_pct": -0.0373}, "excess_mean_pct": -0.5458}],
          "events": [{"date": "2025-05-21", "returns_pct": {"1": -0.4}}] * 5,
          "note": "qualità del segnale, non un rendimento ottenibile: niente costi, uscite né sovrapposizioni", **TAIL}


def test_study_panels_are_closed_and_say_they_use_the_vectorized_engine():
    for box in ("study-holdout", "study-mc", "study-signal"):
        tag = re.search(rf'<details id="{box}"[^>]*>', HTML).group(0)
        assert " open" not in tag, tag
    assert "sempre con il motore vettorizzato" in re.search(r'id="studies-note">(.*?)</div>', HTML).group(1)


def test_studies_run_only_when_opened_with_the_backtest_parameters(page):
    u = page(f"""
      const p = await loaded();
      p.change("bt-engine", "events"); p.el("bt-qty").value = "2";
      p.el("bt-run").click(); await p.settle();
      await p.backtested(BT());
      const before = ["holdout", "monte-carlo", "signal-study"].map(x => p.sentTo("/api/backtest/" + x));
      const open = (id) => {{ p.el(id).open = true; p.el(id).listeners.toggle.forEach(f => f({{}})); }};
      open("study-holdout"); await p.settle();
      const ho = p.query("/api/backtest/holdout");
      const busy = p.el("study-holdout").getAttribute("aria-busy");
      await p.respond("/api/backtest/holdout", 200, {json.dumps(HOLDOUT)});
      p.el("sig-horizons").value = " 1, 5 ,20 "; open("study-signal"); await p.settle();
      const sig = p.query("/api/backtest/signal-study");
      await p.respond("/api/backtest/signal-study", 200, {json.dumps(SIGNAL)});
      // Chiuso e riaperto: già calcolato per questo backtest, nessuna richiesta nuova.
      p.el("study-holdout").open = false; open("study-holdout"); await p.settle();
      return {{ before, ho, busy, sig, again: p.sentTo("/api/backtest/holdout"),
               holdout: p.el("study-holdout-body").innerHTML, signal: p.el("study-signal-body").innerHTML,
               idle: p.el("study-holdout").getAttribute("aria-busy") }};
    """)
    assert u["before"] == [0, 0, 0], "nessuno studio finché il suo riquadro non si apre"
    assert u["ho"] == FIRST_QUERY, "studi sui parametri del backtest, senza motore né quantità"
    assert u["sig"] == {**FIRST_QUERY, "horizons": "1,5,20"} and u["again"] == 1
    assert u["busy"] == "true" and u["idle"] == "false"
    h = text_of(u["holdout"])
    assert "Training dal 2025-05-14 al 2026-05-04 (254 barre valutate), test dal 2026-05-05 al 2026-12-01 (151 barre)" in h
    assert "scelto SMA 5/50 solo sul training" in h and "Candidati: 2" in h
    assert "non utilizzabile" in h and "Nessun candidato è utilizzabile sul training (0 su 2)" in h
    assert "degradato" in h and "Sharpe di test sotto la soglia rispetto a quello di training (soglia 50%)" in h
    assert "Non riscegliere dopo aver visto il test" in h
    assert 'class="chosen"' in u["holdout"] and u["holdout"].count("<tr") == 3 + 8, "candidati e training contro test"
    s = text_of(u["signal"])
    assert "senza costi" in s and "5 passaggi del segnale da 0 a 1" in s and "Baseline: media %" in s and "-0,55" in s


def test_superseded_study_answers_are_dropped(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      const open = (id) => {{ p.el(id).open = true; p.el(id).listeners.toggle.forEach(f => f({{}})); }};
      open("study-mc"); await p.settle();
      p.change("mc-method", "bootstrap"); await p.settle();          // secondo calcolo dello stesso studio: in fila
      const queued = p.open("/api/backtest/monte-carlo").length;
      await p.respond("/api/backtest/monte-carlo", 200, {{ ...{json.dumps(MC)}, simulations: 111 }});
      const afterOld = p.el("study-mc-body").textContent;
      const methods = [0, 1].map(i => p.query("/api/backtest/monte-carlo", i).method);
      await p.respond("/api/backtest/monte-carlo", 200, {{ ...{json.dumps(MC)}, method: "bootstrap", simulations: 222 }});
      const afterNew = p.el("study-mc-body").textContent;
      // Nuovo backtest mentre lo studio calcola: la risposta vecchia non si mostra, e lo studio riparte (è aperto).
      p.change("mc-method", "shuffle"); await p.settle();
      p.el("bt-run").click(); await p.settle();
      await p.respond("/api/backtest/monte-carlo", 200, {{ ...{json.dumps(MC)}, simulations: 333 }});
      const during = p.el("study-mc-body").textContent;
      await p.backtested(BT());
      await p.settle();
      const restarted = p.open("/api/backtest/monte-carlo").length;
      return {{ methods, queued, afterOld, afterNew, during, restarted }};
    """)
    assert u["methods"] == ["shuffle", "bootstrap"] and u["queued"] == 1, "uno studio alla volta"
    assert u["afterOld"] == "Calcolo in corso…" and "222 scenari" in u["afterNew"] and "ricampionati" in u["afterNew"]
    assert "333" not in u["during"] and u["restarted"] == 1


def test_monte_carlo_band_on_the_equity_chart_at_the_exit_instants(page):
    curve = _curve(12)
    trips = [{"entry_time": curve[2]["date"], "exit_time": curve[4]["date"], "status": "closed", "bars": 2},
             {"entry_time": curve[6]["date"], "exit_time": curve[9]["date"], "status": "closed", "bars": 3},
             {"entry_time": curve[10]["date"], "exit_time": curve[11]["date"], "status": "open", "bars": 1}]
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT({{}}, {{ equity_curve: {json.dumps(curve)}, round_trips: {json.dumps(trips)}, trades: [],
                                     assumptions: {{ engine: "vectorized" }} }}));
      p.el("study-mc").open = true; p.el("study-mc").listeners.toggle.forEach(f => f({{}})); await p.settle();
      await p.respond("/api/backtest/monte-carlo", 200, {json.dumps(MC)});
      const ds = p.run("chart.config.data.datasets.map(d => [d.label, d.data])");
      const text = p.el("study-mc-body").textContent;
      p.el("bt-run").click(); await p.settle(); await p.backtested(BT());
      return {{ ds, text, after: p.run("chart.config.data.datasets.map(d => d.label)") }};
    """)
    labels = [d[0] for d in u["ds"]]
    assert labels == ["Strategia SPY", "Buy & Hold", "Monte Carlo p95", "Monte Carlo p5"]
    hi, lo = u["ds"][2][1], u["ds"][3][1]
    assert [i for i, v in enumerate(hi) if v is not None] == [0, 4, 9], "inizio della curva e uscite dei trade chiusi"
    assert hi[4] == pytest.approx(10000 * 1.054888) and lo[9] == pytest.approx(10000 * (1 - 0.081012))
    t = html.unescape(u["text"])
    assert "200 scenari (ordine dei trade rimescolato, seme 12345) su 2 trade chiusi, quota 100%" in t
    assert "campione piccolo" in t and "Banda p5–p95 sul grafico dell'equity" in t and "-9,09" in t
    assert u["after"] == ["Strategia SPY", "Buy & Hold"], "un nuovo backtest ridisegna il grafico senza la banda vecchia"


def test_study_errors_are_said_in_the_panel_with_a_retry_and_on_the_right_field(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      const open = (id) => {{ p.el(id).open = true; p.el(id).listeners.toggle.forEach(f => f({{}})); }};
      // Orizzonti sbagliati: fermati nel browser, sul campo giusto, nessuna richiesta.
      p.el("sig-horizons").value = "1,2,3,4,5,6"; open("study-signal"); await p.settle();
      const local = {{ text: p.el("study-signal-body").textContent, invalid: p.el("sig-horizons").getAttribute("aria-invalid"),
                      sent: p.sentTo("/api/backtest/signal-study") }};
      // Un 422 del server sugli orizzonti segna lo stesso campo; niente «Riprova» (rimanderebbe la stessa richiesta):
      // si corregge il campo e lo studio riparte. Lo studio non è «fatto».
      p.el("sig-horizons").value = "1, 5"; p.change("sig-horizons", "1, 5"); await p.settle();
      const fixed = p.el("sig-horizons").getAttribute("aria-invalid");
      await p.respond("/api/backtest/signal-study", 422, {{ detail: "horizons: ogni valore deve essere tra 1 e 250" }});
      const body = p.el("study-signal-body");
      const server = {{ text: body.textContent, invalid: p.el("sig-horizons").getAttribute("aria-invalid"),
                       button: body.querySelector("button") && body.querySelector("button").attrs["aria-label"] }};
      p.change("sig-horizons", "1, 5"); await p.settle();
      const retried = p.open("/api/backtest/signal-study").length;
      await p.respond("/api/backtest/signal-study", 200, {json.dumps(SIGNAL)});
      // Chiuso e riaperto dopo un errore: si ricalcola (non era «fatto»).
      open("study-holdout"); await p.settle();
      await p.respond("/api/backtest/holdout", 500, {{ detail: "guasto" }});
      p.el("study-holdout").open = false; open("study-holdout"); await p.settle();
      return {{ local, fixed, server, retried, again: p.open("/api/backtest/holdout").length,
               ok: p.el("study-signal-body").textContent.includes("passaggi") }};
    """)
    assert u["local"] == {"text": "Errore: Orizzonti: al massimo 5 valori (ora 6).", "invalid": "true", "sent": 0}
    assert u["fixed"] is None, "corretto il campo, il segno se ne va"
    assert u["server"] == {"text": "Errore: «Orizzonti»: ogni valore deve essere tra 1 e 250 Correggi il campo segnato: lo studio "
                                   "riparte da solo. ", "invalid": "true", "button": None}
    assert u["retried"] == 1 and u["ok"] and u["again"] == 1


@needs_node
def test_horizons_are_checked_like_the_api():
    assert run_js('["1,5,20", " 1 , 5 ", "1,2,3,4,5,6", "0", "251", "1,1", "a", "", "1,,2"].map(checkHorizons)') == [
        {"value": "1,5,20"}, {"value": "1,5"}, {"error": "Orizzonti: al massimo 5 valori (ora 6)."},
        {"error": "Orizzonti: ogni valore tra 1 e 250 barre."}, {"error": "Orizzonti: ogni valore tra 1 e 250 barre."},
        {"error": "Orizzonti: senza ripetizioni."}] + [{"error": "Orizzonti: scrivi numeri interi separati da virgole, per esempio 1,5,20."}] * 3


def test_open_studies_run_one_at_a_time(page):
    u = page(f"""
      const p = await loaded();
      for (const id of ["study-holdout", "study-mc", "study-signal"]) p.el(id).open = true;
      await p.backtested(BT());
      const open = () => ["holdout", "monte-carlo", "signal-study"].map(x => p.open("/api/backtest/" + x).length);
      const steps = [open()];
      const waiting = p.el("study-mc-body").textContent;
      await p.respond("/api/backtest/holdout", 200, {json.dumps(HOLDOUT)}); steps.push(open());
      await p.respond("/api/backtest/monte-carlo", 200, {json.dumps(MC)}); steps.push(open());
      await p.respond("/api/backtest/signal-study", 200, {json.dumps(SIGNAL)}); steps.push(open());
      return {{ steps, waiting }};
    """)
    assert u["steps"] == [[1, 0, 0], [0, 1, 0], [0, 0, 1], [0, 0, 0]]
    assert u["waiting"] == "In attesa degli altri studi…"


def test_busy_server_503_is_retried_once_by_itself(page):
    u = page("""
      const p = await loaded();
      await p.backtested(BT());
      p.el("study-holdout").open = true; p.el("study-holdout").listeners.toggle.forEach(f => f({}));  await p.settle();
      await p.respond("/api/backtest/holdout", 503, { detail: "Un altro studio è in corso: riprova tra poco." });
      const first = { text: p.el("study-holdout-body").textContent, timers: p.timers() };
      await p.fireTimers();
      const again = p.open("/api/backtest/holdout").length;
      await p.respond("/api/backtest/holdout", 503, { detail: "Un altro studio è in corso: riprova tra poco." });
      return { first, again, second: p.el("study-holdout-body").textContent, timers: p.timers() };
    """)
    assert u["first"]["text"] == "Server occupato con un altro calcolo: nuovo tentativo tra 5 secondi…" and 5000 in u["first"]["timers"]
    assert u["again"] == 1
    assert u["second"] == "Errore: Un altro studio è in corso: riprova tra poco. Riprova", "la seconda volta: errore con «Riprova»"
    assert 5000 not in u["timers"], "un solo tentativo automatico"


def test_monte_carlo_band_is_not_drawn_on_the_event_engine_and_follows_the_execution_rule(page):
    curve = _curve(12)
    trips = [{"entry_time": curve[2]["date"], "exit_time": curve[4]["date"], "status": "closed", "bars": 2},
             {"entry_time": curve[6]["date"], "exit_time": curve[9]["date"], "status": "closed", "bars": 3}]
    u = page(f"""
      const out = {{}};
      for (const [name, engine, execution] of [["events", "events", "next_open"], ["close", "vectorized", "close"]]) {{
        const p = await loaded();
        if (engine === "events") {{ p.change("bt-engine", "events"); p.el("bt-run").click(); await p.settle(); }}
        await p.backtested(BT({{ params: {{ ...BT().metrics.params, execution }} }}, {{ equity_curve: {json.dumps(curve)},
          round_trips: {json.dumps(trips)}, trades: [], assumptions: {{ engine }} }}));
        p.el("study-mc").open = true; p.el("study-mc").listeners.toggle.forEach(f => f({{}})); await p.settle();
        await p.respond("/api/backtest/monte-carlo", 200, {json.dumps(MC)});
        out[name] = {{ ds: p.run("chart.config.data.datasets.map(d => [d.label, d.data])"), text: p.el("study-mc-body").textContent }};
      }}
      return out;
    """)
    assert [d[0] for d in u["events"]["ds"]] == ["Strategia SPY", "Buy & Hold"]
    assert "Banda non disegnata: il backtest sopra usa il motore a eventi." in u["events"]["text"]
    hi = u["close"]["ds"][2][1]
    assert [i for i, v in enumerate(hi) if v is not None] == [0, 5, 10], "con close: la barra dopo l'uscita"


def test_signal_study_says_when_the_event_list_is_cut(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      p.el("study-signal").open = true; p.el("study-signal").listeners.toggle.forEach(f => f({{}})); await p.settle();
      await p.respond("/api/backtest/signal-study", 200, {{ ...{json.dumps(SIGNAL)}, events_total: 550, events_truncated: true }});
      return p.el("study-signal-body").textContent;
    """)
    assert "550 passaggi del segnale da 0 a 1, mostrati gli ultimi 5 · senza costi." in u


def test_study_notes_are_sentences():
    esc = re.search(r"^const esc = .*$", SCRIPT, re.M).group(0).replace("const esc", "globalThis.esc")
    out = run_js("""(() => { %s; return [sentence("qualità del segnale: niente costi"), sentence("Già una frase."), sentence(null),
      holdoutHtml({ note: "un solo taglio training/test: rilanciarlo equivale a scegliere sul test", usable: false, degraded: false, candidates: [] })]; })()""" % esc)
    assert out[:3] == ["Qualità del segnale: niente costi.", "Già una frase.", "—"]
    h = out[3]
    assert "<strong>Non riscegliere dopo aver visto il test.</strong> Un solo taglio training/test: rilanciarlo" in h
    assert "non utilizzabile" in h and "tenuto" not in h, "mai «non utilizzabile» e «tenuto» insieme"


def test_static_site_runs_the_studies_in_python_or_says_they_are_missing(page):
    u = page("""
      const out = {};
      for (const has of [true, false]) {
        const s = makePage({ staticSite: true }); await s.settle();
        s.run(`loadPython = async () => ({ py: { toPy: (x) => x }, json: { dumps: (x) => JSON.stringify(x) },
          api: { snapshot_name: () => { throw new Error("no"); } }, index: { symbols: {} },
          studies: ${has} ? { holdout: (p, csv) => ({ got: p, csv }) } : null })`);
        out[has] = await s.run(`staticGet("/api/backtest/holdout", new URLSearchParams({ symbol: "SPY", train_frac: "0.7" }))`);
      }
      return out;
    """)
    assert u["true"] == {"ok": True, "status": 200, "body": {"got": {"symbol": "SPY", "train_frac": "0.7"}, "csv": None}}
    assert u["false"] == {"ok": False, "status": 404, "body": {"detail": "studio non disponibile senza server: modulo mancante"}}


def test_static_studies_module_that_fails_to_import_leaves_the_backtest_working():
    body = function_body("loadPython")
    assert "try { studies = py.pyimport(\"web.studies\"); }" in body and "studiesWhy" in body
    assert "studiesWhy" in function_body("staticGet")


# ------------------------------------------------- Giro 4, dopo QA: modulo, grafici, CDN, tastiera
@needs_node
def test_stops_with_the_event_engine_are_sent_now_that_the_engine_models_them():
    # Integrazione del giro 4: il motore a eventi ha gli stop (branch del backtest), il modulo non li ferma più.
    assert check_form(stop_loss_pct="2", engine="events")["errors"] == []
    assert check_form(stop_loss_pct="2", take_profit_pct="5", trailing_pct="3", engine="events")["errors"] == []
    assert "const EVENTS_MODEL_STOPS = true;" in SCRIPT


def test_event_engine_with_stops_shows_the_exit_reasons(page):
    u = page("""
      const p = await loaded();
      await p.backtested(BT());
      p.el("bt-advanced").open = true; p.change("bt-engine", "events"); p.el("bt-stop").value = "2"; p.el("bt-trailing").value = "4";
      p.el("bt-run").click(); await p.settle();
      const sent = p.query("/api/backtest?");
      const view = await p.backtested(BT({ engine: "events", exit_reasons: { signal: 1, stop_loss: 2, take_profit: 0, trailing_stop: 1, risk_stop_loss: 1 },
        params: { ...BT().metrics.params, stop_loss_pct: 2, trailing_pct: 4 } },
        { round_trips: [TRIP({ exit_reason: "risk_stop_loss" }), TRIP({ exit_reason: "stop_loss" })], assumptions: { engine: "events" } }));
      return { sent, view, rows: p.el("trades").innerHTML };
    """)
    assert u["sent"]["engine"] == "events" and u["sent"]["stop_loss_pct"] == "2" and u["sent"]["trailing_pct"] == "4"
    stats = text_of(u["view"]["more-stats-body"]["html"])
    assert "segnale 1 · stop loss 2 · trailing stop 1 · stop delle protezioni 1" in stats
    assert "stop delle protezioni" in text_of(u["rows"]) and u["view"]["bt-stops"]["text"].startswith("Stop attivi: stop loss 2% · trailing stop 4%.")


def test_fixed_quantity_answer_does_not_talk_about_the_share(page):
    u = page("""
      const p = await loaded();
      p.change("bt-engine", "events"); p.el("bt-qty").value = "3"; p.el("bt-size").value = "50";
      p.el("bt-run").click(); await p.settle();
      return (await p.backtested(BT({ engine: "events", trade_quantity: 3, sizing: "fixed",
        params: { ...BT().metrics.params, position_size_pct: 50 } }, { rejected: [], skipped: [{}], skipped_total: 120, rejected_total: 7 })));
    """)
    assert "quota investita" not in u["bt-params"]["text"], u["bt-params"]["text"]
    assert "ordini rifiutati 7, saltati 120" in u["bt-engine-used"]["text"], "i conteggi vengono dai totali"


def test_price_chart_error_does_not_stop_costs_and_studies(page):
    u = page("""
      const p = await loaded();
      p.ctx.LightweightCharts.LineSeries = "Rotta";
      const orig = p.ctx.LightweightCharts.createChart;
      p.ctx.LightweightCharts.createChart = (el, o) => { const c = orig(el, o), add = c.addSeries;
        c.addSeries = (t, ...a) => { if (t === "Rotta") throw new Error("guasto"); return add(t, ...a); }; return c; };
      p.el("study-mc").open = true;
      await p.respond("/api/backtest", 200, BT({}, { bars: BARS(BT().equity_curve) }));
      return { ...p.bt(), costs: p.open("/api/backtest/costs").length, mc: p.open("/api/backtest/monte-carlo").length, lwc: p.lwc() };
    """)
    assert u["price-note"]["text"] == "Grafico dei prezzi non disponibile: errore nel disegno del grafico." and not u["price-note"]["hidden"]
    assert u["costs"] == 1 and u["mc"] == 1 and u["lwc"]["live"] == 0 and u["price-wrap"]["hidden"]


def test_drawdown_skips_repeated_dates(page):
    u = page("""
      const p = await loaded();
      const curve = [...BT().equity_curve, { ...BT().equity_curve[3] }];
      await p.backtested(BT({}, { equity_curve: curve, bars: BARS(BT().equity_curve) }));
      return { lwc: p.lwc(), note: p.el("price-note").textContent };
    """)
    assert u["lwc"]["live"] == 1 and len(u["lwc"]["area"][0]["data"]) == 4


def test_price_chart_options_after_review(page):
    u = page("""
      const out = {};
      for (const wide of [true, false]) {
        const p = await loaded({ wide });
        const curve = BT().equity_curve;
        await p.backtested(BT({}, { equity_curve: curve, bars: BARS(curve) }));
        out[wide ? "wide" : "phone"] = p.lwc();
      }
      return out;
    """)
    g = u["wide"]
    assert g["opts"]["timeScale"]["minBarSpacing"] <= 0.01, "fitContent deve mostrare tutto il periodo dell'aria-label"
    sizes = [m.get("size") for m in u["phone"]["markers"]]
    assert sizes and set(sizes) == {2}, "sul telefono frecce più grandi"
    assert all("size" not in m for m in g["markers"])
    assert "lastValueVisible: false, invertFilledArea" in function_body("drawPriceChart")
    assert "Math.min(r.priceRange.minValue, -1)" in function_body("drawPriceChart")


def test_equity_chart_says_why_it_is_missing(page):
    note = page("""const p = await loaded({ chartLib: false }); await p.backtested(BT());
      return { text: p.el("chart-note").textContent, hidden: p.el("chart-note").hidden };""")
    assert note == {"text": "Grafico dell'equity non disponibile: la libreria Chart.js non si è caricata (CDN non raggiungibile "
                            "o file rifiutato dal controllo d'integrità).", "hidden": False}
    ok = page("""const p = await loaded(); await p.backtested(BT()); return p.el("chart-note").hidden;""")
    assert ok is True


def test_cdn_scripts_are_deferred_and_the_page_waits_for_them():
    for tag in re.findall(r'<script\b[^>]*src="https://[^"]*"[^>]*>', HTML):
        assert re.match(r"<script defer ", tag), tag
    body = function_body("backtest")
    assert body.index("await waitLibs()") < body.index("drawChart(body)")
    assert 'addEventListener("DOMContentLoaded"' in SCRIPT


def test_trade_rows_answer_to_enter_and_space(page):
    curve = _curve(30)
    trips = [{"entry_time": curve[5]["date"], "exit_time": curve[9]["date"], "status": "closed", "bars": 4},
             {"entry_time": curve[20]["date"], "exit_time": curve[25]["date"], "status": "closed", "bars": 5}]
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT({{}}, {{ equity_curve: {json.dumps(curve)}, trades: [], round_trips: {json.dumps(trips)}, bars: BARS({json.dumps(curve)}) }}));
      const press = (key, trip) => {{ let prevented = false;
        const target = {{ closest: (sel) => sel === "tr[data-trip]" ? {{ dataset: {{ trip: String(trip) }} }} : null }};
        p.el("trades").listeners.keydown.forEach(f => f({{ key, target, preventDefault: () => {{ prevented = true; }} }}));
        return {{ range: p.lwc().range, prevented }}; }};
      const enter = press("Enter", 0), space = press(" ", 1), other = press("a", 0);
      const click = (() => {{ p.el("trades").listeners.click.forEach(f => f({{ target: {{ closest: () => ({{ dataset: {{ trip: "0" }} }}) }} }}));
        return p.lwc().range; }})();
      return {{ enter, space, other, click, times: p.lwc().candles.map(c => c.time) }};
    """)
    t = u["times"]
    assert u["enter"] == {"range": {"from": t[2], "to": t[12]}, "prevented": True}
    assert u["space"]["prevented"] is True and u["space"]["range"] == {"from": t[17], "to": t[28]}
    assert u["other"] == {"range": u["space"]["range"], "prevented": False}, "altri tasti: niente"
    assert u["click"] == {"from": t[2], "to": t[12]}


def test_chart_legend_explains_the_monte_carlo_band():
    legend = re.search(r"<small[^>]*>Blu = investito.*?</small>", HTML, re.S).group(0)
    assert "banda p5–p95 del Monte Carlo" in legend and "motore vettorizzato" in legend and "istanti d'uscita" in legend


# ------------------------------------------- Integrazione del giro 4: protezioni e archivio (I3)
RISK = {"max_drawdown_pct": 10.0, "cooldown_bars": 12, "stop_loss_pct": 5.0, "peak_equity": 10500.0, "drawdown_pct": -3.25,
        "paused": False, "pause_reason": None, "pause_bars_left": 0, "stopped_out": False, "last_note": None}


@needs_node
def test_risk_text_says_off_on_or_paused_and_why():
    out = run_js("""[riskText(null), riskText(undefined), riskText(%s),
      riskText({ ...%s, paused: true, pause_reason: "drawdown", pause_bars_left: 7, drawdown_pct: -11.2 }),
      riskText({ ...%s, paused: true, pause_reason: "loss", pause_bars_left: 1 }),
      riskText({ ...%s, stopped_out: true, drawdown_pct: null, max_drawdown_pct: null })]""" % ((json.dumps(RISK),) * 4))
    assert out[0] == out[1] == "spente"
    assert out[2] == "attive: drawdown attuale -3,25% (pausa oltre -10%), pausa 12 candele dopo una perdita, stop 5% dal prezzo d'ingresso"
    assert out[3].startswith("in pausa per drawdown (ancora 7 candele): drawdown attuale -11,20%")
    assert out[4].startswith("in pausa dopo una chiusura in perdita (ancora 1 candela)")
    assert out[5] == ("attive: pausa 12 candele dopo una perdita, stop 5% dal prezzo d'ingresso; posizione chiusa dallo stop, "
                      "nessun rientro finché il segnale non torna a 0")


def test_status_shows_protections_and_the_last_risk_note(page):
    u = page(f"""
      const out = {{}};
      for (const [name, extra] of [["off", {{ risk: null }}], ["missing", {{}}],
                                   ["on", {{ risk: {{ ...{json.dumps(RISK)}, paused: true, pause_reason: "drawdown", pause_bars_left: 3 }},
                                            last_signal: {{ action: "HOLD", close: 100, risk_note: "BUY non inviato: pausa per drawdown" }} }}],
                                   ["no_note", {{ risk: {json.dumps(RISK)}, last_signal: {{ action: "HOLD", close: 100 }} }}]]) {{
        const p = await loaded({{}}, STATUS(extra));
        out[name] = p.look().status;
      }}
      return out;
    """)
    assert "Protezionispente" in u["off"] and "Protezionispente" in u["missing"]
    assert "Protezioniin pausa per drawdown (ancora 3 candele)" in u["on"]
    assert "Nota delle protezioniBUY non inviato: pausa per drawdown" in u["on"]
    assert "Nota delle protezioni" not in u["no_note"] and "Nota delle protezioni" not in u["off"], "risk_note assente = null"


def test_account_shows_the_archive_and_why_it_is_suspended(page):
    u = page("""
      const out = {};
      const cases = {
        suspended: { account: { broker: "paper", detail: "conto non disponibile: archivio illeggibile", archive_suspended: true },
                     state_db: { enabled: true, path: "state.db", loaded: false, writes: 0, failed_writes: 2, last_error: "disco pieno",
                                 suspended: true, warning: null } },
        off: { state_db: { enabled: false, path: "state.db", reason: "STATE_DB_PATH in una cartella che non esiste" } },
        ok: { state_db: { enabled: true, path: "state.db", loaded: true, loaded_cycles: 40, writes: 12, failed_writes: 0,
                          last_write_at: "2026-11-28T10:00:00+00:00", last_error: null, suspended: false, warning: null } },
        none: {} };
      for (const [name, extra] of Object.entries(cases)) { const p = await loaded({}, STATUS(extra)); out[name] = p.look().account; }
      return out;
    """)
    assert "Avvisoconto non disponibile: archivio illeggibile" in u["suspended"]
    assert "Archiviostate.db: sospeso, 0 scritture, 2 non riuscite (ultimo errore: disco pieno)" in u["suspended"]
    assert "Archiviospento: STATE_DB_PATH in una cartella che non esiste" in u["off"]
    assert "Archiviostate.db: caricato (40 cicli), 12 scritture" in u["ok"]
    assert "Archivio" not in u["none"] and "Avviso" not in u["none"]


def test_slow_cdn_draws_without_charts_after_ten_seconds():
    body = function_body("waitLibs")
    assert "LIBS_WAIT_MS" in body and "Promise.race" in body and "clearTimeout" in body
    assert re.search(r"const LIBS_WAIT_MS = 10000;", SCRIPT)
    assert "await waitLibs()" in function_body("backtest")


def test_static_python_errors_lose_their_class_name_like_the_api(page):
    # Dopo il merge: InsufficientDataError (sottoclasse di ValueError) arriva da Pyodide con il nome del modulo;
    # l'API dice solo il messaggio (str(exc)), e così deve fare il sito senza server.
    u = page("""
      const out = [];
      for (const msg of ["Traceback\\nstrategy.quant_model.InsufficientDataError: Dati insufficienti: servono almeno 50 barre, ricevute 1.",
                         "Traceback\\nValueError: fee_bps deve essere tra 0 e 500", "PythonError: boh",
                         "Traceback\\nValueError: Stop: livello: 3"]) {
        const s = makePage({ staticSite: true }); await s.settle();
        s.ctx.__msg = msg;
        s.run(`loadPython = async () => ({ py: { toPy: (x) => x }, json: { dumps: (x) => JSON.stringify(x) },
          api: { snapshot_name: () => { throw new Error("no"); }, backtest: () => { throw new Error(__msg); } }, index: { symbols: {} } })`);
        out.push((await s.run(`staticGet("/api/backtest", new URLSearchParams({ symbol: "SPY" }))`)).body.detail);
      }
      return out;
    """)
    assert u == ["Dati insufficienti: servono almeno 50 barre, ricevute 1.", "fee_bps deve essere tra 0 e 500", "boh",
                 "Stop: livello: 3"]


# ------------------------------------------------- Dettaglio dei costi (giro 5, voce 50)
CB = ('{ method: "Scomposizione in sequenza", initial_capital: 10000, fee_bps: 7, slippage_bps: 3, gross_pnl: 310.4, '
      'fees: 140.25, slippage: 64.15, net_pnl: 106.0, gross_return_pct: 3.104, fees_pct: 1.4025, slippage_pct: 0.6415, '
      'net_return_pct: 1.06 }')


@needs_node
def test_cost_rows_say_gross_fees_slippage_and_net():
    rows = run_js(f"costRows({CB})")
    assert rows == [["Lordo, senza costi", "+310,40", "+3,10", "pos"], ["Commissioni (7 bps)", "-140,25", "-1,40", "neg"],
                    ["Slippage (3 bps)", "-64,15", "-0,64", "neg"], ["Netto", "+106,00", "+1,06", "pos"]]
    # Senza slippage la riga resta, a zero e senza colore; una risposta senza dettaglio (API più vecchia) non ne ha.
    zero = run_js(f"costRows({{ ...{CB}, slippage: 0, slippage_pct: 0 }})[2]")
    assert zero == ["Slippage (3 bps)", "0,00", "0,00", ""]
    assert run_js(f'[costRows(null), costRows({{}}), costRows({{ ...{CB}, fees: null }}), costRows({{ ...{CB}, net_pnl: "1" }})]') == [None] * 4


def test_page_shows_the_net_return_and_the_cost_detail_on_request(page):
    first, opened, kept, old_api = page(f"""
      const p = await loaded();
      const cb = {CB};
      const look = () => ({{ ...p.bt(), more: {{ text: p.el("bt-costs-more").textContent, hidden: p.el("bt-costs-more").hidden,
        expanded: p.el("bt-costs-more").getAttribute("aria-expanded") }},
        detail: {{ hidden: p.el("bt-costs-detail").hidden, html: p.el("bt-costs-detail").innerHTML }} }});
      await p.backtested(BT({{}}, {{ costs_breakdown: cb }}));
      const first = look();
      p.el("bt-costs-more").click();
      const opened = look();
      p.run("backtest()"); await p.settle();
      await p.backtested(BT({{}}, {{ costs_breakdown: cb }}));
      const kept = look();
      p.run("backtest()"); await p.settle();
      await p.backtested(BT());
      return [first, opened, kept, look()];
    """)
    # Rendimento netto in evidenza, con il lordo sotto; il dettaglio è chiuso finché non lo si chiede.
    assert tiles(first)["Rendimento %"] == ["1,06", "netto dei costi · lordo +3,10%"]
    assert first["more"] == {"text": "Mostra dettaglio costi", "hidden": False, "expanded": "false"} and first["detail"]["hidden"]
    assert opened["more"] == {"text": "Nascondi dettaglio costi", "hidden": False, "expanded": "true"}
    assert not opened["detail"]["hidden"]
    cells = [text_of(c).strip() for c in re.findall(r"<td[^>]*>.*?</td>", opened["detail"]["html"])]
    assert cells == ["Lordo, senza costi", "+310,40", "+3,10%", "Commissioni (7 bps)", "-140,25", "-1,40%",
                     "Slippage (3 bps)", "-64,15", "-0,64%", "Netto", "+106,00", "+1,06%"]
    assert "Capitale 10.000,00" in opened["detail"]["html"] and "Scomposizione in sequenza" in opened["detail"]["html"]
    assert '<tr class="net">' in opened["detail"]["html"]
    assert kept["more"]["expanded"] == "true" and not kept["detail"]["hidden"], "aperto, resta aperto al backtest dopo"
    # Risposta senza costs_breakdown: niente pulsante, niente riquadro, il rendimento non dice «netto».
    assert old_api["more"]["hidden"] and old_api["detail"]["hidden"] and tiles(old_api)["Rendimento %"] == ["1,06", ""]
    assert re.search(r'<button id="bt-costs-more"[^>]*aria-controls="bt-costs-detail"', HTML)


# ------------------------------------------- Tabella dei trade ordinabile (giro 5, voce 19)
TRIPS_JS = """[
  { entry_time: "2025-01-02", exit_time: "2025-01-09", bars: 5, net_pct: 2.5, pnl: 250, fees: 9.8, status: "closed", exit_reason: "signal" },
  { entry_time: "2025-02-03", exit_time: "2025-02-20", bars: 13, net_pct: -4.1, pnl: -410, fees: 9.1, status: "closed", exit_reason: "stop_loss" },
  { entry_time: "2025-03-03", exit_time: "2025-03-04", bars: 1, net_pct: null, pnl: null, fees: 9.5, status: "closed", exit_reason: "take_profit" },
  { entry_time: "2025-04-01", exit_time: "2025-05-30", bars: 40, net_pct: 7.0, pnl: 700, fees: 10.2, status: "open", exit_reason: null } ]"""


@needs_node
def test_sort_trips_orders_by_any_column_with_missing_values_last():
    got = run_js(f"""(() => {{ const t = {TRIPS_JS};
      return [sortTrips(t, "entry_time", "desc"), sortTrips(t, "entry_time", "asc"), sortTrips(t, "net_pct", "desc"),
              sortTrips(t, "net_pct", "asc"), sortTrips(t, "pnl", "desc"), sortTrips(t, "exit_time", "desc"),
              sortTrips(t, "exit_reason", "asc"), sortTrips(t, "status", "asc"), sortTrips(t, "bars", "asc"),
              sortTrips([], "pnl", "asc"), sortTrips([null, {{}}], "pnl", "asc"),
              sortText("entry_time", "desc"), sortText("net_pct", "asc"), sortText("exit_reason", "asc"), sortText("pnl", "desc")]; }})()""")
    assert got[:11] == [[3, 2, 1, 0], [0, 1, 2, 3], [3, 0, 1, 2], [1, 0, 3, 2], [3, 0, 1, 2],
                        # Il trade aperto non ha un'uscita, e nemmeno un motivo: in fondo, in tutte e due le direzioni.
                        [2, 1, 0, 3], [0, 1, 2, 3],   # segnale, stop loss, take profit (testi italiani), aperto
                        [3, 2, 1, 0],                 # «aperto» prima di «chiuso»; a parità il più recente
                        [2, 0, 1, 3], [], [1, 0]]
    assert got[11:] == ["Ordinati per ingresso, dal più recente.", "Ordinati per netto %, dal più basso.",
                        "Ordinati per motivo, dalla A alla Z.", "Ordinati per P&L, dal più alto."]


def test_page_trade_table_sorts_from_the_headers(page):
    first, by_pnl, flipped, by_reason, kept = page(f"""
      const p = await loaded();
      const body = BT({{}}, {{ round_trips: {TRIPS_JS} }});
      const look = () => ({{ ...p.bt(), sort: {{ text: p.el("trades-sort").textContent, hidden: p.el("trades-sort").hidden }} }});
      await p.backtested(body);
      const first = look();
      // Un clic sull'intestazione arriva al riquadro (delegato) con il pulsante come bersaglio.
      const press = (key) => p.el("trades").listeners.click.forEach(f => f({{ target: {{ closest: (sel) =>
        sel === "button[data-sort]" ? {{ dataset: {{ sort: key }} }} : null }} }}));
      press("pnl"); const by_pnl = look();
      press("pnl"); const flipped = look();
      press("exit_reason"); const by_reason = look();
      p.run("backtest()"); await p.settle();
      await p.backtested(body);
      return [first, by_pnl, flipped, by_reason, look()];
    """)
    entries = lambda v: [cells(r)[0] for r in trade_rows(v)]
    head = lambda v: re.findall(r'<th scope="col"( aria-sort="\w+")?><button type="button" class="sort" data-sort="(\w+)">(.*?)</button></th>',
                                v["trades"]["html"])
    # All'apertura come prima: dal più recente, con aria-sort sull'ingresso e le intestazioni di sempre.
    assert entries(first) == ["2025-04-01", "2025-03-03", "2025-02-03", "2025-01-02"]
    assert [h[2] for h in head(first)] == ["Ingresso", "Uscita", "Barre", "Netto %", "P&amp;L", "Commissioni", "Stato", "Motivo"]
    assert [h[0] for h in head(first)] == [' aria-sort="descending"'] + [""] * 7
    assert first["sort"] == {"text": "Ordinati per ingresso, dal più recente. Le intestazioni ordinano la tabella.", "hidden": False}
    # P&L: dal più alto, il trade senza P&L in fondo; di nuovo: dal più basso, sempre con il vuoto in fondo.
    assert entries(by_pnl) == ["2025-04-01", "2025-01-02", "2025-02-03", "2025-03-03"]
    assert dict((h[1], h[0]) for h in head(by_pnl))["pnl"] == ' aria-sort="descending"'
    assert dict((h[1], h[0]) for h in head(by_pnl))["entry_time"] == ""
    assert entries(flipped) == ["2025-02-03", "2025-01-02", "2025-04-01", "2025-03-03"]
    assert dict((h[1], h[0]) for h in head(flipped))["pnl"] == ' aria-sort="ascending"'
    assert flipped["sort"]["text"].startswith("Ordinati per P&L, dal più basso.")
    # Un testo parte dalla A: segnale, stop loss, take profit; il trade aperto (senza motivo) in fondo.
    assert [cells(r)[7] for r in trade_rows(by_reason)] == ["segnale", "stop loss", "take profit", "—"]
    # L'ordine scelto resta per il backtest dopo.
    assert entries(kept) == entries(by_reason)
    assert 'aria-sort="ascending"' in kept["trades"]["html"]


def test_trade_sort_buttons_are_real_buttons_and_keep_the_header_text():
    body = function_body("drawTrades")
    assert '<button type="button" class="sort" data-sort=' in body and "aria-sort" in body
    # La freccia la disegna il CSS: il testo dell'intestazione (che le prove del browser leggono) non cambia.
    assert re.search(r'th\[aria-sort="ascending"\] button\.sort::after \{ content:" ▲"; \}', HTML)
    assert re.search(r"table\.trades th button\.sort:focus-visible \{ outline:2px", HTML)
    assert "again.focus()" in function_body("sortTrades")
    assert re.search(r'<div class="bt-note" id="trades-sort" hidden></div>', HTML)


def test_trade_table_cut_follows_the_chosen_order(page):
    u = page("""
      const p = await loaded();
      const trips = Array.from({ length: 14 }, (_, i) => TRIP({ entry_time: "2025-01-" + String(i + 1).padStart(2, "0"), pnl: i % 2 ? i : -i }));
      await p.backtested(BT({}, { round_trips: trips }));
      p.run('sortTrades("pnl")');
      p.el("trades-more").click();
      return p.bt();
    """)
    assert u["trades-more"]["text"] == "Mostra solo le prime 10 righe"
    assert [cells(r)[4] for r in trade_rows(u)][:3] == ["+13,00", "+11,00", "+9,00"]


# ------------------------------------------- Rendimenti mensili (giro 5, voce 60)
MONTHS_JS = """[{ month: "2024-11", return_pct: 1.5, benchmark_pct: -2 }, { month: "2024-12", return_pct: -0.004, benchmark_pct: 3 },
  { month: "2025-01", return_pct: 10, benchmark_pct: 10 }, { month: "2025-03", return_pct: -10, benchmark_pct: null }]"""


@needs_node
def test_monthly_grid_puts_each_month_under_its_year():
    g = run_js(f"monthlyGrid({MONTHS_JS})")
    assert [y["year"] for y in g] == [2024, 2025]
    assert g[0]["strat"][:10] == [None] * 10 and g[0]["strat"][10:] == [{"text": "+1,50", "cls": "pos"}, {"text": "0,00", "cls": ""}]
    assert g[0]["bench"][10:] == [{"text": "-2,00", "cls": "neg"}, {"text": "+3,00", "cls": "pos"}]
    # Anno = composto dei mesi con barre: (1 + 0,10) × (1 − 0,10) − 1 = −1%. Febbraio senza barre resta vuoto.
    assert g[1]["strat"][1] is None and g[1]["total"] == {"text": "-1,00", "cls": "neg"}
    assert g[0]["total"]["text"] == "+1,50" and g[0]["benchTotal"]["text"] == "+0,94"
    # Un mese del Buy & Hold senza numero: l'anno del Buy & Hold non si può comporre.
    assert g[1]["bench"][2] == {"text": "—", "cls": ""} and g[1]["benchTotal"] == {"text": "—", "cls": ""}
    assert run_js('[monthlyGrid(undefined), monthlyGrid(null), monthlyGrid([]), monthlyGrid([{ month: "2025-13" }, { month: 3 }])]') == \
        [None, None, [], []]


def test_page_shows_the_monthly_returns_table(page):
    u, old_api, empty = page(f"""
      const p = await loaded();
      const look = () => ({{ html: p.el("monthly").innerHTML, text: p.el("monthly").textContent,
        hidden: ["monthly-title", "monthly-note", "monthly"].map(id => p.el(id).hidden) }});
      await p.backtested(BT({{}}, {{ monthly_returns: {MONTHS_JS} }}));
      const u = look();
      p.run("backtest()"); await p.settle();
      await p.backtested(BT());
      const old = look();
      p.run("backtest()"); await p.settle();
      await p.backtested(BT({{}}, {{ monthly_returns: [] }}));
      return [u, old, look()];
    """)
    assert u["hidden"] == [False, False, False]
    heads = [text_of(h).strip() for h in re.findall(r"<th[^>]*>.*?</th>", re.search(r"<thead>.*?</thead>", u["html"]).group(0))]
    assert heads == ["Anno", "Gen", "Feb", "Mar", "Apr", "Mag", "Giu", "Lug", "Ago", "Set", "Ott", "Nov", "Dic", "Anno %"]
    rows = re.findall(r"<tr[^>]*>.*?</tr>", re.search(r"<tbody>.*?</tbody>", u["html"]).group(0))
    assert len(rows) == 4 and 'class="bench"' in rows[1] and 'class="bench"' in rows[3]
    first = [text_of(c).strip() for c in re.findall(r"<t[hd][^>]*>.*?</t[hd]>", rows[0])]
    assert first == ["2024"] + ["·"] * 10 + ["+1,50", "0,00", "+1,50"]
    assert '<td class="neg year">-1,00</td>' in rows[2] and '<th scope="row">B&amp;H</th>' in rows[1]
    assert old_api["hidden"] == [True, True, True], "un'API senza monthly_returns non mostra la sezione"
    assert empty["hidden"] == [False, False, False] and empty["text"] == "Nessun mese nel periodo."
    assert re.search(r'<div id="monthly" class="scroll" tabindex="0" role="region" aria-labelledby="monthly-title" hidden>', HTML)


# ------------------------------------------- Staffetta: revisioni del merge (giro 5)
def test_page_waking_badge_only_while_render_may_be_asleep(page):
    # Revisione del merge (punto 5): «Sveglio Render…» lampeggiava a ogni aggiornamento. Ora solo finché Render non ha
    # risposto, o dopo 15 minuti senza risposte (Render Free si addormenta dopo 15 minuti senza richieste).
    u = page(VM_DOWN + f"""
      await p.respond("render.test/api/status", 200, STATUS({{ standby: {json.dumps(STANDBY)} }}));
      await p.respond("render.test/api/logs", 200, LOGS());
      const badge = () => p.el("server").textContent;
      p.advance(10); await p.tick();
      const awake = badge(), opened = p.open("render.test/api/status").length;
      await p.respond("render.test/api/status", 200, STATUS({{ standby: {json.dumps(STANDBY)} }}));
      await p.respond("render.test/api/logs", 200, LOGS());
      p.advance(16 * 60); await p.tick();
      if (p.open("vm.test/health").length) await p.fail("vm.test/health");   // passati 5 minuti: si riprova la VM
      const asleep = badge();
      await p.respond("render.test/api/status", 200, STATUS({{ standby: {json.dumps(STANDBY)} }}));
      await p.respond("render.test/api/logs", 200, LOGS());
      return {{ waking, awake, opened, asleep, after: badge() }};
    """)
    assert u["waking"].startswith("Sveglio Render"), "prima risposta di Render: il badge lo dice"
    assert u["opened"] == 1 and u["awake"] == "Server di riserva (Render): la VM non risponde", u
    assert u["asleep"].startswith("Sveglio Render"), "dopo 15 minuti senza risposte Render può dormire di nuovo"
    assert u["after"] == "Server di riserva (Render): la VM non risponde"


def test_page_run_once_is_off_on_a_waiting_reserve(page):
    # Revisione del merge (punto 6): sul server di riserva in attesa un ciclo farebbe ordini sul conto di Render mentre
    # il bot è sulla VM (l'API risponde 409). Il pulsante resta raggiungibile (aria-disabled) e la riga dice perché.
    waiting, pressed, active, vm = page(VM_DOWN + f"""
      const look = () => ({{ disabled: p.el("ctl-run-once").getAttribute("aria-disabled"),
        described: p.el("ctl-run-once").getAttribute("aria-describedby"), note: p.el("ctl-run-once-note").textContent,
        noteHidden: p.el("ctl-run-once-note").hidden, msg: p.el("msg").textContent,
        sent: p.calls.filter(c => c.url.includes("/api/bot/")).length }});
      await p.respond("render.test/api/status", 200, STATUS({{ standby: {json.dumps({**STANDBY, "active": False})} }}));
      await p.respond("render.test/api/logs", 200, LOGS());
      const waiting = look();
      p.run('control("run-once")'); await p.settle();
      const pressed = look();
      p.advance(10); await p.tick();
      await p.respond("render.test/api/status", 200, STATUS({{ standby: {json.dumps(STANDBY)} }}));
      await p.respond("render.test/api/logs", 200, LOGS());
      const active = look();
      p.run("useServer(0)"); p.advance(10); await p.tick();
      await p.respond("vm.test/api/status", 200, STATUS());
      return [waiting, pressed, active, look()];
    """)
    assert waiting["disabled"] == "true" and waiting["described"] == "ctl-run-once-note" and not waiting["noteHidden"]
    assert waiting["note"].startswith("«Esegui un ciclo» è spento su questo server di riserva")
    assert pressed["sent"] == 0 and pressed["msg"] == waiting["note"], "premuto lo stesso: nessuna richiesta, il motivo"
    # La staffetta ha preso il bot (VM giù): il ciclo si può eseguire su Render. Tornati sulla VM, niente standby.
    assert active["disabled"] is None and active["noteHidden"] and active["described"] is None
    assert vm["disabled"] is None and vm["noteHidden"]
    assert re.search(r'<div class="bt-note" id="ctl-run-once-note" hidden></div>', HTML)


def test_page_run_once_stays_off_after_another_command_on_a_waiting_reserve(page):
    u = page(VM_DOWN + f"""
      await p.respond("render.test/api/status", 200, STATUS({{ standby: {json.dumps({**STANDBY, "active": False})} }}));
      await p.respond("render.test/api/logs", 200, LOGS());
      p.run('setControlBusy("run-once", true)'); p.run('setControlBusy("run-once", false)');
      return p.el("ctl-run-once").getAttribute("aria-disabled");
    """)
    assert u == "true"


def test_page_overall_limit_aborts_without_health_check_or_server_change(page):
    # Ramo signal.aborted di apiFetch: con più server, se scade il limite complessivo di request() (non il tempo del
    # tentativo) la richiesta finisce lì, senza chiedere /health e senza passare a Render.
    u = page(TWO + """
      const p = makePage({ apis: APIS });
      await p.settle();
      await p.respond("vm.test/api/status", 200, STATUS()); await p.respond("vm.test/api/logs", 200, LOGS());
      const got = p.run('apiGet("/api/logs", new URLSearchParams({ limit: 5 }), 15000).then(r => ({ ok: r }), e => ({ kind: e.kind, msg: e.message }))');
      await p.settle();
      const overall = p.run("overallMs(15000)");
      await p.fireTimersOf(overall);
      return { r: await got, overall, health: p.sentTo("vm.test/health"), render: p.sentTo("render.test"), idx: p.run("apiIdx"),
               aborted: p.calls.filter(c => c.url.includes("vm.test/api/logs?limit=5")).map(c => c.done) };
    """)
    assert u["overall"] == 15000 + 2 * 12000 + 150000
    assert u["r"] == {"kind": "timeout", "msg": f"nessuna risposta entro {u['overall'] // 1000} secondi"}
    assert u["health"] == 0 and u["render"] == 0 and u["idx"] == 0 and u["aborted"] == [True]


# ------------------------------------------- Contratti del giro 5 nella pagina (I8, I10–I14)
@needs_node
def test_standby_text_with_the_round_five_keys():
    got = run_js("""[
      standbyText({ active: false, primary_ok: false, take_in_seconds: 95 }),
      standbyText({ active: false, primary_ok: false, take_in_seconds: 20 }),
      standbyText({ active: false, primary_ok: false, take_in_seconds: null }),
      standbyText({ active: true, primary_ok: false, manual_stop: true }),
      standbyText({ active: false, primary_ok: true, gate_skips: 3, last_gate_at: "2026-12-04T10:00:00" }),
      standbyText({ active: false, primary_ok: true, gate_skips: 0, last_gate_at: null, manual_stop: false })]""")
    assert got == [
        "riserva in attesa: la VM non risponde, il bot parte qui tra circa 2 minuti",
        "riserva in attesa: la VM non risponde, il bot parte qui tra circa 1 minuto",
        "riserva in attesa: la VM non risponde, il bot parte qui dopo pochi minuti",
        "bot su questo server di riserva: la VM non risponde; fermato a mano: la staffetta non lo riavvia finché non premi Avvia o torna la VM",
        "riserva in attesa: il bot è sulla VM; ordini non partiti perché la VM rispondeva: 3 (ultima sonda 2026-12-04 10:00)",
        "riserva in attesa: il bot è sulla VM"]


@needs_node
def test_quality_and_warmup_texts():
    got = run_js("""[
      qualityText({ ok: true, bars: 504, errors: [], warnings: [] }),
      qualityText({ ok: false, bars: 50, errors: ["1 candele con high < low (prima: 2025-01-02)"], warnings: ["2 buchi nella serie"] }),
      qualityText({ ok: true, bars: 50, errors: [], warnings: ["3 candele con volume 0"] }),
      qualityText(null), qualityText("x"),
      warmupText({ indicators: { sma_short: { nan_bars: 9, first_valid: 9, first_valid_time: "2025-01-14" },
                                 sma_long: { nan_bars: 29, first_valid: 29, first_valid_time: "2025-02-11" } }, ready_bar: 29 }),
      warmupText({ indicators: { rsi: { nan_bars: 60, first_valid: null, first_valid_time: null } }, ready_bar: null }),
      warmupText({ indicators: {}, ready_bar: 0 }), warmupText(undefined)]""")
    assert got == ["nessun problema su 504 candele",
                   "errori: 1 candele con high < low (prima: 2025-01-02) · avvisi: 2 buchi nella serie (dati sbagliati)",
                   "avvisi: 3 candele con volume 0", None, None,
                   "SMA breve: dal 2025-01-14 (9 barre vuote) · SMA lunga: dal 2025-02-11 (29 barre vuote)",
                   "RSI: mai definito; non tutti gli indicatori sono mai pronti", "nessun indicatore da calcolare", None]


@needs_node
def test_grid_and_symbol_checks_follow_the_api_limits():
    got = run_js("""[checkGrid("5, 10,20", "50,100"), checkGrid("5,x", "50"), checkGrid("5", "1"), checkGrid("5,5", "50"),
      checkGrid("60", "50"), checkGrid(Array.from({ length: 21 }, (_, i) => i + 1).join(","), Array.from({ length: 20 }, (_, i) => i + 30).join(",")),
      checkSymbols(" spy, QQQ "), checkSymbols(""), checkSymbols("SPY,,QQQ"), checkSymbols("A,B,C,D,E,F,G"), checkSymbols("SPY,spy"),
      checkSymbols("X".repeat(21))]""")
    assert got[0] == {"value": {"short_windows": "5,10,20", "long_windows": "50,100"}}
    assert got[1]["field"] == "grid-short" and "interi" in got[1]["error"]
    assert got[2]["field"] == "grid-long" and "tra 2 e 500" in got[2]["error"]
    assert "ripetizioni" in got[3]["error"] and "almeno una coppia" in got[4]["error"]
    assert "420 coppie, al massimo 400" in got[5]["error"]
    assert got[6] == {"value": "spy,QQQ"}
    assert all("error" in g for g in got[7:]), got[7:]


@needs_node
def test_heat_colors_equity_view_and_equity_csv():
    got = run_js("""[heatColor(1, 0, 1), heatColor(0, 0, 1), heatColor(0.5, 0, 1), heatColor(null, 0, 1), heatColor(3, 3, 3),
      equityView([{ timestamp: "a", price: 100, equity: 10000 }, { timestamp: "b", price: null, equity: 1 },
                  { timestamp: "c", price: 110, equity: 10500, order_reason: "risk_stop_loss" }], 9000),
      equityView([], 1), parseEquityCsv('timestamp,price,cash,equity,position,action,data_source,orders_blocked,order_reason\\n' +
        '2026-12-01T10:00:00,100.5,10000,10000,0,HOLD,yahoo,False,\\n2026-12-01T11:00:00,"101,5",0,10100,9.9,BUY,yahoo,True,"x ""b"" y"\\n'),
      sparkPoints([[1, 2], [2, 3]], 100, 20)]""")
    assert got[:5] == ["background:rgba(34,197,94,0.45)", "background:rgba(239,68,68,0.45)", "", "", ""]
    v = got[5]
    assert {k: v[k] for k in ("rows", "from", "to", "first", "last", "orders")} == \
        {"rows": 2, "from": "a", "to": "c", "first": 10000, "last": 10500, "orders": 1}
    assert v["bh"] == [10000, 11000] and abs(v["botPct"] - 5) < 1e-9 and abs(v["bhPct"] - 10) < 1e-9
    assert abs(v["capitalPct"] - (10500 / 9000 - 1) * 100) < 1e-9 and got[6] is None
    rows = got[7]
    assert rows[0] == {"timestamp": "2026-12-01T10:00:00", "price": 100.5, "cash": 10000, "equity": 10000, "position": 0,
                       "action": "HOLD", "data_source": "yahoo", "orders_blocked": False, "order_reason": None}
    assert rows[1]["price"] is None and rows[1]["orders_blocked"] is True and rows[1]["order_reason"] == 'x "b" y'
    assert got[8] == ["0,16 100,10", "0,10 100,4"]


def test_page_assumptions_show_candle_quality_and_warmup(page):
    u = page(f"""
      const p = await loaded();
      const a = {{ ...{json.dumps(ASSUMPTIONS)}, candle_quality: {{ ok: true, bars: 504, errors: [], warnings: ["2 buchi nella serie"] }} }};
      return p.backtested(BT({{}}, {{ assumptions: a, warmup: {{ indicators: {{ sma_short: {{ nan_bars: 19, first_valid: 19,
        first_valid_time: "2025-01-22" }} }}, ready_bar: 19 }} }}));
    """)
    rows = dict(re.findall(r'<span data-field="([\w_]+)">(.*?)</span>', u["bt-assumptions-body"]["html"]))
    assert rows["candle_quality"] == "avvisi: 2 buchi nella serie"
    assert rows["warmup"] == "SMA breve: dal 2025-01-22 (19 barre vuote)"
    assert list(rows)[-2:] == ["candle_quality", "warmup"]


def test_page_bot_status_shows_the_candle_quality_and_the_gate(page):
    u = page("""
      const p = await loaded({}, STATUS({ data: { quality: { ok: false, bars: 120, errors: ["1 candele con high < low"], warnings: [] } } }));
      return p.look().status;
    """)
    assert "Qualità candeleerrori: 1 candele con high < low (dati sbagliati)" in html.unescape(u)


GRID = {"metric": "sharpe", "metric_key": "sharpe_ratio", "short_windows": [5, 10, 60], "long_windows": [50, 100],
        "cells_count": 5, "evaluated_count": 5,
        "cells": [{"short_window": 5, "long_window": 50, "total_return_pct": 3.1, "cagr_pct": 1.5, "sharpe_ratio": 0.2,
                   "max_drawdown_pct": -9.0, "num_trades": 12, "value": 0.2},
                  {"short_window": 5, "long_window": 100, "total_return_pct": 8.0, "cagr_pct": 4.0, "sharpe_ratio": 0.9,
                   "max_drawdown_pct": -7.0, "num_trades": 6, "value": 0.9},
                  {"short_window": 10, "long_window": 50, "total_return_pct": -2.0, "cagr_pct": -1.0, "sharpe_ratio": -0.1,
                   "max_drawdown_pct": -12.0, "num_trades": 10, "value": -0.1},
                  {"short_window": 10, "long_window": 100, "total_return_pct": 1.0, "cagr_pct": 0.5, "sharpe_ratio": 0.1,
                   "max_drawdown_pct": -8.0, "num_trades": 4, "value": 0.1},
                  {"short_window": 60, "long_window": 100, "total_return_pct": None, "cagr_pct": None, "sharpe_ratio": None,
                   "max_drawdown_pct": None, "num_trades": None, "value": None}],
        "best": {"short_window": 5, "long_window": 100, "value": 0.9}, "start": "2025-03-03", "end": "2026-11-27", "bars": 400,
        "bars_per_year": 252, "buy_and_hold": {"total_return_pct": 13.96, "cagr_pct": 7.0, "annual_volatility_pct": 15.0,
                                               "sharpe_ratio": 0.55, "max_drawdown_pct": -20.5},
        "params": {}, "note": 'scelta in campione: verificala in "Training e test"', "symbol": "SPY", "interval": "1d",
        "period": "2y", "data_source": "mock"}
MULTI = {"symbols": ["SPY", "XXX"], "failed_count": 1, "params": {}, "interval": "1d", "period": "2y",
         "note": "media semplice delle righe riuscite: la media non è un portafoglio",
         "rows": [{"symbol": "SPY", "data_source": "mock", "error": None, "total_return_pct": 1.06, "sharpe_ratio": 0.112,
                   "max_drawdown_pct": -14.48, "num_trades": 9, "win_rate_pct": 25.0,
                   "buy_and_hold": {"total_return_pct": 13.96}, "excess_return_pct": -12.9},
                  {"symbol": "XXX", "data_source": None, "error": "Dati insufficienti <b>", "total_return_pct": None,
                   "buy_and_hold": None, "excess_return_pct": None}],
         "average": {"symbol": "media", "count": 1, "total_return_pct": 1.06, "sharpe_ratio": 0.112, "max_drawdown_pct": -14.48,
                     "num_trades": 9.0, "win_rate_pct": 25.0, "buy_and_hold": {"total_return_pct": 13.96}, "excess_return_pct": -12.9}}


def test_page_grid_study_draws_a_heat_map(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      const open = (id) => {{ p.el(id).open = true; p.el(id).listeners.toggle.forEach(f => f({{}})); }};
      p.el("grid-short").value = "5,10,60"; p.el("grid-long").value = "50,100"; p.el("grid-metric").value = "sharpe";
      open("study-grid"); await p.settle();
      const q = p.query("/api/backtest/grid");
      await p.respond("/api/backtest/grid", 200, {json.dumps(GRID)});
      const html = p.el("study-grid-body").innerHTML;
      // Valore sbagliato: nessuna richiesta, il campo segnato.
      p.el("grid-long").value = "50,50"; p.change("grid-long", "50,50"); await p.settle();
      return {{ q, html, sent: p.sentTo("/api/backtest/grid"), invalid: p.el("grid-long").getAttribute("aria-invalid"),
               error: p.el("study-grid-body").textContent }};
    """)
    assert u["q"] == {**FIRST_QUERY, "short_windows": "5,10,60", "long_windows": "50,100", "metric": "sharpe"}
    h = u["html"]
    assert '<td class="cell best" style="background:rgba(34,197,94,0.45)" title="SMA 5/100: rendimento +8,00%, Sharpe 0,900, max DD -7,00%, 6 ordini">★ 0,900</td>' in h
    assert 'style="background:rgba(239,68,68,0.45)"' in h and "-0,100" in h
    assert '<td class="cell" title="SMA 60/100: dati insufficienti per la SMA lunga">—</td>' in h, "cella senza dati: trattino, senza colore"
    assert h.count('title="breve non minore della lunga">·</td>') == 1     # 60/50
    t = text_of(h)
    assert "Migliore: ★ SMA 5/100 (0,900)" in t and "Buy &amp; Hold dello stesso periodo: 0,550" in t
    assert "in campione" in t and "Scelta in campione: verificala in &quot;Training e test&quot;." in t
    assert u["sent"] == 1 and u["invalid"] == "true" and "SMA lunghe: senza ripetizioni." in u["error"]


def test_page_multi_study_has_one_row_per_symbol_and_the_average(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      p.el("multi-symbols").value = "SPY, XXX";
      p.el("study-multi").open = true; p.el("study-multi").listeners.toggle.forEach(f => f({{}})); await p.settle();
      const q = p.query("/api/backtest/multi");
      await p.respond("/api/backtest/multi", 200, {json.dumps(MULTI)});
      return {{ q, html: p.el("study-multi-body").innerHTML }};
    """)
    assert u["q"] == {**FIRST_QUERY, "symbols": "SPY,XXX"}
    rows = re.findall(r"<tr[^>]*>.*?</tr>", re.search(r"<tbody>.*?</tbody>", u["html"]).group(0))
    assert [text_of(c).strip() for c in re.findall(r"<t[hd][^>]*>.*?</t[hd]>", rows[0])] == \
        ["SPY", "mock", "+1,06", "+13,96", "-12,90", "0,112", "-14,48", "9", "25,00"]
    assert "Errore: Dati insufficienti &lt;b&gt;" in rows[1] and "<b>" not in rows[1]
    assert 'class="chosen"' in rows[2] and "media (1)" in rows[2] and "9,00" in rows[2]
    assert "1 non riuscito." in text_of(u["html"])


def test_page_multi_marks_the_rows_on_simulated_data(page):
    body = {**MULTI, "mock_count": 1, "rows": [{**MULTI["rows"][0], "data_warning": True},
                                               {**MULTI["rows"][0], "symbol": "QQQ", "data_source": "snapshot", "data_warning": False}],
            "average": {**MULTI["average"], "mock_excluded": 1}}
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      p.el("study-multi").open = true; p.el("study-multi").listeners.toggle.forEach(f => f({{}})); await p.settle();
      await p.respond("/api/backtest/multi", 200, {json.dumps(body)});
      return p.el("study-multi-body").innerHTML;
    """)
    rows = re.findall(r"<tr[^>]*>.*?</tr>", re.search(r"<tbody>.*?</tbody>", u).group(0))
    assert '<span class="badge danger">dati simulati</span>' in rows[0] and "dati simulati" not in rows[1]
    assert "media (1; 1 simulati esclusi)" in rows[2] and "1 su dati simulati, non di mercato." in text_of(u)


def test_page_static_multi_loads_one_snapshot_per_symbol(page):
    u = page("""
      const s = makePage({ staticSite: true }); await s.settle();
      s.run(`loadPython = async () => ({ py: { toPy: (x) => x }, json: { dumps: (x) => JSON.stringify(x) },
        api: { snapshot_name: (sym) => sym + ".csv" },
        studies: { multi_symbols: (params) => params.symbols.split(",").map(x => x.trim().toUpperCase()),
                   multi: (params, texts) => ({ seen: texts, rows: Object.keys(texts).map(k => ({ symbol: k, data_source: texts[k] ? "snapshot" : "mock" })) }) },
        index: { symbols: { SPY: { file: "SPY.csv", last: "2026-12-03" } } } })`);
      const got = s.run('staticGet("/api/backtest/multi", new URLSearchParams({ symbol: "SPY", symbols: "spy,QQQ" }))');
      await s.settle();
      const call = s.calls.find(c => c.url.includes("data/SPY.csv"));
      if (call) { call.done = true; call.resolve({ ok: true, status: 200, text: async () => "csv di SPY" }); }
      await s.settle();
      return await got;
    """)
    assert u["status"] == 200, u
    assert u["body"]["seen"] == {"SPY": "csv di SPY", "QQQ": None}, "uno snapshot per simbolo; senza snapshot null (serie mock)"
    assert u["body"]["rows"] == [{"symbol": "SPY", "data_source": "snapshot", "data_as_of": "2026-12-03"},
                                 {"symbol": "QQQ", "data_source": "mock"}]


def test_page_bot_equity_loads_only_when_opened_and_refreshes_while_open(page):
    u = page("""
      const p = await loaded();
      await p.tick(); await p.respond("/api/status", 200, STATUS()); await p.respond("/api/logs", 200, LOGS());
      const closed = p.sentTo("/api/bot/equity");
      p.el("boteq-box").open = true; p.el("boteq-box").listeners.toggle.forEach(f => f({})); await p.settle();
      const q = p.query("/api/bot/equity");
      await p.respond("/api/bot/equity", 200, { symbol: "SPY", initial_capital: 10000, source: "memory", rows: [
        { timestamp: "2026-12-01T10:00:00", price: 100, equity: 10000, cash: 10000, position: 0, action: "HOLD" },
        { timestamp: "2026-12-01T11:00:00", price: 102, equity: 10100, cash: 0, position: 99, action: "BUY", order_reason: null }] });
      const html = p.el("boteq").innerHTML, note = p.el("boteq-note").textContent;
      await p.tick();
      // «/api/bot/equity?»: dal giro 11 dopo l'andamento parte anche /api/bot/equity/monthly, che contiene lo stesso testo.
      const again = p.sentTo("/api/bot/equity?");
      await p.respond("/api/bot/equity?", 500, {});
      return { closed, q, html, note, again, kept: p.el("boteq").innerHTML === html, after: p.el("boteq-note").textContent };
    """)
    assert u["closed"] == 0 and u["q"] == {"limit": "1000"} and u["again"] == 2
    t = text_of(u["html"])
    assert "Bot +1,00% (equity da 10.000,00 a 10.100,00)" in re.sub(r"\s+", " ", t).replace("Bot ", "Bot ")
    assert "Buy &amp; Hold +2,00%" in re.sub(r"\s+", " ", t) and "Dal capitale iniziale +1,00%" in re.sub(r"\s+", " ", t)
    assert '<svg viewBox="0 0 600 160"' in u["html"] and 'role="img" aria-label="2 cicli dal 2026-12-01 10:00' in u["html"]
    assert "dalla memoria del server" in u["note"]
    assert u["kept"] and u["after"].startswith("Andamento non disponibile (errore 500). Dati mostrati: quelli di prima.")


def test_page_static_bot_equity_reads_the_csv(page):
    u = page("""
      const s = makePage({ staticSite: true }); await s.settle();
      const got = s.run('staticGet("/api/bot/equity", new URLSearchParams({ limit: 1 }))');
      await s.settle();
      const call = s.calls.find(c => c.url.includes("state/equity.csv"));
      call.done = true;
      call.resolve({ ok: true, status: 200, text: async () => "timestamp,price,equity\\n2026-12-01,100,10000\\n2026-12-02,101,10050\\n" });
      return got;
    """)
    assert u["status"] == 200 and u["body"]["source"] == "equity.csv"
    assert u["body"]["rows"] == [{"timestamp": "2026-12-02", "price": 101, "equity": 10050}]


def test_page_static_multi_never_builds_a_path_from_an_unchecked_symbol(page):
    # I simboli di studies.multi_symbols passano da static_api.snapshot_name (che rifiuta «../X») prima di data/<SIM>.csv.
    u = page("""
      const s = makePage({ staticSite: true }); await s.settle();
      s.run(`loadPython = async () => ({ py: { toPy: (x) => x }, json: { dumps: (x) => JSON.stringify(x) },
        api: { snapshot_name: (sym) => { if (!/^[A-Z0-9^=.-]{1,20}$/.test(sym) || sym.includes("..")) throw new Error("Simbolo non valido"); return sym + ".csv"; } },
        studies: { multi_symbols: (params) => params.symbols.split(",").map(x => x.trim().toUpperCase()),
                   multi: (params, texts) => ({ seen: texts, rows: [] }) },
        index: { symbols: { "../X": { file: "../X.csv", last: "2026-12-03" } } } })`);
      const got = await s.run('staticGet("/api/backtest/multi", new URLSearchParams({ symbol: "SPY", symbols: "../x,QQQ" }))');
      return { got, urls: s.calls.map(c => c.url) };
    """)
    assert u["got"]["body"]["seen"] == {"../X": None, "QQQ": None}
    assert not any("data/" in url for url in u["urls"]), u["urls"]
    snap = function_body("snapshotFor")
    assert snap.index("ctx.api.snapshot_name(symbol)") < snap.index('siteFile("data/" + name)')


# ------------------------------------- Dettaglio dei costi solo a richiesta (revisione del giro 5)
def test_page_asks_for_the_cost_detail_only_when_the_button_is_pressed(page):
    u = page(f"""
      const p = await loaded();
      const cb = {CB};
      await p.backtested(BT({{}}, {{ costs_breakdown: null }}));
      const first = p.query("/api/backtest?");
      const before = {{ hidden: p.el("bt-costs-more").hidden, detail: p.el("bt-costs-detail").hidden, sent: p.sentTo("costs_breakdown=true") }};
      p.el("bt-costs-more").click(); await p.settle();
      const asked = p.query("costs_breakdown=true");
      const loading = p.el("bt-costs-detail").textContent;
      await p.respond("costs_breakdown=true", 200, BT({{}}, {{ costs_breakdown: cb }}));
      const html = p.el("bt-costs-detail").innerHTML, tile = p.el("metrics").innerHTML;
      // Aperto, il backtest dopo chiede subito il dettaglio, in una richiesta sola.
      p.run("backtest()"); await p.settle();
      const next = p.query("/api/backtest?");
      return {{ first, before, asked, loading, html, tile, next }};
    """)
    assert "costs_breakdown" not in u["first"]
    assert u["before"] == {"hidden": False, "detail": True, "sent": 0}, "il pulsante c'è anche con costs_breakdown null"
    assert u["asked"] == {**u["first"], "costs_breakdown": "true"} and u["loading"] == "Calcolo del dettaglio dei costi…"
    assert "Commissioni (7 bps)" in u["html"] and "dipendono dal percorso" in u["html"]
    assert "netto dei costi · lordo +3,10%" in u["tile"]
    assert u["next"]["costs_breakdown"] == "true"


def test_page_cost_detail_from_an_old_backtest_is_dropped(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT({{}}, {{ costs_breakdown: null }}));
      p.el("bt-costs-more").click(); await p.settle();
      p.run("backtest()"); await p.settle();          // backtest nuovo prima che arrivi il dettaglio
      await p.respond("/api/backtest?", 200, BT({{ total_return_pct: 9.99 }}, {{ costs_breakdown: {CB} }}), {{ nth: 0 }});
      return {{ tile: p.el("metrics").innerHTML, open: p.open("/api/backtest?").length }};
    """)
    assert u["open"] == 1, "resta aperto solo il backtest nuovo"
    assert "lordo" not in u["tile"] and "9,99" not in u["tile"]


@needs_node
def test_cost_rows_say_in_words_when_a_cost_helped():
    rows = run_js(f"costRows({{ ...{CB}, slippage: -12.5, slippage_pct: -0.125, net_pnl: 118.5, net_return_pct: 1.185 }})")
    assert rows[2] == ["Slippage (3 bps), a favore: ha cambiato il percorso", "+12,50", "+0,13", "pos"]


# ------------------------------------- Studi: valori fissati in coda ed errori che superano i risultati (QA giro 5)
def test_page_study_error_is_not_replaced_by_an_older_result(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      p.el("grid-short").value = "5,10,60"; p.el("grid-long").value = "50,100";
      p.el("study-grid").open = true; p.el("study-grid").listeners.toggle.forEach(f => f({{}})); await p.settle();
      p.change("grid-long", "50,50"); await p.settle();          // valore sbagliato mentre la richiesta è in corso
      const error = p.el("study-grid-body").textContent;
      await p.respond("/api/backtest/grid", 200, {json.dumps(GRID)});
      return {{ error, after: p.el("study-grid-body").textContent, busy: p.el("study-grid").getAttribute("aria-busy") }};
    """)
    assert u["error"] == "Errore: SMA lunghe: senza ripetizioni."
    assert u["after"] == u["error"], "il risultato vecchio non deve sostituire l'errore"
    assert u["busy"] == "false"


def test_page_study_options_are_fixed_when_the_study_is_queued(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      const open = (id) => {{ p.el(id).open = true; p.el(id).listeners.toggle.forEach(f => f({{}})); }};
      open("study-holdout"); await p.settle();                   // il primo studio occupa la fila
      p.el("grid-short").value = "5,10"; p.el("grid-long").value = "50,100"; p.el("grid-metric").value = "cagr";
      open("study-grid"); await p.settle();                      // in coda con questi valori
      p.el("grid-long").value = "boh"; p.el("grid-metric").value = "sharpe";   // cambiati senza evento prima della partenza
      await p.respond("/api/backtest/holdout", 200, {json.dumps(HOLDOUT)});
      return p.query("/api/backtest/grid");
    """)
    assert u["short_windows"] == "5,10" and u["long_windows"] == "50,100" and u["metric"] == "cagr"


# ------------------------------------- Griglia lenta (quota o stop): 40 celle come l'API (giro 5, lotto B)
@needs_node
def test_check_grid_applies_the_slow_limit_like_the_api():
    shorts, longs = "5,10,20,30,50,60,70", "100,200,300,400,450,500"     # 42 coppie
    got = run_js(f'[checkGrid("{shorts}", "{longs}"), checkGrid("{shorts}", "{longs}", true), checkGrid("5,10", "50,100", true)]')
    assert "value" in got[0] and got[2] == {"value": {"short_windows": "5,10", "long_windows": "50,100"}}
    assert got[1]["field"] == "grid-short"
    # Il testo dell'API, con i nomi del modulo al posto di quelli della query.
    assert got[1]["error"] == ("Griglia troppo lenta: con «Quota investita» diversa da 100 o con «Stop loss», «Take profit» "
                               "o «Trailing stop» ogni cella è un backtest a sé, quindi al massimo 40 celle (al massimo 40 celle "
                               "e 800000 celle × barre); richieste 42 celle. Riduci «SMA brevi» o «SMA lunghe», oppure togli "
                               "quota e uscite.")


def test_api_slow_grid_message_matches_the_page():
    # Lo stesso testo dell'API, senza «con N barre» (la pagina non sa quante barre arriveranno).
    from web import studies

    src = (ROOT / "web" / "studies.py").read_text(encoding="utf-8")
    assert "Griglia troppo lenta: con position_size_pct diverso da 100 o con stop_loss_pct, take_profit_pct" in src
    assert studies.GRID_SLOW_MAX_CELLS == 40 and studies.GRID_SLOW_MAX_MATRIX == 800000
    assert "${GRID_SLOW_CELLS} celle (al massimo ${GRID_SLOW_CELLS} celle e 800000 celle × barre)" in SCRIPT


def test_page_grid_with_a_stop_stops_at_forty_cells(page):
    u = page("""
      const p = await loaded();
      await p.backtested(BT());
      p.el("bt-stop").value = "5";
      p.el("bt-run").click(); await p.settle();
      await p.backtested(BT());
      p.el("grid-short").value = "5,10,20,30,50,60,70"; p.el("grid-long").value = "100,200,300,400,450,500";
      p.el("study-grid").open = true; p.el("study-grid").listeners.toggle.forEach(f => f({})); await p.settle();
      return { sent: p.sentTo("/api/backtest/grid"), text: p.el("study-grid-body").textContent };
    """)
    assert u["sent"] == 0 and u["text"].startswith("Errore: Griglia troppo lenta") and "richieste 42 celle" in u["text"]


def test_page_bot_equity_says_reserve_account_and_warns_on_simulated_rows(page):
    u = page(VM_DOWN + f"""
      await p.respond("render.test/api/status", 200, STATUS({{ standby: {json.dumps(STANDBY)} }}));
      await p.respond("render.test/api/logs", 200, LOGS());
      p.el("boteq-box").open = true; p.el("boteq-box").listeners.toggle.forEach(f => f({{}})); await p.settle();
      await p.respond("render.test/api/bot/equity", 200, {{ symbol: "SPY", initial_capital: 10000, source: "state_db+memory", rows: [
        {{ timestamp: "2026-12-01T10:00:00", price: 100, equity: 10000, data_source: "mock" }},
        {{ timestamp: "2026-12-01T11:00:00", price: 101, equity: 10010, data_source: "yahoo" }}] }});
      return {{ note: p.el("boteq-note").textContent, html: p.el("boteq").innerHTML }};
    """)
    assert "conto di riserva (Render), separato da quello della VM" in u["note"]
    assert "dall'archivio e dalla memoria del server" in u["note"] and "su dati veri" not in u["note"]
    assert '<span class="badge danger">dati simulati</span>' in u["html"] and "1 cicli su dati simulati" in text_of(u["html"])


def test_page_bot_equity_on_real_data_says_so(page):
    u = page("""
      const p = await loaded();
      p.el("boteq-box").open = true; p.el("boteq-box").listeners.toggle.forEach(f => f({})); await p.settle();
      await p.respond("/api/bot/equity", 200, { symbol: "SPY", initial_capital: 10000, source: "state_db", rows: [
        { timestamp: "2026-12-01T10:00:00", price: 100, equity: 10000, data_source: "yahoo" }] });
      return { note: p.el("boteq-note").textContent, html: p.el("boteq").innerHTML };
    """)
    assert "su dati veri, dall'archivio" in u["note"] and "riserva" not in u["note"] and "dati simulati" not in u["html"]


def test_monthly_table_keeps_the_year_column_on_phones():
    assert re.search(r"@media \(max-width:600px\) \{ table\.monthly th:first-child, table\.monthly td:first-child "
                     r"\{ position:sticky; left:0;[^}]*background:var\(--card\)", HTML)


def test_page_grid_dates_say_utc_with_intraday_candles(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      p.el("study-grid").open = true; p.el("study-grid").listeners.toggle.forEach(f => f({{}})); await p.settle();
      await p.respond("/api/backtest/grid", 200, {{ ...{json.dumps(GRID)}, start: "2026-11-27T13:35:00", end: "2026-11-28T15:00:00" }});
      return p.el("study-grid-body").textContent;
    """)
    assert "dal 2026-11-27 13:35 al 2026-11-28 15:00 (ora UTC)" in u


def test_page_cost_detail_on_different_data_is_refused(page):
    # Il dettaglio è un secondo backtest: se nel frattempo i dati sono cambiati (impronta diversa) non vale per i numeri mostrati.
    u = page(f"""
      const p = await loaded();
      const a = {json.dumps(ASSUMPTIONS)};
      await p.backtested(BT({{}}, {{ costs_breakdown: null, assumptions: a }}));
      p.el("bt-costs-more").click(); await p.settle();
      await p.respond("costs_breakdown=true", 200, BT({{}}, {{ costs_breakdown: {CB}, assumptions: {{ ...a, dataset_sha256: "0".repeat(64) }} }}));
      const changed = {{ text: p.el("bt-costs-detail").textContent, tile: p.el("metrics").innerHTML }};
      p.el("bt-costs-more").click(); p.el("bt-costs-more").click(); await p.settle();      // chiuso e riaperto: si riprova
      await p.respond("costs_breakdown=true", 200, BT({{}}, {{ costs_breakdown: {CB}, assumptions: a }}));
      return {{ changed, same: p.el("bt-costs-detail").innerHTML }};
    """)
    assert u["changed"]["text"] == "Dettaglio dei costi non disponibile: dati cambiati: rifai il backtest."
    assert "lordo" not in u["changed"]["tile"]
    assert "Commissioni (7 bps)" in u["same"]


# ------------------------------------- Rifiniture dopo l'integrazione (QA del giro 5)
def test_page_study_validation_error_has_no_retry_and_uses_the_form_names(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      const open = (id) => {{ p.el(id).open = true; p.el(id).listeners.toggle.forEach(f => f({{}})); }};
      open("study-grid"); await p.settle();
      await p.respond("/api/backtest/grid", 422, {{ detail: "Griglia troppo lenta: con position_size_pct diverso da 100 o con stop_loss_pct, take_profit_pct o trailing_pct ogni cella è un backtest a sé; riduci short_windows o long_windows" }});
      const grid = {{ text: p.el("study-grid-body").textContent, button: !!p.el("study-grid-body").querySelector("button"),
                     invalid: p.el("grid-short").getAttribute("aria-invalid") }};
      open("study-multi"); await p.settle();
      await p.respond("/api/backtest/multi", 500, {{ detail: "symbols: guasto" }});
      const multi = {{ text: p.el("study-multi-body").textContent, button: !!p.el("study-multi-body").querySelector("button") }};
      return {{ grid, multi }};
    """)
    g = u["grid"]
    assert not g["button"], "un 422 non si riprova uguale: si corregge il campo"
    assert g["text"].startswith("Errore: Griglia troppo lenta: con «Quota investita» diversa da 100 o con «Stop loss», «Take profit» o «Trailing stop»")
    assert "«SMA brevi» o «SMA lunghe»" in g["text"] and "position_size_pct" not in g["text"]
    assert "Correggi" in g["text"] and g["invalid"] == "true"
    assert u["multi"]["button"] and u["multi"]["text"].startswith("Errore: «Simboli»: guasto"), "un 500 si può riprovare"


@needs_node
def test_user_names_replace_the_api_parameter_names():
    got = run_js('[userNames("short_windows: ogni valore"), userNames("symbols non deve avere ripetizioni"), '
                 'userNames("position_size_pct deve essere"), userNames("long_windows e trailing_pct"), userNames("nulla da cambiare")]')
    assert got == ["«SMA brevi»: ogni valore", "«Simboli» non deve avere ripetizioni", "«Quota investita» deve essere",
                   "«SMA lunghe» e «Trailing stop»", "nulla da cambiare"]
    slow = run_js('checkGrid("5,10,20,30,50,60,70", "100,200,300,400,450,500", true).error')
    assert slow.startswith("Griglia troppo lenta: con «Quota investita» diversa da 100 o con «Stop loss», «Take profit» o «Trailing stop»")
    assert "Riduci «SMA brevi» o «SMA lunghe», oppure togli quota e uscite." in slow


def test_page_cost_detail_says_the_path_sentence_once(page):
    u = page(f"""
      const p = await loaded();
      const method = "Scomposizione in sequenza. Con stop o ordini rifiutati le parti dipendono dal percorso (i costi possono cambiare uscite e ordini) e una voce può risultare negativa, cioè a favore.";
      await p.backtested(BT({{}}, {{ costs_breakdown: {{ ...{CB}, method }} }}));
      p.el("bt-costs-more").click(); await p.settle();
      return p.el("bt-costs-detail").innerHTML;
    """)
    assert u.count("dipendono dal percorso") == 1


@needs_node
def test_warmup_text_uses_the_names_of_the_form():
    got = run_js("""[warmupText({ indicators: { sma_short: { nan_bars: 9, first_valid: 9, first_valid_time: "2025-01-14" },
                                               sma_long: { nan_bars: 29, first_valid: 29, first_valid_time: "2025-02-11" } }, ready_bar: 29 }),
      warmupText({ indicators: { rsi: { nan_bars: 60, first_valid: null, first_valid_time: null } }, ready_bar: null })]""")
    assert got == ["SMA breve: dal 2025-01-14 (9 barre vuote) · SMA lunga: dal 2025-02-11 (29 barre vuote)",
                   "RSI: mai definito; non tutti gli indicatori sono mai pronti"]


@needs_node
def test_positions_text():
    assert run_js("""[positionsText({ "BTC-USD": 97.866812 }), positionsText({ SPY: 10, QQQ: 0 }), positionsText({}),
                      positionsText(null), positionsText([1])]""") == ["BTC-USD: 97,8668", "SPY: 10", "nessuna", None, None]


def test_page_account_shows_positions_as_text(page):
    u = page("""
      const p = await loaded({}, STATUS({ account: { broker: "paper", cash: 1, equity: 2, positions: { "BTC-USD": 97.866812 }, orders: [] } }));
      return p.look().account;
    """)
    assert "PosizioniBTC-USD: 97,8668" in u and "{" not in u


def test_page_static_bot_equity_empty_says_github_actions(page):
    u = page("""
      const s = makePage({ staticSite: true }); await s.settle();
      s.run('drawBotEquity({ symbol: null, initial_capital: null, source: "equity.csv", rows: [] })');
      return s.el("boteq").textContent;
    """)
    assert u == "Nessun ciclo in state/equity.csv: l'andamento compare dopo il primo ciclo del bot su GitHub Actions."


@needs_node
def test_spark_points_center_a_flat_scale():
    assert run_js("sparkPoints([[5, 5], [5, 5]], 100, 20)") == ["0,10 100,10", "0,10 100,10"]
    assert run_js("sparkPoints([[1, 2], [2, 3]], 100, 20)") == ["0,16 100,10", "0,10 100,4"]


def test_page_bot_equity_flat_lines_stay_distinguishable(page):
    u = page("""
      const p = await loaded();
      p.el("boteq-box").open = true; p.el("boteq-box").listeners.toggle.forEach(f => f({})); await p.settle();
      await p.respond("/api/bot/equity", 200, { symbol: "SPY", initial_capital: 10000, source: "memory", rows: [
        { timestamp: "2026-12-01T10:00:00", price: 100, equity: 10000, data_source: "yahoo" },
        { timestamp: "2026-12-01T11:00:00", price: 100, equity: 10000, data_source: "yahoo" }] });
      return p.el("boteq").innerHTML;
    """)
    lines = re.findall(r"<polyline ([^>]*)/>", u)
    assert len(lines) == 2 and all('points="0,80 600,80"' in l for l in lines), "scala piatta: le linee al centro"
    assert 'stroke="#60a5fa" stroke-width="3"' in lines[0] and 'stroke-dasharray' in lines[1], "il Buy & Hold tratteggiato sopra"
    assert "le due linee coincidono" in text_of(u)


def test_page_wide_study_tables_say_they_scroll(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      const open = (id) => {{ p.el(id).open = true; p.el(id).listeners.toggle.forEach(f => f({{}})); }};
      open("study-grid"); await p.settle();
      await p.respond("/api/backtest/grid", 200, {json.dumps(GRID)});
      open("study-multi"); await p.settle();
      await p.respond("/api/backtest/multi", 200, {json.dumps(MULTI)});
      return [p.el("study-grid-body").innerHTML, p.el("study-multi-body").innerHTML];
    """)
    for h in u:
        assert '<p class="scroll-hint" aria-hidden="true">Scorri la tabella di lato →</p>' in h
    assert re.search(r"\.scroll-hint \{ display:none;[^}]*\}\s*@media \(max-width:600px\) \{ \.scroll-hint \{ display:block; \} \}", HTML)


# ------------------------------------------- Storico dei backtest nel browser (giro 6, voce 21)
# localStorage del browser con ripiego in memoria: i dati letti non sono fidati (l'origine lorenzomp7.github.io è condivisa).
SHA_A, SHA_B = "a" * 64, "b" * 64
HPARAMS = {"short_window": 20, "long_window": 50, "initial_capital": 10000.0, "fee_bps": 5.0, "risk_free_rate": 0.0,
           "execution": "next_open", "slippage_bps": 0.0, "position_size_pct": 100.0, "stop_loss_pct": None,
           "take_profit_pct": None, "trailing_pct": None}
HASSUME = {"data_source": "mock", "data_warning": True, "period_start": "2025-03-03", "period_end": "2026-11-27",
           "data_start": "2024-12-24", "warmup_bars": 49, "bars": 455, "sizing": {"position_size_pct": 100.0, "trade_quantity_modeled": False},
           "annualization": {"bars_per_year": 252, "method": "market"}, "initial_capital": 10000.0, "engine": "vectorized",
           "dataset_sha256": SHA_A, "dataset_rows": 504}
HBENCH = {"total_return_pct": 13.96, "cagr_pct": 7.51, "annual_volatility_pct": 20.23, "sharpe_ratio": 0.459, "max_drawdown_pct": -22.25}
HCURVE = [{"date": "2025-03-03", "equity": 10000.0, "benchmark": 10000.0, "in_market": 0},
          {"date": "2025-03-04", "equity": 9882.91, "benchmark": 9999.46, "in_market": 1},
          {"date": "2025-03-05", "equity": 10106.37, "benchmark": 11396.0, "in_market": 0}]
HBODY = {"symbol": "SPY", "interval": "1d", "period": "2y", "data_source": "mock",
         "metrics": {"initial_capital": 10000.0, "final_equity": 10106.37, "total_return_pct": 1.06, "cagr_pct": 0.59,
                     "annual_volatility_pct": 13.87, "sharpe_ratio": 0.112, "sortino_ratio": 0.161, "max_drawdown_pct": -14.48,
                     "exposure_pct": 49.01, "win_rate_pct": 25.0, "round_trips": 4, "num_trades": 9, "buy_and_hold_return_pct": 13.96,
                     "start": "2025-03-03", "end": "2026-11-27", "bars": 455, "bars_per_year": 252, "params": HPARAMS},
         "assumptions": HASSUME, "benchmark_metrics": HBENCH, "equity_curve": HCURVE}


def hb(short=20, long=50, sha=SHA_A, curve=None, total=1.06, warn=True, **extra):
    """Risposta di /api/backtest (in JavaScript) con ipotesi, Buy & Hold e curva, per lo storico."""
    params = {**HPARAMS, "short_window": short, "long_window": long}
    assume = {**HASSUME, "dataset_sha256": sha, "data_warning": warn}
    return (f"BT({{ params: {json.dumps(params)}, total_return_pct: {json.dumps(total)}, final_equity: 10106.37 }}, "
            f"{{ assumptions: {json.dumps(assume)}, benchmark_metrics: {json.dumps(HBENCH)}, "
            f"equity_curve: {json.dumps(curve or HCURVE)}, ...{json.dumps(extra)} }})")


def hist_entry(i, **changes):
    """Voce dello storico già salvata (forma v1), con id e ora diversi per `i`."""
    e = {"v": 1, "id": f"k{i}-x", "saved_at": f"2026-12-0{1 + i % 8}T10:{i:02d}:00.000Z", "symbol": "SPY", "interval": "1d", "period": "2y",
         "data_source": "mock", "engine": "vectorized",
         "params": {**{k: v for k, v in HPARAMS.items() if k != "risk_free_rate"}, "short_window": 5 + i},
         "assumptions": {"period_start": "2025-03-03", "period_end": "2026-11-27", "bars": 455, "warmup_bars": 49, "data_warning": True,
                         "bars_per_year": 252, "annualization_method": "market", "dataset_sha256": SHA_A, "dataset_rows": 504},
         "metrics": {k: 1.0 for k in ("total_return_pct", "cagr_pct", "sharpe_ratio", "sortino_ratio", "max_drawdown_pct",
                                      "annual_volatility_pct", "win_rate_pct", "round_trips", "num_trades", "exposure_pct", "final_equity")},
         "benchmark": {"total_return_pct": 13.96, "cagr_pct": 7.51, "sharpe_ratio": 0.459, "max_drawdown_pct": -22.25},
         "curve": [["2025-03-03", 0, 0], ["2025-03-04", -1.17, -0.01]]}
    for k, v in changes.items():
        if isinstance(v, dict) and isinstance(e.get(k), dict):
            e[k] = {**e[k], **v}
        else:
            e[k] = v
    return e


HKEY = "qts_backtest_history_v1"
OPEN_HISTORY = 'p.el("history-box").open = true; (p.el("history-box").listeners.toggle || []).forEach(f => f({})); await p.settle();'
# Spunta (o toglie) una prova: il cambio arriva al riquadro della tabella (delegato) con la casella come bersaglio.
PICK = """const pick = (id, on = true) => p.el("history-table").listeners.change.forEach(f => f({ target: { closest: (sel) =>
  sel === "input[data-hid]" ? { dataset: { hid: id }, checked: on } : null } }));"""
SAVED = "const saved = () => { const v = p.localMap.get(\"qts_backtest_history_v1\"); return v === undefined ? null : JSON.parse(v); };"


@needs_node
def test_reduce_curve_keeps_the_ends_and_at_most_120_points():
    u = run_js("""(() => { const pts = (n) => Array.from({ length: n }, (_, i) => ["d" + i, i, -i]);
      const long = reduceCurve(pts(500)), edge = reduceCurve(pts(121)), short = reduceCurve(pts(50));
      const idx = (l) => l.map(p => p[1]);
      return { long: long.length, first: long[0], last: long.at(-1), up: idx(long).every((v, i, a) => !i || v > a[i - 1]),
               edge: edge.length, edgeLast: edge.at(-1)[1], short: short.length, same: JSON.stringify(short) === JSON.stringify(pts(50)),
               tiny: reduceCurve(pts(3), 2).map(p => p[1]), none: reduceCurve([]) }; })()""")
    assert u["long"] == 120 and u["first"] == ["d0", 0, 0] and u["last"] == ["d499", 499, -499] and u["up"]
    assert u["edge"] == 120 and u["edgeLast"] == 120
    assert u["short"] == 50 and u["same"]
    assert u["tiny"] == [0, 2] and u["none"] == []


@needs_node
def test_history_entry_takes_parameters_assumptions_metrics_and_a_percent_curve():
    e = run_js(f"historyEntry({json.dumps(HBODY)}, Date.parse('2026-12-08T10:00:00Z'), 'abc-1')")
    assert e["v"] == 1 and e["id"] == "abc-1" and e["saved_at"] == "2026-12-08T10:00:00.000Z"
    assert (e["symbol"], e["interval"], e["period"], e["data_source"], e["engine"]) == ("SPY", "1d", "2y", "mock", "vectorized")
    assert e["params"] == {"short_window": 20, "long_window": 50, "initial_capital": 10000, "fee_bps": 5, "slippage_bps": 0,
                           "execution": "next_open", "position_size_pct": 100, "stop_loss_pct": None, "take_profit_pct": None,
                           "trailing_pct": None}, "dai metrics.params, senza risk_free_rate; quantità fissa solo se modellata"
    assert e["assumptions"] == {"period_start": "2025-03-03", "period_end": "2026-11-27", "bars": 455, "warmup_bars": 49,
                                "data_warning": True, "bars_per_year": 252, "annualization_method": "market",
                                "dataset_sha256": SHA_A, "dataset_rows": 504}
    assert e["metrics"]["total_return_pct"] == 1.06 and e["metrics"]["round_trips"] == 4 and e["metrics"]["final_equity"] == 10106.37
    assert e["benchmark"] == {"total_return_pct": 13.96, "cagr_pct": 7.51, "sharpe_ratio": 0.459, "max_drawdown_pct": -22.25}
    assert e["curve"] == [["2025-03-03", 0, 0], ["2025-03-04", -1.17, -0.01], ["2025-03-05", 1.06, 13.96]], "% dal capitale, 2 decimali"
    # Motore a eventi con quantità fissa: la quantità c'è; simbolo tagliato a 20 caratteri; curva lunga ridotta.
    events = {**HBODY, "symbol": "X" * 30, "assumptions": {**HASSUME, "engine": "events",
              "sizing": {"position_size_pct": None, "trade_quantity": 2.0, "trade_quantity_modeled": True}},
              "equity_curve": [{"date": f"2025-01-{i:03d}", "equity": 10000 + i, "benchmark": 10000} for i in range(300)]}
    e2 = run_js(f"historyEntry({json.dumps(events)}, 0, 'b')")
    assert e2["params"]["trade_quantity"] == 2 and e2["engine"] == "events" and e2["symbol"] == "X" * 20
    assert len(e2["curve"]) == 120 and e2["curve"][0][0] == "2025-01-000" and e2["curve"][-1] == ["2025-01-299", 2.99, 0]
    # Senza capitale la curva non si può esprimere in %; una risposta senza metriche non si salva.
    no_capital = {**HBODY, "metrics": {**HBODY["metrics"], "initial_capital": None, "params": {}}, "assumptions": {**HASSUME, "initial_capital": None}}
    assert run_js(f"historyEntry({json.dumps(no_capital)}, 0, 'c').curve[1]") == ["2025-03-04", None, None]
    assert run_js("[historyEntry(null), historyEntry({}), historyEntry({ metrics: null })]") == [None, None, None]


@needs_node
def test_history_add_keeps_twenty_newest_replaces_a_repeated_test_and_stays_under_the_size_limit():
    u = run_js(f"""(() => {{
      const body = {json.dumps(HBODY)};
      const make = (s, sha = "{SHA_A}", t = 0) => historyEntry({{ ...body, metrics: {{ ...body.metrics, params: {{ ...body.metrics.params, short_window: s }} }},
        assumptions: {{ ...body.assumptions, dataset_sha256: sha }} }}, t, "id" + s + "-" + t);
      let list = [];
      for (let s = 1; s <= 25; s++) list = historyAdd(list, make(s));
      const twenty = list.map(e => e.params.short_window);
      const again = historyAdd(list, make(10, "{SHA_A}", 99));
      const other = historyAdd(list, make(10, "{SHA_B}", 99));
      // Limite in byte: con 2000 byte restano solo le voci che ci stanno, le più nuove.
      const small = historyAdd(list, make(30), {{ bytes: 2000 }});
      // Venti voci della taglia massima (120 punti con date lunghe) stanno nei 256 KB.
      const big = (s) => historyEntry({{ ...body, symbol: "S".repeat(20), equity_curve: Array.from({{ length: 400 }}, (_, i) =>
        ({{ date: "2026-11-27T13:35:00.000000+00:00".slice(0, 26) + i, equity: 12345.678 + i, benchmark: 9876.543 - i }})),
        metrics: {{ ...body.metrics, params: {{ ...body.metrics.params, short_window: s }} }} }}, 0, "big" + s);
      let full = []; for (let s = 1; s <= 20; s++) full = historyAdd(full, big(s));
      return {{ twenty, again: [again.length, again[0].id, again.filter(e => e.params.short_window === 10).length],
               other: [other.length, other[0].assumptions.dataset_sha256], small: [small.length, JSON.stringify(small).length <= 2000, small[0].params.short_window],
               keys: [historyKey(make(3)) === historyKey(make(3, "{SHA_A}", 5)), historyKey(make(3)) === historyKey(make(4))],
               full: [full.length, JSON.stringify(full).length <= 256 * 1024, full[0].curve.length] }}; }})()""")
    assert u["twenty"] == list(range(25, 5, -1)), "le 20 più nuove, dalla più recente"
    assert u["again"] == [20, "id10-99", 1], "stessa prova: sostituita e portata in cima"
    assert u["other"] == [20, SHA_B], "dati diversi: è un'altra prova (si toglie la più vecchia)"
    assert u["small"][0] >= 1 and u["small"][1] and u["small"][2] == 30
    assert u["keys"] == [True, False]
    assert u["full"] == [20, True, 120]


@needs_node
def test_history_sanitize_rebuilds_every_entry_from_untrusted_data():
    good = hist_entry(1)
    raw = [good,
           hist_entry(2, v=2), hist_entry(3, id="<img src=x>"), hist_entry(4, saved_at="ieri"), "testo", None, [1, 2],
           hist_entry(5, symbol="<script>alert(1)</script>-------", extra="via",
                      params={"short_window": "20", "fee_bps": "1e999", "execution": "<b>x</b>", "trade_quantity": -3},
                      metrics={"total_return_pct": {"valueOf": 1}, "sharpe_ratio": True},
                      assumptions={"dataset_sha256": "ZZ", "data_warning": "sì", "period_start": "<i>" * 20},
                      curve=[["2025-01-01", 1, 2], "x", [3, 4, 5], ["2025-01-02", "7", None]] + [[f"d{i}", i, i] for i in range(200)]),
           hist_entry(1)]   # stesso id: una volta sola
    code = f"""(() => {{ const raw = JSON.parse({json.dumps(json.dumps(raw))}.replace('"fee_bps":"1e999"', '"fee_bps":1e999'));
      const out = historySanitize(raw);
      return {{ n: out.entries.length, ids: out.entries.map(e => e.id), dropped: out.dropped, five: out.entries[1],
               keys: Object.keys(out.entries[1]).sort(), notArray: [historySanitize({{}}), historySanitize("x"), historySanitize(null)],
               many: historySanitize(Array.from({{ length: 30 }}, (_, i) => ({{ ...raw[0], id: "m" + i }}))).entries.length }}; }})()"""
    u = run_js(code)
    assert u["ids"] == ["k1-x", "k5-x"] and u["dropped"] == 7
    five = u["five"]
    assert u["keys"] == sorted(["v", "id", "saved_at", "symbol", "interval", "period", "data_source", "engine", "params",
                                "assumptions", "metrics", "benchmark", "curve"]), "nessuna chiave in più"
    assert five["symbol"] == "<script>alert(1)</sc" and len(five["symbol"]) == 20, "testo tagliato, non interpretato (lo fa esc())"
    assert five["params"]["short_window"] is None and five["params"]["fee_bps"] is None, "solo numeri finiti"
    assert five["params"]["execution"] == "<b>x</b>" and "trade_quantity" not in five["params"]
    assert five["metrics"]["total_return_pct"] is None and five["metrics"]["sharpe_ratio"] is None
    assert five["assumptions"]["dataset_sha256"] is None and five["assumptions"]["data_warning"] is None
    assert len(five["assumptions"]["period_start"]) == 32
    assert five["curve"][0] == ["2025-01-01", 1, 2] and len(five["curve"]) == 120
    assert all(len(q) == 3 and isinstance(q[0], str) and all(x is None or isinstance(x, (int, float)) for x in q[1:]) for q in five["curve"])
    short = {**good, "curve": [["a", 1, 2], "x", [3, 4, 5], ["b", "7", None], ["c" * 40, 1e308, -1]]}
    assert run_js(f"historySanitize([{json.dumps(short)}]).entries[0].curve") == [["a", 1, 2], ["b", None, None], ["c" * 32, 1e308, -1]]
    assert u["notArray"] == [None, None, None], "non è un elenco: illeggibile"
    assert u["many"] == 20


@needs_node
def test_history_compare_rows_warnings_and_chart_data():
    a = hist_entry(1, curve=[["2025-03-03", 0, 0], ["2025-03-05", 2.5, 1]])
    b = hist_entry(2, curve=[["2025-03-04", -1, 0.5], ["2025-03-05", -2, 1]], metrics={"total_return_pct": -2, "sharpe_ratio": 0.1234})
    c = hist_entry(3, assumptions={"dataset_sha256": SHA_B, "data_warning": False}, symbol="QQQ")
    u = run_js(f"[historyCompare({json.dumps([a, b])}), historyCompare({json.dumps([a, b, c])})]")
    same, mixed = u
    rows = {r["label"]: r["cells"] for g in same["groups"] for r in g["rows"]}
    assert [g["title"] for g in same["groups"]] == ["Metriche", "Buy & Hold", "Parametri", "Ipotesi"]
    assert [h["title"] for h in same["heads"]] == ["Prova 1", "Prova 2"]
    assert [x["text"] for x in rows["Rendimento %"]] == ["+1,00", "-2,00"] and [x["cls"] for x in rows["Rendimento %"]] == ["pos", "neg"]
    assert [x["text"] for x in rows["Scarto dal Buy & Hold (punti)"]] == ["-12,96", "-15,96"]
    assert [x["text"] for x in rows["Sharpe"]] == ["1,000", "0,123"]
    assert [x["text"] for x in rows["SMA breve / lunga"]] == ["6 / 50", "7 / 50"]
    assert [x["text"] for x in rows["Impronta dei dati"]] == ["aaaaaaaa", "aaaaaaaa"] and rows["Impronta dei dati"][0]["title"] == SHA_A
    assert [w["badge"] for w in same["warnings"]] == ["dati simulati"]
    assert [w["badge"] for w in mixed["warnings"]] == ["dati diversi", "dati simulati"]
    assert "confronto tra prove non omogenee" in mixed["warnings"][0]["text"]
    assert "Prova 1 e 2" in mixed["warnings"][1]["text"]
    ch = same["chart"]
    assert ch["labels"] == ["2025-03-03", "2025-03-04", "2025-03-05"], "unione ordinata delle date"
    lines = ch["lines"]
    assert [l["data"] for l in lines] == [[0, None, 2.5], [None, -1, -2], [0, 0.5, 1]]
    assert [l["bench"] for l in lines] == [False, False, True], "un Buy & Hold per impronta"
    assert len({json.dumps(l["dash"]) for l in lines[:2]}) == 2 and len({l["color"] for l in lines[:2]}) == 2
    assert lines[2]["color"] == "#9ca3af" and lines[2]["dash"]
    assert "Prova 1" in ch["aria"] and "+2,50%" in ch["aria"] and "-2,00%" in ch["aria"] and "Buy & Hold" in ch["aria"]
    assert sum(l["bench"] for l in mixed["chart"]["lines"]) == 2


def test_history_box_and_its_places_are_in_the_page():
    box = re.search(r'<details id="history-box" class="fold"[^>]*>(.*?)</details>', HTML, re.S)
    assert box, "riquadro dello storico mancante"
    assert HTML.index('id="costs-box"') < HTML.index('id="history-box"') < HTML.index('id="studies-note"')
    h = box.group(1)
    assert "Storico dei backtest (in questo browser)" in h
    assert re.search(r'<div id="history-table" class="scroll" tabindex="0" role="region" aria-label="[^"]+"', h)
    assert re.search(r'<div id="history-cmp" class="scroll" tabindex="0" role="region" aria-label="[^"]+"', h)
    assert re.search(r'<canvas id="history-chart" role="img" aria-label="[^"]+"', h)
    assert re.search(r'<div[^>]*id="history-status"[^>]*role="status"[^>]*tabindex="-1"', h)
    assert 'id="history-limit"' in h and "al massimo 4" in h
    assert re.search(r'<button id="history-remove" type="button"[^>]*>Togli le selezionate</button>', h)
    assert re.search(r'<button id="history-clear" type="button"[^>]*>Cancella tutto lo storico</button>', h)
    # Caselle con un'area da toccare e pulsanti a tutta larghezza sul telefono.
    assert re.search(r"table\.hist input\[type=checkbox\] \{ width:20px; height:20px;", HTML), "non la larghezza piena degli input"
    assert re.search(r"@media \(max-width:480px\) \{ #history-actions button \{[^}]*flex:1 1 100%", HTML)
    assert 'HISTORY_KEY = "qts_backtest_history_v1"' in SCRIPT


def test_history_storage_and_json_are_always_inside_try():
    bt_body = function_body("backtest")
    assert re.search(r"drawChart\(body\);.*?\}\s*catch.*?try \{ rememberBacktest\(body\); \} catch \(e\) \{\}", bt_body, re.S), \
        "lo storico dopo il grafico, in un try suo"
    assert bt_body.index("rememberBacktest(body)") < bt_body.index("costs(q, seq)")
    def body_or_empty(name):   # function_body() non legge le firme con parentesi nei valori predefiniti (historyEntry)
        try:
            return function_body(name)
        except AssertionError:
            return ""
    callers = [n for n in re.findall(r"function (\w*[Hh]istory\w*)\(", SCRIPT) if n != "historyStorage" and "historyStorage()" in body_or_empty(n)]
    assert sorted(callers) == ["clearHistory", "loadHistory", "saveHistory"], callers
    assert SCRIPT.count("historyStorage()") - SCRIPT.count("function historyStorage()") == sum(function_body(n).count("historyStorage()") for n in callers), "chiamata fuori da queste tre"
    for name in callers:
        body = function_body(name)
        for m in re.finditer(r"localStorage|JSON\.parse|historyStorage\(\)", body):
            assert "try {" in body[:m.start()], f"{name}: {m.group(0)} fuori da un try"
    # Fuori dalle funzioni dello storico localStorage si usa solo per togliere la vecchia chiave API, dentro un try.
    outside = SCRIPT.replace(function_body("historyStorage"), "")
    code = [l.strip() for l in outside.splitlines() if "localStorage" in l and not l.strip().startswith("//")]
    assert len(code) == 1 and code[0].startswith('try { localStorage.removeItem("qts_api_key");'), code


def test_page_successful_backtest_is_saved_and_a_failed_one_is_not(page):
    u = page(f"""
      const p = await loaded({{ local: "real" }});
      {SAVED}
      await p.backtested(BT()); await p.userRun({hb()});
      const one = saved();
      await p.userRun({{ detail: "rotto" }}, 500);
      const still = saved();
      p.change("bt-short", "10"); await p.userRun({hb(short=10)});
      return {{ one, still: still.length, two: saved().map(e => e.params.short_window), count: p.el("history-count").textContent,
               table: p.el("history-table").innerHTML, note: p.el("history-note").hidden, metrics: p.bt().metrics.text }};
    """)
    assert len(u["one"]) == 1 and u["one"][0]["symbol"] == "SPY" and u["one"][0]["curve"][1] == ["2025-03-04", -1.17, -0.01]
    assert u["still"] == 1, "un backtest fallito non si salva"
    assert u["two"] == [10, 20], "il più recente in cima"
    assert u["count"].startswith("2 prove salvate in questo browser") and u["note"]
    rows = re.findall(r"<tr[^>]*>.*?</tr>", u["table"], re.S)[1:]
    assert len(rows) == 2 and "SMA 10/50" in text_of(rows[0]) and "dati simulati" in text_of(rows[0])
    assert re.search(r'<code title="a{64}">a{8}</code>', rows[0])
    assert "Rendimento" in u["metrics"]


def test_page_history_survives_a_reload_and_a_repeated_test_replaces_the_old_one(page):
    u = page(f"""
      const p = await loaded({{ local: "real" }});
      {SAVED}
      await p.backtested(BT()); await p.userRun({hb()});
      const first = saved()[0];
      p.advance(60);
      await p.userRun({hb()});
      const after = saved();
      const q = await loaded({{ local: "real", localSaved: {{ "{HKEY}": p.localMap.get("{HKEY}") }} }});
      return {{ first: first.saved_at, after: after.map(e => e.saved_at), ids: [first.id, after[0].id],
               reload: q.el("history-table").innerHTML, count: q.el("history-count").textContent }};
    """)
    assert len(u["after"]) == 1 and u["after"][0] > u["first"], "stessa prova: sostituita, con l'ora nuova"
    assert u["ids"][0] != u["ids"][1]
    assert "SMA 20/50" in text_of(u["reload"]) and u["count"].startswith("1 prova salvata")


def test_page_full_quota_drops_the_oldest_then_falls_back_to_memory(page):
    entries = [hist_entry(i) for i in range(6)]
    stored = json.dumps(entries)
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(stored)} }} }});
      {SAVED}
      p.quota.chars = {len(stored)};   // sette voci non ci stanno più: si tolgono le più vecchie e si riprova
      await p.backtested(BT()); await p.userRun({hb()});
      const trimmed = saved().map(e => e.id);
      const shown1 = p.el("history-table").innerHTML.match(/data-hid="/g).length;
      p.quota.chars = 0;   // niente ci sta più: lo storico resta in memoria, e la pagina lo dice
      p.change("bt-short", "11"); await p.userRun({hb(short=11)});
      return {{ trimmed, shown1, kept: saved().map(e => e.id), shown2: p.el("history-table").innerHTML.match(/data-hid="/g).length,
               note: p.el("history-note").textContent, hidden: p.el("history-note").hidden, metrics: p.bt().metrics.text,
               costs: p.sentTo("/api/backtest/costs") }};
    """)
    assert len(u["trimmed"]) == 4 and u["trimmed"][1:] == ["k0-x", "k1-x", "k2-x"], "tolte le più vecchie, tenuta la nuova"
    assert u["shown1"] == 4
    assert u["kept"] == u["trimmed"], "in memoria: il browser resta com'era"
    assert u["shown2"] == 5, "in memoria lo storico continua a crescere"
    assert not u["hidden"] and "Storico non salvato in questo browser: resta solo finché la pagina è aperta." in u["note"]
    assert "Rendimento" in u["metrics"] and u["costs"] == 3, "apertura e due backtest dal pulsante"


def test_page_denied_storage_keeps_the_history_in_memory_with_a_note(page):
    u = page(f"""
      const p = await loaded({{ local: "denied" }});
      await p.backtested(BT()); await p.userRun({hb()});
      return {{ note: p.el("history-note").textContent, hidden: p.el("history-note").hidden,
               rows: (p.el("history-table").innerHTML.match(/data-hid="/g) || []).length, metrics: p.bt().metrics.text,
               costs: p.sentTo("/api/backtest/costs") }};
    """)
    assert not u["hidden"] and u["note"] == "Storico non salvato in questo browser: resta solo finché la pagina è aperta."
    assert u["rows"] == 1 and "Rendimento" in u["metrics"] and u["costs"] == 2


def test_page_unreadable_history_is_discarded_and_said(page):
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": "{{non è json" }} }});
      {SAVED}
      const gone = saved();
      const note = [p.el("history-note").hidden, p.el("history-note").textContent];
      await p.backtested(BT()); await p.userRun({hb()});
      const q = await loaded({{ local: "real", localSaved: {{ "{HKEY}": JSON.stringify({{ v: 1, entries: [] }}) }} }});
      return {{ gone, note, after: saved().length, other: [q.el("history-note").textContent, q.localMap.has("{HKEY}")] }};
    """)
    assert u["gone"] is None, "la chiave illeggibile si toglie"
    assert u["note"] == [False, "Storico illeggibile: ricominciato da zero."]
    assert u["after"] == 1
    assert u["other"] == ["Storico illeggibile: ricominciato da zero.", False], "anche un JSON che non è un elenco"


def test_page_two_picked_tests_show_the_side_by_side_table_and_the_chart(page):
    curve2 = [{"date": "2025-03-04", "equity": 10100, "benchmark": 9999.46}, {"date": "2025-03-06", "equity": 10250, "benchmark": 11500}]
    u = page(f"""
      const p = await loaded({{ local: "real" }});
      {PICK}
      await p.backtested(BT()); await p.userRun({hb()});
      p.change("bt-short", "10"); await p.userRun({hb(short=10, curve=curve2, total=2.5)});
      {OPEN_HISTORY}
      const ids = JSON.parse(p.localMap.get("{HKEY}")).map(e => e.id);
      pick(ids[1]);
      const one = {{ hidden: p.el("history-compare").hidden, chart: p.historyChart().live, focus: p.ctx.document.activeElement.id }};
      pick(ids[0]);
      return {{ one, hidden: p.el("history-compare").hidden, cmp: p.el("history-cmp").innerHTML, warn: p.el("history-warn").innerHTML,
               chart: p.historyChart(), table: p.el("history-table").innerHTML, equity: p.chart().live, ids }};
    """)
    assert u["one"]["hidden"] and u["one"]["chart"] == 0, "con una sola prova niente confronto"
    assert u["one"]["focus"] == "hist-pick-" + u["ids"][1], "il fuoco resta sulla casella appena spuntata"
    assert not u["hidden"]
    cmp = u["cmp"]
    heads = re.findall(r'<th scope="col"[^>]*>(.*?)</th>', cmp)
    assert text_of(heads[1]).startswith("Prova 1") and "SMA 20/50" in text_of(heads[1]) and "SMA 10/50" in text_of(heads[2])
    assert re.search(r'<th scope="row"[^>]*>Rendimento %</th><td class="pos">\+1,06</td><td class="pos">\+2,50</td>', cmp)
    assert '<p class="scroll-hint" aria-hidden="true">' in cmp
    assert "dati simulati" in text_of(u["warn"]) and "dati diversi" not in text_of(u["warn"])
    ch = u["chart"]
    assert ch["live"] == 1 and ch["type"] == "line" and u["equity"] == 1, "il grafico dell'equity resta"
    assert ch["labels"] == ["2025-03-03", "2025-03-04", "2025-03-05", "2025-03-06"]
    data = [d["data"] for d in ch["datasets"]]
    assert data[0] == [0, -1.17, 1.06, None] and data[1] == [None, 1, None, 2.5]
    assert all(d["spanGaps"] is True and d["radius"] == 0 for d in ch["datasets"])
    assert ch["datasets"][0]["dash"] != ch["datasets"][1]["dash"] and ch["datasets"][0]["color"] != ch["datasets"][1]["color"]
    assert len(ch["datasets"]) == 3 and ch["datasets"][2]["label"].startswith("Buy & Hold") and ch["datasets"][2]["color"] == "#9ca3af"
    assert "Prova 1" in ch["aria"] and "+1,06%" in ch["aria"] and "+2,50%" in ch["aria"]
    assert ch["tick"] == "-1,5%" and ch["tip"] == "Prova 1: +2,35%"
    assert re.search(r'<input type="checkbox" id="hist-pick-[^"]+" data-hid="[^"]+" checked', u["table"])


def test_page_fifth_checkbox_is_disabled_after_four(page):
    stored = json.dumps([hist_entry(i) for i in range(5)])
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(stored)} }} }});
      {PICK}
      {OPEN_HISTORY}
      for (const i of [0, 1, 2, 3]) pick("k" + i + "-x");
      const html = p.el("history-table").innerHTML;
      pick("k4-x");
      const cols = (p.el("history-cmp").innerHTML.match(/<th scope="col"/g) || []).length;
      pick("k1-x", false);
      return {{ html, cols, after: p.el("history-table").innerHTML, limit: p.el("history-limit").textContent,
               lines: p.historyChart().datasets.length }};
    """)
    boxes = re.findall(r"<input [^>]*>", u["html"])
    assert len(boxes) == 5 and all('aria-describedby="history-limit"' in b for b in boxes)
    assert all('aria-label="' in b for b in boxes)
    fifth = [b for b in boxes if 'data-hid="k4-x"' in b][0]
    assert " disabled" in fifth and " checked" not in fifth
    assert all(" disabled" not in b for b in boxes if 'data-hid="k4-x"' not in b)
    assert u["cols"] == 5, "metrica + 4 prove: la quinta non entra"
    assert " disabled" not in re.search(r'<input [^>]*data-hid="k4-x"[^>]*>', u["after"]).group(0), "tolta una, la quinta si può scegliere"
    assert "al massimo 4" in u["limit"]
    assert u["lines"] == 3 + 1


def test_page_different_data_fingerprints_are_warned(page):
    u = page(f"""
      const p = await loaded({{ local: "real" }});
      {PICK}
      await p.backtested(BT()); await p.userRun({hb(warn=False)});
      p.change("bt-short", "10"); await p.userRun({hb(short=10, sha=SHA_B, warn=False)});
      {OPEN_HISTORY}
      JSON.parse(p.localMap.get("{HKEY}")).forEach(e => pick(e.id));
      return {{ warn: p.el("history-warn").innerHTML, lines: p.historyChart().datasets.map(d => d.label) }};
    """)
    w = text_of(u["warn"])
    assert "dati diversi" in w and "confronto tra prove non omogenee" in w and "dati simulati" not in w
    assert 'class="badge warn"' in u["warn"]
    assert sum(l.startswith("Buy & Hold") for l in u["lines"]) == 2, "un Buy & Hold per impronta"


def test_page_deleting_asks_first_and_moves_the_focus_to_the_summary(page):
    stored = json.dumps([hist_entry(i) for i in range(3)])
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(stored)} }}, confirmAnswer: false }});
      {SAVED} {PICK}
      {OPEN_HISTORY}
      pick("k0-x"); pick("k2-x");
      p.el("history-remove").click(); await p.settle();
      const refused = {{ ids: saved().map(e => e.id), asked: p.asked.slice(), status: p.el("history-status").textContent }};
      p.net.confirm = true;
      p.el("history-remove").click(); await p.settle();
      const removed = {{ ids: saved().map(e => e.id), status: p.el("history-status").textContent, focus: p.ctx.document.activeElement.id,
                        cmp: p.el("history-compare").hidden }};
      p.net.confirm = false; p.el("history-clear").click(); await p.settle();
      const kept = saved().length;
      p.net.confirm = true; p.el("history-clear").click(); await p.settle();
      return {{ refused, removed, kept, cleared: p.localMap.has("{HKEY}"), status: p.el("history-status").textContent,
               focus: p.ctx.document.activeElement.id, count: p.el("history-count").textContent, asked: p.asked }};
    """)
    assert u["refused"]["ids"] == ["k0-x", "k1-x", "k2-x"] and u["refused"]["status"] == "", "Annulla non toglie nulla"
    assert u["refused"]["asked"] == ["Togliere le 2 prove scelte dallo storico di questo browser?"]
    assert u["removed"]["ids"] == ["k1-x"] and u["removed"]["focus"] == "history-status" and u["removed"]["cmp"]
    assert u["removed"]["status"] == "Tolte 2 prove dallo storico: ne resta 1."
    assert u["kept"] == 1
    assert u["cleared"] is False and u["status"] == "Storico cancellato." and u["focus"] == "history-status"
    assert u["count"].startswith("Nessun backtest salvato")
    assert u["asked"][-1] == "Cancellare tutto lo storico dei backtest di questo browser? Non si può annullare."


def test_page_history_text_from_storage_is_never_markup(page):
    bad = hist_entry(1, symbol="<img src=x>", interval='"><b>', period="<i>2y",
                     params={"execution": "<script>x()</script>"}, data_source="<u>mock",
                     assumptions={"period_start": "<svg onload=1>", "period_end": "2026-11-27"},
                     curve=[["<b>2025</b>", 1, 2], ["2025-03-04", 2, 3]])
    other = hist_entry(2, engine="<marquee>")
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(json.dumps([bad, other]))} }} }});
      {PICK}
      {OPEN_HISTORY}
      pick("k1-x"); pick("k2-x");
      return {{ html: [p.el("history-table").innerHTML, p.el("history-cmp").innerHTML, p.el("history-warn").innerHTML].join("\\n"),
               chart: p.historyChart() }};
    """)
    h = u["html"]
    for raw in ("<img", "<b>", "<i>", "<script", "<u>", "<svg", "<marquee", '"><b>'):
        assert raw not in h, raw
    assert "&lt;img src=x&gt;" in h and "&lt;script&gt;x()&lt;/script&gt;" in h
    assert "<b>2025</b>" in u["chart"]["labels"], "le etichette del grafico sono testo per Chart.js (canvas), non markup"


def test_page_history_errors_never_stop_backtest_costs_and_studies(page):
    u = page(f"""
      const p = await loaded({{ local: "real" }});
      p.run("historyEntry = () => {{ throw new Error('storico rotto'); }}; drawHistory = () => {{ throw new Error('vista rotta'); }};");
      await p.backtested(BT());
      p.el("study-holdout").open = true;
      await p.userRun({hb()});
      await p.settle();
      return {{ metrics: p.bt().metrics.text, params: p.bt()["bt-params"].text, costs: p.sentTo("/api/backtest/costs"),
               studies: p.sentTo("/api/backtest/holdout"), chart: p.chart().live }};
    """)
    assert "Rendimento" in u["metrics"] and u["params"].startswith("Risultati per")
    assert u["costs"] == 2 and u["studies"] == 1 and u["chart"] == 1


def test_page_history_shows_nothing_to_compare_without_chartjs(page):
    stored = json.dumps([hist_entry(i) for i in range(2)])
    u = page(f"""
      const p = await loaded({{ local: "real", chartLib: false, localSaved: {{ "{HKEY}": {json.dumps(stored)} }} }});
      {PICK}
      {OPEN_HISTORY}
      pick("k0-x"); pick("k1-x");
      return {{ note: p.el("history-chart-note").textContent, hidden: p.el("history-chart-note").hidden,
               aria: p.el("history-chart").getAttribute("aria-label"), table: p.el("history-cmp").innerHTML.length > 0 }};
    """)
    assert not u["hidden"] and u["note"].startswith("Grafico del confronto non disponibile")
    assert "nessun grafico" in u["aria"] and u["table"]


def test_the_two_smoke_scripts_share_the_same_history_check():
    blocks = []
    for name in ("smoke_dashboard.sh", "smoke_static.sh"):
        text = (ROOT / "tools" / name).read_text(encoding="utf-8")
        m = re.search(r"^# Storico dei backtest nel browser \(giro 6, voce 21\).*?^check_history\(\) \{.*?^\}\n", text, re.S | re.M)
        assert m, f"blocco dello storico non trovato in {name}"
        blocks.append(m.group(0))
        assert re.search(r'^  check_history "\[\$W×\$H\]" "\$W" ', text, re.M), f"{name}: check_history non chiamato per finestra"
    assert blocks[0] == blocks[1]
    # Il JavaScript sta tra apici singoli in bash: niente apici singoli dentro.
    js_text = re.search(r"HISTORY_LOOK='(.*?)'\n", blocks[0], re.S).group(1)
    assert "'" not in js_text and "localStorage" in js_text and "Chart.getChart" in js_text
    assert "await backtest()" not in js_text and js_text.count("await backtest(true)") == 3, "si salvano solo i backtest della persona"


# ------------------------------------------- Training e test con la ricerca genetica (giro 6, voce 16, contratto I15)
GENETIC = {**HOLDOUT, "method": "genetic", "chosen_index": 0, "candidates_count": 91,
           "genetic": {"seed": 7, "population": 16, "generations": 10, "elite": 2, "tournament": 3, "mutation_rate": 0.2,
                       "space": {"short_window": [5, 50], "long_window": [50, 200]}, "history": [0.1, 0.2],
                       "evaluations": 91, "valid": 91, "shown": 20}}


@needs_node
def test_check_holdout_sends_method_and_seed_only_with_the_genetic_search():
    u = run_js("""[checkHoldout("grid", "abc"), checkHoldout("genetic", " 7 "), checkHoldout("genetic", "0"),
                   checkHoldout("genetic", "4294967295"), checkHoldout("genetic", "4294967296"), checkHoldout("genetic", "-1"),
                   checkHoldout("genetic", "1,5"), checkHoldout("genetic", ""), checkHoldout("altro", "x")]""")
    assert u[0] == {"value": {}} and u[8] == {"value": {}}, "griglia: la richiesta di sempre, il seme non conta"
    assert u[1] == {"value": {"method": "genetic", "seed": "7"}}
    assert u[2]["value"]["seed"] == "0" and u[3]["value"]["seed"] == "4294967295"
    for bad in u[4:8]:
        assert bad == {"error": "Seme: scrivi un numero intero tra 0 e 4294967295.", "field": "ho-seed"}, bad


def test_holdout_panel_has_the_method_and_the_seed():
    box = re.search(r'<details id="study-holdout"[^>]*>(.*?)</details>', HTML, re.S).group(1)
    row = re.search(r'<div class="row study-controls">(.*?)</div>', box, re.S)
    assert row and '<select id="ho-method"' in row.group(1)
    assert re.search(r'<input id="ho-seed" type="text" inputmode="numeric" autocomplete="off"[^>]*value="12345"', row.group(1))
    assert row.start() < box.index('id="study-holdout-body"')
    assert 'fillSelect("ho-method", { grid: "Griglia delle coppie", genetic: "Ricerca genetica (seme fisso)" }, "grid", false)' in SCRIPT


def test_page_genetic_holdout_sends_method_and_seed_and_grid_sends_neither(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      const open = (id) => {{ p.el(id).open = true; p.el(id).listeners.toggle.forEach(f => f({{}})); }};
      open("study-holdout"); await p.settle();
      const grid = p.query("/api/backtest/holdout");
      await p.respond("/api/backtest/holdout", 200, {json.dumps(HOLDOUT)});
      const seedOff = p.el("ho-seed").disabled;
      p.change("ho-method", "genetic"); await p.settle();
      const gen = p.query("/api/backtest/holdout");
      const seedOn = p.el("ho-seed").disabled;
      await p.respond("/api/backtest/holdout", 200, {json.dumps(GENETIC)});
      const html = p.el("study-holdout-body").innerHTML;
      p.el("ho-seed").focus(); p.change("ho-seed", " 7 "); await p.settle();
      const seven = p.query("/api/backtest/holdout");
      await p.respond("/api/backtest/holdout", 200, {json.dumps(GENETIC)});
      // Seme sbagliato: campo segnato, nessuna richiesta.
      const before = p.sentTo("/api/backtest/holdout");
      p.el("ho-seed").focus(); p.change("ho-seed", "12,5"); await p.settle();
      const bad = {{ sent: p.sentTo("/api/backtest/holdout") - before, invalid: p.el("ho-seed").getAttribute("aria-invalid"),
                    text: p.el("study-holdout-body").textContent }};
      p.change("ho-method", "grid"); await p.settle();
      const back = p.query("/api/backtest/holdout");
      return {{ grid, gen, seven, back, bad, html, seedOff, seedOn, valid: p.el("ho-seed").getAttribute("aria-invalid") }};
    """)
    assert u["grid"] == FIRST_QUERY and u["back"] == FIRST_QUERY, "griglia: la richiesta di sempre"
    assert u["gen"] == {**FIRST_QUERY, "method": "genetic", "seed": "12345"}
    assert u["seven"] == {**FIRST_QUERY, "method": "genetic", "seed": "7"}
    assert u["bad"] == {"sent": 0, "invalid": "true", "text": "Errore: Seme: scrivi un numero intero tra 0 e 4294967295."}
    assert u["valid"] is None, "con la griglia il seme non conta: niente segno"
    assert u["seedOff"] is True and u["seedOn"] is False, "il seme si scrive solo con la ricerca genetica"
    h = text_of(u["html"])
    assert ("Ricerca genetica solo sul training: 16 individui × 10 generazioni, seme 7, 91 combinazioni valutate, "
            "SMA brevi 5–50, lunghe 50–200.") in h
    assert "Migliori combinazioni valutate (prime 20)" in h and "Candidati: 91" in h
    assert "utilizzabile sul training (0 su 91)" in h, "contate tutte le combinazioni valide, non le 20 mostrate"
    assert "questo server non ha la ricerca genetica" not in h


def test_page_genetic_asked_to_an_old_server_says_it_used_the_grid(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      p.change("ho-method", "genetic");
      p.el("study-holdout").open = true; p.el("study-holdout").listeners.toggle.forEach(f => f({{}})); await p.settle();
      await p.respond("/api/backtest/holdout", 200, {json.dumps(HOLDOUT)});
      return p.el("study-holdout-body").innerHTML;
    """)
    h = text_of(u)
    assert "Questo server non ha la ricerca genetica: risultato con la griglia." in h
    assert "Ricerca genetica solo sul training" not in h and "Migliori combinazioni" not in h


def test_page_seed_rejected_by_the_server_marks_the_seed_field(page):
    u = page("""
      const p = await loaded();
      await p.backtested(BT());
      p.change("ho-method", "genetic");
      p.el("study-holdout").open = true; p.el("study-holdout").listeners.toggle.forEach(f => f({})); await p.settle();
      await p.respond("/api/backtest/holdout", 422, { detail: "seed deve essere un intero tra 0 e 4294967295, ricevuto '99999999999'" });
      return { text: p.el("study-holdout-body").textContent, invalid: p.el("ho-seed").getAttribute("aria-invalid") };
    """)
    assert u["invalid"] == "true"
    assert u["text"].startswith("Errore: «Seme» deve essere un intero tra 0 e 4294967295") and "Correggi il campo segnato" in u["text"]


# ------------------------------------------- Correzioni dopo QA e revisione del giro 6
def test_page_only_backtests_asked_by_the_person_are_saved(page):
    u = page(f"""
      const p = await loaded({{ local: "real" }});
      {SAVED}
      await p.backtested({hb()});                 // il backtest che parte da solo all'apertura
      const opening = saved();
      p.el("bt-bot").click(); await p.settle();   // «Usa la configurazione del bot»
      await p.backtested({hb()});
      const bot = saved();
      p.change("bt-short", "10"); await p.userRun({hb(short=10)});
      return {{ opening, bot: bot && bot.length, button: saved().map(e => e.params.short_window) }};
    """)
    assert u["opening"] is None, "l'apertura della pagina non riempie lo storico"
    assert u["bot"] == 1 and u["button"] == [10, 20]


def test_backtest_remembers_only_when_asked():
    body = function_body("backtest")
    assert re.search(r"if \(save\) \{ try \{ rememberBacktest\(body\); \} catch \(e\) \{\} \}", body)
    assert re.search(r"async function backtest\(byUser = false, save = byUser === true\)", SCRIPT)
    assert "backtest(false, true);" in function_body("useBotConfig")
    assert re.search(r"refresh\(\); backtest\(\); setInterval", SCRIPT), "all'apertura: senza salvare"


@needs_node
def test_history_compare_keeps_one_buy_and_hold_per_data_and_period():
    a = hist_entry(1, assumptions={"period_start": "2025-03-03"},
                   curve=[["d1", 0, 0], ["d3", 1, 1], ["d5", 2, 2]])
    b = hist_entry(2, assumptions={"period_start": "2025-04-01"},
                   curve=[["d2", 5, 10], ["d4", 6, 11], ["d5", 7, 12]])
    c = hist_entry(3, assumptions={"period_start": "2025-03-03"}, curve=[["d1", 3, 0], ["d5", 4, 2]])
    u = run_js(f"historyCompare({json.dumps([a, b, c])}).chart")
    bench = [l for l in u["lines"] if l["bench"]]
    assert [l["data"] for l in bench] == [[0, None, 1, None, 2], [None, 10, None, 11, 12]], "niente linea a zig-zag"
    assert "prova 1 e 3" in bench[0]["label"] and "prova 2" in bench[1]["label"]
    # Stessi dati e periodo, ma costi ed esecuzione diversi: il Buy & Hold paga commissioni e slippage come la strategia.
    d = hist_entry(4, params={"execution": "close", "fee_bps": 0}, curve=[["d1", 0, 0], ["d2", 1, 1]])
    e = hist_entry(5, params={"execution": "next_open", "fee_bps": 50}, curve=[["d1", 0, -0.5], ["d2", 1, 0.4]])
    f = hist_entry(6, params={"execution": "next_open", "fee_bps": 50, "slippage_bps": 10}, curve=[["d1", 0, -0.6], ["d2", 1, 0.3]])
    v = run_js(f"historyCompare({json.dumps([d, e, f])}).chart")
    assert [l["data"] for l in v["lines"] if l["bench"]] == [[0, 1], [-0.5, 0.4], [-0.6, 0.3]], "un Buy & Hold per costi ed esecuzione"


def test_page_storage_event_reloads_the_history_and_keeps_the_picks(page):
    stored = json.dumps([hist_entry(i) for i in range(2)])
    three = json.dumps([hist_entry(9), hist_entry(0), hist_entry(1)])
    only_nine = json.dumps([hist_entry(9)])
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(stored)} }} }});
      {PICK}
      {OPEN_HISTORY}
      pick("k0-x"); pick("k1-x");
      const rows = () => (p.el("history-table").innerHTML.match(/data-hid="/g) || []).length;
      p.localMap.set("{HKEY}", {json.dumps(three)});
      await p.emit("storage", {{ key: "altra_chiave" }});
      const other = rows();
      await p.emit("storage", {{ key: "{HKEY}" }});
      const keyed = {{ rows: rows(), checked: (p.el("history-table").innerHTML.match(/ checked/g) || []).length, cmp: p.el("history-compare").hidden }};
      p.localMap.set("{HKEY}", {json.dumps(only_nine)});
      await p.emit("storage", {{ key: null }});
      const cleared = {{ rows: rows(), checked: (p.el("history-table").innerHTML.match(/ checked/g) || []).length, cmp: p.el("history-compare").hidden }};
      // In memoria (spazio finito): l'evento non tocca lo storico della pagina.
      p.quota.chars = 0; await p.backtested(BT()); await p.userRun({hb()});
      const mem = rows();
      p.localMap.set("{HKEY}", {json.dumps(stored)});
      await p.emit("storage", {{ key: "{HKEY}" }});
      return {{ other, keyed, cleared, mem, after: rows() }};
    """)
    assert u["other"] == 2, "un'altra chiave non conta"
    assert u["keyed"] == {"rows": 3, "checked": 2, "cmp": False}
    assert u["cleared"] == {"rows": 1, "checked": 0, "cmp": True}
    assert u["mem"] == 2 and u["after"] == 2


def test_page_unreadable_entries_are_counted_and_notes_go_away_after_a_good_save(page):
    stored = json.dumps([hist_entry(1), hist_entry(2, v=9), "x"])
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(stored)} }} }});
      const first = [p.el("history-note").hidden, p.el("history-note").textContent];
      await p.backtested(BT()); await p.userRun({hb()});
      const after = [p.el("history-note").hidden, p.el("history-note").textContent];
      const q = await loaded({{ local: "real", localSaved: {{ "{HKEY}": "rotto" }} }});
      const broken = q.el("history-note").textContent;
      await q.backtested(BT()); await q.userRun({hb()});
      return {{ first, after, broken, fixed: [q.el("history-note").hidden, q.el("history-note").textContent] }};
    """)
    assert u["first"] == [False, "2 voci illeggibili scartate."]
    assert u["after"] == [True, ""], "dopo un salvataggio riuscito lo storico è pulito"
    assert u["broken"] == "Storico illeggibile: ricominciato da zero."
    assert u["fixed"] == [True, ""]


def test_page_trimmed_note_goes_away_after_the_next_full_save(page):
    stored = json.dumps([hist_entry(i) for i in range(6)])
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(stored)} }} }});
      p.quota.chars = {len(stored)};
      await p.backtested(BT()); await p.userRun({hb()});
      const trimmed = p.el("history-note").textContent;
      p.quota.chars = Infinity;
      p.change("bt-short", "11"); await p.userRun({hb(short=11)});
      return {{ trimmed, after: [p.el("history-note").hidden, p.el("history-note").textContent] }};
    """)
    assert u["trimmed"] == "Spazio del browser pieno: tolte le prove più vecchie dello storico."
    assert u["after"] == [True, ""]


@needs_node
def test_saved_at_must_be_a_strict_iso_time():
    good = hist_entry(1)
    cases = ["2026-12-01T10:00:00.000Z", "2026-12-01T10:00:00Z", "2026-12-01", "Tue Dec 01 2026 10:00:00", "2026-02-30T10:00:00Z",
             "2026-12-01T10:00:00+01:00", " 2026-12-01T10:00:00Z"]
    u = run_js(f"{json.dumps(cases)}.map(s => historySanitize([{{ ...{json.dumps(good)}, saved_at: s }}]).entries.length)")
    assert u == [1, 1, 0, 0, 0, 0, 0]


def test_page_repeated_picked_test_stays_picked(page):
    u = page(f"""
      const p = await loaded({{ local: "real" }});
      {PICK}
      await p.backtested(BT()); await p.userRun({hb()});
      p.change("bt-short", "10"); await p.userRun({hb(short=10)});
      {OPEN_HISTORY}
      const ids = JSON.parse(p.localMap.get("{HKEY}")).map(e => e.id);
      pick(ids[1]); pick(ids[0]);
      p.change("bt-short", "20"); await p.userRun({hb()});
      const now = JSON.parse(p.localMap.get("{HKEY}")).map(e => e.id);
      return {{ ids, now, picked: p.run("historyPicked"), cmp: p.el("history-compare").hidden,
               heads: (p.el("history-cmp").innerHTML.match(/<th scope="col">Prova \\d/g) || []).length }};
    """)
    assert u["now"][0] != u["ids"][1] and u["now"][1] == u["ids"][0]
    assert u["picked"] == [u["now"][0], u["ids"][0]], "la prova rifatta resta spuntata, al suo posto"
    assert u["cmp"] is False and u["heads"] == 2


def test_page_group_rows_of_the_comparison_keep_their_name_on_the_left(page):
    stored = json.dumps([hist_entry(i) for i in range(2)])
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(stored)} }} }});
      {PICK}
      {OPEN_HISTORY}
      pick("k0-x"); pick("k1-x");
      return p.el("history-cmp").innerHTML;
    """)
    assert '<tr class="grp"><th scope="rowgroup">Metriche</th><td colspan="2"></td></tr>' in u
    narrow = re.search(r"@media \(max-width:480px\) \{ #history-actions button \{[^}]*\}(.*?)\}\n", HTML).group(1)
    assert "#history-cmp tr.grp th" in narrow
    assert re.search(r"#history-cmp table th\[scope=row\], #history-cmp table th:first-child \{ position:sticky; left:0;", HTML)


def test_page_holdout_method_labels_seed_changes_and_static_note(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      const labels = p.el("ho-method").options.map(o => o.textContent);
      p.el("study-holdout").open = true; p.el("study-holdout").listeners.toggle.forEach(f => f({{}})); await p.settle();
      await p.respond("/api/backtest/holdout", 200, {json.dumps(HOLDOUT)});
      const n = () => p.sentTo("/api/backtest/holdout");
      // Con la griglia il seme non conta: cambiarlo non manda nulla; poi «genetica» manda una richiesta sola.
      p.el("ho-seed").focus(); p.change("ho-seed", "7"); await p.settle();
      const gridSeed = n();
      p.change("ho-method", "genetic"); await p.settle();
      const gen = [n(), p.query("/api/backtest/holdout").seed];
      await p.respond("/api/backtest/holdout", 200, {json.dumps(GENETIC)});
      // Stesso seme di nuovo: nessuna richiesta in più; un seme nuovo: una.
      p.el("ho-seed").focus(); p.change("ho-seed", " 7 "); await p.settle();
      const same = n();
      p.el("ho-seed").focus(); p.change("ho-seed", "8"); await p.settle();
      return {{ labels, gridSeed, gen, same, eight: n() }};
    """)
    assert u["labels"] == ["Griglia delle coppie", "Ricerca genetica (seme fisso)"]
    assert u["gridSeed"] == 1 and u["gen"] == [2, "7"] and u["same"] == 2 and u["eight"] == 3
    note = re.search(r'id="ho-method-note"[^>]*>(.*?)</div>', HTML).group(1)
    assert "Nel sito senza server la pagina resta ferma qualche secondo durante la ricerca genetica." in note


def test_page_genetic_space_history_and_no_valid_combination(page):
    narrow = {**GENETIC, "genetic": {**GENETIC["genetic"], "space": {"short_window": [5, 49], "long_window": [60, 200]},
                                     "history": [None, None, 0.2]}}
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      p.change("ho-method", "genetic");
      p.el("study-holdout").open = true; p.el("study-holdout").listeners.toggle.forEach(f => f({{}})); await p.settle();
      await p.respond("/api/backtest/holdout", 200, {json.dumps(narrow)});
      const html = p.el("study-holdout-body").innerHTML;
      p.el("ho-seed").focus(); p.change("ho-seed", "9"); await p.settle();
      await p.respond("/api/backtest/holdout", 422, {{ detail: "Nessuna combinazione valida trovata dalla ricerca genetica: allarga gli intervalli di short_windows e long_windows (serve corta < lunga) o cambia seed." }});
      return {{ html, text: p.el("study-holdout-body").textContent, invalid: p.el("ho-seed").getAttribute("aria-invalid") }};
    """)
    assert "SMA brevi 5–49, lunghe 60–200." in text_of(u["html"]), "gli intervalli veri della ricerca, da genetic.space"
    assert u["text"].startswith("Errore: Nessuna combinazione valida trovata dalla ricerca genetica: prova un altro «Seme» "
                                "(le SMA provate sono quelle predefinite).")
    assert "short_windows" not in u["text"] and "seed" not in u["text"] and u["invalid"] == "true"


# ------------------------------------------- Ultimo giro di correzioni (giro 6)
def test_page_clear_all_leaves_memory_mode_and_its_notes(page):
    stored = json.dumps([hist_entry(1), hist_entry(2, v=9)])
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(stored)} }} }});
      p.quota.chars = 0;
      await p.backtested(BT()); await p.userRun({hb()});
      const before = p.el("history-note").textContent;
      p.el("history-clear").click(); await p.settle();
      const after = {{ has: p.localMap.has("{HKEY}"), hidden: p.el("history-note").hidden, note: p.el("history-note").textContent,
                      memory: p.run("historyMemory") }};
      p.quota.chars = Infinity;
      p.change("bt-short", "10"); await p.userRun({hb(short=10)});
      return {{ before, after, saved: JSON.parse(p.localMap.get("{HKEY}")).length }};
    """)
    assert "Storico non salvato" in u["before"] and "voce illeggibile" in u["before"]
    assert u["after"] == {"has": False, "hidden": True, "note": "", "memory": False}, "il browser risponde: si esce dalla memoria"
    assert u["saved"] == 1, "dopo la cancellazione lo storico torna a salvarsi nel browser"


def test_page_clear_all_with_storage_denied_stays_in_memory(page):
    u = page(f"""
      const p = await loaded({{ local: "denied" }});
      await p.backtested(BT()); await p.userRun({hb()});
      p.el("history-clear").click(); await p.settle();
      return {{ note: p.el("history-note").textContent, rows: (p.el("history-table").innerHTML.match(/data-hid=/g) || []).length,
               status: p.el("history-status").textContent }};
    """)
    assert u == {"note": "Storico non salvato in questo browser: resta solo finché la pagina è aperta.", "rows": 0, "status": "Storico cancellato."}


def test_page_dropped_count_is_replaced_not_added(page):
    one = json.dumps([hist_entry(1), hist_entry(2, v=9)])
    two = json.dumps([hist_entry(1), hist_entry(2, v=9), "x"])
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(one)} }} }});
      const first = p.el("history-note").textContent;
      p.localMap.set("{HKEY}", {json.dumps(two)});
      await p.emit("storage", {{ key: "{HKEY}" }});
      const second = p.el("history-note").textContent;
      p.localMap.set("{HKEY}", "rotto");
      await p.emit("storage", {{ key: "{HKEY}" }});
      return [first, second, p.el("history-note").textContent];
    """)
    assert u == ["1 voce illeggibile scartata.", "2 voci illeggibili scartate.", "Storico illeggibile: ricominciato da zero."]


def test_page_seed_then_grid_sends_one_request_and_seed_then_elsewhere_sends_one(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      const doc = p.ctx.document, seed = p.el("ho-seed"), menu = p.el("ho-method");
      const n = () => p.sentTo("/api/backtest/holdout");
      const fire = (el, type, ev = {{}}) => (el.listeners[type] || []).forEach(f => f(ev));
      // Uscita dal campo come nel browser: change con il fuoco già altrove, poi focusout con relatedTarget.
      const leave = async (value, to) => {{ seed.value = value; doc.activeElement = null; fire(seed, "change");
        fire(seed, "focusout", {{ relatedTarget: to }}); if (to) to.focus(); await p.settle(); }};
      p.change("ho-method", "genetic");
      p.el("study-holdout").open = true; fire(p.el("study-holdout"), "toggle"); await p.settle();
      await p.respond("/api/backtest/holdout", 200, {json.dumps(GENETIC)});
      const start = n();
      // 1) seme cambiato, poi il menu: nessuna richiesta finché il menu non cambia; con la griglia una sola.
      await leave("8", menu);
      const waiting = n() - start;
      p.change("ho-method", "grid"); await p.settle();
      const grid = [n() - start, p.query("/api/backtest/holdout")];
      await p.respond("/api/backtest/holdout", 200, {json.dumps(HOLDOUT)});
      // 2) seme cambiato e uscita altrove (Tab su un altro campo): una richiesta genetica col seme nuovo.
      p.change("ho-method", "genetic"); await p.settle();
      await p.respond("/api/backtest/holdout", 200, {json.dumps(GENETIC)});
      const mid = n();
      await leave("9", p.el("bt-run"));
      const elsewhere = [n() - mid, p.query("/api/backtest/holdout").seed];
      await p.respond("/api/backtest/holdout", 200, {json.dumps(GENETIC)});
      // 3) seme cambiato, fuoco sul menu, il menu resta com'è: all'uscita dal menu lo studio usa il seme nuovo.
      const mid2 = n();
      await leave("10", menu);
      const kept = n() - mid2;
      doc.activeElement = null; fire(menu, "focusout", {{ relatedTarget: null }}); await p.settle();
      const menuLeft = [n() - mid2, p.query("/api/backtest/holdout").seed];
      await p.respond("/api/backtest/holdout", 200, {json.dumps(GENETIC)});
      // 4) Invio nel campo (il fuoco resta lì): subito una richiesta.
      const mid3 = n();
      seed.focus(); p.change("ho-seed", "11"); await p.settle();
      return {{ waiting, grid, elsewhere, kept, menuLeft, enter: [n() - mid3, p.query("/api/backtest/holdout").seed] }};
    """)
    assert u["waiting"] == 0
    assert u["grid"] == [1, FIRST_QUERY], "seme poi griglia: una sola richiesta, la griglia"
    assert u["elsewhere"] == [1, "9"]
    assert u["kept"] == 0 and u["menuLeft"] == [1, "10"]
    assert u["enter"] == [1, "11"]


# --------------------------------------------- Giro 7: calcoli in background, dati ripetibili, calendari
# Voce 22 (I16): con il server gli studi passano da POST /api/jobs e poi interrogano lo stato; voce 24 (I17): «Rifai
# con gli stessi dati» manda `dataset=<impronta>`; voce 25 (I18): calendario delle borse e blocco per buchi recenti.
JOB_ID = "Jx_" + "a1-" * 6 + "b"
assert len(JOB_ID) == 22
STATS = {"enabled": True, "runner": "process", "running": False, "queued": 0, "max_queued": 3, "timeout_seconds": 120,
         "result_ttl_seconds": 600}
SUBMIT = {"id": JOB_ID, "kind": "holdout", "status": "queued", "queue_position": 1, "created_at": "2026-12-09T10:00:00+00:00",
          "timeout_seconds": 120, "poll_after_seconds": 1, "status_url": f"/api/jobs/{JOB_ID}", "cancel_url": f"/api/jobs/{JOB_ID}/cancel"}
JOB = {"id": JOB_ID, "kind": "holdout", "status": "queued", "phase": "queued", "queue_position": 1, "created_at": SUBMIT["created_at"],
       "started_at": None, "finished_at": None, "elapsed_seconds": None, "timeout_seconds": 120, "progress": None, "error": None,
       "result": None, "expires_at": None, "poll_after_seconds": 1}
# Apre un riquadro degli studi come fa la persona; `jobsUp` risponde a /api/jobs/stats con i lavori accesi.
JOBS_JS = f"""
const STATS = {json.dumps(STATS)}, SUBMIT = {json.dumps(SUBMIT)}, JOB = (x = {{}}) => ({{ ...{json.dumps(JOB)}, ...x }});
const openBox = async (p, id) => {{ p.el(id).open = true; p.el(id).listeners.toggle.forEach(f => f({{}})); await p.settle(); }};
const jobsUp = async (p) => p.respond("/api/jobs/stats", 200, STATS);
const poll = async (p, body, status = 200) => {{ await p.fireTimersOf(1000); await p.fireTimersOf(2000);
  await p.respond("/api/jobs/{JOB_ID}", status, body); }};
const live = (p, box) => {{ const b = p.el(box + "-body"); const s = b.children.find(c => c.attrs.role === "status");
  return {{ phase: s ? s.textContent : null, text: b.textContent, button: b.querySelector("button") && b.querySelector("button").textContent,
           label: b.querySelector("button") && b.querySelector("button").attrs["aria-label"] }}; }};
"""


def test_studies_use_background_jobs_when_the_server_has_them(page):
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual" }});
      await p.backtested(BT());
      await openBox(p, "study-holdout");
      const before = p.sentTo("/api/backtest/holdout");
      await jobsUp(p);
      const post = p.calls.filter(c => c.url.includes("/api/jobs?"));
      const sent = {{ n: post.length, method: post[0].opts.method, headers: post[0].opts.headers, q: p.query("/api/jobs?") }};
      await p.respond("/api/jobs?", 202, SUBMIT);
      const queued = live(p, "study-holdout");
      // Una scrittura della regione annunciata per fase: i secondi cambiano solo il contatore.
      const span = p.el("study-holdout-body").children.find(c => c.attrs.role === "status");
      let writes = 0; const desc = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(span), "textContent");
      Object.defineProperty(span, "textContent", {{ get() {{ return desc.get.call(this); }}, set(v) {{ writes++; desc.set.call(this, v); }} }});
      await poll(p, JOB({{ phase: "waiting", queue_position: 0 }}));
      const waiting = live(p, "study-holdout");
      await poll(p, JOB({{ status: "running", phase: "computing", queue_position: null, elapsed_seconds: 3.4, started_at: "x" }}));
      const c1 = live(p, "study-holdout");
      await poll(p, JOB({{ status: "running", phase: "computing", queue_position: null, elapsed_seconds: 12.9, started_at: "x" }}));
      const c2 = live(p, "study-holdout");
      const timers = p.timers();
      await poll(p, JOB({{ status: "done", phase: null, result: {json.dumps(HOLDOUT)} }}));
      const html = p.el("study-holdout-body").innerHTML;
      // Lo stesso studio con la GET (server di prima): stesso HTML.
      const g = await loaded();
      await g.backtested(BT());
      await openBox(g, "study-holdout");
      await g.respond("/api/backtest/holdout", 200, {json.dumps(HOLDOUT)});
      return {{ before, sent, queued, waiting, c1, c2, writes, timers, html, get: g.el("study-holdout-body").innerHTML,
               busy: p.el("study-holdout").getAttribute("aria-busy"), stats: p.sentTo("/api/jobs/stats"),
               getCalls: p.sentTo("/api/backtest/holdout") }};
    """)
    assert u["before"] == 0, "con i lavori nessuna GET dello studio"
    assert u["sent"]["n"] == 1 and u["sent"]["method"] == "POST" and u["sent"]["headers"] == {}, "senza chiave: nessun header (niente preflight)"
    assert u["sent"]["q"] == {"kind": "holdout", **FIRST_QUERY}
    assert u["queued"]["text"] == "In coda: 1 calcolo prima del tuo…Annulla" and u["queued"]["phase"] == "In coda: 1 calcolo prima del tuo…"
    assert u["queued"]["button"] == "Annulla" and u["queued"]["label"] == "Annulla: Training e test"
    assert u["waiting"]["phase"] == "In attesa che finisca un altro studio…"
    assert u["c1"]["text"] == "Calcolo in corso da 3 s (massimo 120 s)…Annulla" and u["c1"]["phase"] == "Calcolo in corso"
    assert u["c2"]["text"] == "Calcolo in corso da 12 s (massimo 120 s)…Annulla"
    assert u["writes"] == 2, "la regione viva si riscrive solo quando cambia la fase (attesa, calcolo), non a ogni secondo"
    assert u["html"] == u["get"] and "scelto SMA 5/50 solo sul training" in text_of(u["html"])
    assert u["busy"] == "false" and u["stats"] == 1 and u["getCalls"] == 0


def test_job_progress_texts():
    got = run_js("""[jobText({ status: "queued", phase: "queued", queue_position: 0 }), jobText({ status: "queued", phase: "queued", queue_position: 3 }),
      jobText({ status: "queued", phase: "waiting", queue_position: 0 }),
      jobText({ status: "running", phase: "loading", progress: { done: 2, total: 6, unit: "simboli" } }),
      jobText({ status: "running", phase: "loading", progress: null }),
      jobText({ status: "running", phase: "computing", elapsed_seconds: 61.7, timeout_seconds: 120 }),
      jobText({ status: "running", phase: "computing", elapsed_seconds: null, timeout_seconds: 120 }),
      jobText({ status: "running", phase: "computing", elapsed_seconds: "<b>", timeout_seconds: "x" })]""")
    assert got == [["In coda: il tuo è il prossimo…", ""], ["In coda: 3 calcoli prima del tuo…", ""],
                   ["In attesa che finisca un altro studio…", ""], ["Caricamento dei dati…", " (2/6 simboli)"],
                   ["Caricamento dei dati…", ""], ["Calcolo in corso", " da 61 s (massimo 120 s)…"],
                   ["Calcolo in corso", " (massimo 120 s)…"], ["Calcolo in corso", "…"]]


def test_polling_slows_down_after_ten_seconds_and_progress_counts_symbols(page):
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual" }});
      await p.backtested(BT());
      p.el("multi-symbols").value = "SPY,QQQ"; await openBox(p, "study-multi");
      await jobsUp(p);
      const q = p.query("/api/jobs?");
      await p.respond("/api/jobs?", 202, {{ ...SUBMIT, kind: "multi", queue_position: 0 }});
      const first = p.timers().filter(t => t === 1000 || t === 2000);
      await poll(p, JOB({{ kind: "multi", status: "running", phase: "loading", progress: {{ done: 1, total: 2, unit: "simboli" }} }}));
      const loading = live(p, "study-multi");
      p.advance(11);
      await poll(p, JOB({{ kind: "multi", status: "running", phase: "loading", progress: {{ done: 2, total: 2, unit: "simboli" }} }}));
      return {{ q, first, loading, later: p.timers().filter(t => t === 1000 || t === 2000), text: live(p, "study-multi").text }};
    """)
    assert u["q"] == {"kind": "multi", **FIRST_QUERY, "symbols": "SPY,QQQ"}
    assert u["first"] == [1000] and u["later"] == [2000], "poll_after_seconds, poi ogni 2 s dopo 10 s"
    assert u["loading"]["text"] == "Caricamento dei dati… (1/2 simboli)Annulla" and u["loading"]["phase"] == "Caricamento dei dati…"
    assert u["text"] == "Caricamento dei dati… (2/2 simboli)Annulla"


def test_jobs_fall_back_to_the_get_on_old_servers_switched_off_or_protected_jobs(page):
    u = page(f"""
      {JOBS_JS}
      const out = {{}};
      for (const [name, statsStatus, postStatus] of [["s404", 404, null], ["s405", 405, null], ["off", 200, 404], ["p401", 200, 401], ["p403", 200, 403]]) {{
        const p = await loaded({{ jobs: "manual" }});
        await p.backtested(BT());
        await openBox(p, "study-signal");
        await p.respond("/api/jobs/stats", statsStatus, statsStatus === 200 ? STATS : {{ detail: "Not Found" }});
        if (postStatus) await p.respond("/api/jobs?", postStatus, {{ detail: "x" }});
        const get = p.open("/api/backtest/signal-study").length;
        await p.respond("/api/backtest/signal-study", 200, {json.dumps(SIGNAL)});
        // Un secondo studio: lo stato dei lavori si è letto una volta per server.
        await openBox(p, "study-mc");
        out[name] = {{ get, stats: p.sentTo("/api/jobs/stats"), posts: p.sentTo("/api/jobs?"), mcGet: p.open("/api/backtest/monte-carlo").length,
                      ok: p.el("study-signal-body").textContent.includes("passaggi") }};
      }}
      return out;
    """)
    for name in ("s404", "s405"):
        assert u[name] == {"get": 1, "stats": 1, "posts": 0, "mcGet": 1, "ok": True}, (name, u[name])
    assert u["off"] == {"get": 1, "stats": 1, "posts": 1, "mcGet": 1, "ok": True}, "spenti (404 della POST): poi solo GET"
    for name in ("p401", "p403"):
        assert u[name] == {"get": 1, "stats": 1, "posts": 1, "mcGet": 1, "ok": True}, (name, u[name])


def test_refused_key_is_remembered_until_the_key_changes(page):
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual" }});
      p.el("apikey").value = "sbagliata";
      await p.backtested(BT());
      await openBox(p, "study-signal");
      await jobsUp(p);
      await p.respond("/api/jobs?", 401, {{ detail: "API key mancante o non valida" }});
      await p.respond("/api/backtest/signal-study", 200, {json.dumps(SIGNAL)});
      await openBox(p, "study-mc");
      const sameKey = {{ posts: p.sentTo("/api/jobs?"), get: p.open("/api/backtest/monte-carlo").length }};
      await p.respond("/api/backtest/monte-carlo", 200, {json.dumps(MC)});
      // Chiave nuova: si riprova il lavoro (e con quella giusta passa).
      p.input("apikey", "giusta");
      await openBox(p, "study-holdout");
      const posts = p.sentTo("/api/jobs?"), headers = p.calls.filter(c => c.url.includes("/api/jobs?")).at(-1).opts.headers;
      return {{ sameKey, posts, headers, stats: p.sentTo("/api/jobs/stats") }};
    """)
    assert u["sameKey"] == {"posts": 1, "get": 1}, "stessa chiave rifiutata: nessuna seconda POST destinata al 401"
    assert u["posts"] == 2 and u["headers"] == {"X-API-Key": "giusta"} and u["stats"] == 1


def test_jobs_closed_without_the_server_key_fall_back_to_the_get(page):
    # JOBS_REQUIRE_API_KEY=true e CONTROL_API_KEY vuota: stats dice enabled ma la POST dà 503 senza Retry-After (I16).
    key_missing = ("Calcoli in background protetti da chiave (JOBS_REQUIRE_API_KEY=true), ma CONTROL_API_KEY non è "
                   "impostata sul server: lavori non disponibili, usa gli endpoint GET.")
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual" }});
      await p.backtested(BT());
      await openBox(p, "study-signal");
      await jobsUp(p);
      await p.respond("/api/jobs?", 503, {{ detail: {json.dumps(key_missing)} }});
      const get = p.open("/api/backtest/signal-study").length, timers = p.timers();
      await p.respond("/api/backtest/signal-study", 200, {json.dumps(SIGNAL)});
      await openBox(p, "study-mc");
      return {{ get, retry: timers.includes(5000), posts: p.sentTo("/api/jobs?"), mcGet: p.open("/api/backtest/monte-carlo").length,
               ok: p.el("study-signal-body").textContent.includes("passaggi") }};
    """)
    assert u == {"get": 1, "retry": False, "posts": 1, "mcGet": 1, "ok": True}, "subito la GET, e da lì solo GET su quel server"


def test_server_errors_of_a_job_are_shown_with_retry(page):
    garbled = "Il processo del calcolo è finito (codice 0) senza una risposta leggibile: errore interno dei calcoli in background."
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual" }});
      await p.backtested(BT());
      await openBox(p, "study-holdout");
      await jobsUp(p);
      await p.respond("/api/jobs?", 202, SUBMIT);
      await poll(p, JOB({{ status: "failed", phase: null, error: {{ status_code: 502, detail: {json.dumps(garbled)} }} }}));
      return p.el("study-holdout-body").textContent;
    """)
    assert u == f"Errore: {garbled} Riprova"


def test_static_site_never_asks_for_jobs(page):
    u = page("""
      const s = makePage({ staticSite: true, jobs: "manual" }); await s.settle();
      s.run("globalThis.__bt = " + JSON.stringify(BT()));
      s.run(`loadPython = async () => ({ py: { toPy: (x) => x }, json: { dumps: (x) => JSON.stringify(x) },
        api: { snapshot_name: () => { throw new Error("no"); }, backtest: () => __bt, costs: () => ({ rows: [], break_even_brackets: [] }) },
        index: { symbols: {} }, studies: { holdout: () => ({ candidates: [], note: "nel browser" }) } })`);
      s.el("bt-run").click(); await s.settle(); await s.settle();
      s.el("study-holdout").open = true; s.el("study-holdout").listeners.toggle.forEach(f => f({})); await s.settle();
      return { jobs: s.sentTo("/api/jobs"), text: s.el("study-holdout-body").textContent };
    """)
    assert u["jobs"] == 0 and "Nel browser." in u["text"]


def test_cancel_waits_for_the_final_state_and_moves_the_focus_to_retry(page):
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual" }});
      p.el("apikey").value = "k1";
      await p.backtested(BT());
      await openBox(p, "study-grid");
      await jobsUp(p);
      const postHeaders = p.calls.find(c => c.url.includes("/api/jobs?")).opts.headers;
      await p.respond("/api/jobs?", 202, {{ ...SUBMIT, kind: "grid" }});
      await poll(p, JOB({{ kind: "grid", status: "running", phase: "loading" }}));
      const button = p.el("study-grid-body").querySelector("button");
      button.focus(); button.click(); await p.settle();
      const cancel = p.calls.find(c => c.url.includes("/cancel"));
      const sentCancel = {{ url: cancel.url, method: cancel.opts.method, headers: cancel.opts.headers }};
      const during = live(p, "study-grid");
      const disabled = button.getAttribute("aria-disabled");
      // La cancel arriva mentre i dati si caricano: lo stato è ancora «running». La pagina non dice ancora «annullato».
      await p.respond("/cancel", 200, {{ id: "{JOB_ID}", status: "running", cancelled: true }});
      const after = live(p, "study-grid");
      const polled = p.open("/api/jobs/{JOB_ID}").length;
      await p.respond("/api/jobs/{JOB_ID}", 200, JOB({{ kind: "grid", status: "running", phase: "loading" }}));
      const still = live(p, "study-grid");
      await poll(p, JOB({{ kind: "grid", status: "cancelled", phase: null }}));
      const body = p.el("study-grid-body");
      return {{ postHeaders, sentCancel, during, disabled, after, polled, still, text: body.textContent,
               focus: p.run("document.activeElement && document.activeElement.textContent"),
               label: body.querySelector("button").attrs["aria-label"], busy: p.el("study-grid").getAttribute("aria-busy"),
               live: p.el("studies-live").textContent }};
    """)
    assert u["postHeaders"] == {"X-API-Key": "k1"}
    assert u["sentCancel"] == {"url": f"/api/jobs/{JOB_ID}/cancel", "method": "POST", "headers": {"X-API-Key": "k1"}}
    assert u["during"]["phase"] == "Annullamento in corso…" and u["disabled"] == "true"
    assert u["after"]["phase"] == "Annullamento in corso…" and "annullato" not in u["after"]["text"]
    assert u["polled"] == 1, "dopo la cancel la pagina chiede subito lo stato"
    assert u["still"]["phase"] == "Annullamento in corso…", "finché lo stato non è finale resta «annullamento in corso»"
    assert u["text"] == "Calcolo annullato. Riprova" and u["focus"] == "Riprova" and u["label"] == "Riprova: Griglia delle SMA"
    assert u["live"] == "Griglia delle SMA: Calcolo annullato.", "annunciato da una regione che resta nella pagina"
    assert u["busy"] == "false"


def test_cancel_that_arrives_too_late_shows_the_result(page):
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual" }});
      await p.backtested(BT());
      await openBox(p, "study-signal");
      await jobsUp(p);
      await p.respond("/api/jobs?", 202, {{ ...SUBMIT, kind: "signal-study" }});
      p.el("study-signal-body").querySelector("button").click(); await p.settle();
      await p.respond("/cancel", 200, {{ id: "{JOB_ID}", status: "done", cancelled: false }});
      await p.respond("/api/jobs/{JOB_ID}", 200, JOB({{ kind: "signal-study", status: "done", phase: null, result: {json.dumps(SIGNAL)} }}));
      return p.el("study-signal-body").textContent;
    """)
    assert "passaggi del segnale" in u


def test_a_new_backtest_cancels_the_superseded_job(page):
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual" }});
      await p.backtested(BT());
      await openBox(p, "study-holdout");
      await jobsUp(p);
      await p.respond("/api/jobs?", 202, SUBMIT);
      await poll(p, JOB({{ status: "running", phase: "computing", elapsed_seconds: 2 }}));
      p.el("bt-run").click(); await p.settle();
      const cancels = p.calls.filter(c => c.url.endsWith("/cancel")).map(c => [c.url, c.opts.method]);
      await p.respond("/cancel", 200, {{ id: "{JOB_ID}", status: "cancelled", cancelled: true }});
      await p.backtested(BT()); await p.settle();
      // Lo studio aperto riparte con un lavoro nuovo (lo stato dei lavori è già noto).
      return {{ cancels, posts: p.sentTo("/api/jobs?"), stats: p.sentTo("/api/jobs/stats"), polls: p.sentTo("/api/jobs/{JOB_ID}") }};
    """)
    assert u["cancels"] == [[f"/api/jobs/{JOB_ID}/cancel", "POST"]]
    assert u["posts"] == 2 and u["stats"] == 1
    assert u["polls"] == 2, "una interrogazione e la cancel: nessuna interrogazione del lavoro superato dopo la cancel"


def test_lost_job_busy_queue_and_failed_job(page):
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual" }});
      await p.backtested(BT());
      await openBox(p, "study-mc");
      await jobsUp(p);
      // Coda piena: 503 della POST, un solo nuovo tentativo dopo 5 s, come con la GET.
      await p.respond("/api/jobs?", 503, {{ detail: "Coda dei calcoli piena (uno in corso e 3 in attesa): riprova tra qualche secondo." }});
      const full = {{ text: p.el("study-mc-body").textContent, timers: p.timers() }};
      await p.fireTimersOf(5000);
      const again = p.open("/api/jobs?").length;
      await p.respond("/api/jobs?", 202, {{ ...SUBMIT, kind: "monte-carlo" }});
      // Il server ha perso il lavoro (riavvio): 404 sullo stato.
      await poll(p, {{ detail: "Calcolo sconosciuto o scaduto" }}, 404);
      const lost = {{ text: p.el("study-mc-body").textContent, button: p.el("study-mc-body").querySelector("button").textContent }};
      // «Riprova»: nuovo lavoro, che fallisce con il testo della GET (422 senza «Riprova»; 504 con «Riprova»).
      p.el("study-mc-body").querySelector("button").click(); await p.settle();
      await p.respond("/api/jobs?", 202, {{ ...SUBMIT, kind: "monte-carlo" }});
      await poll(p, JOB({{ kind: "monte-carlo", status: "failed", phase: null, error: {{ status_code: 504,
        detail: "Tempo scaduto: il calcolo ha superato 120 s ed è stato interrotto." }} }}));
      const timeout = p.el("study-mc-body").textContent;
      p.el("study-mc-body").querySelector("button").click(); await p.settle();
      await p.respond("/api/jobs?", 202, {{ ...SUBMIT, kind: "monte-carlo" }});
      await poll(p, JOB({{ kind: "monte-carlo", status: "cancelled", phase: null, error: {{ status_code: 410,
        detail: "Annullato: nessuno ha chiesto lo stato del calcolo per 120 s." }} }}));
      const abandoned = p.el("study-mc-body").textContent;
      p.el("study-mc-body").querySelector("button").click(); await p.settle();
      await p.respond("/api/jobs?", 202, {{ ...SUBMIT, kind: "monte-carlo" }});
      await poll(p, JOB({{ kind: "monte-carlo", status: "failed", phase: null, error: {{ status_code: 422, detail: "n deve essere tra 10 e 2000" }} }}));
      return {{ full, again, lost, timeout, abandoned, bad: p.el("study-mc-body").textContent, retry: !!p.el("study-mc-body").querySelector("button"),
               live: p.el("studies-live").textContent }};
    """)
    assert u["full"]["text"] == "Server occupato con un altro calcolo: nuovo tentativo tra 5 secondi…" and 5000 in u["full"]["timers"]
    assert u["again"] == 1
    assert u["lost"] == {"text": "Il server non ha più questo calcolo: si è riavviato, oppure il risultato è già stato tolto "
                                 "(resta 10 minuti e solo per gli ultimi 5 calcoli finiti). Rifallo con «Riprova». Riprova",
                         "button": "Riprova"}
    assert u["timeout"] == "Errore: Tempo scaduto: il calcolo ha superato 120 s ed è stato interrotto. Riprova"
    assert u["abandoned"] == "Errore: Annullato: nessuno ha chiesto lo stato del calcolo per 120 s. Riprova"
    assert u["live"].startswith("Monte Carlo sui trade: Errore: n deve essere tra 10 e 2000"), "anche gli errori si annunciano"
    assert u["bad"].startswith("Errore: n deve essere tra 10 e 2000") and not u["retry"]


def test_network_errors_while_polling_are_retried_before_giving_up(page):
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual" }});
      await p.backtested(BT());
      await openBox(p, "study-holdout");
      await jobsUp(p);
      await p.respond("/api/jobs?", 202, SUBMIT);
      await p.fireTimersOf(1000); await p.fail("/api/jobs/{JOB_ID}");
      const one = live(p, "study-holdout").text;
      await p.fireTimersOf(1000); await p.fail("/api/jobs/{JOB_ID}");
      await p.fireTimersOf(1000); await p.fail("/api/jobs/{JOB_ID}");
      return {{ one, last: p.el("study-holdout-body").textContent }};
    """)
    assert u["one"].startswith("In coda"), "un errore di rete isolato non ferma il calcolo"
    assert u["last"].startswith("API non raggiungibile") and u["last"].endswith("Riprova")


def test_job_stays_on_the_server_where_it_started(page):
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual", apis: [{{ url: "https://vm.test", name: "VM Oracle", sleeps: false }},
                                                        {{ url: "https://render.test", name: "Render", sleeps: true }}] }});
      await p.backtested(BT());
      await openBox(p, "study-holdout");
      await jobsUp(p);
      await p.respond("/api/jobs?", 202, SUBMIT);
      p.run("useServer(1)");
      await poll(p, JOB({{ status: "running", phase: "computing", elapsed_seconds: 1 }}));
      p.el("study-holdout-body").querySelector("button").click(); await p.settle();
      return p.calls.filter(c => c.url.includes("/api/jobs")).map(c => c.url.split("?")[0]);
    """)
    assert u == ["https://vm.test/api/jobs/stats", "https://vm.test/api/jobs", f"https://vm.test/api/jobs/{JOB_ID}",
                 f"https://vm.test/api/jobs/{JOB_ID}/cancel"]


def test_jobs_carry_only_the_study_parameters(page):
    # Motore a eventi, quantità fissa e dettaglio dei costi aperto: valgono solo per /api/backtest (kind=backtest),
    # mai nei lavori degli studi.
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual" }});
      await p.backtested(BT());
      p.change("bt-engine", "events"); p.el("bt-qty").value = "2";
      await p.userRun(BT({{}}, {{ costs_breakdown: null }}));
      p.el("bt-costs-more").click(); await p.settle();
      const bt = p.query("/api/backtest", -1);
      const out = {{ bt }};
      for (const [box, kind] of [["study-holdout", "holdout"], ["study-mc", "monte-carlo"], ["study-signal", "signal-study"],
                                 ["study-grid", "grid"], ["study-multi", "multi"]]) {{
        await openBox(p, box);
        if (kind === "holdout") await jobsUp(p);
        out[kind] = p.query("/api/jobs?");
        await p.respond("/api/jobs?", 202, {{ ...SUBMIT, kind }});
        await poll(p, JOB({{ kind, status: "failed", phase: null, error: {{ status_code: 500, detail: "x" }} }}));
      }}
      return out;
    """)
    assert {"engine", "trade_quantity", "costs_breakdown"} <= set(u["bt"])
    for kind in ("holdout", "monte-carlo", "signal-study", "grid", "multi"):
        q = u[kind]
        assert q["kind"] == kind and not {"engine", "trade_quantity", "costs_breakdown"} & set(q), (kind, q)
        assert {k: q[k] for k in FIRST_QUERY} == FIRST_QUERY


def test_job_error_details_and_labels_are_text_not_markup(page):
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ jobs: "manual" }});
      await p.backtested(BT());
      await openBox(p, "study-holdout");
      await jobsUp(p);
      await p.respond("/api/jobs?", 202, {{ ...SUBMIT, kind: "<img src=x onerror=alert(1)>" }});
      await poll(p, JOB({{ kind: "<b>k</b>", status: "running", phase: "loading", progress: {{ done: "<i>", total: 2, unit: "<s>" }} }}));
      const mid = p.el("study-holdout-body").innerHTML;
      await poll(p, JOB({{ status: "failed", phase: null, error: {{ status_code: 502, detail: "<img src=x onerror=alert(1)>" }} }}));
      return {{ mid, html: p.look().markup, text: p.el("study-holdout-body").textContent }};
    """)
    assert "<img" not in u["html"] and "<b>k" not in u["html"] and u["mid"] == ""
    assert "Errore: <img src=x onerror=alert(1)>" in u["text"], "il testo del server com'è, come testo"


def test_job_controls_fit_a_phone():
    assert re.search(r"@media \(max-width:480px\) \{[^@]*\.job-cancel \{[^}]*width:100%", HTML), "«Annulla» a tutta larghezza sul telefono"


# --------------------------------------------------------- Dati ripetibili (I17)
def test_same_data_button_sends_the_fingerprint_once(page):
    u = page(f"""
      {JOBS_JS}
      const p = await loaded({{ local: "real" }});
      await p.backtested({hb()});
      await p.userRun({hb()});
      const same = p.el("bt-same").hidden;
      // Il modulo cambia dopo il backtest: «Rifai con gli stessi dati» rifà la prova mostrata, non il modulo.
      p.input("bt-short", "7");
      p.el("bt-same").click(); await p.settle();
      const sameFocus = p.look().focus;
      const q = p.query("/api/backtest", -1);
      await p.respond("/api/backtest", 200, {hb()});
      const qc = p.query("/api/backtest/costs", -1);
      await p.respond("/api/backtest/costs", 200, {{ rows: [], break_even_brackets: [] }});
      const params = p.el("bt-params").textContent, short = p.el("bt-short").value;
      // Studi dopo una prova sugli stessi dati: il dataset va con loro (tranne «Più simboli», dove l'API lo rifiuta).
      await openBox(p, "study-holdout");
      const ho = p.query("/api/backtest/holdout");
      await p.respond("/api/backtest/holdout", 200, {json.dumps(HOLDOUT)});
      p.el("multi-symbols").value = "SPY,QQQ"; await openBox(p, "study-multi");
      const multi = p.query("/api/backtest/multi");
      // Il backtest dopo non porta più il dataset.
      p.el("bt-run").click(); await p.settle();
      const next = p.query("/api/backtest", -1);
      const saved = JSON.parse(p.localMap.get("{HKEY}"));
      return {{ same, sameFocus, q, qc, params, short, ho, multi, next, saved: saved.length }};
    """)
    assert u["same"] is False
    assert u["sameFocus"] == "bt-run", "il pulsante sparisce con il nuovo calcolo: il fuoco va su «Esegui backtest»"
    assert u["q"] == {**FIRST_QUERY, "dataset": SHA_A} and u["qc"] == {**FIRST_QUERY, "dataset": SHA_A}
    assert u["short"] == "20", "i parametri della prova rimessi nel modulo"
    assert "Stessi dati della prova scelta (impronta aaaaaaaa)." in u["params"]
    assert u["ho"] == {**FIRST_QUERY, "dataset": SHA_A}
    assert "dataset" not in u["multi"] and u["multi"]["symbols"] == "SPY,QQQ"
    assert u["next"] == FIRST_QUERY, "il backtest dopo non porta più il dataset"
    assert u["saved"] == 1, "la prova ripetuta (stessa impronta) sostituisce quella di prima nello storico"


def test_same_data_button_is_hidden_without_a_fingerprint(page):
    u = page("""
      const p = await loaded();
      await p.backtested(BT({}, { assumptions: { data_source: "mock" } }));
      return p.el("bt-same").hidden;
    """)
    assert u is True


def test_gone_dataset_shows_the_server_text_and_a_button_for_todays_data(page):
    gone = ("Dati con impronta aaaaaaaaaaaa… non disponibili per SPY 1d 2y: non sono fra quelli salvati e i dati di oggi sono "
            "diversi (…). Rifai il backtest senza dataset per usare i dati di oggi.")
    u = page(f"""
      const p = await loaded({{ local: "real" }});
      await p.backtested({hb()});
      p.el("bt-same").click(); await p.settle();
      await p.respond("/api/backtest", 404, {{ detail: {json.dumps(gone)} }});
      const shown = {{ params: p.el("bt-params").textContent, today: p.el("bt-today").hidden, focus: p.look().focus }};
      p.el("bt-today").click(); await p.settle();
      return {{ shown, q: p.query("/api/backtest", -1), hidden: p.el("bt-today").hidden, focus: p.look().focus }};
    """)
    assert u["shown"] == {"params": f"Errore: {gone}", "today": False, "focus": "bt-today"}
    assert u["q"] == FIRST_QUERY and u["hidden"] is True and u["focus"] == "bt-run"


def test_gone_dataset_of_a_backtest_not_started_by_a_click_does_not_move_the_focus(page):
    u = page(f"""
      const p = await loaded({{ local: "real" }});
      await p.backtested({hb()});
      p.run("nextDataset = '{SHA_A}'; backtest(false, false)"); await p.settle();
      p.el("bt-symbol").focus();
      await p.respond("/api/backtest", 404, {{ detail: "Dati con impronta …" }});
      return {{ focus: p.look().focus, today: p.el("bt-today").hidden }};
    """)
    assert u == {"focus": "bt-symbol", "today": False}


def test_history_redo_puts_the_parameters_back_and_uses_the_saved_fingerprint(page):
    stored = json.dumps([hist_entry(1, params={"short_window": 7, "long_window": 60, "fee_bps": 2.5, "stop_loss_pct": 5.0}),
                         hist_entry(2, assumptions={"dataset_sha256": None}, symbol="QQQ")])
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(stored)} }} }});
      await p.backtested(BT());
      {OPEN_HISTORY}
      const html = p.el("history-table").innerHTML;
      const redo = (id) => p.el("history-table").listeners.click.forEach(f => f({{ target: {{ closest: (sel) =>
        sel === "button[data-redo]" ? {{ dataset: {{ redo: id }} }} : null }} }}));
      redo("k1-x"); await p.settle();
      const form = p.form(), q = p.query("/api/backtest", -1), redoFocus = p.look().focus;
      await p.backtested({hb(short=7, long=60)});
      const older = JSON.parse(p.localMap.get("{HKEY}")).length;
      redo("k2-x"); await p.settle();
      return {{ html, form, q, older, redoFocus, q2: p.query("/api/backtest", -1) }};
    """)
    buttons = re.findall(r"<button [^>]*data-redo=[^>]*>[^<]*</button>", u["html"])
    assert len(buttons) == 2 and all('type="button"' in b and ">Rifai<" in b for b in buttons)
    assert 'aria-label="Rifai la prova delle' in buttons[0] and "sugli stessi dati" in buttons[0] and "sugli stessi dati" not in buttons[1]
    assert (u["form"]["short_window"], u["form"]["long_window"], u["form"]["fee_bps"], u["form"]["stop_loss_pct"]) == ("7", "60", "2,5", "5")
    assert u["q"]["dataset"] == SHA_A and u["q"]["short_window"] == "7" and u["q"]["fee_bps"] == "2.5" and u["q"]["stop_loss_pct"] == "5"
    assert u["older"] == 3, "la risposta ha parametri diversi dalle due voci salvate: una voce nuova"
    assert u["q2"]["symbol"] == "QQQ" and "dataset" not in u["q2"], "voce senza impronta: rifatta con i dati di oggi"
    assert u["redoFocus"] == "bt-run"


def test_history_redo_with_a_value_out_of_the_limits_leaves_the_focus_on_the_marked_field(page):
    stored = json.dumps([hist_entry(1, params={"fee_bps": 999.0})])
    u = page(f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(stored)} }} }});
      await p.backtested(BT());
      {OPEN_HISTORY}
      const before = p.sentTo("/api/backtest");
      p.el("history-table").listeners.click.forEach(f => f({{ target: {{ closest: (sel) =>
        sel === "button[data-redo]" ? {{ dataset: {{ redo: "k1-x" }} }} : null }} }}));
      await p.settle();
      return {{ focus: p.look().focus, invalid: p.invalid(), sent: p.sentTo("/api/backtest") - before,
               params: p.el("bt-params").textContent }};
    """)
    assert u["invalid"] == ["fee_bps"] and u["sent"] == 0 and u["params"].startswith("Errore: Commissione")
    assert u["focus"] == "bt-fee", "il fuoco della validazione vince su quello di «Rifai»"


def test_a_new_backtest_empties_the_studies_live_region(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      p.el("study-holdout").open = true; p.el("study-holdout").listeners.toggle.forEach(f => f({{}})); await p.settle();
      await p.respond("/api/backtest/holdout", 500, {{ detail: "guasto" }});
      const said = p.el("studies-live").textContent;
      p.el("bt-run").click(); await p.settle();
      return {{ said, after: p.el("studies-live").textContent }};
    """)
    assert u == {"said": "Training e test: Errore: guasto", "after": ""}


def test_static_gone_dataset_becomes_a_404_without_the_class_name(page):
    u = page("""
      const s = makePage({ staticSite: true }); await s.settle();
      s.run(`loadPython = async () => ({ py: { toPy: (x) => x }, json: { dumps: (x) => JSON.stringify(x) },
        api: { snapshot_name: () => { throw new Error("no"); },
               backtest: () => { throw new Error("Traceback (most recent call last):\\\\n  File x\\\\nweb.report.DatasetUnavailableError: Dati con impronta abc… non disponibili per SPY 1d 2y: …") },
               costs: () => { throw new Error("ValueError: dataset deve essere un'impronta SHA-256 di 64 caratteri esadecimali (0-9, a-f), ricevuto 'x'") } },
        index: { symbols: {} }, studies: null })`);
      return [await s.run(`staticGet("/api/backtest", new URLSearchParams({ symbol: "SPY", dataset: "${"a" * 64}" }))`),
              await s.run(`staticGet("/api/backtest/costs", new URLSearchParams({ symbol: "SPY", dataset: "x" }))`)];
    """)
    assert u[0] == {"ok": False, "status": 404, "body": {"detail": "Dati con impronta abc… non disponibili per SPY 1d 2y: …"}}
    assert u[1]["status"] == 422 and u[1]["body"]["detail"].startswith("dataset deve essere")


# ------------------------------------------------- Calendari e blocco per buchi recenti (I18)
@needs_node
def test_quality_text_with_calendar_and_block_reasons():
    got = run_js("""[
      qualityText({ ok: true, bars: 504, errors: [], warnings: [], calendar: { name: "XNYS", label: "NYSE/Nasdaq", holidays_through: 2027 } }),
      qualityText({ ok: true, bars: 50, errors: [], warnings: ["1 buchi nella serie"], calendar: { name: null, label: "regola generica", holidays_through: null } }),
      qualityText({ ok: true, bars: 50, errors: [], warnings: [], calendar: { name: "24/7", label: "Crypto 24/7", holidays_through: null } }),
      qualityText({ ok: true, bars: 50, errors: [], warnings: [], calendar: "x" }),
      qualityText({ ok: true, bars: 120, errors: [], warnings: ["2 buchi nella serie"], block_reasons: ["recent_gaps"],
        window: { recent_gaps: { window_minutes: 60, since: "2026-12-09T09:00:00", gaps: 2, last: { from: "2026-12-09T09:20:00", to: "2026-12-09T09:40:00" } } } }),
      qualityText({ ok: false, bars: 120, errors: ["1 candele con high < low"], warnings: [], block_reasons: ["candle_errors", "recent_gaps", "boh"],
        window: { recent_gaps: null } }),
      qualityText({ ok: true, bars: 120, errors: [], warnings: [], block_reasons: [], window: { recent_gaps: { gaps: 0 } } }),
      blockedSinceText("2026-12-09T08:15:00+00:00"), blockedSinceText(null), blockedSinceText("ieri")]""")
    assert got[0] == "nessun problema su 504 candele · calendario NYSE/Nasdaq, festività fino al 2027"
    assert got[1] == "avvisi: 1 buchi nella serie · regola generica"
    assert got[2] == "nessun problema su 50 candele · calendario Crypto 24/7"
    assert got[3] == "nessun problema su 50 candele", "un calendario che non è un oggetto si ignora"
    assert got[4] == ("avvisi: 2 buchi nella serie · nuovi BUY sospesi: buchi nelle candele dell'ultima ora "
                      "(2, ultimo da 2026-12-09 09:20 a 2026-12-09 09:40 UTC)")
    assert got[5] == ("errori: 1 candele con high < low (dati sbagliati) · nuovi BUY sospesi: candele con errori; "
                      "buchi nelle candele dell'ultima ora")
    assert got[6] == "nessun problema su 120 candele"
    assert got[7] == "2026-12-09 08:15 UTC" and got[8] is None and got[9] is None


def test_page_status_shows_the_calendar_the_block_and_since_when(page):
    q = {"ok": True, "bars": 120, "errors": [], "warnings": ["1 buchi nella serie"], "block_reasons": ["recent_gaps"],
         "blocked_since": "2026-12-09T08:15:00+00:00",
         "calendar": {"name": "XNYS", "label": "NYSE/<b>Nasdaq</b>", "holidays_through": 2027},
         "window": {"recent_gaps": {"window_minutes": 60, "since": "2026-12-09T09:00:00", "gaps": 1,
                                    "last": {"from": "<img src=x>", "to": "2026-12-09T09:40:00"}}}}
    u = page(f"""
      const p = await loaded({{}}, STATUS({{ data: {{ quality: {json.dumps(q)} }} }}));
      const a = await p.backtested(BT({{}}, {{ assumptions: {{ ...{json.dumps(ASSUMPTIONS)}, candle_quality: {{ ok: true, bars: 504, errors: [],
        warnings: [], calendar: {{ name: "XNYS", label: "NYSE/Nasdaq", holidays_through: 2027 }} }} }} }}));
      return {{ status: p.look().statusHtml, text: p.look().status, assumptions: a["bt-assumptions-body"].html }};
    """)
    t = html.unescape(u["text"])
    assert "Qualità candeleavvisi: 1 buchi nella serie · calendario NYSE/<b>Nasdaq</b>, festività fino al 2027 · nuovi BUY sospesi" in t
    assert "Nuovi BUY sospesi da2026-12-09 08:15 UTC" in t
    assert "<b>" not in u["status"] and "<img" not in u["status"]
    assert "calendario NYSE/Nasdaq, festività fino al 2027" in u["assumptions"]


def test_page_status_without_the_new_quality_keys_is_unchanged(page):
    u = page("""
      const p = await loaded({}, STATUS({ data: { quality: { ok: true, bars: 50, errors: [], warnings: [] } } }));
      return p.look().status;
    """)
    assert "Qualità candelenessun problema su 50 candele" in html.unescape(u) and "sospesi da" not in u


def test_studies_live_region_stays_in_the_page():
    tag = re.search(r'<div [^>]*id="studies-live"[^>]*>', HTML).group(0)
    assert 'role="status"' in tag and 'aria-live="polite"' in tag and "hidden" not in tag
    assert "studies-live" in function_body("studyError")


def test_new_buttons_are_in_the_page_once():
    for element_id in ("bt-same", "bt-today"):
        assert len(re.findall(rf'id="{element_id}"', HTML)) == 1
    assert re.search(r'<button id="bt-same" type="button" class="secondary"[^>]*hidden>Rifai con gli stessi dati</button>', HTML)
    assert re.search(r'<button id="bt-today" type="button" class="secondary"[^>]*hidden>Rifai con i dati di oggi</button>', HTML)


def test_the_two_smoke_scripts_share_the_same_data_check():
    blocks = []
    for name in ("smoke_dashboard.sh", "smoke_static.sh"):
        text = (ROOT / "tools" / name).read_text(encoding="utf-8")
        m = re.search(r"^# Dati ripetibili \(giro 7, voce 24, contratto I17\).*?^check_same_data\(\) \{.*?^\}\n", text, re.S | re.M)
        assert m, f"blocco dei dati ripetibili non trovato in {name}"
        blocks.append(m.group(0))
        assert re.search(r'^  check_same_data "\[\$W×\$H\]"', text, re.M), f"{name}: check_same_data non chiamato per finestra"
    assert blocks[0] == blocks[1]
    js_text = re.search(r"SAME_DATA_LOOK='(.*?)'\n", blocks[0], re.S).group(1)
    assert "'" not in js_text, "il JavaScript sta tra apici singoli in bash"
    for needle in ('"bt-same"', "button[data-redo]", "nextDataset", '"bt-today"', 'lastBq.get("dataset")', "candle_quality"):
        assert needle in js_text, needle


def test_smoke_scripts_cover_jobs_datasets_and_calendars():
    d = (ROOT / "tools" / "smoke_dashboard.sh").read_text(encoding="utf-8")
    s = (ROOT / "tools" / "smoke_static.sh").read_text(encoding="utf-8")
    # Server: conteggio delle POST /api/jobs (non più dei 503 delle GET), «Annulla» vero, bot che continua, CORS della POST.
    assert "window.__jobs" in d and "__s503" not in d
    assert 'ab click "#$box-body .job-cancel"' in d and "Calcolo annullato." in d and "/api/jobs/stats" in d
    assert "/api/bot/run-once" in d and "time_total" in d
    assert "Access-Control-Request-Headers: x-api-key" in d and "/api/jobs?kind=holdout" in d
    # Sito senza server: nessuna richiesta ai lavori e il calendario nel manifesto.
    assert 'getEntriesByType("resource")' in s and "/api/jobs" in s and "utils/market_calendar.py" in s


# ------------------------------------------------------------------ Giro 9 (voci 39 e 42)
# Dimensionamento per volatilità nel modulo del backtest (contratto I19), riquadro «Consenso tecnico» con /api/rating
# (contratto I20), riga del filtro del bot (status.rating_filter) e pivot sul grafico dei prezzi.
VOL = {**VALID, "engine": "events", "sizer": "volatility", "risk_pct": "0,5", "atr_mult": "3", "atr_window": "10"}
STATIC_INTRADAY_REASON = "senza server ci sono solo le candele giornaliere: 15m e 1h si calcolano con l'API"
PIVOTS = {"based_on": "2026-12-08", "high": 110, "low": 100, "close": 105,
          "classic": {"P": 105, "R1": 110, "R2": 115, "R3": 120, "S1": 100, "S2": 95, "S3": 90},
          "fibonacci": {"P": 105, "R1": 108.82, "R2": 111.18, "R3": 115, "S1": 101.18, "S2": 98.82, "S3": 95}}
# Risposte di /api/rating con la forma del contratto I20 (voti e gruppi accorciati).
RJS = """
const TF = (tf, extra = {}) => ({ available: true, interval: tf, period: { "15m": "1mo", "1h": "3mo", "1d": "2y" }[tf],
  data_source: "yahoo", data_warning: false,
  bar: tf === "1d" ? "2026-12-08T00:00:00" : tf === "1h" ? "2026-12-09T13:00:00" : "2026-12-09T14:30:00", close: 600.5,
  label: "strong_buy", label_text: "acquisto forte", score: 0.571429, buy: 14, sell: 2, neutral: 5, total: 21, missing: 0,
  groups: {}, votes: [], ...extra });
const PIVOTS = %s;
const RATING = (frames = {}, extra = {}) => ({ symbol: "SPY", evaluated_at: "2026-12-09T14:35:12", method: "21 indicatori",
  timeframes: { "15m": TF("15m"), "1h": TF("1h", { label: "buy", label_text: "acquisto", score: 0.333333, buy: 12, sell: 5, neutral: 4 }),
                "1d": TF("1d", { label: "sell", label_text: "vendita", score: -0.238095, buy: 4, sell: 9, neutral: 8 }), ...frames },
  pivots: PIVOTS, ...extra });
const STATIC_REASON = %s;
""" % (json.dumps(PIVOTS), json.dumps(STATIC_INTRADAY_REASON))
FILTER = {"mode": "not_sell", "timeframe": "1d", "last": None, "last_note": None, "error": None}


def r9(page, scenario: str):
    return page(RJS + scenario)


def rjs(expression: str):
    """run_js con le risposte di /api/rating di RJS a disposizione."""
    return run_js("(() => {" + RJS + " return " + expression + "; })()")


def test_round9_places_are_in_the_page_once_with_labels_and_roles():
    for element_id in ("bt-sizer", "bt-vol-fields", "bt-risk-pct", "bt-atr-mult", "bt-atr-window", "bt-sizer-help",
                       "bt-rating-note", "rating-card", "rating-title", "rating-meta", "rating-badges", "rating-details",
                       "rating-note", "rating-load", "price-pivots", "price-pivots-note"):
        assert HTML.count(f'id="{element_id}"') == 1, element_id
    for field in ("bt-sizer", "bt-risk-pct", "bt-atr-mult", "bt-atr-window", "price-pivots"):
        assert f'<label for="{field}"' in HTML, f"{field} senza label for"
    assert re.search(r'<div class="row" id="bt-vol-fields" hidden>', HTML), "campi del rischio fisso nascosti all'apertura"
    assert re.search(r'<section class="card" id="rating-card" aria-labelledby="rating-title">', HTML)
    assert re.search(r'<ul id="rating-badges"[^>]*role="list"', HTML)
    assert re.search(r'<div[^>]*id="rating-note"[^>]*role="status"[^>]*aria-live="polite"', HTML)
    assert 'value="1"' in re.search(r'<input id="bt-risk-pct"[^>]*>', HTML).group(0)
    assert 'value="2"' in re.search(r'<input id="bt-atr-mult"[^>]*>', HTML).group(0)
    assert 'value="14"' in re.search(r'<input id="bt-atr-window"[^>]*>', HTML).group(0)
    # Senza server /api/rating passa da Python nel browser (web/static_api.rating).
    assert '"/api/rating": "rating"' in function_body("staticGet")
    # Il motore e la quantità non vanno mai negli studi; neanche il dimensionamento.
    for k in ("sizer", "risk_pct", "atr_mult", "atr_window"):
        assert f'"{k}"' in re.search(r"const JOB_BACKTEST_ONLY = \[(.*?)\];", SCRIPT).group(1)


@needs_node
def test_volatility_fields_are_checked_like_the_api_only_with_the_fixed_risk():
    ok = run_js("checkValues(%s)" % json.dumps(VOL))
    assert ok["errors"] == []
    assert {k: ok["values"][k] for k in ("sizer", "risk_pct", "atr_mult", "atr_window")} == \
        {"sizer": "volatility", "risk_pct": "0.5", "atr_mult": "3", "atr_window": "10"}
    one = lambda **c: [(e["field"], e["text"]) for e in run_js("checkValues(%s)" % json.dumps({**VOL, **c}))["errors"]]
    for bad in ("0", "101", "abc", "", "-1", "1e1"):
        assert one(risk_pct=bad) == [("risk_pct", "Rischio per trade (%): scrivi un numero maggiore di 0 e al massimo 100.")], bad
    for bad in ("0", "100,5", "x"):
        assert one(atr_mult=bad) == [("atr_mult", "Stop teorico (× ATR): scrivi un numero maggiore di 0 e al massimo 100.")], bad
    for bad in ("0", "501", "2,5", "", "14.0"):
        assert one(atr_window=bad) == [("atr_window", "Finestra dell'ATR (candele): scrivi un numero intero tra 1 e 500.")], bad
    assert one(trade_quantity="2") == [("trade_quantity", "Quantità fissa: con «Rischio fisso per trade» non vale. Scrivi 0, "
                                                          "oppure scegli «Quota della cassa» in Dimensionamento.")]
    assert one(engine="vectorized") == [("sizer", "Rischio fisso per trade: vale solo con il motore a eventi. Scegli «A eventi» "
                                                  "in Motore del backtest, oppure «Quota della cassa» in Dimensionamento.")]
    # Con la quota della cassa i tre campi non contano (nascosti) e non entrano nei valori.
    pct = run_js("checkValues(%s)" % json.dumps({**VOL, "sizer": "percent", "risk_pct": "abc"}))
    assert pct["errors"] == [] and not {"sizer", "risk_pct", "atr_mult", "atr_window"} & set(pct["values"])


@needs_node
def test_bot_config_reads_the_volatility_sizer():
    status = {"symbol": "SPY", "params": {"short_window": 20, "long_window": 50, "position_size_pct": 100.0, "trade_quantity": 0,
                                          "sizer": "volatility", "risk_pct": 0.5, "atr_mult": 3, "atr_window": 10}}
    assert run_js("botConfig(%s)" % json.dumps(status)) == {"symbol": "SPY", "short_window": 20, "long_window": 50,
        "position_size_pct": 100, "sizer": "volatility", "risk_pct": 0.5, "atr_mult": 3, "atr_window": 10}
    # Quota o quantità fissa: nessuna chiave nuova (il modulo resta come per un bot di prima).
    for sizer in ("percent", "fixed", "boh", None):
        got = run_js("botConfig(%s)" % json.dumps({"symbol": "SPY", "params": {"sizer": sizer, "risk_pct": 0.5}}))
        assert got == {"symbol": "SPY"}, sizer
    # Numeri illeggibili: il sizer c'è, i numeri restano quelli del modulo.
    odd = run_js("botConfig(%s)" % json.dumps({"symbol": "SPY", "params": {"sizer": "volatility", "risk_pct": "1", "atr_window": None}}))
    assert odd == {"symbol": "SPY", "sizer": "volatility"}


VOL_SIZING = {"sizer": "volatility", "position_size_pct": 100.0, "trade_quantity": 0.0, "trade_quantity_modeled": True,
              "risk_pct": 1.0, "atr_mult": 2.0, "atr_window": 14,
              "rule": "quantità = cassa × risk_pct / 100 / (atr_mult × ATR di Wilder della candela del segnale), al massimo "
                      "position_size_pct% della cassa, per difetto a 6 decimali"}


@needs_node
def test_assumptions_say_the_fixed_risk_in_words():
    rows = run_js("assumptionRows(%s)" % json.dumps({"sizing": VOL_SIZING}))
    assert dict((r[0], r[2]) for r in rows)["sizing"] == ("rischio 1% della cassa per trade, stop teorico a 2 × ATR(14) della "
                                                         "candela del segnale, al massimo 100% della cassa")
    capped = run_js("assumptionRows(%s)" % json.dumps({"sizing": {**VOL_SIZING, "risk_pct": 0.5, "atr_mult": 2.5, "position_size_pct": 40}}))
    assert dict((r[0], r[2]) for r in capped)["sizing"] == ("rischio 0,5% della cassa per trade, stop teorico a 2,5 × ATR(14) della "
                                                           "candela del segnale, al massimo 40% della cassa")
    # Le forme di prima non cambiano (sizer in più compreso).
    old = run_js("assumptionRows(%s)" % json.dumps({"sizing": {"sizer": "percent", "position_size_pct": 40.0, "trade_quantity_modeled": False}}))
    assert dict((r[0], r[2]) for r in old)["sizing"] == \
        "40% della cassa a ogni acquisto; una quantità fissa (TRADE_QUANTITY) non è modellata in questo backtest"


@needs_node
def test_history_keeps_the_fixed_risk_only_when_it_was_used():
    body = {"symbol": "SPY", "interval": "1d", "period": "2y", "equity_curve": [],
            "metrics": {"params": {"short_window": 20, "long_window": 50, "position_size_pct": 100.0}},
            "assumptions": {"engine": "events", "sizing": {**VOL_SIZING, "risk_pct": 0.5, "atr_mult": 3, "atr_window": 10}}}
    p = run_js("historyEntry(%s, NOW, 'a-1').params" % json.dumps(body))
    assert {k: p.get(k) for k in ("sizer", "risk_pct", "atr_mult", "atr_window")} == \
        {"sizer": "volatility", "risk_pct": 0.5, "atr_mult": 3, "atr_window": 10}
    plain_body = {**body, "assumptions": {"engine": "vectorized", "sizing": {"sizer": "percent", "position_size_pct": 100.0}}}
    assert not {"sizer", "risk_pct", "atr_mult", "atr_window"} & set(run_js("historyEntry(%s, NOW, 'a-1').params" % json.dumps(plain_body)))
    # Dal browser (dati non fidati): un sizer sconosciuto o numeri non finiti non diventano un rischio fisso.
    entry = run_js("historyEntry(%s, NOW, 'a-1')" % json.dumps(body))
    for bad in ({"sizer": "<b>"}, {"risk_pct": "1"}, {"atr_window": None}):
        cleaned = run_js("cleanHistoryEntry(%s)" % json.dumps({**entry, "params": {**entry["params"], **bad}}))
        assert not {"sizer", "risk_pct", "atr_mult", "atr_window"} & set(cleaned["params"]), bad
    # La stessa prova con un rischio diverso è un'altra prova.
    other = {**entry, "params": {**entry["params"], "risk_pct": 1}}
    assert run_js("historyKey(%s) !== historyKey(%s)" % (json.dumps(entry), json.dumps(other))) is True


@needs_node
def test_rating_texts():
    assert run_js('[ratingBarText("2026-12-09T14:30:00", "15m"), ratingBarText("2026-12-09T13:00:00", "1h"), '
                  'ratingBarText("2026-12-08T00:00:00", "1d"), ratingBarText("2026-12-08", "1d"), ratingBarText("boh", "1d"), '
                  'ratingBarText(null, "15m")]') == ["09/12 14:30 UTC", "09/12 13:00 UTC", "08/12/2026", "08/12/2026", "—", "—"]
    f = lambda rf: run_js("ratingFilterText(%s)" % json.dumps(rf))
    assert run_js("ratingFilterText(undefined)") is None, "stato di prima: nessuna riga"
    assert f(None) == "spento (RATING_FILTER=off)"
    assert f(FILTER) == "acceso: nuovi BUY solo se il consenso 1d non è «vendita» né «vendita forte» (RATING_FILTER=not_sell)"
    assert f({**FILTER, "mode": "buy"}) == "acceso: nuovi BUY solo con consenso 1d «acquisto» o «acquisto forte» (RATING_FILTER=buy)"
    last = {"label": "sell", "label_text": "vendita", "score": -0.238095, "bar": "2026-12-08T00:00:00", "data_source": "yahoo",
            "checked_at": "2026-12-09T14:00:00"}
    assert f({**FILTER, "last": last}) == ("acceso: nuovi BUY solo se il consenso 1d non è «vendita» né «vendita forte» "
                                           "(RATING_FILTER=not_sell); ultimo consenso «vendita» (saldo -0,238, candela del 08/12/2026)")
    assert f({**FILTER, "error": "dati di ripiego"}).endswith("; consenso non disponibile: dati di ripiego")


@needs_node
def test_rating_view_has_a_text_badge_and_a_detail_line_per_timeframe():
    v = rjs("ratingView(RATING(), false)")
    assert [b["text"] for b in v["badges"]] == ["15m · acquisto forte", "1h · acquisto", "1d · vendita"]
    assert [b["kind"] for b in v["badges"]] == ["buy", "buy", "sell"]
    assert v["details"] == ["15m: 14 compra · 2 vende · 5 neutri · saldo +0,571 · candela chiusa 09/12 14:30 UTC",
                            "1h: 12 compra · 5 vende · 4 neutri · saldo +0,333 · candela chiusa 09/12 13:00 UTC",
                            "1d: 4 compra · 9 vende · 8 neutri · saldo -0,238 · candela chiusa 08/12/2026"]
    odd = rjs("""ratingView(RATING({ "15m": { available: false, interval: "15m", reason: "dati non disponibili: HTTPError: 429" },
      "1h": TF("1h", { label: null, label_text: "dati insufficienti", score: null, buy: 3, sell: 1, neutral: 2, total: 6, missing: 15,
                       reason: "dati insufficienti: 6 indicatori calcolabili su 21, ne servono almeno 8" }),
      "1d": TF("1d", { label: "neutral", label_text: "neutro", score: 0, buy: 5, sell: 5, neutral: 10, total: 20, missing: 1,
                       data_source: "mock", data_warning: true }) }), false)""")
    assert [b["text"] for b in odd["badges"]] == ["15m · non disponibile", "1h · dati insufficienti", "1d · neutro"]
    assert [b["kind"] for b in odd["badges"]] == ["none", "none", "neutral"]
    assert odd["details"] == ["15m: dati non disponibili: HTTPError: 429",
                              "1h: dati insufficienti: 6 indicatori calcolabili su 21, ne servono almeno 8",
                              "1d: 5 compra · 5 vende · 10 neutri · saldo 0,000 · candela chiusa 08/12/2026 · 1 non calcolabile · dati simulati"]
    # Senza server: 15m e 1h solo con il server; prima di Python il giornaliero è da calcolare.
    s = rjs("""ratingView(RATING({ "15m": { available: false, interval: "15m", reason: STATIC_REASON },
                                              "1h": { available: false, interval: "1h", reason: STATIC_REASON } }), true)""")
    assert [b["text"] for b in s["badges"]] == ["15m · solo con il server", "1h · solo con il server", "1d · vendita"]
    assert s["details"][:2] == ["15m: " + STATIC_INTRADAY_REASON, "1h: " + STATIC_INTRADAY_REASON]
    placeholder = run_js("ratingView(null, true)")
    assert [b["text"] for b in placeholder["badges"]] == ["15m · solo con il server", "1h · solo con il server", "1d · da calcolare"]
    assert placeholder["details"][-1] == ("1d: si calcola con Python nel browser: premi «Calcola il consenso giornaliero (carica "
                                          "Python)» oppure esegui un backtest.")
    # Una risposta senza timeframe leggibili non rompe nulla: nessun badge.
    assert run_js('ratingView({ timeframes: "x" }, false).badges') == []


@needs_node
def test_pivot_lines_and_legend():
    lines = run_js("pivotLines(%s, 'classic')" % json.dumps(PIVOTS))
    assert lines == [{"title": "R3", "price": 120}, {"title": "R2", "price": 115}, {"title": "R1", "price": 110},
                     {"title": "P", "price": 105}, {"title": "S1", "price": 100}, {"title": "S2", "price": 95},
                     {"title": "S3", "price": 90}]
    assert [x["price"] for x in run_js("pivotLines(%s, 'fibonacci')" % json.dumps(PIVOTS))] == [115, 111.18, 108.82, 105, 101.18, 98.82, 95]
    assert run_js("pivotLines(%s, 'none')" % json.dumps(PIVOTS)) == []
    broken = {**PIVOTS, "classic": {**PIVOTS["classic"], "R2": None}}
    assert run_js("[pivotLines(%s, 'classic'), pivotLines(null, 'classic')]" % json.dumps(broken)) == [[], []]
    assert run_js("pivotLegend(%s, 'classic')" % json.dumps(PIVOTS)) == (
        "Pivot classici dalla candela giornaliera del 08/12/2026 (H 110, L 100, C 105): linee tratteggiate, dall'alto R3, R2, R1, P, S1, S2, S3.")
    assert run_js("pivotLegend(%s, 'fibonacci')" % json.dumps(PIVOTS)).startswith("Pivot di Fibonacci dalla candela giornaliera del 08/12/2026")
    assert run_js("pivotLegend(%s, 'none')" % json.dumps(PIVOTS)) == ""


VOL_QUERY = {**FIRST_QUERY, "engine": "events", "trade_quantity": "0", "sizer": "volatility", "risk_pct": "0.5", "atr_mult": "3",
             "atr_window": "10"}


def test_page_fixed_risk_shows_its_fields_moves_to_events_and_goes_only_to_the_backtest(page):
    u = page("""
      const p = await loaded();
      await p.backtested(BT());
      const hidden0 = p.el("bt-vol-fields").hidden;
      p.change("bt-sizer", "volatility");
      const shown = { fields: p.el("bt-vol-fields").hidden, engine: p.el("bt-engine").value };
      p.el("bt-risk-pct").value = "0,5"; p.el("bt-atr-mult").value = "3"; p.el("bt-atr-window").value = "10";
      p.el("bt-run").click(); await p.settle();
      const sent = p.query("/api/backtest?");
      await p.respond("/api/backtest", 200, BT());
      const costs = p.query("/api/backtest/costs");
      p.change("bt-sizer", "percent");
      return { hidden0, shown, sent, costs, back: p.el("bt-vol-fields").hidden };
    """)
    assert u["hidden0"] is True and u["shown"] == {"fields": False, "engine": "events"}
    assert u["sent"] == VOL_QUERY
    assert u["costs"] == FIRST_QUERY, "costi e studi restano vettorizzati, senza dimensionamento"
    assert u["back"] is True


def test_page_wrong_fixed_risk_is_not_sent_and_says_why(page):
    u = page("""
      const p = await loaded();
      await p.backtested(BT());
      p.el("bt-advanced").open = false;
      p.change("bt-sizer", "volatility"); p.el("bt-atr-window").value = "2,5";
      const before = p.sentTo("/api/backtest");
      p.el("bt-run").click(); await p.settle();
      return { ...p.bt(), sent: p.sentTo("/api/backtest") - before, bad: p.el("bt-atr-window").getAttribute("aria-invalid"),
               focus: p.look().focus, advanced: p.el("bt-advanced").open };
    """)
    assert u["sent"] == 0 and u["bad"] == "true" and u["focus"] == "bt-atr-window" and u["advanced"] is True
    assert u["bt-params"]["text"] == "Errore: Finestra dell'ATR (candele): scrivi un numero intero tra 1 e 500."


def test_page_use_bot_config_loads_the_fixed_risk_of_the_bot(page):
    u = page("""
      const status = STATUS({ params: { short_window: 20, long_window: 50, fee_bps: 5, position_size_pct: 100, trade_quantity: 0,
                                        sizer: "volatility", risk_pct: 0.5, atr_mult: 3, atr_window: 10 } });
      const p = await loaded(undefined, status);
      await p.backtested(BT());
      p.el("bt-bot").click(); await p.settle();
      const q = p.query("/api/backtest?");
      return { q, sizer: p.el("bt-sizer").value, risk: p.el("bt-risk-pct").value, fields: p.el("bt-vol-fields").hidden,
               engine: p.el("bt-engine").value, note: p.el("bt-bot-note").textContent };
    """)
    assert u["sizer"] == "volatility" and u["risk"] == "0,5" and u["fields"] is False and u["engine"] == "events"
    assert u["q"] == {**VOL_QUERY, "fee_bps": "5"}
    assert "Il bot usa il rischio fisso per trade (rischio 0,5% della cassa, stop teorico a 3 × ATR(10)): il backtest usa il motore a eventi." in u["note"]


def test_page_use_bot_config_without_fixed_risk_goes_back_to_the_cash_share(page):
    u = page("""
      const p = await loaded();
      await p.backtested(BT());
      p.change("bt-sizer", "volatility");
      p.el("bt-bot").click(); await p.settle();
      return { q: p.query("/api/backtest?"), sizer: p.el("bt-sizer").value, fields: p.el("bt-vol-fields").hidden };
    """)
    assert u["sizer"] == "percent" and u["fields"] is True and "sizer" not in u["q"]


def test_page_fixed_risk_answer_says_how_it_bought_and_the_bot_filter_is_not_simulated(page):
    vol, plain_ = page("""
      const out = [];
      for (const rf of [%s, undefined]) {
        const p = await loaded(undefined, rf === undefined ? STATUS() : STATUS({ rating_filter: rf }));
        const body = BT({ engine: "events", sizing: "volatility", volatility_sizing: { risk_pct: 1, atr_mult: 2, atr_window: 14 },
                          position_size_pct: 100 }, { assumptions: { engine: "events", sizing: %s }, skipped_total: 3, rejected_total: 0 });
        await p.backtested(body);
        out.push({ engine: p.el("bt-engine-used").textContent, rating: p.el("bt-rating-note").textContent,
                   ratingHidden: p.el("bt-rating-note").hidden, assumptions: p.el("bt-assumptions-body").textContent });
      }
      return out;
    """ % (json.dumps(FILTER), json.dumps(VOL_SIZING)))
    assert vol["engine"] == ("Motore a eventi: ordini veri del PaperBroker, rischio fisso per trade (rischio 1% della cassa, stop "
                             "teorico a 2 × ATR(14)), al massimo 100% della cassa; ordini rifiutati 0, saltati 3. La sensibilità ai "
                             "costi resta del motore vettorizzato.")
    assert "rischio 1% della cassa per trade, stop teorico a 2 × ATR(14) della candela del segnale, al massimo 100% della cassa" in vol["assumptions"]
    assert vol["ratingHidden"] is False and vol["rating"] == ("Il bot ha il filtro del consenso tecnico acceso (RATING_FILTER=not_sell): "
                                                             "il filtro del consenso del bot non è simulato nel backtest.")
    assert plain_["ratingHidden"] is True and plain_["rating"] == ""


def test_page_redo_puts_the_fixed_risk_back(page):
    sha = "ab" * 32
    u = page("""
      const p = await loaded();
      const body = BT({ engine: "events" }, { assumptions: { engine: "events", dataset_sha256: "%s",
                        sizing: { ...%s, risk_pct: 0.5, atr_mult: 3, atr_window: 10 } } });
      await p.backtested(body);
      p.change("bt-sizer", "percent"); p.change("bt-engine", "vectorized");
      p.el("bt-same").click(); await p.settle();
      return { q: p.query("/api/backtest?"), sizer: p.el("bt-sizer").value, fields: p.el("bt-vol-fields").hidden,
               risk: p.el("bt-risk-pct").value, window: p.el("bt-atr-window").value };
    """ % (sha, json.dumps(VOL_SIZING)))
    assert u["sizer"] == "volatility" and u["fields"] is False and u["risk"] == "0,5" and u["window"] == "10"
    assert u["q"] == {**VOL_QUERY, "dataset": sha}


def test_page_rating_card_draws_text_badges_and_reloads_every_five_minutes(page):
    u = r9(page, """
      const p = await loaded({ rating: "manual" });
      const q = p.query("/api/rating");
      await p.respond("/api/rating", 200, RATING());
      const first = { badges: p.el("rating-badges").innerHTML, details: p.el("rating-details").textContent,
                      meta: p.el("rating-meta").textContent, note: p.el("rating-note").textContent, load: p.el("rating-load").hidden };
      await p.tick(); const early = p.sentTo("/api/rating");
      p.advance(301); await p.tick(); const late = p.sentTo("/api/rating");
      return { q, first, early, late };
    """)
    assert u["q"] == {}, "sul server simbolo e timeframe predefiniti: quelli del bot, tutti e tre"
    items = re.findall(r'<li role="listitem"[^>]*>(.*?)</li>', u["first"]["badges"])
    assert [text_of(i).strip() for i in items] == ["15m · acquisto forte", "1h · acquisto", "1d · vendita"]
    assert "12 compra · 5 vende · 4 neutri · saldo +0,333 · candela chiusa 09/12 13:00 UTC" in u["first"]["details"]
    assert u["first"]["meta"].startswith("SPY · calcolato ") and u["first"]["note"] == "" and u["first"]["load"] is True
    assert u["early"] == 1 and u["late"] == 2


def test_page_rating_errors_have_a_retry_and_404_does_not(page):
    u = r9(page, """
      const p = await loaded({ rating: "manual" });
      await p.respond("/api/rating", 500, { detail: "guasto" });
      const note = p.el("rating-note"), b = note.querySelector("button");
      const err = { text: note.textContent, button: b ? b.textContent : null, badges: p.el("rating-badges").textContent };
      b.click(); await p.settle();
      const sent = p.sentTo("/api/rating");
      await p.respond("/api/rating", 200, RATING());
      const ok = { text: note.textContent, hidden: note.hidden, button: !!note.querySelector("button"), focus: p.look().focus };
      const q = await loaded({ rating: "manual" });
      await q.respond("/api/rating", 404, { detail: "Not Found" });
      const gone = { text: q.el("rating-note").textContent, button: !!q.el("rating-note").querySelector("button") };
      return { err, sent, ok, gone };
    """)
    assert u["err"]["text"].startswith("Consenso tecnico: caricamento non riuscito (errore 500: guasto).")
    assert u["err"]["button"] == "Riprova" and u["sent"] == 2
    assert u["ok"] == {"text": "", "hidden": True, "button": False, "focus": "rating-badges"}
    assert u["gone"] == {"text": "Consenso tecnico non disponibile: questo server non ha /api/rating.", "button": False}


def test_page_rating_fields_are_never_markup(page):
    u = r9(page, """
      const p = await loaded({ rating: "manual" });
      const evil = "<img src=x onerror=alert(1)>";
      await p.respond("/api/rating", 200, RATING({ "1d": TF("1d", { label_text: evil, bar: evil, reason: evil }),
        "15m": { available: false, interval: "15m", reason: evil } }, { symbol: evil }));
      return p.look().markup;
    """)
    assert "<img" not in u and "&lt;img" in u


def test_page_static_rating_waits_for_python_or_the_button(page):
    u = r9(page, """
      const s = makePage({ staticSite: true });
      await s.settle();
      await s.respond("state/status.json", 200, STATUS({ symbol: "QQQ" }));
      await s.respond("state/logs.json", 200, LOGS());
      const before = { badges: s.el("rating-badges").textContent, load: s.el("rating-load").hidden, api: s.sentTo("/api/") };
      let got = null;
      s.ctx.__rating = (params) => { got = params; return RATING({ "15m": { available: false, interval: "15m", reason: STATIC_REASON },
                                                                   "1h": { available: false, interval: "1h", reason: STATIC_REASON } }); };
      s.run(`loadPython = async () => { pyLoaded = true; return { py: { toPy: (x) => x }, json: { dumps: (x) => JSON.stringify(x) },
        api: { snapshot_name: () => { throw new Error("no"); }, rating: (params) => __rating(params) }, index: { symbols: {} } }; }`);
      s.el("rating-load").click(); await s.settle();
      const after = { badges: [...s.el("rating-badges").innerHTML.matchAll(/<li role="listitem"[^>]*>(.*?)<\\/li>/g)].map(m => m[1].replace(/<[^>]*>/g, "")),
                      load: s.el("rating-load").hidden, got };
      return { before, after };
    """)
    assert "15m · solo con il server" in u["before"]["badges"] and "1d · da calcolare" in u["before"]["badges"]
    assert u["before"]["load"] is False and u["before"]["api"] == 0
    assert u["after"]["badges"] == ["15m · solo con il server", "1h · solo con il server", "1d · vendita"]
    assert u["after"]["load"] is True and u["after"]["got"] == {"symbol": "QQQ"}


def test_page_static_rating_is_computed_by_itself_once_python_is_there(page):
    u = r9(page, """
      const s = makePage({ staticSite: true });
      await s.settle();
      await s.respond("state/status.json", 200, STATUS());
      s.ctx.__rating = () => RATING();
      s.run(`pyReady = Promise.resolve({ py: { toPy: (x) => x }, json: { dumps: (x) => JSON.stringify(x) },
        api: { snapshot_name: () => { throw new Error("no"); }, rating: (p) => __rating(p) }, index: { symbols: {} } }); pyLoaded = true;`);
      await s.tick();
      return s.el("rating-badges").textContent;
    """)
    assert "1d · vendita" in u


def test_page_status_says_the_bot_rating_filter(page):
    u = page("""
      const out = [];
      for (const extra of [{ rating_filter: %s }, { rating_filter: null }, {}]) {
        const p = await loaded(undefined, STATUS(extra));
        out.push(p.look().status);
      }
      return out;
    """ % json.dumps({**FILTER, "error": "dati di ripiego"}))
    assert "Filtro del consenso" in u[0] and "RATING_FILTER=not_sell" in u[0] and "consenso non disponibile: dati di ripiego" in u[0]
    assert "Filtro del consensospento (RATING_FILTER=off)" in u[1]
    assert "Filtro del consenso" not in u[2], "stato di un bot di prima: nessuna riga"


PIVOT_SCENARIO = """
  const curve = BT().equity_curve.concat([{ date: "2025-03-07", equity: 9900, benchmark: 9990, in_market: 0 }]);
  const withBars = () => BT({}, { equity_curve: curve, bars: BARS(curve) });
  const p = await loaded(%s);
  await p.backtested(withBars());                        // il backtest dell'apertura disegna il grafico dei prezzi
"""


def test_page_pivots_are_dashed_price_lines_with_a_legend_and_a_choice(page):
    u = r9(page, PIVOT_SCENARIO % "" + """
      const q = p.query("/api/rating");
      await p.respond("/api/rating", 200, RATING());
      const classic = { lines: p.lwc().priceLines, legend: p.el("price-pivots-note").textContent, hidden: p.el("price-pivots-note").hidden };
      p.change("price-pivots", "fibonacci");
      const fib = { lines: p.lwc().priceLines, legend: p.el("price-pivots-note").textContent };
      p.change("price-pivots", "none");
      const none = { lines: p.lwc().priceLines, hidden: p.el("price-pivots-note").hidden };
      const sent = p.sentTo("/api/rating");
      p.change("price-pivots", "classic");
      const again = p.lwc().priceLines.length;
      p.el("bt-run").click(); await p.settle();
      return { q, classic, fib, none, again, sent, left: p.pivotLinesLeft(), select: p.el("price-pivots").value };
    """)
    assert u["q"] == {"symbol": "SPY", "timeframes": "1d"}
    lines = u["classic"]["lines"]
    assert [(x["title"], x["price"]) for x in lines] == [("R3", 120), ("R2", 115), ("R1", 110), ("P", 105), ("S1", 100), ("S2", 95), ("S3", 90)]
    assert all(x["lineStyle"] == 2 and x["lineWidth"] == 1 and x["axisLabelVisible"] is True for x in lines)
    assert u["classic"]["hidden"] is False and u["classic"]["legend"].startswith(
        "Pivot classici dalla candela giornaliera del 08/12/2026 (H 110, L 100, C 105)")
    assert [x["price"] for x in u["fib"]["lines"]] == [115, 111.18, 108.82, 105, 101.18, 98.82, 95]
    assert u["fib"]["legend"].startswith("Pivot di Fibonacci")
    assert u["none"] == {"lines": [], "hidden": True}
    assert u["again"] == 7
    assert u["sent"] == 2, "cambiare la scelta non scarica di nuovo"
    assert u["left"][0] == 0, "clearPriceChart toglie le linee prima di togliere il grafico"
    assert u["select"] == "classic"


def test_page_pivots_on_a_phone_have_no_titles_or_axis_labels(page):
    u = r9(page, PIVOT_SCENARIO % "{ wide: false }" + """
      await p.respond("/api/rating", 200, RATING());
      return p.lwc().priceLines;
    """)
    assert len(u) == 7 and all(x["title"] == "" and x["axisLabelVisible"] is False for x in u)


def test_page_pivots_of_an_old_backtest_or_missing_are_not_drawn(page):
    u = r9(page, PIVOT_SCENARIO % "" + """
      p.el("bt-run").click(); await p.settle();                  // nuovo backtest prima della risposta dei pivot
      await p.respond("/api/rating", 200, RATING());             // risposta del vecchio: si scarta
      const stale = { made: p.lwc().live, left: p.pivotLinesLeft() };
      await p.backtested(withBars());
      await p.respond("/api/rating", 200, RATING({ "1d": { available: false, interval: "1d", reason: "dati non disponibili: HTTPError: 429" } }, { pivots: null }));
      const missing = { lines: p.lwc().priceLines, note: p.el("price-pivots-note").textContent };
      return { stale, missing };
    """)
    assert all(n == 0 for n in u["stale"]["left"])
    assert u["missing"]["lines"] == [] and u["missing"]["note"] == "Pivot non disponibili: dati non disponibili: HTTPError: 429."


def test_smoke_scripts_cover_round9():
    dash = (ROOT / "tools" / "smoke_dashboard.sh").read_text(encoding="utf-8")
    static = (ROOT / "tools" / "smoke_static.sh").read_text(encoding="utf-8")
    for needle in ("rating-badges", "price-pivots", "bt-sizer", "rischio 1% della cassa per trade", "scrollWidth"):
        assert needle in dash, needle
    for needle in ("rating-badges", "solo con il server", "rating-load", "price-pivots"):
        assert needle in static, needle


def test_page_use_bot_config_with_percent_or_fixed_sizer_works_as_before(page):
    # Lo stato del bot del giro 9 ha sempre params.sizer (percent, fixed o volatility) con i numeri del rischio: con percent e
    # fixed la pagina fa ciò che faceva prima (vettorizzato con la quota; a eventi con la quantità fissa).
    u = page("""
      const out = {};
      for (const [sizer, qty] of [["percent", 0], ["fixed", 3]]) {
        const p = await loaded(undefined, STATUS({ params: { short_window: 20, long_window: 50, fee_bps: 5, position_size_pct: 100,
          trade_quantity: qty, sizer, risk_pct: 1, atr_mult: 2, atr_window: 14 } }));
        await p.backtested(BT());
        p.el("bt-bot").click(); await p.settle();
        out[sizer] = { q: p.query("/api/backtest?"), sizer: p.el("bt-sizer").value, engine: p.el("bt-engine").value,
                       fields: p.el("bt-vol-fields").hidden };
      }
      return out;
    """)
    assert u["percent"] == {"q": FIRST_QUERY, "sizer": "percent", "engine": "vectorized", "fields": True}
    assert u["fixed"] == {"q": {**FIRST_QUERY, "engine": "events", "trade_quantity": "3", "sizer": "fixed"}, "sizer": "percent",
                          "engine": "events", "fields": True}


def test_static_get_sends_rating_to_static_api_rating(page):
    u = page("""
      const s = makePage({ staticSite: true }); await s.settle();
      s.ctx.__mode = "ok";
      s.run(`loadPython = async () => ({ py: { toPy: (x) => x }, json: { dumps: (x) => JSON.stringify(x) },
        api: { snapshot_name: (sym) => sym + ".csv",
               rating: (p, csv) => { if (__mode === "bad") throw new Error("ValueError: timeframes deve contenere solo 15m, 1h e 1d separati da virgola, ricevuto 'x'");
                                     return { got: p, csv }; } },
        index: { symbols: {} } })`);   // nessuno snapshot pubblicato: csv null, come per il backtest
      const ok = await s.run(`staticGet("/api/rating", new URLSearchParams({ symbol: "SPY", timeframes: "1d" }))`);
      s.ctx.__mode = "bad";
      const bad = await s.run(`staticGet("/api/rating", new URLSearchParams({ timeframes: "x" }))`);
      return { ok, bad };
    """)
    assert u["ok"]["ok"] is True and u["ok"]["status"] == 200
    assert u["ok"]["body"] == {"got": {"symbol": "SPY", "timeframes": "1d"}, "csv": None}, "parametri passati come arrivano"
    assert u["bad"] == {"ok": False, "status": 422,
                        "body": {"detail": "timeframes deve contenere solo 15m, 1h e 1d separati da virgola, ricevuto 'x'"}}


# ------------------------------------------- Giro 9, correzioni del contratto I20 (c8ccc02)
BUSY = "Consenso tecnico occupato: già 2 richieste in corso (ognuna scarica fino a tre serie). Riprova tra qualche secondo."


def test_static_rating_passes_the_snapshot_time_as_fetched_at(page):
    # Senza server l'ultima candela giornaliera è chiusa solo se lo dice l'ora dello snapshot (data/index.json →
    # symbols[SIMBOLO].updated_at): la pagina la passa a static_api.rating come fetched_at; senza snapshot o senza ora, None.
    u = page("""
      const out = {};
      const index = { symbols: { SPY: { file: "SPY.csv", last: "2026-12-08", updated_at: "2026-12-09T06:12:00+00:00" },
                                 QQQ: { file: "QQQ.csv", last: "2026-12-08" } } };
      for (const sym of ["SPY", "QQQ", "BTC-USD"]) {
        const s = makePage({ staticSite: true }); await s.settle();
        s.ctx.__index = index;
        s.run(`csvCache["SPY.csv"] = "date,open,high,low,close,volume\\\\n"; csvCache["QQQ.csv"] = "date,open,high,low,close,volume\\\\n";
          loadPython = async () => ({ py: { toPy: (x) => x }, json: { dumps: (x) => JSON.stringify(x) },
            api: { snapshot_name: (sym) => sym + ".csv", rating: (p, csv, now, fetched) => ({ p, csv: csv !== null, now: now ?? null, fetched: fetched ?? null }) },
            index: __index })`);
        out[sym] = (await s.run(`staticGet("/api/rating", new URLSearchParams({ symbol: "${sym}" }))`)).body;
      }
      return out;
    """)
    assert u["SPY"] == {"p": {"symbol": "SPY"}, "csv": True, "now": None, "fetched": "2026-12-09T06:12:00+00:00"}
    assert u["QQQ"] == {"p": {"symbol": "QQQ"}, "csv": True, "now": None, "fetched": None}, "indice senza l'ora: candela aperta"
    assert u["BTC-USD"] == {"p": {"symbol": "BTC-USD"}, "csv": False, "now": None, "fetched": None}, "serie mock: niente ora"


def test_page_rating_503_shows_the_server_text_and_retries_once(page):
    u = r9(page, """
      const p = await loaded({ rating: "manual" });
      await p.respond("/api/rating", 503, { detail: "%s" });
      const note = p.el("rating-note");
      const first = { text: note.textContent, button: !!note.querySelector("button"), timers: p.timers(), sent: p.sentTo("/api/rating") };
      await p.fireTimersOf(5000);
      const again = p.open("/api/rating").length;
      await p.respond("/api/rating", 503, { detail: "%s" });
      const second = { text: note.textContent, button: (note.querySelector("button") || {}).textContent || null, timers: p.timers() };
      // Un 503 seguito da una risposta buona: badge e riga vuota.
      const q = await loaded({ rating: "manual" });
      await q.respond("/api/rating", 503, { detail: "%s" });
      await q.fireTimersOf(5000);
      await q.respond("/api/rating", 200, RATING());
      return { first, again, second, ok: { text: q.el("rating-note").textContent, badges: q.el("rating-badges").textContent } };
    """ % (BUSY, BUSY, BUSY))
    assert u["first"] == {"text": BUSY + " Nuovo tentativo tra 5 secondi…", "button": False, "timers": u["first"]["timers"], "sent": 1}
    assert 5000 in u["first"]["timers"] and u["again"] == 1
    assert u["second"]["text"].startswith(f"Consenso tecnico: caricamento non riuscito (errore 503: {BUSY}).")
    assert u["second"]["button"] == "Riprova" and 5000 not in u["second"]["timers"], "un solo tentativo automatico"
    assert u["ok"]["text"] == "" and "1d · vendita" in u["ok"]["badges"]


def test_page_pivots_503_retries_once_after_five_seconds(page):
    u = r9(page, PIVOT_SCENARIO % "" + """
      await p.respond("/api/rating", 503, { detail: "%s" });
      const busy = { note: p.el("price-pivots-note").textContent, lines: p.lwc().priceLines.length, timers: p.timers() };
      await p.fireTimersOf(5000);
      const q = p.query("/api/rating");
      await p.respond("/api/rating", 200, RATING());
      return { busy, q, lines: p.lwc().priceLines.length, note: p.el("price-pivots-note").textContent };
    """ % BUSY)
    assert u["busy"]["note"] == "Pivot: server occupato, nuovo tentativo tra 5 secondi…" and u["busy"]["lines"] == 0
    assert 5000 in u["busy"]["timers"]
    assert u["q"] == {"symbol": "SPY", "timeframes": "1d"} and u["lines"] == 7 and u["note"].startswith("Pivot classici")


# ---------------------------------------------- Giro 10: strategia per nome (voce 72, I21), lente (37, I22), uscite del bot (I23)
RSI_DEFAULTS = {"rsi_window": "14", "macd_fast": "12", "macd_slow": "26", "macd_signal": "9", "sto_k": "14", "sto_smooth": "3",
                "norm_window": "50", "rsi_low": "30", "rsi_med": "50", "rsi_high": "70", "sto_low": "20", "sto_med": "50",
                "sto_high": "80", "sigma": "1", "threshold": "0.1"}
RSI_QUERY = {k: v for k, v in FIRST_QUERY.items() if k not in ("short_window", "long_window")} | {"strategy": "rsi_macd_fuzzy", **RSI_DEFAULTS}
# Metriche di una risposta RSI: tutti i campi della dataclass (RsiMacdParams), comuni compresi.
RSI_PARAMS = {"rsi_window": 7, "macd_fast": 12, "macd_slow": 26, "macd_signal": 9, "sto_k": 14, "sto_smooth": 3, "norm_window": 50,
              "rsi_low": 30.0, "rsi_med": 50.0, "rsi_high": 70.0, "sto_low": 20.0, "sto_med": 50.0, "sto_high": 80.0, "sigma": 1.0,
              "threshold": 0.1, "initial_capital": 10000.0, "fee_bps": 5.0, "risk_free_rate": 0.0, "execution": "next_open",
              "slippage_bps": 0.0, "position_size_pct": 100.0, "stop_loss_pct": None, "take_profit_pct": None, "trailing_pct": None}
# Sceglie RSI nel modulo; `sp` legge i campi generati (non si cercano per id: vedi spInputs nella pagina).
RSI_PICK = 'p.change("bt-strategy", "rsi_macd_fuzzy");'
SP = "const sp = (k) => p.run(`spInputs[${JSON.stringify(k)}]`);"


def test_round10_places_are_in_the_page_once_with_labels():
    for element_id in ("bt-strategy", "bt-strategy-box", "bt-strategy-fields", "bt-strategy-main", "bt-strategy-more",
                       "bt-strategy-more-fields", "bt-strategy-note", "bt-short-box", "bt-long-box", "bt-lens", "bt-lens-note",
                       "bt-lens-off", *[f"study-{s}-{x}" for s in ("holdout", "mc", "signal", "grid", "multi") for x in ("summary", "lock")]):
        assert HTML.count(f'id="{element_id}"') == 1, element_id
    assert re.search(r'<label id="bt-strategy-box" for="bt-strategy">Strategia<select id="bt-strategy" aria-describedby="bt-strategy-note">', HTML)
    # Le due SMA restano con i loro id (test e smoke), dentro il contenitore dei campi della strategia.
    fields = re.search(r'<div class="row" id="bt-strategy-fields">(.*?)</div>', HTML, re.S).group(1)
    assert 'id="bt-short"' in fields and 'id="bt-long"' in fields
    assert re.search(r'<details id="bt-strategy-more" class="more" hidden>\s*<summary>Altri parametri della strategia</summary>', HTML)
    # Lente: nelle opzioni avanzate, accanto agli stop, con etichetta e le due note.
    block = re.search(r'<details id="bt-advanced"[^>]*>(.*?)</details>', HTML, re.S).group(1)
    assert re.search(r'<label for="bt-lens">Lente sulle candele ambigue<select id="bt-lens" aria-describedby="bt-lens-note bt-lens-off">', block)
    assert block.index('id="bt-trailing"') < block.index('id="bt-lens"')
    assert "guarda le candele più fini per sapere quale è arrivato prima; senza, vale lo stop" in block
    assert "Backtest — Moving Average Crossover" not in HTML
    for name in ("cleanCatalog", "showStrategyFields", "strategySay", "useBotConfig", "drawStatus", "exitsText"):
        assert "innerHTML" not in function_body(name), name


@needs_node
def test_clean_catalog_keeps_only_what_the_page_can_draw():
    good = run_js("cleanCatalog(%s)" % json.dumps({"default": "moving_average_crossover", "strategies": [
        {"name": "moving_average_crossover", "label": "Incrocio di medie mobili (SMA)", "studies": ["holdout", "grid", "x"],
         "params": [{"name": "short_window", "label": "SMA breve", "type": "int", "min": 1, "max": 400, "default": 20}]},
        {"name": "rsi_macd_fuzzy", "label": "<b>RSI</b>", "params": [{"name": "sigma", "label": "σ", "type": "float", "min": 0, "max": 10,
                                                                     "min_open": True, "default": "x"}]},
        {"name": "Bad Name", "params": []}, {"name": "dup_name", "params": [{"name": "a1", "type": "bool", "min": 0, "max": 1}]},
        {"name": "rsi_macd_fuzzy", "label": "doppio", "params": []}, None, "x"]}))
    assert [s["name"] for s in good["strategies"]] == ["moving_average_crossover", "rsi_macd_fuzzy"]
    assert good["strategies"][0]["studies"] == ["holdout", "grid"], "solo studi conosciuti"
    rsi = good["strategies"][1]
    assert rsi["label"] == "<b>RSI</b>", "testo com'è: lo mostra textContent"
    assert rsi["studies"] == ["monte-carlo", "signal-study", "multi"], "senza studi: la regola dell'API (niente holdout e griglia)"
    assert rsi["params"] == [{"name": "sigma", "label": "σ", "type": "float", "min": 0, "max": 10, "min_open": True, "max_open": False, "default": None}]
    assert run_js("[cleanCatalog(null), cleanCatalog({}), cleanCatalog({ strategies: [] }), cleanCatalog({ strategies: 'x' })]") == [None] * 4


@needs_node
def test_strategy_fields_are_checked_like_the_api_and_the_sma_are_left_out():
    spec = run_js("cleanCatalog(%s).strategies[0]" % json.dumps({"strategies": [{"name": "rsi_macd_fuzzy", "params": [
        {"name": "rsi_window", "label": "RSI (candele)", "type": "int", "min": 2, "max": 200, "default": 14},
        {"name": "sigma", "label": "Ampiezza delle gaussiane (σ)", "type": "float", "min": 0, "max": 10, "min_open": True, "default": 0.5},
        {"name": "threshold", "label": "Soglia tra Buy e Sell", "type": "float", "min": 0, "max": 1, "max_open": True, "default": 0.1}]}]}))
    check = lambda **f: run_js("checkValues(%s, %s)" % (json.dumps({**VALID, "short_window": "abc", "long_window": "", "strategy_fields": f}),
                                                       json.dumps(spec)))
    ok = check(rsi_window=" 7 ", sigma="0,25", threshold="0")
    assert ok["errors"] == [] and ok["values"]["strategy"] == "rsi_macd_fuzzy"
    assert ok["values"]["strategy_fields"] == {"rsi_window": "7", "sigma": "0.25", "threshold": "0"}
    bad = check(rsi_window="1", sigma="0", threshold="1")
    assert [(e["field"], e["text"]) for e in bad["errors"]] == [
        ("rsi_window", "RSI (candele): scrivi un numero intero tra 2 e 200."),
        ("sigma", "Ampiezza delle gaussiane (σ): scrivi un numero maggiore di 0 e al massimo 10."),
        ("threshold", "Soglia tra Buy e Sell: scrivi un numero almeno 0 e minore di 1.")]
    assert [e["field"] for e in check(rsi_window="2,5", sigma="", threshold="x")["errors"]] == ["rsi_window", "sigma", "threshold"]
    # Le due SMA (qui sbagliate) non contano con un'altra strategia; con le medie mobili i valori restano quelli di sempre.
    assert "strategy" not in check_form() and "strategy_fields" not in check_form()["values"]


@needs_node
def test_strategy_texts_bot_strategy_and_exits():
    assert run_js("""[strategyParamsText("moving_average_crossover", { short_window: 20, long_window: 50 }),
      strategyParamsText("moving_average_crossover", { short_window: 20, long_window: 50 }, null, " / "),
      strategyParamsText("rsi_macd_fuzzy", %s), strategyParamsText("altra", { b_x: 2, a_y: 1.5, fee_bps: 5 }),
      strategyLabel("rsi_macd_fuzzy"), strategyLabel("ignota"), strategyStudies("rsi_macd_fuzzy"), strategyStudies("moving_average_crossover")]"""
                  % json.dumps(RSI_PARAMS)) == [
        "SMA 20/50", "SMA 20 / 50", "RSI 7 · MACD 12/26/9 · stocastico 14/3 · soglia 0,1", "a_y 1,5 · b_x 2",
        "RSI + MACD + stocastico (regole fuzzy)", "ignota", ["monte-carlo", "signal-study", "multi"],
        ["holdout", "monte-carlo", "signal-study", "grid", "multi"]]
    bs = run_js("botStrategy(%s)" % json.dumps({"strategy": "rsi_macd_fuzzy", "strategy_params": {**RSI_PARAMS, "evil key": 1, "x1": "2"},
                                                 "strategy_exits": {"stop_loss_pct": 5, "take_profit_pct": 10, "trailing_pct": None}}))
    assert bs["name"] == "rsi_macd_fuzzy" and bs["params"]["rsi_window"] == 7 and "evil key" not in bs["params"] and "x1" not in bs["params"]
    assert bs["stops"] == {"stop_loss_pct": 5, "take_profit_pct": 10, "trailing_pct": None}
    # Stato di prima del giro 10 (nessuno strategy_exits): gli stop dai campi della strategia, spenti.
    assert run_js("botStrategy({ strategy: 'moving_average_crossover', strategy_params: { stop_loss_pct: null } }).stops") == \
        {"stop_loss_pct": None, "take_profit_pct": None, "trailing_pct": None}
    assert run_js("[botStrategy(null), botStrategy([]), botStrategy({ strategy: '<b>' }).name]") == [None, None, None]
    ex = {"stop_loss_pct": 5, "take_profit_pct": 10, "trailing_pct": None, "rule": "…",
          "trade": {"entry_order_id": "o1", "entry_bar": "2026-12-01", "entry_price": 101.23, "stop_level": 96.1685, "target_level": 111.353,
                    "trailing_level": None, "peak": 104, "checked_through": "2026-12-04", "rebuilt": False},
          "stopped": False, "last_exit": None, "prudent_bars": 0, "note": None}
    assert run_js("exitsText(%s)" % json.dumps(ex)) == ("stop 5% · target 10% · trailing spento; in posizione da 101,23 (candela 2026-12-01): "
                                                        "stop 96,17, target 111,35; candele controllate fino al 2026-12-04")
    flat = {**ex, "trade": None, "stopped": True, "prudent_bars": 2, "note": "uscita in attesa della staffetta"}
    assert run_js("exitsText(%s)" % json.dumps(flat)) == ("stop 5% · target 10% · trailing spento; 2 candele con stop e target insieme: "
        "vale lo stop; niente rientro finché il segnale non torna a 0; uscita in attesa della staffetta")
    assert run_js("[exitsText(null), exitsText(undefined), exitsText([])]") == ["spente", None, None]
    fired = {"bar": "2026-12-05", "reason": "stop_loss", "level_price": 96.1685, "fill_price": 96.12, "order_id": "o2", "at": "x"}
    assert run_js("exitFiredText(%s)" % json.dumps(fired)) == "stop loss sulla candela 2026-12-05: livello 96,17, eseguita a 96,12"


@needs_node
def test_lens_choices_reasons_and_texts():
    assert run_js("""[lensOptions("1d"), lensOptions("1h"), lensOptions("5m"), lensOptions("1m"), lensOptions("boh"),
      lensWhy("1d", { take_profit_pct: "10", stop_loss_pct: "5", trailing_pct: "" }), lensWhy("1d", { take_profit_pct: "10", trailing_pct: "3" }),
      lensWhy("1d", { take_profit_pct: "", stop_loss_pct: "5" }), lensWhy("1d", { take_profit_pct: "10" }), lensWhy("1m", { take_profit_pct: "1", stop_loss_pct: "1" })]""") == [
        ["1m", "5m", "15m", "30m", "1h"], ["1m", "5m", "15m", "30m"], ["1m"], [], [], "", "",
        "Lente spenta: servono take profit e stop loss (o trailing stop), altrimenti nessuna candela tocca due livelli.",
        "Lente spenta: servono take profit e stop loss (o trailing stop), altrimenti nessuna candela tocca due livelli.",
        "Lente non disponibile: non ci sono candele più fini di 1 minuto."]
    used = {"requested": "5m", "used": True, "reason": None, "interval": "5m", "period": "60d", "data_source": "yfinance", "rows": 17280,
            "start": "2026-10-01T13:30:00", "end": "2026-11-27T20:55:00", "sha256": "c" * 64}
    unused = {**used, "used": False, "reason": "Lente non usata: le candele 5m non sono di mercato (serie simulata)", "rows": 0}
    assert run_js("[lensText(%s), lensText(%s), lensText(null), lensBarsText({ used: true, ambiguous_bars: 3, resolved: 2, unresolved: 1 }), lensBarsText(null)]"
                  % (json.dumps(used), json.dumps(unused))) == [
        "5 minuti, 17.280 candele dal 2026-10-01 13:30 al 2026-11-27 20:55 (ora UTC) (periodo 60d)", unused["reason"], None,
        "Barre ambigue 3 · decise dalla lente 2 · regola prudente 1", None]
    rows = dict((r[0], r[2]) for r in run_js("assumptionRows(%s)" % json.dumps({"lens": unused, "stops": {"stop_loss_pct": 5}})))
    assert rows["lens"] == unused["reason"]
    assert rows["stops"] == "stop loss 5% (nel bot solo se impostati: STOP_LOSS_PCT, TAKE_PROFIT_PCT, TRAILING_PCT)"
    assert "lens" not in dict((r[0], r[2]) for r in run_js("assumptionRows({})")), "senza lente chiesta nessuna riga"


def test_page_strategy_menu_comes_from_the_catalog_and_ma_request_is_unchanged(page):
    u = page("""
      const p = await loaded({ strategies: "manual" });
      const before = p.el("bt-strategy").options.map(o => [o.value, o.textContent]);
      await p.backtested(BT());
      const first = p.query("/api/backtest?");
      await p.respond("/api/strategies", 200, CATALOG());
      const after = p.el("bt-strategy").options.map(o => [o.value, o.textContent]);
      p.el("bt-run").click(); await p.settle();
      const ma = p.query("/api/backtest?");
      await p.backtested(BT());
      return { before, after, first, ma, costs: p.query("/api/backtest/costs"), sent: p.sentTo("/api/strategies"),
               value: p.el("bt-strategy").value, note: p.el("bt-strategy-note").hidden, box: p.el("bt-strategy-box").hidden };
    """)
    assert u["before"] == [["moving_average_crossover", "Incrocio di medie mobili (SMA)"]], "prima del catalogo solo le medie mobili"
    assert u["after"] == [["moving_average_crossover", "Incrocio di medie mobili (SMA)"], ["rsi_macd_fuzzy", "RSI + MACD + stocastico (regole fuzzy)"]]
    assert u["first"] == FIRST_QUERY and u["ma"] == FIRST_QUERY and u["costs"] == FIRST_QUERY, "medie mobili: la richiesta di sempre"
    assert u["sent"] == 1 and u["value"] == "moving_average_crossover" and u["note"] is True and u["box"] is False


def test_page_old_api_without_strategies_hides_the_menu_and_other_errors_can_be_retried(page):
    u = page("""
      const out = {};
      let p = await loaded({ strategies: "manual" });
      await p.respond("/api/strategies", 404, { detail: "Not Found" });
      out.old = { box: p.el("bt-strategy-box").hidden, note: p.el("bt-strategy-note").textContent, button: !!p.el("bt-strategy-note").querySelector("button") };
      p = await loaded({ strategies: "manual" });
      await p.respond("/api/strategies", 500, { detail: "<b>guasto</b>" });
      const note = p.el("bt-strategy-note");
      out.err = { text: note.textContent, html: note.innerHTML, button: note.querySelector("button").textContent, cls: note.className,
                  options: p.el("bt-strategy").options.length };
      note.querySelector("button").click(); await p.settle();
      await p.respond("/api/strategies", 200, CATALOG());
      out.retried = { note: note.hidden, options: p.el("bt-strategy").options.length, sent: p.sentTo("/api/strategies") };
      p = await loaded({ strategies: "manual" });
      await p.respond("/api/strategies", 200, { strategies: "boh" });
      out.shape = p.el("bt-strategy-note").textContent;
      return out;
    """)
    assert u["old"] == {"box": True, "note": "Strategie: solo medie mobili (questa API non ha /api/strategies).", "button": False}
    assert u["err"]["text"] == "Strategie: catalogo non caricato (errore 500: <b>guasto</b>); per ora solo le medie mobili.Riprova"
    assert u["err"]["html"] == "" and u["err"]["button"] == "Riprova" and "error" in u["err"]["cls"] and u["err"]["options"] == 1
    assert u["retried"] == {"note": True, "options": 2, "sent": 2}
    assert u["shape"].startswith("Strategie: catalogo non caricato (risposta non valida)")


def test_page_rsi_fields_come_from_the_catalog_and_the_request_has_no_sma(page):
    u = page(SP + """
      const p = await loaded();
      await p.backtested(BT());
      """ + RSI_PICK + """
      const main = p.el("bt-strategy-main").children, more = p.el("bt-strategy-more-fields").children;
      const shape = { main: main.map(l => [l.attrs.for, l.children[0].textContent, l.children[1].id, l.children[1].type,
                                           l.children[1].attrs.min, l.children[1].attrs.max]),
                      more: more.map(l => l.attrs.for), moreHidden: p.el("bt-strategy-more").hidden, mainHidden: p.el("bt-strategy-main").hidden,
                      sma: [p.el("bt-short-box").hidden, p.el("bt-long-box").hidden], sigma: [sp("sigma").type, sp("sigma").attrs.inputmode] };
      p.el("bt-run").click(); await p.settle();
      const q = p.query("/api/backtest?");
      await p.backtested(BT({ strategy: "rsi_macd_fuzzy", params: %s }));
      const costs = p.query("/api/backtest/costs"), params = p.el("bt-params").textContent;
      // Torna alle medie mobili: i campi RSI spariscono, le SMA tornano, la richiesta è quella di sempre.
      p.change("bt-strategy", "moving_average_crossover");
      const back = { main: p.el("bt-strategy-main").children.length, hidden: p.el("bt-strategy-main").hidden, more: p.el("bt-strategy-more").hidden };
      p.el("bt-run").click(); await p.settle();
      return { shape, q, costs, back, ma: p.query("/api/backtest?"), params };
    """ % json.dumps(RSI_PARAMS))
    s = u["shape"]
    assert s["main"] == [["bt-sp-rsi_window", "RSI (candele)", "bt-sp-rsi_window", "number", "2", "200"],
                         ["bt-sp-macd_fast", "MACD veloce", "bt-sp-macd_fast", "number", "2", "200"],
                         ["bt-sp-macd_slow", "MACD lenta", "bt-sp-macd_slow", "number", "2", "400"],
                         ["bt-sp-macd_signal", "Segnale MACD", "bt-sp-macd_signal", "number", "2", "200"],
                         ["bt-sp-sto_k", "Stocastico %K (candele)", "bt-sp-sto_k", "number", "2", "200"]]
    assert len(s["more"]) == 10 and s["more"][0] == "bt-sp-sto_smooth" and s["moreHidden"] is False and s["mainHidden"] is False
    assert s["sma"] == [True, True] and s["sigma"] == ["text", "decimal"]
    assert u["q"] == RSI_QUERY and u["costs"] == RSI_QUERY, "strategia e soli suoi campi, mai le SMA"
    assert u["back"] == {"main": 0, "hidden": True, "more": True} and u["ma"] == FIRST_QUERY
    assert "strategia RSI + MACD + stocastico (regole fuzzy) (RSI 7 · MACD 12/26/9 · stocastico 14/3 · soglia 0,1)" in u["params"]


def test_page_wrong_strategy_field_is_not_sent_and_opens_the_other_parameters(page):
    u = page(SP + """
      const p = await loaded();
      await p.backtested(BT());
      """ + RSI_PICK + """
      sp("rsi_window").value = "1"; sp("sigma").value = "0";
      const before = p.sentTo("/api/backtest");
      p.el("bt-run").click(); await p.settle();
      const out = { sent: p.sentTo("/api/backtest") - before, text: p.el("bt-params").textContent, focus: p.look().focus,
                    invalid: [sp("rsi_window").attrs["aria-invalid"], sp("sigma").attrs["aria-invalid"], sp("macd_fast").attrs["aria-invalid"]] };
      sp("rsi_window").value = "7";
      p.el("bt-strategy-more").open = false;
      p.el("bt-run").click(); await p.settle();
      out.more = { open: p.el("bt-strategy-more").open, focus: p.look().focus, sent: p.sentTo("/api/backtest") - before };
      // Valori scritti in RSI restano tornando a RSI dopo le medie mobili.
      p.change("bt-strategy", "moving_average_crossover"); """ + RSI_PICK + """
      out.kept = [sp("rsi_window").value, sp("sigma").value];
      return out;
    """)
    assert u["sent"] == 0 and u["focus"] == "bt-sp-rsi_window"
    assert u["text"] == ("Errore: RSI (candele): scrivi un numero intero tra 2 e 200. "
                         "Ampiezza delle gaussiane (σ): scrivi un numero maggiore di 0 e al massimo 10.")
    assert u["invalid"] == ["true", "true", None]
    assert u["more"] == {"open": True, "focus": "bt-sp-sigma", "sent": 0}
    assert u["kept"] == ["7", "0"]


def test_page_ma_only_studies_are_locked_for_rsi_and_the_others_send_the_strategy(page):
    u = page(SP + """
      const p = await loaded();
      await p.backtested(BT());
      const open = (id) => { p.el(id).open = true; (p.el(id).listeners.toggle || []).forEach(f => f({})); };
      """ + RSI_PICK + """
      p.el("bt-run").click(); await p.settle();
      await p.backtested(BT({ strategy: "rsi_macd_fuzzy", params: %s }));
      const sum = (s) => ({ disabled: p.el(`study-${s}-summary`).attrs["aria-disabled"] || null,
                            described: p.el(`study-${s}-summary`).attrs["aria-describedby"] || null,
                            lock: p.el(`study-${s}-lock`).hidden ? "" : p.el(`study-${s}-lock`).textContent });
      const locks = Object.fromEntries(["holdout", "mc", "signal", "grid", "multi"].map(s => [s, sum(s)]));
      // Clic sul titolo bloccato: non si apre; aperto lo stesso (da codice), nessuna richiesta e il motivo nel riquadro.
      let prevented = false;
      p.el("study-holdout-summary").listeners.click.forEach(f => f({ preventDefault: () => { prevented = true; } }));
      open("study-holdout"); open("study-grid"); open("study-mc"); await p.settle();
      const out = { locks, prevented, holdout: p.sentTo("/api/backtest/holdout"), grid: p.sentTo("/api/backtest/grid"),
                    body: p.el("study-grid-body").textContent, mc: p.query("/api/backtest/monte-carlo") };
      // Di nuovo le medie mobili: dopo il backtest gli studi si sbloccano.
      p.change("bt-strategy", "moving_average_crossover");
      p.el("bt-run").click(); await p.settle(); await p.backtested(BT());
      out.after = sum("holdout");
      return out;
    """ % json.dumps(RSI_PARAMS))
    lock = {"disabled": "true", "described": None, "lock": "Solo per «Incrocio di medie mobili»: cerca coppie di medie."}
    assert u["locks"]["holdout"] == {**lock, "described": "study-holdout-lock"} and u["locks"]["grid"] == {**lock, "described": "study-grid-lock"}
    for s in ("mc", "signal", "multi"):
        assert u["locks"][s] == {"disabled": None, "described": None, "lock": ""}, s
    assert u["prevented"] is True and u["holdout"] == 0 and u["grid"] == 0
    assert u["body"] == "Solo per «Incrocio di medie mobili»: cerca coppie di medie."
    assert u["mc"] == {**RSI_QUERY, "method": "shuffle"}, "gli altri studi mandano strategia e campi"
    assert u["after"] == {"disabled": None, "described": None, "lock": ""}


def test_page_lens_only_with_target_and_stop_only_finer_candles_and_only_in_the_backtest_request(page):
    u = page("""
      const p = await loaded();
      await p.backtested(BT());
      const lens = () => ({ disabled: p.el("bt-lens").disabled, value: p.el("bt-lens").value,
        off: p.el("bt-lens-off").hidden ? "" : p.el("bt-lens-off").textContent,
        on: p.el("bt-lens").options.filter(o => !o.disabled).map(o => o.value) });
      const out = { start: lens(), labels: p.el("bt-lens").options.map(o => o.textContent) };
      p.input("bt-target", "10"); out.target = lens();
      p.input("bt-stop", "5"); out.both = lens();
      p.change("bt-lens", "5m");
      p.el("bt-run").click(); await p.settle();
      out.q = p.query("/api/backtest?");
      await p.backtested(BT());
      out.costs = p.query("/api/backtest/costs");
      // Candele da 1 ora: 1h non è più fine e non si sceglie; da 1 minuto nessuna lente.
      p.change("bt-interval", "1h"); out.hour = lens();
      p.change("bt-lens", "1h"); p.change("bt-interval", "1d"); p.change("bt-interval", "1h"); out.reset = lens();
      p.change("bt-interval", "1m"); out.minute = lens();
      // Stop svuotato dopo aver scelto la lente: la lente non parte.
      p.change("bt-interval", "1d"); p.change("bt-lens", "15m"); p.input("bt-stop", "");
      p.el("bt-run").click(); await p.settle();
      out.noStop = p.query("/api/backtest?");
      return out;
    """)
    assert u["labels"] == ["Nessuna (regola prudente)", "1 minuto", "5 minuti", "15 minuti", "30 minuti", "1 ora"]
    spenta = "Lente spenta: servono take profit e stop loss (o trailing stop), altrimenti nessuna candela tocca due livelli."
    assert u["start"] == {"disabled": True, "value": "off", "off": spenta, "on": ["off", "1m", "5m", "15m", "30m", "1h"]}
    assert u["target"]["disabled"] is True and u["both"]["disabled"] is False and u["both"]["off"] == ""
    assert u["q"] == {**FIRST_QUERY, "stop_loss_pct": "5", "take_profit_pct": "10", "lens": "5m"}
    assert u["costs"] == {**FIRST_QUERY, "stop_loss_pct": "5", "take_profit_pct": "10"}, "i costi non usano la lente"
    assert u["hour"]["on"] == ["off", "1m", "5m", "15m", "30m"] and u["reset"]["value"] == "off"
    assert u["minute"] == {"disabled": True, "value": "off", "off": "Lente non disponibile: non ci sono candele più fini di 1 minuto.", "on": ["off"]}
    assert "lens" not in u["noStop"]
    assert '"lens"' in SCRIPT[SCRIPT.index("const JOB_BACKTEST_ONLY"):SCRIPT.index("const JOB_ID_RE")], "mai negli studi come lavoro"


def test_page_lens_answer_shows_the_assumption_and_the_ambiguous_bars(page):
    u = page("""
      const p = await loaded();
      const used = { requested: "5m", used: true, reason: null, interval: "5m", period: "60d", data_source: "yfinance", rows: 17280,
                     start: "2026-10-01T13:30:00", end: "2026-11-27T20:55:00", sha256: "c".repeat(64) };
      const v = await p.backtested(BT({ lens: { used: true, ambiguous_bars: 3, resolved: 2, unresolved: 1 } }, { assumptions: { lens: used } }));
      return { assume: v["bt-assumptions-body"].html, more: v["more-stats-body"].html };
    """)
    assert '<span>Lente</span><span data-field="lens">5 minuti, 17.280 candele dal 2026-10-01 13:30 al 2026-11-27 20:55 (ora UTC) (periodo 60d)</span>' in u["assume"]
    assert "Lente sulle barre ambigue" in u["more"] and "Barre ambigue 3 · decise dalla lente 2 · regola prudente 1" in u["more"]


def test_page_status_shows_the_strategy_and_its_exits_in_the_bot(page):
    ex = {"stop_loss_pct": 5, "take_profit_pct": 10, "trailing_pct": None, "rule": "regola",
          "trade": {"entry_order_id": "o1", "entry_bar": "2026-12-01", "entry_price": 101.23, "stop_level": 96.1685, "target_level": 111.353,
                    "trailing_level": None, "peak": 104, "checked_through": "2026-12-04", "rebuilt": False},
          "stopped": True, "last_exit": None, "prudent_bars": 0, "note": None}
    fired = {"bar": "2026-12-05", "reason": "take_profit", "level_price": 111.353, "fill_price": 111.3, "order_id": "o2", "at": "x"}
    u = page("""
      const rows = (p) => [...p.el("status").innerHTML.matchAll(/<span>(.*?)<\\/span><span>(.*?)<\\/span>/g)].map(m => [m[1], m[2]]);
      const out = {};
      let p = await loaded();
      out.ma = rows(p);
      p = await loaded({}, STATUS({ strategy: "rsi_macd_fuzzy", params: { short_window: null, long_window: null, fee_bps: 5 },
        strategy_params: %s, strategy_exits: %s, last_signal: { action: "SELL", close: 111.3, strategy_exit: { state: {}, fired: %s } } }));
      out.rsi = rows(p);
      p = await loaded({}, STATUS({ strategy_exits: null }));
      out.off = rows(p);
      const evil = "<img src=x onerror=a()>";
      p = await loaded({}, STATUS({ strategy_exits: { stop_loss_pct: 5, note: evil, trade: { entry_bar: evil, entry_price: 1 } } }));
      out.evil = p.el("status").innerHTML;
      return out;
    """ % (json.dumps(RSI_PARAMS), json.dumps(ex), json.dumps(fired)))
    ma = dict(u["ma"])
    assert ma["Strategia"] == "Incrocio di medie mobili (SMA) · SMA 20 / 50" and "SMA" not in ma
    assert "Uscite della strategia" not in ma, "stato senza la chiave (server di prima): nessuna riga"
    rsi = dict(u["rsi"])
    assert rsi["Strategia"] == "RSI + MACD + stocastico (regole fuzzy) · RSI 7 · MACD 12/26/9 · stocastico 14/3 · soglia 0,1"
    assert rsi["Uscite della strategia"] == ("stop 5% · target 10% · trailing spento; in posizione da 101,23 (candela 2026-12-01): "
        "stop 96,17, target 111,35; candele controllate fino al 2026-12-04; niente rientro finché il segnale non torna a 0")
    assert rsi["Ultima uscita della strategia"] == "take profit sulla candela 2026-12-05: livello 111,35, eseguita a 111,30"
    assert dict(u["off"])["Uscite della strategia"] == "spente"
    assert "<img" not in u["evil"] and "&lt;img" in u["evil"]


def test_page_catalog_fixture_is_the_real_catalog(page):
    """CATALOG() dei test è la risposta vera (15 campi di RSI: 5 in vista e 10 in «Altri parametri»), API e sito."""
    from fastapi.testclient import TestClient

    import main
    from web import static_api
    from web.report import strategies_response

    fake = page("return CATALOG();")
    assert fake == strategies_response(None) == static_api.strategies()
    with TestClient(main.app) as client:
        assert client.get("/api/strategies").json() == fake
    rsi = fake["strategies"][1]
    assert len(rsi["params"]) == 15 and run_js("STRATEGY_MAIN_FIELDS") == 5
    u = page(f"""
      const p = await loaded();
      {RSI_PICK}
      return {{ main: p.el("bt-strategy-main").children.length, more: p.el("bt-strategy-more-fields").children.length,
               hidden: p.el("bt-strategy-more").hidden }};
    """)
    assert u == {"main": 5, "more": 10, "hidden": False}


def test_page_lens_incomplete_reason_is_shown_in_the_lens_row(page):
    """Candele della lente incomplete o illeggibili (I22, 200 con la regola prudente): la riga «Lente» dà il motivo dell'API."""
    from web.report import LENS_INCOMPLETE_REASON

    reason = LENS_INCOMPLETE_REASON.format(lens="5m")
    lens = {"requested": "5m", "used": False, "reason": reason, "interval": "5m", "period": "60d", "data_source": None,
            "rows": 0, "start": None, "end": None, "sha256": None}
    u = page("""
      const p = await loaded();
      const v = await p.backtested(BT({}, { assumptions: { lens: %s } }));
      return { assume: v["bt-assumptions-body"].html, more: v["more-stats-body"].html };
    """ % json.dumps(lens))
    assert f'<span>Lente</span><span data-field="lens">{html.escape(reason, quote=False)}</span>' in u["assume"]
    assert "Lente sulle barre ambigue" not in u["more"], "senza metrics.lens nessuna riga delle barre ambigue"


def test_page_status_with_only_the_exit_state_in_the_last_signal(page):
    """status.json di bot_once con gli stop accesi e ancora nessun segnale: last_signal = {"strategy_exit": {...}} (I23)."""
    state = {"version": 1, "trade": None, "stopped": False, "last_exit": None, "prudent_bars": 0}
    ex = {"stop_loss_pct": 5, "take_profit_pct": 10, "trailing_pct": None, "rule": "regola", "trade": None, "stopped": False,
          "last_exit": None, "prudent_bars": 0, "note": None}
    u = page("""
      const rows = (p) => [...p.el("status").innerHTML.matchAll(/<span>(.*?)<\\/span><span>(.*?)<\\/span>/g)].map(m => [m[1], m[2]]);
      const p = await loaded({}, STATUS({ strategy_exits: %s, last_signal: { strategy_exit: { state: %s, fired: null } } }));
      return { rows: rows(p), look: p.look(), badge: p.el("badge").textContent };
    """ % (json.dumps(ex), json.dumps(state)))
    rows = dict(u["rows"])
    assert u["look"]["state"]["status"] == "ok" and u["look"]["note"]["status"]["hidden"], "nessun errore nella sezione"
    assert rows["Ultimo segnale"] == "—" and "Ultima uscita della strategia" not in rows and "Ultimo ordine saltato" not in rows
    assert rows["Uscite della strategia"] == "stop 5% · target 10% · trailing spento"
    assert u["badge"] == "STOPPED"


def test_page_use_bot_config_brings_the_strategy_its_fields_and_the_stops(page):
    status = {"symbol": "BTC-USD", "strategy": "rsi_macd_fuzzy",
              "params": {"short_window": None, "long_window": None, "fee_bps": 5, "slippage_bps": 0, "initial_capital": 10000,
                         "position_size_pct": 100, "trade_quantity": 0, "sizer": "percent", "interval": "1d", "period": "2y"},
              "strategy_params": {**RSI_PARAMS, "stop_loss_pct": 5.0, "take_profit_pct": 10.0},
              "strategy_exits": {"stop_loss_pct": 5.0, "take_profit_pct": 10.0, "trailing_pct": None, "trade": None, "stopped": False,
                                 "last_exit": None, "prudent_bars": 0, "note": None}}
    u = page(SP + """
      const p = await loaded({}, STATUS(%s));
      await p.backtested(BT());
      p.change("bt-target", "3"); p.input("bt-stop", "2"); p.change("bt-lens", "5m");
      p.el("bt-bot").click(); await p.settle();
      const out = { q: p.query("/api/backtest?"), note: p.el("bt-bot-note").textContent, strategy: p.el("bt-strategy").value,
                    rsi: sp("rsi_window").value, lens: p.el("bt-lens").value, form: p.form() };
      // Strategia che il menu non ha (catalogo non arrivato): il resto è caricato, il backtest non parte.
      const q = await loaded({ strategies: "manual" }, STATUS(%s));
      await q.backtested(BT());
      const before = q.sentTo("/api/backtest?");
      q.el("bt-bot").click(); await q.settle();
      out.unknown = { note: q.el("bt-bot-note").textContent, sent: q.sentTo("/api/backtest?") - before, strategy: q.el("bt-strategy").value,
                      symbol: q.el("bt-symbol").value };
      return out;
    """ % (json.dumps(status), json.dumps(status)))
    assert u["strategy"] == "rsi_macd_fuzzy" and u["rsi"] == "7" and u["lens"] == "off"
    assert u["q"] == {**RSI_QUERY, "symbol": "BTC-USD", "rsi_window": "7", "stop_loss_pct": "5", "take_profit_pct": "10"}
    assert (u["form"]["stop_loss_pct"], u["form"]["take_profit_pct"], u["form"]["trailing_pct"]) == ("5", "10", "")
    assert u["note"] == ("Configurazione del bot caricata: BTC-USD, candele 1d, periodo 2y, strategia RSI + MACD + stocastico (regole fuzzy). "
                         "Stop del bot caricati: stop loss 5% · take profit 10%. Lente tolta: il bot non la usa.")
    assert u["unknown"]["sent"] == 0 and u["unknown"]["strategy"] == "moving_average_crossover" and u["unknown"]["symbol"] == "BTC-USD"
    assert u["unknown"]["note"] == ("Il bot usa la strategia «RSI + MACD + stocastico (regole fuzzy)», che il modulo non ha (catalogo delle "
        "strategie in caricamento): simbolo, candele, periodo, capitale e costi sono caricati; scegli la strategia ed esegui il backtest. "
        "Stop del bot caricati: stop loss 5% · take profit 10%.")


@needs_node
def test_history_keeps_strategy_and_lens_and_reads_old_entries_as_moving_averages():
    body = {**HBODY, "metrics": {**HBODY["metrics"], "strategy": "rsi_macd_fuzzy", "params": RSI_PARAMS},
            "assumptions": {**HASSUME, "lens": {"requested": "5m", "used": False, "reason": "x"}}}
    e = run_js(f"historyEntry({json.dumps(body)}, 0, 'r1')")
    assert e["strategy"] == "rsi_macd_fuzzy" and e["lens"] == "5m"
    assert e["strategy_params"] == {k: v for k, v in RSI_PARAMS.items() if k not in
                                    ("initial_capital", "fee_bps", "risk_free_rate", "execution", "slippage_bps", "position_size_pct",
                                     "stop_loss_pct", "take_profit_pct", "trailing_pct")}
    ma = run_js(f"historyEntry({json.dumps({**HBODY, 'metrics': {**HBODY['metrics'], 'strategy': 'moving_average_crossover'}})}, 0, 'm1')")
    assert "strategy" not in ma and "lens" not in ma, "medie mobili: la voce di sempre"
    hostile = {**hist_entry(1), "strategy": "rsi_macd_fuzzy", "strategy_params": {"rsi_window": 7, "<b>": 1, "fee_bps": 5, "sigma": "x"}, "lens": "2m"}
    clean = run_js(f"historySanitize([{json.dumps(hostile)}]).entries[0]")
    assert clean["strategy_params"] == {"rsi_window": 7} and "lens" not in clean
    keys = run_js(f"""(() => {{ const a = historyEntry({json.dumps(body)}, 0, 'a'), b = historyEntry({json.dumps(HBODY)}, 0, 'b');
      const c = {{ ...a, lens: undefined }}; return [historyKey(a) === historyKey(b), historyKey(a) === historyKey(c),
      historyKey(b) === historyKey(historyEntry({json.dumps(HBODY)}, 5, 'z'))]; }})()""")
    assert keys == [False, False, True]
    cmp = run_js(f"historyCompare([{json.dumps(hist_entry(1))}, historyEntry({json.dumps(body)}, 0, 'r1')])")
    rows = {r["label"]: [c["text"] for c in r["cells"]] for g in cmp["groups"] for r in g["rows"]}
    assert rows["Strategia"] == ["Incrocio di medie mobili (SMA)", "RSI + MACD + stocastico (regole fuzzy)"]
    assert rows["Parametri della strategia"] == ["—", "RSI 7 · MACD 12/26/9 · stocastico 14/3 · soglia 0,1"]
    assert rows["SMA breve / lunga"] == ["6 / 50", "—"] and rows["Lente"] == ["nessuna", "5 minuti"]
    assert cmp["heads"][1]["sub"] == "SPY 1d · RSI 7 · MACD 12/26/9 · stocastico 14/3 · soglia 0,1"


def test_page_history_redo_puts_strategy_fields_and_lens_back(page):
    rsi_entry = {**hist_entry(1, params={"stop_loss_pct": 5.0, "take_profit_pct": 10.0}), "strategy": "rsi_macd_fuzzy",
                 "strategy_params": {"rsi_window": 7, "sigma": 0.25}, "lens": "15m"}
    stored = json.dumps([rsi_entry, {**hist_entry(2), "strategy": "ignota_x", "strategy_params": {}}])
    u = page(SP + f"""
      const p = await loaded({{ local: "real", localSaved: {{ "{HKEY}": {json.dumps(stored)} }} }});
      await p.backtested(BT());
      {OPEN_HISTORY}
      const redo = (id) => p.el("history-table").listeners.click.forEach(f => f({{ target: {{ closest: (sel) =>
        sel === "button[data-redo]" ? {{ dataset: {{ redo: id }} }} : null }} }}));
      const table = p.el("history-table").innerHTML;
      redo("k1-x"); await p.settle();
      const out = {{ table, q: p.query("/api/backtest", -1), strategy: p.el("bt-strategy").value, sigma: sp("sigma").value, lens: p.el("bt-lens").value }};
      await p.backtested(BT());
      const before = p.sentTo("/api/backtest?");
      redo("k2-x"); await p.settle();
      out.unknown = {{ sent: p.sentTo("/api/backtest?") - before, text: p.el("bt-params").textContent }};
      return out;
    """)
    assert u["strategy"] == "rsi_macd_fuzzy" and u["sigma"] == "0,25" and u["lens"] == "15m"
    assert u["q"]["strategy"] == "rsi_macd_fuzzy" and u["q"]["rsi_window"] == "7" and u["q"]["sigma"] == "0.25" and u["q"]["lens"] == "15m"
    assert "short_window" not in u["q"] and u["q"]["dataset"] == SHA_A
    assert "<th scope=\"col\">Strategia</th>" in u["table"] and "RSI 7 · MACD —/—/— · stocastico —/— · soglia —" in u["table"]
    assert u["unknown"]["sent"] == 0 and u["unknown"]["text"].startswith("Errore: la prova usa la strategia «ignota_x», che il modulo non ha")


def test_page_static_site_reads_the_catalog_from_python(page):
    u = page("""
      const s = makePage({ staticSite: true }); await s.settle();
      s.run(`loadPython = async () => ({ py: { toPy: (x) => x }, json: { dumps: (x) => JSON.stringify(x) },
        api: { strategies: () => ({ default: "moving_average_crossover", strategies: [] }) }, index: { symbols: {} } })`);
      const ok = await s.run('staticGet("/api/strategies", new URLSearchParams())');
      s.run(`loadPython = async () => ({ py: { toPy: (x) => x }, json: { dumps: (x) => JSON.stringify(x) }, api: {}, index: { symbols: {} } })`);
      const old = await s.run('staticGet("/api/strategies", new URLSearchParams())');
      return { ok, old, asked: s.sentTo("/api/") };
    """)
    assert u["ok"] == {"ok": True, "status": 200, "body": {"default": "moving_average_crossover", "strategies": []}}
    assert u["old"]["status"] == 404 and "non disponibile senza server" in u["old"]["body"]["detail"]
    assert u["asked"] == 0
    # Senza server il catalogo si chiede quando Python c'è (dopo il primo backtest), mai all'apertura.
    assert 'if (STATIC && pyLoaded && strategyState === "idle") loadStrategies();' in function_body("backtest")
    assert re.search(r"\nif \(!STATIC\) loadStrategies\(\);", SCRIPT)


def test_smoke_scripts_cover_round10():
    dash = (ROOT / "tools" / "smoke_dashboard.sh").read_text(encoding="utf-8")
    static = (ROOT / "tools" / "smoke_static.sh").read_text(encoding="utf-8")
    for text in (dash, static):
        for needle in ('set("bt-strategy", "rsi_macd_fuzzy")', 'set("bt-lens", "5m")', "Uscite della strategia", "exitsText(",
                       "STOP_LOSS_PCT=5 TAKE_PROFIT_PCT=10", "Stop del bot caricati", "study-${s}-summary", "scrollWidth"):
            assert needle in text, needle
        assert "il bot non li applica" not in text and "Stop svuotati: il bot non li usa." not in text
    assert "$API_URL/api/strategies" in dash and "check_round10 \"[$W×$H]\"" in dash
    assert "static_api.strategies()" in static and "check_round10_static \"[$W×$H]\"" in static
    assert 'header access-control-allow-origin -H "Origin: $PAGE_ORIGIN" "$API_URL/api/strategies"' in dash, "CORS della GET con PAGES=1"
    # I23: status.json di bot_once con il solo stato delle uscite in last_signal (stop accesi, nessun segnale ancora).
    assert 's["last_signal"] = {"strategy_exit": {"state":' in static and 'assert u["signal"] == "—" and u["fired"] is None' in static


# ------------------------------------------- Giro 11: metriche relative, profilo di rischio, mesi (voci 30, 44 e 60)
# I casi dei mesi del bot (Piano del giro 11, 3.6) sono quelli della fixture condivisa del Lotto D,
# tests/fixtures/bot_months.json (10 casi, con «extreme» ed «extreme_sums» aggiunti in revisione): la pagina deve dare
# esattamente il loro `expected`, cioè core.bot_months.bot_monthly sulle stesse righe. La regola è quella del server.
from core.bot_months import BOT_MONTHS_RULE as BOT_MONTHS_RULE_TEXT, bot_monthly  # noqa: E402

FIXTURE_BOT_MONTHS = Path(__file__).resolve().parent / "fixtures" / "bot_months.json"
BOT_MONTH_FIXTURE = json.loads(FIXTURE_BOT_MONTHS.read_text(encoding="utf-8"))
BOT_MONTH_NAMES = ("base", "gap", "mock", "invalid", "same_month", "empty", "zero_equity", "formats", "extreme", "extreme_sums")
BOT_MONTH_CASES = [(c["name"], c["rows"]) for c in BOT_MONTH_FIXTURE]
BOT_MONTH_EXPECTED = {c["name"]: c["expected"] for c in BOT_MONTH_FIXTURE}


def _row(ts, equity, price, source="yahoo"):
    return {"timestamp": ts, "equity": equity, "price": price, "data_source": source}


# Righe che JSON e CSV possono dare e che la regola scarta o accetta allo stesso modo in Python e in JS (I27 dopo le
# revisioni): booleani e testi non sono numeri, il timestamp vale solo se la regex copre tutto il testo (niente «\n»
# finale), equity 0 valida e prezzo 0 no, fusi diversi da UTC scartati.
BOT_MONTH_EDGE_ROWS = [
    _row("2026-01-02T10:00:00+00:00", 10000, 100), _row("2026-01-03T10:00:00+00:00", True, 100),
    _row("2026-01-04T10:00:00+00:00", 10010, False), _row("2026-01-05T10:00:00+00:00", "10020", 100),
    _row("2026-01-06T10:00:00+00:00", 10030, "100"), _row("2026-01-07T10:00:00+00:00\n", 10040, 100),
    _row("2026-01-08T10:00:00-00:00", 10050, 100), _row(" 2026-01-09T10:00:00Z", 10060, 100),
    _row("2026-01-10T10:00:00.1234567890Z", 10070, 100), _row(20260111, 10080, 100), _row(None, 10090, 100),
    _row("2026-01-31T10:00:00Z", 10100, 101), {"timestamp": "2026-02-01T10:00:00Z", "equity": 10150},
    _row("2026-02-27T10:00:00Z", 0, 100), _row("2026-03-31T10:00:00Z", 10, 100, None), ["2026-03-31T11:00:00Z", 10, 100],
    "testo", None, _row("2026-04-30T10:00:00Z", 12, 99.5, "mock"),
]


def test_bot_month_fixture_has_the_ten_cases_of_the_lot_d():
    assert tuple(c["name"] for c in BOT_MONTH_FIXTURE) == BOT_MONTH_NAMES
    for name, rows in BOT_MONTH_CASES:   # la fixture è proprio la funzione del server
        assert bot_monthly(rows) == BOT_MONTH_EXPECTED[name], name


def _same_json(a, b) -> bool:
    """Stesso JSON a meno di 1 contro 1.0 (JSON.stringify non scrive «.0»): numeri uguali, booleani mai uguali a 0/1."""
    def norm(x):
        if isinstance(x, bool) or x is None or isinstance(x, str):
            return x
        if isinstance(x, (int, float)):
            return ("n", float(x))
        if isinstance(x, list):
            return [norm(v) for v in x]
        return {k: norm(v) for k, v in x.items()}
    return norm(a) == norm(b)


def _js_bot_monthly_all(cases):
    return run_js("[" + ", ".join(f"botMonthly({json.dumps(rows)})" for _, rows in cases) + "]")


@needs_node
def test_bot_monthly_in_the_page_is_exactly_the_shared_rule():
    got = _js_bot_monthly_all(BOT_MONTH_CASES)
    assert len(got) == len(BOT_MONTH_NAMES) == 10
    for (name, _), g in zip(BOT_MONTH_CASES, got):
        # Uguaglianza esatta (stessi numeri bit per bit, stesse chiavi, null dove Python ha None).
        assert _same_json(g, BOT_MONTH_EXPECTED[name]), (name, g, BOT_MONTH_EXPECTED[name])
    # Righe al limite fuori dalla fixture: stessa risposta della funzione del server.
    edge = run_js(f"botMonthly({json.dumps(BOT_MONTH_EDGE_ROWS)})")
    ref = bot_monthly(BOT_MONTH_EDGE_ROWS)
    assert _same_json(edge, ref), (edge, ref)
    assert ref["summary"]["skipped_rows"] == 14 and ref["cycles"] == 5 and ref["months"][2]["return_pct"] is None


@needs_node
def test_bot_monthly_hand_checked_values_of_the_plan():
    by = dict(zip([c[0] for c in BOT_MONTH_CASES], _js_bot_monthly_all(BOT_MONTH_CASES)))
    b = by["base"]
    assert [m["month"] for m in b["months"]] == ["2026-01", "2026-02", "2026-04"]
    jan, feb, apr = b["months"]
    assert jan["return_pct"] == (10100 / 10000 - 1) * 100 and jan["buy_hold_pct"] == (101 / 100 - 1) * 100 and jan["partial"]
    assert feb["return_pct"] == (10302.01 / 10100 - 1) * 100 and abs(feb["return_pct"] - 2.0) < 1e-3
    assert feb["buy_hold_pct"] == (100 / 101 - 1) * 100 and not feb["partial"] and not feb["simulated"]
    assert apr["gap_before"] and apr["partial"] and apr["simulated"] and apr["mock_cycles"] == 1 and apr["cycles"] == 2
    s = b["summary"]
    assert s["full_months"] == 1 and s["simulated_months"] == 1 and s["mean_full_pct"] == feb["return_pct"]
    assert s["compounded_pct"] == (10404 / 10000 - 1) * 100 and abs(s["compounded_pct"] - 4.04) < 1e-9
    assert (b["first"], b["last"], b["cycles"]) == ("2026-01-15T10:00:00+00:00", "2026-04-30T10:00:00+00:00", 6)
    # Mesi composti = rendimento totale (test del Piano), anche con un mese di pausa.
    for name in ("base", "gap", "mock"):
        prod = 1.0
        for m in by[name]["months"]:
            prod *= 1 + m["return_pct"] / 100
        assert abs((prod - 1) * 100 - by[name]["summary"]["compounded_pct"]) <= 1e-12 * 100, name
    assert by["invalid"]["summary"]["skipped_rows"] == 5 and by["invalid"]["cycles"] == 3
    assert by["same_month"]["months"][0]["partial"] and not by["same_month"]["months"][0]["gap_before"]
    assert by["same_month"]["summary"]["mean_full_pct"] is None and by["same_month"]["summary"]["full_months"] == 0
    assert by["empty"] == {"first": None, "last": None, "cycles": 0, "months": [], "summary": {
        "months": 0, "full_months": 0, "simulated_months": 0, "mean_full_pct": None, "buy_hold_mean_full_pct": None,
        "positive_full_months": 0, "compounded_pct": None, "buy_hold_compounded_pct": None, "skipped_rows": 0}}
    z = by["zero_equity"]["months"]
    assert z[1]["return_pct"] == -100.0 and z[2]["return_pct"] is None and by["zero_equity"]["summary"]["compounded_pct"] is None
    f = by["formats"]
    assert f["months"][0]["cycles"] == 4 and f["months"][0]["start"] == "2026-01-31T23:59:59Z" and f["summary"]["skipped_rows"] == 0
    assert by["gap"]["months"][2]["gap_before"] and by["gap"]["summary"]["full_months"] == 2   # febbraio e maggio
    assert by["mock"]["months"][2]["simulated"] and by["mock"]["summary"]["full_months"] == 2   # febbraio e aprile
    # Numeri estremi (I27 dopo le revisioni): un rendimento, una media o un composto non finito è null, mai Infinity.
    e, es = by["extreme"], by["extreme_sums"]
    assert e["months"][1]["return_pct"] is None and e["months"][3]["buy_hold_pct"] is None
    assert e["summary"]["full_months"] == 3 and e["summary"]["mean_full_pct"] == 5e305   # media dei 2 mesi interi con un rendimento
    assert e["summary"]["compounded_pct"] is None and e["summary"]["buy_hold_compounded_pct"] is None
    assert es["summary"]["buy_hold_mean_full_pct"] is None and es["summary"]["buy_hold_compounded_pct"] == 1e308


def test_bot_months_rule_in_the_page_is_the_one_of_the_server():
    m = re.search(r'const BOT_MONTHS_RULE = ((?:"[^"]*"\s*\+?\s*)+);', SCRIPT)
    assert m, "BOT_MONTHS_RULE non trovato"
    page_rule = "".join(json.loads(x) for x in re.findall(r'"[^"]*"', m.group(1)))
    try:
        from core.bot_months import BOT_MONTHS_RULE
    except ImportError:
        BOT_MONTHS_RULE = BOT_MONTHS_RULE_TEXT   # prima del merge del Lotto D: il testo del Piano (3.2)
    assert page_rule == BOT_MONTHS_RULE


def flat(markup: str) -> str:
    """Testo del markup con gli spazi ridotti a uno e le entità sciolte, come lo legge chi guarda la pagina."""
    return re.sub(r"\s+", " ", html.unescape(text_of(markup))).strip()


R11_REL = {"method": "Rendimenti per barra…", "bars": 454, "dropped_bars": 0, "few_bars": False, "beta": 0.4703,
       "alpha_annual_pct": -3.06, "correlation": 0.6854, "tracking_error_pct": 14.74, "information_ratio": -0.541,
       "active_return_annual_pct": -7.97, "notes": []}


def _profile(**extra):
    p = {"bars": 455, "max_drawdown_pct": -14.65, "annual_volatility_pct": 13.88, "total_return_pct": -6.21,
         "recovery_factor": -0.424, "time_under_water_bars": None, "time_under_water_days": None,
         "time_under_water_text": "non recuperato (sotto il massimo da 185 barre)",
         "worst_drawdown": {"depth_pct": -14.65, "peak": "2025-05-02", "trough": "2025-09-18", "recovery": None,
                            "recovered": False, "bars_under_water": 185},
         "avg_time_under_water_bars": 6.4, "drawdowns": 17, "recovered_drawdowns": 16, "level": "intermedio",
         "level_text": "intermedio (né prudente né aggressivo)", "recovery": "non recuperato",
         "recovery_text": "non recuperato: a fine periodo l'equity è ancora sotto il massimo prima del drawdown peggiore"}
    p.update(extra)
    return p


R11_RULES = ("Soglie nostre, da tarare: prudente se max drawdown < 10% e volatilità annua < 15%; aggressivo se max drawdown > 25%; "
         "altrimenti intermedio.")
R11_RISK = {"thresholds": {"prudent_max_drawdown_pct": 10.0, "prudent_max_volatility_pct": 15.0, "aggressive_max_drawdown_pct": 25.0,
                       "fast_recovery_bars": 20, "slow_recovery_bars": 100, "min_bars": 30},
        "rules": R11_RULES, "strategy": _profile(),
        "benchmark": _profile(level="aggressivo", level_text="aggressivo (max drawdown oltre il 25%)", time_under_water_bars=40,
                              time_under_water_days=58.0, time_under_water_text="40 barre", recovery="medio",
                              recovery_text="medio (da 20 a 100 barre)", max_drawdown_pct=-26.1)}
R11_SUMMARY = {"rule": "…", "months": 4, "full_months": 2, "partial_months": ["2024-11", "2025-03"], "mean_full_pct": 4.998,
           "benchmark_mean_full_pct": 6.5, "mean_all_pct": 0.37, "benchmark_mean_all_pct": None, "positive_full_months": 1,
           "benchmark_positive_full_months": 2, "compounded_pct": 0.1, "benchmark_compounded_pct": None, "note": None}


@needs_node
def test_relative_view_rows_notes_and_old_api():
    v = run_js(f"relativeView({json.dumps(R11_REL)})")
    assert v["rows"] == [["beta", "Beta", "0,4703"], ["alpha_annual_pct", "Alfa annua %", "-3,06"],
                         ["correlation", "Correlazione", "0,6854"], ["tracking_error_pct", "Tracking error %", "14,74"],
                         ["information_ratio", "Information ratio", "-0,541"]]
    assert v["notes"] == [] and v["method"] == "Rendimenti per barra…" and v["few"] is False
    flat = run_js(f'relativeView({json.dumps({**R11_REL, "beta": None, "correlation": None, "information_ratio": None, "few_bars": True, "notes": ["Buy & Hold senza variazioni", 3]})})')
    assert [r[2] for r in flat["rows"]] == ["—", "-3,06", "—", "14,74", "—"] and flat["notes"] == ["Buy & Hold senza variazioni"]
    assert flat["few"] is True
    assert run_js("[relativeView(undefined), relativeView(null), relativeView([]), relativeView('x')]") == [None] * 4


@needs_node
def test_risk_view_line_sides_and_missing_profile():
    v = run_js(f"riskView({json.dumps(R11_RISK)})")
    assert v["line"] == ("Profilo di rischio: intermedio · Buy & Hold: aggressivo · recupero del drawdown peggiore: non recuperato")
    assert v["rules"] == R11_RULES
    s, b = v["strategy"], v["benchmark"]
    assert s["tuw"] == "non recuperato (sotto il massimo da 185 barre)" and b["tuw"] == "40 barre (58 giorni)"
    assert (s["avg"], s["factor"], s["maxDD"], s["vol"], s["drawdowns"]) == ("6,4 barre", "-0,424", "-14,65", "13,88", "17 (recuperati 16)")
    assert s["levelText"] == "intermedio (né prudente né aggressivo)" and b["recoveryText"] == "medio (da 20 a 100 barre)"
    # Meno di 30 barre: nessuna classe; una classe che la pagina non conosce non diventa un colore (e si scrive com'è).
    few = run_js(f'riskView({json.dumps({**R11_RISK, "strategy": _profile(level=None, level_text="non classificato: meno di 30 barre", recovery=None, recovery_text="non classificato: meno di 30 barre"), "benchmark": _profile(level="estremo", level_text="")})})')
    assert few["line"] == "Profilo di rischio: non classificato · Buy & Hold: non classificato · recupero del drawdown peggiore: non classificato"
    assert few["strategy"]["levelText"] == "non classificato: meno di 30 barre" and few["benchmark"]["level"] is None
    assert few["benchmark"]["levelText"] == "estremo"
    assert run_js("[riskView(undefined), riskView({}), riskView({ strategy: null }), riskView([])]") == [None] * 4


MONTHS_SUM_JS = f"monthBars({MONTHS_JS}, {json.dumps(R11_SUMMARY)})"


@needs_node
def test_month_bars_from_the_backtest_and_from_the_bot():
    v = run_js(MONTHS_SUM_JS)
    assert [(b["month"], b["s"], b["b"], b["partial"]) for b in v["bars"]] == [
        ("2024-11", 1.5, -2, True), ("2024-12", -0.004, 3, False), ("2025-01", 10, 10, False), ("2025-03", -10, None, True)]
    assert (v["mean"], v["benchMean"], v["lo"], v["hi"]) == (4.998, 6.5, -10, 10)
    old = run_js(f"monthBars({MONTHS_JS})")
    assert old["mean"] is None and old["benchMean"] is None and not any(b["partial"] for b in old["bars"])
    bot = run_js("monthBars(" + json.dumps(BOT_MONTH_EXPECTED["base"]["months"]) + ", " +
                 json.dumps(BOT_MONTH_EXPECTED["base"]["summary"]) + ")")
    assert [(b["month"], b["partial"], b["simulated"], b["gap"]) for b in bot["bars"]] == [
        ("2026-01", True, False, False), ("2026-02", False, False, False), ("2026-04", True, True, True)]
    assert bot["bars"][1]["b"] == (100 / 101 - 1) * 100 and bot["mean"] == bot["bars"][1]["s"]
    assert run_js("[monthBars(null), monthBars(undefined)]") == [None, None]
    assert run_js("monthBars([], null)") == {"bars": [], "mean": None, "benchMean": None, "lo": 0, "hi": 0}


def _bars(svg):
    return [dict(re.findall(r'(data-[\w-]+|fill|stroke)="([^"]*)"', r.group(1)), title=html.unescape(r.group(2)))
            for r in re.finditer(r'<rect class="mb-bar"([^>]*)><title>(.*?)</title></rect>', svg)]


@needs_node
def test_month_bars_svg_marks_partial_and_simulated_months_and_draws_the_means():
    svg = run_js(f'monthBarsSvg({MONTHS_SUM_JS}, {{ id: "t", series: "Strategia", bench: "Buy & Hold" }})')
    bars = _bars(svg)
    assert len(bars) == 7, "due barre a mese, nessuna per il Buy & Hold senza numero"
    assert [b["data-series"] for b in bars] == ["s", "b", "s", "b", "s", "b", "s"]
    partial = [b for b in bars if b.get("data-partial") == "1"]
    assert {b["data-month"] for b in partial} == {"2024-11", "2025-03"} and all(b["fill"].startswith("url(#t-p") for b in partial)
    assert all("parziale" in b["title"] for b in partial) and bars[2]["title"] == "2024-12 · Strategia 0,00%"
    assert bars[1]["title"] == "2024-11 · Buy & Hold -2,00% · parziale" and bars[1]["fill"] == "url(#t-pb)"
    assert re.search(r'<text class="mb-mean-label" data-series="s"[^>]*>media mesi interi \+5,00%</text>', svg)
    assert re.search(r'<text class="mb-mean-label" data-series="b"[^>]*>B&amp;H \+6,50%</text>', svg)
    assert len(re.findall(r'<line class="mb-mean"[^>]*stroke-dasharray', svg)) == 2
    aria = html.unescape(re.search(r'role="img" aria-label="([^"]*)"', svg).group(1))
    assert aria == ("4 mesi, 2 parziali; media dei mesi interi: Strategia +5,00%, Buy & Hold +6,50%; "
                    "migliore 2025-01 +10,00%, peggiore 2025-03 -10,00%")
    assert re.search(r'<svg class="month-bars" width="600" height="200" viewBox="0 0 600 200"', svg)
    old = run_js(f'monthBarsSvg(monthBars({MONTHS_JS}), {{ id: "t" }})')
    assert "mb-mean" not in old and "media dei mesi interi non disponibile" in old and "data-partial" not in old
    # Mesi del bot simulati: bordo rosso e «dati simulati» nel titolo; due anni di mesi: 22 px a mese (la regione scorre).
    ref = BOT_MONTH_EXPECTED["base"]
    bot = run_js(f'monthBarsSvg(monthBars({json.dumps(ref["months"])}, {json.dumps(ref["summary"])}), {{ id: "b", series: "Bot" }})')
    sim = [b for b in _bars(bot) if b.get("data-simulated") == "1"]
    assert len(sim) == 2 and all(b["stroke"] == "#ef4444" and b["title"].endswith("· parziale, dopo una pausa · dati simulati") for b in sim)
    long = [{"month": f"{2024 + i // 12}-{i % 12 + 1:02d}", "return_pct": 1, "benchmark_pct": -1} for i in range(40)]
    assert re.search(r'width="880" height="200"', run_js(f"monthBarsSvg(monthBars({json.dumps(long)}), {{ width: 340 }})"))
    assert re.search(r'width="1200"', run_js(f"monthBarsSvg(monthBars({json.dumps(long)}), {{ width: 1200 }})"))


def test_round11_places_are_in_the_page_once_and_the_charts_scroll_inside_their_region():
    for element_id in ("bt-risk", "more-stats-relative", "more-stats-relative-body", "more-stats-relative-note", "more-stats-risk",
                       "more-stats-risk-body", "more-stats-risk-rules", "monthly-chart", "boteq-months", "boteq-months-title",
                       "boteq-months-note", "boteq-months-body"):
        assert HTML.count(f'id="{element_id}"') == 1, element_id
    assert re.search(r'<div class="bt-note" id="bt-risk" role="note" hidden>', HTML)
    assert re.search(r'<div id="monthly-chart" class="scroll" tabindex="0" role="region" aria-label="[^"]+" hidden>', HTML)
    assert re.search(r'<div id="more-stats-risk-body" class="scroll" tabindex="0" role="region" aria-labelledby="more-stats-risk-title">', HTML)
    # Il grafico dei mesi del bot sta in una regione che scorre, con il nome del titolo «Mesi del bot».
    assert '<div id="boteq-months-chart" class="scroll" tabindex="0" role="region" aria-labelledby="boteq-months-title">' in SCRIPT
    # Colore della classe sempre con la parola (mai solo colore): le tre classi hanno un colore e la parola scritta.
    assert re.search(r"\.risk-prudente \{ color:#22c55e; \} \.risk-intermedio \{ color:#fcd34d; \} \.risk-aggressivo \{ color:#f87171; \}", HTML)


def test_page_backtest_shows_relative_metrics_risk_profile_and_month_bars(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT({{}}, {{ monthly_returns: {MONTHS_JS}, monthly_summary: {json.dumps(R11_SUMMARY)},
                                     relative_metrics: {json.dumps(R11_REL)}, risk_profile: {json.dumps(R11_RISK)} }}));
      const get = (id) => ({{ html: p.el(id).innerHTML, text: p.el(id).textContent, hidden: !!p.el(id).hidden }});
      const out = Object.fromEntries(["more-stats-relative", "more-stats-relative-body", "more-stats-relative-note", "more-stats-risk",
        "more-stats-risk-body", "more-stats-risk-rules", "bt-risk", "monthly-chart", "monthly-note", "monthly", "bt-params"].map(id => [id, get(id)]));
      p.run("backtest()"); await p.settle();
      await p.backtested(BT({{}}, {{ monthly_returns: {MONTHS_JS} }}));
      const old = Object.fromEntries(["more-stats-relative", "more-stats-risk", "bt-risk", "monthly-chart", "monthly-note", "bt-params"].map(id => [id, get(id)]));
      return {{ out, old }};
    """)
    o, old = u["out"], u["old"]
    assert not o["more-stats-relative"]["hidden"] and not o["more-stats-risk"]["hidden"] and not o["bt-risk"]["hidden"]
    tiles = {f: re.sub(r"\s+", " ", text_of(t)).strip() for f, t in re.findall(r'<div class="stat" data-field="([\w]+)">(.*?)</div>', o["more-stats-relative-body"]["html"])}
    assert tiles == {"beta": "Beta 0,4703", "alpha_annual_pct": "Alfa annua % -3,06", "correlation": "Correlazione 0,6854",
                     "tracking_error_pct": "Tracking error % 14,74", "information_ratio": "Information ratio -0,541"}
    assert o["more-stats-relative-note"]["text"] == "Metodo: Rendimenti per barra…"
    rows = {f: [text_of(c).strip() for c in re.findall(r"<t[hd][^>]*>.*?</t[hd]>", r)]
            for f, r in re.findall(r'<tr data-field="(\w+)">(.*?)</tr>', o["more-stats-risk-body"]["html"])}
    assert rows["level"] == ["Classe", "intermedio (né prudente né aggressivo)", "aggressivo (max drawdown oltre il 25%)"]
    assert rows["time_under_water"] == ["Tempo sotto il massimo (drawdown peggiore)", "non recuperato (sotto il massimo da 185 barre)",
                                        "40 barre (58 giorni)"]
    assert rows["recovery_factor"][1:] == ["-0,424", "-0,424"] and rows["max_drawdown_pct"][1:] == ["-14,65", "-26,10"]
    assert '<span class="risk-word risk-aggressivo">aggressivo (max drawdown oltre il 25%)</span>' in o["more-stats-risk-body"]["html"]
    assert o["more-stats-risk-rules"]["text"] == R11_RULES
    assert flat(o["bt-risk"]["html"]) == "Profilo di rischio: intermedio · Buy & Hold: aggressivo · recupero del drawdown peggiore: non recuperato"
    assert '<span class="risk-word risk-intermedio">intermedio</span>' in o["bt-risk"]["html"]
    assert not o["monthly-chart"]["hidden"] and len(_bars(o["monthly-chart"]["html"])) == 7
    assert "mb-mean-label" in o["monthly-chart"]["html"] and "tratteggiate = mesi parziali" in o["monthly-note"]["text"]
    assert not o["monthly"]["hidden"] and "<table" in o["monthly"]["html"], "la tabella resta: alternativa testuale del grafico"
    # API più vecchia (senza le chiavi del giro 11): nessun blocco nuovo, barre senza medie, nessun errore.
    assert old["more-stats-relative"]["hidden"] and old["more-stats-risk"]["hidden"] and old["bt-risk"]["hidden"]
    assert not old["monthly-chart"]["hidden"] and "mb-mean" not in old["monthly-chart"]["html"]
    assert "media non disponibile con questa API" in old["monthly-note"]["text"] and "Errore" not in old["bt-params"]["text"]


def test_page_round11_server_texts_are_never_inserted_as_markup(page):
    bad = "<img src=x onerror=alert(1)>"
    rel = {**R11_REL, "beta": None, "notes": [bad], "method": bad}
    risk = {**R11_RISK, "rules": bad, "strategy": _profile(level=bad, level_text=bad, recovery=bad, recovery_text=bad, time_under_water_text=bad)}
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT({{}}, {{ relative_metrics: {json.dumps(rel)}, risk_profile: {json.dumps(risk)},
        monthly_returns: [{{ month: "2025-01", return_pct: 1, benchmark_pct: 2 }}], monthly_summary: {{ note: {json.dumps(bad)} }} }}));
      // Il markup scritto con innerHTML (le note e le soglie vanno con textContent: lì il testo resta testo).
      return {{ markup: ["more-stats-relative-body", "more-stats-risk-body", "bt-risk", "monthly-chart"].map(id => p.el(id).innerHTML).join("\\n"),
               text: ["more-stats-relative-note", "more-stats-risk-rules", "monthly-note"].map(id => [p.el(id).innerHTML, p.el(id).textContent]) }};
    """)
    assert "<img" not in u["markup"] and "&lt;img" in u["markup"], u["markup"]
    assert all(h == "" and bad in t for h, t in u["text"]), u["text"]


BOT_I27 = {"symbol": "SPY", "initial_capital": 10000.0, "source": "state_db", "reserve": False, "rule": BOT_MONTHS_RULE_TEXT,
           **BOT_MONTH_EXPECTED["base"], "notes": []}


def test_page_bot_months_after_the_equity_with_chart_table_and_notes(page):
    u = page(f"""
      const p = await loaded();
      p.el("boteq-box").open = true; p.el("boteq-box").listeners.toggle.forEach(f => f({{}})); await p.settle();
      const before = p.sentTo("/api/bot/equity/monthly");
      await p.respond("/api/bot/equity?", 200, {{ symbol: "SPY", initial_capital: 10000, source: "state_db", rows: [
        {{ timestamp: "2026-12-01T10:00:00", price: 100, equity: 10000, data_source: "yahoo" }}] }});
      const q = p.calls.filter(c => c.url.includes("/api/bot/equity/monthly")).map(c => c.url);
      await p.respond("/api/bot/equity/monthly", 200, {json.dumps(BOT_I27)});
      const ok = {{ hidden: p.el("boteq-months").hidden, note: p.el("boteq-months-note").textContent, html: p.el("boteq-months-body").innerHTML }};
      // Aggiornamento con il riquadro aperto: andamento e poi mesi; un 500 lascia i mesi di prima e dà «Riprova».
      await p.tick(); await p.respond("/api/status", 200, STATUS()); await p.respond("/api/logs", 200, LOGS());
      await p.respond("/api/bot/equity?", 200, {{ symbol: "SPY", initial_capital: 10000, source: "state_db", rows: [] }});
      await p.respond("/api/bot/equity/monthly", 500, {{}});
      const err = {{ note: p.el("boteq-months-note").textContent, kept: p.el("boteq-months-body").innerHTML === ok.html,
        button: (p.el("boteq-months-note").querySelector("button") || {{}}).textContent }};
      p.el("boteq-months-note").querySelector("button").click(); await p.settle();
      const retried = p.open("/api/bot/equity/monthly").length;
      return {{ before, q, ok, err, retried }};
    """)
    assert u["before"] == 0, "i mesi si chiedono dopo l'andamento, non insieme"
    assert len(u["q"]) == 1 and u["q"][0].endswith("/api/bot/equity/monthly"), u["q"]
    ok = u["ok"]
    assert not ok["hidden"] and ok["note"].startswith(BOT_MONTHS_RULE_TEXT) and "Fonte: dall'archivio del server" in ok["note"]
    assert "riserva" not in ok["note"]
    assert '<span class="badge danger">dati simulati</span>' in ok["html"] and "1 mese con cicli su dati simulati" in text_of(ok["html"])
    rows = {m: [text_of(c).strip() for c in re.findall(r"<t[hd][^>]*>.*?</t[hd]>", r)]
            for m, r in re.findall(r'<tr data-month="([\d-]+)">(.*?)</tr>', ok["html"])}
    assert rows == {"2026-01": ["2026-01", "+1,00", "+1,00", "2", "parziale"], "2026-02": ["2026-02", "+2,00", "-0,99", "2", "intero"],
                    "2026-04": ["2026-04", "+0,99", "+2,00", "2", "parziale: dopo una pausa · dati simulati (1 ciclo)"]}
    t = flat(ok["html"])
    assert "Mesi interi su dati veri 1 di 3" in t and "Media dei mesi interi bot +2,00% · B&H -0,99%" in t
    assert "Composto" in t and "bot +4,04% · B&H +2,00%" in t
    assert len(_bars(ok["html"])) == 6 and 'aria-labelledby="boteq-months-title"' in ok["html"]
    e = u["err"]
    assert e["kept"] and e["button"] == "Riprova" and e["note"].startswith("Mesi non disponibili (errore 500). Mesi mostrati: quelli di prima.")
    assert u["retried"] == 1


def test_page_bot_months_404_reserve_and_empty(page):
    u = page(f"""
      const open = async (p, prefix = "") => {{ p.el("boteq-box").open = true; p.el("boteq-box").listeners.toggle.forEach(f => f({{}})); await p.settle();
        await p.respond(prefix + "/api/bot/equity?", 200, {{ symbol: "SPY", initial_capital: 10000, source: "memory", rows: [] }}); }};
      const a = await loaded(); await open(a);
      await a.respond("/api/bot/equity/monthly", 404, {{ detail: "Not Found" }});
      const notFound = {{ note: a.el("boteq-months-note").textContent, body: a.el("boteq-months-body").textContent }};
      const b = await loaded(); await open(b);
      await b.respond("/api/bot/equity/monthly", 200, {json.dumps({**BOT_I27, "reserve": True, "source": "memory", "notes": ["Dalla memoria del server: solo gli ultimi cicli (al massimo 2000), si azzera al riavvio"]})});
      const reserve = b.el("boteq-months-note").textContent;
      const c = await loaded(); await open(c);
      await c.respond("/api/bot/equity/monthly", 200, {json.dumps({**BOT_I27, **BOT_MONTH_EXPECTED["empty"]})});
      const c2 = await loaded(); await open(c2);
      await c2.respond("/api/bot/equity/monthly", 200, {{ months: "x" }});
      return {{ notFound, reserve, empty: c.el("boteq-months-body").textContent, bad: c2.el("boteq-months-note").textContent }};
    """)
    assert u["notFound"]["note"].startswith("Mesi non disponibili: il server non ha ancora /api/bot/equity/monthly.")
    assert u["notFound"]["body"] == ""
    assert "Conto di riserva (Render), separato da quello della VM: i mesi sono di quel conto." in u["reserve"]
    assert "Fonte: dalla memoria del server: solo gli ultimi cicli." in u["reserve"] and "al massimo 2000" in u["reserve"]
    assert u["empty"] == "Nessun ciclo registrato: i mesi compaiono dopo il primo ciclo del bot."
    assert u["bad"].startswith("Mesi non disponibili: risposta non valida.")


def test_page_bot_months_say_how_many_months_the_means_use(page):
    # full_months conta anche i mesi interi senza rendimento: la pagina non deve far credere che la media sia su quelli.
    bodies = {name: {**BOT_I27, **BOT_MONTH_EXPECTED[name]} for name in ("base", "extreme", "extreme_sums")}
    bodies["edge"] = {**BOT_I27, **bot_monthly(BOT_MONTH_EDGE_ROWS)}
    u = page(f"""
      const out = {{}};
      for (const [name, body] of Object.entries({json.dumps(bodies)})) {{
        const p = await loaded();
        p.el("boteq-box").open = true; p.el("boteq-box").listeners.toggle.forEach(f => f({{}})); await p.settle();
        await p.respond("/api/bot/equity?", 200, {{ symbol: "SPY", initial_capital: 10000, source: "state_db", rows: [] }});
        await p.respond("/api/bot/equity/monthly", 200, body);
        out[name] = p.el("boteq-months-body").innerHTML;
      }}
      return out;
    """)
    t = {k: flat(v) for k, v in u.items()}
    assert "Media dei mesi interi bot +2,00% · B&H -0,99% Composto" in t["base"] and "media su" not in t["base"]
    # extreme: 3 mesi interi, febbraio senza rendimento del bot e aprile senza quello del B&H; composti null.
    assert "Mesi interi su dati veri 3 di 5" in t["extreme"]
    assert "(media su 2 mesi: gli altri mesi interi non hanno un rendimento)" in t["extreme"]
    assert "Composto bot — · B&H —" in t["extreme"] and "—%" not in t["extreme"]
    # extreme_sums: tutti i mesi interi hanno un rendimento, ma la somma del B&H supera 1.8e308: media null, nessun conteggio.
    assert "media su" not in t["extreme_sums"] and "B&H — " in t["extreme_sums"] and "Infinity" not in t["extreme_sums"]
    assert "(media su 1 mese per il bot e 2 mesi per il B&H: gli altri mesi interi non hanno un rendimento)" in t["edge"]
    assert "Righe scartate 14" in t["edge"]


def test_page_static_bot_months_use_every_row_of_the_csv(page):
    # 1 500 righe orarie dal 1° gennaio: con le ultime 1000 (come l'andamento) gennaio sparirebbe.
    lines = ["timestamp,price,cash,equity,position,action,data_source,orders_blocked"]
    for i in range(1500):
        day, hour = divmod(i, 24)
        month, dom = (1, day + 1) if day < 31 else (2, day - 30) if day < 59 else (3, day - 58)
        lines.append(f"2026-{month:02d}-{dom:02d}T{hour:02d}:00:00+00:00,{100 + i / 100},0,{10000 + i},1,HOLD,yahoo,false")
    csv = "\\n".join(lines)
    u = page(f"""
      const s = makePage({{ staticSite: true }}); await s.settle();
      const got = s.run('staticGet("/api/bot/equity/monthly", new URLSearchParams())');
      await s.settle();
      const call = s.calls.find(c => c.url.includes("state/equity.csv"));
      call.done = true; call.resolve({{ ok: true, status: 200, text: async () => "{csv}" }});
      const missing = s.run('staticGet("/api/bot/equity/monthly", new URLSearchParams())');
      await s.settle();
      const call2 = s.calls.filter(c => c.url.includes("state/equity.csv"))[1];
      call2.done = true; call2.resolve({{ ok: false, status: 404, text: async () => "" }});
      return {{ got: await got, missing: await missing }};
    """)
    b = u["got"]["body"]
    assert u["got"]["status"] == 200 and b["source"] == "equity.csv" and b["reserve"] is False and b["rule"] == BOT_MONTHS_RULE_TEXT
    assert [m["month"] for m in b["months"]] == ["2026-01", "2026-02", "2026-03"] and b["cycles"] == 1500
    assert b["first"] == "2026-01-01T00:00:00+00:00" and b["notes"] == [] and b["initial_capital"] is None
    m = u["missing"]
    assert m["status"] == 200 and m["body"]["months"] == [] and m["body"]["summary"]["months"] == 0


# ------------------------------------------------ Correzioni della revisione del giro 11 (Lotto C)
BOT_OPEN_JS = """
      p.el("boteq-box").open = true; p.el("boteq-box").listeners.toggle.forEach(f => f({})); await p.settle();
      const round = async (status, body) => {
        await p.respond("/api/bot/equity?", 200, { symbol: "SPY", initial_capital: 10000, source: "state_db", rows: [] });
        await p.respond("/api/bot/equity/monthly", status, body);
      };
      const tick = async () => { await p.tick(); await p.respond("/api/status", 200, STATUS()); await p.respond("/api/logs", 200, LOGS()); };
"""


def test_page_bot_months_same_answer_does_not_redraw_the_scrolling_regions(page):
    # Con il riquadro aperto refresh() richiede i mesi ogni 10 s: con la stessa risposta il corpo non si riscrive (le
    # regioni #boteq-months-chart e #boteq-months-table restano gli stessi nodi: scorrimento di lato e fuoco non si
    # perdono). Una risposta diversa, o i mesi di nuovo dopo «Nessun ciclo», si disegnano.
    other = {**BOT_I27, "months": BOT_I27["months"][:2]}
    u = page(f"""
      const p = await loaded();
      {BOT_OPEN_JS}
      await round(200, {json.dumps(BOT_I27)});
      const box = p.el("boteq-months-body"), html = box.innerHTML, first = box.writes;
      await tick(); await round(200, {json.dumps(BOT_I27)});
      await tick(); await round(200, {json.dumps(BOT_I27)});
      const same = {{ writes: box.writes, html: box.innerHTML === html }};
      await tick(); await round(200, {json.dumps(other)});
      const changed = {{ writes: box.writes, html: box.innerHTML !== html }};
      await tick(); await round(200, {json.dumps({**BOT_I27, **BOT_MONTH_EXPECTED["empty"]})});
      const empty = box.textContent;
      await tick(); await round(200, {json.dumps(BOT_I27)});
      const back = {{ writes: box.writes, html: box.innerHTML === html }};
      // I27 → «Nessun ciclo» → lo stesso I27: l'ultimo disegno è proprio I27, eppure il corpo (ora testo) va riscritto.
      await tick(); await round(200, {json.dumps({**BOT_I27, **BOT_MONTH_EXPECTED["empty"]})});
      const empty2 = box.textContent;
      await tick(); await round(200, {json.dumps(BOT_I27)});
      return {{ first, same, changed, empty, back, empty2, again: {{ writes: box.writes, html: box.innerHTML === html,
                table: box.innerHTML.includes('id="boteq-months-table"') && box.textContent.includes("2026-") }} }};
    """)
    assert u["first"] == 1 and u["same"] == {"writes": 1, "html": True}, u
    assert u["changed"] == {"writes": 2, "html": True}, u
    assert u["empty"] == "Nessun ciclo registrato: i mesi compaiono dopo il primo ciclo del bot."
    assert u["back"] == {"writes": 3, "html": True}, "dopo il testo «Nessun ciclo» i mesi uguali a prima si ridisegnano"
    assert u["empty2"] == u["empty"], u["empty2"]
    assert u["again"] == {"writes": 4, "html": True, "table": True}, "I27 → «Nessun ciclo» → I27: il corpo torna alla tabella"
    assert '<div id="boteq-months-body" tabindex="-1"></div>' in HTML


def test_page_bot_months_new_cycles_keep_side_scroll_and_focus(page):
    # Sulla VM il mese in corso cambia a ogni ciclo (cycles, rendimenti): il corpo si riscrive e le regioni che scorrono
    # sono nodi nuovi. Scorrimento di lato e fuoco su #boteq-months-table devono restare, non tornare a zero / sul body.
    more = {**BOT_I27, "months": [*BOT_I27["months"][:-1], {**BOT_I27["months"][-1], "cycles": BOT_I27["months"][-1]["cycles"] + 1}]}
    u = page(f"""
      const p = await loaded();
      {BOT_OPEN_JS}
      await round(200, {json.dumps(BOT_I27)});
      const box = p.el("boteq-months-body"), region = (id) => box.querySelectorAll(".scroll[id]").find(e => e.id === id);
      const table0 = region("boteq-months-table"), chart0 = region("boteq-months-chart");
      table0.scrollLeft = 140; chart0.scrollLeft = 75; table0.focus();
      const writes0 = box.writes;
      await tick(); await round(200, {json.dumps(more)});
      const doc = p.ctx.document, table1 = region("boteq-months-table"), chart1 = region("boteq-months-chart");
      return {{ redrawn: box.writes - writes0, fresh: table1 !== table0 && chart1 !== chart0,
                table: table1.scrollLeft, chart: chart1.scrollLeft, focus: doc.activeElement === table1,
                focusId: doc.activeElement && doc.activeElement.id }};
    """)
    assert u["redrawn"] == 1 and u["fresh"], "i cicli nuovi dell'ultimo mese riscrivono il corpo (nodi nuovi)"
    assert u["table"] == 140 and u["chart"] == 75, u
    assert u["focus"] and u["focusId"] == "boteq-months-table", u


def test_page_bot_months_retry_says_retrying_and_keeps_the_focus(page):
    u = page(f"""
      const p = await loaded();
      {BOT_OPEN_JS}
      await round(500, {{}});
      const note = p.el("boteq-months-note"), first = note.querySelector("button");
      first.focus(); first.click(); await p.settle();
      const during = {{ text: first.textContent, aria: first.getAttribute("aria-disabled"), open: p.open("/api/bot/equity/monthly").length }};
      first.click(); await p.settle();   // un secondo clic durante l'attesa non fa partire un'altra richiesta
      const twice = p.open("/api/bot/equity/monthly").length;
      await p.respond("/api/bot/equity/monthly", 503, {{}});
      const second = note.querySelector("button"), active = p.run("document.activeElement");
      const failed = {{ fresh: second !== first, focused: active === second, text: second.textContent, aria: second.getAttribute("aria-disabled") }};
      second.click(); await p.settle();
      await p.respond("/api/bot/equity/monthly", 200, {json.dumps(BOT_I27)});
      const ok = {{ focus: p.run("document.activeElement && document.activeElement.id"), button: !!note.querySelector("button") }};
      // Nell'attesa la persona va su un campo del backtest: il fuoco resta lì, sia se va male sia se va bene.
      await tick(); await round(500, {{}});
      note.querySelector("button").focus(); note.querySelector("button").click(); await p.settle();
      p.el("bt-symbol").focus();
      await p.respond("/api/bot/equity/monthly", 500, {{}});
      const away1 = p.run("document.activeElement.id");
      note.querySelector("button").click(); await p.settle();
      await p.respond("/api/bot/equity/monthly", 200, {json.dumps(BOT_I27)});
      return {{ during, twice, failed, ok, away1, away2: p.run("document.activeElement.id") }};
    """)
    assert u["during"] == {"text": "Riprovo…", "aria": "true", "open": 1} and u["twice"] == 1, u
    assert u["failed"] == {"fresh": True, "focused": True, "text": "Riprova", "aria": None}, u["failed"]
    assert u["ok"] == {"focus": "boteq-months-body", "button": False}, "riuscito: il fuoco va sul contenuto, non sul body"
    assert u["away1"] == "bt-symbol" and u["away2"] == "bt-symbol", u


def test_page_bot_months_same_error_keeps_the_retry_button_and_its_focus(page):
    # Con il riquadro aperto refresh() richiede i mesi ogni 10 s. Se l'errore resta lo stesso, la nota non si riscrive
    # (come setState() con noteKey): il pulsante «Riprova» che ha il fuoco resta lo stesso nodo, il fuoco non cade sul
    # body. Un errore diverso aggiorna la nota (pulsante nuovo).
    u = page(f"""
      const p = await loaded();
      {BOT_OPEN_JS}
      await round(500, {{}});
      const note = p.el("boteq-months-note"), first = note.querySelector("button");
      first.focus(); first.click(); await p.settle();
      await p.respond("/api/bot/equity/monthly", 500, {{}});        // «Riprova» con lo stesso errore
      const retried = note.querySelector("button");
      const afterRetry = {{ same: retried === first, focused: p.run("document.activeElement") === retried,
                           text: retried.textContent, aria: retried.getAttribute("aria-disabled") }};
      await tick(); await round(500, {{}});                           // giro automatico, stesso errore
      const kept = note.querySelector("button");
      const round2 = {{ same: kept === retried, focused: p.run("document.activeElement") === kept, text: kept.textContent,
                        label: kept.getAttribute("aria-label"), note: note.textContent }};
      await tick(); await round(503, {{}});                           // errore diverso: la nota si aggiorna
      const changed = note.querySelector("button");
      return {{ afterRetry, round2, other: {{ fresh: changed !== kept, note: note.textContent, text: changed.textContent,
                                            label: changed.getAttribute("aria-label") }} }};
    """)
    assert u["afterRetry"] == {"same": True, "focused": True, "text": "Riprova", "aria": None}, u["afterRetry"]
    r = u["round2"]
    assert r["same"] and r["focused"], "stesso errore al giro dopo: stesso pulsante, fuoco ancora lì"
    assert r["text"] == "Riprova" and r["label"] == "Riprova: mesi del bot", r
    assert r["note"].startswith("Mesi non disponibili (errore 500).") and r["note"].count("Mesi non disponibili") == 1, r
    o = u["other"]
    assert o["fresh"] and o["note"].startswith("Mesi non disponibili (errore 503).") and "errore 500" not in o["note"], o
    assert o["text"] == "Riprova" and o["label"] == "Riprova: mesi del bot", o


def test_page_risk_class_of_buy_and_hold_without_profile_is_a_dash(page):
    u = page(f"""
      const out = [];
      for (const bench of [null, "x", [1]]) {{
        const p = await loaded();
        await p.backtested(BT({{}}, {{ risk_profile: {{ ...{json.dumps(R11_RISK)}, benchmark: bench }} }}));
        out.push({{ body: p.el("more-stats-risk-body").innerHTML, line: p.el("bt-risk").innerHTML }});
      }}
      return out;
    """)
    for o in u:
        rows = {f: [text_of(c).strip() for c in re.findall(r"<t[hd][^>]*>.*?</t[hd]>", r)]
                for f, r in re.findall(r'<tr data-field="(\w+)">(.*?)</tr>', o["body"])}
        assert rows["level"] == ["Classe", "intermedio (né prudente né aggressivo)", "—"], rows["level"]
        assert "null" not in o["body"] and "Buy &amp; Hold:" not in o["line"], o


def test_page_relative_note_few_bars_once_and_notes_end_with_a_period(page):
    # Riproduzione: SPY 1d, period=1mo, short_window=2, long_window=3 (dati mock): 18 barre, few_bars e la nota del server.
    from fastapi.testclient import TestClient

    import main
    from web.report import REL_FLAT_STRATEGY_TEXT, RELATIVE_METHOD

    with TestClient(main.app) as client:
        rel = client.get("/api/backtest", params={"symbol": "SPY", "interval": "1d", "period": "1mo", "short_window": 2,
                                                  "long_window": 3}).json()["relative_metrics"]
    assert rel["few_bars"] is True and rel["notes"] == ["Meno di 30 barre: stime poco affidabili"], rel
    two = {**rel, "notes": rel["notes"] + [REL_FLAT_STRATEGY_TEXT]}
    old = {**rel, "notes": []}   # API senza la nota: la pagina dice lei «Poche barre»
    u = page(f"""
      const out = [];
      for (const rel of {json.dumps([rel, two, old])}) {{
        const p = await loaded();
        await p.backtested(BT({{}}, {{ relative_metrics: rel }}));
        out.push(p.el("more-stats-relative-note").textContent);
      }}
      return out;
    """)
    assert u[0] == "Meno di 30 barre: stime poco affidabili. Metodo: " + RELATIVE_METHOD, u[0]
    assert u[1] == ("Meno di 30 barre: stime poco affidabili. " + REL_FLAT_STRATEGY_TEXT + ". Metodo: " + RELATIVE_METHOD), u[1]
    assert u[2] == "Poche barre: stime poco affidabili. Metodo: " + RELATIVE_METHOD, u[2]
    assert all(t.count("poco affidabili") == 1 for t in u), u


@needs_node
def test_month_bars_aria_label_singular_and_plural_partial():
    one = [{"month": "2025-01", "return_pct": 1, "benchmark_pct": 2}, {"month": "2025-02", "return_pct": -1, "benchmark_pct": 1}]
    a1 = run_js(f'monthBarsSvg(monthBars({json.dumps(one)}, {{ partial_months: ["2025-01"] }}), {{ id: "t" }})')
    a2 = run_js(f'monthBarsSvg(monthBars({json.dumps(one)}, {{ partial_months: ["2025-01", "2025-02"] }}), {{ id: "t" }})')
    assert 'aria-label="2 mesi, 1 parziale;' in a1, a1[:300]
    assert 'aria-label="2 mesi, 2 parziali;' in a2, a2[:300]


@needs_node
def test_smoke_static_bot_month_cycles_use_the_page_number_format():
    # La pagina scrive i cicli con num() (separatore delle migliaia): lo smoke li confronta nello stesso formato.
    # Anche i cicli simulati (mock_cycles) nelle note, e in entrambi gli smoke (con e senza server).
    for name in ("smoke_static.sh", "smoke_dashboard.sh"):
        s = (ROOT / "tools" / name).read_text(encoding="utf-8")
        assert 'str(m["cycles"])' not in s and 'it(m["cycles"], 0)' in s, name
        assert '%d %s)" % (m["mock_cycles"]' not in s and 'it(m["mock_cycles"], 0)' in s, name
        src = re.search(r"^def it\(v, d=2, sign=False\):\n(?:    .*\n)+", s, re.M).group(0)
        scope = {}
        exec(src, scope)
        for v in (0, 1, 7, 999, 1000, 1234, 1234567):
            assert scope["it"](v, 0) == run_js(f"num({v})"), (name, v)
        assert scope["it"](None, 0) == run_js("num(null)") == "—", name


# ------------------------------------------- Voce 88: trade chiusi minimi e «campione piccolo» negli studi
_EXCLUDED_HOLDOUT = {**HOLDOUT, "min_round_trips": 30, "chosen_index": 1, "chosen": {"short_window": 20, "long_window": 100},
                     "candidates": [{"parameters": {"short_window": 5, "long_window": 50}, "score": 0.4, "usable": True, "excluded": True,
                                     "excluded_reason": "esclusa: 2 trade chiusi", "sample_warning": True,
                                     "training": {**_TRAIN, "round_trips": 2}},
                                    {"parameters": {"short_window": 20, "long_window": 100}, "score": 0.2, "usable": True,
                                     "excluded": False, "sample_warning": False, "training": {**_TRAIN, "round_trips": 41}}]}


def test_holdout_panel_has_the_min_trades_field():
    box = re.search(r'<details id="study-holdout"[^>]*>(.*?)</details>', HTML, re.S).group(1)
    m = re.search(r'<label>Trade chiusi minimi[^<]*<input id="ho-min-trades" type="text" inputmode="numeric" autocomplete="off"[^>]*>', box)
    assert m, "campo «Trade chiusi minimi» mancante"
    assert box.index('id="ho-min-trades"') < box.index('id="study-holdout-body"')


@needs_node
def test_check_holdout_sends_min_round_trips_only_when_positive():
    u = run_js("""[checkHoldout("grid", "", ""), checkHoldout("grid", "", "0"), checkHoldout("grid", "", " 30 "),
                   checkHoldout("grid", "", "500"), checkHoldout("grid", "", "501"), checkHoldout("grid", "", "-1"),
                   checkHoldout("grid", "", "x"), checkHoldout("grid", "", "2,5"), checkHoldout("genetic", "7", "12")]""")
    assert u[0] == {"value": {}} and u[1] == {"value": {}}, "vuoto e 0: la richiesta di sempre"
    assert u[2] == {"value": {"min_round_trips": "30"}} and u[3] == {"value": {"min_round_trips": "500"}}
    for bad in u[4:8]:
        assert bad == {"error": "Trade chiusi minimi: scrivi un numero intero tra 0 e 500.", "field": "ho-min-trades"}, bad
    assert u[8] == {"value": {"method": "genetic", "seed": "7", "min_round_trips": "12"}}


@needs_node
def test_holdout_html_marks_small_samples_and_excluded_rows():
    esc = re.search(r"^const esc = .*$", SCRIPT, re.M).group(0).replace("const esc", "globalThis.esc")
    h = run_js("(() => { %s; return [holdoutHtml(%s), holdoutHtml(%s)]; })()" % (esc, json.dumps(_EXCLUDED_HOLDOUT), json.dumps(HOLDOUT)))
    first, plain = h
    rows = re.findall(r"<tr[^>]*>.*?</tr>", re.search(r"<tbody>.*?</tbody>", first).group(0))
    assert "excluded" in rows[0] and "esclusa: 2 trade chiusi" in rows[0] and "campione piccolo" in rows[0]
    assert "excluded" not in rows[1] and "esclusa" not in rows[1] and "campione piccolo" not in rows[1] and "scelto" in rows[1]
    assert "Trade chiusi minimi nel training: 30" in text_of(first)
    assert "esclusa" not in plain and "Trade chiusi minimi" not in plain, "opzione spenta: la pagina di sempre"


@needs_node
def test_holdout_html_warns_when_the_chosen_row_is_a_small_sample():
    esc = re.search(r"^const esc = .*$", SCRIPT, re.M).group(0).replace("const esc", "globalThis.esc")
    small = {**HOLDOUT, "candidates": [{**HOLDOUT["candidates"][0], "sample_warning": True}, HOLDOUT["candidates"][1]]}
    h = run_js("(() => { %s; return holdoutHtml(%s); })()" % (esc, json.dumps(small)))
    assert '<span class="badge warn">campione piccolo</span><span>La combinazione scelta ha meno di 30 trade chiusi sul training' in h


def test_grid_html_marks_small_samples_on_the_cells(page):
    cells = [dict(c) for c in GRID["cells"]]
    cells[1].update(round_trips=3, sample_warning=True)
    cells[0].update(round_trips=40, sample_warning=False)
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      p.el("study-grid").open = true; p.el("study-grid").listeners.toggle.forEach(f => f({{}})); await p.settle();
      await p.respond("/api/backtest/grid", 200, {json.dumps({**GRID, "cells": cells})});
      return p.el("study-grid-body").innerHTML;
    """)
    assert u.count("campione piccolo") == 1
    assert "6 ordini, 3 trade chiusi" in u and "12 ordini, 40 trade chiusi" in u
    assert 'class="badge warn">campione piccolo</span>' in u


def test_page_min_trades_is_sent_checked_and_cleared(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      const open = (id) => {{ p.el(id).open = true; p.el(id).listeners.toggle.forEach(f => f({{}})); }};
      open("study-holdout"); await p.settle();
      const first = p.query("/api/backtest/holdout");
      await p.respond("/api/backtest/holdout", 200, {json.dumps(HOLDOUT)});
      p.el("ho-min-trades").value = " 30 "; p.change("ho-min-trades", " 30 "); await p.settle();
      const thirty = p.query("/api/backtest/holdout");
      await p.respond("/api/backtest/holdout", 200, {json.dumps(_EXCLUDED_HOLDOUT)});
      const html = p.el("study-holdout-body").innerHTML;
      const before = p.sentTo("/api/backtest/holdout");
      p.el("ho-min-trades").value = "501"; p.change("ho-min-trades", "501"); await p.settle();
      const bad = {{ sent: p.sentTo("/api/backtest/holdout") - before, invalid: p.el("ho-min-trades").getAttribute("aria-invalid"),
                    text: p.el("study-holdout-body").textContent }};
      p.el("ho-min-trades").value = ""; p.change("ho-min-trades", ""); await p.settle();
      const cleared = p.query("/api/backtest/holdout");
      return {{ first, thirty, html, bad, cleared, valid: p.el("ho-min-trades").getAttribute("aria-invalid") }};
    """)
    assert u["first"] == FIRST_QUERY and u["cleared"] == FIRST_QUERY
    assert u["thirty"] == {**FIRST_QUERY, "min_round_trips": "30"}
    assert "esclusa: 2 trade chiusi" in u["html"]
    assert u["bad"] == {"sent": 0, "invalid": "true", "text": "Errore: Trade chiusi minimi: scrivi un numero intero tra 0 e 500."}
    assert u["valid"] is None


# ------------------------------------------- Voce 76: «Strategie da confrontare» in «Training e test»
_TWO = {**HOLDOUT, "chosen": {"strategy": "rsi_macd_fuzzy"}, "chosen_strategy": "rsi_macd_fuzzy", "chosen_index": 1,
        "strategy_counts": {"moving_average_crossover": 0, "rsi_macd_fuzzy": 1}, "candidates_count": 2,
        "selection_note": "Più candidati rendono più ottimista il punteggio di training: conta solo il test",
        "candidates": [{"parameters": {"strategy": "moving_average_crossover", "short_window": 5, "long_window": 50}, "score": 0.0001,
                        "usable": False, "training": _TRAIN, "sample_warning": True},
                       {"parameters": {"strategy": "rsi_macd_fuzzy"}, "score": 0.0001, "usable": False, "training": _TRAIN,
                        "sample_warning": True}]}


def test_holdout_panel_has_the_strategies_to_compare():
    box = re.search(r'<details id="study-holdout"[^>]*>(.*?)</details>', HTML, re.S).group(1)
    assert re.search(r'<label>Strategie da confrontare[^<]*<select id="ho-strategies" multiple', box), "scelta multipla mancante"
    assert box.index('id="ho-strategies"') < box.index('id="study-holdout-body"')


@needs_node
def test_check_holdout_sends_strategies_only_with_the_grid():
    u = run_js("""[checkHoldout("grid", "", "", ["moving_average_crossover", "rsi_macd_fuzzy"]), checkHoldout("grid", "", "", []),
                   checkHoldout("grid", "", "", ["a", "b", "c", "d", "e"]), checkHoldout("genetic", "7", "", ["rsi_macd_fuzzy"]),
                   checkHoldout("grid", "", "20", ["rsi_macd_fuzzy"])]""")
    assert u[0] == {"value": {"strategies": "moving_average_crossover,rsi_macd_fuzzy"}}
    assert u[1] == {"value": {}}, "nessuna scelta: la richiesta di sempre (solo medie mobili)"
    assert u[2] == {"error": "Strategie da confrontare: al massimo 4.", "field": "ho-strategies"}
    assert u[3] == {"value": {"method": "genetic", "seed": "7"}}, "con la ricerca genetica le strategie non si mandano"
    assert u[4] == {"value": {"min_round_trips": "20", "strategies": "rsi_macd_fuzzy"}}


@needs_node
def test_holdout_html_shows_the_chosen_strategy_the_fold_table_and_the_note():
    esc = re.search(r"^const esc = .*$", SCRIPT, re.M).group(0).replace("const esc", "globalThis.esc")
    h = run_js("(() => { %s; return [holdoutHtml(%s), holdoutHtml(%s)]; })()" % (esc, json.dumps(_TWO), json.dumps(HOLDOUT)))
    t = text_of(h[0])
    assert "Strategia scelta: RSI + MACD + stocastico (regole fuzzy)." in t
    assert ("Scelte per strategia: Incrocio di medie mobili (SMA) 0, RSI + MACD + stocastico (regole fuzzy) 1" in t)
    assert "Più candidati rendono più ottimista il punteggio di training: conta solo il test." in t
    assert "Per taglio" in t and "taglio unico" in t, "tabella per fold: l'holdout è un taglio solo"
    assert "SMA 5/50" in t and "RSI + MACD" in text_of(re.search(r"<tbody>.*?</tbody>", h[0], re.S).group(0))
    assert "Strategia scelta" not in text_of(h[1]) and "Per taglio" not in text_of(h[1]), "senza strategie: la pagina di sempre"


def test_page_strategies_are_listed_from_the_catalog_sent_and_off_with_the_genetic_search(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      const names = p.el("ho-strategies").options.map(o => o.value);
      const open = (id) => {{ p.el(id).open = true; p.el(id).listeners.toggle.forEach(f => f({{}})); }};
      open("study-holdout"); await p.settle();
      const first = p.query("/api/backtest/holdout");
      await p.respond("/api/backtest/holdout", 200, {json.dumps(HOLDOUT)});
      p.el("ho-strategies").options.forEach(o => {{ o.selected = true; }});
      (p.el("ho-strategies").listeners.change || []).forEach(f => f({{}})); await p.settle();
      const both = p.query("/api/backtest/holdout");
      await p.respond("/api/backtest/holdout", 200, {json.dumps(_TWO)});
      const html = p.el("study-holdout-body").innerHTML;
      p.change("ho-method", "genetic"); await p.settle();
      const genetic = p.query("/api/backtest/holdout"), off = p.el("ho-strategies").disabled;
      p.change("ho-method", "grid"); await p.settle();
      return {{ names, first, both, html, genetic, off, on: p.el("ho-strategies").disabled }};
    """)
    assert u["names"] == ["moving_average_crossover", "rsi_macd_fuzzy"]
    assert u["first"] == FIRST_QUERY
    assert u["both"] == {**FIRST_QUERY, "strategies": "moving_average_crossover,rsi_macd_fuzzy"}
    assert "Strategia scelta: " in text_of(u["html"])
    assert u["genetic"] == {**FIRST_QUERY, "method": "genetic", "seed": "12345"} and u["off"] is True and u["on"] is False


# ------------------------------------------- Voce 95: «Scelta del migliore» (punteggio o Empirical Bayes)
_EB_ROW = lambda raw, se, shr, n: {"raw_pct": raw, "std_error_pct": se, "shrunk_pct": shr,
                                   "reduction_pct": None if shr is None else raw - shr, "n": n}
_EB = {**HOLDOUT, "select": "eb", "chosen_reason": "eb_best",
       "eb": {"m_pct": 0.4, "tau2": 1.5, "pool": 2, "chosen_raw_pct": 2.5, "chosen_shrunk_pct": 1.25, "chosen_reduction_pct": 1.25,
              "test_avg_trade_pct": -0.75, "note": "I candidati vicini sono correlati: la correzione è un'indicazione, non è esatta"},
       "candidates": [{**HOLDOUT["candidates"][0], "eb": _EB_ROW(2.5, 1.0, 1.25, 8)},
                      {**HOLDOUT["candidates"][1], "eb": None}]}


def test_holdout_panel_has_the_choice_of_the_best():
    box = re.search(r'<details id="study-holdout"[^>]*>(.*?)</details>', HTML, re.S).group(1)
    assert re.search(r'<label>Scelta del migliore[^<]*<select id="ho-select"', box)
    assert 'fillSelect("ho-select", { score: "Punteggio (Jesse, Sharpe o rendimento)", eb: "Rendimento per trade corretto (Empirical Bayes)" }, "score", false)' in SCRIPT


@needs_node
def test_check_holdout_sends_select_only_for_eb():
    u = run_js("""[checkHoldout("grid", "", "", [], "eb"), checkHoldout("grid", "", "", [], "score"), checkHoldout("grid", "", "", []),
                   checkHoldout("genetic", "7", "", [], "eb")]""")
    assert u[0] == {"value": {"select": "eb"}} and u[1] == {"value": {}} and u[2] == {"value": {}}
    assert u[3] == {"value": {"method": "genetic", "seed": "7", "select": "eb"}}


@needs_node
def test_holdout_html_shows_raw_corrected_reduction_the_test_and_the_note_with_eb():
    esc = re.search(r"^const esc = .*$", SCRIPT, re.M).group(0).replace("const esc", "globalThis.esc")
    h = run_js("(() => { %s; return [holdoutHtml(%s), holdoutHtml(%s)]; })()" % (esc, json.dumps(_EB), json.dumps(HOLDOUT)))
    t = html.unescape(text_of(h[0]))
    for head in ("Per trade grezzo %", "Per trade corretto %", "Riduzione %"):
        assert head in t, head
    rows = [text_of(r) for r in re.findall(r"<tr[^>]*>.*?</tr>", re.search(r"<tbody>.*?</tbody>", h[0], re.S).group(0))]
    assert "+2,50" in rows[0] and "+1,25" in rows[0] and "1,25" in rows[0], rows[0]
    assert "—" in rows[1] and "scelto" in rows[0]
    assert "Scelta per rendimento medio per trade corretto (Empirical Bayes), non per punteggio" in t
    assert "Rendimento medio per trade nel test: -0,75%" in t, "il test accanto al corretto"
    assert "I candidati vicini sono correlati: la correzione è un'indicazione, non è esatta." in t
    assert "Per trade grezzo" not in text_of(h[1]) and "Empirical" not in text_of(h[1]), "senza eb: la pagina di sempre"


@needs_node
def test_holdout_html_explains_tau2_zero_and_a_negative_reduction_with_eb():
    esc = re.search(r"^const esc = .*$", SCRIPT, re.M).group(0).replace("const esc", "globalThis.esc")
    tie = {**_EB, "chosen_reason": "eb_tie_first_by_order", "eb": {**_EB["eb"], "tau2": 0.0}}
    neg = {**_EB, "eb": {**_EB["eb"], "chosen_raw_pct": 0.1, "chosen_shrunk_pct": 0.3, "chosen_reduction_pct": -0.2}}
    h = run_js("(() => { %s; return [holdoutHtml(%s), holdoutHtml(%s), holdoutHtml(%s)]; })()"
               % (esc, json.dumps(tie), json.dumps(neg), json.dumps(_EB)))
    t = [html.unescape(text_of(x)) for x in h]
    assert "τ²=0: tutti i candidati coincidono dopo la correzione, scelto il primo dell'elenco" in t[0]
    assert "τ²=0" not in t[1] and "τ²=0" not in t[2]
    assert "alzato dalla correzione di 0,20" in t[1] and "il grezzo è sotto la media" in t[1]
    assert "(riduzione 1,25)" in t[2] and "alzato dalla" not in t[2], "riduzione positiva: come prima"
    assert "negativa = alzato" in t[2], "intestazione della colonna"


def test_page_select_eb_is_sent_and_back_to_score_sends_nothing(page):
    u = page(f"""
      const p = await loaded();
      await p.backtested(BT());
      const open = (id) => {{ p.el(id).open = true; p.el(id).listeners.toggle.forEach(f => f({{}})); }};
      open("study-holdout"); await p.settle();
      const first = p.query("/api/backtest/holdout");
      await p.respond("/api/backtest/holdout", 200, {json.dumps(HOLDOUT)});
      p.change("ho-select", "eb"); await p.settle();
      const eb = p.query("/api/backtest/holdout");
      await p.respond("/api/backtest/holdout", 200, {json.dumps(_EB)});
      const html = p.el("study-holdout-body").innerHTML;
      p.change("ho-select", "score"); await p.settle();
      return {{ first, eb, back: p.query("/api/backtest/holdout"), html }};
    """)
    assert u["first"] == FIRST_QUERY and u["back"] == FIRST_QUERY
    assert u["eb"] == {**FIRST_QUERY, "select": "eb"}
    assert "Empirical Bayes" in text_of(u["html"])
