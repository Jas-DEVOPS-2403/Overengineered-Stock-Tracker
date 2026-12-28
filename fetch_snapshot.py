"""Build Petra's published data files.

Run once a day. Alpha Vantage's free tier is end-of-day only, so there is
nothing to gain from running more often, and 25 requests/day is the hard
ceiling that shapes the schedule:

    Mon-Fri   TIME_SERIES_DAILY           x21 symbols  -> latest.json, daily.json
              EDGAR filings               x18 tickers  -> filings.json
    Sat-Sun   TIME_SERIES_WEEKLY_ADJUSTED x~11 symbols -> weekly.json
              EDGAR fundamentals          x~9 tickers  -> meta.json

Splitting the two Alpha Vantage call types across weekdays and weekends means
they never contend for the same budget, which removes any need for rotation
logic or staleness windows. EDGAR is keyless and outside that budget.

The previous run's output is the input: `data/` is read at the start and
rewritten at the end, so a symbol whose fetch fails keeps its last known
values and is marked stale rather than vanishing from the page.
"""

import datetime as dt
import json
import os
import sys
import time
from typing import Any

from app import alphavantage as av
from app import config, edgar

DATA_DIR = "data"
RAW_CROSS = os.path.join("state", "crossasset.json")
SCHEMA = 1


