"""
Integrazione del giro 11 (voci 30, 44 e 60; contratti I24-I27; Lotto C): metriche relative, profilo di rischio e
riepilogo dei mesi del backtest (Lotto A) e mesi del conto paper del bot (Lotto D) insieme alla pagina.

1. Con i predefiniti bot, /api/status, /api/backtest (campi di prima), /api/backtest/costs, /api/bot/equity e il sito
   senza server sono quelli di prima del giro (86f6501, che a sua volta = l'impronta 1cd0334 del giro 10): l'unica
   differenza sono le tre chiavi nuove del backtest e l'endpoint nuovo GET /api/bot/equity/monthly.
2. GET /api/backtest = static_api.backtest = POST /api/jobs kind=backtest nelle tre chiavi nuove, motore vettorizzato e a
   eventi, anche con RSI/MACD, stop e lente 5m su dati mock; le viste della pagina (node) leggono quei valori.
3. Strategia sempre investita lungo la strada dell'API (`backtest_response` → `run_engine`): beta 1 e alfa 0 col
   motore vettorizzato, quasi col motore a eventi (arrotondamenti del broker).
4. Bot con archivio, cicli su più mesi (orologio finto, una pausa, cicli simulati): /api/bot/equity/monthly composto =
   equity finale / prima − 1, e uguale alla funzione della pagina (botMonthly, node) su un state/equity.csv scritto con
   le stesse righe, come lo legge il sito senza server.
5. Nessun import di rete, FastAPI, `config` o del server a livello di modulo nei file di PY_FILES (il sito in Pyodide),
   e ogni modulo del progetto che importano è anch'esso nel sito; core/bot_months.py resta fuori (serve al server).

Solo dati mock o costruiti: nessuna chiamata di rete.
"""

from __future__ import annotations

import ast
import csv
import io
import json
import math
from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from tests import test_round10_integration as r10
from tests.conftest import FixedSignal
from tests.test_dashboard_page import _same_json, needs_node, run_js
from tests.test_jobs import api_jobs, poll_done, post_job  # noqa: F401  (api_jobs è una fixture)

ROOT = Path(__file__).resolve().parent.parent
ROUND11_KEYS = r10.ROUND11_KEYS
NEW_ROUTE = ("GET", "/api/bot/equity/monthly")
# Rotte di 86f6501 (base del giro), lette da main.app.routes del commit estratto con git archive (senza HEAD).
ROUTES_86F6501 = {
    ("GET", "/"), ("GET", "/api/backtest"), ("GET", "/api/backtest/costs"), ("GET", "/api/backtest/grid"),
    ("GET", "/api/backtest/holdout"), ("GET", "/api/backtest/monte-carlo"), ("GET", "/api/backtest/multi"),
    ("GET", "/api/backtest/signal-study"), ("GET", "/api/bot/equity"), ("GET", "/api/data-health"),
    ("GET", "/api/jobs/stats"), ("GET", "/api/jobs/{job_id}"), ("GET", "/api/logs"), ("GET", "/api/rating"),
    ("GET", "/api/signals"), ("GET", "/api/status"), ("GET", "/api/strategies"), ("GET", "/config.js"), ("GET", "/docs"),
    ("GET", "/docs/oauth2-redirect"), ("GET", "/health"), ("GET", "/openapi.json"), ("GET", "/redoc"),
    ("POST", "/api/bot/run-once"), ("POST", "/api/bot/start"), ("POST", "/api/bot/stop"), ("POST", "/api/jobs"),
    ("POST", "/api/jobs/{job_id}/cancel"),
}
# Voci 99/102: comandi d'emergenza (protetti), le sole rotte in più oltre a NEW_ROUTE.
CONTROL_ROUTES = {("POST", "/api/bot/unblock"), ("POST", "/api/bot/flatten"), ("POST", "/api/bot/resume")}
I13_KEYS = {"symbol", "initial_capital", "source", "rows"}


