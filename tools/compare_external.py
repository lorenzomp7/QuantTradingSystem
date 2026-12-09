"""
tools/compare_external.py
=========================
Confronta il backtest di QTS con motori indipendenti, sugli stessi dati,
commissioni, capitale e regole di esecuzione.

Motori: Vibe-Trading (`--engine vibe`, predefinito), Backtesting.py
(`--engine backtesting`) e Backtrader (`--engine backtrader`); `--engine all`
li esegue tutti e tre.

Codici d'uscita:
* 0  tutte le righe rientrano nelle tolleranze;
* 1  almeno una riga è «DIVERSO» (differenza vera tra QTS e un motore);
* 2  uso sbagliato (parametri non validi, Python del confronto inesistente:
     messaggio di argparse) oppure libreria del motore non installata;
* 3  errore che ha impedito un confronto (runner fallito, tempo scaduto,
     risultato illeggibile, OHLC incompleti, inizio non comune).
Con più motori e serie vince, nell'ordine, 1, poi 3, poi 2. Un motore che
fallisce non ferma gli altri. Con `--json` anche gli errori sono nel JSON
(`{"error", "message"}`), insieme a `exit_code`.

Backtesting.py e Backtrader
---------------------------
Licenze: Backtesting.py è AGPL-3.0, Backtrader GPLv3+. Sono solo strumenti di
prova: stanno in `requirements-compare.txt`, in un ambiente separato, e girano
in un sottoprocesso (`tools/external_runners/`). Non entrano in
`requirements.txt` né nel sito statico; l'immagine Docker contiene i runner e
`requirements-compare.txt` (il Dockerfile copia tutta la repo) ma non installa
né esegue le librerie.

    python3 -m venv ~/.venvs/qts-compare
    ~/.venvs/qts-compare/bin/pip install -r requirements-compare.txt
    python tools/compare_external.py --engine backtesting backtrader \
        --compare-python ~/.venvs/qts-compare/bin/python      # o QTS_COMPARE_PYTHON

Regole rese uguali:
* Dati: `generate_mock_ohlcv` così com'è (open diverso dal close precedente,
  così `next_open` è verificato davvero), due serie: 2 anni giornaliera e
  5 giorni a 5 minuti.
* Esecuzione: ordine deciso al close di t, eseguito all'open di t+1.
* Commissione `fee_bps / 10000` in ingresso e in uscita, slippage 0. QTS la
  applica in forma moltiplicativa (equity · (1 − c)), i due motori comprano
  liquidità / (open · (1 + c)) unità: differenza attesa dell'ordine di c² per
  ogni ingresso (2,5e-7 con 5 bps).
* Tutto investito a ogni ingresso.
* Inizio comune `start_index = long_window`: QTS con
  `backtest(start=data.index[long_window])`, i runner non operano prima. Il
  primo ordine possibile si esegue all'open di `start_index + 1`.
* Posizione aperta a fine serie: non si chiude, vale l'ultimo close senza
  commissione d'uscita. L'ordine nato sull'ultima barra non si esegue: deve
  coincidere con `pending_order` di QTS.
* Buy & Hold: non si usano le statistiche di benchmark dei motori; ogni runner
  ha la modalità `buy_and_hold` (compra all'open di `start_index + 1`, paga la
  commissione, non vende) confrontata con `benchmark_curve` di QTS.
* Tolleranze: numero, lato e data dei trade esatti; prezzo eseguito relativo
  <= 1e-9; max drawdown della curva corretta (vedi sotto) <= 0,1 punti, le
  curve partono dalla stessa barra.
  Equity: lo scarto noto c² per ingresso si toglie moltiplicando l'equity del
  motore per (1 − c²)^ingressi (1 ingresso per il Buy & Hold); equity finale,
  curva intera e Buy & Hold corretti devono coincidere entro 1e-6 relativo.
  Le righe grezze (`final_equity`, `buy_and_hold_final`, `max_drawdown_pct`)
  sono solo informative:
  con 50 bps e decine di ingressi superano lo 0,1% senza alcun errore, mentre
  lo 0,1% non vedrebbe una commissione sbagliata sul Buy & Hold.
* OHLC completi: un valore mancante o non finito è un errore del runner.

Vibe-Trading
------------
Vibe-Trading (HKUDS, MIT) va installato in un ambiente separato con
Python >= 3.11, perché porta molte dipendenze:

    python3.11 -m venv ~/.venvs/vibe && ~/.venvs/vibe/bin/pip install vibe-trading-ai
    python tools/compare_external.py --vibe-python ~/.venvs/vibe/bin/python

Regole di esecuzione rese uguali:
* QTS e Vibe-Trading eseguono entrambi all'open della barra dopo il segnale
  (`execution="next_open"`, posizione in t = segnale di t-1). I dati del
  confronto hanno open(t) = close(t-1): il prezzo d'esecuzione è lo stesso
  anche con `execution="close"` (close della barra del segnale).
* Commissione: `fee_bps` per QTS, `commission = fee_bps / 10000` (maker =
  taker) per Vibe-Trading; slippage e funding a zero.
* Vibe-Trading chiude la posizione aperta all'ultima barra (end_of_backtest)
  e paga la commissione: il confronto toglie la stessa commissione all'equity
  finale di QTS e non conta quella vendita tra i trade.
* Buy & Hold: Vibe-Trading lo misura dalla barra 0, close su close e senza
  costi. Il backtest di QTS invece lo fa partire dopo il riscaldamento degli
  indicatori e gli addebita la commissione d'ingresso. Per confrontare la
  stessa cosa, qui il Buy & Hold di QTS è ricalcolato con la regola di
  Vibe-Trading: close[-1] / close[0] − 1 (l'output lo dichiara).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from strategy.metrics import bars_per_year  # noqa: E402
from strategy.quant_model import BaseStrategy, MovingAverageCrossover, StrategyParams  # noqa: E402
from utils.data_fetcher import generate_mock_ohlcv  # noqa: E402

VIBE_SYMBOL = "BTC-USDT"   # simbolo crypto per il motore 24/7 di Vibe-Trading

SIGNAL_ENGINE = '''"""SMA crossover long-only, stessa regola di MovingAverageCrossover di QTS."""

import pandas as pd


class SignalEngine:
    def __init__(self, short_window: int = {short}, long_window: int = {long}):
        self.short_window = short_window
        self.long_window = long_window

    def generate(self, data_map):
        out = {{}}
        for code, df in data_map.items():
            close = df["close"]
            short = close.rolling(self.short_window, min_periods=self.short_window).mean()
            long = close.rolling(self.long_window, min_periods=self.long_window).mean()
            out[code] = ((short > long) & long.notna()).astype(float)
        return out
'''


@dataclass
class Summary:
    engine: str
    final_equity: float
    total_return_pct: float
    max_drawdown_pct: float
    buys: int
    sells: int
    buy_and_hold_pct: float


# ------------------------------------------------------------------ Dati
def comparison_data(symbol: str, period: str, end: str = "2026-11-20") -> pd.DataFrame:
    """
    Dati mock giornalieri 24/7 con open(t) = close(t-1).

    Con questo vincolo l'open della barra dopo il segnale (regola di QTS e di
    Vibe-Trading) e il close della barra del segnale sono lo stesso prezzo.
    """
    d = generate_mock_ohlcv(symbol, period, "1d")
    d.index = pd.date_range(end=end, periods=len(d), freq="D", name="date")
    d["open"] = d["close"].shift(1).fillna(d["open"])
    d["high"] = d[["open", "high", "close"]].max(axis=1)
    d["low"] = d[["open", "low", "close"]].min(axis=1)
    return d


# ------------------------------------------------------------------ QTS
def qts_summary(data: pd.DataFrame, params: StrategyParams, bpy: int) -> Summary:
    res = MovingAverageCrossover(params).backtest(data, bars_per_year=bpy)
    m = res.metrics
    final = float(res.equity_curve.iloc[-1])
    if int(res.signals["in_market"].iloc[-1]) == 1:   # in posizione all'ultima barra
        final -= final * params.fee_bps / 10_000    # chiusura come Vibe-Trading
    sides = res.trades["side"].value_counts()
    return Summary(
        engine="QTS",
        final_equity=final,
        total_return_pct=(final / params.initial_capital - 1) * 100,
        max_drawdown_pct=m["max_drawdown_pct"],
        buys=int(sides.get("BUY", 0)),
        sells=int(sides.get("SELL", 0)),
        # Regola dell'altro motore: dalla barra 0, close su close, senza costi (vedi il docstring).
        buy_and_hold_pct=float(data["close"].iloc[-1] / data["close"].iloc[0] - 1) * 100,
    )


# ---------------------------------------------------------- Vibe-Trading
def prepare_vibe_run(work: Path, data: pd.DataFrame, params: StrategyParams) -> tuple[Path, Path]:
    """Cartella di run (config.json + code/signal_engine.py) e HOME isolata con i dati."""
    run = work / "run"
    (run / "code").mkdir(parents=True, exist_ok=True)
    home = work / "home"
    bridge = home / ".vibe-trading" / "data-bridge"
    bridge.mkdir(parents=True, exist_ok=True)
    csv = work / "data.csv"
    data.reset_index().to_csv(csv, index=False)
    (bridge / "config.yaml").write_text(
        f'sources:\n  - symbol: "{VIBE_SYMBOL}"\n    type: csv\n    path: "{csv}"\n    date_format: "%Y-%m-%d"\n',
        encoding="utf-8",
    )
    config = {
        "source": "local", "codes": [VIBE_SYMBOL], "interval": "1D", "engine": "daily",
        "start_date": str(data.index[0].date()), "end_date": str(data.index[-1].date()),
        "initial_cash": params.initial_capital, "commission": params.fee_bps / 10_000,
        "slippage": 0.0, "funding_rate": 0.0,
    }
    (run / "config.json").write_text(json.dumps(config, indent=1), encoding="utf-8")
    (run / "code" / "signal_engine.py").write_text(
        SIGNAL_ENGINE.format(short=params.short_window, long=params.long_window), encoding="utf-8"
    )
    return run, home


def run_vibe(vibe_python: str, run: Path, home: Path, timeout: int = 600) -> None:
    env = {**os.environ, "HOME": str(home), "VIBE_TRADING_ALLOWED_RUN_ROOTS": str(run.parent)}
    proc = subprocess.run([vibe_python, "-m", "backtest.runner", str(run)], env=env,
                          capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0 or not (run / "artifacts" / "equity.csv").exists():
        raise RuntimeError(f"Vibe-Trading non ha prodotto risultati:\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}")


def vibe_summary(run: Path, initial_capital: float) -> Summary:
    art = run / "artifacts"
    metrics = pd.read_csv(art / "metrics.csv").iloc[0]
    equity = pd.read_csv(art / "equity.csv")
    trades = pd.read_csv(art / "trades.csv")
    signal_trades = trades[trades["reason"] != "end_of_backtest"]
    final = float(equity["equity"].iloc[-1])
    return Summary(
        engine="Vibe-Trading",
        final_equity=final,
        total_return_pct=(final / initial_capital - 1) * 100,
        max_drawdown_pct=float(metrics["max_drawdown"]) * 100,
        buys=int((signal_trades["side"] == "buy").sum()),
        sells=int((signal_trades["side"] == "sell").sum()),
        buy_and_hold_pct=float(metrics["benchmark_return"]) * 100,
    )


# -------------------------------------------------------------- Confronto
def compare(qts: Summary, other: Summary, tolerance_pct: float = 0.1) -> list[dict]:
    """Una riga per misura; `ok` è False se la differenza supera la tolleranza."""
    rows = []
    for field, kind in [("final_equity", "rel"), ("total_return_pct", "abs"), ("max_drawdown_pct", "abs"),
                        ("buy_and_hold_pct", "abs"), ("buys", "exact"), ("sells", "exact")]:
        a, b = getattr(qts, field), getattr(other, field)
        if kind == "exact":
            diff, ok = b - a, a == b
        elif kind == "rel":
            diff = (b / a - 1) * 100 if a else float("inf")
            ok = abs(diff) <= tolerance_pct
        else:
            diff = b - a
            ok = abs(diff) <= tolerance_pct
        rows.append({"misura": field, "QTS": a, other.engine: b, "differenza": diff, "ok": ok})
    return rows


def format_table(rows: list[dict], other: str) -> str:
    lines = [f"{'misura':<18}{'QTS':>14}{other:>16}{'differenza':>13}  esito"]
    for r in rows:
        unit = " %" if r["misura"] == "final_equity" else ""
        lines.append(f"{r['misura']:<18}{r['QTS']:>14.4f}{r[other]:>16.4f}{r['differenza']:>11.4f}{unit:<2}  "
                     f"{'ok' if r['ok'] else 'DIVERSO'}")
    return "\n".join(lines)


# ============================================== Backtesting.py e Backtrader
RUNNERS = ROOT / "tools" / "external_runners"
ENGINES = {
    "backtesting": {"label": "Backtesting.py", "module": "backtesting", "runner": RUNNERS / "backtesting_runner.py"},
    "backtrader": {"label": "Backtrader", "module": "backtrader", "runner": RUNNERS / "backtrader_runner.py"},
}
SERIES = {"2y-1d": ("2y", "1d"), "5d-5m": ("5d", "5m")}
RUNNER_MODES = ("sma", "buy_and_hold", "signal_column")
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
PRICE_RTOL = 1e-9            # prezzo eseguito: differenza relativa massima
CORRECTED_RTOL = 1e-6        # equity corretta per lo scarto noto (1 − c²)^ingressi: differenza relativa massima
# Codici d'uscita. Con più motori e serie vince il più grave per chi legge: una differenza vera (1),
# poi un errore che ha impedito un confronto (3), poi una libreria o un Python mancante (2).
EXIT_OK, EXIT_DIFFERENT, EXIT_MISSING, EXIT_ERROR = 0, 1, 2, 3
EXIT_PRIORITY = (EXIT_DIFFERENT, EXIT_ERROR, EXIT_MISSING, EXIT_OK)
INSTALL_HINT = (
    "pip install -r requirements-compare.txt in un ambiente separato e QTS_COMPARE_PYTHON=<python di "
    "quell'ambiente> (o --compare-python)"
)


class MissingLibrary(RuntimeError):
    """Il motore richiesto non è installato nel Python del confronto."""

    def __init__(self, library: str, detail: str = "") -> None:
        self.library = library
        super().__init__(f"{library} non installato: {INSTALL_HINT}" + (f" [{detail}]" if detail else ""))


@dataclass
class EngineResult:
    engine: str
    version: str
    trades: list[dict]
    equity: list[float] = field(repr=False)
    final_equity: float
    pending_order: str | None


def worst_exit(*codes: int) -> int:
    """Il codice d'uscita più importante tra quelli dati (ordine: 1, 3, 2, 0)."""
    return next((c for c in EXIT_PRIORITY if c in codes), EXIT_OK)


