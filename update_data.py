#!/usr/bin/env python3
"""
Daily Macro Dashboard data updater (schemaVersion 2).

Sources (layered, labelled per symbol in output JSON):
  1. CNBC Harmony 3M daily bars + CNBC Live Quote batch (primary, keyless)
  2. Yahoo Finance chart API (fast-fail with thread-safe 403/429 circuit breaker)
  3. Official institutional historical series (CBOE VIX, U.S. Treasury 10Y,
     FRED SP500 / VIXCLS / DGS10 / DCOILWTICO / CBBTCUSD, CoinGecko BTC)
  4. TradingView public scanner point fallback (date-aware sparkline merge)
  5. Previously saved snapshot (local data/latest_macro_data.json or Pages URL)

Yield curve for Liquidity Quadrant:
  - U.S. Department of the Treasury Daily Par Yield Curve Rates official CSVs
    (current-month + current year + prior year fetched concurrently)
  - Fallback: FRED DGS2 + DGS10 CSV

Quadrant framework (Lao Lei): judged on 5-trading-day changes (10-day
confirmation, 1-day display only):
  Q1 DXY up   + spread down = tightening, valuation pressure (worst)
  Q2 DXY up   + spread up   = structural divergence
  Q3 DXY down + spread up   = liquidity release (best)
  Q4 DXY down + spread down = recession / safe-haven

Shadow layer (影子验证, 2026-12-27): copper/gold, oil/gold, VX futures
monthly spread red/blue light, Cboe total put/call vs EMA21 deviation,
bear/bull steepening split -> data/shadow_macro.json. Shadow only; it
never feeds the 8-indicator quadrant verdict, and a shadow failure
degrades the shadow file only (flagged stale/degraded), never the
main pipeline. Ported from the local pre-schemaVersion-2 build and
adapted to this file's series/treasury/liquidity shapes (CNBC-primary
CL/GC series reused, HG via CNBC @HG.1 -> Yahoo HG=F -> TradingView).

Python 3.12 stdlib only — zero pip installs required.
"""
import argparse
import concurrent.futures
import csv
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import workbench_history as wh

UA = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
    )
}

# FRED's edge stalls (read-timeout) for browser-like or unknown
# User-Agents; plain HTTP-client UAs are served immediately.
FRED_UA = {"User-Agent": "curl/8.0"}

NY_TZ = ZoneInfo("America/New_York")

PAGES_DATA_URL = (
    "https://mrtopshoter.github.io/daily-macro-dashboard/"
    "data/latest_macro_data.json"
)

PRIMARY_SOURCES = {"CNBC", "Yahoo Finance"}

TREASURY_OFFICIAL_SOURCE = (
    "U.S. Treasury Daily Par Yield Curve Rates (official CSV)"
)
FRED_YIELDS_SOURCE = "FRED DGS2/DGS10 (official Federal Reserve series)"

SYMBOLS = [
    ("^GSPC",    "标普500指数",        ""),
    ("DX-Y.NYB", "美元指数 (DXY)",     ""),
    ("BTC-USD",  "比特币现货",         "USD"),
    ("CL=F",     "WTI 原油期货",       "USD"),
    ("GC=F",     "黄金期货",           "USD"),
    ("^TNX",     "10年美债收益率",     "%"),
    ("^VIX",     "VIX 波动率指数",     ""),
    ("HYG",      "高收益债 ETF (HYG)", "USD"),
]

CNBC_CHART_MAP = {
    "^GSPC":    ".SPX",
    "DX-Y.NYB": ".DXY",
    "BTC-USD":  "BTC=",
    "CL=F":     "@CL.1",
    "GC=F":     "@GC.1",
    "^TNX":     "US10Y",
    "^VIX":     ".VIX",
    "HYG":      "HYG",
}

TV_MAP = {
    "^GSPC":    "SP:SPX",
    "DX-Y.NYB": "TVC:DXY",
    "BTC-USD":  "COINBASE:BTCUSD",
    "CL=F":     "NYMEX:CL1!",
    "GC=F":     "COMEX:GC1!",
    "^TNX":     "TVC:US10Y",
    "^VIX":     "TVC:VIX",
    "HYG":      "AMEX:HYG",
}

_LAST_TREASURY_SOURCE = TREASURY_OFFICIAL_SOURCE


class YahooCircuitBreaker:
    """Thread-safe circuit breaker: skip Yahoo after threshold symbols hit 403/429."""

    def __init__(self, threshold=2):
        self.threshold = threshold
        self._lock = threading.Lock()
        self._blocked_symbols = set()

    def is_open(self):
        with self._lock:
            return len(self._blocked_symbols) >= self.threshold

    def record_rate_limit(self, symbol):
        with self._lock:
            self._blocked_symbols.add(symbol)
            return len(self._blocked_symbols) >= self.threshold

    def reset(self):
        with self._lock:
            self._blocked_symbols.clear()


YAHOO_BREAKER = YahooCircuitBreaker(threshold=2)


