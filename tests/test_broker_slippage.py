"""Slippage nel PaperBroker: prezzo eseguito spostato a sfavore (punto 10 del Piano, parte broker)."""

import json
import math
import random
from dataclasses import replace

import pandas as pd
import pytest

from config import Settings
from core.engine import TradingEngine
from execution.broker import STATUS_REJECTED, OrderRejected, PaperBroker, create_broker
from execution.reconcile import reconcile_broker
from strategy.quant_model import position_returns
from tools import bot_once
from utils.data_fetcher import MarketDataFetcher


def _always_long(eng: TradingEngine, monkeypatch) -> None:
    monkeypatch.setattr(eng.strategy, "latest_signal",
                        lambda data: {"timestamp": "t", "close": 1.0, "signal": 1, "action": "BUY"})


# ------------------------------------------------------------- Prezzo eseguito
def test_paper_broker_slippage_fill_prices():
    b = PaperBroker(initial_cash=10_000, fee_bps=0, slippage_bps=10)
    buy = b.submit_order("X", "BUY", 10, 100.0)
    # Acquisto più caro del mercato, vendita più bassa: il prezzo di mercato resta in reference_price.
    assert buy.price == pytest.approx(100.1) and buy.reference_price == 100.0
    assert buy.price > buy.reference_price
    assert b.cash == pytest.approx(10_000 - 10 * 100.1)
    sell = b.submit_order("X", "SELL", 10, 110.0)
    assert sell.price == pytest.approx(110 * 0.999) and sell.reference_price == 110.0
    assert sell.price < sell.reference_price
    assert b.cash == pytest.approx(10_000 - 1001 + 10 * 110 * 0.999)
    # Il portafoglio si valorizza al prezzo di mercato, non a quello eseguito.
    assert b.last_prices["X"] == 110.0
    assert buy.to_dict()["reference_price"] == 100.0


def test_zero_slippage_keeps_the_exact_price():
    b = PaperBroker(initial_cash=1_000, fee_bps=5)
    assert b.slippage_bps == 0.0
    o = b.submit_order("X", "BUY", 1, 123.45)
    assert o.price == 123.45 and o.reference_price == 123.45
    assert b.cash == 1_000 - (123.45 + 123.45 * 5 / 10_000)   # stesso conto di prima dello slippage


def test_commission_is_paid_on_the_filled_price():
    b = PaperBroker(initial_cash=10_000, fee_bps=10, slippage_bps=50)
    b.submit_order("X", "BUY", 2, 1_000.0)
    notional = 2 * 1_000 * 1.005
    assert b.cash == pytest.approx(10_000 - notional * 1.001)


@pytest.mark.parametrize("bad", [-1, 10_000, float("nan"), float("inf")])
def test_invalid_slippage_is_rejected(bad):
    with pytest.raises(ValueError, match="slippage_bps"):
        PaperBroker(slippage_bps=bad)


def test_rejected_order_keeps_both_prices():
    b = PaperBroker(initial_cash=100, fee_bps=0, slippage_bps=100)
    with pytest.raises(OrderRejected) as exc:
        b.submit_order("X", "BUY", 1, 100.0)       # 100 di mercato, 101 eseguito: non basta
    o = exc.value.order
    assert o.status == STATUS_REJECTED and o.price == pytest.approx(101.0) and o.reference_price == 100.0
    assert b.cash == 100 and b.get_position("X") == 0


# -------------------------------------------------------------- Riconciliazione
def test_reconcile_ok_with_slippage():
    b = PaperBroker(initial_cash=10_000, fee_bps=7.5, slippage_bps=5)
    b.submit_order("BTC-USD", "BUY", 0.05, 60_000)
    b.submit_order("BTC-USD", "BUY", 0.02, 62_500.5)
    b.submit_order("SPY", "BUY", 3, 450.25)
    b.submit_order("BTC-USD", "SELL", 0.03, 64_000)
    b.submit_order("SPY", "SELL", 3, 440.10)
    b.submit_order("BTC-USD", "SELL", 1.0, 61_000)          # chiede più del posseduto: vende 0.04
    b.mark_price("BTC-USD", 61_500)
    report = reconcile_broker(b)
    assert report.ok, report.issues
    assert report.positions == {}
    # Lo slippage è già nei prezzi degli ordini: costa più del solo 7,5 bps di commissione.
    no_slip = PaperBroker(initial_cash=10_000, fee_bps=7.5)
    for o in b.orders:
        no_slip.submit_order(o.symbol, o.side, o.quantity, o.reference_price)
    assert b.cash < no_slip.cash


