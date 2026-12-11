"""
Strategia per nome nell'API, nel sito senza server, negli studi e nei lavori (giro 10, voce 72, contratto I21).

Senza `strategy` tutto è identico a prima; con `strategy=rsi_macd_fuzzy` i risultati sono quelli di
`RsiMacdFuzzy` costruita a mano; errori con lo stesso testo nell'API (422) e nel sito. Solo dati mock.
"""

from __future__ import annotations

import json
from dataclasses import fields, replace

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from backtest.event_driven import run_event_backtest
from strategy.quant_model import MovingAverageCrossover, StrategyParams
from strategy.rsi_macd import RsiMacdFuzzy, RsiMacdParams
import utils.data_fetcher as df_mod
from tests.test_jobs import api_jobs, poll_done, post_job  # noqa: F401  (api_jobs è una fixture)
from utils.data_fetcher import DataInfo, backtest_bars_per_year, generate_mock_ohlcv
from web import static_api, studies
from web.report import MA_ONLY_STUDIES, backtest_response, parse_strategy_query, strategies_response

BASE = {"symbol": "SPY", "period": "2y"}
RSI = {**BASE, "strategy": "rsi_macd_fuzzy", "rsi_window": "7", "threshold": "0.05"}
RSI_PARAMS = {"rsi_window": 7, "threshold": 0.05}
STUDY_PATHS = {"holdout": "/api/backtest/holdout", "monte-carlo": "/api/backtest/monte-carlo",
               "signal-study": "/api/backtest/signal-study", "grid": "/api/backtest/grid",
               "multi": "/api/backtest/multi"}


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    """Ora ferma: la serie mock finisce «oggi», e API, sito e calcolo a mano la generano in momenti diversi
    (a cavallo della mezzanotte UTC i dati sarebbero diversi)."""
    import main

    monkeypatch.setattr(df_mod, "utc_now", lambda: pd.Timestamp("2026-12-10 23:59:59"))
    main.engine.fetcher.clear_cache()
    yield
    main.engine.fetcher.clear_cache()


def test_the_frozen_clock_is_needed_across_midnight(monkeypatch):
    # Perché serve `frozen_now`: la serie mock finisce «oggi», quindi un secondo dopo la mezzanotte UTC il
    # calcolo a mano avrebbe dati diversi da quelli già letti dall'API (parità falsamente rotta).
    import main

    a = _data()[0]
    monkeypatch.setattr(df_mod, "utc_now", lambda: pd.Timestamp("2026-12-11 00:00:01"))
    main.engine.fetcher.clear_cache()
    b = _data()[0]
    assert a.index[-1] != b.index[-1]
    assert a.index[-1] == pd.Timestamp("2026-12-10")         # con l'ora ferma: sempre la stessa serie


def _dump(obj) -> str:
    return json.dumps(obj, sort_keys=True, allow_nan=False)


def _get(path: str, params):
    import main

    with TestClient(main.app) as client:
        return client.get(path, params=params)


def _data(symbol="SPY", period="2y", interval="1d"):
    import main

    data, info = main.engine.fetcher.get_ohlcv_with_info(symbol, period, interval)
    bpy = backtest_bars_per_year(symbol, interval, info.source)
    tail = {"symbol": symbol.upper(), "interval": interval, "period": period, "data_source": info.source}
    return data, bpy, tail


def _plain(obj):
    from fastapi.encoders import jsonable_encoder
    return json.loads(json.dumps(jsonable_encoder(obj), allow_nan=False))


