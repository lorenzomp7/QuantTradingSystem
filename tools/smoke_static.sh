#!/usr/bin/env bash
# tools/smoke_static.sh — prova della dashboard statica (GitHub Pages senza VM) in un browser vero.
#
#   bash tools/smoke_static.sh                                # Pyodide dal CDN jsDelivr
#   PYODIDE_DIR=/tmp/pyodide bash tools/smoke_static.sh       # Pyodide da una cartella locale
#
# Costruisce il sito come .github/workflows/pages.yml in modalità statica: stato del bot
# da due cicli di tools/bot_once.py su dati mock e snapshot SPY (serie mock al posto di
# Yahoo). Lo serve in locale e, per due finestre (1280×800 e 390×844), controlla che:
# stato e log arrivino dai file, i pulsanti di controllo siano sostituiti dal rimando a
# GitHub Actions, il backtest calcolato nel browser dia gli stessi numeri del Python
# locale, il grafico e la tabella dei costi compaiano, la scheda del backtest (periodo
# valutato, regola d'esecuzione, altre statistiche, campione piccolo, tabella dei trade)
# mostri gli stessi dati del Python locale senza far scorrere la pagina di lato (anche le
# ipotesi del backtest con l'impronta dei dati calcolata da pandas 3 in Pyodide, il confronto
# con il Buy & Hold e «Mostra altre metriche»: Piano 20, 24, 51 e 57; costi e log aperti a
# 1280 e chiusi a 390 px), un
# parametro sbagliato mostri l'errore e la pagina non abbia errori. Due backtest chiesti
# mentre Python si carica lasciano in pagina solo l'ultimo. Il modulo del backtest (punto 7):
# un backtest settimanale (1wk, che con il pandas 3 di Pyodide prima falliva) uguale al Python
# locale, con l'avviso «dati simulati» e senza la data dello snapshot; un backtest con quota
# investita 50% e stop (Piano 13 e 37) uguale al Python locale, con i motivi d'uscita e BUY e SELL
# sulla stessa barra; «Usa la configurazione
# del bot» che porta nel modulo i valori di state/status.json (quota 50: il bot gira con
# POSITION_SIZE_PCT=50), porta gli stop del bot (giro 10) e lancia il backtest. Poi (punto 53 del Piano): state/logs.json che non
# arriva lascia in errore solo i Log e «Riprova» li ricarica dal clic; uno stato scritto 3 ore fa
# dà «aggiornato 3 ore fa» e il badge IN RITARDO. Salva gli screenshot. Esce con 1 al primo
# controllo fallito.
#
# PYODIDE_DIR: cartella estratta da pyodide-<versione>.tar.bz2 (release GitHub di Pyodide),
# con numpy e pandas; viene servita dalla stessa origine del sito.
# Giro 4: grafico dei prezzi (Lightweight Charts) controllato come nella dashboard, Subresource Integrity
# (una copia alterata della libreria viene rifiutata) e un backtest con il motore a eventi calcolato nel
# browser uguale al Python locale.
# Giro 6: holdout con la ricerca genetica in Pyodide uguale al Python locale, con il tempo stampato (voce 16);
# storico dei backtest nel browser (voce 21), per finestra: due backtest con SMA diverse, confronto di due
# prove con tabella e grafico, storico ancora presente alla seconda finestra, pagina che non scorre di lato.
# Giro 7: per finestra «Rifai con gli stessi dati» e «Rifai» dallo storico (voce 24, dataset=…) con le stesse metriche, un'impronta
# inventata che dà il testo 404 dell'API con «Rifai con i dati di oggi», la qualità delle candele di SPY con il calendario
# NYSE/Nasdaq (voce 25; utils/market_calendar.py nel manifesto) e nessuna richiesta a /api/jobs (voce 22: solo con il server).
# Giro 9: consenso tecnico senza server (15m e 1h «solo con il server», giornaliero calcolato in Pyodide uguale al Python
# locale, pulsante #rating-load che sparisce) e pivot classici sul grafico dei prezzi dopo il backtest.
# Giro 10: catalogo delle strategie da Python nel browser uguale a static_api.strategies(), backtest RSI/MACD (pandas 3) uguale
# al Python locale (pandas 2), lente → stesso motivo del Python locale (dati non di mercato), training/test e griglia bloccati
# con RSI, riga «Uscite della strategia» da state/status.json (il bot gira con STOP_LOSS_PCT=5 e TAKE_PROFIT_PCT=10, che
# «Usa la configurazione del bot» porta nel modulo) e uno status.json con last_signal = {"strategy_exit": {...}} soltanto
# (stop accesi, nessun segnale ancora): nessun errore, «Ultimo segnale» vuoto.
# Giro 11: metriche relative, profilo di rischio e riepilogo dei mesi del backtest nel browser (pandas 3) uguali al Python
# locale (pandas 2) e mostrati dalla pagina; «Mesi del bot» da tutte le righe di state/equity.csv (casi «gap» e «mock»
# della fixture condivisa) uguali a core.bot_months.bot_monthly; 1280 e 390 px senza scorrimento laterale.
# Altre variabili: PORT (10140), OUT_DIR (/tmp/qts-static), CHARTJS_FILE e ALLOW_NO_CHARTJS,
# LWC_FILE e ALLOW_NO_LWC come in tools/smoke_dashboard.sh (le copie locali stanno nel sito, stessa origine,
# e si caricano con l'integrity dei tag della pagina).
# Richiede agent-browser (npm i -g agent-browser && agent-browser install --with-deps).

set -euo pipefail
cd "$(dirname "$0")/.."

PORT="${PORT:-10140}"
OUT_DIR="${OUT_DIR:-/tmp/qts-static}"
SESSION="qts-static-$$"
PAGE_URL="http://127.0.0.1:${PORT}"
SITE="$OUT_DIR/site"
SERVER_PID=""

cleanup() {
  agent-browser --session "$SESSION" close >/dev/null 2>&1 || true
  [[ -n "$SERVER_PID" ]] && { kill "$SERVER_PID" 2>/dev/null || true; wait "$SERVER_PID" 2>/dev/null || true; }
}
trap cleanup EXIT

fail() { echo "✗ $*" >&2; exit 1; }
ok() { echo "✓ $*"; }
ab() { agent-browser --session "$SESSION" "$@"; }
js() { ab --json eval "$1" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps(d["data"]["result"]) if d.get("success") else sys.exit("eval fallito: %s" % d.get("error")))'; }

command -v agent-browser >/dev/null || fail "agent-browser non trovato: npm i -g agent-browser"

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
! curl -s -o /dev/null --max-time 2 "$PAGE_URL/" || fail "la porta $PORT è già in uso: usa PORT=…"

# ------------------------------------------------------------------ Sito
rm -rf "$OUT_DIR/state"
mkdir -p "$OUT_DIR/state"
# POSITION_SIZE_PCT=50: «Usa la configurazione del bot» deve portare nel modulo una quota diversa da 100; STOP_LOSS_PCT e
# TAKE_PROFIT_PCT (giro 10, I23): status.json ha strategy_exits, la riga dello stato e il pulsante li portano.
for _ in 1 2; do
  DATA_SOURCE=mock LOG_LEVEL=INFO POSITION_SIZE_PCT=50 STOP_LOSS_PCT=5 TAKE_PROFIT_PCT=10 python -m tools.bot_once --state-dir "$OUT_DIR/state" >/dev/null
