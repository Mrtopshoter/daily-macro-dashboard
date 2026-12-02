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

## Data sources

- Yahoo Finance chart API — indicators and DXY closes.
- U.S. Department of the Treasury, *Daily Treasury Par Yield Curve Rates* official
  CSVs (current-month CSV + per-year archive CSVs under
  `home.treasury.gov/resource-center/data-chart-center/interest-rates/`,
  `2 Yr` / `10 Yr` columns located by header name) — 2Y / 10Y yields,
  cross-checked against Yahoo `^TNX`.

All derived ratios and the quadrant judgement are self-computed and labelled as such.

## How it updates

`update_data.py` (Python stdlib only) writes `data/latest_macro_data.json`.
GitHub Actions (`.github/workflows/update_macro_data.yml`) runs it daily at
23:30 UTC (07:30 Beijing time), assembles the static site bundle and deploys
it to GitHub Pages — the same proven pattern as `macro-option-monitor`.
The JSON committed in the repo serves as the fallback snapshot if a live
fetch hits a transient error (e.g. Yahoo rate-limiting a datacenter IP);
per-symbol fallback to the previously committed values is built into the
script. The workflow can also be run manually from the Actions tab.

Research notes / watchlist from the Muse version are owner-private data and are
intentionally **not** part of this public repository.

Data display only; not investment advice.