# ------------------------------------------------------------------ 4. /api/strategies
def test_strategies_endpoint():
    r = _get("/api/strategies", {})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["default"] == "moving_average_crossover"
    assert [s["name"] for s in body["strategies"]] == ["moving_average_crossover", "rsi_macd_fuzzy"]
    ma, rsi = body["strategies"]
    assert ma["label"] == "Incrocio di medie mobili (SMA)" and ma["description"]
    assert ma["studies"] == ["holdout", "monte-carlo", "signal-study", "grid", "multi"]
    assert ma["params"] == [
        {"name": "short_window", "label": "SMA breve", "type": "int", "min": 1, "max": 400,
         "min_open": False, "max_open": False, "default": 20},
        {"name": "long_window", "label": "SMA lunga", "type": "int", "min": 2, "max": 500,
         "min_open": False, "max_open": False, "default": 50}]
    assert rsi["label"] == "RSI + MACD + stocastico (regole fuzzy)" and rsi["description"]
    assert rsi["studies"] == ["monte-carlo", "signal-study", "multi"]
    assert MA_ONLY_STUDIES == ("holdout", "grid")
    assert len(rsi["params"]) == 15
    by = {p["name"]: p for p in rsi["params"]}
    defaults = RsiMacdParams()
    for f in fields(RsiMacdParams):
        if f.name in by:
            assert by[f.name]["default"] == getattr(defaults, f.name), f.name
    assert by["sigma"] == {"name": "sigma", "label": "Ampiezza delle gaussiane (σ)", "type": "float", "min": 0.0,
                           "max": 10.0, "min_open": True, "max_open": False, "default": 1.0}
    assert by["threshold"]["max_open"] is True and by["rsi_window"]["type"] == "int"
    assert type(by["rsi_window"]["default"]) is int and type(by["rsi_low"]["default"]) is float
    # Sito senza server = API con la configurazione predefinita.
    assert static_api.strategies() == body
    assert strategies_response(None) == body


def test_strategies_defaults_follow_the_bot(monkeypatch):
    import main

    monkeypatch.setattr(main, "settings", replace(main.settings, short_window=12))
    out = main._strategy_defaults()
    assert out == {"moving_average_crossover": {"short_window": 12, "long_window": main.settings.long_window}}
    body = strategies_response(out)
    assert body["strategies"][0]["params"][0]["default"] == 12


# ------------------------------------------------------------------ 5. Senza strategy: identico a prima
SAME = [{}, {"engine": "events"}, {"stop_loss_pct": "5", "take_profit_pct": "10", "trailing_pct": "4"},
        {"position_size_pct": "40", "execution": "close"}, {"short_window": "10", "long_window": "30"},
        {"engine": "events", "trade_quantity": "2", "costs_breakdown": "true"}]


@pytest.mark.parametrize("extra", SAME)
def test_without_strategy_the_backtest_is_unchanged(extra):
    import main

    q = {**BASE, **extra}
    a = _get("/api/backtest", q)
    b = _get("/api/backtest", {**q, "strategy": "moving_average_crossover"})
    assert a.status_code == 200 and b.status_code == 200, (a.text, b.text)
    assert a.content == b.content
    # E uguale alla risposta costruita a mano con MovingAverageCrossover di sempre.
    data, bpy, tail = _data()
    cfg = main.settings
    params = StrategyParams(short_window=int(q.get("short_window", cfg.short_window)),
                            long_window=int(q.get("long_window", cfg.long_window)),
                            initial_capital=cfg.initial_capital, fee_bps=cfg.fee_bps,
                            execution=q.get("execution", "next_open"), slippage_bps=cfg.slippage_bps,
                            position_size_pct=float(q.get("position_size_pct", cfg.position_size_pct)),
                            stop_loss_pct=float(q["stop_loss_pct"]) if "stop_loss_pct" in q else None,
                            take_profit_pct=float(q["take_profit_pct"]) if "take_profit_pct" in q else None,
                            trailing_pct=float(q["trailing_pct"]) if "trailing_pct" in q else None)
    engine = q.get("engine", "auto")
    quantity = float(q.get("trade_quantity", 0.0))
    sizing = {"sizer": "auto", "risk_pct": cfg.sizer_risk_pct, "atr_mult": cfg.sizer_atr_mult,
              "atr_window": cfg.sizer_atr_window}
    by_hand = backtest_response(MovingAverageCrossover(params), data, bpy, tail, engine, quantity,
                                q.get("costs_breakdown") == "true", sizing)
    assert _dump(a.json()) == _dump(_plain(by_hand))
    # Sito senza server: stessa risposta con e senza strategy.
    mine = static_api.backtest(q, None)
    assert mine == a.json()
    assert static_api.backtest({**q, "strategy": "moving_average_crossover"}, None) == mine


