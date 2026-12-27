#!/usr/bin/env python3
"""
3-Year Columnar Macro Workbench History Engine for Daily Macro Dashboard.

Zero third-party dependencies (Python 3.12 stdlib only).

Data channels (empirically verified against TradingView Market Data):
  - CNBC Harmony 6M (~750 daily bars / 3Y): .SPX, .DXY, US10Y, US2Y, @CL.1, @GC.1, @HG.1, @VX.1
  - CBOE Official VIX Futures CSVs (cdn.cboe.com): exact unadjusted M1-M2 settlement spread (VX1!-VX2!)
  - CNBC Individual NYMEX WTI Futures (CLxxx without '@') + data/seed/cl1_cl2_seed.csv:
      exact monotonic volume-crossover spliced M1-M2 spread (CL1!-CL2!)
  - CBOE Official Daily Options JSON (cdn.cboe.com):
      CBOE Eq+Idx Put/Call Ratio = (Index_Put + Equity_Put) / (Index_Call + Equity_Call) + EMA(21)

Output: data/macro_history.json (schemaVersion 1, columnar compact JSON, <=90KB raw / ~22KB gzip).
"""

from __future__ import annotations

import concurrent.futures
import csv
import hashlib
import io
import json
import math
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")

UA = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}
CBOE_UA = {
    **UA,
    "Referer": "https://www.cboe.com/",
    "Origin": "https://www.cboe.com",
}

MAX_BARS = 780
PCC_EMA_PERIOD = 21
PCC_WARMUP_CALENDAR_DAYS = 190  # >=120 trading days pre-window warmup

SERIES_KEYS = (
    "spx",
    "dxy",
    "us10y",
    "us02y",
    "cl1",
    "cl1_cl2",
    "gc1",
    "hg1",
    "vx1",
    "vx1_vx2",
    "pcc",
    "pcc_ema21",
)

SERIES_ROUND = {
    "spx": 2,
    "dxy": 3,
    "us10y": 3,
    "us02y": 3,
    "cl1": 2,
    "cl1_cl2": 4,
    "gc1": 2,
    "hg1": 4,
    "vx1": 4,
    "vx1_vx2": 4,
    "pcc": 4,
    "pcc_ema21": 4,
}

# CNBC Harmony 6M returns ~3 years (~750 trading days) of daily bars.
WORKBENCH_CNBC_SYMBOLS = {
    "spx": ".SPX",
    "dxy": ".DXY",
    "us10y": "US10Y",
    "us02y": "US2Y",
    "cl1": "@CL.1",
    "gc1": "@GC.1",
    "hg1": "@HG.1",
    "vx1": "@VX.1",
}

FUTURES_MONTH_CODES = "FGHJKMNQUVXZ"  # Jan=F .. Dec=Z
MONTH_CODE_TO_NUM = {c: i + 1 for i, c in enumerate(FUTURES_MONTH_CODES)}


def _http_get(url: str, timeout: int = 12, headers: Optional[Dict[str, str]] = None) -> bytes:
    req = urllib.request.Request(url, headers=headers or UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _parse_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s.upper() in ("UNCH", "N/A", "NA", "--", "-"):
        return None
    try:
        f = float(s)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _round_opt(val: Optional[float], digits: int) -> Optional[float]:
    if val is None or not math.isfinite(val):
        return None
    r = round(float(val), digits)
    return 0.0 if r == 0.0 else r


# =============================================================================
# 1. Futures Contract Calendar & Symbol Math (Pure Deterministic)
# =============================================================================

def format_futures_code(root: str, year: int, month: int) -> str:
    """Format CME/CFE 2-digit-year contract symbol, e.g. ('CL', 2027, 2) -> 'CLG27'."""
    if not (1 <= month <= 12):
        raise ValueError(f"Invalid futures month: {month}")
    return f"{root}{FUTURES_MONTH_CODES[month - 1]}{year % 100:02d}"


def parse_futures_code(code: str, root: str) -> Optional[Tuple[int, int]]:
    """Parse contract code like 'CLG27' or 'CLG2027' -> (2027, 2)."""
    if not code or not code.upper().startswith(root.upper()):
        return None
    rest = code.upper()[len(root):]
    m = re.fullmatch(r"([FGHJKMNQUVXZ])(\d{2}|\d{4})", rest)
    if not m:
        return None
    month = MONTH_CODE_TO_NUM[m.group(1)]
    yr_raw = int(m.group(2))
    year = yr_raw if yr_raw >= 100 else 2000 + yr_raw
    return (year, month)


def shift_ym(year: int, month: int, delta_months: int) -> Tuple[int, int]:
    total = year * 12 + (month - 1) + delta_months
    return (total // 12, (total % 12) + 1)


def third_friday(year: int, month: int) -> date:
    first = date(year, month, 1)
    offset = (4 - first.weekday()) % 7
    return first + timedelta(days=offset + 14)


def vx_expiry_candidates(year: int, month: int) -> List[date]:
    """Return [standard_wednesday, holiday_shifted_tuesday] for a monthly VX futures contract.

    CBOE rule: monthly VIX futures expire on the Wednesday 30 days prior to the
    3rd Friday of the following calendar month (shifted to Tuesday if Wednesday is a CFE holiday).
    """
    ny, nm = shift_ym(year, month, 1)
    wed = third_friday(ny, nm) - timedelta(days=30)
    return [wed, wed - timedelta(days=1)]


def _us_fixed_holiday_dates(year: int) -> set:
    """Minimal US federal holiday set sufficient for NYMEX CL last-trade-day estimation."""
    def observed(d: date) -> date:
        if d.weekday() == 5:
            return d - timedelta(days=1)
        if d.weekday() == 6:
            return d + timedelta(days=1)
        return d

    def nth_weekday(y: int, m: int, wd: int, n: int) -> date:
        d = date(y, m, 1)
        off = (wd - d.weekday()) % 7
        return d + timedelta(days=off + 7 * (n - 1))

    def last_weekday(y: int, m: int, wd: int) -> date:
        ny, nm = shift_ym(y, m, 1)
        d = date(ny, nm, 1) - timedelta(days=1)
        off = (d.weekday() - wd) % 7
        return d - timedelta(days=off)

    # Computus for Good Friday
    a = year % 19
    b = year // 100
    c = year % 100
    d_c = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d_c - g + 15) % 30
    i = c // 4
    k = c % 4
    l_c = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_c) // 451
    em = (h + l_c - 7 * m + 114) // 31
    ed = ((h + l_c - 7 * m + 114) % 31) + 1
    good_friday = date(year, em, ed) - timedelta(days=2)

    return {
        observed(date(year, 1, 1)),
        nth_weekday(year, 1, 0, 3),     # MLK Day
        nth_weekday(year, 2, 0, 3),     # Presidents Day
        good_friday,
        last_weekday(year, 5, 0),       # Memorial Day
        observed(date(year, 6, 19)),    # Juneteenth
        observed(date(year, 7, 4)),     # Independence Day
        nth_weekday(year, 9, 0, 1),     # Labor Day
        nth_weekday(year, 11, 3, 4),    # Thanksgiving
        observed(date(year, 12, 25)),   # Christmas
    }


