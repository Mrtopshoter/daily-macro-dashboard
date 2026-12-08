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


def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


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


def build():
    prev = load_previous()
    prev_macro = {m["symbol"]: m for m in (prev or {}).get("macro", [])}
    macro = []
    series_by_symbol = {}
    for symbol, name, unit in SYMBOLS:
        try:
            rows, meta = yahoo_chart(symbol)
        except Exception as e:  # noqa: BLE001
            if symbol in prev_macro:
                print(f"warn: {symbol} fetch failed ({e}); "
                      "reusing previous committed values", file=sys.stderr)
                old = dict(prev_macro[symbol])
                old["stale"] = True
                macro.append(old)
                series_by_symbol[symbol] = [
                    (None, c) for c in old.get("spark", [])]
                time.sleep(2)
                continue
            raise
        time.sleep(2)
        closes = [c for _, c in rows]
        if symbol == "^TNX":
            closes = [norm_tnx(c) for c in closes]
            rows = [(d, norm_tnx(c)) for d, c in rows]
        series_by_symbol[symbol] = rows
        price = closes[-1]
        prev = closes[-2] if len(closes) > 1 else price
        spark = closes[-31:]
        asof_ts = meta.get("regularMarketTime")
        asof = (datetime.fromtimestamp(asof_ts, tz=timezone.utc).isoformat()
                if asof_ts else rows[-1][0])
        macro.append({
            "symbol": symbol,
            "name": name,
            "unit": unit,
            "price": price,
            "prevClose": prev,
            "changeAbs": price - prev,
            "changePct": ((price - prev) / prev * 100.0) if prev else 0.0,
            "asOf": asof,
            "spark": spark,
            "source": "Yahoo Finance",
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

    # --- liquidity quadrant ---
    treasury = treasury_series()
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
    liquidity = None
    if len(liq_rows) >= 21:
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
        q10 = quadrant(direction(ch["d10"]["dxy"]), direction(ch["d10"]["spreadBp"]))
        tnx = by_sym["^TNX"]
        liquidity = {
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
                "dxy": "Yahoo Finance (DX-Y.NYB close)",
                "yields": "U.S. Treasury Daily Par Yield Curve Rates (official CSV)",
            },
        }

    liquidity_stale = False
    if liquidity is None and prev and prev.get("liquidity"):
        print("warn: liquidity recompute failed; reusing previous block",
              file=sys.stderr)
        liquidity = prev["liquidity"]
        liquidity_stale = True

    asofs = [m.get("asOf", "") for m in macro if m.get("asOf")]
    stale_symbols = [m["symbol"] for m in macro if m.get("stale")]
    return {
        "fetchedAt": datetime.now(timezone.utc).isoformat(),
        "dataAsOf": max(asofs) if asofs else None,
        "degraded": bool(stale_symbols) or liquidity_stale,
        "staleSymbols": stale_symbols,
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