def test_without_strategy_dataset_and_costs_are_unchanged():
    a = _get("/api/backtest", BASE).json()
    q = {**BASE, "dataset": a["assumptions"]["dataset_sha256"]}
    assert _get("/api/backtest", q).content == _get("/api/backtest", {**q, "strategy": "moving_average_crossover"}).content
    c1 = _get("/api/backtest/costs", BASE)
    c2 = _get("/api/backtest/costs", {**BASE, "strategy": "moving_average_crossover"})
    assert c1.status_code == 200 and c1.content == c2.content
    assert static_api.costs(BASE, None) == c1.json()


def test_parse_params_without_strategy_returns_the_same_object():
    for q in ({}, {"short_window": "10", "long_window": "30", "fee_bps": "2"}, {"execution": "close"}):
        symbol, period, interval, p = static_api.parse_params(q)
        assert type(p) is StrategyParams
    assert static_api.parse_params({})[3] == StrategyParams()


# ------------------------------------------------------------------ 6. RSI dall'API = RsiMacdFuzzy diretta
def test_rsi_from_the_api_equals_the_direct_strategy():
    import main

    r = _get("/api/backtest", RSI)
    assert r.status_code == 200, r.text
    body = r.json()
    data, bpy, tail = _data()
    cfg = main.settings
    params = RsiMacdParams(**RSI_PARAMS, initial_capital=cfg.initial_capital, fee_bps=cfg.fee_bps,
                           slippage_bps=cfg.slippage_bps, position_size_pct=cfg.position_size_pct)
    direct = RsiMacdFuzzy(params).backtest(data, bars_per_year=bpy)
    want = _plain(direct.to_dict())
    assert body["metrics"]["strategy"] == "rsi_macd_fuzzy"
    assert body["metrics"]["params"] == want["metrics"]["params"]
    for key in ("total_return_pct", "cagr_pct", "sharpe_ratio", "max_drawdown_pct", "num_trades",
                "buy_and_hold_return_pct", "final_equity"):
        assert body["metrics"][key] == want["metrics"][key], key
    assert body["trades"] == want["trades"] and body["equity_curve"] == want["equity_curve"]
    assert body["warmup"] == want["warmup"] and body["warmup"]["ready_bar"] == RsiMacdFuzzy(params).warmup_bars()
    assert body["metrics"]["num_trades"] >= 4
    # La posizione detenuta in t è il segnale di t-1 (niente look-ahead), anche via API.
    sig = RsiMacdFuzzy(params).generate_signals(data)["signal"].shift(1).fillna(0).astype(int)
    held = sig.iloc[len(sig) - len(body["equity_curve"]):].tolist()
    assert [p["in_market"] for p in body["equity_curve"]] == held
    # Sito = API.
    assert static_api.backtest(RSI, None) == body


def test_rsi_events_engine_equals_run_event_backtest():
    import main

    q = {**RSI, "engine": "events", "execution": "close", "stop_loss_pct": "3"}
    r = _get("/api/backtest", q)
    assert r.status_code == 200, r.text
    body = r.json()
    data, bpy, tail = _data()
    cfg = main.settings
    params = RsiMacdParams(**RSI_PARAMS, initial_capital=cfg.initial_capital, fee_bps=cfg.fee_bps,
                           slippage_bps=cfg.slippage_bps, execution="close", stop_loss_pct=3.0)
    ev = run_event_backtest(RsiMacdFuzzy(params), data, symbol="SPY", bars_per_year=bpy)
    assert [round(float(p), 4) for p in ev.trades["price"]] == [t["price"] for t in body["trades"]]
    assert body["metrics"]["final_equity"] == ev.metrics["final_equity"]
    assert body["metrics"]["engine"] == "events"
    assert static_api.backtest(q, None) == body


