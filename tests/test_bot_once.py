"""Bot a ciclo singolo per GitHub Actions: stato persistente tra un'esecuzione e l'altra."""

import json

import pytest

import utils.data_fetcher as df_mod
from execution.broker import STATUS_REJECTED, PaperBroker
from execution.reconcile import reconcile_broker
from tools import bot_once


# --------------------------------------------------- Stato del broker
def test_paper_broker_state_round_trip():
    b = PaperBroker(initial_cash=10_000, fee_bps=7)
    b.submit_order("BTC-USD", "BUY", 0.05, 60_000)
    b.submit_order("BTC-USD", "SELL", 0.02, 62_000)
    with pytest.raises(ValueError):
        b.submit_order("BTC-USD", "BUY", 100, 60_000)
    b.mark_price("BTC-USD", 61_000)
    state = json.loads(json.dumps(b.to_state()))          # passa da JSON come su disco
    c = PaperBroker.from_state(state)
    assert c.get_account() == b.get_account()
    assert c.rejected_count == 1 and c.rejected_orders[0].status == STATUS_REJECTED
    assert reconcile_broker(c).ok
    c.submit_order("BTC-USD", "SELL", 0.03, 63_000)        # il registro continua
    assert reconcile_broker(c).ok and c.get_position("BTC-USD") == pytest.approx(0, abs=1e-12)


def test_from_state_rejects_inconsistent_ledger():
    b = PaperBroker(initial_cash=1_000, fee_bps=0)
    b.submit_order("X", "BUY", 1, 100)
    state = b.to_state()
    state["cash"] = 5_000                                  # cassa che non torna con gli ordini
    with pytest.raises(ValueError, match="cash"):
        PaperBroker.from_state(state)


@pytest.mark.parametrize("change", [
    lambda st: st.update(version=2),
    lambda st: st["orders"][0].update(quantity=-1),                    # coerente ma senza senso
    lambda st: st["orders"][0].update(side="HOLD"),
    lambda st: st["last_prices"].update(X=-5),
])
def test_from_state_rejects_invalid_values(change):
    b = PaperBroker(initial_cash=1_000, fee_bps=0)
    b.submit_order("X", "BUY", 1, 100)
    b.mark_price("X", 101)
    state = json.loads(json.dumps(b.to_state()))
    change(state)
    with pytest.raises(ValueError):
        PaperBroker.from_state(state)


# ------------------------------------------------------ Ciclo singolo
@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_SOURCE", "mock")
    monkeypatch.setenv("SYMBOL", "BTC-USD")
    monkeypatch.setenv("DATA_INTERVAL", "1h")
    monkeypatch.setenv("DATA_PERIOD", "60d")
    monkeypatch.setenv("INITIAL_CAPITAL", "10000")
    return tmp_path / "state"


def test_first_run_creates_state(env):
    assert bot_once.main(["--state-dir", str(env)]) == 0
    status = json.loads((env / "status.json").read_text())
    assert status["mode"] == "github-actions" and status["cycles"] == 1
    assert status["running"] is True and status["symbol"] == "BTC-USD"
    assert status["last_signal"]["action"] in {"BUY", "SELL", "HOLD"}
    assert (env / "broker.json").exists()
    logs = json.loads((env / "logs.json").read_text())
    assert logs and {"timestamp", "level", "message"} <= set(logs[0])
    assert (env / "equity.csv").read_text().count("\n") == 2  # intestazione + una riga


def test_state_carries_over_between_runs(env):
    for _ in range(3):
        assert bot_once.main(["--state-dir", str(env)]) == 0
    status = json.loads((env / "status.json").read_text())
    assert status["cycles"] == 3
    first = status["started_at"]
    bot_once.main(["--state-dir", str(env)])
    assert json.loads((env / "status.json").read_text())["started_at"] == first
    assert (env / "equity.csv").read_text().count("\n") == 5
    broker = PaperBroker.from_state(json.loads((env / "broker.json").read_text()))
    assert reconcile_broker(broker).ok


def test_same_candle_is_not_evaluated_again_in_the_next_run(env, monkeypatch):
    # Punto 12 senza VM: la chiave della valutazione passa da status.json (last_signal.signal_key).
    import pandas as pd

    import core.engine as engine_mod

    now = {"t": pd.Timestamp("2026-11-30 10:17:00")}
    monkeypatch.setattr(df_mod, "utc_now", lambda: now["t"])
    calls = {"n": 0}
    original = engine_mod.MovingAverageCrossover.generate_signals

    def counted(self, data):
        calls["n"] += 1
        return original(self, data)

    monkeypatch.setattr(engine_mod.MovingAverageCrossover, "generate_signals", counted)
    assert bot_once.main(["--state-dir", str(env)]) == 0
    first = json.loads((env / "status.json").read_text())["last_signal"]
    assert calls["n"] == 1 and first["signal_reused"] is False
    assert first["timestamp"] == "2026-11-30T09:00:00"           # la candela delle 10 è in formazione
    now["t"] += pd.Timedelta(minutes=30)                          # stessa candela
    assert bot_once.main(["--state-dir", str(env)]) == 0
    second = json.loads((env / "status.json").read_text())["last_signal"]
    assert calls["n"] == 1 and second["signal_reused"] is True
    assert second["signal_key"] == first["signal_key"] and second["signal"] == first["signal"]
    now["t"] += pd.Timedelta(hours=1)                             # candela nuova
    assert bot_once.main(["--state-dir", str(env)]) == 0
    third = json.loads((env / "status.json").read_text())["last_signal"]
    assert calls["n"] == 2 and third["timestamp"] == "2026-11-30T10:00:00"


