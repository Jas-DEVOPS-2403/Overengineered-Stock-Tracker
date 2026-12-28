# CLAUDE.md — Petra

End-of-day market watchlist. A daily GitHub Actions job writes five small JSON
files to the `data` branch; a static page reads them. No server, no database,
no key in the browser. The page is run locally and deliberately not hosted:
public display is not clearly covered by Alpha Vantage's or TradingView's
terms. Do not add a Pages deploy back without settling that first.

## Architecture

```
GitHub Actions (0 23 * * *)
  weekdays  -> Alpha Vantage TIME_SERIES_DAILY        x21 symbols
            -> SEC EDGAR filings                      x18 tickers
            -> latest.json, daily.json, filings.json
  weekends  -> Alpha Vantage TIME_SERIES_WEEKLY_ADJ   x~11 symbols
            -> SEC EDGAR companyfacts                 x~9 tickers
            -> weekly.json, meta.json

  -> data/ pushed to orphan `data` branch (single commit, force-pushed)

Locally: data branch extracted to web/data/, page served from web/
```

`fetch_snapshot.py` decides weekday vs weekend from the date in US Eastern
terms. `PETRA_FORCE_MODE=weekday|weekend` overrides it.

## Key files

| File | Purpose |
|---|---|
| `fetch_snapshot.py` | Orchestrator: mode choice, state merge, all five outputs |
| `app/alphavantage.py` | Daily/weekly series, request budget, quota detection |
| `app/edgar.py` | CIK resolution, filings, XBRL shares and EPS |
| `app/config.py` | Tracked symbols, names, sector map, limits |
| `app/backtest/` | Stage 2 backtest: weekly, fill at next close, golden-file pinned |
| `web/index.html` | Entire front end; React UMD from cdnjs, no build step |
| `.github/workflows/publish.yml` | Fetch, push data branch, alert on failure |

## Things that will bite you

**Alpha Vantage signals quota exhaustion with HTTP 200.** The body carries a
`Note` or `Information` key instead of data. `_payload` raises `QuotaExhausted`
on that; never "fix" it by only checking status codes, or the job will publish
empty files and call it success.

**The free tier is 25 requests/day and end-of-day only.** Weekday and weekend
work are split precisely so they never contend for the same budget. Adding
symbols past ~21 breaks that arithmetic unless the open-source/educational
allowance has been granted. `config.AV_DAILY_BUDGET` is the hard guard.

**`outputsize=full`, `TIME_SERIES_DAILY_ADJUSTED`, `OVERVIEW`, `NEWS_SENTIMENT`
and every `INDEX_DATA` endpoint are premium.** Do not drift onto them.

**SEC EDGAR requires a declared User-Agent** with a contact address, and caps
at 10 requests/second. `SEC_CONTACT_EMAIL` supplies it; the address is not
committed because this repo is public.

**Use `companyfacts`, not `companyconcept`.** The per-concept endpoint returns
200 with an empty unit list for some filers — Coca-Cola among them — while the
same facts are present in `companyfacts`. One request instead of three, and it
actually works.

**Multi-class filers have no usable share count.** EDGAR reports shares
outstanding per class with no usable class dimension, so Berkshire returns its
Class A count (~941k) against a Class B price. `config.MULTI_CLASS` lists the
affected tickers and they publish `mcap: null`. P/E is unaffected.

**Old XBRL tags linger.** Companies migrate between tags and the abandoned one
keeps returning its last values — Berkshire's 2013 EPS of 3035.0 would
otherwise be divided into a $500 price. `_latest_annual` rejects facts older
than two fiscal years.

**Market cap must be re-derived every run.** It is shares x price, and the
price changes daily while the share count refreshes weekly. `derive_valuations`
runs on both paths; deriving only at the weekend would print a week-old cap
beside a current price.

**Scheduled workflows in public repos auto-disable after 60 days of repository
inactivity**, and workflow runs do not count. The daily push to the `data`
branch is what keeps the timer alive. This repo has already been bitten once.

