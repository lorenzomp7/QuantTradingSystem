"""
strategy/quant_model.py
=======================
Logica matematica e di trading.

Strategia di esempio: **Moving Average Crossover** (long-only).

    SMA_short(t) = media dei close sugli ultimi `short_window` periodi
    SMA_long(t)  = media dei close sugli ultimi `long_window` periodi

    signal(t) = 1  se SMA_short(t) > SMA_long(t)   (trend rialzista -> long)
              = 0  altrimenti                       (flat / in cash)

    Golden cross: signal passa da 0 a 1  -> BUY
    Death cross : signal passa da 1 a 0  -> SELL

Il backtest è vettorizzato con Pandas/NumPy ed evita il *look-ahead bias*:
il segnale calcolato sulla chiusura della barra t diventa un ordine eseguito
all'**open della barra t+1** (posizione = signal.shift(1), `execution =
"next_open"`). Con `execution = "close"` l'ordine si esegue al close della
barra del segnale: è il «cheat-on-close» di Backtrader, lasciato solo per
confronto. I costi di transazione sono in basis point su ogni variazione di
posizione e cadono sulla barra d'esecuzione (vedi `position_returns`).

Per aggiungere nuove strategie basta estendere `BaseStrategy` e
implementare `generate_signals()`: backtest e metriche sono riutilizzati.
"""

from __future__ import annotations

import copy
import dataclasses
import re
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any, ClassVar

import numpy as np
import pandas as pd

from strategy.metrics import (
    DEFAULT_BARS_PER_YEAR,
    effective_bars_per_year,
    round_trip_rows,
    round_trip_stats,
    round_trip_table,
    time_formatter,
    trade_confidence,
)

# Valore storico, lasciato per compatibilità: le metriche ora usano il numero
# di barre l'anno del mercato e dell'intervallo (vedi strategy/metrics.py).
TRADING_DAYS_PER_YEAR = DEFAULT_BARS_PER_YEAR

class InsufficientDataError(ValueError):
    """
    Dati troppo pochi perché la strategia calcoli il segnale («Dati insufficienti: servono almeno
    N barre, ricevute M.»). Sottoclasse di `ValueError`: chi intercetta `ValueError` non cambia; il
    bot la distingue da un errore vero e la mostra come «dati insufficienti».
    """


# Regole d'esecuzione degli ordini: all'open della barra dopo il segnale
# (predefinita) oppure al close della barra del segnale (solo per confronto).
EXECUTIONS = ("next_open", "close")


def check_execution(execution: str) -> str:
    """Valida la regola d'esecuzione (`ValueError` se non è tra `EXECUTIONS`)."""
    if execution not in EXECUTIONS:
        raise ValueError(f"execution deve essere uno di {list(EXECUTIONS)}, ricevuto {execution!r}.")
    return execution


def check_bps(name: str, value: float) -> float:
    """
    Valida un costo in punti base: numero finito con 0 <= valore < 10000.

    10000 bps sono il 100%: da lì in su `1 − costo` non è più positivo e
    l'equity diventerebbe nulla o negativa; NaN e infinito la renderebbero NaN.
    """
    if not (np.isfinite(value) and 0 <= value < 10_000):
        raise ValueError(f"{name} deve essere un numero finito tra 0 (compreso) e 10000 (escluso), ricevuto {value!r}.")
    return float(value)


def check_position_size(value: float) -> float:
    """
    Valida `position_size_pct`: numero finito con 0 < valore <= 100.

    È la quota della cassa investita a ogni BUY, come `POSITION_SIZE_PCT` del
    bot. 0 vorrebbe dire non investire mai e oltre 100 servirebbe la leva, che
    il backtest non modella.
    """
    try:
        ok = bool(np.isfinite(value)) and 0 < value <= 100
    except TypeError:
        ok = False
    if not ok:
        raise ValueError(
            f"position_size_pct deve essere un numero finito tra 0 (escluso) e 100 (compreso), ricevuto {value!r}."
        )
    return float(value)


# Limiti dei livelli d'uscita, in % del prezzo d'ingresso eseguito: (massimo, massimo compreso).
EXIT_LIMITS = {"stop_loss_pct": (100.0, False), "take_profit_pct": (1000.0, True), "trailing_pct": (100.0, False)}
EXIT_REASONS = ("signal", "stop_loss", "take_profit", "trailing_stop")
# Stop delle protezioni del bot (`ProtectionRisk`, al ciclo e al prezzo di mercato), distinto da `stop_loss`
# (stop della strategia, dentro la candela e al livello): lo produce solo il backtest a eventi, che conta i
# motivi su `EVENT_EXIT_REASONS`. Il vettorizzato resta su `EXIT_REASONS`.
RISK_STOP_REASON = "risk_stop_loss"
EVENT_EXIT_REASONS = EXIT_REASONS + (RISK_STOP_REASON,)
# Limiti della giornata (voce 86): entrano in `exit_reasons` del backtest a eventi solo con i limiti accesi,
# così le metriche senza limiti restano quelle di prima (`EVENT_EXIT_REASONS` non cambia).
RISK_DAILY_REASONS = ("risk_daily_loss", "risk_daily_profit")


def check_exit_level(name: str, value: float | None) -> float | None:
    """
    Valida un livello d'uscita (`stop_loss_pct`, `take_profit_pct`, `trailing_pct`).

    None = spento. Altrimenti numero finito con 0 < valore < 100 (stop e
    trailing: al 100% lo stop sarebbe a prezzo zero) o 0 < valore <= 1000 (target).
    """
    if value is None:
        return None
    hi, inclusive = EXIT_LIMITS[name]
    try:
        ok = bool(np.isfinite(value)) and value > 0 and (value <= hi if inclusive else value < hi)
    except TypeError:
        ok = False
    if not ok:
        bound = f"{hi:g} (compreso)" if inclusive else f"{hi:g} (escluso)"
        raise ValueError(f"{name} deve essere None o un numero finito tra 0 (escluso) e {bound}, ricevuto {value!r}.")
    return float(value)


def exit_levels(params) -> dict:
    """I livelli d'uscita attivi dei parametri (vuoto se sono tutti spenti)."""
    return {k: float(getattr(params, k)) for k in EXIT_LIMITS if getattr(params, k, None) is not None}


def resolve_position_size(requested: float | None, bot_default: float) -> float:
    """
    Quota della cassa per un backtest chiesto da API o dal sito senza server.

    Se la richiesta la indica vale quella (validata). Altrimenti vale quella
    del bot, limitata a [0, 100] come fa `core.engine._buy_quantity`; se il bot
    non investe (0) non c'è un backtest predefinito e va indicata: `ValueError`.
    """
    if requested is not None:
        return check_position_size(requested)
    pct = min(max(float(bot_default), 0.0), 100.0)
    if pct == 0:
        raise ValueError("il bot non investe: indica position_size_pct")
    return check_position_size(pct)


def start_position(index: pd.Index, start) -> int:
    """
    Posizione della prima barra con indice >= `start` (0 se `start` è None).

    `ValueError` se `start` non è una data o non è confrontabile con l'indice
    (per esempio ha un fuso orario e l'indice no, o viceversa).
    """
    if start is None:
        return 0
    try:
        return int(index.searchsorted(pd.Timestamp(start)))
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"start non confrontabile con le date dei dati: {start!r} (indice con fuso orario "
            f"{getattr(index, 'tz', None)}). Usa una data con lo stesso fuso dell'indice."
        ) from exc


# ============================================================== Parametri
@dataclass
class StrategyParams:
    short_window: int = 20
    long_window: int = 50
    initial_capital: float = 10_000.0
    fee_bps: float = 5.0            # costo per trade in basis point (5 bps = 0.05%)
    risk_free_rate: float = 0.0     # tasso risk-free annuo per lo Sharpe ratio
    execution: str = "next_open"    # "next_open" (open della barra dopo il segnale) o "close"
    slippage_bps: float = 0.0       # slippage sul prezzo d'esecuzione, a sfavore (consigliato 5)
    position_size_pct: float = 100.0  # quota della cassa investita a ogni BUY (come POSITION_SIZE_PCT del bot)
    # Uscite protettive, in % del prezzo d'ingresso eseguito (None = spente). Il bot le applica solo se impostate
    # (STOP_LOSS_PCT, TAKE_PROFIT_PCT, TRAILING_PCT; core.pipeline.StrategyExits, regola del backtest a eventi close).
    stop_loss_pct: float | None = None
    take_profit_pct: float | None = None
    trailing_pct: float | None = None

    def __post_init__(self) -> None:
        if self.short_window < 1 or self.long_window < 2:
            raise ValueError("Le finestre delle medie mobili devono essere positive.")
        if self.short_window >= self.long_window:
            raise ValueError("short_window deve essere strettamente minore di long_window.")
        if self.initial_capital <= 0:
            raise ValueError("initial_capital deve essere > 0.")
        check_bps("fee_bps", self.fee_bps)
        check_bps("slippage_bps", self.slippage_bps)
        check_execution(self.execution)
        check_position_size(self.position_size_pct)
        for name in EXIT_LIMITS:
            check_exit_level(name, getattr(self, name))