def test_logs_are_bounded(env, monkeypatch):
    monkeypatch.setattr(bot_once, "MAX_LOGS", 5)
    for _ in range(4):
        bot_once.main(["--state-dir", str(env)])
    assert len(json.loads((env / "logs.json").read_text())) == 5


def test_disabled_bot_skips_the_cycle(env, monkeypatch):
    bot_once.main(["--state-dir", str(env)])
    monkeypatch.setenv("BOT_ENABLED", "false")
    assert bot_once.main(["--state-dir", str(env)]) == 0
    status = json.loads((env / "status.json").read_text())
    assert status["running"] is False and status["cycles"] == 1


def test_mock_fallback_blocks_orders_and_is_recorded(env, monkeypatch):
    monkeypatch.setenv("DATA_SOURCE", "yahoo")
    monkeypatch.setattr(df_mod, "fetch_yahoo", lambda *a, **k: (_ for _ in ()).throw(df_mod.DataFetchError("no")))
    assert bot_once.main(["--state-dir", str(env)]) == 0
    status = json.loads((env / "status.json").read_text())
    assert status["data"]["fallback"] is True and status["last_signal"]["order"] is None
    assert "mock" in status["data"]["orders_blocked"]


def test_cycle_error_exits_1_but_saves_state(env, monkeypatch):
    bot_once.main(["--state-dir", str(env)])
    from core.engine import TradingEngine

    monkeypatch.setattr(TradingEngine, "run_cycle", lambda self: (_ for _ in ()).throw(RuntimeError("guasto")))
    assert bot_once.main(["--state-dir", str(env)]) == 1
    status = json.loads((env / "status.json").read_text())
    assert "guasto" in status["last_error"] and status["cycles"] == 1


def _open_position(env, qty=0.1, price=60_000.0):
    env.mkdir(parents=True, exist_ok=True)
    b = PaperBroker(initial_cash=10_000, fee_bps=5)
    b.submit_order("BTC-USD", "BUY", qty, price)
    b.mark_price("BTC-USD", price)
    (env / "broker.json").write_text(json.dumps(b.to_state()))
    return b.get_account()


def test_fallback_does_not_mark_the_account_at_mock_prices(env, monkeypatch):
    # Con Yahoo giù il prezzo è quello della serie mock (~100): il conto non deve cambiare valore.
    before = _open_position(env)
    monkeypatch.setenv("DATA_SOURCE", "yahoo")
    monkeypatch.setattr(df_mod, "fetch_yahoo", lambda *a, **k: (_ for _ in ()).throw(df_mod.DataFetchError("no")))
    assert bot_once.main(["--state-dir", str(env)]) == 0
    broker = json.loads((env / "broker.json").read_text())
    assert broker["last_prices"] == {"BTC-USD": 60_000.0}
    status = json.loads((env / "status.json").read_text())
    assert status["account"]["equity"] == before["equity"]
    assert not (env / "equity.csv").exists()          # nessuna riga con un prezzo finto


@pytest.mark.parametrize("damage", ["tamper", "status", "broker"])
def test_corrupted_state_is_reported_and_not_reset(env, damage):
    assert bot_once.main(["--state-dir", str(env)]) == 0
    broker_before = (env / "broker.json").read_text()
    if damage == "tamper":
        st = json.loads(broker_before); st["cash"] += 100
        (env / "broker.json").write_text(json.dumps(st))
        broker_before = (env / "broker.json").read_text()
    elif damage == "status":
        (env / "status.json").write_text("{non è json")
    else:
        (env / "broker.json").write_text("{rotto")
        broker_before = "{rotto"
    assert bot_once.main(["--state-dir", str(env)]) == 1
    assert (env / "broker.json").read_text() == broker_before    # il conto non riparte da zero
    status = json.loads((env / "status.json").read_text())
    assert "Stato salvato non valido" in status["last_error"] and status["running"] is False
    logs = json.loads((env / "logs.json").read_text())
    assert any("Stato salvato non valido" in l["message"] for l in logs)