def test_rsi_costs_and_bot_defaults(monkeypatch):
    import main

    c = _get("/api/backtest/costs", RSI)
    assert c.status_code == 200, c.text
    assert static_api.costs(RSI, None) == c.json()
    # Predefiniti dei campi RSI nell'API: STRATEGY_PARAMS quando il bot usa RSI (decisione 9).
    monkeypatch.setattr(main, "settings", replace(main.settings, strategy="rsi_macd_fuzzy",
                                                  strategy_params={"rsi_window": 9}))
    a = _get("/api/backtest", {**BASE, "strategy": "rsi_macd_fuzzy"}).json()
    assert a["metrics"]["params"]["rsi_window"] == 9
    b = _get("/api/backtest", {**BASE, "strategy": "rsi_macd_fuzzy", "rsi_window": "7"}).json()
    assert b["metrics"]["params"]["rsi_window"] == 7
    # La strategia predefinita resta le medie mobili anche se il bot usa RSI (decisione 8).
    assert _get("/api/backtest", BASE).json()["metrics"]["params"].get("short_window") == main.settings.short_window
    body = _get("/api/strategies", {}).json()
    assert {p["name"]: p["default"] for p in body["strategies"][1]["params"]}["rsi_window"] == 9


# ------------------------------------------------------------------ 7. Rifiuti: API 422 = testo del sito
RSI_ALLOWED = str(sorted(["rsi_window", "macd_fast", "macd_slow", "macd_signal", "sto_k", "sto_smooth", "norm_window",
                          "rsi_low", "rsi_med", "rsi_high", "sto_low", "sto_med", "sto_high", "sigma", "threshold"]))
REJECT = [
    ({"strategy": "xyz"}, "strategy deve essere uno di ['moving_average_crossover', 'rsi_macd_fuzzy'], ricevuto 'xyz'"),
    ({"strategy": ""}, "strategy deve essere uno di ['moving_average_crossover', 'rsi_macd_fuzzy'], ricevuto ''"),
    # Oltre 40 caratteri: stesso testo troncato nell'API e nel sito (nessun limite di lunghezza nel Query).
    ({"strategy": "x" * 50},
     "strategy deve essere uno di ['moving_average_crossover', 'rsi_macd_fuzzy'], ricevuto '" + "x" * 40 + "…'"),
    ({"strategy": "s" * 200},
     "strategy deve essere uno di ['moving_average_crossover', 'rsi_macd_fuzzy'], ricevuto '" + "s" * 40 + "…'"),
    ({"strategy": "y" * 5000},
     "strategy deve essere uno di ['moving_average_crossover', 'rsi_macd_fuzzy'], ricevuto '" + "y" * 40 + "…'"),
    ({"strategy": "rsi_macd_fuzzy", "short_window": "10"},
     f"parametri sconosciuti per rsi_macd_fuzzy: ['short_window']; ammessi: {RSI_ALLOWED}"),
    ({"rsi_window": "7"},
     "parametri sconosciuti per moving_average_crossover: ['rsi_window']; ammessi: ['long_window', 'short_window']"),
    ({"strategy": "rsi_macd_fuzzy", "rsi_window": "1"},
     "rsi_window deve essere tra 2 (compreso) e 200 (compreso), ricevuto 1"),
    ({"strategy": "rsi_macd_fuzzy", "rsi_window": "abc"}, "rsi_window deve essere un intero, ricevuto 'abc'"),
    ({"strategy": "rsi_macd_fuzzy", "rsi_window": "7.5"}, "rsi_window deve essere un intero, ricevuto '7.5'"),
    ({"strategy": "rsi_macd_fuzzy", "sigma": "0"}, "sigma deve essere tra 0 (escluso) e 10 (compreso), ricevuto 0"),
    ({"strategy": "rsi_macd_fuzzy", "sigma": "x"}, "sigma deve essere un numero"),
    ({"strategy": "rsi_macd_fuzzy", "sigma": "nan"}, "sigma deve essere tra 0 (escluso) e 10 (compreso), ricevuto nan"),
    ({"strategy": "rsi_macd_fuzzy", "threshold": "1"},
     "threshold deve essere tra 0 (compreso) e 1 (escluso), ricevuto 1"),
    ({"strategy": "rsi_macd_fuzzy", "macd_fast": "30", "macd_slow": "26"}, "macd_fast deve essere minore di macd_slow."),
    ({"strategy": "rsi_macd_fuzzy", "rsi_low": "60"}, "Serve 0 <= rsi_low < rsi_med < rsi_high <= 100."),
    ({"strategy": "rsi_macd_fuzzy", "rsi_window": "1" * 400}, None),
]


