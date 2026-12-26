# Daily Macro Dashboard

Live page: https://mrtopshoter.github.io/daily-macro-dashboard/

Ported from the Muse "Daily Macro Dashboard" for unified management on GitHub,
alongside [macro-option-monitor](https://github.com/Mrtopshoter/macro-option-monitor).

## Contents

- **8 macro indicators** — S&P 500 (`^GSPC`), DXY (`DX-Y.NYB`), Bitcoin (`BTC-USD`),
  WTI (`CL=F`), Gold (`GC=F`), 10Y yield (`^TNX`), VIX (`^VIX`), HYG — each with a
  30-day sparkline, source and timestamp.
- **Signal cross-check** (self-computed): equity / credit / volatility.
- **DXY × Treasury spread (10Y-2Y) liquidity quadrant** — Lao Lei framework.
  Judged on 5-trading-day changes with 10-day confirmation (1-day display only);
  conflicting windows are flagged as divergent/transitional.

## Data sources & resilience

- **Primary sources**
  - **CNBC** quote/chart endpoints — primary source for market indicators and DXY closes.
  - **U.S. Department of the Treasury**, *Daily Treasury Par Yield Curve Rates* official
    CSVs (current-month CSV + per-year archive CSVs under
    `home.treasury.gov/resource-center/data-chart-center/interest-rates/`,
    `2 Yr` / `10 Yr` columns located by header name) — primary source for 2Y / 10Y yields
    and the 10Y–2Y spread.
- **Multi-layer fallbacks** — if a primary source is unavailable or rate-limited,
  `update_data.py` degrades across secondary public feeds (e.g. Yahoo Finance, FRED,
  Stooq / crypto spot endpoints) and, as a final per-symbol safeguard, retains the
  previously committed values from `data/latest_macro_data.json`.
- **Continuity checks** — incoming closes and yield series are validated for unit/scale
  normalization, monotonic dates, cross-source consistency (e.g. Treasury 10Y vs. `^TNX`),
  and abnormal-jump continuity before updating the snapshot.

All derived ratios and the quadrant judgement are self-computed and labelled as such.

## How it updates

- **Scheduled pipeline (`00:17 UTC` / `08:17` Beijing time)** — `update_data.py` (Python
  stdlib only) writes `data/latest_macro_data.json`. GitHub Actions
  (`.github/workflows/update_macro_data.yml`) runs daily at `00:17 UTC` (avoiding GitHub's
  `:00`/`:30` cron rush and running after U.S. Treasury's ~18:00 ET / 23:00 UTC publication),
  on pushes to `main` (ignoring snapshot-only changes), or manually via `workflow_dispatch`.
- **Main snapshot persistence** — on `main`, if `data/latest_macro_data.json` changes, the
  workflow commits it back to `main` with `[skip ci]` (`git commit`, `git pull --rebase`,
  `git push`) before assembling `_site/` and deploying to GitHub Pages.
- **Direct CORS live update** — the static dashboard (`index.html`) loads the committed
  snapshot immediately and supports direct browser-side CORS live refresh against public
  endpoints to pull fresher intraday quotes without a backend server.

## Testing

Unit tests run in CI before every data fetch/deploy and can be run locally with Python's
stdlib test runner:

```bash
python3 -m unittest discover -s tests -v
```

Research notes / watchlist from the Muse version are owner-private data and are
intentionally **not** part of this public repository.

Data display only; not investment advice.
