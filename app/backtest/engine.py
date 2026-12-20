"""The simulation loop and the metrics it reports.

Timing convention (the one that matters most):

    the signal formed at the close of week t is filled at the close of week t+1.

Petra stores weekly closes only, so there is no week-t+1 open to fill at; the
next available price is the next close. The exposure filled at close i earns
the return from close i to close i+1. A strategy therefore never earns the
move of the bar it was computed on -- the most common way backtests lie.

Costs are charged on every change of exposure, as a fraction of the notional
traded: a fee plus a slippage allowance, each per side.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass

from app.backtest.strategies import Strategy

PERIODS_PER_YEAR = 52


@dataclass(frozen=True)
class Costs:
    fee: float = 0.0010  # 0.10% of notional traded, per side
    slippage: float = 0.0005  # 0.05% of notional traded, per side

    @property
    def per_side(self) -> float:
        return self.fee + self.slippage

    def as_dict(self) -> dict:
        return asdict(self)


def exposures(prices: Sequence[float], strategy: Strategy, start: int) -> list[float]:
    """Exposure held after the fill at each close, from `start` onward.

    held[start] is 0 (nothing has been filled yet); held[i] for i > start is
    the signal formed at close i-1 from prices[: i] -- the past only.
    """
    held = [0.0] * len(prices)
    for i in range(start + 1, len(prices)):
        held[i] = float(strategy(prices[:i]))
    return held


def simulate(prices: Sequence[float], strategy: Strategy, costs: Costs, start: int = 0) -> dict:
    """Run one strategy over one series. Returns weekly paths and totals."""
    held = exposures(prices, strategy, start)
    net = gross = 1.0
    net_path, gross_path, net_returns, invested = [1.0], [1.0], [], []
    fees_paid = traded_total = 0.0
    trades = 0
    for i in range(start + 1, len(prices)):
        # The move from close i-1 to close i, earned by what was held at i-1.
        r = prices[i] / prices[i - 1] - 1.0
        before = net
        net *= 1.0 + held[i - 1] * r
        gross *= 1.0 + held[i - 1] * r
        # The fill at close i.
        traded = abs(held[i] - held[i - 1])
        if traded:
            trades += 1
            cost = traded * costs.per_side * net
            fees_paid += cost
            traded_total += traded
            net -= cost
        net_returns.append(net / before - 1.0)
        invested.append(held[i - 1])
        net_path.append(net)
        gross_path.append(gross)
    return {
        "net_path": net_path,
        "gross_path": gross_path,
        "net_returns": net_returns,
        "invested": invested,
        "fees_paid": fees_paid,
        "traded": traded_total,
        "trades": trades,
    }


def _stdev(xs: Sequence[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def max_drawdown(path: Sequence[float]) -> float:
    peak, worst = path[0], 0.0
    for v in path:
        peak = max(peak, v)
        worst = min(worst, v / peak - 1.0)
    return worst


def metrics(run: dict) -> dict:
    """Risk-adjusted summary of one run. Risk-free rate taken as zero."""
    r = run["net_returns"]
    weeks = len(r)
    years = weeks / PERIODS_PER_YEAR
    net_end, gross_end = run["net_path"][-1], run["gross_path"][-1]
    mean = sum(r) / weeks if weeks else 0.0
    sd = _stdev(r)
    downside = math.sqrt(sum(min(x, 0.0) ** 2 for x in r) / weeks) if weeks else 0.0
    cagr = net_end ** (1.0 / years) - 1.0 if years and net_end > 0 else None
    mdd = max_drawdown(run["net_path"])
    in_market = [x for x, w in zip(r, run["invested"], strict=True) if w > 0]
    gross_gain = gross_end - 1.0
    return {
        "total_return": net_end - 1.0,
        "gross_return": gross_gain,
        "cagr": cagr,
        "volatility": sd * math.sqrt(PERIODS_PER_YEAR),
        "sharpe": mean / sd * math.sqrt(PERIODS_PER_YEAR) if sd else None,
        "sortino": mean / downside * math.sqrt(PERIODS_PER_YEAR) if downside else None,
        "max_drawdown": mdd,
        "calmar": cagr / abs(mdd) if cagr is not None and mdd < 0 else None,
        # Average share of capital invested over the window.
        "exposure": sum(run["invested"]) / weeks if weeks else 0.0,
        "hit_rate": sum(1 for x in in_market if x > 0) / len(in_market) if in_market else None,
        "trades": run["trades"],
        "turnover_per_year": run["traded"] / years if years else 0.0,
        "fees_paid": run["fees_paid"],
        # What costs took out of the gross gain. Undefined when there was no
        # gross gain to take it from.
        "fees_share_of_gross": (gross_end - net_end) / gross_gain if gross_gain > 0 else None,
    }


def basket(
    series: dict[str, Sequence[float]],
    strategy: Strategy,
    costs: Costs,
    start: int,
    rebalance_every: int = 4,
) -> dict:
    """Equal-weight basket: one sleeve per asset, each running `strategy`.

    Sleeves drift between rebalances and are reset to equal value every
    `rebalance_every` weeks. A rebalance only trades the invested part of a
    sleeve; moving cash between sleeves is free. Equal weight is an active
    bet, not a neutral default.
    """
    names = sorted(series)
    n_assets = len(names)
    length = len(next(iter(series.values())))
    held = {a: exposures(series[a], strategy, start) for a in names}
    sleeves = {a: 1.0 / n_assets for a in names}
    gross_sleeves = dict(sleeves)
    net_path, gross_path, net_returns, invested = [1.0], [1.0], [], []
    fees_paid = traded_total = 0.0
    trades = 0
    for i in range(start + 1, length):
        before = sum(sleeves.values())
        exposure = sum(held[a][i - 1] * sleeves[a] for a in names) / before
        for a in names:
            r = series[a][i] / series[a][i - 1] - 1.0
            sleeves[a] *= 1.0 + held[a][i - 1] * r
            gross_sleeves[a] *= 1.0 + held[a][i - 1] * r
        # Signal changes, then the calendar rebalance, both at close i.
        traded_value = 0.0
        for a in names:
            change = abs(held[a][i] - held[a][i - 1])
            if change:
                trades += 1
                traded_value += change * sleeves[a]
        if (i - start) % rebalance_every == 0:
            total = sum(sleeves.values())
            for a in names:
                traded_value += abs(total / n_assets - sleeves[a]) * held[a][i]
                sleeves[a] = total / n_assets
            g_total = sum(gross_sleeves.values())
            gross_sleeves = {a: g_total / n_assets for a in names}
        if traded_value:
            cost = traded_value * costs.per_side
            fees_paid += cost
            total = sum(sleeves.values())
            traded_total += traded_value / total
            for a in names:
                sleeves[a] -= cost * sleeves[a] / total
        after = sum(sleeves.values())
        net_returns.append(after / before - 1.0)
        invested.append(exposure)
        net_path.append(after)
        gross_path.append(sum(gross_sleeves.values()))
    return {
        "net_path": net_path,
        "gross_path": gross_path,
        "net_returns": net_returns,
        "invested": invested,
        "fees_paid": fees_paid,
        "traded": traded_total,
        "trades": trades,
    }


def correlation(series: dict[str, Sequence[float]], start: int) -> dict[str, dict[str, float]]:
    """Pairwise correlation of weekly returns over the evaluation window."""
    rets = {
        a: [p[i] / p[i - 1] - 1.0 for i in range(start + 1, len(p))] for a, p in series.items()
    }

    def corr(x: Sequence[float], y: Sequence[float]) -> float:
        mx, my = sum(x) / len(x), sum(y) / len(y)
        cov = sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True))
        vx = math.sqrt(sum((a - mx) ** 2 for a in x))
        vy = math.sqrt(sum((b - my) ** 2 for b in y))
        return cov / (vx * vy) if vx and vy else 0.0

    names = sorted(rets)
    return {a: {b: corr(rets[a], rets[b]) for b in names} for a in names}