done
python - "$OUT_DIR/state/data" <<'EOF'
import sys
from tools import data_snapshot
from utils import data_fetcher
# Niente rete: la serie mock prende il posto di Yahoo, il resto è il percorso vero.
data_fetcher.fetch_yahoo = lambda s, p, i: data_fetcher.generate_mock_ohlcv(s, p, i)
sys.exit(data_snapshot.main(["--out", sys.argv[1], "--symbols", "SPY"]))
EOF
# Giro 11 (I27): state/equity.csv con le righe dei casi «gap» e «mock» della fixture condivisa, al posto delle due righe di
# bot_once: più mesi, uno dopo una pausa e uno con cicli simulati, per i «Mesi del bot» senza server (check_round11_static).
# Le righe di «mock» vanno un anno più avanti: dopo quelle di «gap» (stessi mesi) e con una pausa in mezzo.
python - "$OUT_DIR/state/equity.csv" <<'EOF'
import csv, json, sys
from tools.bot_once import EQUITY_FIELDS
cases = {c["name"]: c for c in json.load(open("tests/fixtures/bot_months.json", encoding="utf-8"))}
later = lambda r: {**r, "timestamp": str(int(r["timestamp"][:4]) + 1) + r["timestamp"][4:]}
rows = cases["gap"]["rows"] + [later(r) for r in cases["mock"]["rows"]]
with open(sys.argv[1], "w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=EQUITY_FIELDS, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in EQUITY_FIELDS})
EOF
PYODIDE_URL="https://cdn.jsdelivr.net/pyodide/v314.0.8/full/"
[[ -n "${PYODIDE_DIR:-}" ]] && PYODIDE_URL="$PAGE_URL/pyodide/"
python -m tools.build_static_site --out "$SITE" --state "$OUT_DIR/state" --data "$OUT_DIR/state/data" \
  --actions-url "https://github.com/lorenzomp7/QuantTradingSystem/actions/workflows/pages.yml" \
  --pyodide-url "$PYODIDE_URL" >/dev/null
if [[ -n "${PYODIDE_DIR:-}" ]]; then
  [[ -f "$PYODIDE_DIR/pyodide.js" ]] || fail "PYODIDE_DIR senza pyodide.js: $PYODIDE_DIR"
  ln -s "$(cd "$PYODIDE_DIR" && pwd)" "$SITE/pyodide"
fi
if [[ -n "${CHARTJS_FILE:-}" ]]; then
  [[ -f "$CHARTJS_FILE" ]] || fail "CHARTJS_FILE non trovato: $CHARTJS_FILE"
  cp "$CHARTJS_FILE" "$SITE/chart.umd.js"
fi
if [[ -n "${LWC_FILE:-}" ]]; then
  [[ -f "$LWC_FILE" ]] || fail "LWC_FILE non trovato: $LWC_FILE"
  cp "$LWC_FILE" "$SITE/lwc.js"
  { cat "$LWC_FILE"; echo "/* copia alterata */"; } > "$SITE/lwc-alterato.js"
fi
STUDY_LOOK='(() => { const look = (id) => { const b = document.getElementById(id + "-body");
    return { table: !!b.querySelector("table"), busy: document.getElementById(id).getAttribute("aria-busy") === "true", text: b.textContent,
             rows: b.querySelectorAll("tbody tr").length }; };
  return { q: studyQuery ? studyQuery.toString() : "", ho: look("study-holdout"), mc: look("study-mc"), sig: look("study-signal"),
           s503: window.__s503 || 0, method: document.getElementById("mc-method").value,
           horizons: document.getElementById("sig-horizons").value }; })()'
# Copie locali delle librerie che il CDN non ha dato (rete chiusa), con l'integrity del tag della pagina.
# load_local_libs [rifai]: con «rifai» ridisegna anche il backtest.
load_local_libs() {
  js "(async () => {
    const want = [['Chart', 'chart.js@', '${CHARTJS_FILE:+chart.umd.js}'], ['LightweightCharts', 'lightweight-charts@', '${LWC_FILE:+lwc.js}']];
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
    if (loaded.length && '${1:-}' === 'rifai') await backtest();
    return loaded;
  })()"
}
# Calendari delle borse (giro 7, voce 25, I18): il modulo è nel sito, così la qualità delle candele li usa anche nel browser.
python3 -c 'import json,sys; m=json.load(open(sys.argv[1])); assert "utils/market_calendar.py" in m["files"], m["files"]' "$SITE/py/manifest.json" \
  || fail "py/manifest.json senza utils/market_calendar.py (calendari delle borse)"
ok "sito statico in $SITE (Pyodide: $PYODIDE_URL)"

# Numeri attesi: lo stesso modulo eseguito dal Python locale sullo stesso snapshot.
EXPECTED="$(python - "$OUT_DIR/state/data/SPY.csv" "$OUT_DIR/backtest.json" <<'EOF'
import json, sys
from pathlib import Path
from web import static_api
# Ciò che la pagina chiede all'apertura: SPY, candele giornaliere, 2 anni, con tutti i parametri del modulo.
p = {"symbol": "SPY", "interval": "1d", "period": "2y", "short_window": "20", "long_window": "50",
     "initial_capital": "10000", "fee_bps": "5", "slippage_bps": "0", "execution": "next_open", "position_size_pct": "100"}
csv = Path(sys.argv[1]).read_text(encoding="utf-8")
bt, co = static_api.backtest(p, csv), static_api.costs(p, csv)
Path(sys.argv[2]).write_text(json.dumps(bt), encoding="utf-8")   # per il confronto con la scheda del backtest
print(json.dumps({"ret": bt["metrics"]["total_return_pct"],
                  "trades": bt["metrics"]["round_trips"] + bt["metrics"]["open_trades"],   # «Trade»: trade completi, chiusi e aperti
                  "points": len(bt["equity_curve"]), "cells": len(co["rows"])}))
EOF
)"

python -m http.server "$PORT" --bind 127.0.0.1 --directory "$SITE" >"$OUT_DIR/http.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 20); do curl -fs -o /dev/null "$PAGE_URL/" && break; sleep 0.25; done
curl -fs -o /dev/null "$PAGE_URL/" || fail "il server del sito non risponde (log: $OUT_DIR/http.log)"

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

# ------------------------------------------------------------- Browser
# Giro 9 (voce 42). Senza server il consenso tecnico ha solo il giornaliero: 15m e 1h dicono «solo con il server»; il
# giornaliero si calcola da solo quando Python c'è già (dopo il backtest dell'apertura), così il pulsante «Calcola il consenso
# giornaliero (carica Python)» (#rating-load) sparisce, e il risultato è quello del Python locale sullo stesso snapshot
# (web/static_api.rating con la stessa ora e fetched_at = updated_at dello snapshot). I pivot classici dopo il backtest: 7 linee con i prezzi del Python locale.
check_round9_static() {   # check_round9_static <etichetta>
  local label="$1" rating
  AGENT_BROWSER_DEFAULT_TIMEOUT=60000 ab wait --fn '[...document.querySelectorAll("#rating-badges li")].some(li => /^1d · /.test(li.textContent.trim()) && !/da calcolare/.test(li.textContent))
    && (!window.LightweightCharts || !!(priceChart && priceChart.pivotLines && priceChart.pivotLines.length === 7))' >/dev/null \
    || fail "$label consenso giornaliero non calcolato nel browser: $(ab get text '#rating-card' 2>/dev/null)"
  rating="$(js '({ badges: [...document.querySelectorAll("#rating-badges li")].map(li => li.textContent.trim()),
    load: document.getElementById("rating-load").hidden, evaluated: ratingBody && ratingBody.evaluated_at,
    pivots: window.LightweightCharts && priceChart && priceChart.pivotLines ? priceChart.pivotLines.map(l => l.options().price) : null,
    legend: document.getElementById("price-pivots-note").textContent, choice: document.getElementById("price-pivots").value,
    overflow: document.documentElement.scrollWidth - innerWidth })')"
  python - "$rating" "$OUT_DIR/state/data/SPY.csv" "${ALLOW_NO_LWC:-0}" "$SITE/data/index.json" <<'PYEOF' || fail "$label consenso tecnico o pivot diversi dal Python locale: $rating"
import json, sys
from pathlib import Path
import pandas as pd
from web import static_api
u, csv, allow = json.loads(sys.argv[1]), Path(sys.argv[2]).read_text(encoding="utf-8"), sys.argv[3] == "1"
# Come la pagina: l'ora dello snapshot (data/index.json → updated_at) come ora del download (contratto I20).
fetched = json.load(open(sys.argv[4]))["symbols"]["SPY"].get("updated_at")
local = static_api.rating({"symbol": "SPY"}, csv, now=pd.Timestamp(u["evaluated"]), fetched_at=fetched)
d = local["timeframes"]["1d"]
want = ["15m · solo con il server", "1h · solo con il server", "1d · " + (d["label_text"] if d.get("label") else "dati insufficienti")]
assert u["badges"] == want, (u["badges"], want)
assert u["load"] is True, "il pulsante «Calcola il consenso giornaliero» resta dopo il calcolo"
assert u["overflow"] <= 0, u["overflow"]
if u["pivots"] is not None:
    c = local["pivots"]["classic"]
    # Lightweight Charts può cambiare l'ultima cifra del prezzo della linea: si confronta entro 1e-12 relativo.
    want = [c[k] for k in ("R3", "R2", "R1", "P", "S1", "S2", "S3")]
    assert len(u["pivots"]) == 7 and all(abs(a - b) <= 1e-12 * max(1.0, abs(b)) for a, b in zip(u["pivots"], want)), (u["pivots"], c)
    assert u["choice"] == "classic" and u["legend"].startswith("Pivot classici dalla candela giornaliera del "), u
elif not allow:
    sys.exit("pivot non disegnati (Lightweight Charts mancante?)")
PYEOF
  ok "$label consenso tecnico senza server: $(python3 -c 'import json,sys; print(" | ".join(json.loads(sys.argv[1])["badges"]))' "$rating"); pivot uguali al Python locale"
}

