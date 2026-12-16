"""Sito statico per GitHub Pages: snapshot dei dati, API in Pyodide, costruzione del sito."""

import json
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest
from fastapi.testclient import TestClient

import utils.data_fetcher as df_mod
from tools import build_static_site, data_snapshot
from utils.data_fetcher import generate_mock_ohlcv
from web import static_api


def _csv(symbol="SPY", period="5y") -> str:
    d = generate_mock_ohlcv(symbol, period, "1d")
    d.index.name = "date"
    return d.round(6).to_csv()


# --------------------------------------------------------------- Snapshot
def test_snapshot_writes_csv_and_index(tmp_path, monkeypatch):
    monkeypatch.setattr(df_mod, "fetch_yahoo", lambda s, p, i: generate_mock_ohlcv(s, "1y", i))
    assert data_snapshot.main(["--out", str(tmp_path), "--symbols", "SPY,BTC-USD"]) == 0
    index = json.loads((tmp_path / "index.json").read_text())
    assert set(index["symbols"]) == {"SPY", "BTC-USD"}
    assert index["symbols"]["SPY"]["ok"] is True and index["symbols"]["SPY"]["rows"] > 200
    df = pd.read_csv(tmp_path / "SPY.csv", index_col="date", parse_dates=True)
    assert list(df.columns) == ["open", "high", "low", "close", "volume"]


def test_snapshot_keeps_old_file_when_yahoo_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(df_mod, "fetch_yahoo", lambda s, p, i: generate_mock_ohlcv(s, "1y", i))
    data_snapshot.main(["--out", str(tmp_path), "--symbols", "SPY"])
    before = (tmp_path / "SPY.csv").read_text()

    def down(*_a, **_k):
        raise df_mod.DataFetchError("bloccato")

    monkeypatch.setattr(df_mod, "fetch_yahoo", down)
    assert data_snapshot.main(["--out", str(tmp_path), "--symbols", "SPY"]) == 1
    assert (tmp_path / "SPY.csv").read_text() == before
    entry = json.loads((tmp_path / "index.json").read_text())["symbols"]["SPY"]
    assert entry["ok"] is False and "bloccato" in entry["error"] and entry["rows"] > 200


def test_snapshot_refreshes_only_what_is_due(tmp_path, monkeypatch):
    calls = []
    fail = set()

    def fake(s, p, i):
        calls.append(s)
        if s in fail:
            raise df_mod.DataFetchError("bloccato")
        return generate_mock_ohlcv(s, "1y", i)

    monkeypatch.setattr(df_mod, "fetch_yahoo", fake)
    index_path = tmp_path / "index.json"

    def run(symbols="SPY,QQQ"):
        calls.clear()
        code = data_snapshot.main(["--out", str(tmp_path), "--symbols", symbols, "--if-older-than", "20"])
        return code, list(calls)

    def age(symbol, key, hours):
        index = json.loads(index_path.read_text())
        index["symbols"][symbol][key] = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        index_path.write_text(json.dumps(index))

    assert run() == (0, ["SPY", "QQQ"])
    assert run() == (0, [])                                   # recenti: niente rete
    assert run("SPY,QQQ,AAPL") == (0, ["AAPL"])                # solo il simbolo nuovo
    age("QQQ", "updated_at", 30)
    assert run() == (0, ["QQQ"])                              # solo quello scaduto
    fail.add("SPY"); age("SPY", "updated_at", 30)
    assert run() == (1, ["SPY"])                              # fallisce, il file resta
    assert run() == (0, [])                                   # appena fallito: si aspetta
    age("SPY", "failed_at", data_snapshot.RETRY_AFTER_HOURS + 1)
    fail.clear()
    assert run() == (0, ["SPY"])                              # riprova dopo la pausa
    assert json.loads(index_path.read_text())["symbols"]["SPY"]["ok"] is True