# ------------------------------------------------ 1. Predefiniti: come 86f6501, salvo le chiavi nuove e l'endpoint
def test_defaults_are_those_of_86f6501_except_the_round_11_keys_and_endpoint(ref_now):
    import main
    from core.engine import EQUITY_ROW_FIELDS
    from web import static_api

    got = r10.fingerprint()
    # Bot, stato, campi di prima del backtest (API e sito, costi compresi): identici all'impronta del giro 10.
    for where in (("status", "keys"), ("bot", "status_keys")):
        ref_keys, new_keys = r10.REFERENCE[where[0]][where[1]], got[where[0]][where[1]]
        extra = {"strategy_exits"} | (r10.CONTROL_STATUS_KEYS if where == ("status", "keys") else set())   # voci 99/102
        assert set(new_keys) - set(ref_keys) == extra and not set(ref_keys) - set(new_keys), where
        got[where[0]][where[1]] = ref_keys
    r10._close(r10.REFERENCE, got)
    assert got["site"] == {k: v["digest"] for k, v in got["api"].items()}
    with TestClient(main.app) as client:
        # Le chiavi della risposta intera sono quelle di prima più le tre nuove, nient'altro (API e sito).
        for name, q in r10.VARIANTS.items():
            body = client.get("/api/backtest", params={**r10.REF_QUERY, **q}).json()
            site = static_api.backtest({**r10.REF_QUERY, **q}, None)
            want = set(r10.REFERENCE["api"][name]["keys"]) | set(ROUND11_KEYS)
            assert set(body) == want and set(site) == want, (name, set(body) ^ want)
            assert all(isinstance(body[k], dict) for k in ROUND11_KEYS)
        # /api/backtest/costs: nessuna chiave nuova (l'impronta lo fissa per intero).
        costs = client.get("/api/backtest/costs", params=r10.REF_QUERY).json()
        assert not set(costs) & set(ROUND11_KEYS)
        # /api/bot/equity (I13) invariato; l'endpoint nuovo c'è ed è l'unica rotta in più.
        eq = client.get("/api/bot/equity", params={"limit": 5}).json()
        assert set(eq) == I13_KEYS and all(set(r) == set(EQUITY_ROW_FIELDS) for r in eq["rows"])
        assert client.get("/api/bot/equity/monthly").status_code == 200
    routes = {(m, rt.path) for rt in main.app.routes for m in (getattr(rt, "methods", None) or ()) if m != "HEAD"}
    assert routes == ROUTES_86F6501 | {NEW_ROUTE} | CONTROL_ROUTES, routes ^ (ROUTES_86F6501 | {NEW_ROUTE} | CONTROL_ROUTES)


@pytest.fixture
def ref_now(monkeypatch):
    """Serie mock con le date dell'impronta del giro 10; la cache dei dati dell'API si svuota prima e dopo."""
    import main
    import utils.data_fetcher as df_mod

    monkeypatch.setattr(df_mod, "utc_now", lambda: r10.REF_NOW)
    main.engine.fetcher.clear_cache()
    yield r10.REF_NOW
    main.engine.fetcher.clear_cache()


# ------------------------------------------------ 2. API = sito = lavori nelle tre chiavi nuove
RSI_LENS = {**{k: v for k, v in r10.REF_QUERY.items() if k not in ("short_window", "long_window")},
            "strategy": "rsi_macd_fuzzy", **{k: str(v) for k, v in r10.TUNED.items()}, "stop_loss_pct": "2",
            "take_profit_pct": "2", "lens": "5m"}
PARITY = {
    "vectorized": r10.REF_QUERY,
    "events": {**r10.REF_QUERY, "engine": "events"},
    "rsi_stops_lens": RSI_LENS,
    "rsi_stops_lens_events": {**RSI_LENS, "engine": "events"},
}


@pytest.mark.parametrize("name", list(PARITY))
def test_round11_keys_are_the_same_on_the_api_the_site_and_the_jobs(name, ref_now, api_jobs):  # noqa: F811
    import main
    from web import static_api

    q = PARITY[name]
    api_jobs()
    with TestClient(main.app) as client:
        r = client.get("/api/backtest", params=q)
        assert r.status_code == 200, r.text
        job = post_job(client, "backtest", q)
        assert job.status_code == 202, job.text
        done = poll_done(client, job.json()["id"])
    api, site = r.json(), static_api.backtest(q, None)
    assert done["status"] == "done", done
    for key in ROUND11_KEYS:
        assert api[key] == site[key] == done["result"][key], key
    json.dumps({k: api[k] for k in ROUND11_KEYS}, allow_nan=False)
    # Stesso periodo e capitale del Buy & Hold: rendimenti dalla barra dopo t0, composto dei mesi = rendimento della curva.
    curve = api["equity_curve"]
    rel, summ = api["relative_metrics"], api["monthly_summary"]
    assert rel["bars"] + rel["dropped_bars"] == len(curve) - 1
    capital = api["metrics"]["initial_capital"]
    # (l'equity della curva nella risposta è arrotondata al centesimo: 0,005 su 10 000 = 5e-5 punti percentuali)
    assert abs(summ["compounded_pct"] - (curve[-1]["equity"] / capital - 1) * 100) <= 1e-4
    bench = api["risk_profile"]["benchmark"]
    assert bench["max_drawdown_pct"] == api["benchmark_metrics"]["max_drawdown_pct"]
    assert api["risk_profile"]["strategy"]["max_drawdown_pct"] == api["metrics"]["max_drawdown_pct"]