@pytest.mark.parametrize("damage", [
    lambda st: [1, 2],                                   # JSON valido ma non un oggetto
    lambda st: "stato",
    lambda st: {**st, "cycles": "abc"},
    lambda st: {**st, "cycles": None},
    lambda st: {**st, "cycles": True},
    lambda st: {**st, "cycles": "12"},
    lambda st: {**st, "cycles": 3.7},
    lambda st: {**st, "cycles": -5},
    lambda st: {**st, "last_rejection": 5},
    lambda st: {**st, "last_rejection": "BUY"},
])
def test_status_with_wrong_shape_is_reported_and_not_fatal(env, damage):
    # status.json leggibile ma di forma sbagliata: l'errore va scritto nello stato (uscita 1),
    # non deve morire il programma lasciando sulla pagina l'ultimo stato buono.
    assert bot_once.main(["--state-dir", str(env)]) == 0
    broker_before = (env / "broker.json").read_text()
    good = json.loads((env / "status.json").read_text())
    (env / "status.json").write_text(json.dumps(damage(good)))
    assert bot_once.main(["--state-dir", str(env)]) == 1
    assert (env / "broker.json").read_text() == broker_before
    status = json.loads((env / "status.json").read_text())
    assert "Stato salvato non valido" in status["last_error"] and status["running"] is False
    assert "status.json" in status["last_error"]
    logs = json.loads((env / "logs.json").read_text())
    assert any("Stato salvato non valido" in l["message"] for l in logs)


@pytest.mark.parametrize("content", ["{rotto", '{"a": 1}', '"testo"'])
def test_corrupted_logs_do_not_stop_the_cycle(env, content):
    # logs.json illeggibile con stato e configurazione buoni: il ciclo gira, il registro dei
    # log riparte da vuoto con un avviso e la run non fallisce dopo aver già operato.
    assert bot_once.main(["--state-dir", str(env)]) == 0
    (env / "logs.json").write_text(content)
    assert bot_once.main(["--state-dir", str(env)]) == 0
    status = json.loads((env / "status.json").read_text())
    assert status["cycles"] == 2 and status["last_error"] is None
    logs = json.loads((env / "logs.json").read_text())
    assert isinstance(logs, list) and logs
    assert any("logs.json" in l["message"] and l["level"] == "WARNING" for l in logs)
    assert (env / "equity.csv").read_text().count("\n") == 3


@pytest.mark.parametrize("content", ["{}", "[]", "null", "0", "false", '""'])
def test_empty_but_valid_broker_json_is_not_a_fresh_start(env, content):
    # Un broker.json che esiste è sempre uno stato da caricare: «vuoto» non vuol dire «nuovo conto».
    assert bot_once.main(["--state-dir", str(env)]) == 0
    (env / "broker.json").write_text(content)
    assert bot_once.main(["--state-dir", str(env)]) == 1
    assert (env / "broker.json").read_text() == content
    status = json.loads((env / "status.json").read_text())
    assert "Stato salvato non valido" in status["last_error"] and status["cycles"] == 1


def _last_close(monkeypatch, close):
    orig = df_mod.MarketDataFetcher.get_ohlcv_with_info

    def fake(self, symbol, period, interval):
        df, info = orig(self, symbol, period, interval)
        df = df.copy()
        df.iloc[-1, df.columns.get_loc("close")] = close
        return df, info

    monkeypatch.setattr(df_mod.MarketDataFetcher, "get_ohlcv_with_info", fake)


@pytest.mark.parametrize("close", [0.0, -5.0, float("nan")])
def test_invalid_price_fails_the_run_and_keeps_the_state_loadable(env, monkeypatch, close):
    _open_position(env)
    import core.engine as engine_mod

    monkeypatch.setattr(engine_mod.MovingAverageCrossover, "latest_signal",
                        lambda self, data: {"timestamp": "t", "close": 1.0, "signal": 0, "action": "SELL"})
    with monkeypatch.context() as m:
        _last_close(m, close)
        assert bot_once.main(["--state-dir", str(env)]) == 1
    status = json.loads((env / "status.json").read_text())
    assert "Prezzo dell'ultima barra non valido" in status["last_error"]
    broker = PaperBroker.from_state(json.loads((env / "broker.json").read_text()))
    assert broker.last_prices == {"BTC-USD": 60_000.0} and broker.rejected_count == 0
    assert bot_once.main(["--state-dir", str(env)]) == 0          # il ciclo dopo riparte
    assert json.loads((env / "status.json").read_text())["last_error"] is None