def test_snapshot_bad_symbol_does_not_stop_the_others(tmp_path, monkeypatch):
    monkeypatch.setattr(df_mod, "fetch_yahoo", lambda s, p, i: generate_mock_ohlcv(s, "1y", i))
    assert data_snapshot.main(["--out", str(tmp_path), "--symbols", "SPY,../X,QQQ"]) == 1
    index = json.loads((tmp_path / "index.json").read_text())
    assert index["symbols"]["SPY"]["ok"] and index["symbols"]["QQQ"]["ok"]
    assert index["symbols"]["../X"]["ok"] is False


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "SPY;rm"])
def test_snapshot_rejects_unsafe_symbols(bad):
    with pytest.raises(ValueError):
        data_snapshot.file_name(bad)


# ----------------------------------------------------- API in Pyodide
@pytest.mark.parametrize("symbol", ["SPY", "BTC-USD"])
def test_static_backtest_matches_the_api_on_mock_data(symbol):
    import main

    q = {"symbol": symbol, "short_window": "10", "long_window": "30", "period": "2y"}
    with TestClient(main.app) as client:
        api = client.get("/api/backtest", params=q).json()
        api_costs = client.get("/api/backtest/costs", params=q).json()
    mine = static_api.backtest(q, None)
    assert mine["metrics"] == api["metrics"]
    assert mine["equity_curve"] == api["equity_curve"] and mine["trades"] == api["trades"]
    assert mine["data_source"] == "mock"
    # Ipotesi, impronta dei dati e metriche del Buy & Hold (Piano 20, 24 e 51): uguali, chiave per chiave.
    assert mine["assumptions"] == api["assumptions"] and mine["assumptions"]["data_warning"] is True
    assert mine["benchmark_metrics"] == api["benchmark_metrics"]
    assert mine == api
    assert static_api.costs(q, None)["rows"] == api_costs["rows"]


@pytest.mark.parametrize("execution", ["next_open", "close"])
def test_static_and_api_execution_param_equal(execution):
    import main

    q = {"symbol": "SPY", "short_window": "10", "long_window": "30", "period": "2y", "execution": execution}
    with TestClient(main.app) as client:
        api = client.get("/api/backtest", params=q).json()
        api_costs = client.get("/api/backtest/costs", params=q).json()
        assert client.get("/api/backtest", params={**q, "execution": "vwap"}).status_code == 422
    mine = static_api.backtest(q, None)
    assert mine["metrics"] == api["metrics"] and mine["metrics"]["params"]["execution"] == execution
    assert mine["equity_curve"] == api["equity_curve"] and mine["trades"] == api["trades"]
    assert static_api.costs(q, None)["rows"] == api_costs["rows"]
    with pytest.raises(ValueError):
        static_api.backtest({**q, "execution": "vwap"}, None)


def test_static_and_api_position_size_equal(monkeypatch):
    import main

    q = {"symbol": "SPY", "short_window": "10", "long_window": "30", "period": "2y", "position_size_pct": "40"}
    whole = {k: v for k, v in q.items() if k != "position_size_pct"}
    with TestClient(main.app) as client:
        api = client.get("/api/backtest", params=q).json()
        api_costs = client.get("/api/backtest/costs", params=q).json()
        api_whole = client.get("/api/backtest", params=whole).json()
    mine = static_api.backtest(q, None)
    assert mine == api and mine["metrics"]["params"]["position_size_pct"] == 40.0
    assert mine["assumptions"]["sizing"] == api["assumptions"]["sizing"] == {"sizer": "percent",
                                                                             "position_size_pct": 40.0,
                                                                             "trade_quantity_modeled": False}
    assert static_api.costs(q, None) == api_costs
    assert mine["metrics"]["total_return_pct"] != api_whole["metrics"]["total_return_pct"]
    assert static_api.backtest(whole, None) == api_whole
    # Stesso messaggio quando il predefinito è un bot che non investe.
    monkeypatch.setattr(static_api, "DEFAULT_POSITION_SIZE_PCT", 0.0)
    monkeypatch.setattr(main, "settings", __import__("dataclasses").replace(main.settings, position_size_pct=0.0))
    with TestClient(main.app) as client:
        detail = client.get("/api/backtest", params=whole).json()["detail"]
    with pytest.raises(ValueError) as exc:
        static_api.backtest(whole, None)
    assert str(exc.value) == detail == "il bot non investe: indica position_size_pct"
    assert static_api.backtest(q, None) == api