# ------------------------------------------------------------- Stato su disco
def test_state_without_slippage_loads_as_zero():
    old = PaperBroker(initial_cash=10_000, fee_bps=5)
    old.submit_order("BTC-USD", "BUY", 0.05, 60_000)
    state = json.loads(json.dumps(old.to_state()))
    # Stato scritto prima di questa modifica: né slippage_bps né reference_price negli ordini.
    del state["slippage_bps"]
    for o in state["orders"]:
        del o["reference_price"]
    b = PaperBroker.from_state(state)
    assert b.slippage_bps == 0.0
    assert b.orders[0].reference_price is None and b.orders[0].price == 60_000
    assert b.get_account()["cash"] == old.get_account()["cash"]
    assert reconcile_broker(b).ok
    b.submit_order("BTC-USD", "SELL", 0.05, 61_000)          # il registro continua
    assert b.orders[-1].price == 61_000 and reconcile_broker(b).ok


def test_state_round_trip_keeps_slippage():
    b = PaperBroker(initial_cash=10_000, fee_bps=5, slippage_bps=12.5)
    b.submit_order("X", "BUY", 3, 100.0)
    state = json.loads(json.dumps(b.to_state()))
    assert state["slippage_bps"] == 12.5 and state["version"] == 1
    c = PaperBroker.from_state(state)
    assert c.slippage_bps == 12.5
    assert c.orders[0].reference_price == 100.0 and c.orders[0].price == pytest.approx(100.125)
    assert c.get_account() == b.get_account()


@pytest.mark.parametrize("change", [
    lambda st: st.update(slippage_bps=-5),
    lambda st: st.update(slippage_bps="abc"),
    lambda st: st["orders"][0].update(reference_price=-1),
])
def test_from_state_rejects_invalid_slippage_fields(change):
    b = PaperBroker(initial_cash=1_000, fee_bps=0, slippage_bps=5)
    b.submit_order("X", "BUY", 1, 100)
    state = json.loads(json.dumps(b.to_state()))
    change(state)
    with pytest.raises(ValueError):
        PaperBroker.from_state(state)


# -------------------------------------------------------- Cassa mai negativa
def test_cash_and_positions_never_negative_with_slippage():
    rng = random.Random(7)
    b = PaperBroker(initial_cash=5_000, fee_bps=10, slippage_bps=25)
    for _ in range(400):
        price = rng.uniform(50, 150)
        side = rng.choice(["BUY", "SELL"])
        qty = rng.uniform(0.1, 80)
        try:
            b.submit_order("X", side, qty, price)
        except ValueError:                                   # rifiutato o niente da vendere
            pass
        assert b.cash >= 0 and b.get_position("X") >= 0
    assert b.rejected_count > 0 and len(b.orders) > 0
    assert reconcile_broker(b).ok


def test_engine_buy_at_100pct_not_rejected_with_slippage(monkeypatch):
    cfg = replace(Settings(), data_source="mock", slippage_bps=50.0, fee_bps=10.0,
                  position_size_pct=100.0, trade_quantity=0.0)
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=create_broker(cfg))
    _always_long(eng, monkeypatch)
    sig = eng.run_cycle()
    assert sig["action"] == "BUY", sig["order"]
    assert sig["order"]["price"] == pytest.approx(sig["order"]["reference_price"] * 1.005)
    acct = eng.broker.get_account()
    assert acct["order_counts"] == {"filled": 1, "rejected": 0}
    # Tutta la cassa investita, senza andare sotto zero.
    assert 0 <= eng.broker.cash < 0.01 * cfg.initial_capital


