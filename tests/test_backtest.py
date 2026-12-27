"""Backtest engine: timing, costs, determinism and the honesty checks.

The golden file pins the whole results document for a small synthetic input.
If an intentional engine change moves it, regenerate with

    PETRA_UPDATE_GOLDEN=1 pytest tests/test_backtest.py

and say why in the commit message.
"""

import json
import math
import os

import pytest

from app.backtest.engine import Costs, basket, exposures, max_drawdown, metrics, simulate
from app.backtest.run import build_curves, build_results, dumps
from app.backtest.strategies import STRATEGIES, WARMUP, buy_and_hold, momentum, sma_crossover

GOLDEN = os.path.join(os.path.dirname(__file__), "golden", "backtest_results.json")
FREE = Costs(fee=0.0, slippage=0.0)
MEMBERS = ("AAA", "BBB", "CCC")


def _wave(n, drift, amp, period, base=100.0):
    return [round(base * (1 + drift) ** i * (1 + amp * math.sin(2 * math.pi * i / period)), 4)
            for i in range(n)]


def _fixture(n=80):
    dates = [f"2024-W{i:03d}" for i in range(n)]
    series = {
        "AAA": _wave(n, 0.004, 0.08, 26),
        "BBB": _wave(n, -0.002, 0.15, 17),
        "CCC": _wave(n, 0.001, 0.03, 9),
    }
    return {"dates": dates, "updated": 0,
            "series": {k: {"values": v} for k, v in series.items()}}


# --- timing ------------------------------------------------------------------

def test_buy_and_hold_matches_a_hand_computed_return():
    prices = [100.0, 110.0, 121.0, 133.1]
    costs = Costs(fee=0.001, slippage=0.0005)
    run = simulate(prices, buy_and_hold, costs)
    # Signal at close 0, filled at close 1 (paying 0.15% once), then +10% twice.
    assert run["net_path"][-1] == pytest.approx((1 - 0.0015) * 1.21)
    assert run["gross_path"][-1] == pytest.approx(1.21)
    assert run["trades"] == 1


def test_no_look_ahead_future_prices_cannot_change_a_position():
    base = _wave(120, 0.003, 0.1, 20)
    for k in (60, 75, 100):
        changed = base[: k + 1] + [p * 3 for p in base[k + 1:]]
        for fn in STRATEGIES.values():
            a = exposures(base, fn, WARMUP)
            b = exposures(changed, fn, WARMUP)
            # held[k+1] is the signal from close k: only prices up to k feed it.
            assert a[: k + 2] == b[: k + 2]


def test_the_signal_bar_return_is_never_earned():
    # A strategy that is long only on the bar after a +50% jump must not
    # capture the jump itself.
    prices = [100.0] * 5 + [150.0] + [150.0] * 4
    def chase(history):
        return 1.0 if len(history) > 1 and history[-1] / history[-2] > 1.4 else 0.0
    run = simulate(prices, chase, FREE)
    assert run["gross_path"][-1] == pytest.approx(1.0)


# --- costs and the deliberately bad strategy ----------------------------------

def test_a_churning_strategy_loses_money_on_a_flat_market():
    prices = [100.0] * 60
    def churn(history):
        return float(len(history) % 2)
    m = metrics(simulate(prices, churn, Costs()))
    assert m["total_return"] < 0
    assert m["gross_return"] == pytest.approx(0.0)
    assert m["fees_share_of_gross"] is None  # no gross gain to take a share of


def test_a_contrarian_strategy_loses_to_buy_and_hold_in_a_steady_rise():
    prices = [100.0 * 1.01 ** i for i in range(80)]
    def sell_strength(history):
        return 1.0 if len(history) > 1 and history[-1] < history[-2] else 0.0
    bad = metrics(simulate(prices, sell_strength, Costs(), WARMUP))
    good = metrics(simulate(prices, buy_and_hold, Costs(), WARMUP))
    assert bad["total_return"] < good["total_return"]


def test_fees_share_of_gross_is_what_costs_took():
    prices = [100.0, 100.0, 120.0]
    m = metrics(simulate(prices, buy_and_hold, Costs(fee=0.01, slippage=0.0)))
    assert m["gross_return"] == pytest.approx(0.2)
    assert m["total_return"] == pytest.approx(0.99 * 1.2 - 1)
    assert m["fees_share_of_gross"] == pytest.approx((1.2 - 0.99 * 1.2) / 0.2)


# --- strategies and metrics ---------------------------------------------------

def test_strategies_stay_flat_until_they_have_enough_history():
    assert sma_crossover([1.0] * 39) == 0.0
    assert momentum([1.0] * 52) == 0.0
    assert momentum([1.0] * 52 + [2.0]) == 1.0


def test_max_drawdown():
    assert max_drawdown([1.0, 1.2, 0.9, 1.3, 1.04]) == pytest.approx(0.9 / 1.2 - 1)


def test_an_equal_weight_basket_of_one_matches_the_single_asset():
    p = _wave(80, 0.004, 0.08, 26)
    single = simulate(p, buy_and_hold, Costs(), WARMUP)
    one = basket({"X": p}, buy_and_hold, Costs(), WARMUP)
    assert one["net_path"][-1] == pytest.approx(single["net_path"][-1])


# --- determinism ----------------------------------------------------------------

def test_same_input_gives_byte_identical_output():
    assert dumps(build_results(_fixture(), basket_members=MEMBERS)) == dumps(build_results(_fixture(), basket_members=MEMBERS))


def test_results_match_the_golden_file():
    out = dumps(build_results(_fixture(), basket_members=MEMBERS))
    if os.environ.get("PETRA_UPDATE_GOLDEN"):
        os.makedirs(os.path.dirname(GOLDEN), exist_ok=True)
        with open(GOLDEN, "w", encoding="utf-8", newline="\n") as f:
            f.write(out)
    with open(GOLDEN, encoding="utf-8") as f:
        assert out == f.read()


def test_curves_end_where_the_results_say():
    # The dashboard draws one file and tabulates the other; they must agree.
    results = build_results(_fixture(), basket_members=MEMBERS)
    curves = build_curves(_fixture(), basket_members=MEMBERS)
    pairs = [(curves["basket"], results["basket"]["results"])]
    pairs += [(curves["per_asset"][s], results["per_asset"][s]) for s in MEMBERS]
    for paths, summary in pairs:
        for name in STRATEGIES:
            assert len(paths[name]) == len(curves["dates"])
            assert paths[name][0] == 1.0
            assert paths[name][-1] - 1 == pytest.approx(summary[name]["total_return"], abs=2e-6)


def test_too_short_a_history_is_refused():
    with pytest.raises(ValueError):
        build_results(_fixture(n=WARMUP + 1), basket_members=MEMBERS)


def test_results_json_is_valid_and_window_starts_after_warmup():
    doc = json.loads(dumps(build_results(_fixture(), basket_members=MEMBERS)))
    assert doc["window"]["weeks"] == 80 - 1 - WARMUP
    assert set(doc["per_asset"]["AAA"]) == set(STRATEGIES)
