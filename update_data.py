#!/usr/bin/env python3
"""
Daily Macro Dashboard data updater.

Ported from the Muse "Daily Macro Dashboard" artifact (slug: dashboard).
Sources (primary, labelled in the output JSON):
  - Yahoo Finance chart API  -> 8 macro indicators + DXY closes
  - U.S. Department of the Treasury, Daily Treasury Par Yield Curve Rates
    official CSV files (current-month CSV + per-year archive CSVs,
    columns located by header name "2 Yr" / "10 Yr") -> 2Y / 10Y yields

Output: data/latest_macro_data.json with the same shape the Muse
dashboard uses: {fetchedAt, macro[], signals[], signalSummary, liquidity{...}}

Quadrant framework (Lao Lei): judged on 5-trading-day changes (10-day
confirmation, 1-day display only):
  Q1 DXY up   + spread down = tightening, valuation pressure (worst)
  Q2 DXY up   + spread up   = structural divergence
  Q3 DXY down + spread up   = liquidity release (best)
  Q4 DXY down + spread down = recession / safe-haven
Stdlib only, so GitHub Actions needs no pip installs.
"""
import csv
import io
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"}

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


def fetch(url, timeout=30, headers=None):
    req = urllib.request.Request(url, headers=headers or UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# FRED's edge stalls (read-timeout) for browser-like or unknown
# User-Agents; plain HTTP-client UAs are served immediately.
FRED_UA = {"User-Agent": "curl/8.0"}


def yahoo_chart(symbol, range_="3mo"):
    """Return list of (date_iso, close) and meta dict.

    Yahoo rate-limits some datacenter IPs (HTTP 429). Retry across both
    query hosts with backoff before giving up; the caller falls back to
    the previously committed values for any symbol that still fails.
    """
    import urllib.parse
    q = urllib.parse.quote(symbol, safe="")
    last_err = None
    for attempt in range(4):
        for host in ("query2", "query1"):
            url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/{q}"
                   f"?range={range_}&interval=1d")
            try:
                raw = fetch(url)
                doc = json.loads(raw)
                res = doc["chart"]["result"][0]
                ts = res["timestamp"]
                closes = res["indicators"]["quote"][0]["close"]
                rows = []
                for t, c in zip(ts, closes):
                    if c is None:
                        continue
                    d = datetime.fromtimestamp(t, tz=timezone.utc).date().isoformat()
                    rows.append((d, float(c)))
                dedup = {}
                for d, c in rows:
                    dedup[d] = c
                rows = sorted(dedup.items())
                meta = res.get("meta", {})
                return rows, meta
            except Exception as e:  # noqa: BLE001
                last_err = e
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"yahoo chart failed for {symbol}: {last_err}")