def test_unloadable_broker_state_is_not_written(env, monkeypatch):
    # Ultima difesa: se lo stato appena prodotto non si ricarica, broker.json resta quello di prima.
    assert bot_once.main(["--state-dir", str(env)]) == 0
    before = (env / "broker.json").read_text()
    from core.engine import TradingEngine

    def corrupt(self):
        self.broker.place_order("BTC-USD", "BUY", 0.001, 50_000.0)   # ordine vero, poi stato rotto
        self.broker.last_prices["BTC-USD"] = 0.0
        return {}

    monkeypatch.setattr(TradingEngine, "run_cycle", corrupt)
    assert bot_once.main(["--state-dir", str(env)]) == 1
    assert (env / "broker.json").read_text() == before
    status = json.loads((env / "status.json").read_text())
    assert "Stato del broker non salvato" in status["last_error"]
    # Il conto mostrato è quello rimasto su disco, non quello in memoria mai salvato.
    assert status["account"] == PaperBroker.from_state(json.loads(before)).get_account()
    assert status["broker_saved"] is False
    assert "last_prices" in status["last_error"]
    logs = json.loads((env / "logs.json").read_text())
    assert any("Stato del broker non salvato" in l["message"] and l["level"] == "ERROR" for l in logs)


def test_status_says_broker_saved_on_a_normal_run(env):
    assert bot_once.main(["--state-dir", str(env)]) == 0
    status = json.loads((env / "status.json").read_text())
    assert status["broker_saved"] is True
    saved = PaperBroker.from_state(json.loads((env / "broker.json").read_text())).get_account()
    assert status["account"] == saved


@pytest.mark.parametrize("signal,side,outcome", [
    (0, "SELL", "eseguito"),        # vendita della posizione aperta: filled in memoria
    (1, "BUY", "rifiutato"),        # acquisto oltre la cassa: rejected in memoria
])
def test_unsaved_order_is_not_reported_as_done(env, monkeypatch, signal, side, outcome):
    # Stato nuovo non ricaricabile: la pagina mostra il conto su disco, e l'ordine del ciclo
    # (solo in memoria) non compare come fatto.
    _open_position(env, qty=0.01)
    if signal == 1:                 # niente posizione aperta, così il BUY si tenta
        b = PaperBroker.from_state(json.loads((env / "broker.json").read_text()))
        b.place_order("BTC-USD", "SELL", 0.01, 60_000.0)
        (env / "broker.json").write_text(json.dumps(b.to_state()))
    before = (env / "broker.json").read_text()
    saved_account = PaperBroker.from_state(json.loads(before)).get_account()
    import core.engine as engine_mod
    from core.engine import TradingEngine

    monkeypatch.setenv("TRADE_QUANTITY", "0.01" if signal == 0 else "1000000")
    monkeypatch.setattr(engine_mod.MovingAverageCrossover, "latest_signal",
                        lambda self, data: {"timestamp": "t", "close": 1.0, "signal": signal, "action": side})
    original = TradingEngine.run_cycle

    def run_then_corrupt(self):
        sig = original(self)
        self.broker.last_prices["BTC-USD"] = 0.0
        return sig

    monkeypatch.setattr(TradingEngine, "run_cycle", run_then_corrupt)
    assert bot_once.main(["--state-dir", str(env)]) == 1
    assert (env / "broker.json").read_text() == before
    status = json.loads((env / "status.json").read_text())
    assert status["broker_saved"] is False
    assert status["account"]["positions"] == saved_account["positions"]
    assert status["account"]["cash"] == saved_account["cash"]
    assert status["account"]["order_counts"] == saved_account["order_counts"]
    sig = status["last_signal"]
    assert sig["action"] == "HOLD" and "non salvato" in sig["skipped"] and side in sig["skipped"]
    assert f"{outcome} in memoria" in sig["skipped"]
    assert sig["order"] is None and sig["order_saved"] is False      # nessun «filled» in pagina
    assert side in status["last_error"] and "non salvato" in status["last_error"]
    assert status["params"]["fee_bps"] == 5.0
    assert not (env / "equity.csv").exists()


@pytest.mark.parametrize("unsaved", [True, False])
def test_last_rejection_follows_the_saved_broker(env, monkeypatch, unsaved):
    # La memoria del BUY rifiutato va con il conto: se broker.json non si riscrive, in status.json
    # resta quella di prima (il rifiuto di questo ciclo esiste solo in memoria).
    _open_position(env, qty=0.01)
    b = PaperBroker.from_state(json.loads((env / "broker.json").read_text()))
    b.place_order("BTC-USD", "SELL", 0.01, 60_000.0)          # niente posizione: il BUY si tenta
    (env / "broker.json").write_text(json.dumps(b.to_state()))
    previous = ["BUY", 777.0, 1.0]                            # chiave diversa: il BUY parte davvero
    (env / "status.json").write_text(json.dumps({"cycles": 4, "last_rejection": previous}))
    import core.engine as engine_mod
    from core.engine import TradingEngine

    monkeypatch.setenv("TRADE_QUANTITY", "1000000")
    monkeypatch.setattr(engine_mod.MovingAverageCrossover, "latest_signal",
                        lambda self, data: {"timestamp": "t", "close": 1.0, "signal": 1, "action": "BUY"})
    original = TradingEngine.run_cycle

    def run_then_corrupt(self):
        sig = original(self)
        if unsaved:
            self.broker.last_prices["BTC-USD"] = 0.0
        return sig

    monkeypatch.setattr(TradingEngine, "run_cycle", run_then_corrupt)
    assert bot_once.main(["--state-dir", str(env)]) == (1 if unsaved else 0)
    status = json.loads((env / "status.json").read_text())
    assert status["broker_saved"] is (not unsaved)
    if unsaved:
        assert status["last_rejection"] == previous
    else:
        side, qty, cash, price, fee, slippage = status["last_rejection"]    # dalla memoria del ciclo
        assert (side, qty) == ("BUY", 1_000_000.0) and cash == pytest.approx(b.get_account()["cash"])
        assert price > 0 and (fee, slippage) == (5.0, 0.0)
        assert PaperBroker.from_state(json.loads((env / "broker.json").read_text())).rejected_count == 1