# Giro 10 (voci 72 e 37, contratti I21, I22, I23) senza server. Il catalogo delle strategie arriva da Python nel browser dopo
# il backtest dell'apertura ed è uguale a web/static_api.strategies() del Python locale; backtest RSI/MACD nel browser (pandas 3)
# uguale al Python locale (pandas 2) entro 1e-9 relativo; training/test e griglia bloccati con RSI; lente 5m con take profit e
# stop: il motivo della riga «Lente» è quello del Python locale (dati non di mercato, come l'API mock); riga «Uscite della
# strategia» da state/status.json; nessuno scorrimento laterale. Alla fine il modulo torna alle medie mobili.
R10_STATIC_LOOK="$(cat <<'EOF'
(async () => {
  const $ = (id) => document.getElementById(id);
  const set = (id, v, ev = "change") => { const e = $(id); e.value = v; e.dispatchEvent(new Event(ev, { bubbles: true })); };
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const out = {};
  try {
    for (let i = 0; i < 600 && strategyState !== "ok" && strategyState !== "missing" && strategyState !== "error"; i++) await sleep(200);
    out.state = strategyState;
    const raw = await staticGet("/api/strategies", new URLSearchParams());
    out.catalog = raw.body;
    out.menu = [...$("bt-strategy").options].map(o => [o.value, o.textContent]);
    set("bt-strategy", "rsi_macd_fuzzy");
    $("bt-strategy-more").open = true;
    out.overflowFields = document.documentElement.scrollWidth - innerWidth;
    await backtest(true);
    const m = lastMetricsBody ? lastMetricsBody.metrics : {};
    out.rsi = { q: lastBq ? lastBq.toString() : "", ret: m.total_return_pct, sharpe: m.sharpe_ratio, cagr: m.cagr_pct, dd: m.max_drawdown_pct,
                trades: m.num_trades, strategy: m.strategy, error: $("bt-params").className.includes("error") ? $("bt-params").textContent : "" };
    out.locks = ["holdout", "grid", "mc"].map(s => $(`study-${s}-summary`).getAttribute("aria-disabled"));
    $("bt-advanced").open = true;
    set("bt-target", "10", "input"); set("bt-stop", "5", "input"); set("bt-lens", "5m");
    await backtest(true);
    out.lens = { q: lastBq ? lastBq.toString() : "", row: ($("bt-assumptions-body").querySelector("[data-field=lens]") || {}).textContent || null };
    const rows = [...$("status").querySelectorAll("span")], kv = {};
    for (let i = 0; i + 1 < rows.length; i += 2) kv[rows[i].textContent] = rows[i + 1].textContent;
    out.status = { strategy: kv["Strategia"] ?? null, exits: kv["Uscite della strategia"] ?? null,
                   want: lastStatus && "strategy_exits" in lastStatus ? exitsText(lastStatus.strategy_exits) : null };
    out.overflow = Math.max(out.overflowFields, document.documentElement.scrollWidth - innerWidth);
  } finally {
    set("bt-strategy", "moving_average_crossover"); $("bt-strategy-more").open = false;
    set("bt-target", "", "input"); set("bt-stop", "", "input"); set("bt-lens", "off"); $("bt-advanced").open = false;
    await backtest();
  }
  return out;
})()
EOF
)"
check_round10_static() {   # check_round10_static <etichetta>
  local label="$1" got
  got="$(AGENT_BROWSER_DEFAULT_TIMEOUT=240000 js "$R10_STATIC_LOOK")" || fail "$label giro 10 senza server: prova non eseguita"
  python - "$got" "$OUT_DIR/state/data/SPY.csv" "$SITE/state/status.json" <<'PYEOF' || fail "$label giro 10 senza server diverso dal Python locale: $got"
import json, sys, urllib.parse as up
from pathlib import Path
from web import static_api
g, csv, st = json.loads(sys.argv[1]), Path(sys.argv[2]).read_text(encoding="utf-8"), json.load(open(sys.argv[3]))
local = static_api.strategies()
assert g["state"] == "ok" and g["catalog"] == json.loads(json.dumps(local)), (g["state"], g["catalog"], local)
assert g["menu"] == [[s["name"], s["label"]] for s in local["strategies"]], g["menu"]
assert not g["rsi"]["error"], g["rsi"]["error"]
q = dict(up.parse_qsl(g["rsi"]["q"], keep_blank_values=True))
assert q["strategy"] == "rsi_macd_fuzzy" and "short_window" not in q, q
m = static_api.backtest(q, csv)["metrics"]
close = lambda a, b: a == b or (a is not None and b is not None and abs(a - b) <= 1e-9 * max(1.0, abs(b)))
for k, key in (("ret", "total_return_pct"), ("sharpe", "sharpe_ratio"), ("cagr", "cagr_pct"), ("dd", "max_drawdown_pct")):
    assert close(g["rsi"][k], m[key]), (k, g["rsi"][k], m[key])
assert g["rsi"]["trades"] == m["num_trades"] and g["rsi"]["strategy"] == m["strategy"] == "rsi_macd_fuzzy", (g["rsi"], m["num_trades"])
assert g["locks"] == ["true", "true", None], g["locks"]
lq = dict(up.parse_qsl(g["lens"]["q"], keep_blank_values=True))
assert lq.get("lens") == "5m" and lq.get("take_profit_pct") == "10" and lq.get("stop_loss_pct") == "5", lq
lens = static_api.backtest(lq, csv)["assumptions"]["lens"]
assert not lens["used"] and g["lens"]["row"] == lens["reason"], (g["lens"], lens)
assert lens["reason"].startswith("Lente non usata: le candele 5m non sono di mercato"), lens
if "strategy_exits" in st:
    assert g["status"]["exits"] and g["status"]["exits"] == g["status"]["want"], g["status"]
    if st["strategy_exits"] is not None:
        assert g["status"]["exits"].startswith("stop 5% · target 10% · trailing spento"), g["status"]
assert g["status"]["strategy"].startswith("Incrocio di medie mobili (SMA) · SMA "), g["status"]
assert g["overflow"] <= 0, "la pagina scorre di lato: %s" % g["overflow"]
PYEOF
  ok "$label giro 10 senza server: catalogo da Python uguale al locale, RSI rendimento $(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["rsi"]["ret"])' "$got")% come pandas 2, lente «$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["lens"]["row"])' "$got")», studi MA bloccati, uscite «$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["status"]["exits"])' "$got")»"
}