def common_start_index(params: StrategyParams) -> int:
    """Prima barra valutata, uguale per tutti i motori: quella in cui la media lunga esiste da una barra."""
    return int(params.long_window)


def engine_data(symbol: str, series: str) -> pd.DataFrame:
    """Serie mock così com'è: open diverso dal close precedente, per verificare davvero `next_open`."""
    period, interval = SERIES[series]
    return generate_mock_ohlcv(symbol, period, interval)


def runner_config(params: StrategyParams, start_index: int, mode: str = "sma",
                  signal_column: str | None = None) -> dict:
    """Configurazione per un runner: stesse commissioni, capitale e inizio di QTS."""
    if mode not in RUNNER_MODES:
        raise ValueError(f"mode non valido: {mode!r} (ammessi: {', '.join(RUNNER_MODES)})")
    if mode == "signal_column" and not signal_column:
        raise ValueError("Con mode='signal_column' serve il nome della colonna dei segnali.")
    if params.execution != "next_open":
        raise ValueError("Il confronto con i motori esterni vale solo per execution='next_open'.")
    if params.slippage_bps != 0:
        raise ValueError("Il confronto con i motori esterni è a slippage 0.")
    if start_index < 0:
        raise ValueError("start_index deve essere >= 0.")
    return {
        "mode": mode, "short_window": int(params.short_window), "long_window": int(params.long_window),
        "fee_bps": params.fee_bps, "fee": params.fee_bps / 10_000, "slippage": 0.0,
        "initial_capital": params.initial_capital, "start_index": int(start_index),
        "execution": "next_open", "signal_column": signal_column,
    }


