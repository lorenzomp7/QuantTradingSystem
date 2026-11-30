"""
tools/external_runners/common.py
================================
Parti comuni ai runner dei motori esterni (codice di QTS, scritto da zero).

Un runner si lancia in un sottoprocesso, con il Python dell'ambiente separato
in cui sono installate le librerie di `requirements-compare.txt`:

    python <motore>_runner.py dati.csv config.json risultato.json

* `dati.csv`: colonne time, open, high, low, close, volume (più l'eventuale
  colonna dei segnali); `time` è testo e torna identico nei trade.
* `config.json`: quello di `tools.compare_external.runner_config`.
* `risultato.json`: `trades` [{time, side, price, size, bar}], `equity` (una
  voce per barra da `start_index`), `final_equity`, `pending_order`.

Codici d'uscita: 0 risultato scritto, 2 uso sbagliato, 3 libreria mancante,
4 errore del motore. Con 3 e 4 il JSON contiene `error` e `message`.

Questo file non importa le librerie esterne e usa solo la libreria standard
finché non serve pandas (che arriva con Backtesting.py).
"""

from __future__ import annotations

import importlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path

EXIT_USAGE, EXIT_MISSING, EXIT_ERROR = 2, 3, 4
MODES = ("sma", "buy_and_hold", "signal_column")
PRICE_COLUMNS = ("open", "high", "low", "close", "volume")


@dataclass
class Job:
    engine: str
    csv: Path
    config: dict
    out: Path

    @property
    def mode(self) -> str:
        return self.config["mode"]

    @property
    def start_index(self) -> int:
        return int(self.config["start_index"])

    @property
    def fee(self) -> float:
        return float(self.config["fee"])

    @property
    def cash(self) -> float:
        return float(self.config["initial_capital"])


def parse_args(engine: str, argv: list[str]) -> Job:
    """Legge gli argomenti; con un uso sbagliato esce con 2 prima di importare qualunque libreria."""
    if len(argv) != 3:
        print(f"uso: python {engine}_runner.py dati.csv config.json risultato.json", file=sys.stderr)
        raise SystemExit(EXIT_USAGE)
    csv, config, out = (Path(a) for a in argv)
    job = Job(engine=engine, csv=csv, config=json.loads(config.read_text(encoding="utf-8")), out=out)
    if job.mode not in MODES:
        fail(job, "runner_error", f"mode non valido: {job.mode!r} (ammessi: {', '.join(MODES)})")
    if job.config.get("execution", "next_open") != "next_open" or float(job.config.get("slippage", 0.0)) != 0.0:
        fail(job, "runner_error", "il runner esegue solo next_open con slippage 0")
    return job


def write(job: Job, payload: dict) -> None:
    job.out.write_text(json.dumps({"engine": job.engine, **payload}, indent=1), encoding="utf-8")


def fail(job: Job, error: str, message: str, code: int = EXIT_ERROR, **extra) -> None:
    """Scrive l'errore nel JSON (niente traceback) ed esce."""
    write(job, {"error": error, "message": message, **extra})
    print(f"{job.engine}_runner: {message}", file=sys.stderr)
    raise SystemExit(code)


def require(job: Job, module: str):
    """Importa una libreria dell'ambiente separato; se manca lo dice nel JSON ed esce con 3."""
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        fail(job, "missing_library", f"{module} non importabile: {exc}", code=EXIT_MISSING, library=module)


def load_frame(job: Job):
    """Il CSV come DataFrame con indice di date; l'ora originale resta in `time_text` per i trade."""
    pd = require(job, "pandas")
    frame = pd.read_csv(job.csv, dtype={"time": str}, float_precision="round_trip")   # prezzi identici a QTS
    missing = [c for c in ("time", *PRICE_COLUMNS) if c not in frame.columns]
    if job.mode == "signal_column" and job.config.get("signal_column") not in frame.columns:
        missing.append(str(job.config.get("signal_column")))
    if missing:
        fail(job, "runner_error", f"colonne mancanti nel CSV: {', '.join(missing)}")
    if not 0 <= job.start_index < len(frame):
        fail(job, "runner_error", f"start_index {job.start_index} fuori dalla serie ({len(frame)} barre)")
    frame.index = pd.DatetimeIndex(pd.to_datetime(frame["time"]), name="date")
    return frame


def target_from_column(job: Job, frame) -> list[int]:
    """Posizione voluta al close di ogni barra (0 o 1) per le modalità senza indicatori."""
    if job.mode == "buy_and_hold":
        return [1] * len(frame)
    return [int(v) for v in frame[job.config["signal_column"]]]


def finish(job: Job, version: str, frame, trades: list[dict], equity: list[float], pending: str | None) -> None:
    """Controlli comuni e scrittura del risultato: curva da `start_index`, trade in ordine di barra."""
    if len(equity) != len(frame):
        fail(job, "runner_error", f"curva di {len(equity)} punti per {len(frame)} barre")
    times = list(frame["time"])
    trades = sorted(trades, key=lambda t: t["bar"])
    for t in trades:
        t["time"] = times[t["bar"]]
    curve = [float(v) for v in equity[job.start_index:]]
    write(job, {"version": version, "mode": job.mode, "start_index": job.start_index, "trades": trades,
                "equity": curve, "final_equity": curve[-1], "pending_order": pending})