def _it(v, d=2, sign=False):
    """Numero come lo scrive la pagina (num()/signed(): decimali fissi, virgola, punto delle migliaia; null = «—»)."""
    if v is None:
        return "—"
    r = float(f"{v:.{d}f}")
    s = f"{abs(r):,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return ("+" if sign and r > 0 else "-" if r < 0 else "") + s


@needs_node
@pytest.mark.parametrize("name", ["vectorized", "rsi_stops_lens_events"])
def test_the_page_views_read_the_real_round11_keys(name, ref_now):
    """Le viste pure della pagina sui contratti veri (I24-I26), non su risposte finte."""
    from web import static_api

    body = static_api.backtest(PARITY[name], None)
    rel, risk, summ = body["relative_metrics"], body["risk_profile"], body["monthly_summary"]
    got = run_js(f"[relativeView({json.dumps(rel)}), riskView({json.dumps(risk)}), "
                 f"monthBars({json.dumps(body['monthly_returns'])}, {json.dumps(summ)})]")
    view, rv, bars = got
    assert [r[0] for r in view["rows"]] == ["beta", "alpha_annual_pct", "correlation", "tracking_error_pct", "information_ratio"]
    assert [r[2] for r in view["rows"]] == [_it(rel["beta"], 4), _it(rel["alpha_annual_pct"], 2, True), _it(rel["correlation"], 4),
                                            _it(rel["tracking_error_pct"], 2), _it(rel["information_ratio"], 3, True)]
    assert view["notes"] == rel["notes"] and view["method"] == rel["method"] and view["few"] == rel["few_bars"]
    word = lambda p: p["level"] or "non classificato"   # noqa: E731
    assert rv["line"] == "Profilo di rischio: %s · Buy & Hold: %s · recupero del drawdown peggiore: %s" % (
        word(risk["strategy"]), word(risk["benchmark"]), risk["strategy"]["recovery"] or "non classificato")
    assert rv["rules"] == risk["rules"] and rv["strategy"]["levelText"] == risk["strategy"]["level_text"]
    assert [b["month"] for b in bars["bars"] if b["partial"]] == summ["partial_months"]
    assert [b["month"] for b in bars["bars"]] == [r["month"] for r in body["monthly_returns"]]
    assert _same_json([bars["mean"], bars["benchMean"]], [summ["mean_full_pct"], summ["benchmark_mean_full_pct"]])


# ------------------------------------------------ 3. Sempre investita lungo la strada dell'API
@pytest.mark.parametrize("engine", ["vectorized", "events"])
def test_always_invested_through_backtest_response_has_beta_one(engine):
    from strategy.quant_model import StrategyParams
    from utils.data_fetcher import generate_mock_ohlcv
    from web import report

    data = generate_mock_ohlcv("SPY", "2y", "1d").assign(sig=1)
    strategy = FixedSignal(StrategyParams(fee_bps=5, slippage_bps=5, position_size_pct=100))
    body = report.backtest_response(strategy, data, 252, {"symbol": "SPY", "interval": "1d"}, engine=engine)
    rel = body["relative_metrics"]
    assert rel["information_ratio"] is None and report.REL_SAME_TEXT in rel["notes"]
    if engine == "vectorized":
        assert (rel["beta"], rel["alpha_annual_pct"], rel["correlation"], rel["tracking_error_pct"]) == (1.0, 0.0, 1.0, 0.0)
    else:   # arrotondamenti del broker: quasi
        assert abs(rel["beta"] - 1) < 1e-4 and abs(rel["alpha_annual_pct"]) < 1e-2 and rel["tracking_error_pct"] < 0.01
    # Il profilo della strategia e quello del Buy & Hold sono sulla stessa curva (a meno dei costi d'ingresso).
    s, b = body["risk_profile"]["strategy"], body["risk_profile"]["benchmark"]
    assert s["bars"] == b["bars"] and s["drawdowns"] == b["drawdowns"] and s["level"] == b["level"]