@pytest.mark.parametrize("value", ["0", "-3", "100.5", "nan", "inf", "x", "", " 40x"])
def test_static_and_api_reject_the_same_position_sizes(value):
    import main

    q = {"symbol": "SPY", "short_window": "10", "long_window": "30", "period": "2y", "position_size_pct": value}
    with TestClient(main.app) as client:
        assert client.get("/api/backtest", params=q).status_code == 422
        assert client.get("/api/backtest/costs", params=q).status_code == 422
    with pytest.raises(ValueError):
        static_api.backtest(q, None)
    with pytest.raises(ValueError):
        static_api.costs(q, None)


@pytest.mark.parametrize("execution", ["next_open", "close"])
def test_static_and_api_stops_equal(execution):
    import main

    q = {"symbol": "SPY", "short_window": "10", "long_window": "30", "period": "2y", "execution": execution,
         "stop_loss_pct": "3", "take_profit_pct": "6", "trailing_pct": "5"}
    with TestClient(main.app) as client:
        api = client.get("/api/backtest", params=q).json()
        api_costs = client.get("/api/backtest/costs", params=q).json()
        plain = client.get("/api/backtest", params={k: v for k, v in q.items() if not k.endswith("_pct")}).json()
    mine = static_api.backtest(q, None)
    assert mine == api and static_api.costs(q, None) == api_costs
    assert mine["assumptions"]["stops"] == api["assumptions"]["stops"] == {"stop_loss_pct": 3, "take_profit_pct": 6,
                                                                           "trailing_pct": 5}
    assert mine["assumptions"]["execution"] == api["assumptions"]["execution"]
    assert mine["assumptions"]["execution"]["mode"] == execution
    m = api["metrics"]
    assert (m["params"]["stop_loss_pct"], m["params"]["take_profit_pct"], m["params"]["trailing_pct"]) == (3, 6, 5)
    assert sum(v for k, v in m["exit_reasons"].items() if k != "signal") > 0
    assert m["total_return_pct"] != plain["metrics"]["total_return_pct"] and "exit_reasons" not in plain["metrics"]
    assert {r["exit_reason"] for r in api["round_trips"]} - {None} <= {"signal", "stop_loss", "take_profit",
                                                                     "trailing_stop"}
    assert api_costs["rows"][0]["total_return_pct"] == m["total_return_pct"]


@pytest.mark.parametrize("name,value", [
    ("stop_loss_pct", "0"), ("stop_loss_pct", "100"), ("stop_loss_pct", "-2"), ("stop_loss_pct", "nan"),
    ("stop_loss_pct", "x"), ("take_profit_pct", "0"), ("take_profit_pct", "1000.01"), ("take_profit_pct", "inf"),
    ("trailing_pct", "100"), ("trailing_pct", "0"), ("trailing_pct", ""),
])
def test_static_and_api_reject_the_same_stop_values(name, value):
    import main

    q = {"symbol": "SPY", "short_window": "10", "long_window": "30", "period": "2y", name: value}
    with TestClient(main.app) as client:
        assert client.get("/api/backtest", params=q).status_code == 422
        assert client.get("/api/backtest/costs", params=q).status_code == 422
    with pytest.raises(ValueError):
        static_api.backtest(q, None)
    with pytest.raises(ValueError):
        static_api.costs(q, None)
    # Ai limiti ammessi entrambi rispondono, e uguale.
    ok = {**q, name: {"take_profit_pct": "1000"}.get(name, "99.5")}
    with TestClient(main.app) as client:
        r = client.get("/api/backtest", params=ok)
    assert r.status_code == 200 and static_api.backtest(ok, None) == r.json()


