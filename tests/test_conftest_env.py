"""
`tests/conftest.py` spegne protezioni e archivio anche se lo sviluppatore ha un `.env` con
RISK_* o STATE_DB_PATH: `load_dotenv()` di config.py non sovrascrive una variabile già impostata,
quindi conftest le imposta vuote (vuoto = spento) invece di toglierle. Si prova con un `.env`
temporaneo, senza toccare quello vero.

Lo stesso vale per la strategia del bot (STRATEGY, STRATEGY_PARAMS: vuote = moving_average_crossover)
e per la fonte dei dati: DATA_SOURCE è forzata a mock anche se è già esportata nella shell (yahoo
porterebbe i test in rete); i test che vogliono un'altra fonte la impostano con monkeypatch.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAMES = ("RISK_MAX_DRAWDOWN_PCT", "RISK_COOLDOWN_BARS", "RISK_STOP_LOSS_PCT", "STATE_DB_PATH")


def test_a_developer_env_file_cannot_turn_protections_on_in_the_tests(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("RISK_MAX_DRAWDOWN_PCT=10\nRISK_COOLDOWN_BARS=3\nRISK_STOP_LOSS_PCT=5\n"
                        f"STATE_DB_PATH={tmp_path / 'bot.db'}\n", encoding="utf-8")
    code = (
        "import os, runpy, sys; sys.path.insert(0, sys.argv[1])\n"
        "runpy.run_path(os.path.join(sys.argv[1], 'tests', 'conftest.py'))\n"
        "from dotenv import load_dotenv\n"
        "load_dotenv(sys.argv[2])\n"                     # come load_dotenv() di config.py con quel .env
        "from config import Settings\n"
        "s = Settings()\n"
        "print(s.risk_max_drawdown_pct, s.risk_cooldown_bars, s.risk_stop_loss_pct, repr(s.state_db_path))\n"
    )
    env = {k: v for k, v in __import__("os").environ.items() if k not in NAMES}
    out = subprocess.run([sys.executable, "-c", code, str(ROOT), str(env_file)], capture_output=True, text=True,
                         check=True, env=env, cwd=tmp_path).stdout.strip()
    assert out == "0.0 0 0.0 ''"
    assert not (tmp_path / "bot.db").exists()


def _settings_after_conftest(tmp_path, env_text, print_expr, **extra_env):
    """Carica conftest, poi un `.env` con env_text (come load_dotenv() di config.py) e stampa print_expr."""
    env_file = tmp_path / ".env"
    env_file.write_text(env_text, encoding="utf-8")
    code = (
        "import os, runpy, sys; sys.path.insert(0, sys.argv[1])\n"
        "runpy.run_path(os.path.join(sys.argv[1], 'tests', 'conftest.py'))\n"
        "from dotenv import load_dotenv\n"
        "load_dotenv(sys.argv[2])\n"
        "from config import Settings\n"
        "s = Settings()\n"
        f"print({print_expr})\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("STRATEGY", "STRATEGY_PARAMS", "DATA_SOURCE")}
    env.update(extra_env)
    return subprocess.run([sys.executable, "-c", code, str(ROOT), str(env_file)], capture_output=True, text=True,
                          check=True, env=env, cwd=tmp_path).stdout.strip()


def test_a_developer_env_file_cannot_change_the_bot_strategy_in_the_tests(tmp_path):
    # .env.example suggerisce STRATEGY=rsi_macd_fuzzy: con quel .env i test restano sulle medie mobili.
    out = _settings_after_conftest(tmp_path, 'STRATEGY=rsi_macd_fuzzy\nSTRATEGY_PARAMS={"rsi_window": 7}\n',
                                   "s.strategy, s.strategy_params")
    assert out == "moving_average_crossover {}"


def test_an_exported_strategy_cannot_change_the_bot_strategy_in_the_tests(tmp_path):
    out = _settings_after_conftest(tmp_path, "", "s.strategy, s.strategy_params",
                                   STRATEGY="rsi_macd_fuzzy", STRATEGY_PARAMS='{"rsi_window": 7}')
    assert out == "moving_average_crossover {}"


def test_data_source_is_mock_even_if_yahoo_is_exported_or_in_the_env_file(tmp_path):
    # Con setdefault un DATA_SOURCE=yahoo esportato vinceva e i test andavano su Yahoo (in rete).
    assert _settings_after_conftest(tmp_path, "", "s.data_source", DATA_SOURCE="yahoo") == "mock"
    assert _settings_after_conftest(tmp_path, "DATA_SOURCE=yahoo\n", "s.data_source", DATA_SOURCE="yahoo") == "mock"
    assert _settings_after_conftest(tmp_path, "DATA_SOURCE=yahoo\n", "s.data_source") == "mock"


def test_data_source_is_mock_in_this_test_session():
    # Il conftest di questa sessione l'ha forzata: vale qualunque sia l'ambiente di chi lancia i test.
    assert os.environ["DATA_SOURCE"] == "mock"


def test_bot_rules_file_is_off_even_if_exported_or_in_the_env_file(tmp_path):
    # Un BOT_RULES_FILE nel .env o nella shell non porta il file delle regole dentro i test.
    assert _settings_after_conftest(tmp_path, "BOT_RULES_FILE=config/bot.json\n", "s.rules_status()['file']",
                                    BOT_RULES_FILE="config/bot.json") == "None"
    assert _settings_after_conftest(tmp_path, "BOT_RULES_FILE=config/bot.json\n", "s.rules_status()['file']") == "None"
    assert os.environ["BOT_RULES_FILE"] == "off"