def test_status_failure_still_writes_status_and_logs(env, monkeypatch):
    assert bot_once.main(["--state-dir", str(env)]) == 0
    from core.engine import TradingEngine

    def broken(self):
        raise RuntimeError("stato guasto")

    monkeypatch.setattr(TradingEngine, "status", broken)
    assert bot_once.main(["--state-dir", str(env)]) == 1
    status = json.loads((env / "status.json").read_text())
    assert "stato guasto" in status["last_error"] and status["mode"] == "github-actions"
    assert status["cycles"] == 2 and status["broker_saved"] is True
    saved = PaperBroker.from_state(json.loads((env / "broker.json").read_text()))
    assert status["account"] == saved.get_account()
    logs = json.loads((env / "logs.json").read_text())
    assert any("stato guasto" in l["message"] and l["level"] == "ERROR" for l in logs)
    assert (env / "equity.csv").read_text().count("\n") == 2      # nessuna riga per la run fallita


# ------------------------------------- Punto 64: ordini sospesi a lungo -> run rossa
def _yahoo_down(monkeypatch):
    monkeypatch.setenv("DATA_SOURCE", "yahoo")
    monkeypatch.setattr(df_mod, "fetch_yahoo", lambda *a, **k: (_ for _ in ()).throw(df_mod.DataFetchError("no")))


def _blocked_cycles(env):
    return json.loads((env / "status.json").read_text())["blocked_cycles"]


def test_six_blocked_cycles_in_a_row_exit_with_the_dedicated_code(env, monkeypatch, capsys):
    _yahoo_down(monkeypatch)
    for n in range(1, bot_once.BLOCKED_CYCLES_LIMIT):
        assert bot_once.main(["--state-dir", str(env)]) == 0
        assert _blocked_cycles(env) == n
    assert "::error::" not in capsys.readouterr().out
    assert bot_once.main(["--state-dir", str(env)]) == bot_once.BLOCKED_EXIT_CODE == 3
    status = json.loads((env / "status.json").read_text())
    assert status["blocked_cycles"] == 6 and status["cycles"] == 6 and status["last_error"] is None
    assert (env / "broker.json").exists()                                 # lo stato si salva comunque
    out = capsys.readouterr().out.splitlines()
    errors = [line for line in out if line.startswith("::error::")]
    assert len(errors) == 1 and "6 cicli" in errors[0] and "mock" in errors[0]
    logs = json.loads((env / "logs.json").read_text())
    assert any("6 cicli" in l["message"] and l["level"] == "ERROR" for l in logs)
    # Poi solo un avviso (niente e-mail ogni ora); il primo ciclo valido azzera il contatore.
    assert bot_once.main(["--state-dir", str(env)]) == 0 and _blocked_cycles(env) == 7
    out = capsys.readouterr().out.splitlines()
    assert not [line for line in out if line.startswith("::error::")]
    assert [line for line in out if line.startswith("::warning::") and "7 cicli" in line]
    monkeypatch.setenv("DATA_SOURCE", "mock")                             # dati della fonte richiesta
    assert bot_once.main(["--state-dir", str(env)]) == 0 and _blocked_cycles(env) == 0


@pytest.mark.parametrize("before, code", [(28, 0), (29, 3), (52, 0), (53, 3)])
def test_red_run_again_every_24_blocked_cycles(env, monkeypatch, before, code):
    assert bot_once.main(["--state-dir", str(env)]) == 0
    status = json.loads((env / "status.json").read_text())
    (env / "status.json").write_text(json.dumps({**status, "blocked_cycles": before}))
    _yahoo_down(monkeypatch)
    assert bot_once.main(["--state-dir", str(env)]) == code and _blocked_cycles(env) == before + 1