@pytest.mark.parametrize("value", [" close", "close ", "Close", ""])
def test_static_and_api_reject_the_same_execution_values(value):
    import main

    # Né l'API né il sito statico ripuliscono il valore: spazi e maiuscole sono errori in entrambi.
    q = {"symbol": "SPY", "short_window": "10", "long_window": "30", "period": "2y", "execution": value}
    with TestClient(main.app) as client:
        assert client.get("/api/backtest", params=q).status_code == 422
        assert client.get("/api/backtest/costs", params=q).status_code == 422
    with pytest.raises(ValueError):
        static_api.backtest(q, None)
    with pytest.raises(ValueError):
        static_api.costs(q, None)


def test_execution_modes_give_different_results_on_mock_data():
    q = {"symbol": "SPY", "short_window": "10", "long_window": "30", "period": "2y"}
    nxt = static_api.backtest(q, None)
    cls = static_api.backtest({**q, "execution": "close"}, None)
    assert nxt["metrics"]["total_return_pct"] != cls["metrics"]["total_return_pct"]
    assert nxt["trades"][0]["price"] != cls["trades"][0]["price"]


def test_static_backtest_uses_the_snapshot_and_slices_the_period():
    csv = _csv("SPY", "5y")
    out = static_api.backtest({"symbol": "SPY", "short_window": "20", "long_window": "50", "period": "1y"}, csv)
    assert out["data_source"] == "snapshot"
    # Il periodo richiesto è quello dei dati; la curva parte dopo il riscaldamento (SMA 50: 49 barre).
    first, last = pd.Timestamp(out["metrics"]["data_start"]), pd.Timestamp(out["equity_curve"][-1]["date"])
    assert pd.Timedelta(days=360) <= last - first <= pd.Timedelta(days=366)
    assert out["metrics"]["warmup_bars"] == 49
    assert out["equity_curve"][0]["date"] == out["metrics"]["start"] > out["metrics"]["data_start"]
    full = static_api.backtest({"symbol": "SPY", "short_window": "20", "long_window": "50", "period": "max"}, csv)
    assert len(full["equity_curve"]) > len(out["equity_curve"])
    # Dati veri dello snapshot: niente avviso; l'impronta è quella delle barre usate, riscaldamento compreso.
    from web.report import dataset_sha256

    a = out["assumptions"]
    assert a["data_source"] == "snapshot" and a["data_warning"] is False
    used, _ = static_api.load_data("SPY", "1y", csv)
    assert a["dataset_rows"] == len(used) and a["dataset_sha256"] == dataset_sha256(used)
    assert full["assumptions"]["dataset_sha256"] != a["dataset_sha256"]
    # Stesso snapshot, stesso periodo: stessa impronta e stesso risultato.
    again = static_api.backtest({"symbol": "SPY", "short_window": "20", "long_window": "50", "period": "1y"}, csv)
    assert again == out


@pytest.mark.parametrize("q", [
    {"short_window": "50", "long_window": "20"},
    {"short_window": "0"},
    {"period": "3w"},
    {"symbol": ""},
])
def test_static_backtest_validates_like_the_api(q):
    params = {"symbol": "SPY", "short_window": "20", "long_window": "50", "period": "2y", **q}
    with pytest.raises(ValueError):
        static_api.backtest(params, None)