def test_buy_quantity_fits_the_cash_for_any_balance():
    # La cassa del conto è arrotondata a 2 decimali: la quantità va calcolata su quella esatta,
    # altrimenti un BUY al 100% chiede qualche millesimo in più e viene rifiutato.
    rng = random.Random(3)
    cfg = replace(Settings(), data_source="mock", slippage_bps=5.0, fee_bps=5.0,
                  position_size_pct=100.0, trade_quantity=0.0)
    for price in (0.37, 100.0, 97_531.2):
        for _ in range(300):
            b = PaperBroker(initial_cash=10_000, fee_bps=5, slippage_bps=5)
            b.cash = rng.uniform(50, 10_000)
            eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=b)
            qty = eng._buy_quantity(price)
            assert qty > 0
            b.submit_order("X", "BUY", qty, price)            # OrderRejected farebbe fallire il test
            assert b.cash >= 0


# --------------------------------------------- Stesso prezzo del backtest
@pytest.mark.parametrize("slippage", [0.0, 5.0, 37.5])
def test_paper_fill_matches_backtest_price(slippage):
    idx = pd.date_range("2026-01-05", periods=6, freq="B")
    open_ = pd.Series([100.0, 101.5, 99.25, 103.0, 104.75, 102.0], index=idx)
    close = pd.Series([101.0, 100.0, 102.5, 104.0, 103.0, 101.0], index=idx)
    held = pd.Series([0.0, 1.0, 1.0, 0.0, 1.0, 0.0], index=idx)   # BUY su 1 e 4, SELL su 3 e 5
    _, turnover, price = position_returns(close, open_, held, fee_bps=5, execution="next_open",
                                          slippage_bps=slippage)
    b = PaperBroker(initial_cash=1_000_000, fee_bps=5, slippage_bps=slippage)
    sides = {1: "BUY", 3: "SELL", 4: "BUY", 5: "SELL"}
    assert [i for i in range(6) if turnover.iloc[i]] == list(sides)
    for i, side in sides.items():
        order = b.submit_order("X", side, 10, float(open_.iloc[i]))   # stesso prezzo di riferimento
        assert order.price == pytest.approx(price.iloc[i], rel=1e-12)
        assert order.reference_price == open_.iloc[i]


# ------------------------------------------------- Configurazione e motore
def test_settings_slippage_bps_from_env(monkeypatch):
    monkeypatch.delenv("SLIPPAGE_BPS", raising=False)
    assert Settings().slippage_bps == 0.0
    monkeypatch.setenv("SLIPPAGE_BPS", "5")
    assert Settings().slippage_bps == 5.0
    for bad in ("-1", "10000", "nan", "inf", "abc"):
        monkeypatch.setenv("SLIPPAGE_BPS", bad)
        with pytest.raises(ValueError, match="SLIPPAGE_BPS"):
            Settings()
    with pytest.raises(ValueError, match="SLIPPAGE_BPS"):
        replace(Settings(slippage_bps=0.0), slippage_bps=-3.0)


def test_create_broker_and_engine_use_the_configured_slippage():
    cfg = replace(Settings(), data_source="mock", slippage_bps=7.0, broker="paper")
    broker = create_broker(cfg)
    assert isinstance(broker, PaperBroker) and broker.slippage_bps == 7.0
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"))
    assert eng.broker.slippage_bps == 7.0
    assert eng.strategy.params.slippage_bps == 7.0
    assert eng.status()["params"]["slippage_bps"] == 7.0
    assert TradingEngine(replace(cfg, slippage_bps=0.0),
                         fetcher=MarketDataFetcher(source="mock")).status()["params"]["slippage_bps"] == 0.0


# ------------------------------------------------------------- bot_once
@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_SOURCE", "mock")
    monkeypatch.setenv("SYMBOL", "BTC-USD")
    monkeypatch.setenv("DATA_INTERVAL", "1h")
    monkeypatch.setenv("DATA_PERIOD", "60d")
    monkeypatch.setenv("INITIAL_CAPITAL", "10000")
    monkeypatch.delenv("SLIPPAGE_BPS", raising=False)
    return tmp_path / "state"


def test_bot_once_new_state_has_the_configured_slippage(env, monkeypatch):
    monkeypatch.setenv("SLIPPAGE_BPS", "5")
    assert bot_once.main(["--state-dir", str(env)]) == 0
    assert json.loads((env / "broker.json").read_text())["slippage_bps"] == 5.0
    assert json.loads((env / "status.json").read_text())["params"]["slippage_bps"] == 5.0