# ------------------------------------------------ 4. Mesi del bot dall'archivio = funzione della pagina sul CSV
class _Clock:
    """Orologio finto del motore: `evaluated_at` (core.engine._now) e quindi il timestamp delle righe di equity."""

    def __init__(self):
        self.iso = None

    def __call__(self):
        return self.iso


class _Source:
    """Come tests.test_bot_equity._Reveal, ma la fonte di ogni ciclo si sceglie (yahoo = dati veri, mock = simulati)."""

    last_source_used = "yahoo"

    def __init__(self, full, k):
        self.full, self.k, self.source = full, k, "yahoo"

    def pin(self, *a):
        pass

    def now(self):
        return self.full.index[self.k - 1] + pd.Timedelta(minutes=30)

    def get_ohlcv_with_info(self, symbol, period, interval):
        from utils.data_fetcher import DataInfo

        df = self.full.iloc[: self.k].copy()
        return df, DataInfo(symbol=symbol, interval=interval, requested_source=self.source, source=self.source,
                            rows=len(df), last_bar=df.index[-1].isoformat(),
                            fetched_at=(self.now() - pd.Timestamp(0)).total_seconds())


# Istanti UTC dei cicli: gennaio-marzo, aprile senza cicli (bot spento), maggio con un ciclo su dati simulati, giugno.
CYCLE_TIMES = ["2026-01-12T10:00:00+00:00", "2026-01-20T10:00:00+00:00", "2026-01-31T23:00:00+00:00",
               "2026-02-03T10:00:00+00:00", "2026-02-27T10:00:00+00:00", "2026-03-02T10:00:00+00:00",
               "2026-03-16T10:00:00+00:00", "2026-03-31T10:00:00+00:00", "2026-05-04T10:00:00+00:00",
               "2026-05-12T10:00:00+00:00", "2026-05-29T10:00:00+00:00", "2026-06-01T10:00:00+00:00",
               "2026-06-15T10:00:00+00:00", "2026-06-30T10:00:00+00:00", "2026-07-03T10:00:00+00:00"]
MOCK_CYCLES = {"2026-05-12T10:00:00+00:00"}