# ------------------------------------------------------- Costruzione del sito
def test_build_static_site(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "status.json").write_text('{"running": true}')
    (state / "notes.apk").write_text("non deve finire nel sito")
    data = tmp_path / "data"
    data.mkdir()
    (data / "SPY.csv").write_text(_csv())
    out = tmp_path / "_site"
    assert build_static_site.main(["--out", str(out), "--state", str(state), "--data", str(data),
                                   "--actions-url", "https://example.org/actions"]) == 0
    assert (out / "index.html").read_text().lower().startswith("<!doctype html>")
    config = (out / "config.js").read_text()
    assert "window.QTS_STATIC" in config and "https://example.org/actions" in config
    assert "QTS_API" not in config
    manifest = json.loads((out / "py" / "manifest.json").read_text())
    assert {"web/static_api.py", "web/report.py", "strategy/quant_model.py"} <= set(manifest["files"])
    for f in manifest["files"]:
        assert (out / "py" / f).is_file(), f
    assert manifest["packages"] == ["numpy", "pandas"]
    assert (out / "state" / "status.json").exists() and not (out / "state" / "notes.apk").exists()
    assert (out / "data" / "SPY.csv").exists()


def test_static_modules_do_not_import_server_only_packages():
    # In Pyodide non ci sono fastapi, yfinance e uvicorn: i moduli del sito non devono importarli.
    import ast
    from pathlib import Path

    root = Path(build_static_site.ROOT)
    for f in build_static_site.PY_FILES:
        tree = ast.parse((root / f).read_text(encoding="utf-8"))
        top = {a.name.split(".")[0] for n in tree.body if isinstance(n, ast.Import) for a in n.names}
        top |= {n.module.split(".")[0] for n in tree.body if isinstance(n, ast.ImportFrom) and n.module}
        assert not top & {"fastapi", "yfinance", "uvicorn", "requests", "httpx", "config"}, (f, top)


# ------------------------------------------------- Motore a eventi nel sito senza server (giro 4)
@pytest.mark.parametrize("extra", [{"trade_quantity": "0"}, {"trade_quantity": "2.5"}, {"execution": "close"},
                                   {"position_size_pct": "40"},
                                   # Rischio fisso per trade (giro 9, contratto I19), anche con il tetto e close.
                                   {"sizer": "volatility", "risk_pct": "0.5", "atr_mult": "3", "atr_window": "10"},
                                   {"sizer": "volatility", "position_size_pct": "30", "execution": "close"}])
def test_static_event_backtest_matches_the_api(extra):
    import main

    q = {"symbol": "SPY", "short_window": "10", "long_window": "30", "period": "2y", "engine": "events", **extra}
    with TestClient(main.app) as client:
        api = client.get("/api/backtest", params=q).json()
    mine = static_api.backtest(q, None)
    assert mine["assumptions"]["engine"] == "events" and mine["metrics"]["engine"] == "events"
    assert mine["trades"] == api["trades"] and mine["skipped"] == api["skipped"] and mine["bars"] == api["bars"]
    assert mine == api


def test_static_default_engine_is_vectorized_and_quantity_zero():
    q = {"symbol": "SPY", "short_window": "10", "long_window": "30", "period": "2y"}
    out = static_api.backtest(q, None)
    assert out["assumptions"]["engine"] == "vectorized" and "rejected" not in out
    ev = static_api.backtest({**q, "engine": "events"}, None)
    assert ev["metrics"]["trade_quantity"] == 0.0 and ev["metrics"]["sizing"] == "percent"
    auto = static_api.backtest({**q, "trade_quantity": "1.5"}, None)
    assert auto["assumptions"]["engine"] == "events" and auto["metrics"]["trade_quantity"] == 1.5