def load_previous():
    """Previously committed JSON (present in the Actions checkout)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "data", "latest_macro_data.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def norm_tnx(v):
    """^TNX chart closes are quoted x10 (e.g. 50.54 = 5.054%)."""
    return v / 10.0 if v > 20 else v


def fred_rows(series_id):
    """Daily series from FRED's keyless fredgraph CSV endpoint.

    Returns (rows, asof_iso) with rows = [(date, value)] ascending.
    FRED series typically lag 1-2 business days; values are official
    closes and match Yahoo closes for SP500 / VIXCLS / DGS10.
    """
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    text = fetch(url, headers=FRED_UA).decode("utf-8", "replace")
    rows = []
    for line in text.splitlines():
        parts = line.split(",")
        if len(parts) != 2:
            continue
        d, v = parts[0].strip(), parts[1].strip()
        try:
            rows.append((d, float(v)))
        except ValueError:
            continue
    if len(rows) < 2:
        raise RuntimeError(f"FRED {series_id}: too few rows")
    rows = rows[-40:]
    return rows, rows[-1][0] + "T00:00:00+00:00"


def coingecko_btc_rows():
    """BTC-USD daily closes from CoinGecko (keyless market_chart)."""
    url = ("https://api.coingecko.com/api/v3/coins/bitcoin/market_chart"
           "?vs_currency=usd&days=35&interval=daily")
    doc = json.loads(fetch(url))
    rows = []
    for ts_ms, price in doc.get("prices", []):
        d = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).date().isoformat()
        rows.append((d, float(price)))
    dedup = {}
    for d, c in rows:
        dedup[d] = c
    rows = sorted(dedup.items())
    if len(rows) < 2:
        raise RuntimeError("CoinGecko BTC: too few rows")
    return rows, datetime.now(timezone.utc).isoformat()


def cboe_vix_rows():
    """VIX daily closes from CBOE's official history CSV.

    CBOE publishes the same-day close promptly, so this is fresher than
    FRED VIXCLS (which lagged to 12/04 when CBOE already had 12/07).
    """
    url = ("https://cdn.cboe.com/api/global/us_indices/daily_prices/"
           "VIX_History.csv")
    text = fetch(url).decode("utf-8", "replace")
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
    return rows, rows[-1][0] + "T00:00:00+00:00"


# Per-symbol fallback sources used only when Yahoo fails (e.g. HTTP 429
# from GitHub Actions IPs). Each returns the same daily-close series
# definition as Yahoo's; the source actually used is recorded per symbol.
# "^TNX" also gets a Treasury-official fallback injected in build(),
# because the Treasury CSV is fetched there anyway.
FALLBACK_FETCHERS = {
    "^GSPC":   [("FRED (SP500)", lambda: fred_rows("SP500"))],
    "BTC-USD": [("CoinGecko", coingecko_btc_rows),
                ("FRED (CBBTCUSD)", lambda: fred_rows("CBBTCUSD"))],
    "^VIX":    [("CBOE (VIX 官方)", cboe_vix_rows),
                ("FRED (VIXCLS)", lambda: fred_rows("VIXCLS"))],
    "^TNX":    [("FRED (DGS10)", lambda: fred_rows("DGS10"))],
}


# TradingView's public scanner endpoint: keyless, CORS-enabled, and —
# unlike Yahoo — not rate-limited for datacenter IPs (verified from both
# this machine and GitHub Actions IPs on 2026-12-10). It returns the
# latest close/last price and the day change % for the *same* instruments
# (ICE DXY, NYMEX/COMEX front-month futures, the HYG ETF itself), so it is
# the universal point fallback for every symbol. History is not available
# from it, so the sparkline reuses the previous series with the new point
# appended.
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

# Symbols whose series fallback lags too much (FRED SP500 trailed two
# days behind on 2026-12-09): try the TradingView point before it.
TV_FIRST = {"^GSPC"}


def tv_point(symbol):
    """(price, change_pct, asof_iso) from the TradingView scanner."""
    import urllib.parse
    tv = TV_MAP[symbol]
    url = ("https://scanner.tradingview.com/symbol?symbol="
           + urllib.parse.quote(tv, safe="") + "&fields=close,change")
    doc = json.loads(fetch(url))
    price = doc.get("close")
    if price is None:
        raise RuntimeError(f"TradingView {tv}: no close")
    chg = doc.get("change")
    return (float(price), float(chg) if chg is not None else 0.0,
            datetime.now(timezone.utc).isoformat())


def tv_entry(symbol, name, unit, prev_macro):
    """Build a macro entry from a TradingView point, or return None."""
    price, chg_pct, asof = tv_point(symbol)
    prev_close = price / (1 + chg_pct / 100.0) if chg_pct != -100 else price
    spark = []
    old = prev_macro.get(symbol)
    if old and old.get("spark"):
        spark = list(old["spark"])
    spark = (spark[1:] + [price]) if len(spark) > 1 else [price]
    spark = spark[-31:]
    return {
        "symbol": symbol, "name": name, "unit": unit,
        "price": price, "prevClose": prev_close,
        "changeAbs": price - prev_close, "changePct": chg_pct,
        "asOf": asof, "spark": spark,
        "source": "TradingView", "stale": False,
    }


def treasury_series():
    """Merge Treasury official CSVs; return {date: (y2, y10)}."""
    base = ("https://home.treasury.gov/resource-center/data-chart-center/"
            "interest-rates")
    urls = [f"{base}/current-month/par-yield-curve/csv/current-month.csv"]
    now = datetime.now(timezone.utc)
    for year in (now.year, now.year - 1):
        urls.append(
            f"{base}/daily-treasury-rate-archives/par-yield-curve-rates-{year}.csv")
    out = {}
    for url in urls:
        try:
            text = fetch(url).decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            print(f"warn: treasury fetch failed {url}: {e}", file=sys.stderr)
            continue
        reader = csv.reader(io.StringIO(text))
        header = None
        idx_date = idx_2 = idx_10 = None
        for row in reader:
            if not row:
                continue
            if header is None:
                low = [c.strip().lower() for c in row]
                if "date" in low and any("2 yr" == c for c in low):
                    header = row
                    idx_date = low.index("date")
                    idx_2 = low.index("2 yr")
                    idx_10 = low.index("10 yr")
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


def make_liquidity(liq_rows, tnx):
    """Quadrant block from paired rows, or None when history is short."""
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

    ch = {"d1": changes(1), "d5": changes(5),
          "d10": changes(10), "d20": changes(20)}

    def direction(v):
        return "up" if v > 0 else ("down" if v < 0 else "flat")

    dxy_dir5 = direction(ch["d5"]["dxy"])
    spread_dir5 = direction(ch["d5"]["spreadBp"])
    q5 = quadrant(dxy_dir5, spread_dir5)
    q10 = quadrant(direction(ch["d10"]["dxy"]),
                   direction(ch["d10"]["spreadBp"]))
    return {
        "asOfDate": cur["date"],
        "current": {"dxy": cur["dxy"], "y2": cur["y2"],
                    "y10": cur["y10"], "spreadBp": cur["spreadBp"]},
        "changes": ch,
        "dxyDir5": dxy_dir5,
        "spreadDir5": spread_dir5,
        "quadrant5": q5,
        "quadrant10": q10,
        "divergent": (q5 != q10),
        "series": liq_rows,
        "crossCheck": {
            "treasury10Y": cur["y10"],
            "treasuryDate": cur["date"],
            "yahooTnx": tnx["price"],
            "yahooAsOf": tnx["asOf"],
            "diffBp": round((tnx["price"] - cur["y10"]) * 100, 1),
        },
        "sources": {
            "dxy": "DX-Y.NYB close (Yahoo Finance / TradingView)",
            "yields": "U.S. Treasury Daily Par Yield Curve Rates (official CSV)",
        },
    }


def build():
    prev = load_previous()
    prev_macro = {m["symbol"]: m for m in (prev or {}).get("macro", [])}
    # Treasury yields are needed inside the symbol loop already (as the
    # ^TNX fallback), so fetch them first instead of after the loop.
    treasury = treasury_series()
    if treasury:
        t_rows = sorted((d, v[1]) for d, v in treasury.items())[-40:]
        FALLBACK_FETCHERS["^TNX"] = [
            ("美国财政部 (10Y Par Yield)",
             lambda: (t_rows, t_rows[-1][0] + "T00:00:00+00:00")),
            ("FRED (DGS10)", lambda: fred_rows("DGS10")),
        ]
    macro = []
    series_by_symbol = {}
    for symbol, name, unit in SYMBOLS:
        rows = None
        asof = None
        source_used = "Yahoo Finance"
        try:
            rows, meta = yahoo_chart(symbol)
            asof_ts = meta.get("regularMarketTime")
            asof = (datetime.fromtimestamp(asof_ts, tz=timezone.utc).isoformat()
                    if asof_ts else rows[-1][0])
        except Exception as e:  # noqa: BLE001
            print(f"warn: {symbol} Yahoo failed ({e}); trying fallbacks",
                  file=sys.stderr)
            if symbol in TV_FIRST:
                try:
                    entry = tv_entry(symbol, name, unit, prev_macro)
                    macro.append(entry)
                    series_by_symbol[symbol] = [
                        (None, c) for c in entry["spark"]]
                    print(f"info: {symbol} served by TradingView",
                          file=sys.stderr)
                    time.sleep(2)
                    continue
                except Exception as e0:  # noqa: BLE001
                    print(f"warn: {symbol} TradingView failed ({e0})",
                          file=sys.stderr)
            for label, fn in FALLBACK_FETCHERS.get(symbol, []):
                try:
                    rows, asof = fn()
                    source_used = label
                    print(f"info: {symbol} served by {label}",
                          file=sys.stderr)
                    break
                except Exception as e2:  # noqa: BLE001
                    print(f"warn: {symbol} fallback {label} failed ({e2})",
                          file=sys.stderr)
                    rows = None
        if rows is None and symbol in TV_MAP:
            # Universal TradingView point fallback: same instruments,
            # no datacenter-IP rate limit. Only the snapshot remains
            # after this.
            try:
                entry = tv_entry(symbol, name, unit, prev_macro)
                macro.append(entry)
                series_by_symbol[symbol] = [
                    (None, c) for c in entry["spark"]]
                print(f"info: {symbol} served by TradingView",
                      file=sys.stderr)
                time.sleep(2)
                continue
            except Exception as e:  # noqa: BLE001
                print(f"warn: {symbol} TradingView failed ({e})",
                      file=sys.stderr)
        if rows is None:
            if symbol in prev_macro:
                print(f"warn: {symbol} all sources failed; "
                      "reusing previous committed values", file=sys.stderr)
                old = dict(prev_macro[symbol])
                old["stale"] = True
                macro.append(old)
                series_by_symbol[symbol] = [
                    (None, c) for c in old.get("spark", [])]
                time.sleep(2)
                continue
            raise RuntimeError(f"{symbol}: all sources failed")
        time.sleep(2)
        closes = [c for _, c in rows]
        if symbol == "^TNX":
            closes = [norm_tnx(c) for c in closes]
            rows = [(d, norm_tnx(c)) for d, c in rows]
        series_by_symbol[symbol] = rows
        price = closes[-1]
        prev_close = closes[-2] if len(closes) > 1 else price
        spark = closes[-31:]
        macro.append({
            "symbol": symbol,
            "name": name,
            "unit": unit,
            "price": price,
            "prevClose": prev_close,
            "changeAbs": price - prev_close,
            "changePct": ((price - prev_close) / prev_close * 100.0)
                          if prev_close else 0.0,
            "asOf": asof,
            "spark": spark,
            "source": source_used,
            "stale": False,
        })

    # --- signals (self-computed from the 8 indicators, labelled as such) ---
    by_sym = {m["symbol"]: m for m in macro}
    spx_chg = by_sym["^GSPC"]["changePct"]
    hyg_chg = by_sym["HYG"]["changePct"]
    vix_val = by_sym["^VIX"]["price"]
    signals = [
        {"key": "equity", "label": "股票 · 标普500",
         "tone": "up" if spx_chg > 0.1 else ("down" if spx_chg < -0.1 else "flat"),
         "value": f"{spx_chg:+.2f}%",
         "verdict": "偏强" if spx_chg > 0.1 else ("偏弱" if spx_chg < -0.1 else "横盘")},
        {"key": "credit", "label": "信用 · 高收益债",
         "tone": "up" if hyg_chg > 0.05 else ("down" if hyg_chg < -0.05 else "flat"),
         "value": f"{hyg_chg:+.2f}%",
         "verdict": "信用偏松" if hyg_chg > 0.05 else ("信用偏紧" if hyg_chg < -0.05 else "横盘")},
        {"key": "vol", "label": "波动率 · VIX",
         "tone": "flat",
         "value": f"{vix_val:.2f}",
         "verdict": "平静" if vix_val < 15 else ("温和" if vix_val < 25 else "紧张")},
    ]
    tones = {s["tone"] for s in signals[:2]}
    if tones == {"up"}:
        signal_summary = "股票与信用信号同向偏强。"
    elif tones == {"down"}:
        signal_summary = "股票与信用信号同向偏弱。"
    else:
        signal_summary = "三路信号互相背离或横盘，暂无一致方向。"

    # --- liquidity quadrant --- (treasury already fetched above)
    dxy_by_date = dict(series_by_symbol["DX-Y.NYB"])
    # Pair each Treasury date with the DXY close of that date; when Yahoo
    # has no close for that exact date (e.g. a null bar), forward-fill the
    # most recent prior close. This matches the Muse dashboard's pairing.
    dxy_dates = sorted(d for d in dxy_by_date if d)
    liq_rows = []
    last_dxy = None
    di = 0
    for d in sorted(treasury.keys()):
        while di < len(dxy_dates) and dxy_dates[di] <= d:
            last_dxy = dxy_by_date[dxy_dates[di]]
            di += 1
        if last_dxy is not None:
            y2, y10 = treasury[d]
            liq_rows.append({
                "date": d,
                "dxy": last_dxy,
                "y2": y2,
                "y10": y10,
                "spreadBp": round((y10 - y2) * 100),
            })
    liq_rows = liq_rows[-32:]
    liquidity = make_liquidity(liq_rows, by_sym["^TNX"])
    liquidity_stale = False
    if liquidity is None and prev and prev.get("liquidity", {}).get("series"):
        # Self-sustaining fallback: the stored series already holds the
        # paired history, so append (or refresh) the newest Treasury date
        # using the current DXY value from whichever source served it.
        # This keeps the quadrant current even while Yahoo blocks the
        # DXY daily series.
        rows = [dict(r) for r in prev["liquidity"]["series"]]
        if treasury:
            last_t = max(treasury.keys())
            y2, y10 = treasury[last_t]
            new_row = {"date": last_t,
                       "dxy": by_sym["DX-Y.NYB"]["price"],
                       "y2": y2, "y10": y10,
                       "spreadBp": round((y10 - y2) * 100)}
            if rows and rows[-1]["date"] == last_t:
                rows[-1] = new_row
            elif rows and rows[-1]["date"] < last_t:
                rows.append(new_row)
            rows = rows[-32:]
            liquidity = make_liquidity(rows, by_sym["^TNX"])
            if liquidity is not None:
                print("info: liquidity extended from stored series",
                      file=sys.stderr)
    if liquidity is None and prev and prev.get("liquidity"):
        print("warn: liquidity recompute failed; reusing previous block",
              file=sys.stderr)
        liquidity = prev["liquidity"]
        liquidity_stale = True

    asofs = [m.get("asOf", "") for m in macro if m.get("asOf")]
    stale_symbols = [m["symbol"] for m in macro if m.get("stale")]
    alt_symbols = [m["symbol"] for m in macro
                   if not m.get("stale") and m.get("source") != "Yahoo Finance"]
    return {
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "dataAsOf": max(asofs) if asofs else None,
        "degraded": bool(stale_symbols) or liquidity_stale,
        "staleSymbols": stale_symbols,
        "altSymbols": alt_symbols,
        "liquidityStale": liquidity_stale,
        "macro": macro,
        "signals": signals,
        "signalSummary": signal_summary,
        "liquidity": liquidity,
    }


def main():
    data = build()
    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "data", "latest_macro_data.json")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    liq = data["liquidity"]
    print(f"wrote {out_path}")
    print(f"macro indicators: {len(data['macro'])}")
    if liq:
        c = liq["current"]
        print(f"liquidity as of {liq['asOfDate']}: DXY {c['dxy']:.2f} "
              f"2Y {c['y2']:.2f}% 10Y {c['y10']:.2f}% spread {c['spreadBp']:+d}bp "
              f"Q5={liq['quadrant5']} Q10={liq['quadrant10']}")
    else:
        print("WARN: liquidity is null", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
