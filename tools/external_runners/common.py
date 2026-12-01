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
4 errore (configurazione illeggibile, dati incompleti, eccezione del motore). Con 3 e
4 il JSON contiene `error` e `message`, mai un traceback.

Il confronto richiede OHLC completi: un open, high, low o close mancante o non
finito è un errore (QTS ripiega sul close precedente se manca l'open, i motori no,
quindi il confronto non sarebbe alla pari).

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
    job = Job(engine=engine, csv=csv, config={}, out=out)
    try:
        job.config = json.loads(config.read_text(encoding="utf-8"))
        job.config["mode"], job.config["start_index"], job.config["fee"], job.config["initial_capital"]
    except Exception as exc:  # noqa: BLE001 - qualunque problema va nel JSON, senza traceback
        fail(job, "runner_error", f"configurazione illeggibile ({config}): {exc!r}")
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


def run(job: Job, work) -> int:
    """Esegue `work(job)`: un'eccezione qualsiasi diventa `runner_error` nel JSON e il codice 4."""
    try:
        return work(job)
    except Exception as exc:  # noqa: BLE001
        fail(job, "runner_error", repr(exc))


def exact_float(value) -> float:
    """Testo del CSV -> float esatto (NaN per celle vuote o testo non numerico)."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("nan")


def load_frame(job: Job):
    """
    Il CSV come DataFrame con indice di date; l'ora originale resta nella colonna `time`.

    I prezzi devono tornare identici, bit per bit, a quelli di QTS. Il parser dei numeri di
    pandas non lo garantisce in ogni versione (pandas 2 senza `float_precision="round_trip"` e
    pandas 3.0 sbagliano l'ultima cifra; in 3.1 quell'opzione è deprecata): open, high, low e
    close si leggono come testo e si convertono con `float()` di Python, che è esatto ovunque.
    Una cella vuota diventa NaN e la rifiuta il controllo degli OHLC qui sotto.
    """
    pd = require(job, "pandas")
    as_text = {"time": str, **{c: str for c in ("open", "high", "low", "close")}}
    frame = pd.read_csv(job.csv, dtype=as_text)
    for column in ("open", "high", "low", "close"):
        if column in frame.columns:
            frame[column] = [exact_float(v) for v in frame[column]]
    missing = [c for c in ("time", *PRICE_COLUMNS) if c not in frame.columns]
    if job.mode == "signal_column" and job.config.get("signal_column") not in frame.columns:
        missing.append(str(job.config.get("signal_column")))
    if missing:
        fail(job, "runner_error", f"colonne mancanti nel CSV: {', '.join(missing)}")
    ohlc = frame[["open", "high", "low", "close"]].apply(pd.to_numeric, errors="coerce")
    bad = ~(ohlc.notna() & ohlc.abs().lt(float("inf")))
    if bad.any().any():
        detail = ", ".join(f"{col} {int(n)} barre (la prima alla riga {int(bad[col].to_numpy().argmax())})"
                           for col, n in bad.sum().items() if n)
        fail(job, "runner_error", f"OHLC incompleti: valori mancanti o non finiti in {detail}. "
                                  "Il confronto richiede OHLC completi.")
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