def fetch(url, timeout=15, headers=None):
    req = urllib.request.Request(url, headers=headers or UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def norm_tnx(v):
    """^TNX chart closes on Yahoo are quoted x10 (e.g. 50.54 = 5.054%)."""
    return v / 10.0 if v > 20 else v


def parse_cnbc_float(val):
    """Parse CNBC numeric string (stripping commas and %), or return None."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s.upper() in ("UNCH", "N/A", "NA", "--", "-"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


_TZ_NO_COLON_RE = re.compile(r"([+-]\d{2})(\d{2})$")


def _parse_iso_datetime(raw):
    """Parse ISO-8601 datetime string (supports Z and ±HHMM offsets on 3.9-3.12+)."""
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    else:
        s = _TZ_NO_COLON_RE.sub(r"\1:\2", s)
    return datetime.fromisoformat(s)


def parse_cnbc_last_time(raw, is_btc=False):
    """Parse CNBC last_time into (asof_utc_iso, quote_date_iso, has_time).

    Handles ISO timestamps with TZ offset (e.g. 2026-12-26T07:06:00.000-0500)
    as well as date-only strings (YYYY-MM-DD -> YYYY-MM-DDT21:00:00+00:00).
    """
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if "T" not in s:
        try:
            d = date.fromisoformat(s[:10])
        except ValueError:
            return None
        d_iso = d.isoformat()
        return (f"{d_iso}T21:00:00+00:00", d_iso, False)
    try:
        dt = _parse_iso_datetime(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc if is_btc else NY_TZ)
    dt_utc = dt.astimezone(timezone.utc).replace(microsecond=0)
    quote_date = (
        dt_utc.date().isoformat()
        if is_btc
        else dt.astimezone(NY_TZ).date().isoformat()
    )
    return (dt_utc.isoformat(), quote_date, True)


def parse_cnbc_tradetime(tt, is_btc=False):
    """Derive a UTC ISO asOf string from a CNBC bar tradeTime (YYYYMMDD...)."""
    s = str(tt or "").strip()
    if len(s) < 8 or not s[:8].isdigit():
        return None
    d = date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
    d_iso = d.isoformat()
    if len(s) >= 14 and s[8:14].isdigit() and s[8:14] != "000000":
        tz = timezone.utc if is_btc else NY_TZ
        dt = datetime(
            int(s[0:4]), int(s[4:6]), int(s[6:8]),
            int(s[8:10]), int(s[10:12]), int(s[12:14]),
            tzinfo=tz,
        )
        return dt.astimezone(timezone.utc).isoformat()
    if is_btc:
        return f"{d_iso}T00:00:00+00:00"
    return f"{d_iso}T21:00:00+00:00"


def cnbc_chart(symbol, timeout=12):
    """Fetch 3M daily bars from CNBC Harmony for a dashboard symbol.

    Returns (rows, asof_iso) where rows is [(date_iso, close), ...] ascending.
    Filters out weekend bars for all non-BTC symbols.
    """
    cnbc_sym = CNBC_CHART_MAP[symbol]
    q = urllib.parse.quote(cnbc_sym, safe="")
    url = f"https://ts-api.cnbc.com/harmony/app/charts/3M.json?symbol={q}"
    doc = json.loads(fetch(url, timeout=timeout))
    bar_data = doc.get("barData") or {}
    price_bars = bar_data.get("priceBars") or []
    is_btc = (symbol == "BTC-USD")
    dedup = {}
    for bar in price_bars:
        if not isinstance(bar, dict):
            continue
        tt = str(bar.get("tradeTime") or "").strip()
        if len(tt) < 8 or not tt[:8].isdigit():
            continue
        try:
            d_obj = date(int(tt[0:4]), int(tt[4:6]), int(tt[6:8]))
        except ValueError:
            continue
        if not is_btc and d_obj.weekday() >= 5:
            continue
        close = parse_cnbc_float(bar.get("close"))
        if close is None:
            continue
        dedup[d_obj.isoformat()] = (close, tt)
    if len(dedup) < 2:
        raise RuntimeError(f"CNBC chart {symbol} ({cnbc_sym}): too few rows")
    sorted_items = sorted(dedup.items())
    rows = [(d, val[0]) for d, val in sorted_items]
    last_tt = sorted_items[-1][1][1]
    asof = parse_cnbc_tradetime(last_tt, is_btc=is_btc)
    if not asof:
        asof = f"{rows[-1][0]}T00:00:00+00:00" if is_btc else f"{rows[-1][0]}T21:00:00+00:00"
    return rows, asof


def cnbc_quotes_batch(symbols=None, timeout=12):
    """Fetch all CNBC live quotes in one single batch request.

    Returns dict keyed by CNBC symbol (e.g. '.SPX', '.DXY', 'BTC=').
    """
    if symbols is None:
        cnbc_syms = [CNBC_CHART_MAP[s] for s, _, _ in SYMBOLS] + [
            "US2Y", "@CL.2", "@HG.1", "@VX.1",
        ]
    else:
        cnbc_syms = [CNBC_CHART_MAP[s] if s in CNBC_CHART_MAP else str(s) for s in symbols]
    sym_param = "|".join(dict.fromkeys(cnbc_syms))
    url = (
        "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
        f"?symbols={sym_param}&requestMethod=itv&noform=1&partnerId=2"
        "&fund=1&exthrs=1&output=json"
    )
    doc = json.loads(fetch(url, timeout=timeout))
    result = doc.get("FormattedQuoteResult") or {}
    quotes = result.get("FormattedQuote") or []
    if isinstance(quotes, dict):
        quotes = [quotes]
    out = {}
    for q in quotes:
        if isinstance(q, dict) and q.get("symbol"):
            out[q["symbol"]] = q
    return out


def overlay_cnbc_quote(symbol, rows, default_asof, quote):
    """Apply CNBC live quote onto Harmony daily bars according to market rules.

    Never calls datetime.now(); asOf always comes from quote last_time or bar tradeTime.
    """
    if not quote or not rows:
        return list(rows), default_asof
    is_btc = (symbol == "BTC-USD")
    last_price = parse_cnbc_float(quote.get("last"))
    last_time_raw = (quote.get("last_time") or "").strip()
    if last_price is None or not last_time_raw:
        return list(rows), default_asof
    parsed = parse_cnbc_last_time(last_time_raw, is_btc=is_btc)
    if parsed is None:
        return list(rows), default_asof
    asof_utc, quote_date, has_time = parsed
    if symbol == "^TNX":
        last_price = norm_tnx(last_price)

    out_rows = list(rows)
    last_bar_date = out_rows[-1][0]

    if is_btc:
        if quote_date > last_bar_date:
            out_rows.append((quote_date, last_price))
            return out_rows, asof_utc
        if quote_date == last_bar_date:
            out_rows[-1] = (last_bar_date, last_price)
            return out_rows, asof_utc
        return out_rows, default_asof

    # Non-BTC symbols: guard against holiday/weekend UNCH quotes where
    # CNBC sets change="UNCH" and previous_day_closing == last.
    q_date_obj = date.fromisoformat(quote_date)
    chg_raw = str(quote.get("change") or "").strip().upper()
    prev_day_close = parse_cnbc_float(quote.get("previous_day_closing"))
    if symbol == "^TNX" and prev_day_close is not None:
        prev_day_close = norm_tnx(prev_day_close)
    is_unch_same = (
        chg_raw == "UNCH"
        and prev_day_close is not None
        and abs(prev_day_close - last_price) < 1e-9
    )
    # Guard against CME futures / holiday rollover where CNBC stamps a newer
    # trade date (e.g. Christmas Day 2026-12-25) while previous_day_closing
    # still equals the bar BEFORE last_bar_date (proving the quote belongs to
    # last_bar_date's session, not a new trading session).
    same_session_as_last_bar = (
        len(out_rows) >= 2
        and prev_day_close is not None
        and abs(prev_day_close - out_rows[-2][1]) < 1e-6
        and abs(prev_day_close - out_rows[-1][1]) >= 1e-6
    )

    if (
        quote_date > last_bar_date
        and q_date_obj.weekday() < 5
        and not is_unch_same
        and not same_session_as_last_bar
    ):
        out_rows.append((quote_date, last_price))
        return out_rows, asof_utc
    if quote_date == last_bar_date and has_time:
        return out_rows, asof_utc
    return out_rows, default_asof


def yahoo_chart(symbol, range_="3mo", timeout=8, breaker=None):
    """Return list of (date_iso, close) and meta dict from Yahoo Finance.

    Fast-fail: tries query2 then query1 (timeout 8s), max 1 retry (2s sleep),
    and respects the thread-safe 403/429 circuit breaker.
    Uses America/New_York date bucketing for non-BTC symbols and UTC for BTC-USD.
    """
    cb = YAHOO_BREAKER if breaker is None else breaker
    if cb.is_open():
        raise RuntimeError(f"yahoo circuit breaker open; skipping {symbol}")

    q = urllib.parse.quote(symbol, safe="")
    bar_tz = timezone.utc if symbol == "BTC-USD" else NY_TZ
    last_err = None

    for attempt in range(2):
        if cb.is_open():
            break
        for host in ("query2", "query1"):
            if cb.is_open():
                break
            url = (
                f"https://{host}.finance.yahoo.com/v8/finance/chart/{q}"
                f"?range={range_}&interval=1d"
            )
            try:
                raw = fetch(url, timeout=timeout)
                doc = json.loads(raw)
                res = doc["chart"]["result"][0]
                ts = res["timestamp"]
                closes = res["indicators"]["quote"][0]["close"]
                dedup = {}
                for t, c in zip(ts, closes):
                    if c is None:
                        continue
                    d = datetime.fromtimestamp(t, tz=bar_tz).date().isoformat()
                    dedup[d] = float(c)
                rows = sorted(dedup.items())
                if len(rows) < 2:
                    raise RuntimeError(f"yahoo {symbol}: too few rows")
                meta = res.get("meta", {})
                return rows, meta
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code in (403, 429):
                    if cb.record_rate_limit(symbol):
                        break
            except Exception as e:  # noqa: BLE001
                last_err = e
        if attempt == 0 and not cb.is_open():
            time.sleep(2)
    raise RuntimeError(f"yahoo chart failed for {symbol}: {last_err}")


def fred_rows(series_id, limit=40, timeout=12):
    """Daily series from FRED's keyless fredgraph CSV endpoint.

    Returns (rows, asof_iso) with rows = [(date, value)] ascending.
    """
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    text = fetch(url, timeout=timeout, headers=FRED_UA).decode("utf-8", "replace")
    rows = []
    for line in text.splitlines():
        parts = line.split(",")
        if len(parts) != 2:
            continue
        d, v = parts[0].strip(), parts[1].strip()
        if len(d) != 10:
            continue
        try:
            date.fromisoformat(d)
            rows.append((d, float(v)))
        except ValueError:
            continue
    if len(rows) < 2:
        raise RuntimeError(f"FRED {series_id}: too few rows")
    rows = rows[-limit:]
    return rows, rows[-1][0] + "T21:00:00+00:00"


def coingecko_btc_rows(timeout=12):
    """BTC-USD daily closes from CoinGecko (keyless market_chart).

    Preserves 00:00 UTC daily closes intact: CoinGecko timestamps each prior
    UTC day's close at 00:00 UTC of day D and appends an intraday spot point
    on day D. Mapping near-midnight (00:00 UTC) points to date D-1 while
    keeping the latest intraday spot on date D prevents intraday points from
    overwriting the 00:00 UTC close (preventing the 27-48h prevClose bug).
    """
    url = (
        "https://api.coingecko.com/api/v3/coins/bitcoin/market_chart"
        "?vs_currency=usd&days=35&interval=daily"
    )
    doc = json.loads(fetch(url, timeout=timeout))
    raw_points = []
    for item in doc.get("prices", []):
        if not isinstance(item, (list, tuple)) or len(item) < 2 or item[1] is None:
            continue
        ts_ms, price = item[0], float(item[1])
        dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
        raw_points.append((dt, price))
    if len(raw_points) < 2:
        raise RuntimeError("CoinGecko BTC: too few rows")
    raw_points.sort(key=lambda x: x[0])

    latest_date = raw_points[-1][0].date()
    latest_date_count = sum(1 for dt, _ in raw_points if dt.date() == latest_date)

    dedup = {}
    for idx, (dt, price) in enumerate(raw_points):
        is_last_intraday_collision = (
            idx == len(raw_points) - 1
            and dt.date() == latest_date
            and latest_date_count >= 2
        )
        is_near_midnight = (dt.hour == 0 and dt.minute < 15)
        if is_near_midnight and not is_last_intraday_collision:
            d_iso = (dt.date() - timedelta(days=1)).isoformat()
        else:
            d_iso = dt.date().isoformat()
        dedup[d_iso] = price

    rows = sorted(dedup.items())
    if len(rows) < 2:
        raise RuntimeError("CoinGecko BTC: too few rows after grouping")
    asof = raw_points[-1][0].replace(microsecond=0).isoformat()
    return rows, asof


def cboe_vix_rows(timeout=12):
    """VIX daily closes from CBOE's official history CSV."""
    url = (
        "https://cdn.cboe.com/api/global/us_indices/daily_prices/"
        "VIX_History.csv"
    )
    text = fetch(url, timeout=timeout).decode("utf-8", "replace")
    rows = []
    for line in text.splitlines()[1:]:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            d = datetime.strptime(parts[0], "%m/%d/%Y").date().isoformat()
            rows.append((d, float(parts[4])))
        except Exception:  # noqa: BLE001
            continue
    if len(rows) < 2:
        raise RuntimeError("CBOE VIX: too few rows")
    rows = rows[-40:]
    return rows, rows[-1][0] + "T21:00:00+00:00"


def treasury_tnx_rows(treasury):
    """Build 10Y yield daily rows from already-fetched Treasury series."""
    if not treasury:
        raise RuntimeError("Treasury 10Y: no rows")
    t_rows = sorted((d, v[1]) for d, v in treasury.items())[-40:]
    if len(t_rows) < 2:
        raise RuntimeError("Treasury 10Y: too few rows")
    return t_rows, t_rows[-1][0] + "T21:00:00+00:00"


# Per-symbol Layer 3 institutional historical fallbacks.
# ^TNX also gets U.S. Treasury 10Y prepended dynamically in fetch_symbol().
FALLBACK_FETCHERS = {
    "^VIX": [
        ("CBOE (VIX 官方)", cboe_vix_rows),
        ("FRED (VIXCLS)", lambda: fred_rows("VIXCLS")),
    ],
    "^GSPC": [
        ("FRED (SP500)", lambda: fred_rows("SP500")),
    ],
    "^TNX": [
        ("FRED (DGS10)", lambda: fred_rows("DGS10")),
    ],
    "CL=F": [
        ("FRED (DCOILWTICO)", lambda: fred_rows("DCOILWTICO")),
    ],
    "BTC-USD": [
        ("CoinGecko", coingecko_btc_rows),
        ("FRED (CBBTCUSD)", lambda: fred_rows("CBBTCUSD")),
    ],
}


def last_trading_date_ny(now_utc=None):
    """Return the latest weekday (Mon-Fri) ISO date in America/New_York."""
    now = now_utc or datetime.now(timezone.utc)
    d = now.astimezone(NY_TZ).date()
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def tv_point(symbol, timeout=10):
    """Return (price, change_pct, asof_iso, asof_date) from TradingView scanner."""
    tv = TV_MAP[symbol]
    url = (
        "https://scanner.tradingview.com/symbol?symbol="
        + urllib.parse.quote(tv, safe="")
        + "&fields=close,change"
    )
    doc = json.loads(fetch(url, timeout=timeout))
    price = doc.get("close")
    if price is None:
        raise RuntimeError(f"TradingView {tv}: no close")
    chg = doc.get("change")
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    if symbol == "BTC-USD":
        asof_date = now_utc.date().isoformat()
        asof = now_utc.isoformat()
    else:
        asof_date = last_trading_date_ny(now_utc)
        now_ny_date = now_utc.astimezone(NY_TZ).date().isoformat()
        asof = now_utc.isoformat() if now_ny_date == asof_date else f"{asof_date}T21:00:00+00:00"
    return (float(price), float(chg) if chg is not None else 0.0, asof, asof_date)


def tv_entry(symbol, name, unit, prev_macro):
    """Build a macro entry from a TradingView point with date-aware spark merge."""
    pt: tuple = tv_point(symbol)
    if len(pt) == 4:
        price, chg_pct, asof, asof_date = pt
    else:
        # Backward-compatible unpack if a test mocks tv_point returning 3-tuple.
        price, chg_pct, asof = pt[0], pt[1], pt[2]
        if symbol == "BTC-USD":
            asof_date = (asof or "")[:10] or datetime.now(timezone.utc).date().isoformat()
        else:
            asof_date = last_trading_date_ny()

    if symbol == "^TNX":
        price = norm_tnx(price)
    prev_close = price / (1.0 + chg_pct / 100.0) if chg_pct != -100 else price

    old = prev_macro.get(symbol) or {}
    spark = list(old.get("spark") or [])
    spark_dates = list(old.get("sparkDates") or [])

    if spark and len(spark) == len(spark_dates):
        last_d = spark_dates[-1]
        if asof_date == last_d:
            spark[-1] = price
        elif asof_date > last_d:
            spark.append(price)
            spark_dates.append(asof_date)
        spark = spark[-31:]
        spark_dates = spark_dates[-31:]
    elif spark:
        old_asof_date = old.get("asOfDate") or (old.get("asOf") or "")[:10]
        if old_asof_date == asof_date:
            spark[-1] = price
        elif old_asof_date and asof_date > old_asof_date:
            spark.append(price)
        else:
            spark[-1] = price
        spark = spark[-31:]
        spark_dates = []
    else:
        spark = [price]
        spark_dates = [asof_date]

    return {
        "symbol": symbol,
        "name": name,
        "unit": unit,
        "price": price,
        "prevClose": prev_close,
        "changeAbs": price - prev_close,
        "changePct": chg_pct,
        "asOf": asof,
        "asOfDate": asof_date,
        "asOfIsApprox": True,
        "spark": spark,
        "sparkDates": spark_dates,
        "source": "TradingView",
        "stale": False,
    }


def _series_max_gap_days(series):
    if not series or len(series) < 2:
        return 0
    try:
        dates = [date.fromisoformat(r["date"]) for r in series if r.get("date")]
    except ValueError:
        return 999
    if len(dates) < 2:
        return 0
    return max((dates[i] - dates[i - 1]).days for i in range(1, len(dates)))


def _snapshot_rank(snap):
    """Rank snapshot candidates: valid continuity first, then liquidity.asOfDate, then fetchedAt."""
    if not isinstance(snap, dict):
        return (-1, "", "")
    liq = snap.get("liquidity") or {}
    series = liq.get("series") or []
    cont = liq.get("continuity")
    if isinstance(cont, dict) and "ok" in cont:
        cont_ok = bool(cont["ok"]) and not bool(snap.get("liquidityStale"))
    else:
        cont_ok = (
            len(series) >= 21
            and _series_max_gap_days(series) <= 5
            and not bool(snap.get("liquidityStale"))
        )
    liq_date = str(liq.get("asOfDate") or "")
    fetched_at = str(snap.get("fetchedAt") or "")
    return (1 if cont_ok else 0, liq_date, fetched_at)


def load_previous():
    """Load local snapshot and optionally compare against deployed Pages snapshot.

    Picks whichever snapshot has valid continuity + newer liquidity.asOfDate
    (or newer fetchedAt if tied). Set MACRO_DISABLE_REMOTE_PREV=1 to skip remote.
    """
    candidates = []
    path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "data",
        "latest_macro_data.json",
    )
    try:
        with open(path, encoding="utf-8") as f:
            local_doc = json.load(f)
            if isinstance(local_doc, dict):
                candidates.append(local_doc)
    except Exception:  # noqa: BLE001
        pass

    if os.environ.get("MACRO_DISABLE_REMOTE_PREV") != "1":
        remote_url = os.environ.get("PAGES_DATA_URL", PAGES_DATA_URL)
        if remote_url:
            try:
                remote_doc = json.loads(fetch(remote_url, timeout=5))
                if isinstance(remote_doc, dict):
                    candidates.append(remote_doc)
            except Exception as e:  # noqa: BLE001
                print(f"warn: remote previous snapshot fetch failed: {e}", file=sys.stderr)

    if not candidates:
        return None
    return max(candidates, key=_snapshot_rank)


