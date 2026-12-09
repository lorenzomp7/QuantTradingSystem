"""
tools/external_runners/backtesting_runner.py
============================================
Esegue con Backtesting.py la stessa strategia di QTS sugli stessi dati.

Backtesting.py è AGPL-3.0: è solo uno strumento di prova, installato in un
ambiente separato (`requirements-compare.txt`) e lanciato in un sottoprocesso
da `tools/compare_external.py`. Non fa parte dell'app né del sito statico.
Questo file è codice di QTS scritto da zero: importa la libreria, non ne copia.

Regole rese uguali a QTS (`execution="next_open"`):
* ordine deciso al close della barra t ed eseguito all'open di t+1
  (`trade_on_close=False`), commissione `fee` in ingresso e in uscita;
* tutto investito: `buy()` senza size usa tutta la liquidità, ma in unità
  intere. I prezzi sono quindi divisi per `PRICE_SCALE`, così un'unità vale un
  milionesimo dell'originale e l'arrotondamento pesa meno di 1e-7 del capitale;
  i prezzi dei trade tornano alla scala originale e le quantità anche;
* nessuna operazione prima di `start_index`: il primo ordine nasce al close di
  quella barra. Backtesting.py non chiama `next()` sulla barra 0, per questo
  davanti alla serie c'è una barra in più, uguale alla prima, che non conta;
* un ordine cancellato dalla libreria (margine insufficiente) è un errore,
  non un avviso ignorato;
* posizione aperta a fine serie: non si chiude (`finalize_trades=False`);
  l'ordine nato sull'ultima barra non si esegue e torna in `pending_order`;
* le medie sono l'indicatore SMA della libreria (`backtesting.test.SMA`), il
  segnale è di livello come in QTS: in posizione quando media corta > lunga.
"""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common  # noqa: E402

PRICE_SCALE = 1e6      # unità intere di Backtesting.py = milionesimi dell'unità originale
PAD_BARS = 1           # barra aggiunta in testa: `next()` parte dalla barra 1


def check_warnings(job: common.Job, caught) -> None:
    """
    Un ordine cancellato dalla libreria (in 0.6.6: «Broker canceled the relative-sized order due
    to insufficient margin …») cambierebbe i trade in silenzio: è un errore del runner, codice 4.
    """
    canceled = [str(w.message) for w in caught if "cancel" in str(w.message).lower()]
    if canceled:
        common.fail(job, "runner_error", "ordini cancellati da Backtesting.py: " + "; ".join(canceled[:3]))


def main(argv: list[str]) -> int:
    job = common.parse_args("backtesting", argv)
    return common.run(job, execute)


def execute(job: common.Job) -> int:
    backtesting = common.require(job, "backtesting")
    lib_test = common.require(job, "backtesting.test")
    pd = common.require(job, "pandas")
    frame = common.load_frame(job)

    step = frame.index[1] - frame.index[0] if len(frame) > 1 else pd.Timedelta(days=1)
    padded = pd.concat([frame.iloc[[0]].set_axis([frame.index[0] - step]), frame])
    feed = pd.DataFrame({name.capitalize(): padded[name].to_numpy(dtype=float) for name in common.PRICE_COLUMNS},
                        index=padded.index)
    feed[["Open", "High", "Low", "Close"]] /= PRICE_SCALE
    fixed_target = None if job.mode == "sma" else common.target_from_column(job, frame)
    start = job.start_index
    state = {"pending": None}

    class Runner(backtesting.Strategy):
        def init(self):
            if job.mode == "sma":
                self.fast = self.I(lib_test.SMA, self.data.Close, int(job.config["short_window"]))
                self.slow = self.I(lib_test.SMA, self.data.Close, int(job.config["long_window"]))

        def next(self):
            bar = len(self.data) - 1 - PAD_BARS          # barra originale appena chiusa
            if bar < start:
                return
            target = int(self.fast[-1] > self.slow[-1]) if job.mode == "sma" else fixed_target[bar]
            held = 1 if self.position else 0
            if target and not held:
                self.buy()                               # eseguito all'open della barra dopo
                state["pending"] = "BUY"
            elif held and not target:
                self.position.close()
                state["pending"] = "SELL"
            else:
                state["pending"] = None

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        test = backtesting.Backtest(feed, Runner, cash=job.cash, commission=job.fee, trade_on_close=False,
                                    exclusive_orders=False, finalize_trades=False)
        stats = test.run()
    check_warnings(job, caught)

    strategy = stats["_strategy"]
    trades = []
    for trade in [*strategy.closed_trades, *strategy.trades]:
        if trade.size <= 0:
            common.fail(job, "runner_error", "trade short inatteso: la strategia è solo long")
        size = float(trade.size) / PRICE_SCALE
        trades.append({"bar": int(trade.entry_bar) - PAD_BARS, "side": "BUY",
                       "price": float(trade.entry_price) * PRICE_SCALE, "size": size})
        if trade.exit_bar is not None:
            trades.append({"bar": int(trade.exit_bar) - PAD_BARS, "side": "SELL",
                           "price": float(trade.exit_price) * PRICE_SCALE, "size": size})
    equity = [float(v) for v in stats["_equity_curve"]["Equity"].to_numpy()[PAD_BARS:]]
    common.finish(job, backtesting.__version__, frame, trades, equity, state["pending"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
