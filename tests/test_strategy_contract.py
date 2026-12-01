"""
Contratto delle strategie di `strategy/` (giro 4).

`InsufficientDataError` (sottoclasse di `ValueError`) quando i dati sono troppo pochi: i chiamanti che
intercettano `ValueError` non cambiano, il bot può distinguere «dati insufficienti» da un errore vero.
"""

import pandas as pd
import pytest

from backtest.event_driven import signal_min_bars
from strategy.quant_model import (
    InsufficientDataError,
    MovingAverageCrossover,
    StrategyParams,
)
from strategy.rsi_macd import RsiMacdFuzzy, RsiMacdParams
from utils.data_fetcher import generate_mock_ohlcv


@pytest.fixture(scope="module")
def data() -> pd.DataFrame:
    return generate_mock_ohlcv("SPY", period="2y")


def test_insufficient_data_error_is_a_value_error():
    assert issubclass(InsufficientDataError, ValueError)


def test_moving_average_raises_insufficient_data(data):
    strat = MovingAverageCrossover(StrategyParams(short_window=5, long_window=20))
    with pytest.raises(InsufficientDataError, match=r"^Dati insufficienti: servono almeno 20 barre, ricevute 19\.$"):
        strat.generate_signals(data.iloc[:19])


def test_rsi_macd_raises_insufficient_data(data):
    strat = RsiMacdFuzzy()
    with pytest.raises(InsufficientDataError, match=r"^Dati insufficienti: servono almeno \d+ barre, ricevute 10\.$"):
        strat.generate_signals(data.iloc[:10])


# ---------------------------------------------- Riscaldamento e minimo di barre
# Per ogni strategia di strategy/ (scoperta come in test_lookahead, più RSI/MACD con finestre corte):
#   signal_min_bars == warmup_bars() + 1: la strategia accetta la serie che arriva alla barra di
#   riscaldamento e la rifiuta con una barra in meno (InsufficientDataError);
#   alla barra warmup_bars() tutti gli indicatori sono definiti (alla barra prima almeno uno no) e il
#   segnale è 0 o 1, uguale a quello calcolato sulla serie intera.
# Se un indicatore è NaN alla barra di riscaldamento va corretto warmup_bars(), non la guardia.
def _cases() -> dict:
    from tests.test_event_driven import STRATEGIES

    out = {}
    for name, make in STRATEGIES.items():
        out[name] = make
    out["MovingAverageCrossover_5_20"] = lambda: MovingAverageCrossover(StrategyParams(short_window=5,
                                                                                      long_window=20))
    out["RsiMacdFuzzy_rsi_lunga"] = lambda: RsiMacdFuzzy(RsiMacdParams(rsi_window=90))
    out["RsiMacdFuzzy_stocastico_lungo"] = lambda: RsiMacdFuzzy(RsiMacdParams(sto_k=80))   # domina lo stocastico
    return out


CASES = _cases()


def _indicators(strat, data: pd.DataFrame) -> list[str]:
    """Colonne aggiunte da generate_signals, tolte signal e position."""
    sig = strat.generate_signals(data)
    return [c for c in sig.columns if c not in data.columns and c not in ("signal", "position")]


@pytest.mark.parametrize("name", list(CASES))
def test_signal_min_bars_is_warmup_plus_one(name, data):
    strat = CASES[name]()
    w = strat.warmup_bars()
    assert signal_min_bars(strat, data, guess=w + 1) == w + 1
    assert signal_min_bars(strat, data, guess=1) == w + 1          # partendo dal basso trova lo stesso minimo
    strat.generate_signals(data.iloc[: w + 1])
    with pytest.raises(InsufficientDataError):
        strat.generate_signals(data.iloc[:w])


@pytest.mark.parametrize("name", list(CASES))
def test_indicators_and_signal_are_defined_at_the_warmup_bar(name, data):
    strat = CASES[name]()
    w = strat.warmup_bars()
    cols = _indicators(strat, data)
    assert cols, "la strategia non aggiunge indicatori: il controllo non proverebbe nulla"
    short = strat.generate_signals(data.iloc[: w + 1])
    assert short[cols].iloc[w].notna().all(), short[cols].iloc[w]
    full = strat.generate_signals(data)
    assert full[cols].iloc[w].notna().all()
    if w > 0:
        assert full[cols].iloc[w - 1].isna().any()                  # la barra di riscaldamento è la prima
    assert int(short["signal"].iloc[w]) in (0, 1)
    assert int(short["signal"].iloc[w]) == int(full["signal"].iloc[w])


# ------------------------------------------------------- signal_min_bars
class _NeedsAtLeast(MovingAverageCrossover):
    """Accetta solo serie di almeno `need` barre e conta le prove (per signal_min_bars)."""

    name = "test_needs_at_least"

    def __init__(self, need: int) -> None:
        super().__init__(StrategyParams(short_window=1, long_window=2))
        self.need = need
        self.calls: list[int] = []

    def generate_signals(self, data: pd.DataFrame) -> pd.DataFrame:
        self.calls.append(len(data))
        if len(data) < self.need:
            raise InsufficientDataError(f"Dati insufficienti: servono almeno {self.need} barre, ricevute {len(data)}.")
        return super().generate_signals(data)


def test_signal_min_bars_accepted_guess_is_returned_with_one_call(data):
    strat = _NeedsAtLeast(30)
    assert signal_min_bars(strat, data, guess=30) == 30 and strat.calls == [30]
    # Solo verso l'alto: un guess accettato si restituisce così com'è (il guess è un minimo, di norma
    # warmup_bars() + 1, che il test di contratto verifica).
    strat = _NeedsAtLeast(30)
    assert signal_min_bars(strat, data, guess=40) == 40 and strat.calls == [40]


@pytest.mark.parametrize("need", [31, 32, 45, 100, 503, 504])
def test_signal_min_bars_searches_upwards_only(need, data):
    strat = _NeedsAtLeast(need)
    assert signal_min_bars(strat, data, guess=30) == need
    assert min(strat.calls) >= 30                                   # mai sotto il guess
    assert len(strat.calls) <= 2 * 9 + 2                            # salti esponenziali e ricerca binaria