def test_bot_once_loads_a_state_written_before_slippage(env, monkeypatch):
    env.mkdir()
    old = PaperBroker(initial_cash=10_000, fee_bps=5)
    old.submit_order("BTC-USD", "BUY", 0.01, 60_000)
    state = json.loads(json.dumps(old.to_state()))
    del state["slippage_bps"]
    for o in state["orders"]:
        del o["reference_price"]
    (env / "broker.json").write_text(json.dumps(state))
    assert bot_once.main(["--state-dir", str(env)]) == 0            # senza SLIPPAGE_BPS: resta 0
    saved = json.loads((env / "broker.json").read_text())
    assert saved["slippage_bps"] == 0.0 and saved["orders"][0]["price"] == 60_000
    # Con SLIPPAGE_BPS impostata vale la configurazione: gli ordini passati non cambiano.
    monkeypatch.setenv("SLIPPAGE_BPS", "8")
    assert bot_once.main(["--state-dir", str(env)]) == 0
    saved = json.loads((env / "broker.json").read_text())
    assert saved["slippage_bps"] == 8.0 and saved["orders"][0]["price"] == 60_000
    assert reconcile_broker(PaperBroker.from_state(saved)).ok


# =============================================== Correzioni dopo QA e revisione
def _in_time(fn, seconds=5.0):
    """Esegue `fn` in un thread: fallisce se non ritorna entro `seconds` (ciclo infinito)."""
    import threading

    box = {}
    t = threading.Thread(target=lambda: box.setdefault("out", fn()), daemon=True)
    t.start()
    t.join(seconds)
    assert not t.is_alive(), "la funzione non ritorna (ciclo infinito)"
    return box["out"]


@pytest.mark.parametrize("price", [5e-8, 5.4e-8, 7e-7, 3.3e-5])
def test_buy_quantity_returns_with_tiny_prices(price):
    # Con prezzi minuscoli la quantità è enorme e un milionesimo è sotto la precisione del float:
    # togliere 1e-6 non cambiava il numero e il ciclo non finiva mai (tenendo il lock del ciclo).
    cfg = replace(Settings(), data_source="mock", slippage_bps=5.0, fee_bps=5.0,
                  position_size_pct=100.0, trade_quantity=0.0)
    for cash in (10_000.0, 9_999.37, 123.456789, 1e9):
        b = PaperBroker(initial_cash=cash, fee_bps=5, slippage_bps=5)
        eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=b)
        qty = _in_time(lambda: eng._buy_quantity(price))
        assert qty > 0
        b.submit_order("X", "BUY", qty, price)                # non rifiutato
        assert 0 <= b.cash <= cash * 1e-6 + 1e-6 * price * 2


def test_fit_quantity_steps_down_until_the_order_fits():
    from core.engine import fit_quantity

    # Già dentro il budget: non si tocca.
    assert fit_quantity(10.0, 100.0, 0.0, 1_000.0) == 10.0
    # Un milionesimo di troppo: scende sulla griglia a 6 decimali.
    assert fit_quantity(10.000001, 100.0, 0.0, 1_000.0) == 10.0
    assert fit_quantity(10.000003, 100.0, 0.0, 1_000.0) == 10.0
    # Quantità enorme: il passo è la precisione del float, non 1e-6.
    big = 1.8e11
    over = big * 5.4e-8
    got = _in_time(lambda: fit_quantity(big, 5.4e-8, 0.0, math.nextafter(over, 0)))
    assert 0 < got < big and got * 5.4e-8 <= math.nextafter(over, 0)
    # Un ordine che non può entrare (budget negativo): si rinuncia, con un avviso.
    assert _in_time(lambda: fit_quantity(5.0, 100.0, 5.0, -1.0)) == 0.0
    assert fit_quantity(0.0, 100.0, 5.0, 1_000.0) == 0.0


def test_fit_quantity_gives_up_with_a_warning(caplog):
    from core.engine import fit_quantity

    with caplog.at_level("WARNING"):
        assert fit_quantity(1e6, 100.0, 5.0, 1.0) == 0.0     # servirebbero milioni di passi
    assert "non entra" in caplog.text