def parse_treasury_csv(text):
    """Parse a U.S. Treasury par yield curve CSV into {date_iso: (y2, y10)}."""
    out = {}
    reader = csv.reader(io.StringIO(text))
    header = None
    idx_date = idx_2 = idx_10 = None
    for row in reader:
        if not row:
            continue
        if header is None:
            low = [c.strip().lower() for c in row]
            if "date" in low and "2 yr" in low and "10 yr" in low:
                header = row
                idx_date = low.index("date")
                idx_2 = low.index("2 yr")
                idx_10 = low.index("10 yr")
            continue
        if idx_date is None or idx_2 is None or idx_10 is None:
            continue
        try:
            d_raw = row[idx_date].strip()
            dt = datetime.strptime(d_raw, "%m/%d/%Y").date().isoformat()
            y2 = float(row[idx_2])
            y10 = float(row[idx_10])
        except Exception:  # noqa: BLE001
            continue
        out[dt] = (y2, y10)
    return out


def fetch_treasury_official(timeout=15):
    """Fetch current-month, current-year, and prior-year Treasury CSVs concurrently."""
    base = (
        "https://home.treasury.gov/resource-center/data-chart-center/"
        "interest-rates"
    )
    now = datetime.now(timezone.utc)
    # Ordered oldest -> newest so current-month overwrites any overlap.
    urls = [
        f"{base}/daily-treasury-rate-archives/par-yield-curve-rates-{now.year - 1}.csv",
        f"{base}/daily-treasury-rate-archives/par-yield-curve-rates-{now.year}.csv",
        f"{base}/current-month/par-yield-curve/csv/current-month.csv",
    ]

    def _get(url):
        try:
            return fetch(url, timeout=timeout).decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            print(f"warn: treasury fetch failed {url}: {e}", file=sys.stderr)
            return None

    out = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        texts = list(pool.map(_get, urls))
    for text in texts:
        if text:
            out.update(parse_treasury_csv(text))
    return out