def test_blocked_for_six_cycles_with_unsaved_broker_exits_with_1(env, monkeypatch):
    # L'errore ha la precedenza sull'avviso degli ordini sospesi.
    assert bot_once.main(["--state-dir", str(env)]) == 0
    status = json.loads((env / "status.json").read_text())
    (env / "status.json").write_text(json.dumps({**status, "blocked_cycles": 5}))
    _yahoo_down(monkeypatch)
    from core.engine import TradingEngine

    original = TradingEngine.run_cycle

    def run_then_corrupt(self):
        sig = original(self)
        self.broker.last_prices["BTC-USD"] = 0.0
        return sig

    monkeypatch.setattr(TradingEngine, "run_cycle", run_then_corrupt)
    assert bot_once.main(["--state-dir", str(env)]) == 1
    status = json.loads((env / "status.json").read_text())
    assert status["blocked_cycles"] == 6 and status["broker_saved"] is False


@pytest.mark.parametrize("bad", ["3", -1, 2.5, False, None, [6]])
def test_invalid_blocked_counter_restarts_from_zero_with_a_warning(env, monkeypatch, bad):
    # Il contatore è solo un avviso: un valore rovinato non deve fermare il bot.
    assert bot_once.main(["--state-dir", str(env)]) == 0
    status = json.loads((env / "status.json").read_text())
    (env / "status.json").write_text(json.dumps({**status, "blocked_cycles": bad}))
    _yahoo_down(monkeypatch)
    assert bot_once.main(["--state-dir", str(env)]) == 0 and _blocked_cycles(env) == 1
    status = json.loads((env / "status.json").read_text())
    assert status["cycles"] == 2 and status["last_error"] is None
    logs = json.loads((env / "logs.json").read_text())
    assert any("blocked_cycles" in l["message"] and l["level"] == "WARNING" for l in logs)


def test_blocked_counter_is_unchanged_when_the_bot_is_disabled_or_the_cycle_fails(env, monkeypatch):
    _yahoo_down(monkeypatch)
    for _ in range(6):
        bot_once.main(["--state-dir", str(env)])
    monkeypatch.setenv("BOT_ENABLED", "false")
    assert bot_once.main(["--state-dir", str(env)]) == 0 and _blocked_cycles(env) == 6
    monkeypatch.setenv("BOT_ENABLED", "true")
    from core.engine import TradingEngine

    monkeypatch.setattr(TradingEngine, "run_cycle", lambda self: (_ for _ in ()).throw(RuntimeError("guasto")))
    assert bot_once.main(["--state-dir", str(env)]) == 1 and _blocked_cycles(env) == 6


def test_valid_cycle_starts_the_counter_at_zero_and_old_states_count_from_zero(env, monkeypatch):
    assert bot_once.main(["--state-dir", str(env)]) == 0 and _blocked_cycles(env) == 0
    status = json.loads((env / "status.json").read_text())
    del status["blocked_cycles"]                                          # stato di una versione precedente
    (env / "status.json").write_text(json.dumps(status))
    _yahoo_down(monkeypatch)
    assert bot_once.main(["--state-dir", str(env)]) == 0 and _blocked_cycles(env) == 1


def test_annotation_escapes_newlines_and_percent():
    assert bot_once._annotation("a\n::warning::b\r%c") == "a%0A::warning::b%0D%25c"


def test_log_lines_cannot_become_workflow_commands(monkeypatch, capsys):
    # Tutto ciò che il ciclo scrive (log compresi) sta tra ::stop-commands:: e il token che riattiva
    # i comandi: una riga «::error::» dentro un motivo non diventa un comando. Le annotazioni del
    # bot vengono dopo, con a capo e % protetti.
    def fake_run(state_dir, enabled, annotations=None):
        print("Ordini sospesi: x\n::error::iniettato")
        annotations.append(("error", "riga 1\n::warning::riga 2"))
        return 3

    monkeypatch.setattr(bot_once, "run", fake_run)
    assert bot_once.main(["--state-dir", "ignorata"]) == 3
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("::stop-commands::")
    token = out[0].split("::")[2]
    assert len(token) >= 32
    resume = out.index(f"::{token}::")
    assert out.index("::error::iniettato") < resume
    assert out[resume + 1:] == ["::error::riga 1%0A::warning::riga 2"]


def test_unexpected_error_is_logged_while_commands_are_off(monkeypatch, capsys, caplog):
    # Un'eccezione non intercettata stamperebbe il traceback dopo «::<token>::», a comandi riattivati:
    # main la scrive nei log con i comandi spenti ed esce con 1.
    monkeypatch.setattr(bot_once, "run",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("guasto\n::error::iniettato")))
    with caplog.at_level("ERROR"):
        assert bot_once.main(["--state-dir", "ignorata"]) == 1
    out = capsys.readouterr().out.splitlines()
    token = out[0].split("::")[2]
    assert out[-1] == f"::{token}::"
    hits = [r for r in caplog.records if r.levelname == "ERROR" and r.exc_info]
    assert len(hits) == 1 and "guasto" in str(hits[0].exc_info[1])