@dataclass
class BacktestResult:
    metrics: dict
    equity_curve: pd.Series = field(repr=False)
    trades: pd.DataFrame = field(repr=False)
    signals: pd.DataFrame = field(repr=False)
    # Buy & Hold sullo stesso periodo, capitale e regola d'esecuzione della strategia.
    benchmark_curve: pd.Series | None = field(default=None, repr=False)
    # Tabella dei trade (`metrics.round_trip_table`): netti di commissioni, quello aperto compreso.
    round_trips: pd.DataFrame | None = field(default=None, repr=False)
    # Riscaldamento degli indicatori (`BaseStrategy.warmup_report`, contratto I8); None se costruito a mano.
    warmup: dict | None = field(default=None, repr=False)

    def to_dict(self, tail: int | None = None) -> dict:
        """
        Serializzazione JSON-friendly (per le API).

        Ogni punto della curva include anche il benchmark Buy & Hold
        (`benchmark_curve`: stesso inizio della strategia, commissione
        d'ingresso compresa) e il flag `in_market` (posizione detenuta sulla
        barra): quando è 0 la strategia è in liquidità e l'equity resta
        piatta, cosa che la dashboard evidenzia. La curva parte dalla prima
        barra valutata: il riscaldamento degli indicatori non c'è.

        `trades` elenca le singole esecuzioni (BUY e SELL); `round_trips` i
        trade completi con rendimento netto, PnL, commissioni, MAE/MFE e
        `status` ("closed" o "open" per quello ancora aperto a fine periodo) ed
        `exit_reason` (`signal`, `stop_loss`, `take_profit`, `trailing_stop`;
        None per il trade aperto). Con un'uscita nella barra d'ingresso e
        `next_open` BUY e SELL hanno la stessa data (prima il BUY); con `close`
        il BUY ha la data della barra prima (quella del segnale, al cui close
        si compra) e il SELL quella della barra in cui avviene l'uscita.
        Le date sono `YYYY-MM-DD` con dati giornalieri e `isoformat()` (data e
        ora) con dati intraday, dove la sola data sarebbe uguale per tutte le
        barre di un giorno.

        `warmup` è il riscaldamento degli indicatori (`BaseStrategy.warmup_report`,
        contratto I8: solo tipi Python), uguale nel backtest a eventi.

        Alle metriche si aggiungono qui gli intervalli al 95% di expectancy e
        win rate, `expectancy_ci95_pct` e `win_rate_ci95_pct`, se non ci sono
        già: `backtest` li calcola solo con `confidence=True`, per non pagare
        il bootstrap a ogni backtest di una griglia.
        """
        eq = self.equity_curve if tail is None else self.equity_curve.tail(tail)
        n = len(eq)
        # Benchmark e posizione allineati alla curva per posizione (la curva è la coda della serie):
        # funziona anche con date duplicate nell'indice.
        benchmark = self.benchmark_curve
        if benchmark is None:                      # risultato costruito a mano, senza benchmark
            close = self.signals["close"].iloc[-len(self.equity_curve):]
            benchmark = self.metrics["initial_capital"] * close / close.iloc[0]
        bench = benchmark.to_numpy()[len(benchmark) - n:]
        in_market = self.signals["in_market"].to_numpy()[len(self.signals) - n:]
        fmt = time_formatter(self.signals.index)   # solo la data se giornaliero, data e ora se intraday
        closed = (
            self.round_trips.loc[self.round_trips["status"] == "closed", "net_pct"].tolist()
            if self.round_trips is not None and "expectancy_ci95_pct" not in self.metrics else []
        )
        metrics = self.metrics if "expectancy_ci95_pct" in self.metrics else {**self.metrics, **trade_confidence(closed)}
        return {
            "metrics": metrics,
            "equity_curve": [
                {
                    "date": fmt(d),
                    "equity": round(float(v), 2),
                    "benchmark": round(float(bench[i]), 2),
                    "in_market": int(in_market[i]),
                }
                for i, (d, v) in enumerate(eq.items())
            ],
            "trades": [
                {
                    "date": fmt(d),
                    "side": row["side"],
                    "price": round(float(row["price"]), 4),
                }
                for d, row in self.trades.iterrows()
            ],
            "round_trips": self._round_trips_json(fmt),
            "warmup": copy.deepcopy(self.warmup),
        }

    def _round_trips_json(self, fmt) -> list[dict]:
        """Tabella dei trade per il JSON: date scritte con `fmt`, numeri arrotondati, vuoti = None."""
        if self.round_trips is None:
            return []
        digits = {"entry_price": 4, "exit_price": 4, "gross_pct": 4, "net_pct": 4, "pnl": 2, "fees": 2,
                  "quantity": 6, "mae_pct": 4, "mfe_pct": 4}
        out = []
        for row in self.round_trips.to_dict("records"):
            item = {}
            for key, value in row.items():
                if key in ("entry_time", "exit_time"):
                    item[key] = fmt(value) if pd.notna(value) else None
                elif key in ("status", "exit_reason"):
                    item[key] = value if isinstance(value, str) else None
                elif pd.isna(value):
                    item[key] = None
                elif key == "bars":
                    item[key] = int(value)
                else:
                    item[key] = round(float(value), digits[key])
            out.append(item)
        return out


# ============================================================== Registro delle strategie
# Giro 10, voce 72, contratto I21: strategie scelte per nome (API, sito, studi, bot). Idea della registrazione
# con `__init_subclass__` da pyrobosim (MIT), codice nostro. Si registra solo una sottoclasse di `BaseStrategy`
# che dichiara `params_class` nel proprio corpo (opt-in esplicito): le classi di prova dei test no.
# Definito prima di `BaseStrategy` perché le strategie di questo modulo si registrano mentre si carica.
@dataclass(frozen=True)
class ParamSpec:
    """
    Parametro specifico di una strategia, come lo leggono API, sito e pagina: nome del campo della
    dataclass, etichetta, tipo (`"int"` o `"float"`) e limiti `lo`–`hi` (compresi, salvo `lo_open`/`hi_open`).
    """

    name: str
    label: str
    kind: str
    lo: float
    hi: float
    lo_open: bool = False
    hi_open: bool = False

    def check(self, value):
        """`value` (già int o float) se sta nei limiti, altrimenti ValueError con STRATEGY_RANGE_TEXT."""
        ok = ((value > self.lo if self.lo_open else value >= self.lo)
              and (value < self.hi if self.hi_open else value <= self.hi))
        if not ok:                                   # NaN compreso: ogni confronto è falso
            try:
                shown = format(value, "g")
            except (OverflowError, TypeError, ValueError):   # intero enorme (JSON di STRATEGY_PARAMS)
                shown = _received(str(value))
            text = STRATEGY_RANGE_TEXT.replace("{value:g}", "{value}")
            raise ValueError(text.format(
                field=self.name, lo=self.lo, hi=self.hi, value=shown,
                lo_side="escluso" if self.lo_open else "compreso", hi_side="escluso" if self.hi_open else "compreso"))
        return value


# Campi comuni a ogni dataclass di parametri (capitale, costi, esecuzione, quota, uscite): hanno i loro
# parametri nell'API e nel bot. Gli altri campi sono «specifici» e vanno descritti da `param_specs`.
COMMON_PARAM_FIELDS = ("initial_capital", "fee_bps", "risk_free_rate", "execution", "slippage_bps",
                       "position_size_pct", "stop_loss_pct", "take_profit_pct", "trailing_pct")
DEFAULT_STRATEGY = "moving_average_crossover"
STRATEGY_CHOICE_TEXT = "strategy deve essere uno di {choices}, ricevuto {received}"
STRATEGY_FIELDS_TEXT = "parametri sconosciuti per {strategy}: {unknown}; ammessi: {allowed}"
STRATEGY_INT_TEXT = "{field} deve essere un intero, ricevuto {raw!r}"
STRATEGY_NUMBER_TEXT = "{field} deve essere un numero"
STRATEGY_RANGE_TEXT = "{field} deve essere tra {lo:g} ({lo_side}) e {hi:g} ({hi_side}), ricevuto {value:g}"
_STRATEGY_NAME = re.compile(r"[a-z][a-z0-9_]{1,39}")
_REGISTRY: dict[str, type] = {}


