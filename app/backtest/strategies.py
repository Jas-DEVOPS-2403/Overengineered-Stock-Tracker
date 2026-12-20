"""Strategies: pure functions from a price history to a target exposure.

Each one receives only the closes up to and including the current bar, so it
cannot see the future even by accident -- the engine never hands it more.
Exposure is long/flat: 1.0 fully invested, 0.0 in cash. No shorting, no
leverage.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from functools import partial

Strategy = Callable[[Sequence[float]], float]


def buy_and_hold(history: Sequence[float]) -> float:
    """The benchmark: always invested."""
    return 1.0


def sma_crossover(history: Sequence[float], fast: int = 10, slow: int = 40) -> float:
    """Long while the fast moving average sits above the slow one.

    10 and 40 weeks are the weekly equivalents of the usual 50- and 200-day
    averages. A drawdown-control device, not a forecast.
    """
    if len(history) < slow:
        return 0.0
    fast_avg = sum(history[-fast:]) / fast
    slow_avg = sum(history[-slow:]) / slow
    return 1.0 if fast_avg > slow_avg else 0.0


def momentum(history: Sequence[float], lookback: int = 52) -> float:
    """Time-series momentum: long while the trailing 12-month return is positive."""
    if len(history) <= lookback:
        return 0.0
    return 1.0 if history[-1] / history[-1 - lookback] > 1.0 else 0.0


STRATEGIES: dict[str, Strategy] = {
    "buy_and_hold": buy_and_hold,
    "sma_10_40": partial(sma_crossover, fast=10, slow=40),
    "momentum_52": partial(momentum, lookback=52),
}

# Bars a strategy needs before it can form a signal. Every strategy is
# evaluated from the same starting bar, so the benchmark is not credited with
# a year the others spent warming up.
WARMUP = 52