def test_status_account_has_realized_and_unrealized_pnl(env):
    _open_position(env)                                       # stato scritto senza i campi nuovi
    assert bot_once.main(["--state-dir", str(env)]) == 0
    acct = json.loads((env / "status.json").read_text())["account"]
    assert acct["realized_pnl"] + acct["unrealized_pnl"] == pytest.approx(acct["pnl"], abs=0.01)


def test_quality_block_of_new_buys_is_not_a_blocked_cycle(env, monkeypatch, capsys):
    """DATA_QUALITY_BLOCK sospende solo i nuovi BUY (le uscite passano): il bot opera, blocked_cycles resta 0."""
    import core.engine as engine_mod
    from utils.candle_checks import report_skeleton

    monkeypatch.setenv("DATA_QUALITY_BLOCK", "true")
    broken = {**report_skeleton("1h", "crypto"), "ok": False, "bars": 10, "nonpositive_prices": 0,
              "high_below_low": 1, "errors": ["1 candela con high < low"]}
    monkeypatch.setattr(engine_mod, "validate_ohlcv", lambda *a, **k: dict(broken))
    for _ in range(bot_once.BLOCKED_CYCLES_LIMIT + 1):
        assert bot_once.main(["--state-dir", str(env)]) == 0
        status = json.loads((env / "status.json").read_text())
        assert "candele non valide" in status["last_signal"]["orders_blocked"]
        assert status["blocked_cycles"] == 0
    assert "::error::" not in capsys.readouterr().out


def test_quality_block_with_a_real_block_still_counts(env, monkeypatch):
    import core.engine as engine_mod
    from utils.candle_checks import report_skeleton

    _yahoo_down(monkeypatch)
    monkeypatch.setenv("DATA_QUALITY_BLOCK", "true")
    broken = {**report_skeleton("1h", "crypto"), "ok": False, "bars": 10, "errors": ["1 candela con high < low"]}
    monkeypatch.setattr(engine_mod, "validate_ohlcv", lambda *a, **k: dict(broken))
    for n in (1, 2):
        assert bot_once.main(["--state-dir", str(env)]) == 0
        assert _blocked_cycles(env) == n


# ------------------------------------------------ Buchi recenti e blocco dei nuovi BUY (giro 7, contratto I18)
def _recent_gap_everywhere(monkeypatch):
    """Ogni controllo dei buchi recenti trova un buco nell'ultima ora (il mock non ne ha)."""
    import core.engine as engine_mod

    fake = {"window_minutes": 60, "since": "2026-12-09T09:00:00", "gaps": 1,
            "last": {"from": "2026-12-09T08:00:00", "to": "2026-12-09T10:00:00"}}
    monkeypatch.setattr(engine_mod, "recent_gaps", lambda *a, **k: dict(fake))


def _status(env):
    return json.loads((env / "status.json").read_text())


def test_quality_blocked_since_survives_between_runs(env, monkeypatch, capsys):
    monkeypatch.setenv("DATA_QUALITY_BLOCK", "true")
    _recent_gap_everywhere(monkeypatch)
    assert bot_once.main(["--state-dir", str(env)]) == 0
    first = _status(env)
    since = first["quality_blocked_since"]
    assert since and first["data"]["quality"]["blocked_since"] == since
    assert first["data"]["quality"]["block_reasons"] == ["recent_gaps"]
    assert "buchi nelle candele dell'ultima ora" in first["last_signal"]["orders_blocked"]
    assert first["blocked_cycles"] == 0 and first["quality_alerted_at"] is None
    assert bot_once.main(["--state-dir", str(env)]) == 0
    second = _status(env)
    assert second["quality_blocked_since"] == since and second["data"]["quality"]["blocked_since"] == since
    assert second["blocked_cycles"] == 0
    out = capsys.readouterr().out
    assert "::error::" not in out and "più di 2 ore" not in out
    # niente più buchi: il blocco finisce e blocked_since si azzera
    monkeypatch.undo()
    monkeypatch.setenv("DATA_SOURCE", "mock")
    monkeypatch.setenv("SYMBOL", "BTC-USD")
    monkeypatch.setenv("DATA_INTERVAL", "1h")
    monkeypatch.setenv("DATA_PERIOD", "60d")
    monkeypatch.setenv("DATA_QUALITY_BLOCK", "true")
    assert bot_once.main(["--state-dir", str(env)]) == 0
    third = _status(env)
    assert third["quality_blocked_since"] is None and third["data"]["quality"]["block_reasons"] == []


