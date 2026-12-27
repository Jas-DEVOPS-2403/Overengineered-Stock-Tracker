"""Build the results document and its manifest from a `crossasset.json`.

`build_results` is a pure function of its input, so the same file always
produces byte-identical output; that is what the golden test pins. The
manifest records what is not a function of the input (the commit it ran at).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys

from app.backtest import ENGINE_VERSION
from app.backtest.engine import Costs, basket, correlation, metrics, simulate
from app.backtest.strategies import STRATEGIES, WARMUP

# Basket members: the series closest to something one could hold. Gold is a
# spot price standing in for a gold ETF; oil, gas and silver are left out of
# the basket (still reported per asset) as spot series nobody can buy.
BASKET = ("BTC", "ETH", "GOLD", "QQQ", "SPY")
REBALANCE_EVERY = 4  # weeks: roughly monthly, on the calendar

CONVENTION = (
    "Weekly closes. A signal formed at the close of week t is filled at the "
    "close of week t+1 and earns from there. Long/flat only. Costs per side, "
    "on notional traded. Risk-free rate 0. Every strategy is measured over "
    "the same window, after a 52-week warm-up."
)


def _r(x):
    """Round for stable output; None passes through."""
    return None if x is None else round(x, 6)


def _clean(series: list) -> list[float]:
    """Forward-fill interior gaps (past data only); reject a leading gap."""
    out, last = [], None
    for v in series:
        if v is None:
            if last is None:
                raise ValueError("series starts with a gap; trim it before backtesting")
            v = last
        out.append(float(v))
        last = v
    return out


def build_results(
    data: dict, costs: Costs | None = None, basket_members: tuple[str, ...] = BASKET
) -> dict:
    costs = costs or Costs()
    dates = data["dates"]
    series = {k: _clean(s["values"]) for k, s in sorted(data["series"].items())}
    start = WARMUP
    if len(dates) <= start + 1:
        raise ValueError(f"need more than {start + 1} weekly points, have {len(dates)}")

    per_asset = {
        sym: {name: {k: _r(v) for k, v in metrics(simulate(p, fn, costs, start)).items()}
              for name, fn in STRATEGIES.items()}
        for sym, p in series.items()
    }
    members = {k: series[k] for k in basket_members if k in series}
    if len(members) < 2:
        raise ValueError(f"basket needs two or more of {basket_members}, found {sorted(members)}")
    basket_results = {
        name: {
            k: _r(v)
            for k, v in metrics(basket(members, fn, costs, start, REBALANCE_EVERY)).items()
        }
        for name, fn in STRATEGIES.items()
    }
    corr = {
        a: {b: _r(v) for b, v in row.items()}
        for a, row in correlation(members, start).items()
    }
    return {
        "engine_version": ENGINE_VERSION,
        "convention": CONVENTION,
        "costs": costs.as_dict(),
        "window": {
            "start": dates[start],
            "end": dates[-1],
            "weeks": len(dates) - 1 - start,
        },
        "strategies": {
            "buy_and_hold": "Always invested. The benchmark.",
            "sma_10_40": "Long while the 10-week average is above the 40-week.",
            "momentum_52": "Long while the trailing 52-week return is positive.",
        },
        "per_asset": per_asset,
        "basket": {
            "members": sorted(members),
            "weighting": "equal",
            "rebalance_every_weeks": REBALANCE_EVERY,
            "results": basket_results,
            "return_correlation": corr,
        },
    }


def build_curves(
    data: dict, costs: Costs | None = None, basket_members: tuple[str, ...] = BASKET
) -> dict:
    """Weekly value of 1.0 invested, after costs: what the dashboard draws.

    Kept out of `build_results` so the results document stays small and its
    golden file only moves when a measured figure does.
    """
    costs = costs or Costs()
    series = {k: _clean(s["values"]) for k, s in sorted(data["series"].items())}
    members = {k: series[k] for k in basket_members if k in series}

    def path(run: dict) -> list[float]:
        return [_r(v) for v in run["net_path"]]

    return {
        "dates": data["dates"][WARMUP:],
        "basket": {
            name: path(basket(members, fn, costs, WARMUP, REBALANCE_EVERY))
            for name, fn in STRATEGIES.items()
        },
        "per_asset": {
            sym: {name: path(simulate(p, fn, costs, WARMUP)) for name, fn in STRATEGIES.items()}
            for sym, p in series.items()
        },
    }


def dumps(doc: dict) -> str:
    return json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _git(*args: str) -> str | None:
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def manifest(raw: bytes, data: dict, costs: Costs) -> dict:
    return {
        "engine_version": ENGINE_VERSION,
        "commit": _git("rev-parse", "HEAD") or "unknown",
        "worktree_dirty": bool(_git("status", "--porcelain", "--", "app")),
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "input_updated": data.get("updated"),
        "input_series": sorted(data["series"]),
        "parameters": {
            "costs": costs.as_dict(),
            "warmup_weeks": WARMUP,
            "strategies": sorted(STRATEGIES),
            "basket": list(BASKET),
            "rebalance_every_weeks": REBALANCE_EVERY,
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.backtest", description=__doc__)
    ap.add_argument("--data", default=os.path.join("web", "data", "crossasset.json"),
                    help="crossasset.json from the data branch (see README, Local run)")
    ap.add_argument("--out", default="backtest",
                    help="directory for the results, curves and manifest files")
    ap.add_argument("--fee", type=float, default=Costs.fee,
                    help="fee per side, fraction of notional")
    ap.add_argument("--slippage", type=float, default=Costs.slippage,
                    help="slippage per side, fraction of notional")
    args = ap.parse_args(argv)

    with open(args.data, "rb") as f:
        raw = f.read()
    data = json.loads(raw)
    costs = Costs(fee=args.fee, slippage=args.slippage)
    results = build_results(data, costs)

    os.makedirs(args.out, exist_ok=True)
    documents = {
        "results.json": results,
        "curves.json": build_curves(data, costs),
        "manifest.json": manifest(raw, data, costs),
    }
    for name, doc in documents.items():
        with open(os.path.join(args.out, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(dumps(doc))
    w = results["window"]
    print(f"{w['start']} .. {w['end']} ({w['weeks']} weeks) -> {args.out}/results.json",
          file=sys.stderr)
    return 0
