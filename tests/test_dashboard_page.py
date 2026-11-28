"""Dashboard (templates/dashboard.html): ogni sezione si carica per conto suo (punto 53 del Piano).

Controlli statici sulla pagina e, se c'è node (altrimenti saltate): le funzioni pure (date
relative, soglia «in ritardo», testo degli errori) e lo script vero della pagina eseguito
con un finto DOM e una fetch comandata dalla prova (errori per sezione, «Riprova», risposte
fuori ordine, server lento, timeout). Il browser vero lo provano tools/smoke_dashboard.sh e
tools/smoke_static.sh.
"""

import json
import re
import shutil
import subprocess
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
    out = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=30)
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

function makePage({ online = true, staticSite = false } = {}) {
  const els = {}, calls = [], timers = [], winListeners = {};
  let interval = null, now = Date.now(), timerId = 0;
  const net = { online };
  class El {
    constructor(tag, id = "") { Object.assign(this, { tagName: tag.toUpperCase(), id, children: [], _text: "", _html: "",
      attrs: {}, dataset: {}, hidden: false, className: "", value: "", style: {}, listeners: {}, type: "" }); }
    get textContent() { return this.children.length ? this.children.map(c => c.textContent).join("") : this._html ? this._html.replace(/<[^>]*>/g, "") : this._text; }
    set textContent(v) { this.children = []; this._html = ""; this._text = String(v); }
    get innerHTML() { return this._html; }
    set innerHTML(v) { this.children = []; this._text = ""; this._html = String(v); this.writes = (this.writes || 0) + 1;
      if ((this.times || []).includes(doc.activeElement)) doc.activeElement = null;   // l'elemento col fuoco non c'è più
      // Le date (<time class="ago">) del markup diventano elementi veri: servono al fuoco.
      this.times = [...this._html.matchAll(/<time class="ago"[^>]*datetime="([^"]*)"/g)].map(m => {
        const t = new El("time"); t.attrs.datetime = m[1]; return t; }); }
    append(...kids) { this.children.push(...kids); }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
    removeAttribute(k) { delete this.attrs[k]; }
    addEventListener(type, f) { (this.listeners[type] = this.listeners[type] || []).push(f); }
    click() { (this.listeners.click || []).forEach(f => f({})); }
    focus() { doc.activeElement = this; }
    closest() { return this.section || (this.section = new El("section")); }
    contains(other) { return other === this || this.children.some(c => c.contains(other)) || (this.times || []).includes(other); }
    querySelector(sel) {
      const hit = (e) => sel === "button" ? e.tagName === "BUTTON" : sel === "[role=alert]" ? e.attrs.role === "alert" : false;
      for (const c of this.children) { if (hit(c)) return c; const deep = c.querySelector(sel); if (deep) return deep; }
      return null;
    }
    querySelectorAll(sel) { return sel === "time.ago" ? this.times || [] : []; }
  }
  const doc = { baseURI: "http://pagina.test/", activeElement: null, head: new El("head"),
    getElementById: (id) => els[id] || (els[id] = new El("div", id)),
    querySelectorAll: () => [], createElement: (tag) => new El(tag) };
  const store = { getItem: () => null, setItem() {}, removeItem() {} };
  const ctx = { document: doc, navigator: { get onLine() { return net.online; } }, localStorage: store, sessionStorage: store,
    console, URL, URLSearchParams, AbortController,
    addEventListener: (type, f) => { (winListeners[type] = winListeners[type] || []).push(f); },
    setInterval: (f, ms) => { interval = { f, ms }; return 1; },
    setTimeout: (f, ms) => { timers.push({ f, ms, id: ++timerId }); return timerId; },
    clearTimeout: (id) => { const i = timers.findIndex(t => t.id === id); if (i >= 0) timers.splice(i, 1); },
    fetch: (url, opts = {}) => new Promise((resolve, reject) => {
      const call = { url: String(url), opts, resolve, reject, done: false };
      calls.push(call);
      if (opts.signal) opts.signal.addEventListener("abort", () => {
        if (call.done) return;
        call.done = true; const e = new Error("aborted"); e.name = "AbortError"; reject(e); });
    }),
    __now: () => now };
  ctx.window = ctx;
  if (staticSite) ctx.QTS_STATIC = { pyodide: "http://pagina.test/pyodide/", actions_url: "" };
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
  return { ctx, el, look, respond, fail, settle, open, net,
    run: (code) => vm.runInContext(code, ctx),
    tick: async () => { interval.f(); await settle(); },
    intervalMs: () => interval.ms,
    fireTimers: async () => { for (const t of timers.splice(0)) t.f(); await settle(); },
    advance: (seconds) => { now += seconds * 1000; },
    isoAgo: (seconds) => new Date(now - seconds * 1000).toISOString(),
    click: async (id) => { el(id + "-note").querySelector("button").click(); await settle(); },
    emit: async (type) => { (winListeners[type] || []).forEach(f => f({})); await settle(); } };
}

const STATUS = (extra = {}) => ({ running: false, symbol: "SPY", strategy: "moving_average_crossover",
  params: { short_window: 20, long_window: 50, fee_bps: 5 }, data_source: "mock", data_interval: "1d", data_period: "2y",
  last_data_source_used: "mock", data: {}, loop_interval_seconds: 60, started_at: null, last_run_at: null, cycles: 3,
  last_signal: null, last_error: null, account: { broker: "paper", cash: 10000, equity: 10000, positions: {}, orders: [] }, ...extra });
const LOGS = (message = "primo") => [{ timestamp: "2026-11-28T10:00:00+00:00", level: "INFO", message }];
// Pagina aperta con il primo caricamento già riuscito.
async function loaded(options, status = STATUS(), logs = LOGS()) {
  const page = makePage(options);
  await page.settle();
  await page.respond("/api/status", 200, status);
  await page.respond("/api/logs", 200, logs);
  return page;
}

(async () => {
  const scenario = new Function("makePage", "loaded", "STATUS", "LOGS", `return (async () => { ${process.argv[3]} })();`);
  console.log(JSON.stringify(await scenario(makePage, loaded, STATUS, LOGS)));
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
    assert "Comando non inviato (rete o server non raggiungibili)" in failed["msg"]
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
    assert u["msg"] == "Errore 401: API key mancante o non valida"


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