def write_runner_inputs(work: Path, data: pd.DataFrame, config: dict) -> tuple[Path, Path]:
    """CSV dei dati (ora come testo, prezzi a piena precisione) e JSON della configurazione."""
    work.mkdir(parents=True, exist_ok=True)
    frame = data.copy()
    frame.insert(0, "time", data.index.strftime(TIME_FORMAT))
    if "volume" not in frame.columns:
        frame["volume"] = 0.0
    for column in ("high", "low"):            # serie a mano senza massimo e minimo: coerenti con open e close
        if column not in frame.columns:
            frame[column] = frame[["open", "close"]].max(axis=1) if column == "high" else \
                frame[["open", "close"]].min(axis=1)
    extra = [c for c in frame.columns if c not in ("time", "open", "high", "low", "close", "volume")]
    csv, cfg = work / "data.csv", work / "config.json"
    frame[["time", "open", "high", "low", "close", "volume", *extra]].to_csv(csv, index=False, float_format="%.17g")
    cfg.write_text(json.dumps(config, indent=1), encoding="utf-8")
    return csv, cfg


def max_drawdown_pct(equity: list[float]) -> float:
    """Massima discesa dal picco, in percento (negativa), sulla curva data."""
    curve = pd.Series(equity, dtype=float)
    return float((curve / curve.cummax() - 1).min() * 100) if len(curve) else 0.0