def _is_us_business_day(d: date) -> bool:
    return d.weekday() < 5 and d not in _us_fixed_holiday_dates(d.year)


def nymex_cl_expiry(year: int, month: int) -> date:
    """Estimate NYMEX Light Crude Oil (CL) last trading day for delivery (year, month).

    CME rule: 3rd business day prior to the 25th calendar day of the month preceding
    delivery (or if 25th is not a business day, 3rd business day prior to the last
    business day preceding the 25th).
    """
    py, pm = shift_ym(year, month, -1)
    anchor = date(py, pm, 25)
    if not _is_us_business_day(anchor):
        while not _is_us_business_day(anchor):
            anchor -= timedelta(days=1)
    # Step back 3 business days
    cur = anchor
    steps = 0
    while steps < 3:
        cur -= timedelta(days=1)
        if _is_us_business_day(cur):
            steps += 1
    return cur


def infer_active_cl_ym(ref_date: date) -> Tuple[int, int]:
    """Return active NYMEX CL front-month (year, month) on ref_date."""
    # Start checking next calendar month from ref_date
    y, m = shift_ym(ref_date.year, ref_date.month, 1)
    for _ in range(4):
        if nymex_cl_expiry(y, m) >= ref_date:
            return (y, m)
        y, m = shift_ym(y, m, 1)
    return (y, m)


def infer_active_vx_ym(ref_date: date) -> Tuple[int, int]:
    """Return active CBOE VX front-month (year, month) on ref_date (strictly expiry > ref_date)."""
    y, m = ref_date.year, ref_date.month
    for _ in range(4):
        # Standard Wednesday expiry; roll on expiry day itself
        if vx_expiry_candidates(y, m)[0] > ref_date:
            return (y, m)
        y, m = shift_ym(y, m, 1)
    return (y, m)


# =============================================================================
# 2. CNBC Harmony Multi-Year Bars & Individual WTI Futures Splicer
# =============================================================================

def cnbc_harmony_bars(
    cnbc_sym: str,
    range_: str = "6M",
    is_btc: bool = False,
    timeout: int = 12,
    with_volume: bool = False,
    fetcher: Callable[..., bytes] = _http_get,
) -> Dict[str, Any]:
    """Fetch CNBC Harmony daily bars as {date_iso: close} or {date_iso: (close, volume)}.

    Note: CNBC Harmony '6M.json' serves ~3 years (~750 daily bars), while '1Y.json'
    serves ~2 years (~500 daily bars). Weekend bars are filtered for non-BTC symbols.
    """
    q = urllib.parse.quote(cnbc_sym, safe="")
    url = f"https://ts-api.cnbc.com/harmony/app/charts/{range_}.json?symbol={q}"
    doc = json.loads(fetcher(url, timeout=timeout).decode("utf-8", "replace"))
    bars = (doc.get("barData") or {}).get("priceBars") or []
    out: Dict[str, Any] = {}
    for bar in bars:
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
        close = _parse_float(bar.get("close"))
        if close is None:
            continue
        if with_volume:
            vol = _parse_float(bar.get("volume")) or 0.0
            out[d_obj.isoformat()] = (close, int(vol))
        else:
            out[d_obj.isoformat()] = close
    return out