# Giro 11 (voci 30, 44 e 60; contratti I24-I27) senza server. Mesi del bot: state/equity.csv ha le righe dei casi «gap» e
# «mock» della fixture condivisa (scritte prima della costruzione del sito): #boteq-months = core.bot_months.bot_monthly sulle
# stesse righe lette come le legge la pagina (stessi mesi, flag e medie). Backtest nel browser (pandas 3 in Pyodide) = Python
# locale (pandas 2) nelle tre chiavi nuove, e la pagina mostra quei valori. 390 px senza scorrimento laterale.
R11_STATIC_LOOK="$(cat <<'EOF'
(async () => {
  const $ = (id) => document.getElementById(id), wait = (ms) => new Promise(r => setTimeout(r, ms));
  const until = async (f, ms = 30000) => { const end = Date.now() + ms; while (Date.now() < end) { if (f()) return true; await wait(100); } return false; };
  await backtest();
  const q = formQuery(), r = await apiGet("/api/backtest", q);
  $("more-stats").open = true;
  const out = { q: q.toString(), ok: r.ok,
    keys: r.ok ? { relative_metrics: r.body.relative_metrics, risk_profile: r.body.risk_profile, monthly_summary: r.body.monthly_summary } : r.body,
    tiles: Object.fromEntries([...document.querySelectorAll("#more-stats-relative-body [data-field]")].map(e => [e.dataset.field, e.querySelector("b").textContent])),
    btRisk: $("bt-risk").hidden ? null : $("bt-risk").textContent, rules: $("more-stats-risk-rules").textContent,
    chart: { bars: document.querySelectorAll("#monthly-chart .mb-bar").length,
      partial: [...new Set([...document.querySelectorAll('#monthly-chart .mb-bar[data-partial="1"]')].map(e => e.dataset.month))],
      mean: ($("monthly-chart").querySelector('.mb-mean-label[data-series="s"]') || {}).textContent || null } };
  $("more-stats").open = false;
  const box = $("boteq-box");
  if (!box.open) { box.open = true; await wait(50); }
  loadBotEquity();
  await until(() => !boteqPending && !botMonthsPending && ($("boteq-months-body").dataset.loaded === "1" || /Mesi non disponibili/.test($("boteq-months-note").textContent)));
  out.bot = { loaded: $("boteq-months-body").dataset.loaded === "1", note: $("boteq-months-note").textContent,
    sim: !!document.querySelector("#boteq-months-body .badge.danger"),
    rows: [...document.querySelectorAll("#boteq-months-table tbody tr")].map(r => [...r.querySelectorAll("th, td")].map(c => c.textContent)),
    kv: [...document.querySelectorAll("#boteq-months-body .kv span")].map(e => e.textContent),
    bars: document.querySelectorAll("#boteq-months-chart .mb-bar").length,
    mean: ($("boteq-months-chart") && $("boteq-months-chart").querySelector('.mb-mean-label[data-series="s"]') || {}).textContent || null };
  out.overflow = document.documentElement.scrollWidth - innerWidth;
  return out;
})()
EOF
)"
check_round11_static() {   # check_round11_static <etichetta>
  local label="$1" got
  got="$(AGENT_BROWSER_DEFAULT_TIMEOUT=240000 js "$R11_STATIC_LOOK")" || fail "$label giro 11 senza server: prova non eseguita"
  python - "$got" "$OUT_DIR/state/data/SPY.csv" "$SITE/state/equity.csv" <<'PYEOF' || fail "$label giro 11 senza server diverso dal Python locale: $got"
import csv, json, math, sys, urllib.parse as up
from pathlib import Path
from core.bot_months import bot_monthly, BOT_MONTHS_RULE
from web import static_api

def it(v, d=2, sign=False):
    if v is None:
        return "—"
    r = float(f"{v:.{d}f}")
    s = f"{abs(r):,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return ("+" if sign and r > 0 else "-" if r < 0 else "") + s

def norm(x):   # JSON passato dal browser: 1.0 arriva come 1
    if isinstance(x, bool) or x is None or isinstance(x, str):
        return x
    if isinstance(x, (int, float)):
        return float(x)
    return [norm(v) for v in x] if isinstance(x, list) else {k: norm(v) for k, v in x.items()}

g, data = json.loads(sys.argv[1]), Path(sys.argv[2]).read_text(encoding="utf-8")
assert g["ok"], g["keys"]
q = dict(up.parse_qsl(g["q"], keep_blank_values=True))
local = static_api.backtest(q, data)
def same(a, b):   # uguali a 10 cifre significative: in Pyodide monthly_summary (come monthly_returns) può differire di ~1e-14
    if isinstance(a, float) and isinstance(b, float):
        return a == b or abs(a - b) <= 1e-10 * max(abs(a), abs(b))
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    return a == b
for k in ("relative_metrics", "risk_profile", "monthly_summary"):
    assert same(norm(g["keys"][k]), norm(json.loads(json.dumps(local[k])))), (k, g["keys"][k], local[k])
rel, risk, summ = local["relative_metrics"], local["risk_profile"], local["monthly_summary"]
assert g["tiles"] == {"beta": it(rel["beta"], 4), "alpha_annual_pct": it(rel["alpha_annual_pct"], 2, True),
                      "correlation": it(rel["correlation"], 4), "tracking_error_pct": it(rel["tracking_error_pct"], 2),
                      "information_ratio": it(rel["information_ratio"], 3, True)}, (g["tiles"], rel)
word = lambda p: p["level"] or "non classificato"
assert g["btRisk"] == "Profilo di rischio: %s · Buy & Hold: %s · recupero del drawdown peggiore: %s" % (
    word(risk["strategy"]), word(risk["benchmark"]), risk["strategy"]["recovery"] or "non classificato"), g["btRisk"]
assert g["rules"] == risk["rules"], g["rules"]
assert g["chart"]["bars"] == 2 * len(local["monthly_returns"]) and g["chart"]["partial"] == summ["partial_months"], g["chart"]
assert g["chart"]["mean"] == ("media mesi interi " + it(summ["mean_full_pct"], 2, True) + "%" if summ["mean_full_pct"] is not None else None)
# Mesi del bot: le righe di state/equity.csv lette come parseEquityCsv (numeri finiti o None), poi la funzione del server.
def num(x):
    try:
        v = float(x)
    except ValueError:
        return None
    return v if math.isfinite(v) else None
with open(sys.argv[3], newline="", encoding="utf-8") as f:
    rows = [{k: (None if (v or "").strip() == "" else num(v.strip()) if k in ("price", "equity", "cash", "position") else v.strip())
             for k, v in r.items()} for r in csv.DictReader(f)]
want = bot_monthly(rows)
b = g["bot"]
assert b["loaded"] and b["note"].startswith(BOT_MONTHS_RULE) and "Fonte: da state/equity.csv, tutte le righe." in b["note"], b["note"]
def tags(m):
    t = ["parziale: dopo una pausa" if m["gap_before"] else "parziale" if m["partial"] else "",
         ("dati simulati (%s %s)" % (it(m["mock_cycles"], 0), "ciclo" if m["mock_cycles"] == 1 else "cicli")) if m["simulated"] else ""]
    return " · ".join(x for x in t if x) or "intero"
# Cicli come num() della pagina: separatore delle migliaia (1.234), non str().
assert b["rows"] == [[m["month"], it(m["return_pct"], 2, True), it(m["buy_hold_pct"], 2, True), it(m["cycles"], 0), tags(m)]
                     for m in want["months"]], (b["rows"], want["months"])
s = want["summary"]
assert b["sim"] == (s["simulated_months"] > 0) and s["simulated_months"] > 0 and any(m["gap_before"] for m in want["months"]), (b, s)
assert "%d di %d" % (s["full_months"], s["months"]) in b["kv"], b["kv"]
pc = lambda v: "—" if v is None else it(v, 2, True) + "%"   # come la pagina: «—» senza «%»
full = [m for m in want["months"] if not m["partial"] and not m["simulated"]]
used_s = sum(m["return_pct"] is not None for m in full)
used_b = sum(m["buy_hold_pct"] is not None for m in full)
mesi = lambda k: "%d %s" % (k, "mese" if k == 1 else "mesi")
used = "" if used_s == used_b == len(full) else " (media su %s: gli altri mesi interi non hanno un rendimento)" % (
    mesi(used_s) if used_s == used_b else "%s per il bot e %s per il B&H" % (mesi(used_s), mesi(used_b)))
assert "bot %s · B&H %s%s" % (pc(s["mean_full_pct"]), pc(s["buy_hold_mean_full_pct"]), used) in b["kv"], (b["kv"], s)
assert "bot %s · B&H %s" % (pc(s["compounded_pct"]), pc(s["buy_hold_compounded_pct"])) in b["kv"], (b["kv"], s)
assert b["mean"] == ("media mesi interi " + it(s["mean_full_pct"], 2, True) + "%" if s["mean_full_pct"] is not None else None), b["mean"]
assert g["overflow"] <= 0, "la pagina scorre di lato: %s" % g["overflow"]
PYEOF
  ok "$label giro 11 senza server: metriche relative, profilo e mesi del backtest uguali al Python locale (pandas 2), «$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["btRisk"])' "$got")»; mesi del bot da state/equity.csv uguali a core.bot_months ($(python3 -c 'import json,sys; print(len(json.loads(sys.argv[1])["bot"]["rows"]))' "$got") mesi, con pausa e dati simulati)"
}

for vp in "1280 800" "390 844"; do
  read -r W H <<<"$vp"
  ab set viewport "$W" "$H" >/dev/null
  ab errors --clear >/dev/null 2>&1 || true
  ab console --clear >/dev/null 2>&1 || true
  ab open "$PAGE_URL/" >/dev/null

  ab wait --text "GitHub Actions" >/dev/null || fail "[$W×$H] lo stato del bot non arriva da state/status.json"
  # Stato e log sono due richieste separate: quando lo stato è a posto i log possono essere
  # ancora su «Caricamento…». Si aspetta che ogni sezione abbia finito (bene o male).
  ab wait --fn '["status","account","logs"].every(id => ["ok","stale","error"].includes(document.getElementById(id).closest("section").dataset.state))' >/dev/null \
    || fail "[$W×$H] le sezioni non finiscono di caricare: $(ab get text '#logs' 2>/dev/null)"
  ui="$(js '({ badge: document.getElementById("badge").textContent,
              controls: document.getElementById("controls").offsetParent === null,
              key: document.getElementById("apikey-box").offsetParent === null,
              link: !!document.querySelector("#static-controls a[href*=\"actions\"]"),
              logs: document.getElementById("logs").textContent })')"
  python3 - "$ui" <<'EOF' || fail "[$W×$H] stato o controlli non come atteso: $ui"