def _register(cls: type) -> None:
    """
    Registra `cls` sotto `cls.name`. TypeError (all'import) se il nome non è valido, se `params_class` non è
    una dataclass con tutti i campi comuni o se `param_specs` non descrive, nello stesso ordine, i suoi campi
    specifici. Un nome già preso da un'altra classe è un TypeError, e così una `params_class` già usata da
    un'altra classe (`strategy_from_params` sceglie dal tipo dei parametri); la stessa `module.qualname`
    (reload del modulo) sostituisce la classe registrata.
    """
    name = cls.__dict__.get("name", getattr(cls, "name", None))
    where = f"{cls.__module__}.{cls.__qualname__}"
    if not isinstance(name, str) or not _STRATEGY_NAME.fullmatch(name):
        raise TypeError(f"{where}: nome di strategia non valido {name!r} (serve [a-z][a-z0-9_]{{1,39}})")
    pc = cls.params_class
    if not (isinstance(pc, type) and dataclasses.is_dataclass(pc)):
        raise TypeError(f"{where}: params_class deve essere una dataclass, ricevuto {pc!r}")
    names = [f.name for f in dataclasses.fields(pc)]
    missing = [n for n in COMMON_PARAM_FIELDS if n not in names]
    if missing:
        raise TypeError(f"{where}: a {pc.__name__} mancano i campi comuni {missing}")
    specific = [n for n in names if n not in COMMON_PARAM_FIELDS]
    specs = tuple(cls.param_specs)
    if [s.name for s in specs] != specific or any(s.kind not in ("int", "float") for s in specs):
        raise TypeError(f"{where}: param_specs deve descrivere, nello stesso ordine, i campi {specific} di "
                        f"{pc.__name__} (tipo int o float), ricevuto {[s.name for s in specs]}")
    old = _REGISTRY.get(name)
    if old is not None and f"{old.__module__}.{old.__qualname__}" != where:
        raise TypeError(f"strategia {name!r} già registrata da {old.__module__}.{old.__qualname__}")
    # `strategy_from_params` sceglie la strategia dal tipo dei parametri: due strategie con la stessa dataclass
    # farebbero girare la seconda come la prima, senza avvisi.
    for other_name, other in _REGISTRY.items():
        other_where = f"{other.__module__}.{other.__qualname__}"
        if other.params_class is pc and other_where != where:
            raise TypeError(f"{where}: {pc.__name__} è già la dataclass dei parametri di {other_where} "
                            f"({other_name!r}): ogni strategia ha la sua dataclass dei parametri")
    _REGISTRY[name] = cls


# ============================================================== Strategie
class BaseStrategy(ABC):
    """Interfaccia comune a tutte le strategie."""

    name: str = "base"
    # Registro (contratto I21): etichetta e descrizione per /api/strategies, dataclass dei parametri e
    # parametri specifici. Dichiarare `params_class` nel corpo della classe la registra (`_register`).
    label: ClassVar[str] = ""
    description: ClassVar[str] = ""
    params_class: ClassVar[type | None] = None
    param_specs: ClassVar[tuple[ParamSpec, ...]] = ()
    # Colonne di `generate_signals` che sono indicatori, per `warmup_report`. None = tutte le colonne numeriche
    # aggiunte ai dati, tolte `signal`, `position` e `in_market`: va dichiarato da chi aggiunge altre colonne.
    indicator_columns: tuple[str, ...] | None = None

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        if "params_class" in cls.__dict__:      # opt-in esplicito: le sottoclassi dei test non si registrano
            _register(cls)

    def __init__(self, params: StrategyParams | None = None) -> None:
        self.params = params or StrategyParams()

    @abstractmethod
    def generate_signals(self, data: pd.DataFrame) -> pd.DataFrame:
        """
        Deve restituire una copia di `data` con almeno le colonne:
            signal   -> posizione desiderata (0 = flat, 1 = long)
            position -> variazione di signal (+1 = BUY, -1 = SELL, 0 = hold)
        """

    def warmup_bars(self) -> int:
        """
        Barre iniziali in cui gli indicatori non sono ancora definiti e la
        strategia non può avere un segnale. Il backtest non le valuta: equity,
        metriche e Buy & Hold partono dalla barra con questo indice.
        """
        return 0

    def warmup_report(self, data: pd.DataFrame, signals: pd.DataFrame | None = None) -> dict:
        """
        Riscaldamento degli indicatori sui dati ricevuti (contratto I8), solo tipi Python:

            {"indicators": {nome: {"nan_bars", "first_valid", "first_valid_time"}}, "ready_bar"}

        `nan_bars` = barre con l'indicatore NaN su tutta la serie, `first_valid` = posizione della
        prima barra con l'indicatore definito e `first_valid_time` la sua data, scritta come le date
        della curva (`metrics.time_formatter`); None se l'indicatore non è mai definito.
        `ready_bar` = prima barra con tutti gli indicatori definiti (0 senza indicatori, None se mai):
        per le strategie di `strategy/` è `warmup_bars()` (`tests/test_warmup.py`).

        Gli indicatori sono `indicator_columns` o, se None, le colonne numeriche che
        `generate_signals` aggiunge ai dati, tolte `signal`, `position` e `in_market`. Una
        strategia che aggiunge colonne che non sono indicatori (forze, punteggi, valori già
        riempiti con 0) deve dichiarare `indicator_columns`; un nome assente dall'uscita di
        `generate_signals` è un `ValueError`. Su dati puliti `ready_bar` = `warmup_bars()`; con NaN
        nei dati dopo il riscaldamento `nan_bars` supera `first_valid` dell'indicatore. `signals`
        (facoltativo) è l'uscita di `generate_signals(data)` già calcolata. Usa solo le barre
        ricevute: il rapporto su `data[:t+1]` è quello della serie intera ristretto a quelle barre.
        """
        sig = self.generate_signals(data) if signals is None else signals
        if self.indicator_columns is not None:
            absent = [c for c in self.indicator_columns if c not in sig.columns]
            if absent:
                raise ValueError(f"{type(self).__name__}.indicator_columns: colonne assenti in generate_signals {absent}.")
            cols = list(self.indicator_columns)
        else:
            cols = [c for c in sig.columns
                    if c not in data.columns and c not in ("signal", "position", "in_market")
                    and pd.api.types.is_numeric_dtype(sig[c]) and not pd.api.types.is_bool_dtype(sig[c])]
        index = sig.index
        fmt = time_formatter(index) if isinstance(index, pd.DatetimeIndex) else str
        indicators = {}
        for c in cols:
            valid = sig[c].notna().to_numpy()
            first = int(np.argmax(valid)) if valid.any() else None
            indicators[str(c)] = {
                "nan_bars": int((~valid).sum()),
                "first_valid": first,
                "first_valid_time": None if first is None else str(fmt(index[first])),
            }
        ready = sig[cols].notna().all(axis=1).to_numpy() if cols else np.ones(len(sig), dtype=bool)
        return {"indicators": indicators, "ready_bar": int(np.argmax(ready)) if ready.any() else None}

    # -------------------------------------------------------- Live signal
    def latest_signal(self, data: pd.DataFrame) -> dict:
        """Ultimo segnale disponibile, usato dal bot live a ogni ciclo."""
        sig = self.generate_signals(data)
        last = sig.iloc[-1]
        action = {1: "BUY", -1: "SELL"}.get(int(last["position"]), "HOLD")
        out = {
            "timestamp": sig.index[-1].isoformat(),
            "close": round(float(last["close"]), 4),
            "signal": int(last["signal"]),
            "action": action,
        }
        for col in ("sma_short", "sma_long"):
            if col in sig.columns and pd.notna(last[col]):
                out[col] = round(float(last[col]), 4)
        return out

    # ----------------------------------------------------------- Backtest
    def backtest(
        self,
        data: pd.DataFrame,
        bars_per_year: int | None = None,
        start: str | pd.Timestamp | None = None,
        confidence: bool = False,
        lens: pd.DataFrame | None = None,
        lens_interval=None,
    ) -> BacktestResult:
        """
        Backtest vettorizzato. `bars_per_year` è il fattore di annualizzazione
        (es. `metrics.bars_per_year("5m", "crypto")`); se manca si misura
        dalle date della serie.

        Il segnale della barra t si esegue sulla barra t+1, al suo open
        (`execution="next_open"`) o al close di t (`"close"`). Un segnale che
        cambia sull'ultima barra non si esegue: resta in `pending_order`.

        La valutazione comincia dalla barra t0 = la più tarda tra il
        riscaldamento (`warmup_bars()`) e `start` (data: prima barra con
        indice >= start). Le barre prima servono solo agli indicatori: equity,
        metriche, curva e Buy & Hold partono da t0, senza posizione; il primo
        ordine possibile si esegue sulla barra t0+1. Il Buy & Hold compra su
        t0+1 con la stessa regola d'esecuzione, la stessa commissione e lo
        stesso slippage, e non vende. `slippage_bps` sposta ogni prezzo
        eseguito a sfavore: acquisti a R·(1 + s), vendite a R·(1 − s).

        `position_size_pct` (w = quota / 100) è la parte della cassa investita
        a ogni BUY, come `POSITION_SIZE_PCT` del bot (`core.engine._buy_quantity`):
        il resto sta in liquidità e la posizione **non** si ribilancia fino
        alla vendita (vedi `scale_exposure`). La commissione d'ingresso è
        w·E·c sulla cassa E; il bot la paga sul controvalore w·E/(1 + c), cioè
        w·E·c/(1 + c): la differenza è dell'ordine di c² (5 bps -> 0,000025%).
        Il Buy & Hold resta al 100% del capitale. La quantità fissa del bot
        (`TRADE_QUANTITY`) qui non è modellata: la fa il backtest a eventi
        (`backtest/event_driven.py`), che usa lo stesso PaperBroker del bot e la
        cui parità con questo backtest, tolto il fattore delle commissioni, è
        verificata in `tests/test_event_driven.py`.

        `stop_loss_pct`, `take_profit_pct` e `trailing_pct` (None = spenti)
        aggiungono uscite protettive, calcolate da `position_path`: livelli in %
        del prezzo d'ingresso eseguito, regola prudente se una candela tocca
        stop e target, uscita all'open se apre oltre il livello, nessun rientro
        finché il segnale non torna a 0. Servono le colonne `high` e `low`.
        Il bot li applica solo se impostati (`STOP_LOSS_PCT`, `TAKE_PROFIT_PCT`,
        `TRAILING_PCT`), dalla candela chiusa dopo quella dell'acquisto: è la regola
        del backtest a eventi con `execution="close"` (`core.pipeline.EXIT_BOT_RULE`).
        Il Buy & Hold resta senza stop. Con stop attivi le metriche
        hanno anche `exit_reasons` (conteggio dei trade chiusi per motivo);
        senza, la chiave non c'è.

        `lens` (facoltativa): candele più fini (colonne `high` e `low`) che decidono
        solo le barre ambigue, dove una candela tocca stop e target (vedi
        `position_path`); senza, vale la regola prudente. `lens_interval` è la
        durata nominale delle barre (`"1d"`, `"1h"`…, vedi `lens_duration`), che
        serve per la finestra dell'ultima barra. Con la lente le metriche
        hanno `lens` = `{"used", "ambiguous_bars", "resolved", "unresolved"}`;
        senza, la chiave non c'è e i risultati sono quelli di prima.

        Con `confidence=True` le metriche hanno anche `expectancy_ci95_pct` e
        `win_rate_ci95_pct` (bootstrap, vedi `metrics.trade_confidence`);
        altrimenti li aggiunge solo `BacktestResult.to_dict()`.
        """
        p = self.params
        execution = check_execution(getattr(p, "execution", "next_open"))
        sig = self.generate_signals(data)
        warmup_info = self.warmup_report(data, sig)
        if execution == "next_open" and "open" not in sig.columns:
            raise ValueError(
                "Con execution='next_open' serve la colonna 'open'; senza open usa execution='close'."
            )

        # Inizio della valutazione: dopo il riscaldamento e non prima di `start`.
        n = len(sig)
        warmup = int(self.warmup_bars())
        first = start_position(sig.index, start)
        t0 = max(warmup, first)
        if t0 >= n:
            raise ValueError(
                f"Nessuna barra da valutare: {n} barre, riscaldamento {warmup}, inizio richiesto {start!r}."
            )

        # Posizione effettivamente detenuta: segnale della barra prima (no look-ahead),
        # nessuna posizione fino a t0 compresa.
        held_all = sig["signal"].shift(1).fillna(0.0).astype(float)
        held_all.iloc[: t0 + 1] = 0.0

        close = sig["close"].iloc[t0:]
        open_ = sig["open"].iloc[t0:] if "open" in sig.columns else None
        high = sig["high"].iloc[t0:] if "high" in sig.columns else None
        low = sig["low"].iloc[t0:] if "low" in sig.columns else None
        slippage = float(getattr(p, "slippage_bps", 0.0))
        levels = exit_levels(p)

        # Rendimenti, cambi di posizione e prezzo eseguito: commissione sulla barra d'esecuzione.
        # Con stop attivi la posizione effettiva può chiudersi prima del segnale.
        path = position_path(close, open_, held_all.iloc[t0:], p.fee_bps, execution, slippage,
                             high=high, low=low, lens=lens, lens_interval=lens_interval, **levels)
        strat_ret, held = path.returns, path.held
        held_all.iloc[t0:] = held.to_numpy()
        sig["in_market"] = held_all.astype(int)
        # Quota della cassa investita a ogni BUY: al 100% (predefinito) non si tocca nulla.
        exposure = check_position_size(getattr(p, "position_size_pct", 100.0)) / 100
        if exposure != 1.0:
            strat_ret = pd.Series(scale_exposure(strat_ret.to_numpy(), path.entries, exposure), index=strat_ret.index)
        equity = p.initial_capital * (1 + strat_ret).cumprod()
        equity.name = "equity"

        # Buy & Hold sullo stesso periodo: compra sulla barra t0+1 come farebbe la strategia.
        bench_held = pd.Series(1.0, index=close.index)
        bench_held.iloc[0] = 0.0
        bench_ret, _, _ = position_returns(close, open_, bench_held, p.fee_bps, execution, slippage)
        benchmark = p.initial_capital * (1 + bench_ret).cumprod()
        benchmark.name = "benchmark"

        trades = path_trades(path, execution)

        # Segnale cambiato sull'ultima barra: ordine in attesa, non un trade. Una posizione chiusa
        # da uno stop con il segnale ancora a 1 non è un BUY in attesa (serve un nuovo segnale).
        diff = int(sig["signal"].iloc[-1]) - int(held.iloc[-1])
        pending = "BUY" if diff > 0 and not path.blocked_at_end else "SELL" if diff < 0 else None

        metrics = compute_metrics(
            strategy_returns=strat_ret,
            asset_returns=bench_ret,
            equity=equity,
            trades=trades,
            initial_capital=p.initial_capital,
            risk_free_rate=p.risk_free_rate,
            bars_per_year=bars_per_year,
            fee_bps=p.fee_bps,
            positions=held,
            confidence=confidence,
        )
        round_trips = round_trip_table(
            trades, equity.index, p.fee_bps, initial_capital=p.initial_capital,
            high=high, low=low, close=close, execution=execution, exposure=exposure,
        )
        if levels:
            closed = round_trips.loc[round_trips["status"] == "closed", "exit_reason"]
            metrics["exit_reasons"] = {r: int((closed == r).sum()) for r in EXIT_REASONS}
        if path.lens is not None:
            metrics["lens"] = dict(path.lens)
        metrics["warmup_bars"] = warmup
        metrics["data_start"] = time_formatter(sig.index)(sig.index[0])
        metrics["pending_order"] = pending
        metrics["open_missing_bars"] = (
            int(_reference_price(close.to_numpy(dtype=float), open_.to_numpy(dtype=float), execution)[1].sum())
            if execution == "next_open" else 0
        )
        metrics["strategy"] = self.name
        metrics["params"] = asdict(p)
        return BacktestResult(metrics=metrics, equity_curve=equity, trades=trades, signals=sig,
                              benchmark_curve=benchmark, round_trips=round_trips, warmup=warmup_info)


