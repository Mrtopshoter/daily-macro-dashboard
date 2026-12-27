#!/usr/bin/env python3
"""Offline stdlib unittest suite for workbench_history.py and scripts/validate_snapshot.py."""

import io
import json
import math
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
SCRIPTS_DIR = os.path.join(ROOT_DIR, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import workbench_history as wh  # noqa: E402
from scripts import validate_snapshot as vs  # noqa: E402


def _weekdays(start_iso: str, count: int):
    cur = date.fromisoformat(start_iso)
    out = []
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


class TestFuturesCalendarAndSymbols(unittest.TestCase):
    def test_futures_code_roundtrip_and_shift(self):
        self.assertEqual(wh.format_futures_code("CL", 2027, 2), "CLG27")
        self.assertEqual(wh.format_futures_code("VX", 2027, 1), "VXF27")
        self.assertEqual(wh.parse_futures_code("CLG27", "CL"), (2027, 2))
        self.assertEqual(wh.parse_futures_code("CLG2027", "CL"), (2027, 2))
        self.assertIsNone(wh.parse_futures_code("VXG27", "CL"))
        self.assertEqual(wh.shift_ym(2026, 12, 1), (2027, 1))
        self.assertEqual(wh.shift_ym(2027, 1, -1), (2026, 12))

    def test_vx_expiry_candidates_standard_and_holiday_shift(self):
        # Jan 2027 VX expires Wed 2027-01-20; Feb 2027 expires Wed 2027-02-17
        self.assertEqual(wh.vx_expiry_candidates(2027, 1)[0], date(2027, 1, 20))
        self.assertEqual(wh.vx_expiry_candidates(2027, 2)[0], date(2027, 2, 17))
        # June 2024 Juneteenth (Wed 2024-06-19) shifted to Tue 2024-06-18 as 2nd candidate
        cands = wh.vx_expiry_candidates(2024, 6)
        self.assertEqual(cands, [date(2024, 6, 19), date(2024, 6, 18)])

    def test_nymex_cl_expiry_feb_2027(self):
        # Feb 2027 delivery -> Jan 25, 2027 is Monday -> 3 business days prior is Wed Jan 20, 2027
        self.assertEqual(wh.nymex_cl_expiry(2027, 2), date(2027, 1, 20))


class TestSpreadSplicing(unittest.TestCase):
    def test_splice_vx_spread_exact_roll_on_expiry_day(self):
        c_dec = ("2026-12-16", {"2026-12-15": 24.00, "2026-12-16": 24.58})
        c_jan = ("2027-01-20", {"2026-12-15": 19.50, "2026-12-16": 19.10, "2026-12-24": 18.5566})
        c_feb = ("2027-02-17", {"2026-12-15": 20.10, "2026-12-16": 20.00, "2026-12-24": 19.5977})

        vx1, spread = wh.splice_vx_spread([c_jan, c_dec, c_feb])  # unsorted input
        # Before Dec expiry: M1=Dec, M2=Jan
        self.assertAlmostEqual(vx1["2026-12-15"], 24.00, places=4)
        self.assertAlmostEqual(spread["2026-12-15"], 4.50, places=4)
        # On Dec expiry day (2026-12-16): rolled to M1=Jan, M2=Feb (ignores stale Dec print)
        self.assertAlmostEqual(vx1["2026-12-16"], 19.10, places=4)
        self.assertAlmostEqual(spread["2026-12-16"], -0.90, places=4)
        # 2026-12-24 exact CBOE settle check
        self.assertAlmostEqual(spread["2026-12-24"], -1.0411, places=4)

    def test_splice_cl_spread_monotonic_volume_roll_no_oscillation(self):
        # Exact Dec 2026 roll data verified against TradingView CL1!-CL2!
        bars = {
            "CLF27": {
                "2026-12-16": (78.34, 171567),
                "2026-12-17": (81.51, 78113),
                "2026-12-18": (81.25, 56622),
                "2026-12-21": (81.94, 23195),
            },
            "CLG27": {
                "2026-12-16": (77.94, 150811),
                "2026-12-17": (80.91, 213009),
                "2026-12-18": (80.69, 178867),
                "2026-12-21": (81.67, 181929),
                "2026-12-22": (84.34, 211754),
                "2026-12-23": (81.29, 195000),
                "2026-12-24": (80.93, 82720),
            },
            "CLH27": {
                "2026-12-16": (77.41, 90000),
                "2026-12-17": (80.15, 110000),
                "2026-12-18": (79.91, 100000),
                "2026-12-21": (80.92, 95000),
                "2026-12-22": (83.20, 105000),
                "2026-12-23": (80.45, 98000),
                "2026-12-24": (80.03, 45000),
            },
        }
        sp = wh.splice_cl_spread_volume_roll(["CLF27", "CLG27", "CLH27"], bars)
        self.assertAlmostEqual(sp["2026-12-16"], 0.40, places=4)  # F - G (Vol F > Vol G)
        self.assertAlmostEqual(sp["2026-12-17"], 0.76, places=4)  # Rolled to G - H
        self.assertAlmostEqual(sp["2026-12-18"], 0.78, places=4)
        self.assertAlmostEqual(sp["2026-12-21"], 0.75, places=4)
        self.assertAlmostEqual(sp["2026-12-22"], 1.14, places=4)
        self.assertAlmostEqual(sp["2026-12-23"], 0.84, places=4)
        self.assertAlmostEqual(sp["2026-12-24"], 0.90, places=4)

        # Flat-curve & reverse-volume oscillation guard: once rolled on 12-17, must NEVER roll back
        bars["CLF27"]["2026-12-18"] = (81.25, 999999)  # fake volume bounce on expiring contract
        sp2 = wh.splice_cl_spread_volume_roll(["CLF27", "CLG27", "CLH27"], bars)
        self.assertAlmostEqual(sp2["2026-12-18"], 0.78, places=4)

    def test_seed_csv_loader_and_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            seed_path = os.path.join(tmp, "cl1_cl2_seed.csv")
            with open(seed_path, "w", encoding="utf-8") as f:
                f.write("time,close\n")
                f.write("2026-12-22,1.14\n")
                f.write("2026-12-23,0.84\n")
                f.write("2026-12-24,0.90\n")
                f.write("2026-12-26,9.99\n")  # Saturday -> filtered
                f.write("bad-date,1.0\n")

            loaded = wh.load_seed_csv(seed_path)
            self.assertEqual(loaded, {"2026-12-22": 1.14, "2026-12-23": 0.84, "2026-12-24": 0.9})


class TestPccAndEma21(unittest.TestCase):
    def test_parse_cboe_daily_pcc_exact_eq_idx_formula(self):
        sample = {
            "INDEX OPTIONS": [{"name": "VOLUME", "call": 2446691, "put": 1822211}],
            "EQUITY OPTIONS": [{"name": "VOLUME", "call": 1741844, "put": 774601}],
            "ratios": [{"name": "TOTAL PUT/CALL RATIO", "value": "0.61"}],
        }
        val = wh.parse_cboe_daily_pcc(json.dumps(sample).encode("utf-8"))
        assert val is not None
        self.assertAlmostEqual(val, 0.6200, places=4)

    def test_ema21_warm_seed_matches_full_reference_with_zero_drift(self):
        dates = _weekdays("2024-01-02", 250)
        vals = {d: round(0.75 + 0.15 * math.sin(i * 0.17) + 0.05 * math.cos(i * 0.07), 4) for i, d in enumerate(dates)}

        full_ema = wh.compute_ema_series(dates, vals, period=21)
        # Simulate warm window shifted right by 100 bars, seeded from full_ema at dates[100]
        win_dates = dates[100:]
        seed = (win_dates[0], full_ema[win_dates[0]])
        warm_ema = wh.compute_ema_series(win_dates, vals, period=21, seed_ema=seed)

        for d in win_dates:
            self.assertIn(d, warm_ema)
            self.assertAlmostEqual(warm_ema[d], full_ema[d], places=3)
        self.assertAlmostEqual(warm_ema[win_dates[-1]], full_ema[win_dates[-1]], places=4)


class TestSnapshotValidatorAndIdempotency(unittest.TestCase):
    def _make_valid_pair(self, n=520):
        dates = _weekdays("2024-11-01", n)
        series = {
            "spx": [round(6000.0 + i * 2.0, 2) for i in range(n)],
            "dxy": [round(104.0 + (i % 10) * 0.1, 3) for i in range(n)],
            "us10y": [round(4.5 + (i % 5) * 0.02, 3) for i in range(n)],
            "us02y": [round(4.2 + (i % 5) * 0.02, 3) for i in range(n)],
            "cl1": [round(75.0 + (i % 7) * 0.4, 2) for i in range(n)],
            "cl1_cl2": [round(0.4 + (i % 6) * 0.05, 4) for i in range(n)],
            "gc1": [round(3200.0 + i * 0.5, 2) for i in range(n)],
            "hg1": [round(4.8 + (i % 5) * 0.03, 4) for i in range(n)],
            "vx1": [round(18.0 + (i % 4) * 0.2, 4) for i in range(n)],
            "vx1_vx2": [round(-0.8 + (i % 5) * 0.25, 4) for i in range(n)],
            "pcc": [round(0.75 + (i % 6) * 0.03, 4) for i in range(n)],
            "pcc_ema21": [round(0.80 + (i % 3) * 0.01, 4) for i in range(n)],
        }
        hist = {
            "schemaVersion": 1,
            "generatedAt": "2026-12-27T00:00:00+00:00",
            "contentHash": "",
            "asOfDate": dates[-1],
            "meta": {
                "maxBars": 780,
                "activeContracts": {
                    "cl": {"m1": "CLG27", "m2": "CLH27", "m3": "CLJ27", "m1Expiry": "2027-01-20"},
                    "vx": {"m1": "VXF27", "m2": "VXG27", "m3": "VXH27", "m1Expiry": "2027-01-20"},
                },
            },
            "dates": dates,
            "series": series,
        }
        hist["contentHash"] = wh.compute_history_hash(hist)

        latest = {
            "schemaVersion": 2,
            "fetchedAt": "2026-12-27T00:00:00+00:00",
            "dataAsOf": dates[-1] + "T21:00:00+00:00",
            "marketAsOfDate": dates[-1],
            "macro": [
                {"symbol": "^GSPC", "price": series["spx"][-1], "asOfDate": dates[-1], "stale": False},
                {"symbol": "DX-Y.NYB", "price": series["dxy"][-1], "asOfDate": dates[-1], "stale": False},
                {"symbol": "BTC-USD", "price": 50000.0, "asOfDate": dates[-1], "stale": False},
                {"symbol": "CL=F", "price": series["cl1"][-1], "asOfDate": dates[-1], "stale": False},
                {"symbol": "GC=F", "price": series["gc1"][-1], "asOfDate": dates[-1], "stale": False},
                {"symbol": "^TNX", "price": series["us10y"][-1], "asOfDate": dates[-1], "stale": False},
                {"symbol": "^VIX", "price": 15.0, "asOfDate": dates[-1], "stale": False},
                {"symbol": "HYG", "price": 76.0, "asOfDate": dates[-1], "stale": False},
            ],
            "signals": [],
            "liquidity": {"continuity": {"ok": True, "maxGapDays": 3}},
            "workbenchMeta": wh.build_workbench_meta(hist),
        }
        latest["contentHash"] = vs.compute_latest_hash(latest)
        return latest, hist

    def test_valid_pair_passes_and_unchanged_exits_3(self):
        latest, hist = self._make_valid_pair()
        self.assertEqual(vs.validate_latest(latest), [])
        self.assertEqual(vs.validate_history(hist, latest=latest, prev_hist=hist), [])

        with tempfile.TemporaryDirectory() as tmp:
            p_lat = Path(tmp) / "latest.json"
            p_his = Path(tmp) / "history.json"
            p_lat.write_text(json.dumps(latest), encoding="utf-8")
            self.assertTrue(wh.write_history_atomic(str(p_his), hist, skip_if_unchanged=True))
            # Second identical write must be skipped cleanly
            self.assertFalse(wh.write_history_atomic(str(p_his), hist, skip_if_unchanged=True))

            with mock.patch.object(sys, "stdout", new=io.StringIO()):
                rc = vs.main([
                    "--latest", str(p_lat),
                    "--history", str(p_his),
                    "--skip-html",
                    "--prev-latest", str(p_lat),
                    "--prev-history", str(p_his),
                ])
            self.assertEqual(rc, 3)

            # Verify embedded HTML injection + parity validation
            import update_data as ud
            p_html = Path(tmp) / "index.html"
            p_html.write_text(
                "<script>\n/* __EMBEDDED_DATA_START__ */\nwindow.__EMBEDDED_MACRO_DATA__=null;\n/* __EMBEDDED_DATA_END__ */\n</script>\n",
                encoding="utf-8",
            )
            self.assertTrue(ud.inject_into_html(latest, hist, html_path=str(p_html)))
            # Second identical injection must be idempotent no-op
            self.assertFalse(ud.inject_into_html(latest, hist, html_path=str(p_html)))
            self.assertEqual(vs.validate_embedded_html(p_html, latest, hist), [])

    def test_validator_catches_non_null_regression_and_bounds(self):
        latest, hist = self._make_valid_pair()
        bad_hist = json.loads(json.dumps(hist))
        # Simulate rolling window losing a previously non-null observation + out-of-bounds value
        bad_hist["series"]["pcc"][10] = None
        bad_hist["series"]["spx"][-1] = 999999.0
        bad_hist["contentHash"] = wh.compute_history_hash(bad_hist)

        errs = vs.validate_history(bad_hist, latest=latest, prev_hist=hist)
        joined = "\n".join(errs)
        self.assertIn("lost 1 previously non-null", joined)
        self.assertIn("outside [1000.0, 25000.0]", joined)


if __name__ == "__main__":
    unittest.main()