import json, sys
u = json.loads(sys.argv[1])
assert u["badge"] == "ATTIVO", u["badge"]
assert u["controls"] and u["key"] and u["link"], u
assert u["logs"] and u["logs"] not in ("Nessun log", "Caricamento…"), u["logs"]
lines = u["logs"].splitlines()
assert lines[0][:19] >= lines[-1][:19], "i log devono mostrare prima i più recenti, come con la VM"
EOF
  ok "[$W×$H] stato e log dai file del bot, controlli sostituiti dal link a GitHub Actions"

  # Il primo caricamento scarica Pyodide, numpy e pandas: si aspetta fino a 3 minuti.
  AGENT_BROWSER_DEFAULT_TIMEOUT=180000 ab wait --fn \
    'document.querySelectorAll("#metrics .metric").length > 0 || /Errore|non riuscito/.test(document.getElementById("bt-params").textContent)' >/dev/null \
    || fail "[$W×$H] il backtest nel browser non mostra le metriche: $(ab get text '#metrics' 2>/dev/null)"
  [[ "$(js 'document.querySelectorAll("#metrics .metric").length')" -ge 9 ]] \
    || fail "[$W×$H] il backtest nel browser è finito in errore: $(ab get text '#bt-params' 2>/dev/null)"
  load_local_libs rifai >/dev/null || fail "[$W×$H] copie locali delle librerie non caricate"
  if [[ "$(js '!!window.LightweightCharts')" == false ]]; then
    [[ "${ALLOW_NO_LWC:-0}" == 1 ]] || fail "[$W×$H] Lightweight Charts non caricato dal CDN: niente grafico dei prezzi (ALLOW_NO_LWC=1 o LWC_FILE=…)"
    echo "! [$W×$H] Lightweight Charts non disponibile (rete chiusa): grafico dei prezzi non verificato"
  fi
  # La tabella dei costi può stare nel riquadro chiuso (a 390 px): si aspetta che esista, non che si veda.
  AGENT_BROWSER_DEFAULT_TIMEOUT=60000 ab wait --fn '!!document.querySelector("#costs table")' >/dev/null || fail "[$W×$H] la tabella dei costi non compare: $(ab get text '#costs' 2>/dev/null)"

  got="$(js '(() => { const m = Object.fromEntries([...document.querySelectorAll("#metrics .metric")]
      .map(e => [e.querySelector("small").textContent, e.querySelector("b").textContent]));
    const c = window.Chart && Chart.getChart("chart");
    return { m, lib: !!window.Chart, points: c ? c.data.datasets[0].data.length : 0,
             filled: c ? c.data.datasets[0].data.filter(v => Number.isFinite(v)).length : 0,
             cells: document.querySelectorAll("#costs table td").length }; })()')"
  python3 - "$got" "$EXPECTED" "${ALLOW_NO_CHARTJS:-0}" <<'EOF' || fail "[$W×$H] risultati del browser diversi dal Python locale: $got (attesi $EXPECTED)"
import json, sys
g, e, allow = json.loads(sys.argv[1]), json.loads(sys.argv[2]), sys.argv[3] == "1"
m = g["m"]
assert len(m) >= 9, m
it = lambda s: float(s.replace(".", "").replace(",", "."))   # i numeri della pagina sono scritti all'italiana
assert it(m["Rendimento %"]) == e["ret"], (m["Rendimento %"], e["ret"])
assert int(m["Trade"]) == e["trades"], (m["Trade"], e["trades"])
assert m["Dati"].startswith("snapshot al "), m["Dati"]
assert g["cells"] == e["cells"], (g["cells"], e["cells"])
if g["lib"]:
    assert g["points"] == e["points"] == g["filled"], g
elif not allow:
    sys.exit("Chart.js non caricato dal CDN (ALLOW_NO_CHARTJS=1 o CHARTJS_FILE=…)")
EOF
  ok "[$W×$H] backtest e costi nel browser identici al Python locale ($EXPECTED)"
  sent="$(js 'formQuery().toString()' | python3 -c 'import json,sys; print(json.load(sys.stdin))')"
  [[ "$sent" == "symbol=SPY&interval=1d&period=2y&short_window=20&long_window=50&initial_capital=10000&fee_bps=5&slippage_bps=0&execution=next_open&position_size_pct=100" ]] \
    || fail "[$W×$H] richiesta del backtest all'apertura: $sent"
  card="$(js "$BT_LOOK")"
  check_backtest_card "[$W×$H]" "$card" "$OUT_DIR/backtest.json"
  python3 -c 'import json,sys; assert not json.loads(sys.argv[1])["advancedOpen"]' "$card" \
    || fail "[$W×$H] «Opzioni avanzate» deve essere chiusa all'apertura della pagina"
  ok "[$W×$H] scheda del backtest: $(python3 -c 'import json,sys; g=json.loads(sys.argv[1]); print(g["period"], g["execution"], g["summary"], "«campione piccolo»." if g["sample"] else "", "La pagina non scorre di lato.")' "$card")"
  check_history "[$W×$H]" "$W" "$([[ "$W" -lt 600 ]] && echo 1 || echo 0)"
  check_same_data "[$W×$H]"
  check_round9_static "[$W×$H]"
  check_round10_static "[$W×$H]"
  check_round11_static "[$W×$H]"
  # Calcoli in background (giro 7, I16): solo con il server; il sito senza server non li chiede mai.
  jobs_req="$(js 'performance.getEntriesByType("resource").filter(e => e.name.includes("/api/jobs")).length')"
  [[ "$jobs_req" == 0 ]] || fail "[$W×$H] il sito senza server ha chiesto /api/jobs ($jobs_req volte)"
  # Costi e log (Piano 57): aperti su schermi larghi, chiusi sotto i 600 px.
  folds="$(js '[document.getElementById("costs-box").open, document.getElementById("logs-box").open]')"
  if [[ "$W" -ge 600 ]]; then want="[true,true]"; else want="[false,false]"; fi
  [[ "$(tr -d ' \n' <<<"$folds")" == "$want" ]] || fail "[$W×$H] riquadri di costi e log: $folds (attesi $want)"
  ok "[$W×$H] costi e log $([[ "$want" == "[true,true]" ]] && echo aperti || echo chiusi), impronta dei dati uguale al Python locale"

  errors="$(ab --json errors | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["data"]["errors"]))')"
  [[ "$errors" == 0 ]] || { ab errors; fail "[$W×$H] errori JavaScript nella pagina: $errors"; }
  console_err="$(ab --json console | python3 -c '
import json, sys
msgs = json.load(sys.stdin)["data"]["messages"]
print(len([m for m in msgs if m.get("type") == "error"]))')"
  [[ "$console_err" == 0 ]] || { ab console; fail "[$W×$H] errori in console: $console_err"; }
  if [[ "$(js '!!window.LightweightCharts')" == true ]]; then
    ab scrollintoview "#price-box" >/dev/null
    ab screenshot "$OUT_DIR/static-prezzi-${W}x${H}.png" >/dev/null
    ok "[$W×$H] grafico dei prezzi nel browser: $(python3 -c 'import json,sys; p=json.loads(sys.argv[1])["price"]; print("%d candele, %d segni (uno per ordine), drawdown fino a %.2f%%, logo TradingView" % (p["candles"], p["markers"], p["ddMin"]))' "$card") ($OUT_DIR/static-prezzi-${W}x${H}.png)"
  fi
  ab screenshot "$OUT_DIR/static-${W}x${H}.png" >/dev/null
  ab screenshot --full "$OUT_DIR/static-${W}x${H}-full.png" >/dev/null   # pagina intera, con «Altre statistiche» aperta
  ok "[$W×$H] pagina senza errori, screenshot in $OUT_DIR/static-${W}x${H}.png"
done

look() {
  js '(() => { const state = (id) => document.getElementById(id).closest("section").dataset.state;
    const n = document.getElementById("logs-note"), b = n.querySelector("button");
    const t = document.querySelector("#status time.ago[data-prefix^=aggiornato]");
    const banner = document.getElementById("stale-banner");
    return { badge: document.getElementById("badge").textContent,
             state: { status: state("status"), account: state("account"), logs: state("logs") },
             note: n.hidden ? "" : n.textContent, alert: !!n.querySelector("[role=alert]"),
             button: b ? b.tagName + ":" + b.type + ":" + b.textContent : "",
             focus: document.activeElement ? document.activeElement.id || document.activeElement.tagName : "",
             written: t ? t.textContent : "", title: t ? t.title : "",
             stale: banner.hidden ? "" : banner.textContent }; })()'
}
expect() { python3 -c 'import json,sys; u=json.loads(sys.argv[1]); exec(sys.argv[2])' "$2" "$3" || fail "$1: $2"; }

# state/logs.json non arriva (richiesta interrotta dal browser): solo i Log vanno in errore.
# refresh(true): un caricamento nuovo anche se quello del giro periodico è ancora in corso.
ab network route "**/state/logs.json*" --abort >/dev/null
js 'refresh(true).then(() => true)' >/dev/null
got="$(look)"
ab network unroute >/dev/null
expect "log non scaricabili" "$got" '
assert u["state"] == {"status": "ok", "account": "ok", "logs": "error"}, u["state"]
assert u["alert"] and "non raggiungibili" in u["note"] and u["button"] == "BUTTON:button:Riprova", u
assert u["badge"] == "ATTIVO", u["badge"]
'
ok "log non scaricabili: solo la sezione Log in errore con «Riprova», stato e account aggiornati"
# Il giro periodico (ogni minuto) rimetterebbe a posto i log da solo anche con il pulsante
# rotto: nello stesso passo del clic si conta la lettura di state/logs.json partita dal clic.
click="$(js '(() => {
  const real = window.fetch; let logs = 0, status = 0;
  window.fetch = (u, o) => { const url = String(u);
    if (url.includes("state/logs.json")) logs++; if (url.includes("state/status.json")) status++;
    return real(u, o); };
  const b = document.querySelector("#logs-note button");
  b.focus(); b.click();
  window.fetch = real;
  return { started: logs, status, label: b.textContent,
           disabled: b.getAttribute("aria-disabled") === "true" || b.disabled, state: sections.logs.state }; })()')"
python3 -c 'import json,sys; u=json.loads(sys.argv[1])
assert u["started"] == 1, "il clic su «Riprova» non ha fatto partire la lettura dei log"
assert u["status"] == 0, "«Riprova» dei log non deve rileggere lo stato"
assert u["label"] == "Riprovo…" and u["disabled"] and u["state"] == "loading", u' "$click" \
  || fail "clic su «Riprova»: $click"