class MovingAverageCrossover(BaseStrategy):
    """Strategia trend-following basata sull'incrocio di due SMA."""

    name = "moving_average_crossover"
    label = "Incrocio di medie mobili (SMA)"
    description = ("Long quando la media mobile semplice breve è sopra quella lunga, altrimenti in liquidità; "
                   "il segnale alla chiusura di una candela diventa un ordine sulla candela dopo.")
    params_class = StrategyParams
    # Stessi limiti dei Query di /api/backtest.
    param_specs = (ParamSpec("short_window", "SMA breve", "int", 1, 400),
                   ParamSpec("long_window", "SMA lunga", "int", 2, 500))

    def warmup_bars(self) -> int:
        """La SMA lunga è definita dalla barra `long_window − 1`."""
        return self.params.long_window - 1

    def generate_signals(self, data: pd.DataFrame) -> pd.DataFrame:
        if "close" not in data.columns:
            raise ValueError("Il DataFrame deve contenere la colonna 'close'.")
        if len(data) < self.params.long_window:
            raise InsufficientDataError(
                f"Dati insufficienti: servono almeno {self.params.long_window} barre, "
                f"ricevute {len(data)}."
            )

        df = data.copy()
        df["sma_short"] = df["close"].rolling(self.params.short_window, min_periods=self.params.short_window).mean()
        df["sma_long"] = df["close"].rolling(self.params.long_window, min_periods=self.params.long_window).mean()

        # Segnale valido solo quando entrambe le medie sono definite.
        valid = df["sma_long"].notna()
        df["signal"] = np.where(valid & (df["sma_short"] > df["sma_long"]), 1, 0)
        df["position"] = df["signal"].diff().fillna(0).astype(int)
        return df


# ============================================================= Esecuzione
def check_close(close: np.ndarray, index: pd.Index | None = None) -> None:
    """`ValueError` se un close del periodo valutato non è finito o non è positivo."""
    with np.errstate(invalid="ignore"):
        bad = ~(np.isfinite(close) & (close > 0))
    if bad.any():
        i = int(np.argmax(bad))
        where = f" ({index[i]})" if index is not None else ""
        raise ValueError(
            f"Prezzo close non valido nel periodo valutato: {int(bad.sum())} barre con close non finito o <= 0, "
            f"la prima alla posizione {i}{where}."
        )


def _reference_price(close: np.ndarray, open_: np.ndarray | None, execution: str) -> tuple[np.ndarray, np.ndarray]:
    """
    Prezzo di riferimento R_t dell'ordine eseguito sulla barra t e barre senza open valido.

    `next_open`: R_t = open(t); se l'open manca (NaN, infinito o <= 0) si ripiega su
    close(t-1). `close`: R_t = close(t-1). Sulla prima barra non c'è un close
    precedente e si usa il close della barra stessa.
    """
    prev_close = np.empty_like(close)
    prev_close[0] = close[0]
    prev_close[1:] = close[:-1]
    if execution == "close":
        return prev_close, np.zeros(close.shape, dtype=bool)
    if open_ is None:
        raise ValueError("Con execution='next_open' serve la serie degli open; senza open usa execution='close'.")
    with np.errstate(invalid="ignore"):
        missing = ~(np.isfinite(open_) & (open_ > 0))   # NaN, infinito o non positivo
    return np.where(missing, prev_close, open_), missing