def test_buy_quantity_uses_the_costs_of_the_broker(monkeypatch):
    # La strategia dice 0 costi, il broker ne applica: conta il broker, altrimenti l'ordine è rifiutato.
    cfg = replace(Settings(), data_source="mock", slippage_bps=0.0, fee_bps=0.0,
                  position_size_pct=100.0, trade_quantity=0.0)
    b = PaperBroker(initial_cash=10_000, fee_bps=100, slippage_bps=100)
    eng = TradingEngine(cfg, fetcher=MarketDataFetcher(source="mock"), broker=b)
    assert eng.strategy.params.fee_bps == 0 and eng.strategy.params.slippage_bps == 0
    qty = eng._buy_quantity(100.0)
    assert qty == pytest.approx(10_000 / (100 * 1.01 * 1.01), abs=2e-6)
    assert qty < 10_000 / 100 - 1                              # con i costi della strategia sarebbe 100
    b.submit_order("X", "BUY", qty, 100.0)
    assert 0 <= b.cash < 0.01


# ------------------------------------------------------ Stato: campi e tipi
def test_from_state_ignores_unknown_order_fields():
    b = PaperBroker(initial_cash=1_000, fee_bps=5, slippage_bps=5)
    b.submit_order("X", "BUY", 1, 100)
    state = json.loads(json.dumps(b.to_state()))
    state["orders"][0]["venue"] = "campo di una versione futura"
    state["rejected_orders"].append({**state["orders"][0], "status": "rejected", "liquidity": "x"})
    c = PaperBroker.from_state(state)
    assert c.orders[0].price == b.orders[0].price and not hasattr(c.orders[0], "venue")
    assert c.get_account()["cash"] == b.get_account()["cash"]


@pytest.mark.parametrize("change", [
    lambda st: st.update(slippage_bps=True),
    lambda st: st.update(fee_bps=True),
    lambda st: st["orders"][0].update(reference_price=True),
    lambda st: st["orders"][0].update(fee_bps=True),
    lambda st: st["orders"][0].update(fee_bps=-1),
    lambda st: st["orders"][0].update(reference_price="100"),
    lambda st: st["orders"][0].pop("symbol"),
])
def test_from_state_rejects_booleans_and_bad_types(change):
    b = PaperBroker(initial_cash=1_000, fee_bps=0, slippage_bps=5)
    b.submit_order("X", "BUY", 1, 100)
    state = json.loads(json.dumps(b.to_state()))
    change(state)
    with pytest.raises(ValueError):
        PaperBroker.from_state(state)


def test_invalid_slippage_types_are_rejected():
    for bad in (True, False, "5", None):
        with pytest.raises(ValueError, match="slippage_bps"):
            PaperBroker(slippage_bps=bad)


# ------------------------------------- Commissione che cambia tra un ciclo e l'altro
def test_set_costs_keeps_past_orders_reconciled():
    b = PaperBroker(initial_cash=10_000, fee_bps=5, slippage_bps=0)
    b.submit_order("X", "BUY", 10, 100)
    assert b.orders[0].fee_bps == 5
    cash_before = b.cash
    assert b.set_costs(fee_bps=20, slippage_bps=10) == {"fee_bps": (5, 20), "slippage_bps": (0, 10)}
    assert b.set_costs(fee_bps=20, slippage_bps=10) == {}
    assert b.cash == cash_before and b.orders[0].fee_bps == 5       # gli ordini passati non cambiano
    sell = b.submit_order("X", "SELL", 10, 110)
    assert sell.fee_bps == 20 and sell.price == pytest.approx(110 * 0.999)
    assert b.cash == pytest.approx(cash_before + 10 * 110 * 0.999 * (1 - 0.002))
    assert reconcile_broker(b).ok
    c = PaperBroker.from_state(json.loads(json.dumps(b.to_state())))
    assert c.fee_bps == 20 and [o.fee_bps for o in c.orders] == [5, 20] and reconcile_broker(c).ok
    with pytest.raises(ValueError):
        b.set_costs(fee_bps=-1)


def test_set_costs_stamps_orders_saved_before_the_per_order_fee():
    old = PaperBroker(initial_cash=10_000, fee_bps=5)
    old.submit_order("X", "BUY", 10, 100)
    state = json.loads(json.dumps(old.to_state()))
    del state["slippage_bps"]
    for o in state["orders"]:
        del o["reference_price"], o["fee_bps"]                 # stato scritto dal codice precedente
    b = PaperBroker.from_state(state)
    assert b.orders[0].fee_bps is None
    b.set_costs(fee_bps=30)
    assert b.orders[0].fee_bps == 5                            # la commissione pagata allora
    b.submit_order("X", "SELL", 10, 100)
    assert reconcile_broker(b).ok
    assert reconcile_broker(PaperBroker.from_state(json.loads(json.dumps(b.to_state())))).ok