def fred_treasury_series(timeout=12):
    """Fallback 2Y & 10Y Treasury yields from FRED DGS2 + DGS10 CSV."""
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS2,DGS10"
    text = fetch(url, timeout=timeout, headers=FRED_UA).decode("utf-8", "replace")
    out = {}
    for line in text.splitlines()[1:]:
        parts = line.split(",")
        if len(parts) < 3:
            continue
        d = parts[0].strip()
        if len(d) != 10:
            continue
        try:
            date.fromisoformat(d)
            y2 = float(parts[1].strip())
            y10 = float(parts[2].strip())
        except ValueError:
            continue
        out[d] = (y2, y10)
    return out


def treasury_series():
    """Return {date_iso: (y2, y10)} from official Treasury CSVs, or FRED fallback."""
    global _LAST_TREASURY_SOURCE
    out = fetch_treasury_official()
    if out:
        _LAST_TREASURY_SOURCE = TREASURY_OFFICIAL_SOURCE
        return out
    print("warn: all Treasury CSVs failed; falling back to FRED DGS2/DGS10", file=sys.stderr)
    try:
        fred_out = fred_treasury_series()
        if fred_out:
            _LAST_TREASURY_SOURCE = FRED_YIELDS_SOURCE
            return fred_out
    except Exception as e:  # noqa: BLE001
        print(f"warn: FRED DGS2/DGS10 fallback failed: {e}", file=sys.stderr)
    return {}


def pair_liquidity_rows(treasury, dxy_rows, max_ffill_days=3):
    """Pair each Treasury business date with DXY close (max 3 calendar-day ffill)."""
    dxy_by_date = {d: c for d, c in dxy_rows if d}
    dxy_dates = sorted(dxy_by_date.keys())
    if not dxy_dates or not treasury:
        return []
    dxy_date_objs = [date.fromisoformat(d) for d in dxy_dates]
    liq_rows = []
    di = 0
    for d in sorted(treasury.keys()):
        while di < len(dxy_dates) and dxy_dates[di] <= d:
            di += 1
        if di == 0:
            continue
        gap_days = (date.fromisoformat(d) - dxy_date_objs[di - 1]).days
        if gap_days > max_ffill_days:
            continue
        y2, y10 = treasury[d]
        liq_rows.append({
            "date": d,
            "dxy": dxy_by_date[dxy_dates[di - 1]],
            "y2": y2,
            "y10": y10,
            "spreadBp": round((y10 - y2) * 100),
        })
    return liq_rows[-32:]


def compute_continuity(liq_rows, treasury_dates=None):
    """Compute calendar-gap & missing-Treasury-date continuity metrics."""
    if not liq_rows:
        return {"maxGapDays": 0, "missingTreasuryDates": [], "ok": False}
    max_gap = _series_max_gap_days(liq_rows)
    series_date_set = {r["date"] for r in liq_rows}
    first_d = liq_rows[0]["date"]
    if treasury_dates is not None:
        missing_t = sorted(
            d for d in treasury_dates
            if first_d < d and d not in series_date_set
        )
    else:
        missing_t = []
    ok = (max_gap <= 5 and len(missing_t) == 0)
    return {
        "maxGapDays": max_gap,
        "missingTreasuryDates": missing_t,
        "ok": ok,
    }


def quadrant(dxy_dir, spread_dir):
    if dxy_dir == "up" and spread_dir == "down":
        return 1
    if dxy_dir == "up" and spread_dir == "up":
        return 2
    if dxy_dir == "down" and spread_dir == "up":
        return 3
    if dxy_dir == "down" and spread_dir == "down":
        return 4
    return None


def make_liquidity(
    liq_rows,
    tnx,
    treasury_dates=None,
    dxy_source=None,
    yields_source=None,
):
    """Build liquidity quadrant block with continuity guard, or None if < 21 rows."""
    if len(liq_rows) < 21:
        return None
    cur = liq_rows[-1]

    def changes(n):
        base = liq_rows[-1 - n]
        return {
            "baseDate": base["date"],
            "dxy": round(cur["dxy"] - base["dxy"], 2),
            "y2Bp": round((cur["y2"] - base["y2"]) * 100),
            "y10Bp": round((cur["y10"] - base["y10"]) * 100),
            "spreadBp": cur["spreadBp"] - base["spreadBp"],
        }

    ch = {
        "d1": changes(1),
        "d5": changes(5),
        "d10": changes(10),
        "d20": changes(20),
    }

    def direction(v):
        return "up" if v > 0 else ("down" if v < 0 else "flat")

    dxy_dir5 = direction(ch["d5"]["dxy"])
    spread_dir5 = direction(ch["d5"]["spreadBp"])
    q5 = quadrant(dxy_dir5, spread_dir5)
    q10 = quadrant(direction(ch["d10"]["dxy"]), direction(ch["d10"]["spreadBp"]))

    continuity = compute_continuity(liq_rows, treasury_dates=treasury_dates)

    tnx_source = tnx.get("source") or ""
    independent = not (
        "财政部" in tnx_source
        or "Treasury" in tnx_source
        or "DGS10" in tnx_source
    )
    dxy_src_label = (
        f"DX-Y.NYB close ({dxy_source})"
        if dxy_source
        else "DX-Y.NYB close (CNBC / Yahoo Finance / TradingView)"
    )

    return {
        "asOfDate": cur["date"],
        "current": {
            "dxy": cur["dxy"],
            "y2": cur["y2"],
            "y10": cur["y10"],
            "spreadBp": cur["spreadBp"],
        },
        "changes": ch,
        "dxyDir5": dxy_dir5,
        "spreadDir5": spread_dir5,
        "quadrant5": q5,
        "quadrant10": q10,
        "divergent": (q5 != q10),
        "continuity": continuity,
        "series": liq_rows,
        "crossCheck": {
            "treasury10Y": cur["y10"],
            "treasuryDate": cur["date"],
            "market10Y": tnx["price"],
            "market10YSource": tnx_source,
            "yahooTnx": tnx["price"],
            "yahooAsOf": tnx.get("asOf"),
            "diffBp": round((tnx["price"] - cur["y10"]) * 100, 1),
            "independent": independent,
        },
        "sources": {
            "dxy": dxy_src_label,
            "yields": yields_source or TREASURY_OFFICIAL_SOURCE,
        },
    }


def make_macro_entry(symbol, name, unit, rows, asof, source, asof_is_approx=False):
    """Build a normalized schemaVersion-2 macro indicator dict from daily rows."""
    if symbol == "^TNX":
        rows = [(d, norm_tnx(c)) for d, c in rows]
    closes = [c for _, c in rows]
    dates = [d for d, _ in rows]
    price = closes[-1]
    prev_close = closes[-2] if len(closes) > 1 else price
    return {
        "symbol": symbol,
        "name": name,
        "unit": unit,
        "price": price,
        "prevClose": prev_close,
        "changeAbs": price - prev_close,
        "changePct": ((price - prev_close) / prev_close * 100.0) if prev_close else 0.0,
        "asOf": asof,
        "asOfDate": dates[-1],
        "asOfIsApprox": asof_is_approx,
        "spark": closes[-31:],
        "sparkDates": dates[-31:],
        "source": source,
        "stale": False,
    }, rows