def _returns_core(close: np.ndarray, ref: np.ndarray, held: np.ndarray, fee: float, slip: float):
    """
    Formula unica del backtest, in numpy. `close` e `ref` hanno una riga
    (barre); `held` può avere più righe (una per combinazione di parametri).

    Con h = posizione detenuta, Δ_t = h_t − h_{t-1} (h prima della serie = 0):
        P_t = R_t · (1 + slip · segno(Δ_t))            prezzo eseguito
        g_t = P_t / C_{t-1} − 1  (0 sulla prima barra)  dal close precedente all'esecuzione
        d_t = C_t / P_t − 1                             dall'esecuzione al close
        r_t = (1 + h_{t-1}·g_t) · (1 + h_t·d_t) · (1 − fee·|Δ_t|) − 1
    """
    prev_held = np.zeros_like(held)
    prev_held[..., 1:] = held[..., :-1]
    delta = held - prev_held
    price = ref * (1 + slip * np.sign(delta))
    prev_close = np.empty_like(close)
    prev_close[0] = close[0]
    prev_close[1:] = close[:-1]
    gap = price / prev_close - 1
    gap[..., 0] = 0.0
    intrabar = close / price - 1
    turnover = np.abs(delta)
    returns = (1 + prev_held * gap) * (1 + held * intrabar) * (1 - fee * turnover) - 1
    return returns, turnover, price


@dataclass
class PositionPath:
    """
    Percorso della posizione calcolato da `position_path`.

    `returns`, `turnover` e `price` come `position_returns`; `held` è la
    posizione effettiva a fine barra (0 dopo un'uscita protettiva);
    `exit_reason` = {posizione della barra: motivo} delle uscite protettive;
    `same_bar` = {posizione della barra: prezzo d'ingresso eseguito} dei trade
    aperti e chiusi nella stessa barra di rendimento (turnover 2: BUY e poi
    SELL, `price` è quello della vendita); `blocked_at_end` è vero se
    l'ultima barra è fuori per uno stop mentre il segnale era ancora a 1.
    `lens` = conteggi della lente (`{"used", "ambiguous_bars", "resolved",
    "unresolved"}`, vedi `position_path`) se è stata passata, altrimenti None.
    """

    returns: pd.Series
    turnover: pd.Series
    price: pd.Series
    held: pd.Series
    exit_reason: dict = field(default_factory=dict)
    same_bar: dict = field(default_factory=dict)
    blocked_at_end: bool = False
    lens: dict | None = None

    @property
    def entries(self) -> np.ndarray:
        """Barre con un BUY eseguito (anche quelle con ingresso e uscita nella stessa barra)."""
        mask = (self.held.to_numpy() > 0) & (self.turnover.to_numpy() > 0)
        if self.same_bar:
            mask[list(self.same_bar)] = True
        return mask


# Tolleranza relativa del controllo delle sottocandele della lente (massimo <= massimo della barra, minimo >=
# minimo della barra): copre gli arrotondamenti tra serie a intervalli diversi, non dati diversi.
LENS_TOLERANCE = 1e-6


def _bar_exit(o, h, l, stop_fixed, trail, target, *, gap: bool, cap: bool, lens_bar=None, peak=None):
    """
    Uscita protettiva su **una** barra, funzione pura usata dal vettorizzato
    (`_protective_exits`) e dal backtest a eventi (`backtest/event_driven.py`).

    `o`, `h`, `l`: open (già ripiegato sul close precedente se manca), massimo e
    minimo della barra. `stop_fixed`, `trail`, `target`: livelli d'inizio barra
    (None = spento); lo stop attivo è il più alto tra fisso e trailing. `gap`:
    controllare il gap all'apertura (non sulla barra d'ingresso con `next_open`).
    `cap`: barra d'ingresso con `next_open`, stop a min(livello, open).
    `lens_bar`: None (nessuna lente) o funzione senza argomenti che restituisce
    le sottocandele della barra `(massimi, minimi)` già controllate, o None se
    mancano, sono incoerenti o incomplete; si chiama solo se la barra è ambigua.
    `peak`: picco d'inizio barra del trailing (None se il trailing è spento).

    Restituisce `(uscita, lente)`: uscita = `(prezzo di riferimento X, motivo)`
    o None; lente = None se la barra non è ambigua, altrimenti `"resolved"`
    (decisa dalle sottocandele) o `"unresolved"` (regola prudente: stop).
    Ordine: gap all'apertura (open oltre lo stop o il target: all'open); poi,
    se il minimo tocca lo stop e il massimo il target (barra ambigua), la lente
    o lo stop; poi stop; poi target.

    Con la lente decide la prima sottocandela che tocca **un solo** livello. Non
    decidono, e vale la regola prudente contata come `"unresolved"`: una
    sottocandela che tocca entrambi i livelli (l'ordine dentro non si sa); con il
    trailing, una sottocandela precedente a quella che decide con il massimo
    sopra il picco d'inizio barra (il picco salirebbe e con esso il trailing: la
    regola resta per barra, picco dai massimi delle barre precedenti, e non si
    cambia solo sulle barre ambigue).
    """
    if trail is not None and (stop_fixed is None or trail > stop_fixed):
        level, why = trail, "trailing_stop"
    else:
        level, why = stop_fixed, "stop_loss"
    if gap:
        if level is not None and o <= level:
            return (o, why), None
        if target is not None and o >= target:
            return (o, "take_profit"), None
    stop_hit = level is not None and l <= level
    if stop_hit:
        # Barra d'ingresso con `next_open`: se lo slippage supera sl/(1 − sl) (cioè sl < s/(1 + s)) il livello
        # P_in(1 − sl) = O(1 + s)(1 − sl) supera l'open (e magari il massimo), un prezzo mai scambiato: si esce
        # all'open, come fa `close`, dove il gap all'apertura lo controlla già.
        stop = (min(level, o) if cap else level, why)
        if target is not None and h >= target:          # barra ambigua: stop e target nella stessa candela
            sub = lens_bar() if lens_bar is not None else None
            if sub is not None:
                for sub_high, sub_low in zip(*sub):
                    touch_stop, touch_target = sub_low <= level, sub_high >= target
                    if touch_stop and touch_target:     # tocca entrambi: la lente non decide
                        break
                    if touch_stop:
                        return stop, "resolved"
                    if touch_target:
                        return (target, "take_profit"), "resolved"
                    if peak is not None and sub_high > peak:
                        break                           # nuovo picco prima della decisione: la lente non decide
            return stop, "unresolved"
        return stop, None
    if target is not None and h >= target:
        return (target, "take_profit"), None
    return None, None


def check_lens(lens) -> pd.DataFrame:
    """
    Valida la lente: DataFrame con colonne `high` e `low` e indice in ordine
    crescente (`ValueError` altrimenti). Le righe con valori mancanti restano:
    rendono incoerente la barra in cui cadono.
    """
    if not isinstance(lens, pd.DataFrame):
        raise ValueError(f"lens deve essere un DataFrame con colonne 'high' e 'low', ricevuto {type(lens).__name__}.")
    missing = [c for c in ("high", "low") if c not in lens.columns]
    if missing:
        raise ValueError(f"lens deve avere le colonne 'high' e 'low' (mancano {missing}).")
    if not lens.index.is_monotonic_increasing:
        raise ValueError("lens deve avere l'indice in ordine crescente (sottocandele in ordine di tempo).")
    return lens


# Durate di calendario delle candele da un giorno in su (rispettano l'ora legale con indici con fuso orario).
_CALENDAR_INTERVALS = {"1d": pd.DateOffset(days=1), "5d": pd.DateOffset(days=5), "1wk": pd.DateOffset(weeks=1),
                       "1mo": pd.DateOffset(months=1), "3mo": pd.DateOffset(months=3)}


def lens_duration(interval):
    """
    Durata nominale di una barra per la finestra della lente: None, un intervallo
    di Yahoo (`"5m"`, `"1h"`, `"1d"`, `"1wk"`, `"1mo"`…), un `pd.Timedelta`
    positivo o un `pd.DateOffset`. Da un giorno in su è di calendario
    (`DateOffset`: il 31 marzo con l'ora legale dura 23 ore, un mese 28–31
    giorni); intraday è `utils.data_fetcher.interval_timedelta`. `ValueError`
    per altri valori.
    """
    if interval is None or isinstance(interval, pd.DateOffset):
        return interval
    if isinstance(interval, pd.Timedelta):
        if interval <= pd.Timedelta(0):
            raise ValueError(f"lens_interval deve essere una durata positiva, ricevuto {interval!r}.")
        return interval
    if isinstance(interval, str):
        if interval in _CALENDAR_INTERVALS:
            return _CALENDAR_INTERVALS[interval]
        # Import locale: nessun ciclo d'import a livello di modulo.
        from utils.data_fetcher import _INTERVAL_MINUTES, interval_timedelta
        if interval in _INTERVAL_MINUTES:
            return interval_timedelta(interval)
    raise ValueError(
        f"lens_interval deve essere None, un intervallo (5m, 1h, 1d, 1wk, 1mo…), un pd.Timedelta positivo o un "
        f"pd.DateOffset, ricevuto {interval!r}."
    )