@pytest.mark.parametrize(("extra", "text"), REJECT)
def test_api_and_site_reject_with_the_same_text(extra, text):
    q = {**BASE, **extra}
    r = _get("/api/backtest", q)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    if text is not None:
        assert detail == text
    else:
        assert len(detail) < 200 and "…" in detail
    for fn in (static_api.backtest, static_api.costs):
        with pytest.raises(ValueError) as exc:
            fn(q, None)
        assert str(exc.value) == detail
    assert _get("/api/backtest/costs", q).json()["detail"] == detail


@pytest.mark.parametrize("kind", ["holdout", "monte-carlo", "signal-study", "grid", "multi"])
def test_long_strategy_has_the_same_text_in_studies_jobs_and_site(kind, api_jobs):  # noqa: F811
    # 200 caratteri: niente 422 di pydantic (max_length), lo stesso testo troncato del sito e dei lavori.
    import main

    text = "strategy deve essere uno di ['moving_average_crossover', 'rsi_macd_fuzzy'], ricevuto '" + "s" * 40 + "…'"
    q = {**BASE, "strategy": "s" * 200}
    r = _get(STUDY_PATHS[kind], q)
    assert r.status_code == 422 and r.json()["detail"] == text, r.text
    site = {"monte-carlo": studies.monte_carlo, "signal-study": studies.signal_study}.get(kind) or getattr(studies, kind)
    with pytest.raises(ValueError) as exc:
        site(q, None)
    assert str(exc.value) == text
    api_jobs()
    with TestClient(main.app) as client:
        for job_kind in dict.fromkeys((kind, "backtest")):
            r = post_job(client, job_kind, q)
            assert r.status_code == 422 and r.json()["detail"] == text, r.text


def test_errors_come_after_the_backtest_parameters_and_before_dataset():
    # Strategia sbagliata ed execution sbagliata: prima execution (come le finestre SMA di sempre).
    with pytest.raises(ValueError, match="execution"):
        static_api.backtest({**BASE, "strategy": "xyz", "execution": "vwap"}, None)
    q = {**BASE, "strategy": "xyz", "dataset": "zz"}
    r = _get("/api/backtest", q)
    assert r.status_code == 422 and r.json()["detail"].startswith("strategy deve essere")
    with pytest.raises(ValueError, match="^strategy deve essere"):
        static_api.backtest(q, None)


def test_parse_strategy_query_mapped_and_defaults():
    common = {"initial_capital": 1000.0, "fee_bps": 1.0, "execution": "close", "slippage_bps": 0.0,
              "position_size_pct": 100.0}
    p = parse_strategy_query({"short_window": "abc"}, common, mapped={"short_window": 10, "long_window": None},
                             defaults={"moving_average_crossover": {"short_window": 5, "long_window": 40}})
    assert p == StrategyParams(short_window=10, long_window=40, **common)
    p = parse_strategy_query({"strategy": "rsi_macd_fuzzy", "sigma": " 2 "}, common,
                             defaults={"rsi_macd_fuzzy": {"rsi_window": 9}})
    assert p == RsiMacdParams(rsi_window=9, sigma=2.0, **common)
    assert parse_strategy_query({"strategy": None, "rsi_window": None}, common) == StrategyParams(**common)


