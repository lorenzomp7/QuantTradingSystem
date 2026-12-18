"""Configurazione dei test: dati mock e API key note, nessuna chiamata di rete."""

import os
import sys
from pathlib import Path

# Forzata, non setdefault: un DATA_SOURCE=yahoo esportato nella shell porterebbe i test in rete. I test che
# vogliono un'altra fonte la impostano con monkeypatch.
os.environ["DATA_SOURCE"] = "mock"
# Come DATA_SOURCE: il file delle regole del bot (config/bot.json, voce 101) non entra nei test, qualunque sia
# l'ambiente di chi li lancia; i test delle regole lo impostano con monkeypatch.
os.environ["BOT_RULES_FILE"] = "off"
os.environ.setdefault("CONTROL_API_KEY", "test-key")
os.environ.setdefault("AUTO_START_BOT", "false")
os.environ.setdefault("LOOP_INTERVAL_SECONDS", "1")
# Protezioni, archivio (giro 4), staffetta di Render, blocco per la qualità delle candele (giro 5), archivio dei
# dati dei backtest (DATASET_DIR, giro 7), dimensionamento per volatilità (SIZER*, giro 9), filtro del consenso
# (RATING_FILTER, giro 9), strategia del bot (STRATEGY, STRATEGY_PARAMS, giro 10: vuote = moving_average_crossover
# con i parametri predefiniti) e uscite della strategia nel bot (STOP_LOSS_PCT, TAKE_PROFIT_PCT, TRAILING_PCT, giro 10):
# spenti nei test, qualunque sia l'ambiente di chi li lancia. Vuoti e non tolti: load_dotenv() di config.py non
# sovrascrive una variabile già impostata, mentre una variabile tolta tornerebbe dal .env dello sviluppatore (vuoto =
# spento). Con STANDBY_PRIMARY_URL impostata main.py creerebbe la staffetta, che sonda la VM in rete.
for _name in ("RISK_MAX_DRAWDOWN_PCT", "RISK_COOLDOWN_BARS", "RISK_STOP_LOSS_PCT", "STATE_DB_PATH", "STANDBY_PRIMARY_URL",
              "DATA_QUALITY_BLOCK", "RENDER", "ENTRY_AFTER_NEW_CROSS", "DATASET_DIR", "SIZER", "SIZER_RISK_PCT",
              "SIZER_ATR_MULT", "SIZER_ATR_WINDOW", "RATING_FILTER", "STRATEGY", "STRATEGY_PARAMS", "STOP_LOSS_PCT",
              "TAKE_PROFIT_PCT", "TRAILING_PCT"):
    os.environ[_name] = ""

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402

from strategy.quant_model import BaseStrategy  # noqa: E402

# Serie costruita a mano per i test dell'esecuzione (controllo a mano del punto 2 del Piano).
OPEN = [10, 10, 10, 11, 13, 12, 9, 9.5]
CLOSE = [10, 10, 11, 12, 12.5, 10, 9, 10]
SIGNAL = [0, 0, 1, 1, 0, 0, 1, 1]


class FixedSignal(BaseStrategy):
    """Strategia di prova: il segnale è già nella colonna `sig` dei dati."""

    name = "fixed_signal"

    def generate_signals(self, data: pd.DataFrame) -> pd.DataFrame:
        df = data.copy()
        df["signal"] = df["sig"].astype(int)
        df["position"] = df["signal"].diff().fillna(0).astype(int)
        return df