def _lens_reader(index: pd.Index, lens: pd.DataFrame, hi: np.ndarray, lo: np.ndarray, duration=None):
    """
    `bar(t)` -> funzione senza argomenti per `_bar_exit`: sottocandele della barra t
    `(massimi, minimi)` o None se mancano, sono incoerenti o incomplete.

    Finestra della barra t: [inizio di t, fine di t), con fine = inizio di t+1, o
    inizio di t + `duration` se è più vicina (`lens_duration`, la durata nominale
    dichiarata). Senza durata l'ultima barra non ha finestra (lente non usata, la
    barra resta `unresolved`); con la durata la finestra di una barra non dipende
    né dalle barre dopo né dall'inizio della valutazione. Mai quelle della barra
    t+1. Limiti: con sessioni a cavallo della mezzanotte (futures, alcuni cambi)
    o dati fuori orario nella lente, le sottocandele nella finestra non sono la
    sessione della barra: escono dagli estremi (incoerenti) o non li riproducono
    (incomplete), e vale la regola prudente.

    Controllo: almeno una sottocandela, nessun valore mancante, massimo >= minimo
    in ogni sottocandela; massimo <= massimo della barra e minimo >= minimo della
    barra (coerenti) e massimo >= massimo della barra e minimo <= minimo della
    barra (complete: la lente deve mostrare entrambi i tocchi, altrimenti i dati
    mancanti farebbero vincere il livello che si vede), tutto con tolleranza
    relativa `LENS_TOLERANCE`.
    """
    check_lens(lens)
    idx = pd.Index(index)
    sub_index = lens.index
    sub_high = lens["high"].to_numpy(dtype=float)
    sub_low = lens["low"].to_numpy(dtype=float)
    try:
        sub_index.searchsorted(idx[:1])
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"lens non confrontabile con le date delle barre (fuso orario della lente {getattr(sub_index, 'tz', None)},"
            f" delle barre {getattr(idx, 'tz', None)}): usa lo stesso fuso."
        ) from exc
    tol = LENS_TOLERANCE

    def bar(t: int):
        def read():
            start = idx[t]
            end = start + duration if duration is not None else None
            if t + 1 < len(idx) and (end is None or idx[t + 1] < end):
                end = idx[t + 1]
            if end is None:                              # ultima barra senza durata dichiarata
                return None
            a = int(sub_index.searchsorted(start, side="left"))
            b = int(sub_index.searchsorted(end, side="left"))
            if b <= a:
                return None
            hs, ls = sub_high[a:b], sub_low[a:b]
            if not (np.isfinite(hs).all() and np.isfinite(ls).all()) or (hs < ls).any():
                return None
            top, bottom = hs.max(), ls.min()
            if top > hi[t] * (1 + tol) or bottom < lo[t] * (1 - tol):          # incoerenti
                return None
            if top < hi[t] * (1 - tol) or bottom > lo[t] * (1 + tol):          # incomplete
                return None
            return hs, ls
        return read

    return bar


def exit_bars(c: np.ndarray, o: np.ndarray | None, high: np.ndarray, low: np.ndarray):
    """
    Open, massimo e minimo usati dalle uscite protettive (anche dal backtest a eventi):
    open mancante (NaN, infinito o <= 0) o assente = close precedente (sulla prima barra il
    close stesso), massimo e minimo mancanti (NaN) = max(O, C) e min(O, C).
    """
    prev_close = np.concatenate((c[:1], c[:-1]))
    if o is None:
        opens = prev_close
    else:
        with np.errstate(invalid="ignore"):
            opens = np.where(np.isfinite(o) & (o > 0), o, prev_close)
    hi = np.where(np.isnan(high), np.maximum(opens, c), high)
    lo = np.where(np.isnan(low), np.minimum(opens, c), low)
    return opens, hi, lo


def _protective_exits(c, o, h, l, ref, held, execution, slip, sl, tp, tr, lens_bar=None):
    """
    Uscite protettive: ({barra: (prezzo di riferimento X, motivo)}, conteggi della
    lente). Ciclo solo sui tratti in posizione, fermandosi al primo tocco di ogni
    tratto; la regola di una barra è `_bar_exit`.

    Ingresso P_in = R_a·(1 + s) sulla barra a. SL = P_in(1 − sl), TP = P_in(1 + tp),
    picco_t = max(P_in, H_a … H_{t−1}) (il massimo della barra t entra da t+1),
    TR_t = picco_t(1 − tr), L_t = max degli stop attivi. Per ogni barra, in ordine:
    gap all'apertura (O ≤ L o O ≥ TP: uscita all'open; non sulla barra d'ingresso
    con `next_open`, che apre con l'ordine), minimo ≤ L (allo stop, anche se il
    massimo tocca il target: regola prudente, salvo la lente `lens_bar`; sulla
    barra d'ingresso con `next_open` a min(L, O), perché se s > sl/(1 − sl) L
    supera l'open), massimo ≥ TP (al target).
    """
    n = len(c)
    out = {}
    stats = {"ambiguous_bars": 0, "resolved": 0, "unresolved": 0}
    prev = np.concatenate(([0.0], held[:-1]))
    starts = np.flatnonzero((held > 0) & (prev == 0))
    for a in starts:
        p_in = ref[a] * (1 + slip)
        stop_fixed = p_in * (1 - sl) if sl is not None else None
        target = p_in * (1 + tp) if tp is not None else None
        peak = p_in
        t = a
        while t < n and held[t] > 0:
            trail = peak * (1 - tr) if tr is not None else None
            entry_next_open = t == a and execution == "next_open"
            hit, lens_state = _bar_exit(o[t], h[t], l[t], stop_fixed, trail, target, gap=not entry_next_open,
                                        cap=entry_next_open, lens_bar=lens_bar(t) if lens_bar is not None else None,
                                        peak=peak if tr is not None else None)
            if lens_state is not None:
                stats["ambiguous_bars"] += 1
                stats[lens_state] += 1
            if hit is not None:
                out[t] = hit
                break
            peak = max(peak, h[t])
            t += 1
    return out, stats