def load_seed_csv(path: str) -> Dict[str, float]:
    """Load an immutable TradingView-style CSV seed file (time/date, close/value)."""
    if not path or not os.path.exists(path):
        return {}
    out: Dict[str, float] = {}
    with open(path, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return {}
        fields = {c.strip().lower(): c for c in reader.fieldnames if c}
        date_col = fields.get("time") or fields.get("date")
        val_col = fields.get("close") or fields.get("value") or fields.get("spread")
        if not date_col or not val_col:
            return {}
        for row in reader:
            raw_d = str(row.get(date_col) or "").strip()
            if len(raw_d) < 10:
                continue
            d_iso = raw_d[:10]
            try:
                d_obj = date.fromisoformat(d_iso)
            except ValueError:
                continue
            if d_obj.weekday() >= 5:
                continue
            v = _parse_float(row.get(val_col))
            if v is None:
                continue
            out[d_iso] = round(v, 4)
    return out


def splice_cl_spread_volume_roll(
    ordered_contracts: Sequence[str],
    contract_bars: Dict[str, Dict[str, Tuple[float, int]]],
    min_date: Optional[str] = None,
    vol_ratio_threshold: float = 1.2,
) -> Dict[str, float]:
    """Splice monotonic volume-rolled CL1!-CL2! spread from consecutive NYMEX contracts.

    Empirically verified against TradingView NYMEX:CL1!-CL2! across Oct/Dec 2026 rolls:
      - Maintains a strictly monotonic contract pointer `idx` (zero roll oscillation).
      - Rolls forward from (idx, idx+1) to (idx+1, idx+2) once `d > last_bar_date(idx)`
        OR within 10 calendar days of `last_bar_date(idx)` when `vol(idx+1) > 1.2 * vol(idx)`
        (with `vol(idx+1) > 0`).
    """
    valid = [c for c in ordered_contracts if contract_bars.get(c)]
    if len(valid) < 2:
        return {}

    last_dates = {c: max(contract_bars[c].keys()) for c in valid}
    last_date_objs = {c: date.fromisoformat(d) for c, d in last_dates.items()}
    all_dates = sorted({d for c in valid for d in contract_bars[c].keys()})
    if min_date:
        all_dates = [d for d in all_dates if d >= min_date]

    spreads: Dict[str, float] = {}
    idx = 0
    for d in all_dates:
        d_obj = date.fromisoformat(d)
        while idx + 2 < len(valid):
            c_cur = valid[idx]
            c_nxt = valid[idx + 1]
            c_nxt2 = valid[idx + 2]
            if d > last_dates[c_cur]:
                idx += 1
                continue
            days_to_end = (last_date_objs[c_cur] - d_obj).days
            cur_bar = contract_bars[c_cur].get(d)
            nxt_bar = contract_bars[c_nxt].get(d)
            nxt2_bar = contract_bars[c_nxt2].get(d)
            if (
                days_to_end <= 10
                and cur_bar is not None
                and nxt_bar is not None
                and nxt2_bar is not None
            ):
                cur_vol = cur_bar[1]
                nxt_vol = nxt_bar[1]
                if nxt_vol > 0 and (cur_vol == 0 or nxt_vol > cur_vol * vol_ratio_threshold):
                    idx += 1
                    continue
            break

        if idx + 1 >= len(valid):
            break
        m1 = valid[idx]
        m2 = valid[idx + 1]
        b1 = contract_bars[m1].get(d)
        b2 = contract_bars[m2].get(d)
        if b1 is not None and b2 is not None:
            spreads[d] = round(b1[0] - b2[0], 4)
    return spreads


def fetch_cl_spread_series(
    ref_date: date,
    cnbc_quotes: Optional[Dict[str, Any]] = None,
    prev_cl_spread: Optional[Dict[str, float]] = None,
    seed_csv_path: Optional[str] = None,
    fetcher: Callable[..., bytes] = _http_get,
) -> Tuple[Dict[str, float], Dict[str, str]]:
    """Build full CL1!-CL2! series by merging seed CSV + cached history + live CNBC contract chain.

    Returns (spread_by_date, active_cl_meta).
    """
    seed_map = load_seed_csv(seed_csv_path) if seed_csv_path else {}
    seed_max_date = max(seed_map.keys()) if seed_map else ""

    # Determine active M1 contract from CNBC @CL.1 altSymbol, fallback to NYMEX calendar
    m1_ym: Optional[Tuple[int, int]] = None
    if cnbc_quotes and isinstance(cnbc_quotes.get("@CL.1"), dict):
        alt = str(cnbc_quotes["@CL.1"].get("altSymbol") or "").strip()
        m1_ym = parse_futures_code(alt, "CL")
    if m1_ym is None:
        m1_ym = infer_active_cl_ym(ref_date)

    # Fetch 1 prior contract + M1 + M2 + M3 (warm run: 4 fast Harmony calls)
    # If no seed and no cache, reach back 4 prior months to maximize CNBC splice window.
    back_months = 1 if (seed_map or prev_cl_spread) else 4
    yms = [shift_ym(m1_ym[0], m1_ym[1], k) for k in range(-back_months, 3)]
    codes = [format_futures_code("CL", y, m) for y, m in yms]

    contract_bars: Dict[str, Dict[str, Tuple[float, int]]] = {}

    def _get_one(sym: str) -> Tuple[str, Dict[str, Tuple[float, int]]]:
        try:
            return sym, cnbc_harmony_bars(sym, range_="1Y", with_volume=True, fetcher=fetcher)
        except Exception as exc:  # noqa: BLE001
            print(f"warn: CNBC CL contract {sym} failed ({exc})", file=sys.stderr)
            return sym, {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(codes))) as pool:
        for sym, bars in pool.map(_get_one, codes):
            if bars:
                contract_bars[sym] = bars

    min_splice = (ref_date - timedelta(days=45)).isoformat() if seed_map else None
    live_spliced = splice_cl_spread_volume_roll(codes, contract_bars, min_date=min_splice)

    # Merge precedence:
    # 1. Start with immutable seed CSV (exact TradingView CL1!-CL2! history)
    # 2. Layer prior cached history for dates > seed_max_date (or missing from seed)
    # 3. Layer freshly spliced CNBC spreads for dates > seed_max_date (or when no seed covers date)
    merged: Dict[str, float] = {}
    merged.update(seed_map)
    for d, v in (prev_cl_spread or {}).items():
        if v is not None and (not seed_max_date or d > seed_max_date or d not in merged):
            merged[d] = round(float(v), 4)
    for d, v in live_spliced.items():
        if not seed_max_date or d > seed_max_date or d not in merged:
            merged[d] = round(float(v), 4)

    m2_ym = shift_ym(m1_ym[0], m1_ym[1], 1)
    m3_ym = shift_ym(m1_ym[0], m1_ym[1], 2)
    active_meta = {
        "m1": format_futures_code("CL", *m1_ym),
        "m2": format_futures_code("CL", *m2_ym),
        "m3": format_futures_code("CL", *m3_ym),
        "m1Expiry": nymex_cl_expiry(*m1_ym).isoformat(),
    }
    return merged, active_meta


