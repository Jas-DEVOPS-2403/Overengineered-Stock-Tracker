"""Series alignment, resampling, valuation guards and .env loading."""

import json
import os

import fetch_snapshot as fs
from app import config

# ---------------------------------------------------------------------------
# Shared-axis alignment
#
# Series are published as one date axis plus per-symbol arrays. If a symbol
# is padded wrongly, index i stops meaning the same date for every symbol and
# one failed fetch silently shifts a whole line on the chart.
# ---------------------------------------------------------------------------

def test_missing_points_are_padded_with_null_not_closed_up():
    pairs = {
        "A": {"2026-01-01": 1.0, "2026-01-02": 2.0, "2026-01-03": 3.0},
        "B": {"2026-01-01": 10.0, "2026-01-03": 30.0},  # no 01-02
    }
    out = fs.to_series(pairs, keep=10)
    assert out["dates"] == ["2026-01-01", "2026-01-02", "2026-01-03"]
    assert out["closes"]["B"] == [10.0, None, 30.0]
    assert len(out["closes"]["A"]) == len(out["closes"]["B"]) == len(out["dates"])


def test_series_round_trips_through_the_published_form():
    pairs = {"A": {"2026-01-01": 1.0, "2026-01-02": 2.0}}
    assert fs.to_pairs(fs.to_series(pairs, keep=10)) == pairs


def test_keep_trims_the_oldest_points():
    pairs = {"A": {f"2026-01-{d:02d}": float(d) for d in range(1, 11)}}
    out = fs.to_series(pairs, keep=3)
    assert out["dates"] == ["2026-01-08", "2026-01-09", "2026-01-10"]


def test_padding_nulls_do_not_survive_a_round_trip_as_values():
    out = fs.to_series({"A": {"2026-01-01": 1.0}, "B": {"2026-01-02": 2.0}}, keep=10)
    assert fs.to_pairs(out) == {"A": {"2026-01-01": 1.0}, "B": {"2026-01-02": 2.0}}


# ---------------------------------------------------------------------------
# Resampling onto the weekly grid
# ---------------------------------------------------------------------------

def test_resample_takes_the_last_observation_at_or_before_each_date():
    points = [("2026-01-01", 1.0), ("2026-01-05", 5.0), ("2026-01-09", 9.0)]
    grid = ["2026-01-02", "2026-01-06", "2026-01-10"]
    assert fs.resample(points, grid) == [1.0, 5.0, 9.0]


def test_resample_is_none_before_the_series_begins():
    # Bitcoin has no 1999 price; the line must start late rather than being
    # back-filled with its first known value.
    points = [("2026-01-05", 5.0)]
    assert fs.resample(points, ["2026-01-01", "2026-01-06"]) == [None, 5.0]


def test_resample_holds_the_last_value_across_a_gap():
    points = [("2026-01-01", 1.0)]
    assert fs.resample(points, ["2026-01-01", "2026-02-01"]) == [1.0, 1.0]


def test_resample_never_invents_a_point_between_observations():
    # Downsampling only ever selects a real observation; no interpolation.
    points = [("2026-01-01", 10.0), ("2026-01-31", 20.0)]
    assert fs.resample(points, ["2026-01-15"]) == [10.0]


# ---------------------------------------------------------------------------
# Derived valuations
# ---------------------------------------------------------------------------

def _write(tmp_path, name, body):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")


