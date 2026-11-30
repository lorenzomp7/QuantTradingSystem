"""
tools/external_runners/backtrader_runner.py
===========================================
Esegue con Backtrader la stessa strategia di QTS sugli stessi dati.

Backtrader è GPLv3+: è solo uno strumento di prova, installato in un ambiente
separato (`requirements-compare.txt`) e lanciato in un sottoprocesso da
`tools/compare_external.py`. Non fa parte dell'app né del sito statico.
Questo file è codice di QTS scritto da zero: importa la libreria, non ne copia.

Regole rese uguali a QTS (`execution="next_open"`):
* ordine deciso con il segnale del close di t ed eseguito all'open di t+1,
  senza cheat-on-close. Per investire tutto all'open serve la quantità
  calcolata su quell'open (un ordine dimensionato sul close precedente viene
  rifiutato se l'open sale): `Cerebro(cheat_on_open=True)` e `next_open()`.
  Dentro `next_open()` della barra t+1 gli indicatori sono ancora quelli della
  barra t, quindi il segnale è quello di t: nessun look-ahead. Della barra t+1
  si legge solo l'open, che è il prezzo d'esecuzione;
* la barra di ogni trade si ricava da `order.executed.dt` (data registrata dal
  broker), non dal contatore delle barre della strategia;
* la barra di ogni trade si ricava da `order.executed.dt` (data registrata dal
  broker), non dal contatore delle barre della strategia;
* quantità = liquidità / (open · (1 + fee)), frazionaria; commissione in
  percentuale del controvalore, in ingresso e in uscita, slippage 0;
* nessuna operazione prima di `start_index`: il primo ordine si esegue
  all'open di `start_index + 1`;
* posizione aperta a fine serie: non si chiude, vale l'ultimo close senza
  commissione d'uscita; il segnale cambiato sull'ultima barra non si esegue e
  torna in `pending_order`;
* le medie sono l'indicatore SMA della libreria, il segnale è di livello come
  in QTS: in posizione quando media corta > media lunga.
"""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common  # noqa: E402

# Margine sulla quantità: senza, l'arrotondamento in virgola mobile può far costare l'ordine
# un'inezia più della liquidità e il broker lo rifiuta. Pesa 1e-12 sul capitale.
SIZE_MARGIN = 1e-12


def main(argv: list[str]) -> int:
    job = common.parse_args("backtrader", argv)
    return common.run(job, execute)


def execute(job: common.Job) -> int:
    pd = common.require(job, "pandas")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")                  # SyntaxWarning nei sorgenti della libreria
        bt = common.require(job, "backtrader")
    frame = common.load_frame(job)
    fixed_target = None if job.mode == "sma" else common.target_from_column(job, frame)
    start, fee, last = job.start_index, job.fee, len(frame) - 1

    class Runner(bt.Strategy):
        def __init__(self):
            self.fills, self.curve, self.problems = [], [], []
            if job.mode == "sma":
                self.fast = bt.indicators.SMA(self.data.close, period=int(job.config["short_window"]))
                self.slow = bt.indicators.SMA(self.data.close, period=int(job.config["long_window"]))

        def target(self, bar: int) -> int:
            """
            Segnale del close di `bar`, l'ultima barra chiusa. Dentro `next_open` della barra dopo gli
            indicatori non sono ancora avanzati: `[0]` è ancora il valore di `bar`.
            """
            if job.mode != "sma":
                return fixed_target[bar]
            return int(self.fast[0] > self.slow[0])

        def on_open(self):
            bar = len(self.data) - 1                     # barra che si sta aprendo
            signal_bar = bar - 1
            if signal_bar < start:
                return
            want = self.target(signal_bar)
            size = self.position.size
            if want and not size:
                cash = self.broker.getcash()
                self.buy(size=cash / (self.data.open[0] * (1 + fee)) * (1 - SIZE_MARGIN))
            elif size and not want:
                self.close()

        def on_close(self):
            self.curve.append(self.broker.getvalue())

        # Backtrader chiama metodi diversi prima, durante e dopo il riscaldamento degli indicatori.
        prenext_open = nextstart_open = next_open = on_open
        prenext = nextstart = next = on_close

        def notify_order(self, order):
            if order.status == order.Completed:
                # Barra d'esecuzione dalla data che il broker registra, non dal contatore della strategia:
                # così la data del trade è un controllo indipendente.
                when = pd.Timestamp(bt.num2date(order.executed.dt)).round("s")
                try:
                    bar = int(frame.index.get_loc(when))
                except KeyError:
                    self.problems.append(f"ordine eseguito in una data assente dai dati: {when}")
                    return
                self.fills.append({"bar": bar, "side": "BUY" if order.isbuy() else "SELL",
                                   "price": float(order.executed.price), "size": abs(float(order.executed.size))})
            elif order.status in (order.Canceled, order.Margin, order.Rejected, order.Expired):
                self.problems.append(f"ordine {order.getstatusname()} sulla barra {len(self.data) - 1}")

        def stop(self):
            want = self.target(last) if last >= start else 0
            held = 1 if self.position.size else 0
            self.pending = "BUY" if want > held else "SELL" if want < held else None

    cerebro = bt.Cerebro(cheat_on_open=True, stdstats=False)
    cerebro.broker.setcash(job.cash)
    cerebro.broker.setcommission(commission=fee)         # frazione del controvalore (0.0005 = 5 bps)
    cerebro.adddata(bt.feeds.PandasData(dataname=frame[list(common.PRICE_COLUMNS)].astype(float), openinterest=None))
    cerebro.addstrategy(Runner)
    strategy = cerebro.run()[0]

    if strategy.problems:
        common.fail(job, "runner_error", "; ".join(strategy.problems[:5]))
    common.finish(job, bt.__version__, frame, strategy.fills, [float(v) for v in strategy.curve], strategy.pending)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