def load_env(path: str = ".env") -> None:
    """Read a local .env into the environment, if one exists.

    Deliberately hand-rolled rather than pulling in python-dotenv: this is
    twelve lines against a dependency, and `requests` staying the only
    runtime requirement is part of the point of this rewrite. Real
    environment variables always win, which is what makes CI unaffected --
    there is no .env in the runner.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------

def load(name: str) -> dict[str, Any]:
    path = os.path.join(DATA_DIR, name)
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save(name: str, body: dict[str, Any]) -> None:
    path = os.path.join(DATA_DIR, name)
    os.makedirs(os.path.dirname(path) or DATA_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        # Compact separators: every visitor downloads these files and
        # pretty-printing roughly doubles the payload for no benefit.
        json.dump(body, fh, separators=(",", ":"), sort_keys=True)
    print(f"  wrote {path} ({os.path.getsize(path):,} bytes)")


def to_pairs(series: dict[str, Any]) -> dict[str, dict[str, float]]:
    """Published {dates, closes} form -> {symbol: {date: close}} for merging."""
    dates = series.get("dates") or []
    out: dict[str, dict[str, float]] = {}
    for symbol, closes in (series.get("closes") or {}).items():
        out[symbol] = {
            date: close for date, close in zip(dates, closes, strict=False) if close is not None
        }
    return out


def to_series(pairs: dict[str, dict[str, float]], keep: int) -> dict[str, Any]:
    """{symbol: {date: close}} -> a shared date axis with aligned arrays.

    Symbols are aligned onto the union of dates and padded with null where a
    symbol has no point, so an index into any array always means the same
    date. Without that, one failed fetch would silently shift a whole series.
    """
    all_dates = sorted({date for points in pairs.values() for date in points})[-keep:]
    return {
        "schema": SCHEMA,
        "dates": all_dates,
        "closes": {
            symbol: [points.get(date) for date in all_dates]
            for symbol, points in sorted(pairs.items())
        },
    }


# --------------------------------------------------------------------------
# weekday: daily bars + filings
# --------------------------------------------------------------------------

def run_weekday(budget: av.Budget) -> None:
    session = av.new_session()
    prev_latest = load("latest.json")
    prev_symbols = prev_latest.get("symbols", {})
    daily_pairs = to_pairs(load("daily.json"))

    symbols: dict[str, Any] = {}
    stale: list[str] = []
    newest_date = ""

    for symbol in config.ALL_SYMBOLS:
        try:
            result = av.fetch_daily(symbol, session, budget)
        except av.QuotaExhausted as exc:
            # Budget gone mid-run. Stop cleanly rather than hammering a wall;
            # what was fetched is still written, the rest stays stale.
            print(f"  ! quota exhausted before {symbol}: {exc}")
            break
        except Exception as exc:  # noqa: BLE001 - one bad symbol must not sink the run
            print(f"  ! {symbol}: {type(exc).__name__}: {exc}")
            continue

        bars = result["bars"]
        date, last = bars[-1]
        prev_close = bars[-2][1]["c"] if len(bars) > 1 else last["c"]
        change = last["c"] - prev_close

        symbols[symbol] = {
            # Name and sector are static config, carried here rather than
            # only in meta.json so the page can label every row even on a
            # first run, or when the EDGAR half is unavailable.
            "n": config.display_name(symbol),
            "sec": config.sector(symbol),
            "c": round(last["c"], 4),
            "o": round(last["o"], 4),
            "h": round(last["h"], 4),
            "l": round(last["l"], 4),
            "v": last["v"],
            "pc": round(prev_close, 4),
            "d": round(change, 4),
            "dp": round(change / prev_close * 100.0, 4) if prev_close else 0.0,
            "s": "ok",
            "asof": date,
        }
        newest_date = max(newest_date, date)
        # The fetch is authoritative for the period it covers, so stored
        # points there are replaced rather than merged into. Merging alone
        # would keep a date the provider sent in error, such as a holiday,
        # until it aged out about 100 sessions later.
        fresh = {bar_date: bar["c"] for bar_date, bar in bars}
        older = {d: c for d, c in daily_pairs.get(symbol, {}).items() if d < bars[0][0]}
        daily_pairs[symbol] = older | fresh

    # Everything in `symbols` so far came off the wire this run. Count it
    # before the carry-forward loop adds rows that did not.
    fetched = len(symbols)

    # Carry forward anything we could not refresh, so the page keeps the row.
    for symbol in config.ALL_SYMBOLS:
        if symbol in symbols:
            continue
        carried = dict(prev_symbols.get(symbol) or {})
        if not carried:
            continue
        carried["s"] = "stale"
        symbols[symbol] = carried
        stale.append(symbol)

    # The guard has to ask "did this run achieve anything?", not "is there
    # any data?". Checking `symbols` after the carry-forward loop asked the
    # second question, so a run where every single fetch failed would
    # republish yesterday's prices and exit 0 -- a green build on a total
    # failure, which is the one outcome this project is built to prevent.
    if not fetched:
        raise RuntimeError(
            "every price fetch failed this run; refusing to republish "
            "carried-forward prices as a success "
            "(is ALPHAVANTAGE_API_KEY set, or is the daily quota gone?)"
        )

    save(
        "latest.json",
        {
            "schema": SCHEMA,
            "asof": newest_date or prev_latest.get("asof", ""),
            "generated": int(time.time()),
            "symbols": symbols,
            "stale": sorted(stale),
            # The page must know which symbols are index proxies so they stay
            # out of the watchlist. It cannot wait for meta.json, which only
            # the weekend run writes.
            "proxies": list(config.PROXIES),
        },
    )
    save("daily.json", to_series(daily_pairs, config.DAILY_POINTS))
    # Market cap tracks today's close, so re-derive it now that prices moved.
    derive_valuations()
    run_cross_asset(budget)
    run_filings()


def run_filings() -> None:
    """Refresh the filings rail. Keyless, so outside the Alpha Vantage budget."""
    try:
        sec = edgar.session()
    except RuntimeError as exc:
        print(f"  ! skipping filings: {exc}")
        return

    ciks = resolve_ciks_cached(sec)
    items: list[dict[str, Any]] = []
    for symbol in config.TICKERS:
        cik = ciks.get(symbol)
        if not cik:
            continue
        try:
            items.extend(edgar.fetch_filings(symbol, cik, sec))
        except Exception as exc:  # noqa: BLE001
            print(f"  ! filings {symbol}: {type(exc).__name__}: {exc}")

    items.sort(key=lambda row: row["date"], reverse=True)
    save("filings.json", {"schema": SCHEMA, "updated": int(time.time()), "items": items[:60]})


# --------------------------------------------------------------------------
# weekend: weekly history + fundamentals
# --------------------------------------------------------------------------

def run_weekend(budget: av.Budget, half: int) -> None:
    """Refresh half the weekly series. `half` is 0 on Saturday, 1 on Sunday.

    The proxies go first, on Saturday, because SPY and QQQ also feed the
    cross-asset comparison: the new week should not have to wait for Sunday.
    """
    session = av.new_session()
    weekly_pairs = to_pairs(load("weekly.json"))

    order = list(config.PROXIES) + list(config.TICKERS)
    midpoint = (len(order) + 1) // 2
    chunk = order[:midpoint] if half == 0 else order[midpoint:]

    fetched = 0
    for symbol in chunk:
        try:
            result = av.fetch_weekly(symbol, session, budget)
        except av.QuotaExhausted as exc:
            print(f"  ! quota exhausted before {symbol}: {exc}")
            break
        except Exception as exc:  # noqa: BLE001
            print(f"  ! {symbol}: {type(exc).__name__}: {exc}")
            continue
        weekly_pairs[symbol] = dict(zip(result["dates"], result["closes"], strict=True))
        fetched += 1

    # `weekly_pairs` is seeded from the stored weekly.json before the loop,
    # so testing it here asked "does history exist?" rather than "did this
    # run achieve anything?". With the key revoked on a Saturday every fetch
    # failed, the stored history kept the guard happy, and the job exited 0.
    if not fetched:
        raise RuntimeError(
            "every weekly fetch failed this run; refusing to report success "
            "on a run that achieved nothing "
            "(is ALPHAVANTAGE_API_KEY set, or is the daily quota gone?)"
        )
    save("weekly.json", to_series(weekly_pairs, config.WEEKLY_POINTS))

    run_cross_asset(budget)
    run_fundamentals(half)


def run_fundamentals(half: int) -> None:
    """Shares and EPS for half the watchlist, then derive market cap and P/E."""
    try:
        sec = edgar.session()
    except RuntimeError as exc:
        print(f"  ! skipping fundamentals: {exc}")
        return

    ciks = resolve_ciks_cached(sec)
    symbols: dict[str, Any] = load("meta.json").get("symbols", {})

    tickers = list(config.TICKERS)
    midpoint = (len(tickers) + 1) // 2
    chunk = tickers[:midpoint] if half == 0 else tickers[midpoint:]

    for symbol in chunk:
        row = dict(symbols.get(symbol) or {})
        row["name"] = config.display_name(symbol)
        row["sector"] = config.sector(symbol)

        cik = ciks.get(symbol)
        if cik:
            try:
                facts = edgar.fetch_fundamentals(symbol, cik, sec)
                row.update({k: v for k, v in facts.items() if v is not None})
            except Exception as exc:  # noqa: BLE001
                print(f"  ! fundamentals {symbol}: {type(exc).__name__}: {exc}")

        symbols[symbol] = row

    # Proxies get a label and nothing else; an ETF has no EPS to speak of.
    for symbol, label in config.PROXIES.items():
        symbols.setdefault(symbol, {"name": label, "sector": "Index proxy"})

    save(
        "meta.json",
        {
            "schema": SCHEMA,
            "updated": int(time.time()),
            "symbols": symbols,
            "proxies": list(config.PROXIES),
        },
    )
    derive_valuations()


def derive_valuations() -> None:
    """Recompute market cap and P/E from the newest close.

    This runs on *every* run, not just when the XBRL facts are refreshed,
    because market cap is shares x price and the price changes daily. Deriving
    it only at the weekend would print a week-old market cap beside a current
    price. Shares and EPS come from the stored facts, so this costs no
    requests at all.
    """
    meta = load("meta.json")
    symbols = meta.get("symbols")
    if not symbols:
        return
    prices = {
        symbol: row.get("c")
        for symbol, row in (load("latest.json").get("symbols") or {}).items()
    }
    if not prices:
        print("  note: no prices yet, leaving market cap and P/E unset")
        return

    for symbol, row in symbols.items():
        price = prices.get(symbol)
        shares, eps = row.get("shares"), row.get("eps")
        # Multi-class filers report an ambiguous share count, so they get no
        # market cap at all -- but EPS is per-share, so P/E still stands.
        usable = shares if symbol not in config.MULTI_CLASS else None
        row["mcap"] = round(price * usable / 1e9, 2) if price and usable else None
        row["pe"] = round(price / eps, 1) if price and eps and eps > 0 else None

    meta["symbols"] = symbols
    meta["proxies"] = list(config.PROXIES)
    save("meta.json", meta)


# --------------------------------------------------------------------------
# cross-asset comparison
# --------------------------------------------------------------------------

def weekly_grid() -> list[str]:
    """The date axis every comparison series is resampled onto.

    Alpha Vantage's weekly series is already Friday-dated, so reusing its
    dates puts equities, crypto and commodities on one grid for free. That
    sidesteps the calendar problem outright: crypto trades 365 days a year
    and equities about 252, and the usual fix -- forward-filling equities
    across weekends -- inserts zero-return days that deflate measured equity
    volatility by roughly 17% and corrupt every correlation. Downsampling to
    a weekly grid never invents a point.
    """
    dates = load("weekly.json").get("dates")
    if dates:
        return list(dates)
    # No weekly equity data yet (first run is a weekday). Generate Fridays so
    # the comparison still renders before the first weekend run.
    today = dt.date.today()
    friday = today - dt.timedelta(days=(today.weekday() - 4) % 7)
    return sorted(
        (friday - dt.timedelta(weeks=i)).isoformat()
        for i in range(config.WEEKLY_POINTS)
    )


def resample(points: list[tuple[str, float]], grid: list[str]) -> list[float | None]:
    """Last observation at or before each grid date; None before the series starts."""
    out: list[float | None] = []
    i, last = 0, None
    for date in grid:
        while i < len(points) and points[i][0] <= date:
            last = points[i][1]
            i += 1
        out.append(last)
    return out


def run_cross_asset(budget: av.Budget, reserve: int = 2) -> None:
    """Refresh the stalest comparison series that the remaining budget allows.

    The equities come first and take most of the day's 25 requests, so this
    drains what is left, oldest-first. Each call returns a series' entire
    history, so a series refreshed three days ago is missing three points out
    of thousands -- which is why rotating is nearly free, and why this must
    never compete with the equity refresh for budget.
    """
    # Raw daily points live under data/state/, which the site build does not
    # copy -- thousands of daily points per series are the input to the
    # resample, not something every visitor should download.
    stored = load(RAW_CROSS)
    series: dict[str, Any] = stored.get("series", {})

    def store(key: str, points: list[tuple[str, float]]) -> None:
        name, klass, unit, _fn, _extra, note = config.CROSS_ASSET[key]
        series[key] = {
            "name": name, "class": klass, "unit": unit, "note": note,
            "fred": key in config.FRED_BACKED,
            "updated": int(time.time()),
            "points": [[d, v] for d, v in points[-2000:]],
        }

    # Free: the equity proxies are already on disk in weekly.json, in the
    # same adjusted weekly series this rotation would pay to fetch.
    weekly = to_pairs(load("weekly.json"))
    reused = set()
    for key in config.CROSS_ASSET_FROM_WEEKLY:
        points = sorted(weekly.get(key, {}).items())
        if points:
            store(key, points)
            reused.add(key)
    if reused:
        print(f"  cross-asset: reused {', '.join(sorted(reused))} from weekly.json")

    attempted = succeeded = 0
    if budget.limit - budget.spent - reserve <= 0:
        print("  cross-asset: no budget left today, keeping stored series")
    else:
        now = time.time()
        # Only series that have actually gone stale. Once all of them are
        # current the rotation spends nothing and the slack stays available
        # to the equity refresh.
        due = [
            k for k in config.CROSS_ASSET
            if k not in reused
            and now - series.get(k, {}).get("updated", 0) >= config.CROSS_ASSET_MAX_AGE
        ]
        order = sorted(due, key=lambda k: series.get(k, {}).get("updated", 0))
        if not order:
            print("  cross-asset: all series current, nothing to refresh")
        session = av.new_session()
        for key in order:
            # Check the live counter rather than slicing `order` by a
            # one-request-per-series estimate: _payload retries twice, so a
            # single series can cost three requests, and the old slice let
            # the rotation eat the reserve it was supposed to leave behind.
            if budget.spent + av.MAX_REQUEST_COST > budget.limit - reserve:
                print("  cross-asset: holding the rest of the budget in reserve")
                break
            attempted += 1
            try:
                points = av.fetch_cross_asset(key, session, budget)
            except av.QuotaExhausted as exc:
                print(f"  ! cross-asset quota exhausted before {key}: {exc}")
                break
            except Exception as exc:  # noqa: BLE001
                print(f"  ! cross-asset {key}: {type(exc).__name__}: {exc}")
                continue
            succeeded += 1
            store(key, points)

    grid = weekly_grid()
    # The grid is the union of every equity's dates, so one refreshed stock
    # adds the new week before SPY and QQQ have a price for it. Resampling
    # would then repeat their last close, which reads as a flat week rather
    # than a missing one. Hold the new week back until both have it.
    if reused:
        covered = min(series[key]["points"][-1][0] for key in reused)
        held = [d for d in grid if d > covered]
        if held:
            print(f"  cross-asset: holding back {', '.join(held)} until the proxies have it")
            grid = [d for d in grid if d <= covered]
    out: dict[str, Any] = {}

    for key, row in series.items():
        points = [(d, v) for d, v in row.get("points", [])]
        values = resample(points, grid)
        present = [v for v in values if v is not None]
        out[key] = {
            k: row[k] for k in ("name", "class", "unit", "note", "fred", "updated")
            if k in row
        }
        out[key]["values"] = values
        # A series that touched zero or below cannot be rebased to 100 -- the
        # sign flips and percentage change divides through zero. WTI settled
        # at -$37.63 on 2020-04-20, so this is not hypothetical. The page
        # refuses to rebase such a window rather than drawing nonsense.
        out[key]["min"] = min(present) if present else None

    save(
        "crossasset.json",
        {
            "schema": SCHEMA,
            "updated": int(time.time()),
            "dates": grid,
            "series": out,
            "fred_notice": config.FRED_NOTICE,
        },
    )
    save(RAW_CROSS, {"schema": SCHEMA, "series": series})

    # This rotation could not fail: every per-series exception was swallowed
    # and the function returned normally, so a provider outage looked exactly
    # like "nothing was due". Writing the files first and raising afterwards
    # keeps the partial result and still turns the run red.
    if attempted and not succeeded:
        raise RuntimeError(
            f"all {attempted} cross-asset fetch(es) failed this run; "
            "the comparison is no longer being refreshed"
        )


_cik_cache: dict[str, str] | None = None


def resolve_ciks_cached(sec) -> dict[str, str]:
    """One ticker->CIK lookup per run, shared by filings and fundamentals."""
    global _cik_cache
    if _cik_cache is None:
        try:
            _cik_cache = edgar.resolve_ciks(config.ALL_SYMBOLS, sec)
            missing = sorted(set(config.TICKERS) - set(_cik_cache))
            if missing:
                print(f"  note: no CIK for {', '.join(missing)}")
        except Exception as exc:  # noqa: BLE001
            print(f"  ! CIK lookup failed: {type(exc).__name__}: {exc}")
            _cik_cache = {}
    return _cik_cache


# --------------------------------------------------------------------------

def main() -> int:
    load_env()
    # Weekday vs weekend is decided in US Eastern terms, because that is what
    # "a trading day" means; a UTC-evening run is still the same session.
    #
    # zoneinfo needs the IANA database, which Linux has and Windows does not
    # unless `tzdata` is installed. Rather than take a dependency for this,
    # fall back to a fixed -5. That is EST, so it is an hour off during EDT --
    # harmless at this schedule, since 23:00 UTC is 18:00 or 19:00 ET and the
    # calendar day is the same either way. It would matter if the cron moved
    # near a midnight boundary.
    now_utc = dt.datetime.now(dt.UTC)
    try:
        from zoneinfo import ZoneInfo

        now_et = now_utc.astimezone(ZoneInfo("America/New_York"))
    except Exception:  # noqa: BLE001 - no tzdata available
        now_et = now_utc - dt.timedelta(hours=5)
    weekday = now_et.weekday()  # Mon=0 .. Sun=6
    forced = os.getenv("PETRA_FORCE_MODE", "").strip().lower()

    budget = av.Budget(config.AV_DAILY_BUDGET)
    mode = forced or ("weekend" if weekday >= 5 else "weekday")
    print(f"Petra: {mode} run ({now_et:%Y-%m-%d %H:%M} ET), budget {budget.limit}")

    if mode == "weekend":
        run_weekend(budget, 0 if weekday == 5 else 1)
    else:
        run_weekday(budget)

    # Last line of defence, whichever path ran. Either path can in principle
    # swallow every individual failure and leave nothing behind; the page is
    # unusable without latest.json, so a run that cannot produce or preserve
    # one has failed regardless of what the individual steps reported.
    if not load("latest.json").get("symbols"):
        raise RuntimeError(
            "no usable latest.json after the run -- the dashboard would have "
            "no prices. Check that ALPHAVANTAGE_API_KEY is set."
        )

    print(f"Done. Used {budget.spent} of {budget.limit} Alpha Vantage requests.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