def position_path(
    close: pd.Series,
    open_: pd.Series | None,
    held: pd.Series,
    fee_bps: float,
    execution: str = "next_open",
    slippage_bps: float = 0.0,
    *,
    high: pd.Series | None = None,
    low: pd.Series | None = None,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    trailing_pct: float | None = None,
    lens: pd.DataFrame | None = None,
    lens_interval=None,
) -> PositionPath:
    """
    Unica fonte di rendimenti, costi, prezzi e posizione effettiva del backtest.

    `held` è la posizione voluta dal segnale (h_t = segnale di t-1). Senza
    stop (tutti None) il risultato è quello di `_returns_core`, la formula di
    `position_returns`, e nessun codice delle uscite protettive viene eseguito.

    Con stop attivi (servono `high` e `low`, altrimenti `ValueError`):
    * le percentuali si misurano dal prezzo d'ingresso eseguito P_in = R_a·(1 + s);
    * trailing: picco = max(P_in, massimi delle barre **precedenti** del trade), niente
      look-ahead; lo stop effettivo è il più alto tra fisso e trailing;
    * a ogni barra: open oltre il livello -> uscita all'open (gap); minimo allo stop ->
      uscita allo stop, anche se il massimo tocca il target (regola prudente); massimo al
      target -> uscita al target;
    * con `next_open` la barra d'ingresso controlla solo minimo e massimo; con `close`
      anche il gap, perché tutta la barra è in posizione. Il livello P_in(1 − sl) supera
      l'open quando lo slippage è maggiore di sl/(1 − sl), cioè sl (o tr) < s/(1 + s): con
      s = sl = 1% resta sotto (0,9999·O). Con `next_open` l'uscita da stop o trailing sulla
      barra d'ingresso è quindi a min(livello, open), mai sopra l'open, come con `close`; il
      target non ha questo limite (sta sempre sopra P_in);
    * la barra dell'uscita da segnale non si controlla (si vende all'open, prima del resto);
    * dopo l'uscita si resta fuori finché il segnale non torna a 0: un tratto con segnale 1
      dà al massimo un trade;
    * l'uscita è una vendita normale al prezzo X: eseguita a X·(1 − s), con commissione.
      Se avviene nella barra d'ingresso (`same_bar`) il rendimento della barra è
      (X(1 − s)/P_in)·(1 − c)² − 1 e il turnover 2.
    Massimo o minimo mancanti (NaN) valgono max(O, C) e min(O, C); un open mancante vale
    il close precedente, come nel prezzo di riferimento.

    `lens` (facoltativa, solo con stop attivi): candele più fini (colonne `high` e
    `low`, indice in ordine crescente con le stesse date delle barre) per le sole
    **barre ambigue**, quelle che senza gap all'apertura toccano stop (fisso o
    trailing) e target nella stessa candela. Si percorrono in ordine le sottocandele
    della barra (finestra [inizio t, min(inizio t+1, inizio t + durata)), con la
    durata da `lens_interval`, vedi `lens_duration` e `_lens_reader`; senza
    `lens_interval` l'ultima barra non usa la lente) controllate e complete: la prima
    che tocca un solo livello decide l'uscita, allo stop o al target come sempre.
    Sottocandele mancanti, incoerenti o incomplete, una che tocca entrambi i livelli,
    nessuna che ne tocchi uno o (con il trailing) un nuovo picco prima della decisione
    -> regola prudente. Livelli e picco del trailing restano quelli d'inizio barra; le
    altre barre non cambiano. `PositionPath.lens` conta `ambiguous_bars`, `resolved`
    (decise dalla lente) e `unresolved` (regola prudente); `used` è vero se gli stop
    sono attivi (senza stop la lente non serve).
    """
    check_execution(execution)
    check_bps("fee_bps", fee_bps)
    check_bps("slippage_bps", slippage_bps)
    sl = check_exit_level("stop_loss_pct", stop_loss_pct)
    tp = check_exit_level("take_profit_pct", take_profit_pct)
    tr = check_exit_level("trailing_pct", trailing_pct)
    c = close.to_numpy(dtype=float)
    check_close(c, close.index)
    o = None if open_ is None else open_.to_numpy(dtype=float)
    ref, _ = _reference_price(c, o, execution)
    fee, slip = fee_bps / 10_000, slippage_bps / 10_000
    h_req = held.to_numpy(dtype=float)
    idx = close.index

    if sl is None and tp is None and tr is None:
        returns, turnover, price = _returns_core(c, ref, h_req, fee, slip)
        lens_stats = None
        if lens is not None:
            check_lens(lens)
            lens_duration(lens_interval)
            lens_stats = {"used": False, "ambiguous_bars": 0, "resolved": 0, "unresolved": 0}
        return PositionPath(pd.Series(returns, index=idx), pd.Series(turnover, index=idx),
                            pd.Series(price, index=idx), held, lens=lens_stats)

    if high is None or low is None:
        raise ValueError("Stop loss, take profit e trailing stop richiedono le colonne 'high' e 'low'.")
    opens, hi, lo = exit_bars(c, o, high.to_numpy(dtype=float), low.to_numpy(dtype=float))
    h_bin = (h_req > 0).astype(float)
    frac = [None if v is None else v / 100 for v in (sl, tp, tr)]      # da percentuali a frazioni
    lens_bar = _lens_reader(idx, lens, hi, lo, lens_duration(lens_interval)) if lens is not None else None
    exits, lens_stats = _protective_exits(c, opens, hi, lo, ref, h_bin, execution, slip, *frac, lens_bar=lens_bar)

    h_eff = h_req.copy()
    ref_eff = ref.copy()
    starts = set(np.flatnonzero((h_bin > 0) & (np.concatenate(([0.0], h_bin[:-1])) == 0)).tolist())
    same_bar = {}
    for t, (x, _) in exits.items():
        end = t
        while end < len(h_eff) and h_bin[end] > 0:
            end += 1
        h_eff[t:end] = 0.0
        ref_eff[t] = x
        if t in starts:
            same_bar[t] = float(ref[t] * (1 + slip))
    returns, turnover, price = _returns_core(c, ref_eff, h_eff, fee, slip)
    for t, p_in in same_bar.items():
        fill = exits[t][0] * (1 - slip)
        returns[t] = (1 + returns[t]) * (fill / p_in) * (1 - fee) ** 2 - 1
        turnover[t] = 2.0
        price[t] = fill
    blocked = bool(len(h_eff) and h_bin[-1] > 0 and h_eff[-1] == 0)
    return PositionPath(pd.Series(returns, index=idx), pd.Series(turnover, index=idx), pd.Series(price, index=idx),
                        pd.Series(h_eff, index=idx), {t: r for t, (_, r) in exits.items()}, same_bar, blocked,
                        {"used": True, **lens_stats} if lens is not None else None)