def qts_reference(strategy: BaseStrategy, data: pd.DataFrame, start_index: int,
                  bars_per_year: int | None = None) -> dict:
    """
    Il backtest di QTS con l'inizio comune (`start=data.index[start_index]`),
    nella forma dei risultati dei runner: prezzi non arrotondati, ora come testo.
    """
    if not 0 <= start_index < len(data) - 1:
        raise ValueError(f"start_index {start_index} fuori dalla serie ({len(data)} barre): "
                         "serve almeno una barra dopo l'inizio per eseguire un ordine.")
    res = strategy.backtest(data, bars_per_year=bars_per_year, start=data.index[start_index])
    actual = len(data) - len(res.equity_curve)          # barra da cui QTS parte davvero
    if actual != start_index:
        warmup = int(strategy.warmup_bars())
        why = (f"è dentro il riscaldamento della strategia ({warmup} barre)" if actual == warmup > start_index
               else "le date dell'indice non sono crescenti o sono duplicate")
        raise ValueError(f"Inizio non comune: QTS parte dalla barra {actual} invece che da {start_index}, "
                         f"perché {why}.")
    equity = [float(v) for v in res.equity_curve]
    held = res.signals["in_market"].to_numpy()[-len(equity):]
    entries = [int(h == 1 and (i == 0 or held[i - 1] == 0)) for i, h in enumerate(held)]
    return {
        "entry_counts": [int(v) for v in pd.Series(entries).cumsum()],
        "trades": [{"time": ts.strftime(TIME_FORMAT), "side": str(row["side"]), "price": float(row["price"])}
                   for ts, row in res.trades.iterrows()],
        "equity": equity,
        "final_equity": equity[-1],
        "pending_order": res.metrics["pending_order"],
        "max_drawdown_pct": max_drawdown_pct(equity),
        "benchmark_final": float(res.benchmark_curve.iloc[-1]),
    }


