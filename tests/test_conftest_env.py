"""
`tests/conftest.py` spegne protezioni e archivio anche se lo sviluppatore ha un `.env` con
RISK_* o STATE_DB_PATH: `load_dotenv()` di config.py non sovrascrive una variabile già impostata,
quindi conftest le imposta vuote (vuoto = spento) invece di toglierle. Si prova con un `.env`
temporaneo, senza toccare quello vero.
"""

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