def position_returns(
    close: pd.Series,
    open_: pd.Series | None,
    held: pd.Series,
    fee_bps: float,
    execution: str = "next_open",
    slippage_bps: float = 0.0,
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """
    Rendimenti per barra di una posizione `held` (h_t = segnale di t-1).

    Restituisce (rendimenti, turnover, prezzo d'esecuzione). L'ordine nato dal
    segnale di t-1 si esegue sulla barra t al prezzo di riferimento R_t:
    open(t) con `next_open`, close(t-1) con `close`; lo slippage lo sposta a
    sfavore (acquisto più caro, vendita più bassa). Quindi:

        barra d'ingresso  (C_t / P_t)·(1 − c) − 1
        barra d'uscita    (P_t / C_{t-1})·(1 − c) − 1
        in posizione      C_t / C_{t-1} − 1
        flat              0

    con c = fee_bps / 10000, pagata in forma moltiplicativa sulla barra
    d'esecuzione. Un open mancante (NaN, infinito o <= 0) è sostituito dal
    close precedente; un close non finito o <= 0 è un errore (`ValueError`),
    perché renderebbe l'equity NaN o negativa. È `position_path` senza stop: la stessa formula
    usata da `backtest`, da `research.window_returns` e, in matrice, da
    `optimization.sma_grid_vectorized`.
    """
    path = position_path(close, open_, held, fee_bps, execution, slippage_bps)
    return path.returns, path.turnover, path.price


def scale_exposure(returns, entry_mask, w: float) -> np.ndarray:
    """
    Rendimenti per barra quando a ogni BUY si investe solo la quota `w` della cassa.

    `returns` sono i rendimenti per barra al 100% (da `position_path`),
    `entry_mask` è vero sulle barre in cui si esegue un BUY, `w` è in (0, 1].
    Come nel bot (`core.engine._buy_quantity`) la quota si fissa all'ingresso
    e **non si ribilancia**: non è «w × rendimento della barra». Con
    G_t = prodotto di (1 + r) dalla barra d'ingresso del trade corrente fino a
    t, il valore dentro il trade k è

        V_t = (1 − w) + w · G_t
        E_t = E_0 · Π_{j<k} V_fine,j · V_t

    e il rendimento della barra è E_t / E_{t−1} − 1. Dopo la vendita r = 0,
    quindi G e V restano fermi fino al BUY successivo. Le barre prima del primo
    ingresso restano com'erano (senza posizione sono 0). Commissioni e
    slippage, già dentro `returns`, pesano così solo sulla quota investita:
    all'ingresso w·E·c.

    Tutto in numpy, senza cicli, su una serie (una dimensione). G non è un
    prodotto su tutta la serie (con costi estremi scenderebbe sotto 1e-308 e
    perderebbe precisione): log G_t è la differenza tra la somma cumulata di
    log(1 + r) alla barra t e quella alla barra prima dell'ingresso del trade.
    Le somme non vanno in underflow e l'errore resta dell'ordine di 1e-13
    anche dopo migliaia di trade. Il rendimento della barra è V_t / V_{t−1},
    con V_{t−1} = 1 all'ingresso.
    """
    if not (np.isfinite(w) and 0 < w <= 1):
        raise ValueError(f"w deve essere un numero finito tra 0 (escluso) e 1 (compreso), ricevuto {w!r}.")
    r = np.asarray(returns, dtype=float)
    entry = np.asarray(entry_mask, dtype=bool)
    if r.ndim != 1 or entry.shape != r.shape:
        raise ValueError("returns ed entry_mask devono essere serie a una dimensione della stessa lunghezza.")
    starts = np.flatnonzero(entry)
    if not len(starts):
        return r.copy()
    with np.errstate(divide="ignore"):
        log_growth = np.cumsum(np.log1p(r))           # log Π (1 + r) dall'inizio
    # Valore all'ingresso di ogni tratto (la barra prima; 0 se l'ingresso è sulla prima barra).
    base = np.where(starts > 0, log_growth[np.maximum(starts - 1, 0)], 0.0)
    trade = np.cumsum(entry) - 1                      # indice del trade corrente, −1 prima del primo
    inside = trade >= 0
    value = np.ones_like(r)                           # V_t
    with np.errstate(invalid="ignore", over="ignore"):
        value[inside] = (1 - w) + w * np.exp(log_growth[inside] - base[trade[inside]])
    previous = np.concatenate(([1.0], value[:-1]))
    previous[entry] = 1.0                             # all'ingresso si riparte dalla cassa: V_{t−1} = 1
    out = r.copy()                                    # prima del primo ingresso: rendimenti al 100%
    out[inside] = value[inside] / previous[inside] - 1
    return out


def path_trades(path: PositionPath, execution: str) -> pd.DataFrame:
    """
    Esecuzioni (BUY e SELL) di un `PositionPath`, con colonna `reason`.

    Senza uscite protettive è `_trades_from_positions` con `reason = "signal"`.
    Con stop: un'uscita protettiva ha la data della barra in cui avviene (anche
    con `execution="close"`, dove gli ordini da segnale hanno la data della
    barra del segnale) e il suo prezzo eseguito; un trade aperto e chiuso nella
    stessa barra dà due righe, BUY prima del SELL.
    """
    if not path.exit_reason:
        trades = _trades_from_positions(path.held, path.price, execution)
        trades["reason"] = "signal"
        return trades
    held = path.held.to_numpy()
    price = path.price.to_numpy()
    prev = np.concatenate(([0.0], held[:-1]))
    rows = []                                          # (barra, ordine, data, lato, prezzo, motivo)
    for i in np.flatnonzero(held != prev):
        buy = held[i] > prev[i]
        protective = not buy and i in path.exit_reason
        when = i if execution == "next_open" or protective else max(i - 1, 0)
        rows.append((i, 0 if buy else 1, when, "BUY" if buy else "SELL", price[i],
                     path.exit_reason[i] if protective else "signal"))
    for i, p_in in path.same_bar.items():
        rows.append((i, 0, i if execution == "next_open" else max(i - 1, 0), "BUY", p_in, "signal"))
        rows.append((i, 1, i, "SELL", price[i], path.exit_reason[i]))
    rows.sort(key=lambda r: (r[0], r[1]))
    index = path.held.index
    return pd.DataFrame({"side": [r[3] for r in rows], "price": np.array([r[4] for r in rows], dtype=float),
                         "reason": [r[5] for r in rows]}, index=index[[r[2] for r in rows]])


def _trades_from_positions(held: pd.Series, price: pd.Series, execution: str) -> pd.DataFrame:
    """
    Una riga per ogni cambio della posizione detenuta (BUY o SELL).

    `next_open`: data della barra d'esecuzione e prezzo eseguito (il suo open).
    `close`: data della barra del segnale (quella prima) e il suo close.
    """
    delta = held.diff().fillna(held).to_numpy()
    where = np.flatnonzero(delta != 0)
    when = where if execution == "next_open" else np.maximum(where - 1, 0)
    return pd.DataFrame(
        {"side": np.where(delta[where] > 0, "BUY", "SELL"), "price": price.to_numpy()[where]},
        index=held.index[when],
    )


# ================================================================ Metriche
def compute_metrics(
    strategy_returns: pd.Series,
    asset_returns: pd.Series,
    equity: pd.Series,
    trades: pd.DataFrame,
    initial_capital: float,
    risk_free_rate: float = 0.0,
    bars_per_year: int | None = None,
    fee_bps: float = 0.0,
    positions: pd.Series | None = None,
    confidence: bool = False,
) -> dict:
    """
    Metriche di performance standard.

    Annualizzate con `bars_per_year` barre l'anno; se è None il fattore si
    misura dalle date (`effective_bars_per_year`), come fa Vibe-Trading per
    le serie di cui non si conosce il mercato. `asset_returns` sono i
    rendimenti per barra del benchmark sullo stesso periodo: il backtest passa
    quelli del Buy & Hold con commissione d'ingresso.

    Le statistiche per trade sono nette di `fee_bps` (ingresso e uscita).
    `positions` è la posizione detenuta per barra e serve a `exposure_pct`
    (quota di barre con posizione; `None` se non è data). Sortino con la
    downside deviation standard, `√(media(min(eccesso, 0)²))` su tutte le
    barre; Calmar = CAGR / |max drawdown| (`None` senza drawdown);
    `max_drawdown_duration_bars` = numero massimo di barre consecutive con
    l'equity sotto il massimo precedente.

    Con `confidence=True` aggiunge `expectancy_ci95_pct` e `win_rate_ci95_pct`,
    gli intervalli bootstrap al 95% sui PnL netti per trade
    (`metrics.trade_confidence`: 2000 ricampionamenti, seme fisso). È spento
    per impostazione predefinita perché griglia e genetico chiamano questa
    funzione per ogni candidato.
    """
    n = len(strategy_returns)
    bpy = int(bars_per_year) if bars_per_year else effective_bars_per_year(strategy_returns.index)
    years = max(n / bpy, 1e-9)

    final_equity = float(equity.iloc[-1]) if n else initial_capital
    total_return = final_equity / initial_capital - 1
    cagr = (final_equity / initial_capital) ** (1 / years) - 1 if final_equity > 0 else -1.0

    vol = float(strategy_returns.std(ddof=0) * np.sqrt(bpy))
    excess = strategy_returns - risk_free_rate / bpy
    std = excess.std(ddof=0)
    sharpe = float(excess.mean() / std * np.sqrt(bpy)) if std > 0 else 0.0

    downside = float(np.sqrt((excess.clip(upper=0.0) ** 2).mean())) if n else 0.0
    sortino = float(excess.mean() / downside * np.sqrt(bpy)) if downside > 0 else 0.0

    running_max = equity.cummax()
    drawdown = equity / running_max - 1
    max_dd = float(drawdown.min()) if n else 0.0
    calmar = cagr / abs(max_dd) if max_dd < 0 else None
    dd_duration = run = 0
    for under in (equity < running_max).to_numpy():
        run = run + 1 if under else 0
        dd_duration = max(dd_duration, run)
    exposure = float((positions != 0).mean()) if positions is not None and len(positions) else None

    buy_hold = float((1 + asset_returns).prod() - 1)

    # Statistiche sui round-trip completi (BUY -> SELL), al netto delle commissioni.
    rt = round_trip_stats(trades, equity.index, fee_bps)
    ci = {}
    if confidence:
        rows = round_trip_rows(trades, equity.index, fee_bps)
        ci = trade_confidence([r["net_pct"] for r in rows if r["status"] == "closed"])

    return {
        "start": time_formatter(strategy_returns.index)(strategy_returns.index[0]) if n else None,
        "end": time_formatter(strategy_returns.index)(strategy_returns.index[-1]) if n else None,
        "bars": n,
        "bars_per_year": bpy,
        "initial_capital": round(initial_capital, 2),
        "final_equity": round(final_equity, 2),
        "total_return_pct": round(total_return * 100, 2),
        "cagr_pct": round(cagr * 100, 2),
        "annual_volatility_pct": round(vol * 100, 2),
        "sharpe_ratio": round(sharpe, 3),
        "sortino_ratio": round(sortino, 3),
        "max_drawdown_pct": round(max_dd * 100, 2),
        "max_drawdown_duration_bars": int(dd_duration),
        "calmar_ratio": round(calmar, 3) if calmar is not None else None,
        "exposure_pct": round(exposure * 100, 2) if exposure is not None else None,
        "buy_and_hold_return_pct": round(buy_hold * 100, 2),
        "num_trades": int(len(trades)),
        **rt,
        **ci,
    }


# ============================================================== Strategie per nome
# Funzioni pubbliche del registro (contratto I21), usate da API, sito, studi e bot.
def _received(value) -> str:
    """Valore ricevuto nei messaggi: repr, troncato a 40 caratteri con «…» (come KIND_DETAIL dei lavori)."""
    if isinstance(value, str) and len(value) > 40:
        value = value[:40] + "…"
    return repr(value)


def strategy_names() -> tuple[str, ...]:
    """Nomi registrati, in ordine di registrazione (medie mobili, poi RSI/MACD)."""
    return tuple(_REGISTRY)


def strategy_class(name) -> type[BaseStrategy]:
    """Classe registrata con quel nome; ValueError con STRATEGY_CHOICE_TEXT se sconosciuto."""
    cls = _REGISTRY.get(name) if isinstance(name, str) else None
    if cls is None:
        raise ValueError(STRATEGY_CHOICE_TEXT.format(choices=list(_REGISTRY), received=_received(name)))
    return cls


def strategy_specific_fields(name: str) -> tuple[str, ...]:
    """Campi specifici della strategia (quelli di `param_specs`, nell'ordine della dataclass)."""
    return tuple(s.name for s in strategy_class(name).param_specs)


def all_strategy_fields() -> frozenset[str]:
    """Unione dei campi specifici di tutte le strategie registrate."""
    return frozenset(s.name for cls in _REGISTRY.values() for s in cls.param_specs)


def make_strategy(name: str, params: Mapping[str, Any] | None = None) -> BaseStrategy:
    """
    Strategia `name` con i parametri `params` (campi della sua dataclass; mancanti = predefiniti).
    Nome sconosciuto → ValueError STRATEGY_CHOICE_TEXT; chiavi che non sono campi della dataclass →
    ValueError STRATEGY_FIELDS_TEXT; gli errori di `__post_init__` passano così come sono.
    """
    cls = strategy_class(name)
    values = dict(params or {})
    allowed = {f.name for f in dataclasses.fields(cls.params_class)}
    unknown = sorted(str(k) for k in values if k not in allowed)
    if unknown:
        raise ValueError(STRATEGY_FIELDS_TEXT.format(strategy=name, unknown=unknown,
                                                     allowed=sorted(strategy_specific_fields(name))))
    return cls(cls.params_class(**values))


def strategy_from_params(params) -> BaseStrategy:
    """
    Strategia registrata il cui `params_class` è esattamente il tipo di `params` (ValueError se nessuna).
    Al più una: `_register` rifiuta due strategie con la stessa dataclass dei parametri.
    """
    for cls in _REGISTRY.values():
        if cls.params_class is type(params):
            return cls(params)
    raise ValueError(f"nessuna strategia registrata per i parametri {type(params).__name__}")