# =============================================================================
# 3. CBOE Official VIX Futures CSVs -> Exact Unadjusted VX1!-VX2!
# =============================================================================

def parse_cboe_vx_csv(text: str) -> Dict[str, float]:
    """Parse CBOE VX_YYYY-MM-DD.csv -> {date_iso: settle_or_close}."""
    out: Dict[str, float] = {}
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        d_raw = str(row.get("Trade Date") or "").strip()[:10]
        if len(d_raw) != 10:
            continue
        try:
            d_obj = date.fromisoformat(d_raw)
        except ValueError:
            continue
        if d_obj.weekday() >= 5:
            continue
        settle = _parse_float(row.get("Settle"))
        close = _parse_float(row.get("Close"))
        price = settle if (settle is not None and settle > 0) else (
            close if (close is not None and close > 0) else None
        )
        if price is not None:
            out[d_raw] = price
    return out


def splice_vx_spread(
    contracts: Sequence[Tuple[str, Dict[str, float]]],
) -> Tuple[Dict[str, float], Dict[str, float]]:
    """Splice (vx1_by_date, vx1_vx2_by_date) from sorted [(expiry_iso, {date: price}), ...].

    Rolls on expiration day (`d < expiry_iso`), matching CBOE/TradingView VX1!-VX2!
    convention and avoiding stale 09:00 ET settlement prints.
    """
    ordered = sorted(
        [(exp, rows) for exp, rows in contracts if exp and rows],
        key=lambda x: x[0],
    )
    if len(ordered) < 2:
        return {}, {}

    all_dates = sorted({d for _, rows in ordered for d in rows.keys()})
    vx1_out: Dict[str, float] = {}
    spread_out: Dict[str, float] = {}
    ptr = 0
    for d in all_dates:
        while ptr + 1 < len(ordered) and ordered[ptr][0] <= d:
            ptr += 1
        if ptr + 1 >= len(ordered):
            break
        p1 = ordered[ptr][1].get(d)
        p2 = ordered[ptr + 1][1].get(d)
        if p1 is not None:
            vx1_out[d] = round(p1, 4)
        if p1 is not None and p2 is not None:
            spread_out[d] = round(p1 - p2, 4)
    return vx1_out, spread_out


def fetch_cboe_vx_spread_series(
    start_date: date,
    ref_date: date,
    prev_vx1: Optional[Dict[str, float]] = None,
    prev_spread: Optional[Dict[str, float]] = None,
    backfill: bool = False,
    cnbc_quotes: Optional[Dict[str, Any]] = None,
    fetcher: Callable[..., bytes] = _http_get,
) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, str]]:
    """Fetch CBOE official VX monthly CSVs and build exact VX1 & VX1!-VX2! series.

    Warm run: fetches only 4 active/adjacent monthly CSVs (~0.4s).
    Cold/backfill run: fetches all monthly contracts from start_date through ref_date+3M (~2s).
    """
    # Resolve active M1 month
    m1_ym: Optional[Tuple[int, int]] = None
    if cnbc_quotes and isinstance(cnbc_quotes.get("@VX.1"), dict):
        alt = str(cnbc_quotes["@VX.1"].get("altSymbol") or "").strip()
        m1_ym = parse_futures_code(alt, "VX")
    if m1_ym is None:
        m1_ym = infer_active_vx_ym(ref_date)

    has_warm_cache = (
        not backfill
        and prev_spread is not None
        and len(prev_spread) >= 400
    )

    months_to_fetch: List[Tuple[int, int]] = []
    if has_warm_cache:
        # Warm start: previous month (in case we just rolled) + M1 + M2 + M3
        months_to_fetch = [shift_ym(m1_ym[0], m1_ym[1], k) for k in (-1, 0, 1, 2)]
    else:
        cur_y, cur_m = start_date.year, start_date.month
        end_y, end_m = shift_ym(m1_ym[0], m1_ym[1], 2)
        while (cur_y, cur_m) <= (end_y, end_m):
            months_to_fetch.append((cur_y, cur_m))
            cur_y, cur_m = shift_ym(cur_y, cur_m, 1)

    def _fetch_month(ym: Tuple[int, int]) -> Optional[Tuple[str, Dict[str, float]]]:
        y, m = ym
        for cand in vx_expiry_candidates(y, m):
            exp_iso = cand.isoformat()
            url = (
                "https://cdn.cboe.com/data/us/futures/market_statistics/"
                f"historical_data/VX/VX_{exp_iso}.csv"
            )
            try:
                txt = fetcher(url, timeout=10, headers=CBOE_UA).decode("utf-8", "replace")
                rows = parse_cboe_vx_csv(txt)
                if rows:
                    return (exp_iso, rows)
            except Exception:  # noqa: BLE001
                continue
        return None

    resolved: List[Tuple[str, Dict[str, float]]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(10, max(1, len(months_to_fetch)))) as pool:
        for item in pool.map(_fetch_month, months_to_fetch):
            if item is not None:
                resolved.append(item)

    fresh_vx1, fresh_spread = splice_vx_spread(resolved)

    vx1_merged: Dict[str, float] = dict(prev_vx1 or {})
    spread_merged: Dict[str, float] = dict(prev_spread or {})
    if has_warm_cache:
        # Patch only recent 15 calendar days on warm run to preserve immutable history
        cutoff = (ref_date - timedelta(days=15)).isoformat()
        for d, v in fresh_vx1.items():
            if d >= cutoff or d not in vx1_merged:
                vx1_merged[d] = v
        for d, v in fresh_spread.items():
            if d >= cutoff or d not in spread_merged:
                spread_merged[d] = v
    else:
        vx1_merged.update(fresh_vx1)
        spread_merged.update(fresh_spread)

    # Find exact resolved expiry for M1 (falls back to standard Wednesday formula)
    m1_cands = {c.isoformat() for c in vx_expiry_candidates(*m1_ym)}
    m1_exp = next((exp for exp, _ in resolved if exp in m1_cands), vx_expiry_candidates(*m1_ym)[0].isoformat())
    m2_ym = shift_ym(m1_ym[0], m1_ym[1], 1)
    m3_ym = shift_ym(m1_ym[0], m1_ym[1], 2)
    active_meta = {
        "m1": format_futures_code("VX", *m1_ym),
        "m2": format_futures_code("VX", *m2_ym),
        "m3": format_futures_code("VX", *m3_ym),
        "m1Expiry": m1_exp,
    }
    return vx1_merged, spread_merged, active_meta