def test_quality_alert_after_two_hours_is_a_yellow_warning(env, monkeypatch, capsys):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("DATA_QUALITY_BLOCK", "true")
    _recent_gap_everywhere(monkeypatch)
    assert bot_once.main(["--state-dir", str(env)]) == 0
    capsys.readouterr()
    status = _status(env)
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(tzinfo=None).isoformat()
    (env / "status.json").write_text(json.dumps({**status, "quality_blocked_since": old}))
    assert bot_once.main(["--state-dir", str(env)]) == 0           # avviso giallo, non una run rossa
    out = capsys.readouterr().out
    assert "::warning::" in out and "nuovi BUY sospesi da più di 2 ore per la qualità delle candele" in out
    assert "::error::" not in out
    status = _status(env)
    assert status["quality_blocked_since"] == old + "+00:00" and status["blocked_cycles"] == 0
    assert status["quality_alerted_at"].endswith("+00:00")
    logs = json.loads((env / "logs.json").read_text())
    assert any(l["level"] == "ERROR" and "più di 2 ore" in l["message"] for l in logs)
    # la run dopo (un'ora più tardi) non ripete l'avviso: il prossimo fra 2 ore
    assert bot_once.main(["--state-dir", str(env)]) == 0
    assert "più di 2 ore" not in capsys.readouterr().out


@pytest.mark.parametrize("bad", ["boh", 5, ["x"]])
def test_invalid_quality_blocked_since_restarts_with_a_warning(env, monkeypatch, capsys, bad):
    monkeypatch.setenv("DATA_QUALITY_BLOCK", "true")
    _recent_gap_everywhere(monkeypatch)
    assert bot_once.main(["--state-dir", str(env)]) == 0
    status = _status(env)
    (env / "status.json").write_text(json.dumps({**status, "quality_blocked_since": bad}))
    assert bot_once.main(["--state-dir", str(env)]) == 0
    status = _status(env)
    assert isinstance(status["quality_blocked_since"], str) and status["quality_blocked_since"] != bad
    assert "quality_blocked_since" in capsys.readouterr().out


def test_quality_block_keys_only_with_the_block_on(env):
    assert bot_once.main(["--state-dir", str(env)]) == 0
    status = _status(env)
    assert "quality_blocked_since" not in status and "quality_alerted_at" not in status


@pytest.mark.parametrize("bad_data", ["x", 5, {"quality": "x"}, {"quality": {"block_reasons": "x"}},
                                      {"quality": {"block_reasons": ["boh"]}}])
def test_malformed_saved_quality_restarts_from_zero_with_a_warning(env, monkeypatch, capsys, bad_data):
    """data / data.quality / block_reasons illeggibili in status.json: si riparte da zero con un ::warning::."""
    monkeypatch.setenv("DATA_QUALITY_BLOCK", "true")
    assert bot_once.main(["--state-dir", str(env)]) == 0
    status = _status(env)
    (env / "status.json").write_text(json.dumps({**status, "data": bad_data}))
    capsys.readouterr()
    assert bot_once.main(["--state-dir", str(env)]) == 0
    out = capsys.readouterr().out
    assert "::warning::" in out and "riparte da zero" in out
    rewritten = _status(env)
    assert rewritten["cycles"] == status["cycles"] + 1 and isinstance(rewritten["data"], dict)
    assert rewritten["written_at"] != status["written_at"]
    assert bot_once.main(["--state-dir", str(env)]) == 0
    assert _status(env)["cycles"] == status["cycles"] + 2


# ------------------------------------------------- Strategia nei log (giro 10, contratto I21)
@pytest.mark.parametrize("strategy, params, expected", [
    ("", "", "Strategia del bot: 'moving_average_crossover', parametri short_window=20, long_window=50"),
    ("rsi_macd_fuzzy", '{"rsi_window": 7}',
     "Strategia del bot: 'rsi_macd_fuzzy', parametri rsi_window=7, macd_fast=12, macd_slow=26, macd_signal=9, sto_k=14, "
     "sto_smooth=3, norm_window=50, rsi_low=30.0, rsi_med=50.0, rsi_high=70.0, sto_low=20.0, sto_med=50.0, sto_high=80.0, "
     "sigma=1.0, threshold=0.1"),
])
def test_logs_say_which_strategy_runs_like_the_loop(env, monkeypatch, strategy, params, expected):
    """Anche senza VM i log dicono quale strategia gira: la stessa riga INFO di `_loop`, subito dopo il motore."""
    monkeypatch.setenv("STRATEGY", strategy)
    monkeypatch.setenv("STRATEGY_PARAMS", params)
    monkeypatch.setenv("SHORT_WINDOW", "20")
    monkeypatch.setenv("LONG_WINDOW", "50")
    assert bot_once.main(["--state-dir", str(env)]) == 0
    logs = json.loads((env / "logs.json").read_text())
    lines = [l for l in logs if l["message"].startswith("Strategia del bot: ")]
    assert [(l["level"], l["message"]) for l in lines] == [("INFO", expected)]
    # Stessa riga del ciclo continuo (`_loop`), dalla stessa strategia.
    from config import Settings
    from core.engine import TradingEngine, strategy_log_line
    assert strategy_log_line(TradingEngine(Settings())) == expected