# ------------------------------------------------------------------ 8. Studi
@pytest.mark.parametrize(("kind", "label"), [("holdout", "Lo studio training/test"), ("grid", "La griglia")])
def test_ma_only_studies_reject_rsi(kind, label, api_jobs):  # noqa: F811
    import main

    text = (f"{label} vale solo per strategy=moving_average_crossover (prova coppie di medie mobili), ricevuto "
            "strategy=rsi_macd_fuzzy: con questa strategia usa il backtest, il Monte Carlo, lo studio del segnale "
            "o più simboli")
    assert text == studies.STUDY_MA_ONLY_TEXT.format(label=label, strategy="rsi_macd_fuzzy")
    r = _get(STUDY_PATHS[kind], RSI)
    assert r.status_code == 422 and r.json()["detail"] == text
    # Prima delle opzioni dello studio, come i parametri del backtest.
    r = _get(STUDY_PATHS[kind], {**RSI, "short_windows": "x"})
    assert r.json()["detail"] == text
    with pytest.raises(ValueError) as exc:
        getattr(studies, kind)({**RSI, "short_windows": "x"}, None)
    assert str(exc.value) == text
    # Lavori: 422 sincrono, niente in coda.
    api_jobs()
    with TestClient(main.app) as client:
        r = post_job(client, kind, RSI)
        assert r.status_code == 422 and r.json()["detail"] == text
        assert client.get("/api/jobs/stats").json()["queued"] == 0
    with pytest.raises(ValueError, match="vale solo"):
        studies.check_study_strategy(kind, RsiMacdParams())
    studies.check_study_strategy(kind, StrategyParams())
    studies.check_study_strategy("monte-carlo", RsiMacdParams())


@pytest.mark.parametrize(("kind", "options"), [("monte-carlo", {"n": "200"}), ("signal-study", {}),
                                               ("multi", {"symbols": "SPY,BTC-USD"})])
def test_other_studies_run_rsi_like_the_direct_strategy(kind, options):
    import main
    from strategy import research

    q = {**RSI, **options}
    r = _get(STUDY_PATHS[kind], q)
    assert r.status_code == 200, r.text
    body = r.json()
    static = {"monte-carlo": studies.monte_carlo, "signal-study": studies.signal_study}.get(kind)
    if static is not None:
        assert _dump(static(q, None)) == _dump(body)
    else:
        assert _dump(studies.multi(q, None)) == _dump(body)
    cfg = main.settings
    params = RsiMacdParams(**RSI_PARAMS, initial_capital=cfg.initial_capital, fee_bps=cfg.fee_bps,
                           slippage_bps=cfg.slippage_bps)
    data, bpy, _ = _data()
    if kind == "monte-carlo":
        rt = RsiMacdFuzzy(params).backtest(data, bars_per_year=bpy).round_trips
        want = research.monte_carlo(rt, n=200, seed=studies.MC_SEED_DEFAULT, method="shuffle", exposure=1.0,
                                    bands=True)
        assert _dump(studies.plain(want)) == _dump({k: v for k, v in body.items() if k in want})
    elif kind == "signal-study":
        want = research.signal_study(RsiMacdFuzzy(params), data, horizons=(1, 5, 20), entry="next_open")
        assert body["events_total"] == len(want["events"]) > 0
    else:
        m = RsiMacdFuzzy(params).backtest(data, bars_per_year=bpy).metrics
        row = body["rows"][0]
        assert row["symbol"] == "SPY" and row["total_return_pct"] == m["total_return_pct"]
        assert row["num_trades"] == m["num_trades"]
        assert set(body["params"]) == {"initial_capital", "fee_bps", "slippage_bps", "execution",
                                       "position_size_pct", "stop_loss_pct", "take_profit_pct", "trailing_pct"}