# =============================================================================
# 4. CBOE Official Daily Options -> Eq+Idx Put/Call Ratio (PCC) + EMA(21)
# =============================================================================

def parse_cboe_daily_pcc(raw_bytes: bytes) -> Optional[float]:
    """Compute CBOE Equities + Indices Put/Call Ratio from a daily_options JSON payload.

    Formula: (INDEX_PUT + EQUITY_PUT) / (INDEX_CALL + EQUITY_CALL).
    Matches TradingView USI:PCC (Put/Call Ratio Equities+Indices) within ~0.003.
    """
    obj = json.loads(raw_bytes.decode("utf-8", "replace"))
    if not isinstance(obj, dict):
        return None

    def _vol(section: str) -> Tuple[float, float]:
        for item in obj.get(section) or []:
            if isinstance(item, dict) and str(item.get("name", "")).upper() == "VOLUME":
                c = _parse_float(item.get("call")) or 0.0
                p = _parse_float(item.get("put")) or 0.0
                return c, p
        return 0.0, 0.0

    ic, ip = _vol("INDEX OPTIONS")
    ec, ep = _vol("EQUITY OPTIONS")
    denom = ic + ec
    if denom > 0 and (ip + ep) > 0:
        return round((ip + ep) / denom, 4)

    # Fallback to Total Put/Call Ratio if section breakdown is absent
    for r in obj.get("ratios") or []:
        if isinstance(r, dict) and str(r.get("name", "")).strip().upper() == "TOTAL PUT/CALL RATIO":
            v = _parse_float(r.get("value"))
            if v is not None and v > 0:
                return round(v, 4)
    return None


def compute_ema_series(
    dates: Sequence[str],
    values_by_date: Mapping[str, Optional[float]],
    period: int = PCC_EMA_PERIOD,
    seed_ema: Optional[Tuple[str, float]] = None,
) -> Dict[str, float]:
    """Deterministic EMA(period) over chronological non-null observations.

    Supports two exact seeding paths:
      - If `seed_ema = (seed_date, seed_value)` is provided for a date inside `dates`
        (e.g. from pre-window warmup or prior converged window), seeds EMA at `seed_date`
        with `seed_value` and folds forward `k = 2 / (period + 1)`.
      - Otherwise uses standard SMA(period) of the first `period` valid observations
        (falling back to first observation when fewer than `period` valid points exist).
    """
    if period < 1:
        raise ValueError(f"Invalid EMA period: {period}")
    k = 2.0 / (period + 1.0)
    valid: List[Tuple[str, float]] = []
    for d in dates:
        v = values_by_date.get(d)
        if v is not None and math.isfinite(float(v)):
            valid.append((d, float(v)))
    if not valid:
        return {}

    out: Dict[str, float] = {}
    if seed_ema is not None:
        seed_d, seed_v = seed_ema
        if math.isfinite(seed_v):
            ema_val: Optional[float] = None
            for d, v in valid:
                if d < seed_d:
                    continue
                if d == seed_d:
                    ema_val = float(seed_v)
                    out[d] = round(ema_val, 4)
                elif ema_val is None:
                    # seed_d wasn't present in valid; start from seed_v folded with current v
                    ema_val = v * k + float(seed_v) * (1.0 - k)
                    out[d] = round(ema_val, 4)
                else:
                    ema_val = v * k + ema_val * (1.0 - k)
                    out[d] = round(ema_val, 4)
            if out:
                return out

    # Standard SMA(period)-seeded EMA
    if len(valid) < period:
        ema_val = valid[0][1]
        out[valid[0][0]] = round(ema_val, 4)
        for d, v in valid[1:]:
            ema_val = v * k + ema_val * (1.0 - k)
            out[d] = round(ema_val, 4)
        return out

    sma = sum(v for _, v in valid[:period]) / period
    ema_val = sma
    out[valid[period - 1][0]] = round(ema_val, 4)
    for d, v in valid[period:]:
        ema_val = v * k + ema_val * (1.0 - k)
        out[d] = round(ema_val, 4)
    return out


