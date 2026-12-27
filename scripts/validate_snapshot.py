#!/usr/bin/env python3
"""
Standalone fail-closed snapshot validator for Daily Macro Dashboard (Python 3.12 stdlib only).

Validates both:
  - data/latest_macro_data.json (schemaVersion 2)
  - data/macro_history.json     (schemaVersion 1, 3-year 12-series columnar store)

Checks:
  1. Schema & column-length parity (all 12 series len == len(dates) >= 500)
  2. Strict ascending ISO-8601 dates, zero weekends, zero NaN/Inf
  3. contentHash integrity for both files
  4. Domain bounds & single-day jump bounds
  5. Cross-file parity between latest_macro_data.json and final non-null macro_history.json rows
  6. Rolling-window regression guard against optional previous history (--prev-history)
  7. Idempotent unchanged detection (--prev-latest / --prev-history -> exit code 3)

Exit codes:
  0: Valid (and changed, or no previous comparison requested)
  1: Validation failed (fail-closed)
  3: Valid AND unchanged vs previous snapshots
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_LATEST = BASE_DIR / "data" / "latest_macro_data.json"
DEFAULT_HISTORY = BASE_DIR / "data" / "macro_history.json"
DEFAULT_HTML = BASE_DIR / "index.html"

REQUIRED_SERIES_KEYS = (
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

DOMAIN_BOUNDS = {
    "spx": (1000.0, 25000.0),
    "dxy": (60.0, 150.0),
    "us10y": (0.0, 15.0),
    "us02y": (0.0, 15.0),
    "cl1": (5.0, 300.0),
    "cl1_cl2": (-25.0, 25.0),
    "gc1": (800.0, 15000.0),
    "hg1": (1.0, 20.0),
    "vx1": (5.0, 150.0),
    "vx1_vx2": (-30.0, 30.0),
    "pcc": (0.15, 2.8),
    "pcc_ema21": (0.2, 2.5),
}

# Max plausible 1-day percentage jump for price-like series
MAX_DAILY_PCT_JUMP = {
    "spx": 0.25,
    "dxy": 0.12,
    "cl1": 0.50,
    "gc1": 0.25,
    "hg1": 0.30,
    "vx1": 1.20,
}

# Max plausible 1-day absolute jump for spread/yield series
MAX_DAILY_ABS_JUMP = {
    "us10y": 1.5,
    "us02y": 1.5,
    "cl1_cl2": 12.0,
    "vx1_vx2": 15.0,
}


def _is_finite(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def compute_latest_hash(doc: Dict[str, Any]) -> str:
    clone = {
        k: v for k, v in doc.items()
        if k not in ("fetchedAt", "contentHash") and not str(k).startswith("_")
    }
    raw = json.dumps(clone, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_history_hash(doc: Dict[str, Any]) -> str:
    canonical = {
        "schemaVersion": doc.get("schemaVersion"),
        "asOfDate": doc.get("asOfDate"),
        "meta": doc.get("meta"),
        "dates": doc.get("dates"),
        "series": doc.get("series"),
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _last_non_null(vals: Sequence[Any]) -> Optional[float]:
    for v in reversed(vals):
        if _is_finite(v):
            return float(v)
    return None


def validate_latest(doc: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    if not isinstance(doc, dict):
        return ["latest_macro_data root must be a JSON object"]

    if doc.get("schemaVersion") != 2:
        errors.append(f"latest schemaVersion expected 2, got {doc.get('schemaVersion')!r}")

    for k in ("fetchedAt", "dataAsOf", "marketAsOfDate", "macro", "signals", "liquidity"):
        if k not in doc:
            errors.append(f"latest missing required key: {k}")

    macro = doc.get("macro")
    if not isinstance(macro, list) or len(macro) < 8:
        errors.append(f"latest.macro must contain >=8 indicators, got {type(macro).__name__}")
    else:
        for idx, m in enumerate(macro):
            if not isinstance(m, dict) or not m.get("symbol"):
                errors.append(f"latest.macro[{idx}] invalid object")
                continue
            if not _is_finite(m.get("price")):
                errors.append(f"latest.macro[{m['symbol']}].price not finite: {m.get('price')!r}")

    liq = doc.get("liquidity")
    if not isinstance(liq, dict):
        errors.append("latest.liquidity is null or invalid")
    else:
        cont = liq.get("continuity") or {}
        if cont.get("ok") is False:
            errors.append(f"latest.liquidity continuity failed (maxGapDays={cont.get('maxGapDays')})")

    declared = doc.get("contentHash")
    if declared is not None:
        if not isinstance(declared, str) or len(declared) != 64:
            errors.append(f"latest.contentHash invalid format: {declared!r}")
        else:
            expected = compute_latest_hash(doc)
            if declared != expected:
                errors.append(f"latest.contentHash mismatch: {declared[:12]} != {expected[:12]}")

    return errors


def validate_history(
    hist: Dict[str, Any],
    latest: Optional[Dict[str, Any]] = None,
    prev_hist: Optional[Dict[str, Any]] = None,
    min_bars: int = 500,
) -> List[str]:
    errors: List[str] = []
    if not isinstance(hist, dict):
        return ["macro_history root must be a JSON object"]

    if hist.get("schemaVersion") != 1:
        errors.append(f"history schemaVersion expected 1, got {hist.get('schemaVersion')!r}")

    dates = hist.get("dates")
    series = hist.get("series")
    if not isinstance(dates, list) or len(dates) < min_bars:
        errors.append(f"history.dates must be list with >= {min_bars} rows, got {len(dates) if isinstance(dates, list) else type(dates).__name__}")
        return errors
    if not isinstance(series, dict):
        errors.append("history.series must be an object")
        return errors

    # 1. Date monotonicity & no weekends
    prev_d: Optional[dt.date] = None
    for idx, d_raw in enumerate(dates):
        try:
            d_obj = dt.date.fromisoformat(str(d_raw))
        except ValueError:
            errors.append(f"history.dates[{idx}] invalid ISO date: {d_raw!r}")
            continue
        if d_obj.weekday() >= 5:
            errors.append(f"history.dates[{idx}] is weekend: {d_raw}")
        if prev_d is not None and d_obj <= prev_d:
            errors.append(f"history.dates not strictly ascending at {idx}: {prev_d} -> {d_obj}")
        prev_d = d_obj

    if hist.get("asOfDate") != dates[-1]:
        errors.append(f"history.asOfDate {hist.get('asOfDate')!r} != dates[-1] {dates[-1]!r}")

    # 2. Content hash integrity
    declared = hist.get("contentHash")
    if not isinstance(declared, str) or len(declared) != 64:
        errors.append(f"history.contentHash invalid format: {declared!r}")
    else:
        expected = compute_history_hash(hist)
        if declared != expected:
            errors.append(f"history.contentHash mismatch: {declared[:12]} != {expected[:12]}")

    # 3. Column length parity, finite numbers, domain & jump bounds
    n = len(dates)
    for k in REQUIRED_SERIES_KEYS:
        if k not in series:
            errors.append(f"history.series missing required column: {k}")
            continue
        col = series[k]
        if not isinstance(col, list) or len(col) != n:
            errors.append(f"history.series.{k} length {len(col) if isinstance(col, list) else type(col).__name__} != {n}")
            continue

        lo, hi = DOMAIN_BOUNDS[k]
        pct_lim = MAX_DAILY_PCT_JUMP.get(k)
        abs_lim = MAX_DAILY_ABS_JUMP.get(k)
        prev_val: Optional[float] = None
        non_null = 0
        for idx, v in enumerate(col):
            if v is None:
                continue
            if not _is_finite(v):
                errors.append(f"history.series.{k}[{idx}] ({dates[idx]}) non-finite: {v!r}")
                continue
            fv = float(v)
            non_null += 1
            if fv < lo or fv > hi:
                errors.append(f"history.series.{k}[{idx}] ({dates[idx]})={fv} outside [{lo}, {hi}]")
            if prev_val is not None:
                if pct_lim is not None and prev_val > 0 and abs(fv - prev_val) / prev_val > pct_lim:
                    errors.append(
                        f"history.series.{k}[{idx}] ({dates[idx]}) 1-day jump {prev_val}->{fv} exceeds {pct_lim:.0%}"
                    )
                if abs_lim is not None and abs(fv - prev_val) > abs_lim:
                    errors.append(
                        f"history.series.{k}[{idx}] ({dates[idx]}) 1-day jump {prev_val}->{fv} exceeds {abs_lim}"
                    )
            prev_val = fv

        if non_null < 60:
            errors.append(f"history.series.{k} has only {non_null} non-null observations (<60)")

    # 4. activeContracts metadata check
    ac = (hist.get("meta") or {}).get("activeContracts") or {}
    for root in ("cl", "vx"):
        block = ac.get(root)
        if not isinstance(block, dict) or not all(block.get(f) for f in ("m1", "m2", "m3", "m1Expiry")):
            errors.append(f"history.meta.activeContracts.{root} incomplete: {block!r}")

    # 5. Cross-file parity with latest_macro_data.json
    if isinstance(latest, dict):
        by_sym = {m["symbol"]: m for m in (latest.get("macro") or []) if isinstance(m, dict) and m.get("symbol")}
        parity_pairs = [
            ("^GSPC", "spx", 0.01),
            ("DX-Y.NYB", "dxy", 0.01),
            ("CL=F", "cl1", 0.03),
            ("GC=F", "gc1", 0.02),
            ("^TNX", "us10y", 0.05),
        ]
        for sym, col_k, rel_tol in parity_pairs:
            m = by_sym.get(sym)
            col = series.get(col_k)
            if m and not m.get("stale") and isinstance(col, list):
                last_h = _last_non_null(col)
                p_latest = m.get("price")
                if last_h is not None and _is_finite(p_latest) and abs(last_h) > 0:
                    # Only enforce tight parity when latest date matches history asOfDate
                    if m.get("asOfDate") == hist.get("asOfDate"):
                        p_val = float(p_latest)  # type: ignore[arg-type]
                        rel = abs(p_val - last_h) / abs(last_h)
                        if rel > rel_tol:
                            errors.append(
                                f"Cross-file parity mismatch {sym} vs {col_k}: "
                                f"latest={p_latest} vs history={last_h} (rel={rel:.3%})"
                            )

        wm = latest.get("workbenchMeta")
        if isinstance(wm, dict) and wm.get("historyHash") and wm.get("historyHash") != hist.get("contentHash"):
            errors.append(
                f"latest.workbenchMeta.historyHash ({str(wm.get('historyHash'))[:12]}) != "
                f"history.contentHash ({str(hist.get('contentHash'))[:12]})"
            )

    # 6. Rolling-window regression check against previous history
    if isinstance(prev_hist, dict) and isinstance(prev_hist.get("dates"), list) and prev_hist["dates"]:
        prev_dates = prev_hist["dates"]
        if dates[-1] < prev_dates[-1]:
            errors.append(f"history regressed asOfDate: {dates[-1]} < prev {prev_dates[-1]}")
        cur_idx = {d: i for i, d in enumerate(dates)}
        prev_series = prev_hist.get("series") or {}
        for k in REQUIRED_SERIES_KEYS:
            p_col = prev_series.get(k)
            c_col = series.get(k)
            if not isinstance(p_col, list) or not isinstance(c_col, list):
                continue
            lost = 0
            for pi, pd in enumerate(prev_dates):
                ci = cur_idx.get(pd)
                if ci is None:
                    continue
                if pi < len(p_col) and p_col[pi] is not None and c_col[ci] is None:
                    lost += 1
            if lost > 0:
                errors.append(f"history.series.{k} lost {lost} previously non-null overlap observations")

    return errors


def validate_embedded_html(
    html_path: Path,
    latest_doc: Dict[str, Any],
    hist_doc: Dict[str, Any],
) -> List[str]:
    if not html_path.exists():
        return []
    text = html_path.read_text(encoding="utf-8")
    start_tag = "/* __EMBEDDED_DATA_START__ */"
    end_tag = "/* __EMBEDDED_DATA_END__ */"
    if start_tag not in text or end_tag not in text:
        return []
    block = text[text.index(start_tag) + len(start_tag):text.index(end_tag)]
    errors: List[str] = []
    m_lat = re.search(r"window\.__EMBEDDED_MACRO_DATA__\s*=\s*(\{.*?\});", block, re.S)
    m_his = re.search(r"window\.__EMBEDDED_MACRO_HISTORY__\s*=\s*(\{.*?\});", block, re.S)
    if not m_lat:
        errors.append(f"{html_path.name}: embedded __EMBEDDED_MACRO_DATA__ is null or missing")
    else:
        try:
            emb_lat = json.loads(m_lat.group(1).replace("<\\/", "</"))
            if emb_lat.get("contentHash") != latest_doc.get("contentHash"):
                errors.append(f"{html_path.name}: embedded latest contentHash mismatch")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{html_path.name}: invalid embedded latest JSON: {exc}")
    if not m_his:
        errors.append(f"{html_path.name}: embedded __EMBEDDED_MACRO_HISTORY__ is null or missing")
    else:
        try:
            emb_his = json.loads(m_his.group(1).replace("<\\/", "</"))
            if emb_his.get("contentHash") != hist_doc.get("contentHash"):
                errors.append(f"{html_path.name}: embedded history contentHash mismatch")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{html_path.name}: invalid embedded history JSON: {exc}")
    return errors


def _write_github_output(path: Optional[Path], pairs: Dict[str, str]) -> None:
    if not path:
        return
    with path.open("a", encoding="utf-8") as f:
        for k, v in pairs.items():
            f.write(f"{k}={v}\n")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Validate Daily Macro Dashboard snapshots")
    parser.add_argument("--latest", type=Path, default=DEFAULT_LATEST)
    parser.add_argument("--history", type=Path, default=DEFAULT_HISTORY)
    parser.add_argument("--html", type=Path, default=DEFAULT_HTML)
    parser.add_argument("--skip-html", action="store_true")
    parser.add_argument("--prev-latest", type=Path, default=None)
    parser.add_argument("--prev-history", type=Path, default=None)
    parser.add_argument("--min-bars", type=int, default=500)
    parser.add_argument("--github-output", type=Path, default=None)
    args = parser.parse_args(argv)

    if not args.latest.exists():
        print(f"ERROR: Missing latest snapshot: {args.latest}", file=sys.stderr)
        return 1
    if not args.history.exists():
        print(f"ERROR: Missing history snapshot: {args.history}", file=sys.stderr)
        return 1

    try:
        latest_doc = json.loads(args.latest.read_text(encoding="utf-8"))
        hist_doc = json.loads(args.history.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: Failed to parse snapshot JSON: {exc}", file=sys.stderr)
        return 1

    prev_latest_doc = None
    prev_hist_doc = None
    if args.prev_latest and args.prev_latest.exists():
        try:
            prev_latest_doc = json.loads(args.prev_latest.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            prev_latest_doc = None
    if args.prev_history and args.prev_history.exists():
        try:
            prev_hist_doc = json.loads(args.prev_history.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            prev_hist_doc = None

    errors = validate_latest(latest_doc) + validate_history(
        hist_doc,
        latest=latest_doc,
        prev_hist=prev_hist_doc,
        min_bars=args.min_bars,
    )
    if not args.skip_html and args.html is not None:
        errors.extend(validate_embedded_html(args.html, latest_doc, hist_doc))
    if errors:
        print(f"VALIDATION FAILED ({len(errors)} errors):", file=sys.stderr)
        for err in errors[:30]:
            print(f"  - {err}", file=sys.stderr)
        return 1

    cur_latest_hash = latest_doc.get("contentHash") or compute_latest_hash(latest_doc)
    cur_hist_hash = hist_doc.get("contentHash") or compute_history_hash(hist_doc)
    print(
        f"VALIDATION OK: latest={cur_latest_hash[:12]} "
        f"history={cur_hist_hash[:12]} (bars={len(hist_doc['dates'])}, asOf={hist_doc['asOfDate']})"
    )

    if args.prev_latest is not None or args.prev_history is not None:
        prev_lh = (prev_latest_doc.get("contentHash") or compute_latest_hash(prev_latest_doc)) if isinstance(prev_latest_doc, dict) else None
        prev_hh = (prev_hist_doc.get("contentHash") or compute_history_hash(prev_hist_doc)) if isinstance(prev_hist_doc, dict) else None
        unchanged = (prev_lh == cur_latest_hash) and (prev_hh == cur_hist_hash)
        _write_github_output(
            args.github_output,
            {
                "changed": "false" if unchanged else "true",
                "latest_hash": cur_latest_hash,
                "history_hash": cur_hist_hash,
            },
        )
        if unchanged:
            print("UNCHANGED: both latest and history contentHash match previous snapshots")
            return 3
        print("CHANGED: snapshot contentHash updated")
        return 0

    _write_github_output(
        args.github_output,
        {"changed": "true", "latest_hash": cur_latest_hash, "history_hash": cur_hist_hash},
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