def fetch_symbol(symbol, name, unit, cnbc_quotes, treasury, prev_macro, breaker=None):
    """Fetch one macro symbol through Layers 1 -> 5.

    Returns (entry_dict, series_rows).
    """
    # Layer 1: CNBC Harmony 3M daily bars + Live Quote overlay
    if symbol in CNBC_CHART_MAP:
        try:
            rows, bar_asof = cnbc_chart(symbol)
            quote = (cnbc_quotes or {}).get(CNBC_CHART_MAP[symbol])
            rows, asof = overlay_cnbc_quote(symbol, rows, bar_asof, quote)
            return make_macro_entry(symbol, name, unit, rows, asof, "CNBC", False)
        except Exception as e:  # noqa: BLE001
            print(f"warn: {symbol} CNBC failed ({e}); trying Yahoo", file=sys.stderr)

    # Layer 2: Yahoo Finance (fast-fail + circuit breaker)
    try:
        rows, meta = yahoo_chart(symbol, breaker=breaker)
        asof_ts = meta.get("regularMarketTime")
        if asof_ts:
            asof = datetime.fromtimestamp(asof_ts, tz=timezone.utc).isoformat()
        else:
            suffix = "T00:00:00+00:00" if symbol == "BTC-USD" else "T21:00:00+00:00"
            asof = rows[-1][0] + suffix
        return make_macro_entry(symbol, name, unit, rows, asof, "Yahoo Finance", False)
    except Exception as e:  # noqa: BLE001
        print(f"warn: {symbol} Yahoo failed ({e}); trying institutional fallbacks", file=sys.stderr)

    # Layer 3: Official institutional historical series
    layer3 = list(FALLBACK_FETCHERS.get(symbol, []))
    if symbol == "^TNX" and treasury:
        layer3 = [("美国财政部 (10Y Par Yield)", lambda: treasury_tnx_rows(treasury))] + layer3

    for label, fn in layer3:
        try:
            rows, asof = fn()
            print(f"info: {symbol} served by {label}", file=sys.stderr)
            return make_macro_entry(symbol, name, unit, rows, asof, label, False)
        except Exception as e2:  # noqa: BLE001
            print(f"warn: {symbol} fallback {label} failed ({e2})", file=sys.stderr)

    # Layer 4: TradingView scanner point fallback
    if symbol in TV_MAP:
        try:
            entry = tv_entry(symbol, name, unit, prev_macro)
            print(f"info: {symbol} served by TradingView", file=sys.stderr)
            s_dates = entry.get("sparkDates") or []
            s_vals = entry.get("spark") or []
            if len(s_dates) == len(s_vals) and s_dates:
                series_rows = list(zip(s_dates, s_vals))
            else:
                series_rows = [(None, c) for c in s_vals]
            return entry, series_rows
        except Exception as e3:  # noqa: BLE001
            print(f"warn: {symbol} TradingView failed ({e3})", file=sys.stderr)

    # Layer 5: Previous snapshot (stale: True)
    if symbol in prev_macro:
        print(
            f"warn: {symbol} all sources failed; reusing previous snapshot",
            file=sys.stderr,
        )
        old = dict(prev_macro[symbol])
        old["stale"] = True
        old.setdefault("sparkDates", [])
        if not old.get("asOfDate"):
            if old["sparkDates"]:
                old["asOfDate"] = old["sparkDates"][-1]
            elif old.get("asOf"):
                old["asOfDate"] = str(old["asOf"])[:10]
            else:
                old["asOfDate"] = None
        old.setdefault("asOfIsApprox", False)
        s_dates = old.get("sparkDates") or []
        s_vals = old.get("spark") or []
        if len(s_dates) == len(s_vals) and s_dates:
            series_rows = list(zip(s_dates, s_vals))
        else:
            series_rows = [(None, c) for c in s_vals]
        return old, series_rows

    raise RuntimeError(f"{symbol}: all sources failed")