ab wait --fn 'document.getElementById("logs").closest("section").dataset.state === "ok"' >/dev/null \
  || fail "«Riprova» non ha ricaricato i log: $(look)"
expect "dopo «Riprova»" "$(look)" '
assert u["note"] == "", u
assert u["focus"] == "logs", "sparito il pulsante il fuoco deve andare sui log, è su: %r" % u["focus"]
'
ok "«Riprova»: la lettura parte dal clic, i log tornano, l'avviso sparisce e il fuoco va sui log"

# Stato vecchio (esecuzioni pianificate saltate o sospese): il badge non deve dire ATTIVO.
age_status() {  # age_status <minuti>: riscrive written_at nel file servito
  python3 - "$SITE/state/status.json" "$1" <<'EOF'
import json, sys
from datetime import datetime, timedelta, timezone
p = sys.argv[1]; s = json.load(open(p))
s["written_at"] = (datetime.now(timezone.utc) - timedelta(minutes=int(sys.argv[2]))).isoformat()
json.dump(s, open(p, "w"))
EOF
}
age_status 170   # 2 ore e 50 minuti: i ritardi normali del cron di GitHub non sono un allarme
js 'refresh(true).then(() => true)' >/dev/null
expect "stato di 2 ore e 50 minuti fa" "$(look)" '
assert u["badge"] == "ATTIVO" and u["state"]["status"] == "ok" and not u["stale"], u
assert u["written"] == "aggiornato 2 ore fa", u["written"]
'
ok "stato di 2 ore e 50 minuti fa: ancora ATTIVO, «aggiornato 2 ore fa»"
age_status 185   # 3 ore (e 5 minuti)
js 'refresh(true).then(() => true)' >/dev/null
got="$(look)"
expect "stato di 3 ore fa" "$got" '
import re
assert u["badge"] == "IN RITARDO" and u["state"]["status"] == "stale", u
assert u["written"] == "aggiornato 3 ore fa", u["written"]
assert re.search(r"\b20\d\d\b", u["title"]) and re.search(r"\d{1,2}:\d{2}", u["title"]), "data completa nel tooltip: %r" % u["title"]
assert "3 ore" in u["stale"], u["stale"]
assert u["state"]["account"] == "ok" and u["state"]["logs"] == "ok", u["state"]
'
ok "stato di 3 ore fa: «aggiornato 3 ore fa» (tooltip: $(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["title"])' "$got")), badge IN RITARDO"
ab screenshot "$OUT_DIR/static-in-ritardo.png" >/dev/null

# Giro 10 (I23): bot_once con gli stop accesi e ancora nessun segnale scrive last_signal = {"strategy_exit": {...}} senza
# altre chiavi. La pagina regge: sezione dello stato senza errori, «Ultimo segnale» vuoto, riga delle uscite com'è.
cp "$SITE/state/status.json" "$OUT_DIR/status-prima-del-segnale-ridotto.json"
python3 - "$SITE/state/status.json" <<'EOF'
import json, sys
from datetime import datetime, timezone
p = sys.argv[1]; s = json.load(open(p))
s["written_at"] = datetime.now(timezone.utc).isoformat()
s["last_signal"] = {"strategy_exit": {"state": {"version": 1, "trade": None, "stopped": False, "last_exit": None, "prudent_bars": 0},
                                      "fired": None}}
json.dump(s, open(p, "w"))
EOF
js 'refresh(true).then(() => true)' >/dev/null
reduced="$(js '(() => { const rows = [...document.getElementById("status").querySelectorAll("span")], kv = {};
  for (let i = 0; i + 1 < rows.length; i += 2) kv[rows[i].textContent] = rows[i + 1].textContent;
  return { state: sections.status.state, signal: kv["Ultimo segnale"] ?? null, fired: kv["Ultima uscita della strategia"] ?? null,
           exits: kv["Uscite della strategia"] ?? null, want: lastStatus && "strategy_exits" in lastStatus ? exitsText(lastStatus.strategy_exits) : null,
           note: document.getElementById("status-note").hidden ? "" : document.getElementById("status-note").textContent }; })()')"
expect "last_signal con il solo stato delle uscite" "$reduced" '
assert u["state"] == "ok" and u["note"] == "", u
assert u["signal"] == "—" and u["fired"] is None, u
assert u["exits"] and u["exits"] == u["want"], u
'
cp "$OUT_DIR/status-prima-del-segnale-ridotto.json" "$SITE/state/status.json"
ok "last_signal con il solo stato delle uscite: nessun errore, «Ultimo segnale» vuoto, uscite «$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["exits"])' "$reduced")»"

# Due backtest mentre Python si sta ancora caricando (pagina appena riaperta): vale l'ultimo
# chiesto, chiunque finisca per primo, e la scheda dice a quali parametri si riferisce.
ab open "$PAGE_URL/" >/dev/null
both="$(AGENT_BROWSER_DEFAULT_TIMEOUT=180000 js '(async () => {
  const $ = (id) => document.getElementById(id);
  $("bt-period").value = "1y"; const second = backtest();
  const busy = $("bt-run").getAttribute("aria-disabled");
  await second; await new Promise(r => setTimeout(r, 3000));
  return { busy, params: $("bt-params").hidden ? "" : $("bt-params").textContent, metrics: $("metrics").textContent,
           tiles: document.querySelectorAll("#metrics .metric").length, again: $("bt-run").getAttribute("aria-disabled") }; })()')"
expect "due backtest durante il caricamento di Python" "$both" '
assert u["busy"] == "true" and u["again"] is None, u
assert "periodo 1y" in u["params"] and u["tiles"] == 9, u
'
ok "due backtest durante il caricamento di Python: resta l'ultimo chiesto ($(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["params"])' "$both"))"

# ------------------------------------------ Modulo del backtest (punto 7 del Piano)
# wait_backtest <testo atteso nella riga «Risultati per…»>: aspetta la fine del calcolo e dei costi.
wait_backtest() {
  AGENT_BROWSER_DEFAULT_TIMEOUT=180000 ab wait --fn "(() => { const t = document.getElementById('bt-params').textContent, c = document.getElementById('costs');
    if (document.getElementById('bt-run').getAttribute('aria-disabled') === 'true' || !t) return false;
    return !t.includes('$1') || !!c.querySelector('table') || /Errore|non raggiungibile|non riuscito/.test(c.textContent); })()" >/dev/null \
    || fail "il backtest non finisce: $(ab get text '#bt-params' 2>/dev/null)"
  local row; row="$(ab get text '#bt-params')"
  [[ "$row" == *"$1"* ]] || fail "backtest: attesa la riga «$1», trovata: $row"
}
# Candele settimanali su 5 anni: lo snapshot è giornaliero, quindi il calcolo usa la serie mock
# e lo dice. Gli stessi numeri del Python locale (pandas 2 qui, pandas 3 nel browser).
load_local_libs >/dev/null || fail "pagina riaperta: copie locali delle librerie non caricate"   # di nuovo dalle copie locali
ab select '#bt-interval' --by value 1wk >/dev/null
ab select '#bt-period' --by value 5y >/dev/null
ab click '#bt-run' >/dev/null
wait_backtest "Risultati per SPY · candele 1wk · periodo 5y"
query="$(js 'formQuery().toString()' | python3 -c 'import json,sys; print(json.load(sys.stdin))')"
python - "$query" "$OUT_DIR/state/data/SPY.csv" "$OUT_DIR/backtest-1wk.json" <<'EOF'
import json, sys, urllib.parse as up
from pathlib import Path
from web import static_api
params = dict(up.parse_qsl(sys.argv[1], keep_blank_values=True))
out = static_api.backtest(params, Path(sys.argv[2]).read_text(encoding="utf-8"))
Path(sys.argv[3]).write_text(json.dumps(out), encoding="utf-8")
EOF
js 'document.getElementById("more-stats").open = false' >/dev/null   # BT_LOOK la riapre: il controllo la vuole chiusa all'inizio
card="$(js "$BT_LOOK")"
check_backtest_card "[1wk]" "$card" "$OUT_DIR/backtest-1wk.json"
weekly="$(python3 - "$card" "$OUT_DIR/backtest-1wk.json" <<'EOF'
import json, sys
g, body = json.loads(sys.argv[1]), json.load(open(sys.argv[2]))
assert body["interval"] == "1wk" and body["data_source"] == "mock", (body["interval"], body["data_source"])
assert "Dati simulati, non di mercato" in g["mock"], g["mock"]
assert g["tiles"]["Dati"]["value"] == "mock", "la data dello snapshot non riguarda la serie mock: %r" % g["tiles"]["Dati"]
assert len(g["rows"]) > 0, "nessun trade nella tabella"
print("%s %d trade, Dati: %s, avviso di dati simulati" % (g["period"], len(body["round_trips"]), g["tiles"]["Dati"]["value"]))
EOF
)" || fail "backtest settimanale: $card"
ab screenshot --full "$OUT_DIR/static-1wk-full.png" >/dev/null
ok "backtest 1wk nel browser identico al Python locale: $weekly"