def parse_runner_result(payload: dict) -> EngineResult:
    """Valida il JSON di un runner. `MissingLibrary` se la libreria manca, `RuntimeError` per il resto."""
    engine = str(payload.get("engine", "?"))
    if payload.get("error") == "missing_library":
        raise MissingLibrary(str(payload.get("library", engine)), str(payload.get("message", "")))
    if payload.get("error"):
        raise RuntimeError(f"Il runner di {engine} ha fallito: {payload.get('message', payload['error'])}")
    for key in ("version", "trades", "equity", "final_equity", "pending_order"):
        if key not in payload:
            raise RuntimeError(f"Risultato di {engine} incompleto: manca {key}")
    equity = [float(v) for v in payload["equity"]]
    final = float(payload["final_equity"])
    if not equity or equity[-1] != final:
        raise RuntimeError(f"Risultato di {engine} incoerente: final_equity non è l'ultimo punto di equity")
    trades = []
    for t in payload["trades"]:
        if t.get("side") not in ("BUY", "SELL"):
            raise RuntimeError(f"Risultato di {engine}: side non valido in {t}")
        trades.append({"time": str(t["time"]), "side": t["side"], "price": float(t["price"]),
                       "size": float(t["size"])})
    pending = payload["pending_order"]
    if pending not in (None, "BUY", "SELL"):
        raise RuntimeError(f"Risultato di {engine}: pending_order non valido ({pending!r})")
    return EngineResult(engine, str(payload["version"]), trades, equity, final, pending)


def run_engine(engine: str, python: str, data: pd.DataFrame, config: dict, workdir: Path | None = None,
               extra_env: dict | None = None, timeout: int = 600) -> EngineResult:
    """
    Lancia il runner del motore nel Python del confronto e ne legge il risultato.

    Senza `workdir` lavora in una cartella temporanea che cancella alla fine,
    anche in caso d'errore. `RuntimeError` se il Python non esiste, il runner
    supera `timeout`, non scrive il risultato o lo scrive illeggibile.
    """
    if workdir is None:
        with tempfile.TemporaryDirectory(prefix=f"qts-{engine}-") as tmp:
            return run_engine(engine, python, data, config, Path(tmp), extra_env, timeout)
    work = Path(workdir)
    csv, cfg = write_runner_inputs(work, data, config)
    out = work / "result.json"
    out.unlink(missing_ok=True)                 # mai leggere il risultato di un'esecuzione precedente
    try:
        proc = subprocess.run([python, str(ENGINES[engine]["runner"]), str(csv), str(cfg), str(out)],
                              env={**os.environ, **(extra_env or {})}, capture_output=True, text=True,
                              timeout=timeout)
    except FileNotFoundError as exc:
        raise RuntimeError(f"Python del confronto non trovato: {python}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Il runner di {engine} ha superato {timeout} s") from exc
    if not out.exists():
        raise RuntimeError(f"Il runner di {engine} non ha scritto il risultato (codice {proc.returncode}):\n"
                           f"{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}")
    try:
        payload = json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Risultato di {engine} illeggibile ({out}): {exc}") from exc
    return parse_runner_result(payload)


