"""
Contratto delle strategie di `strategy/` (giro 4).

`InsufficientDataError` (sottoclasse di `ValueError`) quando i dati sono troppo pochi: i chiamanti che
intercettano `ValueError` non cambiano, il bot può distinguere «dati insufficienti» da un errore vero.
"""

import pandas as pd
import pytest

from strategy.quant_model import InsufficientDataError, MovingAverageCrossover, StrategyParams
from strategy.rsi_macd import RsiMacdFuzzy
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