set_advanced() {  # set_advanced <capitale> <commissione> <slippage> <esecuzione> [quota stop target trailing]: «Opzioni avanzate»
  js "(() => { for (const [id, v] of [['bt-capital', '$1'], ['bt-fee', '$2'], ['bt-slippage', '$3'], ['bt-exec', '$4'],
    ['bt-size', '${5:-100}'], ['bt-stop', '${6:-}'], ['bt-target', '${7:-}'], ['bt-trailing', '${8:-}']]) document.getElementById(id).value = v; return true; })()" >/dev/null
}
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
python - "$query" "$OUT_DIR/state/data/SPY.csv" "$STOPS_JSON" <<'PYEOF'
import json, sys, urllib.parse as up
from pathlib import Path
from web import static_api
params = dict(up.parse_qsl(sys.argv[1], keep_blank_values=True))
Path(sys.argv[3]).write_text(json.dumps(static_api.backtest(params, Path(sys.argv[2]).read_text(encoding="utf-8"))), encoding="utf-8")
PYEOF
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
ab screenshot "$OUT_DIR/static-stop-390.png" >/dev/null
ab screenshot --full "$OUT_DIR/static-stop-390-full.png" >/dev/null   # 390×844, «Opzioni avanzate» aperte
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

# Subresource Integrity (Piano 66): la copia alterata di Lightweight Charts, con l'integrity della pagina, non si esegue.
if [[ -n "${LWC_FILE:-}" ]]; then
  rejected="$(js "new Promise(res => { const tag = document.querySelector('script[src*=\"/npm/lightweight-charts@\"]');
    const s = document.createElement('script'); s.integrity = tag.integrity; s.crossOrigin = 'anonymous';
    s.src = 'lwc-alterato.js'; s.onload = () => res('eseguita'); s.onerror = () => res('rifiutata');
    document.head.appendChild(s); })")"
  [[ "$rejected" == '"rifiutata"' ]] || fail "SRI: la copia alterata di Lightweight Charts è stata $rejected"
  ok "SRI attivo: la copia alterata di Lightweight Charts è rifiutata dal browser"
fi

# Motore a eventi (giro 4) nel browser: SPY giornaliero, quantità fissa 3, contro static_api nel Python locale.
js '(() => { document.getElementById("bt-advanced").open = true; return true; })()' >/dev/null
set_advanced 10000 5 0 next_open 100 1 5      # stop 1% e target 5% col motore a eventi (integrazione del giro 4)
ab select '#bt-engine' --by value events >/dev/null
ab fill '#bt-qty' '3' >/dev/null
ab click '#bt-run' >/dev/null
wait_backtest "Risultati per SPY · candele 1d · periodo 2y"
AGENT_BROWSER_DEFAULT_TIMEOUT=60000 ab wait --fn '!document.getElementById("bt-engine-used").hidden' >/dev/null || fail "motore a eventi: nessuna nota del motore"
query="$(js 'readForm().bq.toString()' | python3 -c 'import json,sys; print(json.load(sys.stdin))')"
# Giro 9 (I19): col motore a eventi la pagina manda sempre il dimensionamento (fixed con la quantità fissa).
[[ "$query" == *"engine=events&trade_quantity=3&sizer=fixed" ]] || fail "motore a eventi: richiesta $query"
EVENTS_JSON="$OUT_DIR/backtest-events.json"
python - "$query" "$OUT_DIR/state/data/SPY.csv" "$EVENTS_JSON" <<'PYEOF'
import json, sys, urllib.parse as up
from pathlib import Path
from web import static_api
params = dict(up.parse_qsl(sys.argv[1], keep_blank_values=True))
Path(sys.argv[3]).write_text(json.dumps(static_api.backtest(params, Path(sys.argv[2]).read_text(encoding="utf-8"))), encoding="utf-8")
PYEOF
js 'document.getElementById("more-stats").open = false' >/dev/null   # BT_LOOK la riapre: il controllo la vuole chiusa all'inizio
card="$(js "$BT_LOOK")"
check_backtest_card "[eventi]" "$card" "$EVENTS_JSON"
events="$(js '({ note: document.getElementById("bt-engine-used").textContent, ret: [...document.querySelectorAll("#metrics .metric")][0].querySelector("b").textContent,
  sizing: document.querySelector("#bt-assumptions-body [data-field=sizing]").textContent })')"
python3 - "$events" "$EVENTS_JSON" <<'PYEOF' || fail "motore a eventi nel browser diverso dal Python locale: $events"
import json, sys
u, body = json.loads(sys.argv[1]), json.load(open(sys.argv[2]))
assert body["assumptions"]["engine"] == "events" and {t["quantity"] for t in body["trades"]} == {3.0}, body["assumptions"]
assert float(u["ret"].replace(".", "").replace(",", ".")) == body["metrics"]["total_return_pct"], (u["ret"], body["metrics"]["total_return_pct"])
assert u["note"].startswith("Motore a eventi: ordini veri del PaperBroker, quantità fissa 3 a ogni acquisto"), u["note"]
assert u["sizing"] == "quantità fissa 3 a ogni acquisto (TRADE_QUANTITY)", u["sizing"]
m = body["metrics"]
assert (m["params"]["stop_loss_pct"], m["params"]["take_profit_pct"]) == (1, 5) and sum(m["exit_reasons"].values()) > 0, m.get("exit_reasons")
PYEOF
ab screenshot "$OUT_DIR/static-eventi.png" >/dev/null
ok "motore a eventi nel browser uguale al Python locale ($(python3 -c 'import json,sys; u=json.loads(sys.argv[1]); print("rendimento", u["ret"], "-", u["note"])' "$events"))"
ab select '#bt-engine' --by value vectorized >/dev/null
ab fill '#bt-qty' '0' >/dev/null
set_advanced 10000 5 0 next_open
js '(() => { document.getElementById("bt-advanced").open = false; return true; })()' >/dev/null

# Studi nel browser (Piano 16, 17 e 34): web/studies.py in Pyodide, contro lo stesso modulo nel Python locale.
js '(() => { for (const id of ["study-holdout", "study-mc", "study-signal"]) document.getElementById(id).open = true; return backtest().then(() => true); })()' >/dev/null
AGENT_BROWSER_DEFAULT_TIMEOUT=240000 ab wait --fn '["study-holdout","study-mc","study-signal"].every(id => { const b = document.getElementById(id + "-body"); return document.getElementById(id).getAttribute("aria-busy") !== "true" && (!!b.querySelector("table") || /Errore/.test(b.textContent)); })' >/dev/null || fail "studi: i riquadri non finiscono: $(js "$STUDY_LOOK")"
study="$(js "$STUDY_LOOK")"
python - "$study" "$OUT_DIR/state/data/SPY.csv" "$OUT_DIR" <<'PYEOF'
import json, sys, urllib.parse as up
from pathlib import Path
from web import studies
u, csv, out = json.loads(sys.argv[1]), Path(sys.argv[2]).read_text(encoding="utf-8"), Path(sys.argv[3])
q = dict(up.parse_qsl(u["q"], keep_blank_values=True))
for name, fn, extra in (("holdout", studies.holdout, {}), ("monte-carlo", studies.monte_carlo, {"method": u["method"]}),
                        ("signal-study", studies.signal_study, {"horizons": u["horizons"]})):
    (out / f"study-{name}.json").write_text(json.dumps(fn({**q, **extra}, csv)), encoding="utf-8")
PYEOF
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
)" || fail "studi nel browser diversi dal Python locale: $study"
ab scrollintoview "#study-holdout" >/dev/null
ab screenshot "$OUT_DIR/static-studi.png" >/dev/null
ok "studi nel browser uguali al Python locale: $summary"

# Training e test con la ricerca genetica (giro 6, voce 16) in Pyodide, contro web/studies.py nel Python locale: stessa
# scelta, stesse combinazioni valutate, stessi intervalli. Il tempo si stampa (Pyodide ferma la pagina mentre calcola),
# senza soglie. Alla fine il menu torna alla griglia senza un nuovo calcolo.
gen="$(AGENT_BROWSER_DEFAULT_TIMEOUT=300000 js '(async () => {
  const m = document.getElementById("ho-method"), body = document.getElementById("study-holdout-body");
  m.value = "genetic"; const t0 = performance.now(); m.dispatchEvent(new Event("change", { bubbles: true }));
  for (let i = 0; i < 1200; i++) {
    await new Promise(r => setTimeout(r, 100));
    if (document.getElementById("study-holdout").getAttribute("aria-busy") !== "true" && /combinazioni valutate|Errore/.test(body.textContent)) break;
  }
  const out = { ms: Math.round(performance.now() - t0), q: studyQuery.toString(), seed: document.getElementById("ho-seed").value,
                text: body.textContent, rows: body.querySelectorAll("tbody tr").length };
  m.value = "grid"; syncHoldoutSeed();
  return out; })()')" || fail "holdout genetico nel browser: prova non eseguita"