def test_bot_once_fee_follows_the_configuration_like_slippage(env, monkeypatch):
    env.mkdir()
    old = PaperBroker(initial_cash=10_000, fee_bps=5)
    old.submit_order("BTC-USD", "BUY", 0.01, 60_000)
    (env / "broker.json").write_text(json.dumps(old.to_state()))
    monkeypatch.setenv("FEE_BPS", "9")
    monkeypatch.setenv("SLIPPAGE_BPS", "4")
    assert bot_once.main(["--state-dir", str(env)]) == 0
    saved = json.loads((env / "broker.json").read_text())
    status = json.loads((env / "status.json").read_text())
    assert (saved["fee_bps"], saved["slippage_bps"]) == (9.0, 4.0)
    assert saved["orders"][0]["fee_bps"] == 5 and saved["orders"][0]["price"] == 60_000
    assert (status["params"]["fee_bps"], status["params"]["slippage_bps"]) == (9.0, 4.0)
    logs = " ".join(entry["message"] for entry in json.loads((env / "logs.json").read_text()))
    assert "FEE_BPS" in logs and "SLIPPAGE_BPS" in logs
    assert bot_once.main(["--state-dir", str(env)]) == 0             # lo stato si ricarica e torna
    assert reconcile_broker(PaperBroker.from_state(json.loads((env / "broker.json").read_text()))).ok


# --------------------------------------------- Configurazione non valida
@pytest.mark.parametrize("name,bad", [("SLIPPAGE_BPS", "abc"), ("SLIPPAGE_BPS", "-1"), ("FEE_BPS", "abc"),
                                      ("FEE_BPS", "nan"), ("FEE_BPS", "10000")])
def test_bot_once_reports_invalid_configuration(env, monkeypatch, name, bad):
    assert bot_once.main(["--state-dir", str(env)]) == 0
    good = json.loads((env / "status.json").read_text())
    broker_before = (env / "broker.json").read_text()
    monkeypatch.setenv(name, bad)
    assert bot_once.main(["--state-dir", str(env)]) == 1
    status = json.loads((env / "status.json").read_text())
    assert name in status["last_error"] and "Configurazione non valida" in status["last_error"]
    assert status["running"] is False and status["written_at"] > good["written_at"]
    assert status["cycles"] == good["cycles"]                   # ciclo non eseguito
    assert (env / "broker.json").read_text() == broker_before   # il conto non si tocca
    logs = json.loads((env / "logs.json").read_text())
    assert any(name in entry["message"] for entry in logs)


def test_bot_once_reports_invalid_configuration_at_import(tmp_path):
    # In esercizio l'errore nasce all'import di config.py (settings = Settings()): il processo
    # deve comunque scrivere status.json e uscire con 1, non morire con un traceback.
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(bot_once.__file__).resolve().parent.parent
    envv = {**os.environ, "DATA_SOURCE": "mock", "SLIPPAGE_BPS": "cinque"}
    state = tmp_path / "state"
    r = subprocess.run([sys.executable, "-m", "tools.bot_once", "--state-dir", str(state)],
                       cwd=root, env=envv, capture_output=True, text=True, timeout=120)
    assert r.returncode == 1, r.stderr[-500:]
    status = json.loads((state / "status.json").read_text())
    assert "SLIPPAGE_BPS" in status["last_error"] and status["written_at"]
    assert "Traceback" not in r.stderr


def test_settings_fee_bps_is_validated_like_slippage(monkeypatch):
    monkeypatch.delenv("FEE_BPS", raising=False)
    assert Settings().fee_bps == 5.0
    monkeypatch.setenv("FEE_BPS", "7.5")
    assert Settings().fee_bps == 7.5
    for bad in ("-1", "10000", "nan", "inf", "abc"):
        monkeypatch.setenv("FEE_BPS", bad)
        with pytest.raises(ValueError, match="FEE_BPS"):
            Settings()
