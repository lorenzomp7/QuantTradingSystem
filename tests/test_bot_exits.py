"""
Uscite della strategia nel bot (voce 37b, contratto I23): STOP_LOSS_PCT, TAKE_PROFIT_PCT e TRAILING_PCT.

La regola è una sola (`core.pipeline.EXIT_BOT_RULE`): dalla candela chiusa dopo quella dell'acquisto, la stessa
funzione per barra del backtest (`_bar_exit`: gap all'apertura → all'open, stop e target nella stessa candela →
stop, trailing dal massimo delle candele precedenti), vendita al livello come un ordine di stop già al broker. È il
percorso `execution="close"` del backtest a eventi: con un ciclo per candela bot e backtest coincidono ordine per
ordine (test di parità). Con i predefiniti (stop spenti) il bot non cambia.

Candele giornaliere costruite a mano o mock, fetcher che rivela una candela per ciclo (`_ReplayFetcher`), nessuna
rete.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from backtest.event_driven import run_event_backtest
from config import Settings
from core.engine import TradingEngine, with_exit_levels
from core.pipeline import (
    BOT_EXIT_REASONS,
    EXIT_BOT_RULE,
    EXIT_REENTRY_TEXT,
    ExitHit,
    ExitScan,
    NoRisk,
    StrategyExits,
)
from execution.broker import PaperBroker
from strategy.quant_model import MovingAverageCrossover, StrategyParams
from strategy.rsi_macd import RsiMacdFuzzy, RsiMacdParams
from tests.conftest import FixedSignal
from tests.test_event_driven import _ReplayFetcher
from utils.data_fetcher import DataInfo, generate_mock_ohlcv

STOP_VARS = ("STOP_LOSS_PCT", "TAKE_PROFIT_PCT", "TRAILING_PCT")


@pytest.fixture(autouse=True)
def _no_stop_env(monkeypatch):
    # Un .env dello sviluppatore con gli stop accesi non deve cambiare questi test (vuota = spento).
    for name in STOP_VARS:
        monkeypatch.setenv(name, "")


# ------------------------------------------------------------------ Aiuti
def _candles(rows, start="2024-01-01") -> pd.DataFrame:
    """Candele giornaliere da (open, high, low, close, segnale)."""
    idx = pd.date_range(start, periods=len(rows), freq="D")
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close", "sig"], index=idx, dtype=float)
    df["sig"] = df["sig"].astype(int)
    df["volume"] = 1_000.0
    return df


def _cfg(**changes) -> Settings:
    base = dict(symbol="X", data_source="mock", data_interval="1d", data_period="1y", initial_capital=10_000.0,
                fee_bps=0.0, slippage_bps=10.0, position_size_pct=100.0, trade_quantity=0.0)
    return replace(Settings(), **{**base, **changes})


class Bot:
    """Motore su candele giornaliere: `cycle(t)` = ciclo subito dopo la chiusura della candela t."""

    def __init__(self, data, params=None, *, cfg=None, risk="none", broker=None, strategy=None, **cfg_changes):
        self.data = data
        self.now = {"t": data.index[0]}
        self.fetcher = _ReplayFetcher(data, clock=lambda: self.now["t"])
        self.cfg = cfg or _cfg(**cfg_changes)
        self.broker = broker if broker is not None else PaperBroker(
            initial_cash=self.cfg.initial_capital, fee_bps=self.cfg.fee_bps, slippage_bps=self.cfg.slippage_bps)
        if strategy is None and params is not None:
            strategy = FixedSignal(params)
        self.engine = TradingEngine(self.cfg, strategy=strategy, fetcher=self.fetcher, broker=self.broker,
                                    risk=NoRisk() if risk == "none" else risk, clock=lambda: self.now["t"])

    def cycle(self, t, *, forming=False, late=None):
        self.fetcher.t = t
        if late is not None:
            self.now["t"] = self.data.index[t] + late
        elif forming:
            self.now["t"] = self.data.index[t] + pd.Timedelta(hours=12)     # candela t ancora in formazione
        else:
            self.now["t"] = self.data.index[t] + pd.Timedelta(days=1, minutes=2)
        return self.engine.run_cycle()

    @property
    def exits_state(self):
        return self.engine.exits.to_state()


def _params(**levels) -> StrategyParams:
    return StrategyParams(short_window=1, long_window=2, fee_bps=0.0, slippage_bps=10.0, **levels)


S = 0.001                      # slippage di 10 bps
P_IN = 100 * (1 + S)           # BUY al close 100 della candela 0


# ------------------------------------------------- 1. Predefiniti identici
def test_defaults_leave_the_bot_unchanged():
    cfg = Settings()
    assert (cfg.stop_loss_pct, cfg.take_profit_pct, cfg.trailing_pct) == (None, None, None)
    data = generate_mock_ohlcv("SPY", "1y", "1d")
    strat = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20, fee_bps=5, slippage_bps=5))
    bot = Bot(data, strategy=strat, fee_bps=5.0, slippage_bps=5.0, symbol="SPY")
    assert bot.engine.exits is None
    assert bot.engine.status()["strategy_exits"] is None
    # Configurazione senza stop: la strategia costruita dal motore resta lo stesso oggetto, con gli stessi parametri.
    assert with_exit_levels(strat, cfg) is strat
    eng = TradingEngine(replace(cfg, symbol="SPY", data_interval="1d", data_period="1y"), fetcher=bot.fetcher,
                        broker=PaperBroker(), risk=NoRisk(), clock=lambda: bot.now["t"])
    assert eng.exits is None and eng.strategy.params.stop_loss_pct is None
    assert "strategy_exits" in eng.status() and eng.status()["strategy_exits"] is None
    for t in range(19, 60):
        signal = bot.cycle(t)
        assert "strategy_exit" not in signal
    assert all(o.reason is None for o in bot.broker.orders)


def test_settings_stop_levels_reach_the_strategy_and_the_engine():
    cfg = _cfg(stop_loss_pct=5.0, take_profit_pct=10.0)
    eng = TradingEngine(cfg, fetcher=_ReplayFetcher(_candles([(1, 1, 1, 1, 0)]), clock=pd.Timestamp.now),
                        broker=PaperBroker(), risk=NoRisk())
    assert eng.strategy.params.stop_loss_pct == 5.0 and eng.strategy.params.take_profit_pct == 10.0
    assert eng.strategy.params.trailing_pct is None
    assert isinstance(eng.exits, StrategyExits) and eng.exits.enabled
    st = eng.status()["strategy_exits"]
    assert st["stop_loss_pct"] == 5.0 and st["take_profit_pct"] == 10.0 and st["trailing_pct"] is None
    assert st["rule"] == EXIT_BOT_RULE and st["trade"] is None and st["stopped"] is False
    assert st["last_exit"] is None and st["prudent_bars"] == 0 and st["note"] is None
    assert eng.status()["strategy_params"]["stop_loss_pct"] == 5.0
    # Una strategia passata da fuori porta i suoi stop: stessa fonte per bot e backtest.
    eng2 = TradingEngine(_cfg(), strategy=FixedSignal(_params(trailing_pct=4.0)),
                         fetcher=_ReplayFetcher(_candles([(1, 1, 1, 1, 0)]), clock=pd.Timestamp.now),
                         broker=PaperBroker(), risk=NoRisk())
    assert eng2.exits is not None and eng2.status()["strategy_exits"]["trailing_pct"] == 4.0


def test_both_stops_on_log_an_info(caplog):
    with caplog.at_level(logging.INFO):
        TradingEngine(_cfg(stop_loss_pct=5.0, risk_stop_loss_pct=3.0),
                      fetcher=_ReplayFetcher(_candles([(1, 1, 1, 1, 0)]), clock=pd.Timestamp.now),
                      broker=PaperBroker())
    assert ("Stop della strategia (STOP_LOSS_PCT, dentro la candela al livello) e stop delle protezioni "
            "(RISK_STOP_LOSS_PCT, al prezzo del ciclo) accesi insieme: esce per primo quello che scatta prima"
            ) in caplog.text


# ------------------------------------------------- 2. Le regole sul bot
BASE = [(100, 101, 99, 100, 1),        # 0: BUY al close (P_in = 100,1); minimi e massimi qui non contano
        (100, 102, 98, 101, 1)]        # 1: nessun tocco


def _run(rows, upto=None, **levels):
    bot = Bot(_candles(rows), _params(**levels))
    signals = [bot.cycle(t) for t in range(len(rows) if upto is None else upto)]
    return bot, signals


def _sells(bot):
    return [o for o in bot.broker.orders if o.side == "SELL"]


def test_stop_touched_sells_at_the_level():
    bot, sig = _run(BASE + [(100, 100.5, 94, 96, 1)], stop_loss_pct=5.0)
    level = P_IN * (1 - 0.05)
    (sell,) = _sells(bot)
    assert sell.reference_price == level and sell.reason == "stop_loss"
    assert sell.price == pytest.approx(level * (1 - S), abs=1e-12)
    assert sig[2]["action"] == "SELL" and sig[2]["order"]["reason"] == "stop_loss"
    fired = sig[2]["strategy_exit"]["fired"]
    assert fired["bar"] == bot.data.index[2].isoformat() and fired["reason"] == "stop_loss"
    assert fired["level_price"] == level and fired["fill_price"] == sell.price and fired["order_id"] == sell.id
    assert sig[1]["strategy_exit"]["fired"] is None
    assert bot.engine.broker.get_position("X") == 0
    assert sig[2]["strategy_exit"]["state"]["stopped"] is True


def test_entry_bar_is_not_checked():
    # Il minimo della candela d'acquisto (prima dell'acquisto) è sotto lo stop: nessuna uscita.
    bot, _ = _run([(100, 101, 50, 100, 1), (100, 102, 98, 101, 1)], stop_loss_pct=5.0)
    assert _sells(bot) == [] and bot.broker.get_position("X") > 0


def test_gap_below_the_stop_sells_at_the_open():
    bot, _ = _run(BASE + [(93, 95, 92, 94, 1)], stop_loss_pct=5.0)
    (sell,) = _sells(bot)
    assert sell.reference_price == 93 and sell.reason == "stop_loss"


def test_stop_and_target_in_the_same_candle_go_to_the_stop():
    bot, sig = _run(BASE + [(100, 103, 94, 101, 1)], stop_loss_pct=5.0, take_profit_pct=2.0)
    (sell,) = _sells(bot)
    assert sell.reason == "stop_loss" and sell.reference_price == P_IN * (1 - 0.05)
    assert sig[2]["strategy_exit"]["state"]["prudent_bars"] == 1
    assert bot.engine.status()["strategy_exits"]["prudent_bars"] == 1


def test_trailing_from_the_high_of_previous_candles():
    # Picco dai massimi delle candele precedenti (110 della candela 1): il massimo 120 della candela 2 non sposta
    # il trailing dentro la candela stessa.
    rows = [(100, 101, 99, 100, 1), (101, 110, 100, 108, 1), (108, 120, 105, 106, 1)]
    bot, sig = _run(rows, trailing_pct=4.0)
    (sell,) = _sells(bot)
    assert sell.reason == "trailing_stop" and sell.reference_price == 110 * (1 - 0.04)
    assert sig[1]["strategy_exit"]["state"]["trade"]["peak"] == 110


def test_target_sells_at_take_profit():
    bot, _ = _run(BASE + [(101, 107, 100, 105, 1)], take_profit_pct=6.0)
    (sell,) = _sells(bot)
    assert sell.reason == "take_profit" and sell.reference_price == P_IN * (1 + 0.06)


def test_status_trade_levels():
    bot, _ = _run(BASE, stop_loss_pct=5.0, take_profit_pct=10.0, trailing_pct=4.0)
    st = bot.engine.status()["strategy_exits"]
    trade = st["trade"]
    assert trade["entry_price"] == P_IN and trade["entry_bar"] == bot.data.index[0].isoformat()
    assert trade["stop_level"] == P_IN * (1 - 0.05) and trade["target_level"] == P_IN * (1 + 0.10)
    assert trade["peak"] == 102 and trade["trailing_level"] == 102 * (1 - 0.04)
    assert trade["checked_through"] == bot.data.index[1].isoformat() and trade["rebuilt"] is False
    assert trade["entry_order_id"] == bot.broker.orders[0].id
    json.dumps(bot.engine.status())        # tutto serializzabile


# ------------------------------------------------- 3. Parità bot = backtest a eventi (close)
WINDOWS = [(10, 30), (5, 20)]
LEVELS = [{"stop_loss_pct": 3.0, "take_profit_pct": 6.0}, {"trailing_pct": 4.0},
          {"stop_loss_pct": 2.0, "take_profit_pct": 2.0, "trailing_pct": 3.0}]
SIZINGS = [{"position_size_pct": 100.0, "trade_quantity": 0.0}, {"position_size_pct": 60.0, "trade_quantity": 0.0},
           {"position_size_pct": 100.0, "trade_quantity": 30.0}]
TUNED = RsiMacdParams(rsi_window=7, macd_fast=5, macd_slow=13, macd_signal=5, sto_k=9, sto_smooth=2,
                      norm_window=20, sigma=1.3, threshold=0.05)


def _strategy(kind, levels):
    common = dict(fee_bps=5, slippage_bps=5, execution="close", **levels)
    if kind == "rsi":
        return RsiMacdFuzzy(replace(TUNED, **common))
    short, long = kind
    return MovingAverageCrossover(StrategyParams(short_window=short, long_window=long, **common))


def _parity(kind, levels, sizing, data):
    strat = _strategy(kind, levels)
    cfg = _cfg(symbol="SPY", fee_bps=5.0, slippage_bps=5.0, **sizing)
    bot = Bot(data, cfg=cfg, strategy=strat)
    eng, broker = bot.engine, bot.broker
    assert eng.exits is not None
    ev = run_event_backtest(strat, data, symbol="SPY", strict=False, position_size_pct=sizing["position_size_pct"],
                            trade_quantity=sizing["trade_quantity"])
    t0 = data.index.get_loc(ev.equity_curve.index[0])
    assert eng.bars_needed == ev.metrics["signal_min_bars"]
    # Equity del bot «dopo le uscite della candela t e prima dell'ordine del segnale», al close di t: è l'equity
    # del backtest a eventi con close (registrata dopo protect e prima dell'ordine).
    execute = eng.executor.execute
    snap = {}

    def spy(intent, **kw):
        if intent.reason not in BOT_EXIT_REASONS:
            snap.setdefault("before", (broker.cash, broker.get_position("SPY")))
        return execute(intent, **kw)

    eng.executor.execute = spy
    bot_equity, bot_bars = [], []
    for t in range(t0, len(data)):
        snap.clear()
        sent = len(broker.orders)
        signal = bot.cycle(t)
        assert signal["timestamp"] == data.index[t].isoformat() and signal["orders_blocked"] is None
        close = float(data["close"].iloc[t])
        cash, pos = snap.get("before", (broker.cash, broker.get_position("SPY")))
        bot_equity.append(cash + pos * close)
        bot_bars += [data.index[t]] * (len(broker.orders) - sent)
    np.testing.assert_allclose(ev.equity_curve.to_numpy(), bot_equity, rtol=0, atol=1e-9)
    orders = list(broker.orders)
    executed_last = len(orders) > len(ev.trades)
    assert ev.metrics["pending_order"] == (orders[-1].side if executed_last else None)
    orders, bot_bars = orders[:len(ev.trades)], bot_bars[:len(ev.trades)]
    assert bot_bars == list(ev.trades.index)
    assert [o.side for o in orders] == ev.trades["side"].tolist()
    assert [o.price for o in orders] == ev.trades["price"].tolist()
    assert [o.quantity for o in orders] == ev.trades["quantity"].tolist()
    assert [o.reason or "signal" for o in orders] == ev.trades["reason"].tolist()
    return ev


@pytest.mark.parametrize("levels", LEVELS, ids=["stop3_target6", "trailing4", "all"])
@pytest.mark.parametrize("kind", WINDOWS + ["rsi"], ids=["ma10_30", "ma5_20", "rsi"])
def test_bot_matches_event_backtest_with_stops(kind, levels):
    data = generate_mock_ohlcv("SPY", "1y", "1d")
    fired = 0
    # Quota 60% e quantità fissa con tutti e tre i livelli insieme; con gli altri due insiemi solo la quota 100%
    # (ogni giro del bot costa circa 1,3 s di cicli).
    for sizing in SIZINGS if len(levels) == 3 else SIZINGS[:1]:
        ev = _parity(kind, levels, sizing, data)
        fired += sum(n for r, n in ev.metrics["exit_reasons"].items() if r in BOT_EXIT_REASONS)
    assert fired > 0, "nessuna uscita della strategia: il test non prova nulla"


# ------------------------------------------------- 4. Nessun rientro finché il segnale non torna a 0
def test_no_reentry_until_the_signal_goes_back_to_zero():
    rows = BASE + [(100, 100.5, 94, 96, 1), (96, 97, 95, 96, 1), (96, 97, 95, 96, 0), (96, 97, 95, 96, 1)]
    bot, sig = _run(rows, stop_loss_pct=5.0)
    assert sig[3]["action"] == "HOLD" and sig[3]["skipped"] == EXIT_REENTRY_TEXT.format(reason="stop loss")
    assert sig[3]["skipped"] == ("BUY non inviato: dopo l'uscita per stop loss si rientra solo quando il segnale "
                                 "torna a 0")
    assert sig[3]["strategy_exit"]["state"]["stopped"] is True
    assert sig[4]["strategy_exit"]["state"]["stopped"] is False
    assert sig[5]["action"] == "BUY"
    assert bot.engine.status()["strategy_exits"]["stopped"] is False


def test_stopped_shows_in_status():
    bot, _ = _run(BASE + [(100, 100.5, 94, 96, 1)], stop_loss_pct=5.0)
    st = bot.engine.status()["strategy_exits"]
    assert st["stopped"] is True and st["trade"] is None
    assert st["last_exit"]["reason"] == "stop_loss" and st["last_exit"]["bar"] == bot.data.index[2].isoformat()


# ------------------------------------------------- 5. Candela in formazione
def test_forming_candle_never_triggers_an_exit():
    rows = [(100, 101, 99, 100, 1), (100, 100.5, 90, 99, 1)]
    bot = Bot(_candles(rows), _params(stop_loss_pct=5.0))
    bot.cycle(0)
    sig = bot.cycle(1, forming=True)            # candela 1 in formazione con il minimo sotto lo stop
    assert _sells(bot) == [] and sig["strategy_exit"]["fired"] is None
    sig = bot.cycle(1)                          # ora è chiusa: si esce al livello
    (sell,) = _sells(bot)
    assert sell.reference_price == P_IN * 0.95 and sig["strategy_exit"]["fired"]["bar"] == bot.data.index[1].isoformat()


def test_entry_on_a_forming_candle_checks_from_the_next_one():
    # Acquisto con la candela 1 in formazione: è la candela d'acquisto, il suo minimo non conta nemmeno da chiusa.
    rows = [(100, 101, 99, 100, 1), (100, 100.5, 90, 100, 1), (99, 99, 98, 99, 1)]
    bot = Bot(_candles(rows), _params(stop_loss_pct=5.0))
    bot.cycle(0, forming=True)
    sig = bot.cycle(1, forming=True)            # chiusa la 0 (segnale 1): BUY al prezzo della candela 1
    assert sig["action"] == "BUY"
    assert sig["strategy_exit"]["state"]["trade"]["entry_bar"] == bot.data.index[1].isoformat()
    bot.cycle(1)
    bot.cycle(2)
    assert _sells(bot) == []


# ------------------------------------------------- 6. Dati di ripiego, vecchi, archivio sospeso, qualità
class _Fallback(_ReplayFetcher):
    fallback_at: set = set()

    def get_ohlcv_with_info(self, symbol, period, interval):
        df, info = super().get_ohlcv_with_info(symbol, period, interval)
        if self.t in self.fallback_at:
            info = replace(info, requested_source="yahoo")      # mock al posto di yahoo: ripiego
        return df, info


ROWS6 = BASE + [(100, 100.5, 94, 96, 1), (97, 98, 96, 97, 1)]


def test_fallback_data_do_not_exit_and_do_not_advance():
    bot = Bot(_candles(ROWS6), _params(stop_loss_pct=5.0))
    bot.fetcher.__class__ = _Fallback
    bot.fetcher.fallback_at = {2}
    for t in range(2):
        bot.cycle(t)
    sig = bot.cycle(2)
    assert _sells(bot) == [] and sig["strategy_exit"]["fired"] is None
    assert sig["strategy_exit"]["state"]["trade"]["checked_through"] == bot.data.index[1].isoformat()
    sig = bot.cycle(3)                          # dati buoni: esce sulla prima candela che tocca (la 2)
    (sell,) = _sells(bot)
    assert sig["strategy_exit"]["fired"]["bar"] == bot.data.index[2].isoformat()
    assert sell.reference_price == P_IN * 0.95


def test_stale_data_do_not_exit():
    bot = Bot(_candles(ROWS6), _params(stop_loss_pct=5.0), risk=None)     # DataGuard come nel bot vero
    bot.cycle(0)
    bot.cycle(1)
    sig = bot.cycle(2, late=pd.Timedelta(days=30))      # ultima candela vecchia di 30 giorni
    assert sig["orders_blocked"] and _sells(bot) == []
    assert sig["strategy_exit"]["state"]["trade"]["checked_through"] == bot.data.index[1].isoformat()
    bot.cycle(3)
    assert len(_sells(bot)) == 1


def test_suspended_archive_does_not_exit():
    bot = Bot(_candles(ROWS6), _params(stop_loss_pct=5.0))
    bot.cycle(0)
    bot.cycle(1)
    bot.engine.state_store = SimpleNamespace(suspended="archivio prova.db non utilizzabile, ordini sospesi")
    sig = bot.cycle(2)
    assert _sells(bot) == [] and sig["strategy_exit"]["state"]["trade"]["checked_through"] == \
        bot.data.index[1].isoformat()
    bot.engine.state_store = None
    bot.cycle(3)
    assert len(_sells(bot)) == 1


def test_candle_quality_block_does_not_stop_exits():
    # Candela 2 non valida (massimo sotto il minimo) che tocca lo stop: con DATA_QUALITY_BLOCK i nuovi BUY si
    # sospendono, le uscite no.
    rows = BASE + [(100, 93, 94, 96, 1)]
    bot = Bot(_candles(rows), _params(stop_loss_pct=5.0), data_quality_block=True)
    for t in range(3):
        sig = bot.cycle(t)
    assert sig["orders_blocked"]
    (sell,) = _sells(bot)
    assert sell.reason == "stop_loss"


# ------------------------------------------------- 7. Staffetta che blocca
def test_order_gate_blocks_the_exit_without_advancing():
    bot = Bot(_candles(ROWS6), _params(stop_loss_pct=5.0))
    bot.cycle(0)
    bot.cycle(1)
    bot.engine.order_gate = lambda: "riserva: la VM risponde"
    sig = bot.cycle(2)
    assert _sells(bot) == [] and sig["skipped"] == "riserva: la VM risponde"
    assert sig["strategy_exit"]["fired"] is None
    assert sig["strategy_exit"]["state"]["trade"]["checked_through"] == bot.data.index[1].isoformat()
    bot.engine.order_gate = None
    sig = bot.cycle(3)
    (sell,) = _sells(bot)
    assert sig["strategy_exit"]["fired"]["bar"] == bot.data.index[2].isoformat()


# ------------------------------------------------- 8. Riavvio
RESTART = [(100, 101, 99, 100, 0), (100, 101, 99, 100, 1), (101, 104, 100, 103, 1), (103, 109, 102, 108, 1),
           (108, 108.5, 103, 104, 1), (104, 105, 102, 103, 0), (103, 104, 102, 103, 1), (103, 112, 102, 111, 1),
           (111, 111, 99, 100, 1)]


def _continuous(levels):
    bot = Bot(_candles(RESTART), _params(**levels))
    sigs = [bot.cycle(t) for t in range(len(RESTART))]
    return bot, sigs


@pytest.mark.parametrize("cut", [2, 3, 4, 7])
def test_restart_from_status_json_matches_a_continuous_run(cut):
    levels = {"stop_loss_pct": 5.0, "take_profit_pct": 20.0, "trailing_pct": 4.0}
    ref, _ = _continuous(levels)
    assert {o.reason for o in _sells(ref)} >= {"trailing_stop"}
    first = Bot(_candles(RESTART), _params(**levels))
    for t in range(cut):
        first.cycle(t)
    # Come tools/bot_once.py: broker.json e status.json su disco, processo nuovo, last_signal ricaricato.
    status = json.loads(json.dumps(first.engine.status()))
    broker = PaperBroker.from_state(json.loads(json.dumps(first.broker.to_state())))
    second = Bot(_candles(RESTART), _params(**levels), broker=broker)
    second.engine.last_signal = status["last_signal"]
    for t in range(cut, len(RESTART)):
        second.cycle(t)
    got = [(o.side, o.price, o.quantity, o.reason) for o in broker.orders]
    assert got == [(o.side, o.price, o.quantity, o.reason) for o in ref.broker.orders]
    assert second.engine.status()["strategy_exits"]["trade"] == ref.engine.status()["strategy_exits"]["trade"]


def test_restart_from_the_sqlite_archive_matches_a_continuous_run(tmp_path):
    levels = {"stop_loss_pct": 5.0, "take_profit_pct": 20.0, "trailing_pct": 4.0}
    ref, _ = _continuous(levels)
    path = tmp_path / "bot.db"

    def engine():
        bot = Bot.__new__(Bot)
        bot.data = _candles(RESTART)
        bot.now = {"t": bot.data.index[0]}
        bot.fetcher = _ReplayFetcher(bot.data, clock=lambda: bot.now["t"])
        bot.cfg = _cfg(state_db_path=str(path))
        bot.engine = TradingEngine(bot.cfg, strategy=FixedSignal(_params(**levels)), fetcher=bot.fetcher,
                                   risk=NoRisk(), clock=lambda: bot.now["t"])
        bot.broker = bot.engine.broker
        return bot

    first = engine()
    for t in range(4):
        first.cycle(t)
    first.engine.state_store.close()
    second = engine()
    assert second.engine.state_store.loaded
    assert second.engine.last_signal["strategy_exit"]["state"]["trade"] is not None
    for t in range(4, len(RESTART)):
        second.cycle(t)
    got = [(o.side, o.price, o.quantity, o.reason) for o in second.engine.broker.orders]
    assert got == [(o.side, o.price, o.quantity, o.reason) for o in ref.broker.orders]
    second.engine.state_store.close()


def test_missing_state_with_an_open_position_is_rebuilt_without_retroactive_exits(caplog):
    # Posizione aperta da un bot senza stop; le candele 1 e 2 sono già sotto lo stop. Si accendono gli stop alla
    # candela 2: nessuna uscita su candele passate, controllo dalla 3, che apre sotto lo stop → all'open.
    rows = [(100, 101, 99, 100, 1), (99, 99, 90, 92, 1), (92, 93, 89, 91, 1), (90, 91, 88, 89, 1)]
    old = Bot(_candles(rows), _params())
    old.cycle(0)
    old.cycle(1)
    bot = Bot(_candles(rows), _params(stop_loss_pct=5.0), broker=old.broker)
    bot.engine.last_signal = old.engine.last_signal
    with caplog.at_level(logging.WARNING):
        sig = bot.cycle(2)
    assert _sells(bot) == [] and sig["strategy_exit"]["state"]["trade"]["rebuilt"] is True
    assert sig["strategy_exit"]["state"]["trade"]["checked_through"] == bot.data.index[2].isoformat()
    assert bot.engine.status()["strategy_exits"]["note"]
    assert "ricostruit" in caplog.text
    bot.cycle(3)
    (sell,) = _sells(bot)
    assert sell.reference_price == 90 and sell.reason == "stop_loss"


def test_unreadable_state_is_a_warning_and_a_rebuild(caplog):
    bot = Bot(_candles(BASE + [(100, 100.5, 99, 100, 1)]), _params(stop_loss_pct=5.0))
    bot.cycle(0)
    bot.cycle(1)
    other = Bot(_candles(BASE + [(100, 100.5, 99, 100, 1)]), _params(stop_loss_pct=5.0), broker=bot.broker)
    last = json.loads(json.dumps(bot.engine.last_signal))
    last["strategy_exit"]["state"]["version"] = 99
    other.engine.last_signal = last
    with caplog.at_level(logging.WARNING):
        sig = other.cycle(2)
    assert "illeggibile" in caplog.text
    assert sig["strategy_exit"]["state"]["trade"]["rebuilt"] is True


def test_bot_once_keeps_the_exit_state_in_status_json(monkeypatch, tmp_path):
    from tools import bot_once

    monkeypatch.setenv("DATA_SOURCE", "mock")
    monkeypatch.setenv("SYMBOL", "BTC-USD")
    monkeypatch.setenv("DATA_INTERVAL", "1h")
    monkeypatch.setenv("DATA_PERIOD", "60d")
    monkeypatch.setenv("STOP_LOSS_PCT", "5")
    monkeypatch.setenv("TAKE_PROFIT_PCT", "10")
    state = tmp_path / "state"
    for _ in range(2):
        assert bot_once.main(["--state-dir", str(state)]) == 0
    status = json.loads((state / "status.json").read_text())
    st = status["strategy_exits"]
    assert st["stop_loss_pct"] == 5.0 and st["take_profit_pct"] == 10.0 and st["rule"] == EXIT_BOT_RULE
    assert status["last_signal"]["strategy_exit"]["state"]["version"] == 1


# ------------------------------------------------- 9. Con lo stop delle protezioni
def test_strategy_stop_comes_before_the_protection_stop_and_starts_the_loss_pause():
    # Candela 2: minimo sotto lo stop della strategia (5%) e close sotto quello delle protezioni (3%).
    rows = BASE + [(100, 100.5, 94, 96, 1), (96, 97, 95, 96, 0), (96, 97, 95, 96, 1)]
    bot = Bot(_candles(rows), _params(stop_loss_pct=5.0), risk=None, risk_stop_loss_pct=3.0, risk_cooldown_bars=3)
    sigs = [bot.cycle(t) for t in range(len(rows))]
    (sell,) = _sells(bot)
    assert sell.reason == "stop_loss" and sigs[2]["order"]["reason"] == "stop_loss"
    assert bot.engine.protection.pause_reason == "loss"
    assert sigs[4]["action"] == "HOLD" and "pausa per chiusura in perdita" in (sigs[4]["skipped"] or "")


def test_protection_stop_keeps_its_own_reason():
    # Minimo sopra lo stop della strategia (5%), close sotto quello delle protezioni (3%): risk_stop_loss.
    rows = BASE + [(100, 100.5, 96.5, 96.6, 1), (97, 98, 96, 97, 1)]
    bot = Bot(_candles(rows), _params(stop_loss_pct=5.0), risk=None, risk_stop_loss_pct=3.0)
    sigs = [bot.cycle(t) for t in range(len(rows))]
    (sell,) = _sells(bot)
    assert sell.reason == "risk_stop_loss" and sigs[2]["order"]["reason"] == "risk_stop_loss"
    assert sigs[2]["strategy_exit"]["fired"] is None
    st = bot.engine.status()["strategy_exits"]
    assert st["trade"] is None and st["stopped"] is False and st["last_exit"] is None


# ------------------------------------------------- 10. Configurazione
@pytest.mark.parametrize("name, raw, text", [
    ("STOP_LOSS_PCT", "abc", "tra 0 (spento) e 100 (escluso)"),
    ("STOP_LOSS_PCT", "nan", "tra 0 (spento) e 100 (escluso)"),
    ("STOP_LOSS_PCT", "-1", "tra 0 (spento) e 100 (escluso)"),
    ("STOP_LOSS_PCT", "100", "tra 0 (spento) e 100 (escluso)"),
    ("TAKE_PROFIT_PCT", "abc", "tra 0 (spento) e 1000 (compreso)"),
    ("TAKE_PROFIT_PCT", "nan", "tra 0 (spento) e 1000 (compreso)"),
    ("TAKE_PROFIT_PCT", "-1", "tra 0 (spento) e 1000 (compreso)"),
    ("TAKE_PROFIT_PCT", "1001", "tra 0 (spento) e 1000 (compreso)"),
    ("TRAILING_PCT", "abc", "tra 0 (spento) e 100 (escluso)"),
    ("TRAILING_PCT", "nan", "tra 0 (spento) e 100 (escluso)"),
    ("TRAILING_PCT", "-1", "tra 0 (spento) e 100 (escluso)"),
    ("TRAILING_PCT", "100", "tra 0 (spento) e 100 (escluso)"),
])
def test_invalid_stop_settings_fail_at_startup(monkeypatch, name, raw, text):
    monkeypatch.setenv(name, raw)
    with pytest.raises(ValueError) as err:
        Settings()
    assert str(err.value) == f"{name} deve essere un numero finito {text}, ricevuto {raw!r}"


@pytest.mark.parametrize("raw, value", [("", None), ("0", None), (" 0.0 ", None), ("5", 5.0), (" 2.5 ", 2.5)])
def test_zero_or_empty_means_off(monkeypatch, raw, value):
    for name in STOP_VARS:
        monkeypatch.setenv(name, raw)
    cfg = Settings()
    assert (cfg.stop_loss_pct, cfg.take_profit_pct, cfg.trailing_pct) == (value, value, value)


def test_take_profit_up_to_1000_and_programmatic_values():
    assert replace(Settings(), take_profit_pct=1000.0).take_profit_pct == 1000.0
    assert replace(Settings(), stop_loss_pct=0).stop_loss_pct is None
    with pytest.raises(ValueError, match="STOP_LOSS_PCT deve essere un numero finito"):
        replace(Settings(), stop_loss_pct=150.0)


# ------------------------------------------------- StrategyExits da sola (puro)
def test_strategy_exits_state_round_trip_and_validation():
    ex = StrategyExits(stop_loss_pct=5.0, trailing_pct=4.0)
    assert ex.enabled and not ex.stopped
    assert StrategyExits.from_params(StrategyParams()) is None
    assert StrategyExits.from_params(StrategyParams(take_profit_pct=8.0)).enabled
    bars = _candles(BASE + [(100, 100.5, 94, 96, 1)])
    ex.open_trade(entry_bar=bars.index[0].isoformat(), entry_price=P_IN, order_id="abc")
    scan = ex.scan(bars.iloc[:2])
    assert isinstance(scan, ExitScan) and scan.hit is None and scan.peak == 102
    assert ex.to_state()["trade"]["peak"] == P_IN            # scan non cambia lo stato
    ex.commit(scan)
    scan = ex.scan(bars)
    assert scan.hit == ExitHit(bar=bars.index[2].isoformat(), price=102 * 0.96, reason="trailing_stop")
    state = json.loads(json.dumps(ex.to_state()))
    again = StrategyExits(stop_loss_pct=5.0, trailing_pct=4.0)
    again.load_state(state)
    assert again.to_state() == ex.to_state()
    for bad in ({"version": 2}, {"version": 1, "trade": 5, "stopped": False, "last_exit": None, "prudent_bars": 0},
                {"version": 1, "trade": None, "stopped": "no", "last_exit": None, "prudent_bars": 0},
                {"version": 1, "trade": None, "stopped": False, "last_exit": None, "prudent_bars": -1},
                {**state, "trade": {**state["trade"], "entry_price": float("nan")}}, [], None):
        with pytest.raises(ValueError):
            again.load_state(bad)
    assert again.to_state() == ex.to_state()                 # uno stato non valido non cambia nulla


# ------------------------------------------------- Correzioni dopo QA e revisione
# 1. Mai uscite retroattive, nemmeno quando lo stato si ricostruisce senza candele chiuse.
RETRO = [(100, 101, 99, 100, 0), (100, 101, 80, 100, 0), (100, 101, 80, 100, 0), (100, 101, 80, 100, 0),
         (100, 101, 99, 100, 1), (100, 101, 99, 100, 1), (100, 101, 99, 100, 1)]


def test_rebuild_without_closed_candles_never_exits_on_candles_before_the_buy():
    # Posizione aperta (BUY alla candela 4) da un bot senza stop; le candele 1-3 hanno il minimo sotto lo stop.
    old = Bot(_candles(RETRO), _params())
    for t in range(5):
        old.cycle(t)
    assert old.broker.get_position("X") > 0
    bot = Bot(_candles(RETRO), _params(stop_loss_pct=5.0), broker=old.broker)
    # Primo ciclo con la sola candela 0 scaricata e ancora in formazione: nessuna candela chiusa.
    sig = bot.cycle(0, forming=True)
    assert sig["strategy_exit"]["state"]["trade"] is None
    sig = bot.cycle(6)
    assert _sells(bot) == [] and sig["strategy_exit"]["state"]["trade"]["checked_through"] == \
        bot.data.index[6].isoformat()


def test_scan_without_entry_bar_and_checked_through_checks_nothing():
    ex = StrategyExits(stop_loss_pct=5.0)
    bars = _candles(RETRO)
    ex.rebuild(entry_price=P_IN, order_id="abc", bars=bars.iloc[:0])
    assert ex.trade["entry_bar"] is None and ex.trade["checked_through"] is None
    scan = ex.scan(bars)
    assert scan.hit is None and scan.checked_through == bars.index[-1].isoformat()
    ex.commit(scan)
    assert ex.scan(_candles(RETRO + [(100, 101, 90, 95, 1)])).hit is not None      # poi controlla le nuove


# 2. tools/bot_once.py: lo stato delle uscite va con il conto (come risk_state).
EXIT_ROWS = BASE + [(100, 100.5, 94, 96, 1), (96, 97, 95, 96, 1), (96, 97, 95, 96, 1)]


@pytest.fixture
def once(monkeypatch, tmp_path):
    from tools import bot_once

    for name, value in {"DATA_SOURCE": "mock", "SYMBOL": "X", "DATA_INTERVAL": "1d", "DATA_PERIOD": "1y",
                        "INITIAL_CAPITAL": "10000", "FEE_BPS": "0", "SLIPPAGE_BPS": "10",
                        "BOT_ENABLED": "true"}.items():
        monkeypatch.setenv(name, value)
    data = _candles(EXIT_ROWS)
    now = {"t": data.index[0]}
    fetcher = _ReplayFetcher(data, clock=lambda: now["t"])

    def engine(cfg, broker=None):
        return TradingEngine(cfg, strategy=FixedSignal(_params(stop_loss_pct=5.0)), fetcher=fetcher, broker=broker,
                             risk=NoRisk(), clock=lambda: now["t"])

    monkeypatch.setattr(bot_once, "TradingEngine", engine)
    state = tmp_path / "state"

    def run(t):
        fetcher.t = t
        now["t"] = data.index[t] + pd.Timedelta(days=1, minutes=2)
        return bot_once.main(["--state-dir", str(state)])

    def orders():
        return json.loads((state / "broker.json").read_text())["orders"]

    return SimpleNamespace(run=run, orders=orders, state=state, data=data)


def test_bot_once_failed_cycle_after_the_exit_keeps_the_exit_state(once, monkeypatch):
    assert once.run(0) == 0 and once.run(1) == 0
    with monkeypatch.context() as m:
        m.setattr(TradingEngine, "_risk_context", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("guasto")))
        assert once.run(2) == 1                     # uscita eseguita, poi il ciclo fallisce
    sells = [o for o in once.orders() if o["side"] == "SELL"]
    assert len(sells) == 1 and sells[0]["reason"] == "stop_loss"
    status = json.loads((once.state / "status.json").read_text())
    st = status["last_signal"]["strategy_exit"]
    assert st["state"]["stopped"] is True and st["state"]["trade"] is None and st["fired"] is None
    assert once.run(3) == 0                         # segnale ancora a 1: nessun rientro
    assert [o["side"] for o in once.orders()] == ["BUY", "SELL"]


def test_bot_once_unsaved_broker_keeps_the_previous_exit_state(once, monkeypatch):
    assert once.run(0) == 0 and once.run(1) == 0
    real = PaperBroker.to_state
    calls = {"n": 0}

    def flaky(self):
        calls["n"] += 1
        if calls["n"] > 1:                          # il primo è lo stato caricato, prima del ciclo
            raise ValueError("stato rotto")
        return real(self)

    with monkeypatch.context() as m:
        m.setattr(PaperBroker, "to_state", flaky)
        assert once.run(2) == 1                     # uscita solo in memoria: broker.json resta quello di prima
    assert [o["side"] for o in once.orders()] == ["BUY"]
    assert once.run(3) == 0                         # l'uscita sulla candela 2 non si salta
    sells = [o for o in once.orders() if o["side"] == "SELL"]
    assert len(sells) == 1 and sells[0]["reason"] == "stop_loss"
    assert sells[0]["reference_price"] == P_IN * 0.95


def test_bot_once_unsaved_broker_shows_the_saved_exit_state_in_status(once, monkeypatch):
    # broker.json non riscritto dopo un'uscita: anche `strategy_exits` in alto mostra lo stato che si salva (trade
    # aperto, non fermo), non quello in memoria con un ordine d'uscita che su disco non esiste.
    assert once.run(0) == 0 and once.run(1) == 0
    real = PaperBroker.to_state
    calls = {"n": 0}

    def flaky(self):
        calls["n"] += 1
        if calls["n"] > 1:
            raise ValueError("stato rotto")
        return real(self)

    with monkeypatch.context() as m:
        m.setattr(PaperBroker, "to_state", flaky)
        assert once.run(2) == 1
    status = json.loads((once.state / "status.json").read_text())
    assert status["broker_saved"] is False
    st = status["strategy_exits"]
    assert st["trade"] is not None and st["stopped"] is False and st["last_exit"] is None
    assert st["trade"] == {**st["trade"], "entry_price": P_IN, "stop_level": P_IN * 0.95}
    assert st["trade"]["checked_through"] == once.data.index[1].isoformat()
    assert status["last_signal"]["strategy_exit"]["state"]["trade"]["entry_order_id"] == st["trade"]["entry_order_id"]


def test_bot_once_without_saved_signal_keeps_the_rebuilt_exit_state(once, monkeypatch):
    # status.json perso (last_signal null) con la posizione aperta: il primo ciclo ricostruisce lo stato (nessuna
    # uscita retroattiva). Se il ciclo poi fallisce, lo stato ricostruito si salva comunque con il conto: il ciclo
    # dopo controlla la candela successiva invece di ricostruire di nuovo e saltarla.
    assert once.run(0) == 0 and once.run(1) == 0
    path = once.state / "status.json"
    saved = json.loads(path.read_text())
    saved["last_signal"] = None
    path.write_text(json.dumps(saved))
    with monkeypatch.context() as m:
        m.setattr(TradingEngine, "_risk_context", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("guasto")))
        assert once.run(2) == 1                     # candela 2 sotto lo stop ma già passata: si ricostruisce
    assert [o["side"] for o in once.orders()] == ["BUY"]
    status = json.loads(path.read_text())
    trade = status["last_signal"]["strategy_exit"]["state"]["trade"]
    assert trade["rebuilt"] is True and trade["checked_through"] == once.data.index[2].isoformat()
    assert once.run(3) == 0                         # la candela 3 tocca lo stop: si controlla e si esce
    sells = [o for o in once.orders() if o["side"] == "SELL"]
    assert len(sells) == 1 and sells[0]["reason"] == "stop_loss"
    assert sells[0]["reference_price"] == P_IN * 0.95
    status = json.loads(path.read_text())
    assert status["last_signal"]["strategy_exit"]["state"]["stopped"] is True
    assert once.run(4) == 0                         # segnale ancora a 1: nessun rientro
    assert [o["side"] for o in once.orders()] == ["BUY", "SELL"]


# 3. /api/status prima del primo ciclo mostra lo stato salvato.
def test_status_before_the_first_cycle_shows_the_saved_state():
    bot, _ = _run(BASE, stop_loss_pct=5.0)
    saved = json.loads(json.dumps(bot.engine.last_signal))
    other = Bot(_candles(BASE), _params(stop_loss_pct=5.0), broker=bot.broker)
    other.engine.last_signal = saved
    st = other.engine.status()["strategy_exits"]
    assert st["trade"] == bot.engine.status()["strategy_exits"]["trade"] and st["trade"] is not None
    assert other.engine.status()["strategy_exits"] == st        # idempotente


def test_status_during_the_first_cycle_never_reloads_an_old_state(monkeypatch):
    # /api/status (thread dell'event loop) vede lo stato non ancora caricato e si ferma; intanto il primo ciclo
    # (asyncio.to_thread) carica lo stato ed esce. Quando la richiesta riprende non deve ricaricare il last_signal
    # salvato: lo stato tornerebbe a prima dell'uscita (TypeError sul last_exit, stopped=False, rientro possibile).
    import threading

    from core import pipeline

    rows = BASE + [(100, 100.5, 94, 96, 1), (96, 97, 95, 96, 1)]
    first = Bot(_candles(rows), _params(stop_loss_pct=5.0))
    first.cycle(0)
    first.cycle(1)
    saved = json.loads(json.dumps(first.engine.last_signal))
    broker = PaperBroker.from_state(json.loads(json.dumps(first.broker.to_state())))
    bot = Bot(_candles(rows), _params(stop_loss_pct=5.0), broker=broker)
    bot.engine.last_signal = saved

    go, entered = threading.Event(), threading.Event()
    real_load = TradingEngine._load_exits
    real_commit = pipeline.StrategyExits.commit_exit

    def slow_load(self):
        if threading.current_thread().name == "api":
            entered.set()                           # la richiesta di stato ha già visto «non caricato»
            go.wait(5)
        return real_load(self)

    def commit_then_status(self, scan, order):
        real_commit(self, scan, order)
        go.set()                                    # la richiesta riprende proprio dopo l'uscita
        api.join(5)

    monkeypatch.setattr(TradingEngine, "_load_exits", slow_load)
    monkeypatch.setattr(pipeline.StrategyExits, "commit_exit", commit_then_status)
    seen = {}
    api = threading.Thread(target=lambda: seen.update(st=bot.engine.status()["strategy_exits"]), name="api")
    api.start()
    assert entered.wait(5)                          # la richiesta è ferma prima del caricamento
    sig = bot.cycle(2)
    go.set()
    api.join(5)
    assert not api.is_alive()
    assert sig["strategy_exit"]["fired"]["reason"] == "stop_loss"
    assert bot.engine.exits.stopped is True and bot.engine.exits.trade is None
    assert bot.engine.exits.last_exit is not None
    monkeypatch.setattr(pipeline.StrategyExits, "commit_exit", real_commit)
    bot.cycle(3)                                    # segnale ancora a 1: nessun rientro
    assert [o.side for o in broker.orders] == ["BUY", "SELL"]
    assert bot.engine.status()["strategy_exits"]["stopped"] is True


# 4. status() legge il trade una volta sola (il ciclo può chiuderlo nel frattempo).
def test_status_reads_the_trade_once():
    class Flaky(StrategyExits):
        reads = 0

        @property
        def trade(self):
            Flaky.reads += 1
            return self._t if Flaky.reads == 1 else None

        @trade.setter
        def trade(self, value):
            self._t = value

    ex = Flaky(stop_loss_pct=5.0)
    ex._t = {"entry_order_id": "a", "entry_bar": None, "entry_price": P_IN, "peak": P_IN,
             "checked_through": None, "rebuilt": False}
    Flaky.reads = 0
    assert ex.status()["trade"]["stop_level"] == P_IN * 0.95


# 5. conftest svuota anche le variabili degli stop del bot.
def test_conftest_empties_the_bot_stop_variables():
    import os

    for name in STOP_VARS:
        assert name in os.environ
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    code = ("import os, runpy, sys; sys.path.insert(0, sys.argv[1])\n"
            "runpy.run_path(os.path.join(sys.argv[1], 'tests', 'conftest.py'))\n"
            "print([os.environ.get(n) for n in sys.argv[2:]])\n")
    env = {k: v for k, v in os.environ.items() if k not in STOP_VARS}
    env.update({n: "5" for n in STOP_VARS})
    out = subprocess.run([sys.executable, "-c", code, str(root), *STOP_VARS], capture_output=True, text=True,
                         check=True, env=env).stdout.strip()
    assert out == "['', '', '']"