@pytest.mark.parametrize("name", ["atr_window", "ATR_WINDOW", "atr-window", " Atr-Window ", "ATR_MULT"])
def test_backtest_only_parameters_in_any_spelling_are_ignored_by_the_studies(name, api_jobs):  # noqa: F811
    # Come a 1cd0334: i parametri del solo backtest, scritti in qualunque modo, non diventano «forse rsi_window?»
    # (GET, lavori e sito uguali).
    import main

    q = {**BASE, name: "3", "short_windows": "5,10", "long_windows": "30,50"}
    r = _get(STUDY_PATHS["holdout"], q)
    assert r.status_code == 200, r.text
    assert _dump(studies.holdout(q, None)) == _dump(r.json())
    api_jobs()
    with TestClient(main.app) as client:
        job = post_job(client, "grid", q)
        assert job.status_code == 202, job.text
        assert poll_done(client, job.json()["id"])["status"] == "done"


def test_misspelled_rsi_field_gets_a_suggestion():
    detail = _get(STUDY_PATHS["monte-carlo"], {**RSI, "rsi_windw": "7"}).json()["detail"]
    assert detail == "Parametro sconosciuto 'rsi_windw': forse 'rsi_window'?"
    with pytest.raises(ValueError) as exc:
        studies.monte_carlo({**RSI, "rsi_windw": "7"}, None)
    assert str(exc.value) == detail
    assert "strategy" in studies.BACKTEST_PARAMS


def test_backtest_only_parameters_are_still_ignored_by_the_studies():
    # `atr_window` (dimensionamento del backtest) somiglia a `rsi_window`: resta ignorato come prima.
    q = {**BASE, "atr_window": "14", "short_windows": "5,10", "long_windows": "30,50"}
    r = _get(STUDY_PATHS["holdout"], q)
    assert r.status_code == 200, r.text
    assert _dump(studies.holdout(q, None)) == _dump(r.json())
    assert _get(STUDY_PATHS["monte-carlo"], {**RSI, "atr_window": "14"}).status_code == 200


# ------------------------------------------------------------------ 9. Lavori
def test_backtest_job_with_rsi_equals_the_get(api_jobs):  # noqa: F811
    import main

    api_jobs()
    with TestClient(main.app) as client:
        r = post_job(client, "backtest", RSI)
        assert r.status_code == 202, r.text
        st = poll_done(client, r.json()["id"])
        get = client.get("/api/backtest", params=RSI)
        bad = post_job(client, "backtest", {**RSI, "rsi_window": "1"})
    assert st["status"] == "done" and st["result"] == get.json()
    assert st["result"]["metrics"]["params"]["rsi_window"] == 7
    assert bad.status_code == 422 and bad.json()["detail"].startswith("rsi_window deve essere tra 2")


def test_signal_study_job_with_rsi_equals_the_get(api_jobs):  # noqa: F811
    import main

    api_jobs()
    with TestClient(main.app) as client:
        r = post_job(client, "signal-study", RSI)
        assert r.status_code == 202, r.text
        st = poll_done(client, r.json()["id"])
        get = client.get(STUDY_PATHS["signal-study"], params=RSI)
    assert st["status"] == "done" and st["result"] == get.json()


def test_dataset_store_round_trip_with_rsi(monkeypatch):
    import main

    data = generate_mock_ohlcv("SPY", "2y", "1d")
    info = DataInfo(symbol="SPY", interval="1d", requested_source="mock", source="mock", rows=len(data),
                    last_bar=data.index[-1].isoformat(), fetched_at=0.0)
    monkeypatch.setattr(main.engine.fetcher, "get_ohlcv_with_info", lambda *a, **k: (data.copy(), info))
    a = _get("/api/backtest", RSI).json()
    b = _get("/api/backtest", {**RSI, "dataset": a["assumptions"]["dataset_sha256"]}).json()
    assert a == b
    assert np.isfinite(a["metrics"]["total_return_pct"]) and isinstance(pd.Timestamp(a["metrics"]["end"]), pd.Timestamp)
