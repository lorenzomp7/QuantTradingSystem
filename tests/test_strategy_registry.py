"""
Registro delle strategie (giro 10, voce 72, contratto I21): nomi, parametri, costruzione per nome,
look-ahead di ogni strategia registrata, configurazione del bot (STRATEGY, STRATEGY_PARAMS) e bot che
usa davvero la strategia scelta. Solo dati mock o costruiti, nessuna rete.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from strategy import quant_model
from strategy.lookahead import assert_no_lookahead
from strategy.quant_model import (
    COMMON_PARAM_FIELDS,
    DEFAULT_STRATEGY,
    STRATEGY_CHOICE_TEXT,
    STRATEGY_FIELDS_TEXT,
    BaseStrategy,
    MovingAverageCrossover,
    ParamSpec,
    StrategyParams,
    all_strategy_fields,
    make_strategy,
    strategy_class,
    strategy_from_params,
    strategy_names,
    strategy_specific_fields,
)
from strategy.rsi_macd import RsiMacdFuzzy, RsiMacdParams
from tests.conftest import FixedSignal
from utils.data_fetcher import generate_mock_ohlcv

NAMES = ("moving_average_crossover", "rsi_macd_fuzzy")
RSI_FIELDS = ("rsi_window", "macd_fast", "macd_slow", "macd_signal", "sto_k", "sto_smooth", "norm_window",
              "rsi_low", "rsi_med", "rsi_high", "sto_low", "sto_med", "sto_high", "sigma", "threshold")
# (nome, tipo, minimo, massimo, minimo escluso, massimo escluso, etichetta) del piano, sezione 2.1.
RSI_SPECS = [
    ("rsi_window", "int", 2, 200, False, False, "RSI (candele)"),
    ("macd_fast", "int", 2, 200, False, False, "MACD veloce"),
    ("macd_slow", "int", 2, 400, False, False, "MACD lenta"),
    ("macd_signal", "int", 2, 200, False, False, "Segnale MACD"),
    ("sto_k", "int", 2, 200, False, False, "Stocastico %K (candele)"),
    ("sto_smooth", "int", 1, 50, False, False, "Smussatura dello stocastico"),
    ("norm_window", "int", 2, 500, False, False, "Normalizzazione MACD (candele)"),
    ("rsi_low", "float", 0, 100, False, False, "RSI basso"),
    ("rsi_med", "float", 0, 100, False, False, "RSI medio"),
    ("rsi_high", "float", 0, 100, False, False, "RSI alto"),
    ("sto_low", "float", 0, 100, False, False, "Stocastico basso"),
    ("sto_med", "float", 0, 100, False, False, "Stocastico medio"),
    ("sto_high", "float", 0, 100, False, False, "Stocastico alto"),
    ("sigma", "float", 0, 10, True, False, "Ampiezza delle gaussiane (σ)"),
    ("threshold", "float", 0, 1, False, True, "Soglia tra Buy e Sell"),
]


@pytest.fixture(scope="module")
def data() -> pd.DataFrame:
    return generate_mock_ohlcv("SPY", "2y", "1d")


# ------------------------------------------------------------------ 1. Registro
def test_names_in_registration_order():
    assert strategy_names() == NAMES
    assert DEFAULT_STRATEGY == "moving_average_crossover"
    assert strategy_class("moving_average_crossover") is MovingAverageCrossover
    assert strategy_class("rsi_macd_fuzzy") is RsiMacdFuzzy


def test_every_concrete_strategy_of_the_package_is_registered():
    from tests.test_lookahead import _concrete_strategies

    found = _concrete_strategies()
    assert {MovingAverageCrossover, RsiMacdFuzzy} <= set(found)
    for cls in found:
        assert cls.name in strategy_names() and strategy_class(cls.name) is cls, cls


def test_test_strategies_are_not_registered():
    class _Probe(MovingAverageCrossover):        # sottoclasse senza params_class nel corpo: non si registra
        name = "probe_strategy"

    assert "fixed_signal" not in strategy_names() and FixedSignal.name not in strategy_names()
    assert "probe_strategy" not in strategy_names()
    assert strategy_class("moving_average_crossover") is MovingAverageCrossover


def test_duplicate_name_is_a_type_error():
    with pytest.raises(TypeError, match=r"strategia 'moving_average_crossover' già registrata da "
                                        r"strategy\.quant_model\.MovingAverageCrossover"):
        class _Dup(BaseStrategy):
            name = "moving_average_crossover"
            params_class = StrategyParams
            param_specs = MovingAverageCrossover.param_specs

            def generate_signals(self, data):  # pragma: no cover - mai chiamata
                return data
    assert strategy_class("moving_average_crossover") is MovingAverageCrossover


def test_specs_must_match_the_dataclass_and_the_name_must_be_valid():
    with pytest.raises(TypeError, match="param_specs"):
        class _Missing(BaseStrategy):
            name = "missing_specs"
            params_class = StrategyParams
            param_specs = MovingAverageCrossover.param_specs[:1]

            def generate_signals(self, data):  # pragma: no cover
                return data
    with pytest.raises(TypeError, match="param_specs"):
        class _Swapped(BaseStrategy):
            name = "swapped_specs"
            params_class = StrategyParams
            param_specs = MovingAverageCrossover.param_specs[::-1]

            def generate_signals(self, data):  # pragma: no cover
                return data
    with pytest.raises(TypeError, match="nome"):
        class _BadName(BaseStrategy):
            name = "Bad-Name"
            params_class = StrategyParams
            param_specs = MovingAverageCrossover.param_specs

            def generate_signals(self, data):  # pragma: no cover
                return data
    assert strategy_names() == NAMES


def test_two_strategies_cannot_share_the_params_class(monkeypatch):
    # Con la stessa dataclass `strategy_from_params` farebbe girare FastMA come le medie mobili (o il
    # contrario), senza avvisi: errore all'import. Registro copiato: ripulito dopo il test in ogni caso.
    monkeypatch.setattr(quant_model, "_REGISTRY", dict(quant_model._REGISTRY))
    with pytest.raises(TypeError, match=r"^tests\.test_strategy_registry\.test_two_strategies_cannot_share_the_"
                                        r"params_class\.<locals>\.FastMA: StrategyParams è già la dataclass dei "
                                        r"parametri di strategy\.quant_model\.MovingAverageCrossover "
                                        r"\('moving_average_crossover'\): ogni strategia ha la sua dataclass dei "
                                        r"parametri$"):
        class FastMA(MovingAverageCrossover):
            name = "fast_ma"
            params_class = StrategyParams
            param_specs = MovingAverageCrossover.param_specs
    assert quant_model.strategy_names() == NAMES
    assert type(quant_model.strategy_from_params(StrategyParams())) is MovingAverageCrossover
    # Una sottoclasse con la sua dataclass si registra; il reload della stessa classe resta permesso.
    @dataclasses.dataclass
    class FastParams(StrategyParams):
        pass

    class FastMA2(MovingAverageCrossover):
        name = "fast_ma"
        params_class = FastParams
        param_specs = MovingAverageCrossover.param_specs

    assert quant_model.strategy_names() == (*NAMES, "fast_ma")
    assert type(quant_model.strategy_from_params(FastParams())) is FastMA2
    assert type(quant_model.strategy_from_params(StrategyParams())) is MovingAverageCrossover


def test_same_module_and_qualname_replaces(monkeypatch):
    # Un reload del modulo (Pyodide, test) ricrea la classe con lo stesso nome qualificato: non è un duplicato.
    monkeypatch.setattr(quant_model, "_REGISTRY", dict(quant_model._REGISTRY))

    class Again(RsiMacdFuzzy):
        __module__ = "strategy.rsi_macd"
        __qualname__ = "RsiMacdFuzzy"
        params_class = RsiMacdParams
        param_specs = RsiMacdFuzzy.param_specs

    assert quant_model.strategy_class("rsi_macd_fuzzy") is Again
    assert quant_model.strategy_names() == NAMES


def test_common_fields_and_specs():
    assert COMMON_PARAM_FIELDS == ("initial_capital", "fee_bps", "risk_free_rate", "execution", "slippage_bps",
                                   "position_size_pct", "stop_loss_pct", "take_profit_pct", "trailing_pct")
    for cls in (MovingAverageCrossover, RsiMacdFuzzy):
        names = [f.name for f in dataclasses.fields(cls.params_class)]
        assert [s.name for s in cls.param_specs] == [n for n in names if n not in COMMON_PARAM_FIELDS]
        assert set(COMMON_PARAM_FIELDS) <= set(names)
        assert cls.label and cls.description
    ma = MovingAverageCrossover
    assert ma.label == "Incrocio di medie mobili (SMA)"
    assert ma.param_specs == (ParamSpec("short_window", "SMA breve", "int", 1, 400),
                              ParamSpec("long_window", "SMA lunga", "int", 2, 500))
    assert RsiMacdFuzzy.label == "RSI + MACD + stocastico (regole fuzzy)"
    got = [(s.name, s.kind, s.lo, s.hi, s.lo_open, s.hi_open, s.label) for s in RsiMacdFuzzy.param_specs]
    assert got == RSI_SPECS
    assert strategy_specific_fields("moving_average_crossover") == ("short_window", "long_window")
    assert strategy_specific_fields("rsi_macd_fuzzy") == RSI_FIELDS
    assert all_strategy_fields() == frozenset(("short_window", "long_window") + RSI_FIELDS)


# ------------------------------------------------------------------ 2. make_strategy e strategy_from_params
def test_unknown_name_text():
    choices = list(NAMES)
    with pytest.raises(ValueError) as exc:
        make_strategy("xyz")
    assert str(exc.value) == f"strategy deve essere uno di {choices}, ricevuto 'xyz'"
    assert str(exc.value) == STRATEGY_CHOICE_TEXT.format(choices=choices, received="'xyz'")
    with pytest.raises(ValueError) as exc:
        strategy_class("x" * 50)
    assert str(exc.value) == f"strategy deve essere uno di {choices}, ricevuto '{'x' * 40}…'"
    with pytest.raises(ValueError, match="ricevuto None"):
        strategy_class(None)


def test_unknown_field_text():
    with pytest.raises(ValueError) as exc:
        make_strategy("rsi_macd_fuzzy", {"short_window": 10, "rsi_window": 7})
    allowed = sorted(RSI_FIELDS)
    assert str(exc.value) == f"parametri sconosciuti per rsi_macd_fuzzy: ['short_window']; ammessi: {allowed}"
    assert str(exc.value) == STRATEGY_FIELDS_TEXT.format(strategy="rsi_macd_fuzzy", unknown=["short_window"],
                                                         allowed=allowed)
    with pytest.raises(ValueError) as exc:
        make_strategy("moving_average_crossover", {"sigma": 2, "rsi_window": 7})
    assert str(exc.value) == ("parametri sconosciuti per moving_average_crossover: ['rsi_window', 'sigma']; "
                              "ammessi: ['long_window', 'short_window']")


def test_dataclass_errors_pass_through():
    with pytest.raises(ValueError, match="^macd_fast deve essere minore di macd_slow.$"):
        make_strategy("rsi_macd_fuzzy", {"macd_fast": 30, "macd_slow": 26})
    with pytest.raises(ValueError, match="^short_window deve essere strettamente minore di long_window.$"):
        make_strategy("moving_average_crossover", {"short_window": 50, "long_window": 50})


def test_make_strategy_equals_direct_construction(data):
    via = make_strategy("rsi_macd_fuzzy", {"rsi_window": 7})
    direct = RsiMacdFuzzy(RsiMacdParams(rsi_window=7))
    assert type(via) is RsiMacdFuzzy and via.params == direct.params
    pd.testing.assert_frame_equal(via.generate_signals(data), direct.generate_signals(data))
    ma = make_strategy("moving_average_crossover", {"short_window": 10, "long_window": 30, "fee_bps": 2})
    assert type(ma) is MovingAverageCrossover and ma.params == StrategyParams(10, 30, fee_bps=2)
    assert make_strategy("moving_average_crossover").params == StrategyParams()
    assert make_strategy("rsi_macd_fuzzy", None).params == RsiMacdParams()


def test_strategy_from_params():
    assert type(strategy_from_params(StrategyParams())) is MovingAverageCrossover
    assert type(strategy_from_params(RsiMacdParams(rsi_window=9))) is RsiMacdFuzzy
    assert strategy_from_params(RsiMacdParams(rsi_window=9)).params.rsi_window == 9

    @dataclasses.dataclass
    class Other(StrategyParams):        # sottoclasse: non è il params_class esatto
        pass

    for bad in (Other(), object(), None):
        with pytest.raises(ValueError, match="nessuna strategia"):
            strategy_from_params(bad)


# ------------------------------------------------------------------ 3. Look-ahead per ogni strategia del registro
@pytest.mark.parametrize("name", NAMES)
def test_every_registered_strategy_has_no_lookahead(name, data):
    assert_no_lookahead(make_strategy(name), data)


@pytest.mark.parametrize("name", NAMES)
def test_backtest_position_uses_previous_signal(name, data):
    strat = make_strategy(name, {"fee_bps": 0})
    res = strat.backtest(data)
    sig = res.signals
    held = sig["signal"].shift(1).fillna(0).astype(int)
    warm = strat.warmup_bars()
    assert (sig["in_market"].iloc[warm:] == held.iloc[warm:]).all()


# ------------------------------------------------------------------ 10. Bot: STRATEGY e STRATEGY_PARAMS
BOT_STRATEGY_ENV = ("STRATEGY", "STRATEGY_PARAMS")


@pytest.fixture
def clean_env(monkeypatch):
    for name in BOT_STRATEGY_ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_settings_defaults_change_nothing(clean_env):
    from config import Settings
    from core.engine import TradingEngine

    cfg = Settings()
    assert cfg.strategy == "moving_average_crossover" and cfg.strategy_params == {}
    engine = TradingEngine(cfg)
    assert type(engine.strategy) is MovingAverageCrossover
    today = StrategyParams(short_window=cfg.short_window, long_window=cfg.long_window,
                           initial_capital=cfg.initial_capital, fee_bps=cfg.fee_bps, slippage_bps=cfg.slippage_bps)
    assert dataclasses.asdict(engine.strategy.params) == dataclasses.asdict(today)
    assert engine.status()["strategy"] == "moving_average_crossover"


def test_settings_read_strategy_and_params(clean_env):
    from config import Settings
    from core.engine import TradingEngine, strategy_from_settings

    clean_env.setenv("STRATEGY", "  RSI_MACD_fuzzy ")
    clean_env.setenv("STRATEGY_PARAMS", '{"rsi_window": 7, "threshold": 0.05}')
    cfg = Settings()
    assert cfg.strategy == "rsi_macd_fuzzy" and cfg.strategy_params == {"rsi_window": 7, "threshold": 0.05}
    strat = strategy_from_settings(cfg)
    assert type(strat) is RsiMacdFuzzy
    assert strat.params == RsiMacdParams(rsi_window=7, threshold=0.05, initial_capital=cfg.initial_capital,
                                         fee_bps=cfg.fee_bps, slippage_bps=cfg.slippage_bps)
    engine = TradingEngine(cfg)
    assert type(engine.strategy) is RsiMacdFuzzy and engine.strategy.params == strat.params
    st = engine.status()
    assert st["strategy"] == "rsi_macd_fuzzy" and st["strategy_params"]["rsi_window"] == 7
    assert st["params"]["short_window"] is None
    # Un dict (replace nei test) vale come il JSON; vuota = parametri predefiniti.
    cfg2 = replace(Settings(), strategy="rsi_macd_fuzzy", strategy_params={"sigma": 2.0})
    assert cfg2.strategy_params == {"sigma": 2.0} and strategy_from_settings(cfg2).params.sigma == 2.0
    clean_env.setenv("STRATEGY_PARAMS", "  ")
    assert Settings().strategy_params == {}
    clean_env.setenv("STRATEGY", "")
    assert Settings().strategy == "moving_average_crossover"


def test_config_does_not_import_strategy_with_defaults(clean_env):
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    code = ("import sys\nimport config\n"
            "assert not [m for m in sys.modules if m == 'strategy' or m.startswith('strategy.')], "
            "[m for m in sys.modules if m.startswith('strategy')]\nprint('ok')\n")
    env = {k: v for k, v in __import__("os").environ.items() if k not in BOT_STRATEGY_ENV}
    r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr


@pytest.mark.parametrize(("env", "text"), [
    ({"STRATEGY": "xyz"},
     "STRATEGY deve essere uno di ['moving_average_crossover', 'rsi_macd_fuzzy'] (vuota = moving_average_crossover), "
     "ricevuto 'xyz'"),
    ({"STRATEGY": "rsi_macd_fuzzy", "STRATEGY_PARAMS": "rsi_window=7"},
     "STRATEGY_PARAMS deve essere un oggetto JSON (vuota = parametri predefiniti), ricevuto 'rsi_window=7'"),
    ({"STRATEGY": "rsi_macd_fuzzy", "STRATEGY_PARAMS": "[7]"},
     "STRATEGY_PARAMS deve essere un oggetto JSON (vuota = parametri predefiniti), ricevuto '[7]'"),
    ({"STRATEGY_PARAMS": '{"short_window": 10}'},
     "STRATEGY_PARAMS: per moving_average_crossover le finestre si impostano con SHORT_WINDOW e LONG_WINDOW"),
    ({"STRATEGY": "rsi_macd_fuzzy", "STRATEGY_PARAMS": '{"short_window": 10}'},
     "STRATEGY_PARAMS: parametri sconosciuti per rsi_macd_fuzzy: ['short_window']; ammessi: "
     + str(sorted(RSI_FIELDS))),
    ({"STRATEGY": "rsi_macd_fuzzy", "STRATEGY_PARAMS": '{"fee_bps": 10}'},
     "STRATEGY_PARAMS: parametri sconosciuti per rsi_macd_fuzzy: ['fee_bps']; ammessi: " + str(sorted(RSI_FIELDS))),
    ({"STRATEGY": "rsi_macd_fuzzy", "STRATEGY_PARAMS": '{"rsi_window": 1}'},
     "STRATEGY_PARAMS: rsi_window deve essere tra 2 (compreso) e 200 (compreso), ricevuto 1"),
    ({"STRATEGY": "rsi_macd_fuzzy", "STRATEGY_PARAMS": '{"rsi_window": 7.5}'},
     "STRATEGY_PARAMS: rsi_window deve essere un intero, ricevuto 7.5"),
    ({"STRATEGY": "rsi_macd_fuzzy", "STRATEGY_PARAMS": '{"rsi_window": "7"}'},
     "STRATEGY_PARAMS: rsi_window deve essere un intero, ricevuto '7'"),
    ({"STRATEGY": "rsi_macd_fuzzy", "STRATEGY_PARAMS": '{"rsi_window": true}'},
     "STRATEGY_PARAMS: rsi_window deve essere un intero, ricevuto True"),
    ({"STRATEGY": "rsi_macd_fuzzy", "STRATEGY_PARAMS": '{"sigma": false}'},
     "STRATEGY_PARAMS: sigma deve essere un numero"),
    ({"STRATEGY": "rsi_macd_fuzzy", "STRATEGY_PARAMS": '{"sigma": 0}'},
     "STRATEGY_PARAMS: sigma deve essere tra 0 (escluso) e 10 (compreso), ricevuto 0"),
    ({"STRATEGY": "rsi_macd_fuzzy", "STRATEGY_PARAMS": '{"macd_fast": 30, "macd_slow": 26}'},
     "STRATEGY_PARAMS: macd_fast deve essere minore di macd_slow."),
])
def test_settings_errors(clean_env, env, text):
    from config import Settings

    for k, v in env.items():
        clean_env.setenv(k, v)
    with pytest.raises(ValueError) as exc:
        Settings()
    assert str(exc.value) == text


_JSON_TEXT = "STRATEGY_PARAMS deve essere un oggetto JSON (vuota = parametri predefiniti), ricevuto "
_RSI_RANGE = "STRATEGY_PARAMS: rsi_window deve essere tra 2 (compreso) e 200 (compreso), ricevuto "
_SIGMA_RANGE = "STRATEGY_PARAMS: sigma deve essere tra 0 (escluso) e 10 (compreso), ricevuto "
_RSI_INT = "STRATEGY_PARAMS: rsi_window deve essere un intero, ricevuto "


@pytest.mark.parametrize(("raw", "text"), [
    # Intero JSON enorme in un campo float o int: testo dei limiti, valore troncato (niente OverflowError).
    ('{"sigma": ' + "9" * 400 + "}", _SIGMA_RANGE + "'" + "9" * 40 + "…'"),
    ('{"sigma": -' + "9" * 400 + "}", _SIGMA_RANGE + "'-" + "9" * 39 + "…'"),
    ('{"rsi_window": ' + "9" * 400 + "}", _RSI_RANGE + "'" + "9" * 40 + "…'"),
    ('{"rsi_window": 1e308}', _RSI_RANGE + "1e+308"),
    ('{"sigma": 1e999}', _SIGMA_RANGE + "inf"),
    # Oltre 4300 cifre Python non converte l'intero: per json è un JSON non valido (testo di sempre).
    ('{"rsi_window": ' + "9" * 5000 + "}", _JSON_TEXT + "'" + '{"rsi_window": ' + "9" * 25 + "…'"),
    # JSON annidato molto profondo (RecursionError) o lunghissimo: il testo di sempre, troncato.
    ("[" * 100_000 + "]" * 100_000, _JSON_TEXT + "'" + "[" * 40 + "…'"),
    ('{"rsi_window": [' + "[" * 100_000 + "]" * 100_000 + "]}",
     _JSON_TEXT + "'" + '{"rsi_window": ' + "[" * 25 + "…'"),
    ("x" * 1000, _JSON_TEXT + "'" + "x" * 40 + "…'"),
    # Valori lunghissimi ma leggibili da json: repr troncato. 100 livelli (repr di 200 caratteri, oltre i 40)
    # bastano e restano lontani dal limite di ricorsione di Python 3.10/3.11.
    ('{"rsi_window": ' + "[" * 100 + "]" * 100 + "}", _RSI_INT + "[" * 40 + "…"),
    ('{"rsi_window": "' + "7" * 10_000 + '"}', _RSI_INT + "'" + "7" * 40 + "…'"),
    ('{"rsi_window": [' + ",".join(["1"] * 5000) + "]}", _RSI_INT + "[" + "1, " * 13 + "…"),
    ('{"' + "k" * 10_000 + '": 1}', "STRATEGY_PARAMS: parametri sconosciuti per rsi_macd_fuzzy: ['" + "k" * 40
     + "…']; ammessi: " + str(sorted(RSI_FIELDS))),
], ids=["sigma-huge-int", "sigma-huge-negative", "rsi-huge-int", "rsi-1e308", "sigma-inf", "int-over-4300-digits",
        "deep-array", "deep-value", "long-text", "nested-value", "long-string", "long-list", "long-key"])
def test_settings_errors_on_extreme_json(clean_env, raw, text):
    from config import Settings

    clean_env.setenv("STRATEGY", "rsi_macd_fuzzy")
    clean_env.setenv("STRATEGY_PARAMS", raw)
    with pytest.raises(ValueError) as exc:
        Settings()
    assert str(exc.value) == text


def test_long_strategy_name_is_truncated(clean_env):
    from config import Settings

    clean_env.setenv("STRATEGY", "z" * 5000)
    with pytest.raises(ValueError) as exc:
        Settings()
    assert str(exc.value) == ("STRATEGY deve essere uno di ['moving_average_crossover', 'rsi_macd_fuzzy'] (vuota = "
                              "moving_average_crossover), ricevuto '" + "z" * 40 + "…'")


@pytest.mark.parametrize("forming", ["after_buy", "buy"])
def test_bot_rsi_ignores_the_candle_still_forming(clean_env, monkeypatch, forming):
    # Ultima candela oraria ancora in formazione (come test_volatility_sizer) con STRATEGY=rsi_macd_fuzzy:
    # - "after_buy": la candela chiusa è quella in cui RSI/MACD compra; la candela aperta, se usata, direbbe
    #   «posizione 0» (HOLD): il bot compra, deciso sulla candela chiusa;
    # - "buy": la candela aperta è quella che, a candela finita, comprerebbe: oggi il bot non fa nulla.
    # Il segnale è sempre quello dell'ultima candela chiusa; il prezzo dell'ordine è quello del ciclo.
    import utils.data_fetcher as df_mod
    from config import Settings
    from core.engine import TradingEngine
    from core.pipeline import NoRisk
    from execution.broker import PaperBroker
    from tests.test_volatility_sizer import _Fetcher

    monkeypatch.setattr(df_mod, "utc_now", lambda: pd.Timestamp("2026-12-10 23:59:59"))   # serie fissa
    clean_env.setenv("STRATEGY", "rsi_macd_fuzzy")
    clean_env.setenv("STRATEGY_PARAMS", '{"rsi_window": 7}')
    full = generate_mock_ohlcv("X", "60d", "1h")
    strat = RsiMacdFuzzy(RsiMacdParams(rsi_window=7))
    pos = strat.generate_signals(full)["position"]
    k = next(i for i in range(strat.warmup_bars() + 50, len(full) - 1) if pos.iloc[i] == 1)   # candela del BUY
    data = full.iloc[:k + 2] if forming == "after_buy" else full.iloc[:k + 1]
    closed_pos = int(strat.generate_signals(data.iloc[:-1])["position"].iloc[-1])
    open_pos = int(strat.generate_signals(data)["position"].iloc[-1])
    assert (closed_pos, open_pos) == ((1, 0) if forming == "after_buy" else (0, 1))   # le due candele dissentono
    cfg = replace(Settings(), data_source="mock", symbol="X", data_interval="1h", data_period="60d",
                  fee_bps=0.0, slippage_bps=0.0, position_size_pct=100.0, trade_quantity=0.0)
    clock = {"now": data.index[-1] + pd.Timedelta(minutes=30)}               # ultima candela in formazione
    broker = PaperBroker(initial_cash=10_000.0, fee_bps=0.0)
    eng = TradingEngine(cfg, fetcher=_Fetcher(data, lambda: clock["now"]), broker=broker, risk=NoRisk(),
                        clock=lambda: clock["now"])
    assert type(eng.strategy) is RsiMacdFuzzy and eng.strategy.params.rsi_window == 7
    signal = eng.run_cycle()
    assert signal["timestamp"] == data.index[-2].isoformat()
    assert signal["signal_bar_close"] == round(float(data["close"].iloc[-2]), 4)
    if forming == "after_buy":
        assert signal["signal"] == 1 and signal["action"] == "BUY", signal
        # Eseguito al prezzo del ciclo (l'ultimo disponibile), come per le medie mobili.
        assert [(o.side, o.price) for o in broker.orders] == [("BUY", pytest.approx(float(data["close"].iloc[-1])))]
    else:
        assert signal["signal"] == 0 and signal["action"] == "HOLD", signal
        assert broker.orders == []


def test_bot_logs_the_strategy_at_start(clean_env, caplog):
    import asyncio
    import logging

    from config import Settings
    from core.engine import TradingEngine
    from core.pipeline import NoRisk

    clean_env.setenv("STRATEGY", "rsi_macd_fuzzy")
    clean_env.setenv("STRATEGY_PARAMS", '{"rsi_window": 7}')
    cfg = replace(Settings(), data_source="mock", symbol="SPY", data_interval="1d", data_period="1y")
    eng = TradingEngine(cfg, risk=NoRisk())

    async def run():
        await eng.start()
        await asyncio.sleep(0)
        await eng.stop()

    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Strategia del bot")]
    p = RsiMacdParams(rsi_window=7)
    want = "Strategia del bot: 'rsi_macd_fuzzy', parametri " + ", ".join(
        f"{f}={getattr(p, f)!r}" for f in RSI_FIELDS)
    assert lines == [want]
    assert "rsi_window=7, macd_fast=12" in want and "sigma=1.0" in want
    default = TradingEngine(replace(cfg, strategy="moving_average_crossover", strategy_params={}), risk=NoRisk())
    assert default.strategy_summary() == ("moving_average_crossover", {"short_window": cfg.short_window,
                                                                       "long_window": cfg.long_window})


def test_json_integers_are_accepted_for_floats_and_x_0_for_ints(clean_env):
    from config import Settings

    clean_env.setenv("STRATEGY", "rsi_macd_fuzzy")
    clean_env.setenv("STRATEGY_PARAMS", '{"rsi_window": 7.0, "sigma": 2, "threshold": 0}')
    cfg = Settings()
    assert cfg.strategy_params == {"rsi_window": 7, "sigma": 2.0, "threshold": 0.0}
    assert type(cfg.strategy_params["rsi_window"]) is int and type(cfg.strategy_params["sigma"]) is float


def test_bot_runs_the_configured_strategy_like_the_event_backtest(clean_env):
    # Il bot su dati giornalieri esegue al close dell'ultima candela chiusa con il segnale fino a lì: è il
    # backtest a eventi con execution="close" e strict=True (come test_event_driven.py per le medie mobili),
    # qui con la strategia scelta da STRATEGY/STRATEGY_PARAMS e senza passare `strategy=` al motore.
    from backtest.event_driven import run_event_backtest
    from config import Settings
    from core.engine import TradingEngine
    from core.pipeline import NoRisk
    from execution.broker import PaperBroker
    from tests.test_event_driven import _ReplayFetcher

    data = generate_mock_ohlcv("SPY", "1y", "1d")
    cfg = replace(Settings(), symbol="SPY", data_source="mock", data_interval="1d", data_period="1y",
                  initial_capital=10_000.0, fee_bps=5.0, slippage_bps=5.0, position_size_pct=100.0,
                  trade_quantity=0.0, strategy="rsi_macd_fuzzy", strategy_params={"rsi_window": 7})
    now = {"t": data.index[0]}
    fetcher = _ReplayFetcher(data, clock=lambda: now["t"])
    broker = PaperBroker(initial_cash=10_000.0, fee_bps=5, slippage_bps=5)
    engine = TradingEngine(cfg, fetcher=fetcher, broker=broker, risk=NoRisk(), clock=lambda: now["t"])
    assert type(engine.strategy) is RsiMacdFuzzy and engine.strategy.params.rsi_window == 7
    twin = RsiMacdFuzzy(replace(engine.strategy.params, execution="close"))
    ev = run_event_backtest(twin, data, symbol="SPY", strict=True, position_size_pct=100.0, trade_quantity=0.0)
    t0 = twin.warmup_bars()
    assert engine.bars_needed == t0 + 1 == ev.metrics["signal_min_bars"]
    bot_equity, bot_bars = [], []
    for t in range(t0, len(data)):
        bot_equity.append(broker.cash + broker.get_position("SPY") * float(data["close"].iloc[t]))
        fetcher.t = t
        now["t"] = data.index[t] + pd.Timedelta(days=1, minutes=2)
        sent = len(broker.orders)
        signal = engine.run_cycle()
        bot_bars += [data.index[t]] * (len(broker.orders) - sent)
        # Ultima candela chiusa, mai quella in formazione.
        assert signal["timestamp"] == data.index[t].isoformat() and signal["orders_blocked"] is None, signal
    np.testing.assert_allclose(ev.equity_curve.to_numpy(), bot_equity, rtol=0, atol=1e-9)
    bot = list(broker.orders)
    executed_last = len(bot) > len(ev.trades)
    assert ev.metrics["pending_order"] == (bot[-1].side if executed_last else None)
    bot = bot[:len(ev.trades)]
    assert len(bot) >= 4
    assert bot_bars[:len(bot)] == list(ev.trades.index)
    assert [o.side for o in bot] == ev.trades["side"].tolist()
    assert [o.price for o in bot] == ev.trades["price"].tolist()
    assert [o.quantity for o in bot] == ev.trades["quantity"].tolist()


def test_bot_signal_key_changes_with_the_strategy(clean_env):
    # Cambiare STRATEGY tra due avvii: la chiave del segnale salvato non coincide, quindi niente riuso.
    from config import Settings
    from core.engine import TradingEngine
    from core.pipeline import NoRisk
    from tests.test_event_driven import _ReplayFetcher
    from utils.data_fetcher import DataInfo

    data = generate_mock_ohlcv("SPY", "1y", "1d")
    base = replace(Settings(), symbol="SPY", data_source="mock", data_interval="1d", data_period="1y")
    t = len(data) - 1
    info = DataInfo(symbol="SPY", interval="1d", requested_source="mock", source="mock", rows=t + 1,
                    last_bar=data.index[t].isoformat(), fetched_at=0.0)
    keys = []
    for cfg in (base, replace(base, strategy="rsi_macd_fuzzy", strategy_params={"rsi_window": 7})):
        engine = TradingEngine(cfg, fetcher=_ReplayFetcher(data, clock=lambda: data.index[-1]), risk=NoRisk())
        keys.append(json.dumps(engine._signal_key(data, info), sort_keys=True))
    assert keys[0] != keys[1]
    assert '"strategy": "rsi_macd_fuzzy"' in keys[1] and '"strategy": "moving_average_crossover"' in keys[0]


def test_config_default_name_matches_the_registry():
    import config

    assert config._DEFAULT_STRATEGY == DEFAULT_STRATEGY