python - "$gen" "$OUT_DIR/state/data/SPY.csv" "$OUT_DIR/study-holdout-genetic.json" <<'PYEOF' || fail "holdout genetico nel browser diverso dal Python locale: $gen"
import json, sys, urllib.parse as up
from pathlib import Path
from web import studies
u = json.loads(sys.argv[1])
q = dict(up.parse_qsl(u["q"], keep_blank_values=True))
Path(sys.argv[3]).write_text(json.dumps(studies.holdout({**q, "method": "genetic", "seed": u["seed"]}, Path(sys.argv[2]).read_text(encoding="utf-8"))), encoding="utf-8")
PYEOF
genok="$(python3 - "$gen" "$OUT_DIR/study-holdout-genetic.json" <<'PYEOF'
import json, sys
u, ho = json.loads(sys.argv[1]), json.load(open(sys.argv[2]))
g, t = ho["genetic"], u["text"]
assert ho["method"] == "genetic" and "Errore" not in t, t[:300]
assert ("seme %d, %d combinazioni valutate" % (g["seed"], g["evaluations"])) in t, (t[:300], g)
sp = g["space"]
assert ("SMA brevi %d–%d, lunghe %d–%d." % (*sp["short_window"], *sp["long_window"])) in t, (t[:300], sp)
assert ("scelto SMA %d/%d" % (ho["chosen"]["short_window"], ho["chosen"]["long_window"])) in t, (t[:300], ho["chosen"])
assert ("Candidati: %d;" % ho["candidates_count"]) in t and "Migliori combinazioni valutate" in t
print("scelto SMA %d/%d, seme %d, %d combinazioni valutate in %.1f s nel browser (Pyodide)" % (
    ho["chosen"]["short_window"], ho["chosen"]["long_window"], g["seed"], g["evaluations"], u["ms"] / 1000))
PYEOF
)" || fail "holdout genetico nel browser diverso dal Python locale: $gen"
ok "holdout genetico nel browser uguale al Python locale: $genok"
js '(() => { for (const id of ["study-holdout", "study-mc", "study-signal"]) document.getElementById(id).open = false; return true; })()' >/dev/null

# «Usa la configurazione del bot»: il modulo prende simbolo e parametri di state/status.json
# e il backtest parte con quelli (candele intraday: serie mock, dichiarata).
FORM='(() => { const v = (id) => document.getElementById(id).value;
  return { symbol: v("bt-symbol"), interval: v("bt-interval"), period: v("bt-period"), short_window: v("bt-short"), long_window: v("bt-long"),
           initial_capital: v("bt-capital"), fee_bps: v("bt-fee"), slippage_bps: v("bt-slippage"), execution: v("bt-exec"),
           position_size_pct: v("bt-size"), stops: [v("bt-stop"), v("bt-target"), v("bt-trailing")] }; })()'
js "(() => { for (const [id, v] of [['bt-capital', '123'], ['bt-fee', '9'], ['bt-slippage', '9'], ['bt-exec', 'close'], ['bt-short', '7'], ['bt-long', '13'],
  ['bt-size', '75'], ['bt-stop', '2'], ['bt-target', '4'], ['bt-trailing', '3']]) document.getElementById(id).value = v; return true; })()" >/dev/null
ab wait --fn 'document.getElementById("bt-bot").getAttribute("aria-disabled") !== "true"' >/dev/null \
  || fail "«Usa la configurazione del bot» resta disattivato: $(ab get text '#bt-bot-note' 2>/dev/null)"
ab click '#bt-bot' >/dev/null
bot_symbol="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["symbol"].upper())' "$SITE/state/status.json")"
wait_backtest "Risultati per $bot_symbol · candele "
bot="$(js "(() => ({ form: $FORM, note: document.getElementById('bt-bot-note').textContent, row: document.getElementById('bt-params').textContent,
  mock: !document.getElementById('bt-mock').hidden, labels: window.Chart && Chart.getChart('chart') ? Chart.getChart('chart').data.labels.slice(0, 2) : null,
  data: [...document.querySelectorAll('#metrics .metric')].map(e => e.textContent).find(t => t.startsWith('Dati')),
  overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth }))()")"
python3 - "$bot" "$SITE/state/status.json" <<'EOF' || fail "«Usa la configurazione del bot»: $bot"
import json, re, sys
u, s = json.loads(sys.argv[1]), json.load(open(sys.argv[2]))
p, f = s["params"], u["form"]
assert f["symbol"] == s["symbol"] and f["interval"] == p["interval"] and f["period"] == p["period"], f
for name in ("short_window", "long_window", "initial_capital", "fee_bps", "slippage_bps", "position_size_pct"):
    assert float(f[name].replace(",", ".")) == p[name], (name, f[name], p[name])   # nel modulo i decimali hanno la virgola
# Stop del bot (giro 10, I23): strategy_exits (o, da uno stato di prima, i campi della strategia); accesi nel modulo, gli
# altri vuoti (erano 2, 4 e 3).
ex = s.get("strategy_exits") if isinstance(s.get("strategy_exits"), dict) else (s.get("strategy_params") or {})
keys = ("stop_loss_pct", "take_profit_pct", "trailing_pct")
bot_stops = {k: ex.get(k) for k in keys if isinstance(ex.get(k), (int, float)) and ex.get(k) > 0}
fmt = lambda v: ("%g" % v).replace(".", ",")
assert f["execution"] == "next_open" and f["stops"] == [fmt(bot_stops[k]) if k in bot_stops else "" for k in keys], (f, bot_stops)
assert ("Risultati per %s · candele %s · periodo %s · SMA %d/%d" % (s["symbol"].upper(), p["interval"], p["period"], p["short_window"], p["long_window"])) in u["row"], u["row"]
size = ", quota investita %s%%" % ("%g" % p["position_size_pct"]).replace(".", ",") if p["position_size_pct"] != 100 else ""
assert "Configurazione del bot caricata: %s, candele %s, periodo %s%s." % (s["symbol"], p["interval"], p["period"], size) in u["note"], u["note"]
names = {"stop_loss_pct": "stop loss", "take_profit_pct": "take profit", "trailing_pct": "trailing stop"}
said = " · ".join("%s %s%%" % (names[k], fmt(v)) for k, v in bot_stops.items())
assert (" Stop del bot caricati: %s." % said if bot_stops else " Stop svuotati: stop spenti nel bot.") in u["note"], u["note"]
assert "il backtest il 100%" not in u["note"], u["note"]
if p["position_size_pct"] != 100:
    assert u["row"].endswith(" · quota investita %s%%." % ("%g" % p["position_size_pct"]).replace(".", ",")), u["row"]
if p["interval"] != "1d":
    assert u["mock"] and u["data"] == "Datimock", "senza snapshot per queste candele i dati sono simulati, e si dice: %r" % u["data"]
if p["interval"] in ("1m", "5m", "15m", "30m", "60m", "1h") and u["labels"]:
    assert all(re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$", x) for x in u["labels"]), u["labels"]
assert u["overflow"] <= 0, "la pagina scorre di lato di %s px" % u["overflow"]
EOF
ok "«Usa la configurazione del bot»: $(python3 -c 'import json,sys; u=json.loads(sys.argv[1]); print(u["note"], "→", u["row"], "Etichette:", u["labels"])' "$bot")"
ab select '#bt-interval' --by value 1d >/dev/null; ab select '#bt-period' --by value 2y >/dev/null
set_advanced 10000 5 0 next_open

# Parametri sbagliati: il modulo li ferma nel browser con la stessa frase della modalità con il
# server (Python non viene chiamato); ciò che il modulo non può sapere arriva dal Python nel
# browser, come il 422 dell'API (qui: una sola barra giornaliera non basta per la media lunga).
ab fill '#bt-short' '60' >/dev/null
ab fill '#bt-long' '50' >/dev/null
js 'backtest().then(() => document.getElementById("bt-params").textContent)' >"$OUT_DIR/invalid.txt"
grep -q "Errore: SMA breve deve essere minore di SMA lunga (ora 60 e 50)." "$OUT_DIR/invalid.txt" \
  || fail "SMA breve ≥ lunga doveva dare l'errore del modulo: $(cat "$OUT_DIR/invalid.txt")"
ok "parametri sbagliati, fermati dal modulo: $(cat "$OUT_DIR/invalid.txt")"
ab fill '#bt-short' '20' >/dev/null
ab select '#bt-period' --by value 1d >/dev/null
js 'backtest().then(() => document.getElementById("bt-params").textContent)' >"$OUT_DIR/invalid.txt"
grep -q "Errore: Dati insufficienti" "$OUT_DIR/invalid.txt" || fail "un giorno di candele giornaliere doveva dare l'errore di Python: $(cat "$OUT_DIR/invalid.txt")"
ok "parametri che solo il calcolo può rifiutare, errore dal Python nel browser: $(cat "$OUT_DIR/invalid.txt")"
echo "Prova della dashboard statica superata."