def _iso_sort_key(iso_str):
    try:
        dt = _parse_iso_datetime(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:  # noqa: BLE001
        return datetime.min.replace(tzinfo=timezone.utc)


def compute_signals(by_sym):
    """Self-computed cross-check signals from SPX, HYG, and VIX."""
    spx_chg = by_sym["^GSPC"]["changePct"]
    hyg_chg = by_sym["HYG"]["changePct"]
    vix_val = by_sym["^VIX"]["price"]
    signals = [
        {
            "key": "equity",
            "label": "股票 · 标普500",
            "tone": "up" if spx_chg > 0.1 else ("down" if spx_chg < -0.1 else "flat"),
            "value": f"{spx_chg:+.2f}%",
            "verdict": "偏强" if spx_chg > 0.1 else ("偏弱" if spx_chg < -0.1 else "横盘"),
        },
        {
            "key": "credit",
            "label": "信用 · 高收益债",
            "tone": "up" if hyg_chg > 0.05 else ("down" if hyg_chg < -0.05 else "flat"),
            "value": f"{hyg_chg:+.2f}%",
            "verdict": (
                "信用偏松" if hyg_chg > 0.05
                else ("信用偏紧" if hyg_chg < -0.05 else "横盘")
            ),
        },
        {
            "key": "vol",
            "label": "波动率 · VIX",
            "tone": "flat",
            "value": f"{vix_val:.2f}",
            "verdict": "平静" if vix_val < 15 else ("温和" if vix_val < 25 else "紧张"),
        },
    ]
    tones = {s["tone"] for s in signals[:2]}
    if tones == {"up"}:
        summary = "股票与信用信号同向偏强。"
    elif tones == {"down"}:
        summary = "股票与信用信号同向偏弱。"
    else:
        summary = "三路信号互相背离或横盘，暂无一致方向。"
    return signals, summary


def compute_latest_hash(doc):
    """Compute canonical SHA-256 hash of latest_macro_data excluding volatile timestamps/private keys."""
    clone = {
        k: v for k, v in doc.items()
        if k not in ("fetchedAt", "contentHash") and not str(k).startswith("_")
    }
    raw = json.dumps(clone, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Shadow layer (影子验证, added 2026-12-27): Market-Data-style ratios /
# spreads / decomposition, computed deterministically and written to
# data/shadow_macro.json. It never feeds the 8-indicator quadrant verdict.
# Rules encoded here (not in prompts):
#   VX spread  = front monthly VX settle - second monthly VX settle;
#                <0 blue (contango), >0 red (backwardation).
#   PCC alert  = Cboe TOTAL put/call vs its EMA21 deviation < -20%.
#     (Note: workbench_history PCC is the Eq+Idx formula for the 2x2
#      panel; the shadow PCC deliberately keeps the local total-ratio
#      definition the holdings dashboard linkage was built against.)
#   Steepening = 5-trading-day slopes of Treasury 2Y and 10Y separately.
# Every entry carries source + asOfDate; any fallback is flagged stale
# and listed in "degraded" -- never a silent substitution. Each item is
# isolated: one failure degrades that item only.
# ---------------------------------------------------------------------------

def load_previous_shadow():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "data", "shadow_macro.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def _shadow_ratio_series(num_rows, den_rows):
    """Date-aligned ratio series from two [(date, close)] lists."""
    den = {d: c for d, c in den_rows if d}
    return [(d, c / den[d]) for d, c in num_rows if d and d in den and den[d]]


def _shadow_ratio_entry(rows, source, stale=False):
    if len(rows) < 6:
        return None
    cur_d, cur = rows[-1]
    chg5 = (cur / rows[-6][1] - 1) * 100
    chg20 = (cur / rows[-21][1] - 1) * 100 if len(rows) > 20 else None
    return {"value": cur, "asOfDate": cur_d, "chg5Pct": round(chg5, 2),
            "chg20Pct": round(chg20, 2) if chg20 is not None else None,
            "spark": [round(c, 6) for _, c in rows[-31:]],
            "source": source, "stale": stale}


def _shadow_hg_rows(prev_shadow):
    """Copper front-month closes: CNBC @HG.1, else Yahoo HG=F, else TV
    point, else stale. Returns (rows_or_None, source_label, stale)."""
    try:
        bars = wh.cnbc_harmony_bars("@HG.1", range_="3M")
        rows = sorted(bars.items())
        if len(rows) > 5:
            return rows, "CNBC (@HG.1)", False
        raise RuntimeError(f"CNBC @HG.1: too few rows ({len(rows)})")
    except Exception as e:  # noqa: BLE001
        print(f"warn: shadow HG CNBC failed ({e}); trying Yahoo HG=F",
              file=sys.stderr)
    try:
        rows, _meta = yahoo_chart("HG=F")
        return rows, "Yahoo Finance (HG=F)", False
    except Exception as e:  # noqa: BLE001
        print(f"warn: shadow HG Yahoo failed ({e}); trying TradingView",
              file=sys.stderr)
    try:
        url = ("https://scanner.tradingview.com/symbol?symbol="
               + urllib.parse.quote("COMEX:HG1!", safe="")
               + "&fields=close,change")
        doc = json.loads(fetch(url, timeout=10))
        price = float(doc["close"])
        today = last_trading_date_ny()
        return [(today, price)], "TradingView (COMEX:HG1! 单点)", False
    except Exception as e:  # noqa: BLE001
        print(f"warn: shadow HG TradingView failed ({e})", file=sys.stderr)
    old = (prev_shadow or {}).get("copperGold")
    if old and old.get("spark"):
        print("warn: shadow HG all sources failed; copper/gold stale",
              file=sys.stderr)
        return None, "上一版影子快照", True
    return None, None, True


def _shadow_vx_spread():
    """Front/second monthly VX settlement spread from Cboe official CSV.

    Endpoint: www-api.cboe.com/us/futures/market_statistics/settlement/
    csv?dt=YYYY-MM-DD (linked from Cboe's settlement page). Monthly
    contracts match VX/<month-code><year-digit>; weekly contracts
    (VX51/Z6 etc.) are ignored -- TV's VX1!/VX2! are the monthly pair
    (verified 2026-12-27: 18.5566-19.5977=-1.041 vs TV -1.040).
    TradingView scanner has VX1! but VX2! returns 404, so it cannot
    serve as spread fallback; failure degrades to stale, flagged.
    """
    monthly = re.compile(r"^VX/[FGHJKMNQUVXZ]\d$")
    today = datetime.now(timezone.utc).date()
    for back in range(8):
        d = today - timedelta(days=back)
        url = ("https://www-api.cboe.com/us/futures/market_statistics/"
               f"settlement/csv?dt={d.isoformat()}")
        try:
            text = fetch(url, timeout=12).decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            print(f"warn: Cboe VX settlement {d} failed ({e})",
                  file=sys.stderr)
            continue
        contracts = []
        for row in csv.reader(io.StringIO(text)):
            if len(row) >= 4 and row[0] == "VX" and monthly.match(row[1]):
                try:
                    contracts.append((row[2], row[1], float(row[3])))
                except ValueError:
                    continue
        contracts.sort()
        if len(contracts) >= 2:
            (exp1, sym1, p1), (exp2, sym2, p2) = contracts[0], contracts[1]
            spread = round(p1 - p2, 4)
            return {"value": spread, "front": p1, "second": p2,
                    "frontSymbol": sym1, "secondSymbol": sym2,
                    "frontExpiry": exp1, "secondExpiry": exp2,
                    "asOfDate": d.isoformat(),
                    "light": "blue" if spread < 0 else "red",
                    "verdict": ("蓝灯 · Contango：从容顺势去杠杆 / 低价买保护窗口"
                                if spread < 0 else
                                "红灯 · Backwardation：踩踏急刹模式"),
                    "source": "Cboe 官方 VX 期货日结算价 CSV",
                    "stale": False}
    raise RuntimeError("Cboe VX settlement: no monthly pair in last 8 days")


def _shadow_pcc_history(prev_shadow):
    """Cboe total put/call ratio history, merged with the stored series.

    Official per-day JSON: cdn.cboe.com/data/us/options/
    market_statistics/daily/{date}_daily_options ("TOTAL PUT/CALL
    RATIO"). The old bulk CSV froze in 2019, so history is accumulated
    in shadow_macro.json; each run fetches only missing weekdays in
    the last 95 days (first run backfills ~65 trading days for EMA21).
    """
    hist = dict((prev_shadow or {}).get("pccHistory", {}))
    today = datetime.now(timezone.utc).date()
    fetched = failed = 0
    for back in range(95, -1, -1):
        d = today - timedelta(days=back)
        if d.weekday() >= 5 or d.isoformat() in hist:
            continue
        url = ("https://cdn.cboe.com/data/us/options/market_statistics/"
               f"daily/{d.isoformat()}_daily_options")
        try:
            doc = json.loads(fetch(url, timeout=10))
            val = next(r["value"] for r in doc["ratios"]
                       if r["name"] == "TOTAL PUT/CALL RATIO")
            hist[d.isoformat()] = float(val)
            fetched += 1
        except Exception:  # noqa: BLE001 - holidays return 403
            failed += 1
    if fetched or failed:
        print(f"info: shadow PCC backfill fetched={fetched} skipped={failed}",
              file=sys.stderr)
    cutoff = (today - timedelta(days=180)).isoformat()
    return {d: v for d, v in sorted(hist.items()) if d >= cutoff}


def _shadow_pcc_entry(hist):
    rows = sorted(hist.items())
    if len(rows) < 22:
        return None
    vals = [v for _, v in rows]
    ema = sum(vals[:21]) / 21
    k = 2 / 22
    for v in vals[21:]:
        ema = v * k + ema * (1 - k)
    cur_d, cur = rows[-1]
    dev = (cur / ema - 1) * 100
    return {"value": cur, "ema21": round(ema, 4),
            "deviationPct": round(dev, 1), "asOfDate": cur_d,
            "alert": dev < -20,
            "verdict": ("场内保护枯竭 · 严禁追高加杠杆（环境信号，"
                        "不覆盖去杠杆阶梯判档）" if dev < -20 else
                        "保护需求未枯竭"),
            "spark": vals[-31:],
            "source": "Cboe 官方每日 Total Put/Call Ratio",
            "stale": False}


def _shadow_steepening_entry(treasury, liquidity, yields_source=None):
    """Bear/bull steepening split from Treasury 2Y/10Y 5-day slopes."""
    dates = sorted((treasury or {}).keys())
    if len(dates) < 6:
        return None
    cur_d, base_d = dates[-1], dates[-6]
    y2, y10 = treasury[cur_d]
    b2, b10 = treasury[base_d]
    y2_bp = round((y2 - b2) * 100)
    y10_bp = round((y10 - b10) * 100)
    spread_bp = y10_bp - y2_bp
    if spread_bp > 0 and y2_bp < 0 and y2_bp < y10_bp:
        kind = "牛陡 · 真降息定价（2Y 跌更快）"
    elif spread_bp > 0 and y10_bp > 0 and y10_bp > y2_bp:
        kind = "熊陡 · 长端抛售（10Y 涨更快）" + ("，10Y 已破 5%" if y10 >= 5 else "")
    elif spread_bp < 0 and y2_bp > 0 and y2_bp > y10_bp:
        kind = "熊平 · 加息定价（2Y 涨更快）"
    elif spread_bp < 0 and y10_bp < 0 and y10_bp < y2_bp:
        kind = "牛平 · 避险买长债（10Y 跌更快）"
    else:
        kind = "利差基本横盘，两端同向"
    return {"asOfDate": cur_d, "baseDate": base_d, "y2": y2, "y10": y10,
            "y2Bp5": y2_bp, "y10Bp5": y10_bp, "spreadBp5": spread_bp,
            "kind": kind,
            "oldSpreadDir5": (liquidity or {}).get("spreadDir5"),
            "oldQuadrant5": (liquidity or {}).get("quadrant5"),
            "source": yields_source or TREASURY_OFFICIAL_SOURCE,
            "stale": False}


def build_shadow(series_by_symbol, treasury, liquidity, by_sym=None,
                 yields_source=None):
    """Build the shadow document; never raises for a single bad item."""
    prev_shadow = load_previous_shadow()
    degraded = []

    def stale_of(key):
        degraded.append(key)
        old = (prev_shadow or {}).get(key)
        return dict(old, stale=True) if old else None

    by_sym = by_sym or {}
    gc_source = (by_sym.get("GC=F") or {}).get("source") or "GC=F"
    cl_source = (by_sym.get("CL=F") or {}).get("source") or "CL=F"
    gc_rows = series_by_symbol.get("GC=F", [])
    cl_rows = series_by_symbol.get("CL=F", [])

    # 1) copper/gold (HG fetched here; GC series already fetched once)
    try:
        hg, hg_source, hg_stale = _shadow_hg_rows(prev_shadow)
        if hg and not hg_stale and len(hg) > 5:
            copper_gold = _shadow_ratio_entry(
                _shadow_ratio_series(hg, gc_rows),
                f"{hg_source} ÷ GC=F（{gc_source}，自算）") \
                or stale_of("copperGold")
        elif hg and not hg_stale:
            # TradingView single point: value only, no aligned history
            gc_last = gc_rows[-1][1] if gc_rows else None
            copper_gold = ({"value": hg[-1][1] / gc_last,
                            "asOfDate": hg[-1][0], "chg5Pct": None,
                            "chg20Pct": None, "spark": [],
                            "source": f"{hg_source} ÷ GC=F 最新价"
                                      f"（{gc_source}，自算）",
                            "stale": False} if gc_last
                           else stale_of("copperGold"))
        else:
            copper_gold = stale_of("copperGold")
    except Exception as e:  # noqa: BLE001
        print(f"warn: shadow copper/gold failed ({e})", file=sys.stderr)
        copper_gold = stale_of("copperGold")

    # 2) oil/gold (CL/GC series already fetched once for the main doc)
    try:
        oil_gold = _shadow_ratio_entry(
            _shadow_ratio_series(cl_rows, gc_rows),
            f"CL=F（{cl_source}）÷ GC=F（{gc_source}，自算）") \
            or stale_of("oilGold")
    except Exception as e:  # noqa: BLE001
        print(f"warn: shadow oil/gold failed ({e})", file=sys.stderr)
        oil_gold = stale_of("oilGold")

    # 3) VX futures spread red/blue light
    try:
        vx = _shadow_vx_spread()
    except Exception as e:  # noqa: BLE001
        print(f"warn: shadow VX spread failed ({e}); stale", file=sys.stderr)
        vx = stale_of("vxSpread")

    # 4) PCC (total) vs EMA21 deviation
    try:
        hist = _shadow_pcc_history(prev_shadow)
    except Exception as e:  # noqa: BLE001
        print(f"warn: shadow PCC history failed ({e})", file=sys.stderr)
        hist = dict((prev_shadow or {}).get("pccHistory", {}))
    pcc = _shadow_pcc_entry(hist)
    if pcc is None:
        print("warn: shadow PCC history too short; stale", file=sys.stderr)
        pcc = stale_of("pcc")

    # 5) bear/bull steepening decomposition
    try:
        steep = _shadow_steepening_entry(treasury, liquidity,
                                         yields_source=yields_source) \
            or stale_of("steepening")
    except Exception as e:  # noqa: BLE001
        print(f"warn: shadow steepening failed ({e})", file=sys.stderr)
        steep = stale_of("steepening")

    return {
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "shadow": True,
        "note": "影子验证层：不参与 8 指标四象限主判定；原油月差 CL1−CL2 "
                "本轮未做（换月维护成本高）。",
        "degraded": degraded,
        "copperGold": copper_gold,
        "oilGold": oil_gold,
        "vxSpread": vx,
        "pcc": pcc,
        "pccHistory": hist,
        "steepening": steep,
    }


def _degraded_shadow():
    """Last-resort shadow doc when build_shadow itself fails outright."""
    prev_shadow = load_previous_shadow() or {}
    shadow = dict(prev_shadow,
                  fetchedAt=datetime.now(timezone.utc).isoformat(),
                  shadow=True, degraded=["shadowBuildFailed"])
    shadow.setdefault("note", "影子验证层：不参与 8 指标四象限主判定。")
    shadow.setdefault("pccHistory", {})
    for key in ("copperGold", "oilGold", "vxSpread", "pcc", "steepening"):
        if isinstance(shadow.get(key), dict):
            shadow[key] = dict(shadow[key], stale=True)
        else:
            shadow[key] = None
    return shadow


def build(include_workbench=False, backfill=False):
    YAHOO_BREAKER.reset()
    prev = load_previous()
    prev_macro = {m["symbol"]: m for m in (prev or {}).get("macro", [])}

    # Fetch Treasury yields and CNBC Live Quote batch upfront (in parallel).
    cnbc_quotes = {}
    treasury = {}

    def _safe_cnbc_quotes():
        try:
            return cnbc_quotes_batch()
        except Exception as e:  # noqa: BLE001
            print(f"warn: CNBC batch quote failed ({e}); using Harmony bars only", file=sys.stderr)
            return {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pre_pool:
        fut_treasury = pre_pool.submit(treasury_series)
        fut_quotes = pre_pool.submit(_safe_cnbc_quotes)
        treasury = fut_treasury.result()
        cnbc_quotes = fut_quotes.result()

    yields_source = _LAST_TREASURY_SOURCE

    # Fetch all 8 symbols concurrently while preserving deterministic SYMBOLS order.
    results_by_symbol = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        future_map = {
            pool.submit(
                fetch_symbol,
                symbol,
                name,
                unit,
                cnbc_quotes,
                treasury,
                prev_macro,
                YAHOO_BREAKER,
            ): symbol
            for symbol, name, unit in SYMBOLS
        }
        for fut in concurrent.futures.as_completed(future_map):
            sym = future_map[fut]
            results_by_symbol[sym] = fut.result()

    macro = []
    series_by_symbol = {}
    for symbol, _, _ in SYMBOLS:
        entry, s_rows = results_by_symbol[symbol]
        macro.append(entry)
        series_by_symbol[symbol] = s_rows

    by_sym = {m["symbol"]: m for m in macro}
    signals, signal_summary = compute_signals(by_sym)

    # --- liquidity quadrant ---
    treasury_dates = set(treasury.keys()) if treasury else None
    dxy_source = by_sym["DX-Y.NYB"].get("source")
    liq_rows = pair_liquidity_rows(
        treasury,
        series_by_symbol.get("DX-Y.NYB", []),
        max_ffill_days=3,
    )
    liquidity = make_liquidity(
        liq_rows,
        by_sym["^TNX"],
        treasury_dates=treasury_dates,
        dxy_source=dxy_source,
        yields_source=yields_source,
    )
    liquidity_stale = False
    liquidity_warnings = []

    if liquidity is None and prev and (prev.get("liquidity") or {}).get("series"):
        # Self-sustaining fallback: extend stored paired series with newest Treasury date.
        rows = [dict(r) for r in prev["liquidity"]["series"]]
        if treasury:
            last_t = max(treasury.keys())
            y2, y10 = treasury[last_t]
            new_row = {
                "date": last_t,
                "dxy": by_sym["DX-Y.NYB"]["price"],
                "y2": y2,
                "y10": y10,
                "spreadBp": round((y10 - y2) * 100),
            }
            if rows and rows[-1]["date"] == last_t:
                rows[-1] = new_row
            elif rows and rows[-1]["date"] < last_t:
                rows.append(new_row)
            rows = rows[-32:]
            liquidity = make_liquidity(
                rows,
                by_sym["^TNX"],
                treasury_dates=treasury_dates,
                dxy_source=dxy_source,
                yields_source=yields_source,
            )
            if liquidity is not None:
                print("info: liquidity extended from stored series", file=sys.stderr)

    if liquidity is None and prev and prev.get("liquidity"):
        print("warn: liquidity recompute failed; reusing previous block", file=sys.stderr)
        liquidity = dict(prev["liquidity"])
        if "continuity" not in liquidity and liquidity.get("series"):
            liquidity["continuity"] = compute_continuity(
                liquidity["series"],
                treasury_dates=treasury_dates,
            )
        liquidity_stale = True
        liquidity_warnings.append("流动性象限重算失败，已回退至上一版快照。")

    if liquidity is None:
        liquidity_stale = True
        liquidity_warnings.append("流动性象限数据缺失（有效配对交易日不足 21 天）。")
    else:
        cont = liquidity.get("continuity")
        if cont is None:
            cont = compute_continuity(
                liquidity.get("series", []),
                treasury_dates=treasury_dates,
            )
            liquidity["continuity"] = cont
        if not cont.get("ok", False):
            liquidity_stale = True
            max_gap = cont.get("maxGapDays", 0)
            missing_t = cont.get("missingTreasuryDates") or []
            if max_gap > 5:
                liquidity_warnings.append(
                    f"流动性序列存在 {max_gap} 天连续性断层（阈值 ≤ 5 天），5/10/20 日变化判定可能失真。"
                )
            if missing_t:
                sample = "、".join(missing_t[:5])
                ellipsis = "等" if len(missing_t) > 5 else ""
                liquidity_warnings.append(
                    f"流动性序列缺失 {len(missing_t)} 个财政部交易日（{sample}{ellipsis}）。"
                )
            if not liquidity_warnings:
                liquidity_warnings.append("流动性序列连续性校验未通过。")

    non_approx_asofs = [
        m["asOf"] for m in macro
        if m.get("asOf") and not m.get("asOfIsApprox")
    ]
    all_asofs = [m["asOf"] for m in macro if m.get("asOf")]
    if non_approx_asofs:
        data_asof = max(non_approx_asofs, key=_iso_sort_key)
    elif all_asofs:
        data_asof = max(all_asofs, key=_iso_sort_key)
    else:
        data_asof = None

    us_dates = [
        m["asOfDate"] for m in macro
        if m["symbol"] != "BTC-USD" and m.get("asOfDate")
    ]
    market_asof_date = max(us_dates) if us_dates else None

    stale_symbols = [m["symbol"] for m in macro if m.get("stale")]
    alt_symbols = [
        m["symbol"] for m in macro
        if not m.get("stale") and m.get("source") not in PRIMARY_SOURCES
    ]

    doc = {
        "schemaVersion": 2,
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "dataAsOf": data_asof,
        "marketAsOfDate": market_asof_date,
        "degraded": bool(stale_symbols) or liquidity_stale,
        "staleSymbols": stale_symbols,
        "altSymbols": alt_symbols,
        "liquidityStale": liquidity_stale,
        "liquidityWarnings": liquidity_warnings,
        "macro": macro,
        "signals": signals,
        "signalSummary": signal_summary,
        "liquidity": liquidity,
    }

    # Shadow layer: separate output file, never feeds the quadrant
    # verdict. Isolated so a shadow failure degrades the shadow file
    # only (flagged), never the main pipeline.
    try:
        doc["_shadow"] = build_shadow(
            series_by_symbol, treasury, liquidity,
            by_sym=by_sym, yields_source=yields_source,
        )
    except Exception as e:  # noqa: BLE001
        print(f"warn: shadow build failed ({e})", file=sys.stderr)
        doc["_shadow"] = _degraded_shadow()

    if include_workbench:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        hist_path = os.path.join(base_dir, "data", "macro_history.json")
        seed_dir = os.path.join(base_dir, "data", "seed")
        prev_hist = wh.load_previous_history(hist_path)
        hist_doc = wh.build_workbench_history(
            prev_history=prev_hist,
            cnbc_quotes=cnbc_quotes,
            treasury=treasury,
            seed_dir=seed_dir,
            backfill=backfill,
        )
        doc["workbenchMeta"] = wh.build_workbench_meta(hist_doc)
        doc["_workbench_history"] = hist_doc

    doc["contentHash"] = compute_latest_hash(doc)
    return doc


def write_json_atomic(out_path, data, skip_if_unchanged=False):
    """Write JSON atomically via temp file + os.replace. Returns True if written."""
    clean = {k: v for k, v in data.items() if not str(k).startswith("_")}
    if skip_if_unchanged and os.path.exists(out_path) and clean.get("contentHash"):
        try:
            with open(out_path, encoding="utf-8") as f:
                prev = json.load(f)
            if isinstance(prev, dict) and prev.get("contentHash") == clean.get("contentHash"):
                return False
        except Exception:  # noqa: BLE001
            pass

    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=".latest_macro_data.",
        suffix=".tmp",
        dir=out_dir,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, out_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return True


def inject_into_html(latest_doc, hist_doc=None, html_path=None):
    """Inject latest + history snapshots into index.html between __EMBEDDED_DATA__ markers.

    Guarantees 100% offline / file:// / Review-panel resilience with zero fetch failure.
    Returns True if index.html changed and was written atomically.
    """
    base_dir = os.path.dirname(os.path.abspath(__file__))
    target = html_path or os.path.join(base_dir, "index.html")
    if not os.path.exists(target):
        return False
    with open(target, encoding="utf-8") as f:
        content = f.read()
    start_tag = "/* __EMBEDDED_DATA_START__ */"
    end_tag = "/* __EMBEDDED_DATA_END__ */"
    if start_tag not in content or end_tag not in content:
        return False

    clean_latest = {k: v for k, v in latest_doc.items() if not str(k).startswith("_")}
    lat_str = json.dumps(clean_latest, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    if hist_doc is not None:
        hist_str = json.dumps(hist_doc, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    else:
        hist_str = "null"

    replacement = (
        f"{start_tag}\n"
        f"window.__EMBEDDED_MACRO_DATA__ = {lat_str};\n"
        f"window.__EMBEDDED_MACRO_HISTORY__ = {hist_str};\n"
        f"{end_tag}"
    )
    s_idx = content.index(start_tag)
    e_idx = content.index(end_tag) + len(end_tag)
    existing_block = content[s_idx:e_idx]
    lat_hash = clean_latest.get("contentHash")
    hist_hash = hist_doc.get("contentHash") if isinstance(hist_doc, dict) else None
    if lat_hash and f'"contentHash":"{lat_hash}"' in existing_block:
        if not hist_hash or f'"contentHash":"{hist_hash}"' in existing_block:
            return False

    updated = content[:s_idx] + replacement + content[e_idx:]
    if updated == content:
        return False

    out_dir = os.path.dirname(os.path.abspath(target))
    fd, tmp_path = tempfile.mkstemp(prefix=".index.", suffix=".tmp", dir=out_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(updated)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description="Daily Macro Dashboard data updater")
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Force full 3-year cold backfill for CBOE PCC + VX futures history",
    )
    parser.add_argument(
        "--skip-workbench",
        action="store_true",
        help="Update only data/latest_macro_data.json without building macro_history.json",
    )
    parser.add_argument(
        "--no-embed",
        action="store_true",
        help="Skip injecting embedded offline snapshots into index.html",
    )
    args = parser.parse_args([] if argv is None else list(argv))

    data = build(include_workbench=not args.skip_workbench, backfill=args.backfill)
    hist_doc = data.pop("_workbench_history", None)
    shadow_doc = data.pop("_shadow", None)

    base_dir = os.path.dirname(os.path.abspath(__file__))
    out_path = os.path.join(base_dir, "data", "latest_macro_data.json")
    hist_path = os.path.join(base_dir, "data", "macro_history.json")
    html_path = os.path.join(base_dir, "index.html")

    shadow_path = os.path.join(base_dir, "data", "shadow_macro.json")
    if shadow_doc is not None:
        try:
            write_json_atomic(shadow_path, shadow_doc)
            print(f"wrote {shadow_path} degraded={shadow_doc.get('degraded')}")
            for key in ("copperGold", "oilGold", "vxSpread", "pcc",
                        "steepening"):
                e = shadow_doc.get(key)
                print(f"shadow {key}: "
                      f"{e.get('value', e.get('kind')) if e else None} "
                      f"asOf={e.get('asOfDate') if e else None} "
                      f"stale={e.get('stale') if e else None}")
        except Exception as e:  # noqa: BLE001 - shadow never sinks main
            print(f"WARN: shadow write failed ({e}); main pipeline "
                  "continues, previous shadow file kept", file=sys.stderr)

    wrote_latest = write_json_atomic(out_path, data, skip_if_unchanged=True)
    wrote_hist = False
    if hist_doc is not None:
        wrote_hist = wh.write_history_atomic(hist_path, hist_doc, skip_if_unchanged=True)
    wrote_html = False
    if not args.no_embed and os.path.exists(html_path):
        embed_hist = hist_doc if hist_doc is not None else wh.load_previous_history(hist_path)
        wrote_html = inject_into_html(data, embed_hist, html_path=html_path)

    liq = data["liquidity"]
    stale_symbols = data.get("staleSymbols", [])
    print(f"{'wrote' if wrote_latest else 'unchanged'} {out_path}")
    if hist_doc is not None:
        print(
            f"{'wrote' if wrote_hist else 'unchanged'} {hist_path} "
            f"(bars={len(hist_doc['dates'])}, asOf={hist_doc['asOfDate']}, hash={hist_doc['contentHash'][:12]})"
        )
    if not args.no_embed and os.path.exists(html_path):
        print(f"{'embedded' if wrote_html else 'unchanged'} {html_path}")
    print(f"macro indicators: {len(data['macro'])}")
    if liq:
        c = liq["current"]
        print(
            f"liquidity as of {liq['asOfDate']}: DXY {c['dxy']:.2f} "
            f"2Y {c['y2']:.2f}% 10Y {c['y10']:.2f}% spread {c['spreadBp']:+d}bp "
            f"Q5={liq['quadrant5']} Q10={liq['quadrant10']}"
        )
    if data.get("liquidityWarnings"):
        for w in data["liquidityWarnings"]:
            print(f"WARN: {w}", file=sys.stderr)

    if liq is None or data.get("liquidityStale") or len(stale_symbols) >= 4:
        if liq is None:
            print("WARN: liquidity is null", file=sys.stderr)
        elif data.get("liquidityStale"):
            print("WARN: liquidity is stale or failed continuity check", file=sys.stderr)
        if len(stale_symbols) >= 4:
            print(
                f"WARN: too many stale symbols ({len(stale_symbols)}): {stale_symbols}",
                file=sys.stderr,
            )
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