@needs_node
def test_bot_months_from_the_archive_equal_the_page_on_the_same_equity_csv(tmp_path, monkeypatch):
    import core.engine as engine_mod
    import main
    from config import Settings
    from core.bot_months import bot_monthly
    from core.engine import TradingEngine
    from tools.bot_once import EQUITY_FIELDS
    from utils.data_fetcher import generate_mock_ohlcv

    full = generate_mock_ohlcv("X", "60d", "1h")
    clock = _Clock()
    monkeypatch.setattr(engine_mod, "_now", clock)
    cfg = replace(Settings(), data_source="mock", symbol="X", data_interval="1h", data_period="60d", broker="paper",
                  state_db_path=str(tmp_path / "bot.db"))
    fetcher = _Source(full, 60)
    eng = TradingEngine(cfg, fetcher=fetcher, clock=fetcher.now)
    signals = [1, 1, 0, 1, 1, 0, 0, 1, 1, 1, 0, 1, 1, 0, 1]

    def latest(data):
        return {"timestamp": data.index[-1].isoformat(), "close": float(data["close"].iloc[-1]),
                "signal": signals[min(eng.cycles, len(signals) - 1)], "action": "HOLD"}

    monkeypatch.setattr(eng.strategy, "latest_signal", latest)
    for ts in CYCLE_TIMES:
        clock.iso = ts
        fetcher.source = "mock" if ts in MOCK_CYCLES else "yahoo"
        eng.run_cycle()
        fetcher.k += 7
    rows = eng.equity(limit=5000)["rows"]
    assert eng.equity()["source"] == "state_db" and [r["timestamp"] for r in rows] == CYCLE_TIMES
    assert len({r["equity"] for r in rows}) > 3, "il conto deve muoversi: il test non proverebbe nulla"

    monkeypatch.setattr(main, "engine", eng)
    body = TestClient(main.app).get("/api/bot/equity/monthly").json()
    assert body["source"] == "state_db" and body["reserve"] is False and body["notes"] == []
    months, summ = body["months"], body["summary"]
    assert [m["month"] for m in months] == ["2026-01", "2026-02", "2026-03", "2026-05", "2026-06", "2026-07"]
    may = months[3]
    assert may["gap_before"] and may["partial"] and may["simulated"] and may["mock_cycles"] == 1
    assert [m["month"] for m in months if not m["partial"] and not m["simulated"]] == ["2026-02", "2026-03", "2026-06"]
    # Composto = equity finale / prima − 1 (anche attraverso la pausa), e = prodotto dei mesi.
    first, last = rows[0], rows[-1]
    assert summ["compounded_pct"] == (last["equity"] / first["equity"] - 1) * 100 + 0.0
    assert summ["buy_hold_compounded_pct"] == (last["price"] / first["price"] - 1) * 100 + 0.0
    prod = math.prod(1 + m["return_pct"] / 100 for m in months)
    assert math.isclose((prod - 1) * 100, summ["compounded_pct"], rel_tol=1e-9, abs_tol=1e-9)
    pure = bot_monthly(rows)
    assert {k: body[k] for k in ("first", "last", "cycles", "months", "summary")} == pure

    # Il sito senza server: le stesse righe in state/equity.csv (come le scrive tools/bot_once.py), lette dalla pagina.
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=EQUITY_FIELDS, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in EQUITY_FIELDS})
    page = run_js(f"botMonthly(parseEquityCsv({json.dumps(buf.getvalue())}))")
    assert _same_json(page, pure), (page, pure)


# ------------------------------------------------ 5. File del sito senza server: niente server né rete
SERVER_ONLY = {"fastapi", "starlette", "uvicorn", "yfinance", "requests", "httpx", "aiohttp", "urllib3", "socket",
               "config", "main", "core.engine", "core.state_store", "core.bot_months", "core.standby",
               "urllib.request", "http.client", "sqlite3"}


def _module_level_imports(tree: ast.Module) -> set[str]:
    """Moduli importati fuori da funzioni e classi (anche dentro if/try a livello di modulo)."""
    found: set[str] = set()

    def visit(nodes):
        for n in nodes:
            if isinstance(n, ast.Import):
                found.update(a.name for a in n.names)
            elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                found.add(n.module)
                found.update(f"{n.module}.{a.name}" for a in n.names)
            elif isinstance(n, ast.If) and ast.unparse(n.test) in ("TYPE_CHECKING", "typing.TYPE_CHECKING"):
                visit(n.orelse)          # «if TYPE_CHECKING:» non gira mai (solo per i tipi, come in execution/broker.py)
            elif isinstance(n, (ast.If, ast.Try, ast.With)) or type(n).__name__ == "TryStar":
                for field in ("body", "orelse", "finalbody"):
                    visit(getattr(n, field, []) or [])
                for h in getattr(n, "handlers", []) or []:
                    visit(h.body)
    visit(tree.body)
    return found


def test_static_site_files_import_nothing_of_the_server_at_module_level():
    from tools.build_static_site import PY_FILES

    assert "core/bot_months.py" not in PY_FILES, "i mesi del bot nel sito sono in JavaScript (botMonthly)"
    site_modules = {f[:-3].replace("/", ".").removesuffix(".__init__") for f in PY_FILES}
    project = {p.name for p in ROOT.iterdir() if p.is_dir() and (p / "__init__.py").exists()} | {"config", "main"}
    for f in PY_FILES:
        names = _module_level_imports(ast.parse((ROOT / f).read_text(encoding="utf-8")))
        bad = {n for n in names if n in SERVER_ONLY or n.split(".")[0] in SERVER_ONLY}
        assert not bad, (f, bad)
        # Ogni modulo del progetto importato a livello di modulo deve essere nel sito (in Pyodide non c'è altro).
        for n in names:
            parts = n.split(".")
            if parts[0] not in project:
                continue
            candidates = {".".join(parts[:i]) for i in range(1, len(parts) + 1)}
            assert candidates & site_modules, (f, n)