def test_browser_modules_run_the_event_backtest_without_config(tmp_path):
    # In Pyodide non c'è config.py (né pydantic o dotenv): i moduli del sito, broker compreso, non lo importano.
    import subprocess
    import sys
    from pathlib import Path

    root = Path(build_static_site.ROOT)
    code = (
        "import sys; sys.modules['config'] = None\n"
        "from web import static_api\n"
        "out = static_api.backtest({'symbol': 'SPY', 'period': '1y', 'short_window': '10', 'long_window': '30',"
        " 'engine': 'events', 'trade_quantity': '1'}, None)\n"
        "assert out['trades'] and 'config' not in [m for m in sys.modules if sys.modules[m] is not None]\n"
        "vol = static_api.backtest({'symbol': 'SPY', 'period': '1y', 'short_window': '10', 'long_window': '30',"
        " 'sizer': 'volatility'}, None)\n"
        "assert vol['trades'] and vol['assumptions']['sizing']['sizer'] == 'volatility'\n"
        "assert 'config' not in [m for m in sys.modules if sys.modules[m] is not None]\n"
        "print('ok')\n"
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr


def test_build_ships_the_event_backtest_modules(tmp_path):
    out = tmp_path / "_site"
    assert build_static_site.main(["--out", str(out)]) == 0
    files = json.loads((out / "py" / "manifest.json").read_text())["files"]
    for f in ("backtest/__init__.py", "backtest/event_driven.py", "core/__init__.py", "core/pipeline.py",
              "execution/__init__.py", "execution/broker.py", "execution/reconcile.py"):
        assert f in files and (out / "py" / f).is_file(), f
    # web/studies.py (studi del giro 4) e utils/candle_checks.py (qualità delle candele, giro 5) vanno nel
    # manifesto solo se ci sono: la pagina scarica ogni file elencato.
    root = build_static_site.ROOT
    # Così anche utils/market_calendar.py (calendari delle borse, giro 7).
    for rel in ("web/studies.py", "utils/candle_checks.py", "utils/market_calendar.py"):
        assert rel in build_static_site.OPTIONAL_PY_FILES
        assert (rel in files) == (root / rel).is_file(), rel


def test_build_refuses_a_missing_required_module(tmp_path, monkeypatch):
    monkeypatch.setattr(build_static_site, "PY_FILES", [*build_static_site.PY_FILES, "web/non_esiste.py"])
    with pytest.raises(FileNotFoundError):
        build_static_site.main(["--out", str(tmp_path / "_site")])


# ------------------------------------- Sito costruito: studi del giro 5 con i soli moduli del sito
def test_built_site_runs_grid_and_multi_with_only_its_own_modules(tmp_path):
    # Come nel browser: solo i file di site/py nel path (python -I, cartella di lavoro vuota), niente repo.
    import subprocess
    import sys

    out = tmp_path / "_site"
    assert build_static_site.main(["--out", str(out)]) == 0
    files = json.loads((out / "py" / "manifest.json").read_text())["files"]
    for rel in ("strategy/optimization.py", "utils/candle_checks.py", "utils/market_calendar.py", "web/studies.py"):
        assert rel in files, rel
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); sys.modules['config'] = None\n"
        "from web import static_api, studies\n"
        "q = {'symbol': 'SPY', 'period': '2y', 'short_window': '10', 'long_window': '30'}\n"
        "g = studies.grid({**q, 'short_windows': '5,10', 'long_windows': '30,50'}, None)\n"
        "assert g['cells_count'] == 4 and g['best'] is not None, g\n"
        "m = studies.multi({**q, 'symbols': 'SPY,QQQ'}, {'SPY': None, 'QQQ': None})\n"
        "assert [r['symbol'] for r in m['rows']] == ['SPY', 'QQQ'] and m['failed_count'] == 0, m\n"
        "b = static_api.backtest(q, None)\n"
        "assert b['assumptions']['candle_quality']['ok'] is True\n"
        "assert b['assumptions']['candle_quality']['calendar']['name'] == 'XNYS', b['assumptions']['candle_quality']\n"
        "t = static_api.backtest({**q, 'symbol': '7203.T'}, None)['assumptions']['candle_quality']\n"
        "assert t['calendar']['name'] == 'XTKS' and t['gaps'] == 0, t\n"
        "assert all(not f.startswith(sys.argv[2]) for f in (getattr(v, '__file__', '') or '' for v in sys.modules.values()))\n"
        "print('ok')\n"
    )
    work = tmp_path / "vuota"
    work.mkdir()
    r = subprocess.run([sys.executable, "-I", "-c", code, str(out / "py"), str(build_static_site.ROOT)],
                       cwd=work, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr[-2000:]