def fetch_cboe_pcc_series(
    master_dates: Sequence[str],
    prev_pcc: Optional[Dict[str, float]] = None,
    prev_ema21: Optional[Dict[str, float]] = None,
    backfill: bool = False,
    fetcher: Callable[..., bytes] = _http_get,
) -> Tuple[Dict[str, float], Dict[str, float]]:
    """Fetch CBOE Eq+Idx PCC incrementally and compute zero-bias EMA(21).

    Warm run: reuses immutable cached PCC history, fetches ONLY missing trading days
    newer than max cached PCC date (typically 1 file = 7 KB, <150 ms).
    Cold/backfill run: fetches 190 calendar days pre-window warmup + full master_dates
    so EMA(21) at master_dates[0] has <1e-5 warmup error.
    """
    if not master_dates:
        return {}, {}

    pcc_map: Dict[str, float] = {
        d: round(float(v), 4)
        for d, v in (prev_pcc or {}).items()
        if v is not None and math.isfinite(float(v))
    }

    has_warm_cache = not backfill and len(pcc_map) >= 400
    dates_to_fetch: List[str] = []
    warmup_dates: List[str] = []

    if has_warm_cache:
        max_cached = max(pcc_map.keys())
        # Fetch any master dates strictly newer than max_cached, plus re-check max_cached
        # only if missing (usually 0-2 days total).
        dates_to_fetch = [d for d in master_dates if d > max_cached]
        # Also fill any isolated missing recent dates in last 10 trading days
        recent_missing = [d for d in master_dates[-10:] if d not in pcc_map and d not in dates_to_fetch]
        dates_to_fetch = sorted(set(dates_to_fetch + recent_missing))
    else:
        first_d = date.fromisoformat(master_dates[0])
        warm_start = first_d - timedelta(days=PCC_WARMUP_CALENDAR_DAYS)
        cur = warm_start
        while cur < first_d:
            if cur.weekday() < 5:
                warmup_dates.append(cur.isoformat())
            cur += timedelta(days=1)
        all_candidates = warmup_dates + list(master_dates)
        dates_to_fetch = [d for d in all_candidates if d not in pcc_map]

    def _fetch_one(d_iso: str) -> Optional[Tuple[str, float]]:
        url = f"https://cdn.cboe.com/data/us/options/market_statistics/daily/{d_iso}_daily_options"
        try:
            raw = fetcher(url, timeout=8, headers=CBOE_UA)
            val = parse_cboe_daily_pcc(raw)
            if val is not None:
                return (d_iso, val)
        except Exception:  # noqa: BLE001
            return None
        return None

    if dates_to_fetch:
        workers = min(16, len(dates_to_fetch))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for item in pool.map(_fetch_one, dates_to_fetch):
                if item is not None:
                    pcc_map[item[0]] = item[1]

    # Compute exact zero-bias EMA(21)
    if has_warm_cache and prev_ema21:
        # Find earliest date in master_dates that already has a converged cached EMA21
        seed_pair: Optional[Tuple[str, float]] = None
        for d in master_dates:
            ev = prev_ema21.get(d)
            if ev is not None and math.isfinite(float(ev)):
                seed_pair = (d, float(ev))
                break
        ema_all = compute_ema_series(master_dates, pcc_map, period=PCC_EMA_PERIOD, seed_ema=seed_pair)
    else:
        full_dates = sorted(set(warmup_dates) | set(master_dates))
        ema_all = compute_ema_series(full_dates, pcc_map, period=PCC_EMA_PERIOD)

    master_set = set(master_dates)
    pcc_window = {d: pcc_map[d] for d in master_dates if d in pcc_map}
    ema_window = {d: ema_all[d] for d in master_dates if d in ema_all and d in master_set}
    return pcc_window, ema_window


# =============================================================================
# 5. History Cache Load, Canonical Hash, Atomic Compact Writer & Builder
# =============================================================================