**The page cache-busts its fetches** with a time-bucketed stamp. That was
written for Pages' fixed `cache-control: max-age=600`; it is harmless locally
and is kept so a future host does not serve stale JSON.

**Cross-asset series refresh on a staleness rotation.** `run_cross_asset`
spends only what the equity refresh leaves, oldest-first, with two requests
held in reserve. A series is skipped entirely unless it is older than
`CROSS_ASSET_MAX_AGE` (72h), which matters because **the published grid is
weekly**: refreshing an input more than once a week adds nothing but the
current partial week. Nine series on a 72h cycle averages 3 requests/day
against 16 for equities, so the day runs at ~19 of 25.

**The equity benchmark is part of that rotation, not the weekend run.** It
was briefly derived from `weekly.json`, which only the weekend path writes --
so on any Monday the cross-asset chart had no equity line until the following
Saturday, i.e. an asset-class comparison missing the main asset class. SPY and
QQQ are now `TIME_SERIES_WEEKLY_ADJUSTED` entries in `CROSS_ASSET`, which also
keeps them total return.

**A new week is held back until SPY and QQQ both have it.** The weekly grid is
the union of all equity dates, and the weekend refresh covers half the symbols
a day. Without the hold, the first half added the week and the resample
repeated the proxies' last close, a false 0% week that the backtest read. The
proxies are also refreshed first, on Saturday, so the hold is rarely needed.

**Raw cross-asset points live in `data/state/crossasset.json`,** which the page
never fetches. It is the input to the weekly resample; shipping thousands of
daily points per series to the browser would be pointless.

**Three cross-asset endpoints, three unrelated response shapes:**
`DIGITAL_CURRENCY_DAILY` is a date-keyed dict, `GOLD_SILVER_HISTORY` is a list
of `{date, price}` newest-first, and the EIA series are a list of
`{date, value}` newest-first. The EIA ones write `"."` for a missing
observation, which `float()` rejects.

## Front end notes

Ported from a design handoff (`Stock tracker dashboard design.zip`). The
handoff's markup used a design-canvas template DSL (`sc-for`, `sc-if`,
`style-hover`) compiled by its own `support.js`, which it states is **not part
of the implementation** — so the markup was translated to `React.createElement`
and `support.js` dropped. `renderVals()` kept its shape and name, and the pure
helpers (`fmt`, `sp`, `cap`, `pts`, `ago`) carried over unchanged.

Adaptations forced by end-of-day data:

- The prototype's 2-second random walk is gone. Nothing polls.
- The tile sparkline is ~25 **daily** closes, not intraday, plus an O/H/L/C bar
  for the session the sparkline cannot show.
- Range tabs are 5D/1M/3M (daily) and 1Y/5Y (weekly adjusted), not 1D–1Y.
- "Live · h:mm:ss ET" became "Close of {date}".
- The flash animation fires once on load for prices that changed since this
  visitor's last look, rather than on a synthetic tick.
- The news sidebar is SEC filings; form type is the category.

Theme lives on `document.documentElement` (set before paint by an inline
script) so `body` can follow `--bg` and light mode has no dark gutter.

## Local run

```bash
pip install -r requirements.txt

# against the published data (no quota spent)
git fetch origin data && mkdir -p web/data
git archive -o data.tar FETCH_HEAD && tar -xf data.tar -C web/data && rm data.tar
python -m http.server -d web 8137

# or build it yourself (spends the day's quota)
ALPHAVANTAGE_API_KEY=... SEC_CONTACT_EMAIL=you@example.com python fetch_snapshot.py
mkdir -p web/data && cp data/*.json web/data/
```

Never `git checkout FETCH_HEAD -- .` into `web/data` locally: it also stages
the data files into `main`'s index. The workflow can do it because its
checkout is thrown away.

`data/` and `web/data/` are gitignored — published data lives on the `data`
branch, and `main` holds source only.