def test_market_cap_is_shares_times_price_in_billions(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    _write(tmp_path, "meta.json", {"symbols": {"AAPL": {"shares": 15e9, "eps": 7.0}}})
    _write(tmp_path, "latest.json", {"symbols": {"AAPL": {"c": 200.0}}})
    fs.derive_valuations()
    out = json.loads((tmp_path / "meta.json").read_text(encoding="utf-8"))
    assert out["symbols"]["AAPL"]["mcap"] == 3000.0
    assert out["symbols"]["AAPL"]["pe"] == 28.6


def test_multi_class_filers_get_no_market_cap(tmp_path, monkeypatch):
    # EDGAR reports shares per class with no usable class dimension, so
    # Berkshire returns ~941k Class A shares against a Class B price. A
    # market cap three orders of magnitude wrong is worse than a dash.
    assert "BRK-B" in config.MULTI_CLASS
    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    _write(tmp_path, "meta.json", {"symbols": {"BRK-B": {"shares": 941481, "eps": None}}})
    _write(tmp_path, "latest.json", {"symbols": {"BRK-B": {"c": 500.0}}})
    fs.derive_valuations()
    out = json.loads((tmp_path / "meta.json").read_text(encoding="utf-8"))
    assert out["symbols"]["BRK-B"]["mcap"] is None


def test_multi_class_filers_keep_their_pe(tmp_path, monkeypatch):
    # EPS is per-share already, so the ratio is still right even when the
    # share count is not.
    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    _write(tmp_path, "meta.json", {"symbols": {"GOOGL": {"shares": 0, "eps": 10.0}}})
    _write(tmp_path, "latest.json", {"symbols": {"GOOGL": {"c": 150.0}}})
    fs.derive_valuations()
    out = json.loads((tmp_path / "meta.json").read_text(encoding="utf-8"))
    assert out["symbols"]["GOOGL"]["mcap"] is None
    assert out["symbols"]["GOOGL"]["pe"] == 15.0


def test_negative_eps_yields_no_pe(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    _write(tmp_path, "meta.json", {"symbols": {"X": {"shares": 1e9, "eps": -2.0}}})
    _write(tmp_path, "latest.json", {"symbols": {"X": {"c": 10.0}}})
    fs.derive_valuations()
    out = json.loads((tmp_path / "meta.json").read_text(encoding="utf-8"))
    assert out["symbols"]["X"]["pe"] is None


def test_valuations_are_left_alone_when_no_prices_exist(tmp_path, monkeypatch):
    # The weekend path runs before any price has been fetched on a fresh
    # deploy; it must not wipe stored values with None.
    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    _write(tmp_path, "meta.json", {"symbols": {"AAPL": {"shares": 1e9, "mcap": 123.0}}})
    fs.derive_valuations()
    out = json.loads((tmp_path / "meta.json").read_text(encoding="utf-8"))
    assert out["symbols"]["AAPL"]["mcap"] == 123.0


# ---------------------------------------------------------------------------
# Configuration invariants
# ---------------------------------------------------------------------------

def test_the_daily_budget_actually_fits():
    # 25 requests/day is a hard cap. Equities are fetched every weekday;
    # the comparison series rotate on a 72h cycle.
    per_day = len(config.ALL_SYMBOLS) + len(config.CROSS_ASSET) / 3
    assert per_day <= config.AV_DAILY_BUDGET - 2, (
        f"{per_day:.1f} average requests/day leaves no retry headroom"
    )


def test_every_tracked_symbol_has_a_name_and_sector():
    for symbol in config.ALL_SYMBOLS:
        assert config.display_name(symbol) != symbol or symbol in config.PROXIES
        assert config.sector(symbol)


def test_proxies_are_not_also_watchlist_tickers():
    assert not set(config.PROXIES) & set(config.TICKERS)


def test_fred_backed_series_are_declared_so_the_notice_renders():
    for key in config.FRED_BACKED:
        assert key in config.CROSS_ASSET


# ---------------------------------------------------------------------------
# .env loading
# ---------------------------------------------------------------------------

def test_env_file_populates_missing_variables(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("FOO_TEST=bar\n# a comment\n\n", encoding="utf-8")
    monkeypatch.delenv("FOO_TEST", raising=False)
    fs.load_env(str(path))
    assert os.environ["FOO_TEST"] == "bar"


def test_real_environment_wins_over_the_file(tmp_path, monkeypatch):
    # CI has no .env; secrets arrive as real variables and must not be
    # overridden by a stray file.
    path = tmp_path / ".env"
    path.write_text("FOO_TEST=from-file\n", encoding="utf-8")
    monkeypatch.setenv("FOO_TEST", "from-env")
    fs.load_env(str(path))
    assert os.environ["FOO_TEST"] == "from-env"


def test_quotes_are_stripped(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text('FOO_TEST="quoted"\n', encoding="utf-8")
    monkeypatch.delenv("FOO_TEST", raising=False)
    fs.load_env(str(path))
    assert os.environ["FOO_TEST"] == "quoted"


def test_a_missing_env_file_is_not_an_error():
    fs.load_env("definitely-not-here.env")


# ---------------------------------------------------------------------------
# Empty-run guards
#
# Found in production: with no ALPHAVANTAGE_API_KEY in CI, every fetch on the
# weekend path failed, each one was swallowed by the per-symbol except, and
# the job exited 0 having published an empty file. A green build on a total
# failure -- the exact silent death this project exists to avoid.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Empty-run guards
#
# Both fetch paths seed themselves from stored data before fetching, so a
# guard written against "is there any data?" passes on a run where every
# single fetch failed -- a green build on a total outage, which is the one
# failure mode this project exists to rule out. The guards therefore count
# what THIS run pulled off the wire. These tests pin both halves of that:
# total failure must raise even when history is stored, and a partial
# failure must not.
# ---------------------------------------------------------------------------

def _daily_payload(close=100.0):
    return {
        "Time Series (Daily)": {
            "2026-01-02": {
                "1. open": str(close), "2. high": str(close), "3. low": str(close),
                "4. close": str(close), "5. volume": "1000",
            }
        }
    }


def _weekly_payload(close=100.0):
    return {"Weekly Adjusted Time Series": {"2026-01-02": {"5. adjusted close": str(close)}}}


def _fake_session(monkeypatch, payloads):
    """Queue payloads for the next av.new_session(). Anything past the end of
    the queue comes back as {}, which fails parsing -- i.e. a dead symbol."""
    from conftest import FakeSession

    from app import alphavantage as av

    session = FakeSession(list(payloads))
    monkeypatch.setattr(av, "new_session", lambda: session)
    return session


def test_weekend_refuses_to_report_success_having_fetched_nothing(tmp_path, monkeypatch):
    import pytest

    from app import alphavantage as av

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ALPHAVANTAGE_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="achieved nothing"):
        fs.run_weekend(av.Budget(25), half=0)


def test_weekend_still_fails_when_every_fetch_fails_but_history_is_stored(tmp_path, monkeypatch):
    # The regression this guard was rewritten for. Stored history used to
    # satisfy it, so revoking the key on a Saturday produced a green run.
    import pytest

    from app import alphavantage as av

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ALPHAVANTAGE_API_KEY", raising=False)
    _write(tmp_path, "weekly.json", {"dates": ["2026-01-02"], "closes": {"SPY": [100.0]}})
    monkeypatch.setattr(fs, "run_cross_asset", lambda *a, **k: None)
    monkeypatch.setattr(fs, "run_fundamentals", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="achieved nothing"):
        fs.run_weekend(av.Budget(25), half=0)


def test_weekend_tolerates_a_partial_failure(tmp_path, monkeypatch):
    # One good fetch among failures is a real run, and must not raise.
    from app import alphavantage as av

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(fs, "run_cross_asset", lambda *a, **k: None)
    monkeypatch.setattr(fs, "run_fundamentals", lambda *a, **k: None)
    _fake_session(monkeypatch, [_weekly_payload()])
    fs.run_weekend(av.Budget(25), half=0)
    assert json.loads((tmp_path / "weekly.json").read_text())["closes"]


def test_weekday_still_fails_when_every_fetch_fails_but_prices_are_stored(tmp_path, monkeypatch):
    # The same latent flaw on the weekday path: `symbols` is checked after
    # the carry-forward loop has refilled it from yesterday's prices.
    import pytest

    from app import alphavantage as av

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ALPHAVANTAGE_API_KEY", raising=False)
    _write(tmp_path, "latest.json", {"symbols": {"AAPL": {"c": 100.0, "s": "ok"}}})
    with pytest.raises(RuntimeError, match="every price fetch failed"):
        fs.run_weekday(av.Budget(25))


def test_weekday_tolerates_a_partial_failure(tmp_path, monkeypatch):
    from app import alphavantage as av

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(fs, "run_cross_asset", lambda *a, **k: None)
    monkeypatch.setattr(fs, "run_filings", lambda *a, **k: None)
    _fake_session(monkeypatch, [_daily_payload()])
    fs.run_weekday(av.Budget(25))
    assert json.loads((tmp_path / "latest.json").read_text())["symbols"]


def test_a_stored_holiday_is_removed_by_the_next_fetch(tmp_path, monkeypatch):
    # 2026-01-01 was stored by an earlier run and the provider no longer
    # returns it as a session. History older than the fetch must survive.
    from app import alphavantage as av

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(fs, "run_cross_asset", lambda *a, **k: None)
    monkeypatch.setattr(fs, "run_filings", lambda *a, **k: None)
    _write(tmp_path, "daily.json", {
        "dates": ["2025-12-30", "2025-12-31", "2026-01-01"],
        "closes": {config.ALL_SYMBOLS[0]: [97.0, 98.0, 98.0]},
    })
    day = _daily_payload()["Time Series (Daily)"]["2026-01-02"]
    _fake_session(monkeypatch, [{"Time Series (Daily)": {
        "2025-12-31": {**day, "4. close": "98.0"},
        "2026-01-01": {**day, "5. volume": "0"},
        "2026-01-02": day,
    }}])
    fs.run_weekday(av.Budget(25))
    daily = json.loads((tmp_path / "daily.json").read_text())
    assert daily["dates"] == ["2025-12-30", "2025-12-31", "2026-01-02"]
    row = json.loads((tmp_path / "latest.json").read_text())["symbols"][config.ALL_SYMBOLS[0]]
    assert (row["asof"], row["pc"], row["d"]) == ("2026-01-02", 98.0, 2.0)


# ---------------------------------------------------------------------------
# Cross-asset rotation: budget reserve, equity reuse, and failing loudly
# ---------------------------------------------------------------------------

def _stale_state(tmp_path, keys, updated=0):
    _write(tmp_path, "state/crossasset.json",
           {"series": {k: {"updated": updated, "points": []} for k in keys}})


def test_cross_asset_raises_when_every_attempted_fetch_fails(tmp_path, monkeypatch):
    # This rotation swallowed every per-series exception and returned
    # normally, so a total provider outage was indistinguishable from
    # "nothing was due".
    import pytest

    from app import alphavantage as av

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ALPHAVANTAGE_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="cross-asset fetch"):
        fs.run_cross_asset(av.Budget(25))


def test_cross_asset_is_quiet_when_nothing_is_due(tmp_path, monkeypatch):
    # Nothing attempted is not a failure, so the guard must stay silent.
    import time

    from app import alphavantage as av

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    _stale_state(tmp_path, config.CROSS_ASSET, updated=int(time.time()))
    budget = av.Budget(25)
    fs.run_cross_asset(budget)
    assert budget.spent == 0


def test_cross_asset_reuses_the_equity_proxies_from_weekly_json(tmp_path, monkeypatch):
    # SPY and QQQ are in PROXIES and in CROSS_ASSET, and the weekend run
    # already fetches exactly the adjusted weekly series this rotation wants.
    # Fetching them again spent two of the day's 25 requests on nothing.
    import time

    from app import alphavantage as av

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    _write(tmp_path, "weekly.json",
           {"dates": ["2026-01-02"], "closes": {"SPY": [100.0], "QQQ": [200.0]}})
    others = [k for k in config.CROSS_ASSET if k not in config.CROSS_ASSET_FROM_WEEKLY]
    _stale_state(tmp_path, others, updated=int(time.time()))

    budget = av.Budget(25)
    fs.run_cross_asset(budget)

    published = json.loads((tmp_path / "crossasset.json").read_text())["series"]
    assert budget.spent == 0, "the proxies were refetched instead of reused"
    for key in config.CROSS_ASSET_FROM_WEEKLY:
        assert key in published
        assert any(v is not None for v in published[key]["values"])


def test_a_new_week_waits_until_the_proxies_have_it(tmp_path, monkeypatch):
    # AAPL has the week of 2026-01-09 and SPY and QQQ do not. Publishing it
    # repeated their previous close, which the backtest read as a 0% week.
    import time

    from app import alphavantage as av

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    others = [k for k in config.CROSS_ASSET if k not in config.CROSS_ASSET_FROM_WEEKLY]
    _stale_state(tmp_path, others, updated=int(time.time()))
    weeks = ["2026-01-02", "2026-01-09"]
    closes = {"AAPL": [10.0, 11.0], "SPY": [100.0, None], "QQQ": [200.0, 210.0]}
    _write(tmp_path, "weekly.json", {"dates": weeks, "closes": closes})
    fs.run_cross_asset(av.Budget(25))
    published = json.loads((tmp_path / "crossasset.json").read_text())
    assert published["dates"] == weeks[:1]
    assert published["series"]["QQQ"]["values"] == [200.0]

    # Once both have it, the week appears.
    closes["SPY"][1] = 101.0
    _write(tmp_path, "weekly.json", {"dates": weeks, "closes": closes})
    fs.run_cross_asset(av.Budget(25))
    published = json.loads((tmp_path / "crossasset.json").read_text())
    assert published["dates"] == weeks
    assert published["series"]["SPY"]["values"] == [100.0, 101.0]


def test_saturday_refreshes_the_proxies_and_the_weekend_covers_everything(tmp_path, monkeypatch):
    from app import alphavantage as av

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(fs, "run_cross_asset", lambda *a, **k: None)
    monkeypatch.setattr(fs, "run_fundamentals", lambda *a, **k: None)
    asked = []

    def fetch(symbol, session, budget):
        asked.append(symbol)
        return {"symbol": symbol, "dates": ["2026-01-02"], "closes": [1.0]}

    monkeypatch.setattr(av, "fetch_weekly", fetch)
    fs.run_weekend(av.Budget(25), 0)
    assert set(config.PROXIES) <= set(asked)
    fs.run_weekend(av.Budget(25), 1)
    assert sorted(asked) == sorted(config.ALL_SYMBOLS)


def test_cross_asset_keeps_the_reserve_against_retries(tmp_path, monkeypatch):
    # A refused call is retried twice, so one series can cost three requests.
    # Sizing the loop at one request per series let the rotation eat the
    # reserve that the equity refresh depends on.
    from app import alphavantage as av

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    _stale_state(tmp_path, config.CROSS_ASSET, updated=0)
    refusal = {"Note": "throttled"}
    # Oldest-first, so the rotation reaches BTC and ETH: both are
    # DIGITAL_CURRENCY_DAILY. Every series costs the full worst case here --
    # two refusals, then data.
    crypto = {"Time Series (Digital Currency Daily)": {"2026-01-02": {"4. close": "50000.0"}}}
    _fake_session(monkeypatch, [refusal, refusal, crypto] * 8)

    budget = av.Budget(9)
    fs.run_cross_asset(budget, reserve=2)

    assert budget.limit - budget.spent >= 2, (
        f"spent {budget.spent} of {budget.limit}, leaving less than the reserve"
    )


def test_main_fails_when_no_prices_survive(tmp_path, monkeypatch):
    import pytest

    monkeypatch.setattr(fs, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PETRA_FORCE_MODE", "weekday")
    monkeypatch.setattr(fs, "run_weekday", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="no usable latest.json"):
        fs.main()