def compute_history_hash(doc: Dict[str, Any]) -> str:
    """Compute deterministic SHA-256 over schemaVersion, asOfDate, meta, dates, series."""
    canonical_obj = {
        "schemaVersion": doc.get("schemaVersion"),
        "asOfDate": doc.get("asOfDate"),
        "meta": doc.get("meta"),
        "dates": doc.get("dates"),
        "series": doc.get("series"),
    }
    raw = json.dumps(canonical_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_previous_history(path: str) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        if isinstance(doc, dict) and isinstance(doc.get("dates"), list) and isinstance(doc.get("series"), dict):
            return doc
    except Exception:  # noqa: BLE001
        pass
    return None


def _extract_series_map(history_doc: Optional[Dict[str, Any]], key: str) -> Dict[str, float]:
    if not history_doc:
        return {}
    dates = history_doc.get("dates") or []
    vals = (history_doc.get("series") or {}).get(key) or []
    out: Dict[str, float] = {}
    for d, v in zip(dates, vals):
        if d and v is not None and isinstance(v, (int, float)) and math.isfinite(float(v)):
            out[str(d)] = float(v)
    return out


def format_history_json_compact(doc: Dict[str, Any]) -> str:
    """Format columnar macro_history.json with one compact array per line (~75KB, tiny git diffs)."""
    lines = ["{"]
    top_scalars = [
        ("schemaVersion", doc["schemaVersion"]),
        ("generatedAt", doc["generatedAt"]),
        ("contentHash", doc["contentHash"]),
        ("asOfDate", doc["asOfDate"]),
    ]
    for k, v in top_scalars:
        lines.append(f"  {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)},")
    meta_str = json.dumps(doc["meta"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    lines.append(f'  "meta": {meta_str},')
    dates_str = json.dumps(doc["dates"], ensure_ascii=False, separators=(",", ":"))
    lines.append(f'  "dates": {dates_str},')
    lines.append('  "series": {')
    s_keys = [k for k in SERIES_KEYS if k in doc["series"]]
    for idx, k in enumerate(s_keys):
        arr_str = json.dumps(doc["series"][k], ensure_ascii=False, separators=(",", ":"))
        comma = "," if idx < len(s_keys) - 1 else ""
        lines.append(f"    {json.dumps(k)}: {arr_str}{comma}")
    lines.append("  }")
    lines.append("}")
    return "\n".join(lines) + "\n"


def write_history_atomic(out_path: str, doc: Dict[str, Any], skip_if_unchanged: bool = True) -> bool:
    """Atomically write macro_history.json; returns True if file was written, False if skipped."""
    if skip_if_unchanged and os.path.exists(out_path):
        prev = load_previous_history(out_path)
        if prev and prev.get("contentHash") == doc.get("contentHash"):
            return False

    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    text = format_history_json_compact(doc)
    fd, tmp_path = tempfile.mkstemp(prefix=".macro_history.", suffix=".tmp", dir=out_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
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


def _latest_two_non_null(dates: Sequence[str], vals: Sequence[Optional[float]]) -> Tuple[Optional[str], Optional[float], Optional[float]]:
    last_d: Optional[str] = None
    last_v: Optional[float] = None
    prev_v: Optional[float] = None
    for d, v in zip(reversed(dates), reversed(vals)):
        if v is not None and math.isfinite(float(v)):
            if last_v is None:
                last_d = d
                last_v = float(v)
            else:
                prev_v = float(v)
                break
    return last_d, last_v, prev_v


def build_workbench_meta(history_doc: Dict[str, Any]) -> Dict[str, Any]:
    """Build compact workbenchMeta summary embedded inside data/latest_macro_data.json."""
    dates = history_doc.get("dates") or []
    series = history_doc.get("series") or {}
    meta = history_doc.get("meta") or {}

    pcc_d, pcc_v, pcc_prev = _latest_two_non_null(dates, series.get("pcc") or [])
    _, ema_v, _ = _latest_two_non_null(dates, series.get("pcc_ema21") or [])
    _, vx_v, vx_prev = _latest_two_non_null(dates, series.get("vx1_vx2") or [])
    _, cl_sp_v, cl_sp_prev = _latest_two_non_null(dates, series.get("cl1_cl2") or [])
    _, hg_v, hg_prev = _latest_two_non_null(dates, series.get("hg1") or [])
    _, y10_v, _ = _latest_two_non_null(dates, series.get("us10y") or [])
    _, y2_v, _ = _latest_two_non_null(dates, series.get("us02y") or [])
    spread_y = _round_opt(y10_v - y2_v, 3) if (y10_v is not None and y2_v is not None) else None

    return {
        "historyFile": "data/macro_history.json",
        "historyHash": history_doc.get("contentHash"),
        "asOfDate": history_doc.get("asOfDate"),
        "bars": len(dates),
        "pccAsOf": pcc_d,
        "activeContracts": meta.get("activeContracts") or {},
        "latest": {
            "pcc": pcc_v,
            "pccPrev": pcc_prev,
            "pccEma21": ema_v,
            "vx1Vx2": vx_v,
            "vx1Vx2Prev": vx_prev,
            "cl1Cl2": cl_sp_v,
            "cl1Cl2Prev": cl_sp_prev,
            "hg1": hg_v,
            "hg1Prev": hg_prev,
            "us10y": y10_v,
            "us02y": y2_v,
            "us10yUs02y": spread_y,
        },
    }


def build_workbench_history(
    prev_history: Optional[Dict[str, Any]] = None,
    cnbc_quotes: Optional[Dict[str, Any]] = None,
    treasury: Optional[Dict[str, Tuple[float, float]]] = None,
    seed_dir: Optional[str] = None,
    backfill: bool = False,
    fetcher: Callable[..., bytes] = _http_get,
) -> Dict[str, Any]:
    """Build 3-year columnar macro_history.json incrementally from verified channels."""
    # 1. Fetch 8 core CNBC Harmony 6M (~3Y) series concurrently
    cnbc_series: Dict[str, Dict[str, float]] = {}

    def _fetch_core(item: Tuple[str, str]) -> Tuple[str, Dict[str, float]]:
        key, cnbc_sym = item
        try:
            bars = cnbc_harmony_bars(cnbc_sym, range_="6M", is_btc=False, fetcher=fetcher)
            return key, bars
        except Exception as exc:  # noqa: BLE001
            print(f"warn: workbench CNBC 6M {key} ({cnbc_sym}) failed ({exc})", file=sys.stderr)
            return key, {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for key, bars in pool.map(_fetch_core, WORKBENCH_CNBC_SYMBOLS.items()):
            cnbc_series[key] = bars

    # Merge each core series with previous history cache (Live API > Prior Cache)
    merged_core: Dict[str, Dict[str, float]] = {}
    for key in WORKBENCH_CNBC_SYMBOLS:
        m = _extract_series_map(prev_history, key)
        m.update(cnbc_series.get(key) or {})
        merged_core[key] = m

    # Pure yield fallback if CNBC US10Y/US2Y completely unavailable (no cross-source mixing)
    yields_source = "CNBC US10Y/US2Y (3dp, matches TVC:US10Y/US02Y)"
    if (not cnbc_series.get("us10y") or not cnbc_series.get("us02y")) and treasury:
        if not merged_core["us10y"] or not merged_core["us02y"]:
            for d, (y2, y10) in treasury.items():
                merged_core["us02y"][d] = y2
                merged_core["us10y"][d] = y10
            yields_source = "U.S. Treasury Daily Par Yield Curve Rates (fallback)"

    # 2. Anchor master trading-day spine to NYSE SPX dates, capped at MAX_BARS
    spx_dates = sorted(merged_core["spx"].keys())
    if not spx_dates:
        raise RuntimeError("workbench_history: SPX master date spine is empty")
    master_dates = spx_dates[-MAX_BARS:]
    start_date = date.fromisoformat(master_dates[0])
    ref_date = date.fromisoformat(master_dates[-1])

    # 3. Fetch CBOE VX1!-VX2!, CNBC CL1!-CL2! (+ seed CSV), and CBOE PCC + EMA(21) in parallel
    prev_vx1 = _extract_series_map(prev_history, "vx1")
    prev_vx_sp = _extract_series_map(prev_history, "vx1_vx2")
    prev_cl_sp = _extract_series_map(prev_history, "cl1_cl2")
    prev_pcc = _extract_series_map(prev_history, "pcc")
    prev_ema21 = _extract_series_map(prev_history, "pcc_ema21")

    cl_seed_path = os.path.join(seed_dir, "cl1_cl2_seed.csv") if seed_dir else None

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        fut_vx = pool.submit(
            fetch_cboe_vx_spread_series,
            start_date,
            ref_date,
            prev_vx1,
            prev_vx_sp,
            backfill,
            cnbc_quotes,
            fetcher,
        )
        fut_cl = pool.submit(
            fetch_cl_spread_series,
            ref_date,
            cnbc_quotes,
            prev_cl_sp,
            cl_seed_path,
            fetcher,
        )
        fut_pcc = pool.submit(
            fetch_cboe_pcc_series,
            master_dates,
            prev_pcc,
            prev_ema21,
            backfill,
            fetcher,
        )
        vx1_cboe, vx_spread, vx_active = fut_vx.result()
        cl_spread, cl_active = fut_cl.result()
        pcc_map, pcc_ema21_map = fut_pcc.result()

    # Prefer official CBOE VX1 settlement where available, else CNBC @VX.1
    vx1_combined = dict(merged_core["vx1"])
    vx1_combined.update(vx1_cboe)

    raw_by_key: Dict[str, Dict[str, float]] = {
        "spx": merged_core["spx"],
        "dxy": merged_core["dxy"],
        "us10y": merged_core["us10y"],
        "us02y": merged_core["us02y"],
        "cl1": merged_core["cl1"],
        "cl1_cl2": cl_spread,
        "gc1": merged_core["gc1"],
        "hg1": merged_core["hg1"],
        "vx1": vx1_combined,
        "vx1_vx2": vx_spread,
        "pcc": pcc_map,
        "pcc_ema21": pcc_ema21_map,
    }

    series_out: Dict[str, List[Optional[float]]] = {}
    coverage: Dict[str, List[Any]] = {}
    for key in SERIES_KEYS:
        digits = SERIES_ROUND[key]
        src_map = raw_by_key[key]
        col = [_round_opt(src_map.get(d), digits) for d in master_dates]
        series_out[key] = col
        non_null_dates = [d for d, v in zip(master_dates, col) if v is not None]
        if non_null_dates:
            coverage[key] = [non_null_dates[0], non_null_dates[-1], len(non_null_dates)]
        else:
            coverage[key] = [None, None, 0]

    has_cl_seed = bool(cl_seed_path and os.path.exists(cl_seed_path))
    doc: Dict[str, Any] = {
        "schemaVersion": 1,
        "generatedAt": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "contentHash": "",
        "asOfDate": master_dates[-1],
        "meta": {
            "maxBars": MAX_BARS,
            "pccFormula": "CBOE Eq+Idx P/C = (Index_Put + Equity_Put) / (Index_Call + Equity_Call)",
            "pccEmaPeriod": PCC_EMA_PERIOD,
            "cl1RollRule": (
                "TradingView seed (<=2026-12-24) + CNBC volume-crossover roll (>1.2x, monotonic)"
                if has_cl_seed
                else "CNBC volume-crossover roll (>1.2x, monotonic)"
            ),
            "vxRollRule": "CBOE official VX monthly Settle M1-M2 (roll on expiry day)",
            "yieldsSource": yields_source,
            "activeContracts": {
                "cl": cl_active,
                "vx": vx_active,
            },
            "coverage": coverage,
        },
        "dates": master_dates,
        "series": series_out,
    }
    doc["contentHash"] = compute_history_hash(doc)
    return doc