def engine_available(python: str, engine: str, timeout: int = 120) -> bool:
    """True se il Python indicato importa davvero la libreria del motore."""
    try:
        proc = subprocess.run([python, "-W", "ignore", "-c", f"import {ENGINES[engine]['module']}"],
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def python_exists(python: str) -> bool:
    """True se `python` è un eseguibile esistente (percorso o nome nel PATH)."""
    return shutil.which(python) is not None or (Path(python).is_file() and os.access(python, os.X_OK))


def resolve_compare_python(arg: str | None) -> str:
    """`--compare-python`, poi `QTS_COMPARE_PYTHON`, altrimenti il Python corrente (se ha le librerie)."""
    return arg or os.getenv("QTS_COMPARE_PYTHON") or sys.executable


def compare_trades(qts: list[dict], other: list[dict], price_rtol: float = PRICE_RTOL) -> dict:
    """Confronto trade per trade, in ordine: numero, data e lato esatti, prezzo entro `price_rtol`."""
    times = sides = 0
    worst = 0.0
    first = None
    for i in range(max(len(qts), len(other))):
        a = qts[i] if i < len(qts) else None
        b = other[i] if i < len(other) else None
        different = a is None or b is None
        if not different:
            rel = abs(b["price"] / a["price"] - 1)
            worst = max(worst, rel)
            times += a["time"] != b["time"]
            sides += a["side"] != b["side"]
            different = a["time"] != b["time"] or a["side"] != b["side"] or rel > price_rtol
        if different and first is None:
            first = {"index": i, "qts": a, "other": b}
    return {"count_qts": len(qts), "count_other": len(other), "time_mismatches": times, "side_mismatches": sides,
            "max_price_rel_diff": worst, "first_difference": first}


def compare_engine(reference: dict, result: EngineResult, buy_and_hold: EngineResult, fee: float,
                   tolerance_pct: float = 0.1, price_rtol: float = PRICE_RTOL,
                   corrected_rtol: float = CORRECTED_RTOL) -> list[dict]:
    """
    Una riga per grandezza: valore di QTS, del motore, differenza reale e `ok`.

    Scarto noto: QTS paga la commissione come equity·(1 − c), i motori comprano
    liquidità / (open·(1 + c)); ogni ingresso li separa di un fattore 1 − c².
    Le righe `final_equity`, `buy_and_hold_final` e `max_drawdown_pct` mostrano
    lo scarto grezzo e sono solo informative (con 50 bps e decine di ingressi supera lo 0,1% senza
    alcun errore). Decidono le righe corrette, motore · (1 − c²)^ingressi,
    entro `corrected_rtol`: così una commissione sbagliata anche di poco si vede.
    Anche il drawdown che decide è quello della curva corretta (se le curve hanno
    la stessa lunghezza; altrimenti la riga della curva è già «DIVERSO»).
    """
    t = compare_trades(reference["trades"], result.trades, price_rtol)
    k = 1 - fee ** 2
    raw_dd = max_drawdown_pct(result.equity)
    same_length = len(result.equity) == len(reference["equity"])
    fixed_curve = ([b * k ** n for b, n in zip(result.equity, reference["entry_counts"])] if same_length
                   else list(result.equity))
    fixed_dd = max_drawdown_pct(fixed_curve)

    def rel(a: float, b: float) -> float:
        return b / a - 1 if a else float("inf")

    def row(name, a, b, diff, ok, unit="", info=False):
        return {"misura": name, "QTS": a, "altro": b, "differenza": diff, "unita": unit,
                "ok": True if info else bool(ok), "informativa": info}

    entries = reference["entry_counts"][-1]
    final_fixed = result.final_equity * k ** entries
    curve_gap = (max(abs(rel(a, b)) for a, b in zip(reference["equity"], fixed_curve)) if same_length
                 else float("inf"))
    bh_fixed = buy_and_hold.final_equity * k
    eq_raw = rel(reference["final_equity"], result.final_equity) * 100
    bh_raw = rel(reference["benchmark_final"], buy_and_hold.final_equity) * 100
    return [
        row("num_trades", t["count_qts"], t["count_other"], t["count_other"] - t["count_qts"],
            t["count_qts"] == t["count_other"]),
        row("trade_times", t["count_qts"], t["count_qts"] - t["time_mismatches"], t["time_mismatches"],
            t["time_mismatches"] == 0, "diversi"),
        row("trade_sides", t["count_qts"], t["count_qts"] - t["side_mismatches"], t["side_mismatches"],
            t["side_mismatches"] == 0, "diversi"),
        row("trade_price_max_rel", 0.0, t["max_price_rel_diff"], t["max_price_rel_diff"],
            t["max_price_rel_diff"] <= price_rtol, "rel"),
        row("final_equity", reference["final_equity"], result.final_equity, eq_raw, None, "%", info=True),
        row("final_equity_corretta", reference["final_equity"], final_fixed, rel(reference["final_equity"], final_fixed),
            abs(rel(reference["final_equity"], final_fixed)) <= corrected_rtol, "rel"),
        row("curva_max_rel_corretta", 0.0, curve_gap, curve_gap, curve_gap <= corrected_rtol, "rel"),
        row("buy_and_hold_final", reference["benchmark_final"], buy_and_hold.final_equity, bh_raw, None, "%",
            info=True),
        row("buy_and_hold_corretto", reference["benchmark_final"], bh_fixed, rel(reference["benchmark_final"], bh_fixed),
            abs(rel(reference["benchmark_final"], bh_fixed)) <= corrected_rtol, "rel"),
        row("max_drawdown_pct", reference["max_drawdown_pct"], raw_dd, raw_dd - reference["max_drawdown_pct"], None,
            "punti", info=True),
        row("max_drawdown_pct_corretto", reference["max_drawdown_pct"], fixed_dd,
            fixed_dd - reference["max_drawdown_pct"], abs(fixed_dd - reference["max_drawdown_pct"]) <= tolerance_pct,
            "punti"),
        row("pending_order", reference["pending_order"], result.pending_order,
            0 if reference["pending_order"] == result.pending_order else 1,
            reference["pending_order"] == result.pending_order),
    ]


def format_engine_table(rows: list[dict], label: str) -> str:
    def cell(v) -> str:
        if v is None or isinstance(v, str):
            return str(v)
        return f"{v:d}" if isinstance(v, (int, bool)) else f"{v:.6g}" if abs(v) < 1 else f"{v:.4f}"

    lines = [f"{'misura':<26}{'QTS':>16}{label:>18}{'differenza':>15} {'unità':<8} esito"]
    for r in rows:
        diff = r["differenza"]
        shown = f"{diff:d}" if isinstance(diff, int) else f"{diff:+.3e}"
        verdict = "info" if r.get("informativa") else "ok" if r["ok"] else "DIVERSO"
        lines.append(f"{r['misura']:<26}{cell(r['QTS']):>16}{cell(r['altro']):>18}{shown:>15} {r['unita']:<8} "
                     f"{verdict}")
    return "\n".join(lines)


def compare_with_engine(engine: str, python: str, data: pd.DataFrame, params: StrategyParams,
                        tolerance_pct: float = 0.1, workdir: Path | None = None,
                        bars_per_year: int | None = None) -> dict:
    """Strategia SMA e Buy & Hold con il motore esterno, confrontati con QTS sugli stessi dati."""
    start = common_start_index(params)
    reference = qts_reference(MovingAverageCrossover(params), data, start, bars_per_year)
    result = run_engine(engine, python, data, runner_config(params, start), workdir / "sma" if workdir else None)
    bench = run_engine(engine, python, data, runner_config(params, start, mode="buy_and_hold"),
                       workdir / "buy_and_hold" if workdir else None)
    rows = compare_engine(reference, result, bench, params.fee_bps / 10_000, tolerance_pct)
    return {"engine": engine, "label": ENGINES[engine]["label"], "version": result.version, "bars": len(data),
            "start_index": start, "rows": rows, "ok": all(r["ok"] for r in rows),
            "first_trade_difference": compare_trades(reference["trades"], result.trades)["first_difference"]}


def run_engines(args, engines: list[str], params: StrategyParams) -> tuple[int, list[dict]]:
    """
    Confronto con Backtesting.py e Backtrader su ogni serie. Restituisce (codice d'uscita, risultati).

    Un errore su un motore o una serie diventa una voce `{"error", "message"}` e il codice 3,
    senza fermare gli altri confronti.
    """
    python = resolve_compare_python(args.compare_python)
    codes, reports = [EXIT_OK], []
    for engine in engines:
        label = ENGINES[engine]["label"]
        if not engine_available(python, engine):
            print(f"{label}: {MissingLibrary(ENGINES[engine]['module'])} (Python usato: {python})", file=sys.stderr)
            reports.append({"engine": engine, "label": label, "missing": True})
            codes.append(EXIT_MISSING)
            continue
        for series in args.series:
            work = args.workdir / engine / series if args.workdir else None
            try:
                data = engine_data(args.symbol, series)
                bpy = bars_per_year(SERIES[series][1], "crypto")
                report = compare_with_engine(engine, python, data, params, args.tolerance, work, bpy)
            except MissingLibrary as exc:
                print(f"{label}: {exc} (Python usato: {python})", file=sys.stderr)
                reports.append({"engine": engine, "label": label, "missing": True})
                codes.append(EXIT_MISSING)
                break
            except Exception as exc:  # noqa: BLE001 - un motore rotto non ferma gli altri
                message = str(exc) or repr(exc)
                print(f"{label} · serie {series}: errore, confronto non eseguito: {message}", file=sys.stderr)
                reports.append({"engine": engine, "label": label, "series": series, "error": "runner_error",
                                "message": message})
                codes.append(EXIT_ERROR)
                continue
            report["series"] = series
            reports.append(report)
            codes.append(EXIT_OK if report["ok"] else EXIT_DIFFERENT)
            if not args.json:
                print(f"\n{label} {report['version']} · serie {series}: mock {args.symbol}, {report['bars']} barre, "
                      f"inizio comune alla barra {report['start_index']}, SMA {args.short}/{args.long}, "
                      f"fee {args.fee_bps} bps, capitale {args.capital:g}, next_open")
                print(format_engine_table(report["rows"], label))
                if report["first_trade_difference"]:
                    print(f"Primo trade diverso: {json.dumps(report['first_trade_difference'], default=str)}")
    return worst_exit(*codes), reports


# -------------------------------------------------------------------- CLI
def run_vibe_comparison(args, ap, params: StrategyParams) -> tuple[int, dict]:
    """Il confronto con Vibe-Trading, com'era prima dell'arrivo degli altri motori."""
    if not args.vibe_python:
        ap.error("indica --vibe-python o VIBE_TRADING_PYTHON")
    data = comparison_data(args.symbol, args.period)
    bpy = bars_per_year("1d", "crypto")
    qts = qts_summary(data, params, bpy)

    work = args.workdir or Path(tempfile.mkdtemp(prefix="qts-compare-"))
    run, home = prepare_vibe_run(work, data, params)
    run_vibe(args.vibe_python, run, home)
    vibe = vibe_summary(run, args.capital)

    rows = compare(qts, vibe, args.tolerance)
    if not args.json:
        print(f"Dati: mock {args.symbol} {args.period} ({len(data)} barre, open = close precedente), "
              f"SMA {args.short}/{args.long}, fee {args.fee_bps} bps, capitale {args.capital:g}, "
              f"serie giornaliera 24/7 (365 barre/anno, motore crypto di Vibe-Trading)")
        print(format_table(rows, vibe.engine))
        print("buy_and_hold_pct: per entrambi dalla barra 0, close su close e senza costi (regola di Vibe-Trading); "
              "il backtest di QTS lo calcola dopo il riscaldamento e con la commissione d'ingresso.")
        print(f"Artefatti di Vibe-Trading: {run / 'artifacts'}")
    return (0 if all(r["ok"] for r in rows) else EXIT_DIFFERENT), {"rows": rows, "workdir": str(work)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Confronta il backtest di QTS con Vibe-Trading, Backtesting.py e Backtrader.")
    ap.add_argument("--engine", nargs="+", default=["vibe"], choices=["vibe", *ENGINES, "all"],
                    help="motori da confrontare (default: vibe; all = tutti e tre)")
    ap.add_argument("--vibe-python", default=os.getenv("VIBE_TRADING_PYTHON"),
                    help="Python dell'ambiente con vibe-trading-ai (o VIBE_TRADING_PYTHON)")
    ap.add_argument("--compare-python",
                    help="Python dell'ambiente con requirements-compare.txt (o QTS_COMPARE_PYTHON; "
                         "se manca si usa il Python corrente)")
    ap.add_argument("--series", nargs="+", default=list(SERIES), choices=list(SERIES),
                    help="serie mock per Backtesting.py e Backtrader (default: tutte)")
    ap.add_argument("--symbol", default="BTC-USD", help="seme della serie mock (default BTC-USD)")
    ap.add_argument("--period", default="2y", help="periodo della serie per Vibe-Trading")
    ap.add_argument("--short", type=int, default=20)
    ap.add_argument("--long", type=int, default=50)
    ap.add_argument("--fee-bps", type=float, default=5.0)
    ap.add_argument("--capital", type=float, default=10_000.0)
    ap.add_argument("--tolerance", type=float, default=0.1,
                    help="tolleranza in punti percentuali (equity finale: differenza relativa %%)")
    ap.add_argument("--workdir", type=Path, help="cartella di lavoro (default: temporanea)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    wanted = ["vibe", *ENGINES] if "all" in args.engine else list(dict.fromkeys(args.engine))
    engines = [e for e in wanted if e != "vibe"]
    params = validate_args(ap, args, engines)

    if wanted == ["vibe"]:                      # percorso storico: stessa uscita di prima
        try:
            code, vibe = run_vibe_comparison(args, ap, params)
        except Exception as exc:  # noqa: BLE001
            return report_error(args, "Vibe-Trading", exc)
        if args.json:
            print(json.dumps(vibe, indent=2, default=float))
        return code

    codes, out = [EXIT_OK], {}
    if engines:
        code, out["engines"] = run_engines(args, engines, params)
        codes.append(code)
    if "vibe" in wanted:
        if args.vibe_python:
            if args.workdir:
                args.workdir = args.workdir / "vibe"
            if not args.json:
                print("\nVibe-Trading")
            try:
                vibe_code, out["vibe"] = run_vibe_comparison(args, ap, params)
            except Exception as exc:  # noqa: BLE001
                print(f"Vibe-Trading: errore, confronto non eseguito: {exc}", file=sys.stderr)
                out["vibe"] = {"error": "runner_error", "message": str(exc) or repr(exc)}
                vibe_code = EXIT_ERROR
            codes.append(vibe_code)
        else:
            print("Vibe-Trading: non eseguito, manca --vibe-python (o VIBE_TRADING_PYTHON): "
                  "pip install vibe-trading-ai in un ambiente separato con Python >= 3.11", file=sys.stderr)
            out["vibe"] = {"missing": True}
            codes.append(EXIT_MISSING)
    code = worst_exit(*codes)
    if args.json:
        print(json.dumps({**out, "exit_code": code}, indent=2, default=float))
    return code


def report_error(args, label: str, exc: Exception) -> int:
    """Errore che ha impedito il confronto: messaggio senza traceback, JSON con --json, codice 3."""
    message = str(exc) or repr(exc)
    print(f"{label}: errore, confronto non eseguito: {message}", file=sys.stderr)
    if args.json:
        print(json.dumps({"error": "runner_error", "message": message, "exit_code": EXIT_ERROR}, indent=2))
    return EXIT_ERROR


def validate_args(ap: argparse.ArgumentParser, args, engines: list[str]) -> StrategyParams:
    """Parametri controllati prima di eseguire qualunque cosa; un errore esce con 2 (uso sbagliato)."""
    def usage(message: str):
        if args.json:
            print(json.dumps({"error": "usage", "message": message, "exit_code": EXIT_MISSING}, indent=2))
        ap.error(message)

    try:
        params = StrategyParams(short_window=args.short, long_window=args.long,
                                initial_capital=args.capital, fee_bps=args.fee_bps)
    except ValueError as exc:
        usage(f"parametri non validi: {exc} (short_window={args.short}, long_window={args.long}, "
              f"fee_bps={args.fee_bps}, initial_capital={args.capital})")
    if not (args.tolerance >= 0):
        usage("--tolerance deve essere >= 0")
    if engines:
        for series in args.series:
            bars = len(engine_data(args.symbol, series))
            if common_start_index(params) >= bars - 1:
                usage(f"--long {args.long} troppo lungo per la serie {series}: {bars} barre, l'inizio comune "
                      f"(barra {common_start_index(params)}) deve lasciare almeno una barra per eseguire un ordine")
        python = resolve_compare_python(args.compare_python)
        if not python_exists(python):
            usage(f"Python del confronto non trovato: {python} (--compare-python o QTS_COMPARE_PYTHON)")
    return params


if __name__ == "__main__":
    sys.exit(main())
