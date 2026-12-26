#!/usr/bin/env python3
"""Offline stdlib unittest suite for update_data.py (zero live network calls)."""

import email.message
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timedelta, timezone
from unittest import mock

# Ensure project root is importable when discovered via `python3 -m unittest discover -s tests -v`
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import update_data as ud  # noqa: E402


def _make_weekdays(start_iso, count):
    """Return `count` consecutive Mon-Fri ISO date strings starting on/after start_iso."""
    cur = date.fromisoformat(start_iso)
    out = []
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


class OfflineTestCase(unittest.TestCase):
    """Base TestCase that guards every test against accidental live network calls."""

    def setUp(self):
        super().setUp()
        self._urlopen_patcher = mock.patch.object(
            ud.urllib.request,
            "urlopen",
            side_effect=AssertionError("Live network call attempted in offline unit test"),
        )
        self._urlopen_patcher.start()
        self.addCleanup(self._urlopen_patcher.stop)


class TestCnbcChartParsing(OfflineTestCase):
    """CNBC 3M bar parsing: weekend filtering for .DXY, weekday preservation, dedup & sort."""

    def test_dxy_filters_sunday_and_saturday_bars_dedups_and_sorts(self):
        payload = {
            "barData": {
                "priceBars": [
                    # Out-of-order + duplicate date + Saturday + Sunday + invalid entries
                    {"tradeTime": "20261224000000", "close": "108.15"},
                    {"tradeTime": "20261220000000", "close": "107.99"},  # Sunday -> filtered
                    {"tradeTime": "20261219000000", "close": "107.95"},  # Saturday -> filtered
                    {"tradeTime": "20261222000000", "close": "107.50"},  # Tuesday (first)
                    {"tradeTime": "20261222160000", "close": "107.62"},  # Tuesday (dedup overwrite)
                    {"tradeTime": "20261221000000", "close": "107.10"},  # Monday
                    {"tradeTime": "20261223000000", "close": "108.01"},  # Wednesday
                    {"tradeTime": "20261227000000", "close": "108.99"},  # Sunday -> filtered
                    {"tradeTime": "20261223000000", "close": "UNCH"},    # non-numeric -> skipped
                    {"tradeTime": "bad", "close": "100.0"},              # invalid tradeTime -> skipped
                    "not-a-dict",
                ]
            }
        }
        raw = json.dumps(payload).encode("utf-8")
        with mock.patch.object(ud, "fetch", return_value=raw) as m_fetch:
            rows, asof = ud.cnbc_chart("DX-Y.NYB")

        m_fetch.assert_called_once()
        self.assertIn("symbol=.DXY", m_fetch.call_args[0][0])

        # Weekend dates (2026-12-19 Sat, 2026-12-20 Sun, 2026-12-27 Sun) removed
        dates = [d for d, _ in rows]
        self.assertEqual(
            dates,
            ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"],
        )
        # All preserved dates are Mon-Fri
        for d in dates:
            self.assertLess(date.fromisoformat(d).weekday(), 5)
        # Dedup keeps later bar value on 2026-12-22; invalid UNCH on 2026-12-23 didn't overwrite
        self.assertEqual(
            rows,
            [
                ("2026-12-21", 107.10),
                ("2026-12-22", 107.62),
                ("2026-12-23", 108.01),
                ("2026-12-24", 108.15),
            ],
        )
        self.assertEqual(asof, "2026-12-24T21:00:00+00:00")

    def test_btc_preserves_weekend_bars(self):
        payload = {
            "barData": {
                "priceBars": [
                    {"tradeTime": "20261226000000", "close": "95,200.50"},  # Saturday
                    {"tradeTime": "20261225000000", "close": "94,100.00"},  # Friday
                    {"tradeTime": "20261227000000", "close": "96,000.00"},  # Sunday
                ]
            }
        }
        raw = json.dumps(payload).encode("utf-8")
        with mock.patch.object(ud, "fetch", return_value=raw):
            rows, asof = ud.cnbc_chart("BTC-USD")

        self.assertEqual(
            rows,
            [
                ("2026-12-25", 94100.0),
                ("2026-12-26", 95200.5),
                ("2026-12-27", 96000.0),
            ],
        )
        self.assertEqual(asof, "2026-12-27T00:00:00+00:00")

    def test_cnbc_chart_raises_when_too_few_rows(self):
        payload = {"barData": {"priceBars": [{"tradeTime": "20261224000000", "close": "108.15"}]}}
        raw = json.dumps(payload).encode("utf-8")
        with mock.patch.object(ud, "fetch", return_value=raw):
            with self.assertRaises(RuntimeError):
                ud.cnbc_chart("DX-Y.NYB")


class TestCnbcQuoteOverlay(OfflineTestCase):
    """CNBC live quote overlay and timestamp TZ conversion."""

    def test_tz_offset_minus_0500_converts_accurately_to_utc_iso(self):
        # EST (-0500): 07:06:00-0500 -> 12:06:00+00:00
        parsed = ud.parse_cnbc_last_time("2026-12-26T07:06:00.000-0500", is_btc=False)
        assert parsed is not None
        asof_utc, quote_date, has_time = parsed
        self.assertEqual(asof_utc, "2026-12-26T12:06:00+00:00")
        self.assertEqual(quote_date, "2026-12-26")
        self.assertTrue(has_time)

        # Late NY evening crossing midnight into next UTC date:
        # 2026-12-25T21:30:00-0500 == 2026-12-26T02:30:00+00:00
        # For non-BTC, quote_date stays NY date (2026-12-25); for BTC, UTC date (2026-12-26).
        parsed_ny = ud.parse_cnbc_last_time("2026-12-25T21:30:00.000-0500", is_btc=False)
        assert parsed_ny is not None
        asof_ny, qd_ny, _ = parsed_ny
        self.assertEqual(asof_ny, "2026-12-26T02:30:00+00:00")
        self.assertEqual(qd_ny, "2026-12-25")

        parsed_btc = ud.parse_cnbc_last_time("2026-12-25T21:30:00.000-0500", is_btc=True)
        assert parsed_btc is not None
        asof_btc, qd_btc, _ = parsed_btc
        self.assertEqual(asof_btc, "2026-12-26T02:30:00+00:00")
        self.assertEqual(qd_btc, "2026-12-26")

        # Date-only string
        parsed_d = ud.parse_cnbc_last_time("2026-12-24", is_btc=False)
        assert parsed_d is not None
        asof_d, qd_d, has_t = parsed_d
        self.assertEqual(asof_d, "2026-12-24T21:00:00+00:00")
        self.assertEqual(qd_d, "2026-12-24")
        self.assertFalse(has_t)

    def test_holiday_weekday_unch_quote_does_not_overwrite_or_append(self):
        # 2026-12-25 is Friday (Christmas holiday); last Harmony bar is Thu 2026-12-24.
        base_rows = [("2026-12-23", 107.90), ("2026-12-24", 108.15)]
        default_asof = "2026-12-24T21:00:00+00:00"
        holiday_unch_quote = {
            "symbol": ".DXY",
            "last": "108.15",
            "previous_day_closing": "108.15",
            "change": "UNCH",
            "last_time": "2026-12-25T16:00:00.000-0500",
        }
        rows, asof = ud.overlay_cnbc_quote("DX-Y.NYB", base_rows, default_asof, holiday_unch_quote)
        self.assertEqual(rows, base_rows)
        self.assertEqual(asof, default_asof)

    def test_weekend_quote_does_not_overwrite_prior_trading_day_close(self):
        # 2026-12-26 is Saturday; even if last differs or UNCH, non-BTC must not append/overwrite.
        base_rows = [("2026-12-23", 6000.0), ("2026-12-24", 6040.04)]
        default_asof = "2026-12-24T21:00:00+00:00"
        weekend_quote = {
            "symbol": ".SPX",
            "last": "6040.04",
            "previous_day_closing": "6040.04",
            "change": "UNCH",
            "last_time": "2026-12-26T08:00:00.000-0500",
        }
        rows, asof = ud.overlay_cnbc_quote("^GSPC", base_rows, default_asof, weekend_quote)
        self.assertEqual(rows, base_rows)
        self.assertEqual(asof, default_asof)

    def test_same_date_quote_with_explicit_clock_updates_asof_only(self):
        base_rows = [("2026-12-23", 6000.0), ("2026-12-24", 6040.04)]
        default_asof = "2026-12-24T21:00:00+00:00"
        quote = {
            "symbol": ".SPX",
            "last": "6040.04",
            "previous_day_closing": "6000.00",
            "change": "+40.04",
            "last_time": "2026-12-24T13:15:00.000-0500",  # Christmas Eve early close 13:15 EST
        }
        rows, asof = ud.overlay_cnbc_quote("^GSPC", base_rows, default_asof, quote)
        self.assertEqual(rows, base_rows)
        self.assertEqual(asof, "2026-12-24T18:15:00+00:00")

    def test_btc_24_7_newer_date_appends_with_accurate_1d_return_and_utc_asof(self):
        base_rows = [("2026-12-24", 94000.0), ("2026-12-25", 95000.0)]
        default_asof = "2026-12-25T00:00:00+00:00"
        btc_quote = {
            "symbol": "BTC=",
            "last": "96,900.00",
            "change": "+1,900.00",
            "last_time": "2026-12-26T07:06:00.000-0500",  # Saturday -> 12:06:00+00:00 UTC
        }
        rows, asof = ud.overlay_cnbc_quote("BTC-USD", base_rows, default_asof, btc_quote)
        self.assertEqual(asof, "2026-12-26T12:06:00+00:00")
        self.assertEqual(
            rows,
            [("2026-12-24", 94000.0), ("2026-12-25", 95000.0), ("2026-12-26", 96900.0)],
        )

        entry, _ = ud.make_macro_entry("BTC-USD", "比特币现货", "USD", rows, asof, "CNBC", False)
        self.assertEqual(entry["price"], 96900.0)
        self.assertEqual(entry["prevClose"], 95000.0)
        self.assertAlmostEqual(entry["changeAbs"], 1900.0, places=6)
        self.assertAlmostEqual(entry["changePct"], 2.0, places=6)
        self.assertEqual(entry["asOf"], "2026-12-26T12:06:00+00:00")
        self.assertEqual(entry["asOfDate"], "2026-12-26")

    def test_cme_futures_holiday_rollover_same_session_does_not_append_christmas_bar(self):
        # Regression: CNBC stamps @CL.1 / @GC.1 with last_time='2026-12-25' (Christmas Day)
        # while previous_day_closing still equals 2026-12-23's close (rows[-2][1]).
        base_rows = [("2026-12-23", 81.29), ("2026-12-24", 80.93)]
        default_asof = "2026-12-24T21:00:00+00:00"
        quote = {
            "symbol": "@CL.1",
            "last": "80.63",
            "previous_day_closing": "81.29",
            "change": "-0.66",
            "last_time": "2026-12-25",
        }
        rows, asof = ud.overlay_cnbc_quote("CL=F", base_rows, default_asof, quote)
        self.assertEqual(rows, base_rows)
        self.assertEqual(asof, default_asof)

    def test_non_btc_weekday_newer_live_quote_appends(self):
        base_rows = [("2026-12-23", 4.50), ("2026-12-24", 4.55)]
        default_asof = "2026-12-24T21:00:00+00:00"
        quote = {
            "symbol": "US10Y",
            "last": "4.60%",
            "previous_day_closing": "4.55%",
            "change": "+0.05",
            "last_time": "2026-12-28T10:30:00.000-0500",  # Monday
        }
        rows, asof = ud.overlay_cnbc_quote("^TNX", base_rows, default_asof, quote)
        self.assertEqual(rows[-1], ("2026-12-28", 4.60))
        self.assertEqual(asof, "2026-12-28T15:30:00+00:00")


class TestYahooCircuitBreaker(OfflineTestCase):
    """Yahoo fast-fail circuit breaker: 2 consecutive 429/403 open circuit and skip remaining."""

    def test_two_rate_limited_symbols_open_circuit_and_skip_remaining_without_sleep(self):
        breaker = ud.YahooCircuitBreaker(threshold=2)
        calls = []

        def fake_fetch(url, timeout=15, headers=None):
            calls.append(url)
            # First symbol gets 429, second symbol gets 403
            code = 429 if "%5EGSPC" in url else 403
            raise urllib.error.HTTPError(
                url, code, "Blocked", email.message.Message(), io.BytesIO(b"")
            )

        with mock.patch.object(ud, "fetch", side_effect=fake_fetch), \
             mock.patch.object(ud.time, "sleep") as m_sleep:
            # Symbol 1: hits 429 -> records 1st blocked symbol (not yet open)
            with self.assertRaises(RuntimeError):
                ud.yahoo_chart("^GSPC", breaker=breaker)
            self.assertFalse(breaker.is_open())
            sleep_after_sym1 = m_sleep.call_count
            self.assertEqual(sleep_after_sym1, 1)

            # Symbol 2: hits 403 on first host (query2) -> threshold=2 reached -> opens immediately!
            # Must NOT hit query1 and must NOT sleep.
            calls_before_sym2 = len(calls)
            with self.assertRaises(RuntimeError):
                ud.yahoo_chart("DX-Y.NYB", breaker=breaker)
            self.assertTrue(breaker.is_open())
            self.assertEqual(len(calls) - calls_before_sym2, 1)
            self.assertEqual(m_sleep.call_count, sleep_after_sym1)

            # Symbols 3, 4, 5: circuit is open -> ZERO fetch calls, ZERO sleeps
            calls_before_rest = len(calls)
            for sym in ("BTC-USD", "CL=F", "GC=F", "^TNX", "^VIX", "HYG"):
                with self.assertRaises(RuntimeError) as ctx:
                    ud.yahoo_chart(sym, breaker=breaker)
                self.assertIn("circuit breaker open", str(ctx.exception))
            self.assertEqual(len(calls), calls_before_rest)
            self.assertEqual(m_sleep.call_count, sleep_after_sym1)

    def test_breaker_reset_closes_circuit(self):
        breaker = ud.YahooCircuitBreaker(threshold=2)
        self.assertFalse(breaker.record_rate_limit("A"))
        self.assertTrue(breaker.record_rate_limit("B"))
        self.assertTrue(breaker.is_open())
        breaker.reset()
        self.assertFalse(breaker.is_open())


class TestCoinGeckoBtcRegression(OfflineTestCase):
    """Regression test for CoinGecko BTC 00:00Z + intraday collision prevClose bug."""

    def test_prev_close_is_2026_12_26_0000z_not_2026_12_25_0000z(self):
        def ts_ms(y, mo, d, h=0, mi=0):
            return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp() * 1000)

        p_dec25_00z = 94100.0
        p_dec26_00z = 95500.0
        p_dec26_0318z = 96455.0

        payload = {
            "prices": [
                [ts_ms(2026, 12, 24, 0, 0), 93000.0],
                [ts_ms(2026, 12, 25, 0, 0), p_dec25_00z],
                [ts_ms(2026, 12, 26, 0, 0), p_dec26_00z],
                [ts_ms(2026, 12, 26, 3, 18), p_dec26_0318z],
            ]
        }
        raw = json.dumps(payload).encode("utf-8")
        with mock.patch.object(ud, "fetch", return_value=raw):
            rows, asof = ud.coingecko_btc_rows()

        self.assertEqual(asof, "2026-12-26T03:18:00+00:00")
        self.assertEqual(
            rows,
            [
                ("2026-12-23", 93000.0),
                ("2026-12-24", p_dec25_00z),
                ("2026-12-25", p_dec26_00z),
                ("2026-12-26", p_dec26_0318z),
            ],
        )

        entry, _ = ud.make_macro_entry("BTC-USD", "比特币现货", "USD", rows, asof, "CoinGecko", False)
        self.assertEqual(entry["price"], p_dec26_0318z)
        # Critical regression assertion: prevClose MUST be 2026-12-26 00:00Z, NOT 2026-12-25 00:00Z
        self.assertEqual(entry["prevClose"], p_dec26_00z)
        self.assertNotEqual(entry["prevClose"], p_dec25_00z)
        self.assertAlmostEqual(
            entry["changePct"],
            (p_dec26_0318z - p_dec26_00z) / p_dec26_00z * 100.0,
            places=6,
        )

    def test_near_midnight_intraday_collision_preserves_0000z_close(self):
        def ts_ms(y, mo, d, h=0, mi=0):
            return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp() * 1000)

        payload = {
            "prices": [
                [ts_ms(2026, 12, 25, 0, 0), 94100.0],
                [ts_ms(2026, 12, 26, 0, 0), 95500.0],
                [ts_ms(2026, 12, 26, 0, 5), 95620.0],  # 00:05Z intraday spot
            ]
        }
        raw = json.dumps(payload).encode("utf-8")
        with mock.patch.object(ud, "fetch", return_value=raw):
            rows, _ = ud.coingecko_btc_rows()

        self.assertEqual(rows[-2], ("2026-12-25", 95500.0))
        self.assertEqual(rows[-1], ("2026-12-26", 95620.0))


class TestTradingViewSparkMerge(OfflineTestCase):
    """TradingView point fallback date-aware sparkline merge."""

    def test_same_date_replaces_last_point_no_shift_or_duplicate(self):
        prev_macro = {
            "DX-Y.NYB": {
                "symbol": "DX-Y.NYB",
                "spark": [107.1, 107.5, 108.0],
                "sparkDates": ["2026-12-22", "2026-12-23", "2026-12-24"],
                "asOf": "2026-12-24T21:00:00+00:00",
                "asOfDate": "2026-12-24",
            }
        }
        # First run on 2026-12-24
        with mock.patch.object(
            ud,
            "tv_point",
            return_value=(108.12, 0.58, "2026-12-24T21:00:00+00:00", "2026-12-24"),
        ):
            e1 = ud.tv_entry("DX-Y.NYB", "美元指数 (DXY)", "", prev_macro)

        self.assertEqual(e1["spark"], [107.1, 107.5, 108.12])
        self.assertEqual(e1["sparkDates"], ["2026-12-22", "2026-12-23", "2026-12-24"])

        # Second run on the SAME date (2026-12-24) with updated price
        with mock.patch.object(
            ud,
            "tv_point",
            return_value=(108.25, 0.70, "2026-12-24T21:00:00+00:00", "2026-12-24"),
        ):
            e2 = ud.tv_entry("DX-Y.NYB", "美元指数 (DXY)", "", {"DX-Y.NYB": e1})

        self.assertEqual(e2["spark"], [107.1, 107.5, 108.25])
        self.assertEqual(e2["sparkDates"], ["2026-12-22", "2026-12-23", "2026-12-24"])
        self.assertEqual(len(e2["spark"]), 3)
        self.assertEqual(len(set(e2["sparkDates"])), len(e2["sparkDates"]))

    def test_newer_date_appends_cleanly_and_caps_at_31(self):
        dates_31 = _make_weekdays("2026-11-10", 31)
        vals_31 = [100.0 + i * 0.1 for i in range(31)]
        prev_macro = {
            "HYG": {
                "symbol": "HYG",
                "spark": vals_31,
                "sparkDates": dates_31,
                "asOf": dates_31[-1] + "T21:00:00+00:00",
                "asOfDate": dates_31[-1],
            }
        }
        next_d = _make_weekdays(
            (date.fromisoformat(dates_31[-1]) + timedelta(days=1)).isoformat(), 1
        )[0]
        with mock.patch.object(
            ud,
            "tv_point",
            return_value=(80.55, 0.25, next_d + "T21:00:00+00:00", next_d),
        ):
            entry = ud.tv_entry("HYG", "高收益债 ETF (HYG)", "USD", prev_macro)

        self.assertEqual(len(entry["spark"]), 31)
        self.assertEqual(len(entry["sparkDates"]), 31)
        self.assertEqual(entry["spark"][-1], 80.55)
        self.assertEqual(entry["sparkDates"][-1], next_d)
        self.assertEqual(entry["sparkDates"][0], dates_31[1])
        self.assertTrue(entry["asOfIsApprox"])
        self.assertEqual(entry["source"], "TradingView")


class TestLiquidityAndContinuity(OfflineTestCase):
    """make_liquidity(), continuity guard, quadrant classification, year rollover, crossCheck."""

    def _build_liq_rows(self, dates, dxy_vals, y2_vals, y10_vals):
        rows = []
        for d, dxy, y2, y10 in zip(dates, dxy_vals, y2_vals, y10_vals):
            rows.append(
                {
                    "date": d,
                    "dxy": dxy,
                    "y2": y2,
                    "y10": y10,
                    "spreadBp": round((y10 - y2) * 100),
                }
            )
        return rows

    def test_exact_1d_5d_10d_20d_and_quadrants_1_2_3_4_and_flat(self):
        dates = _make_weekdays("2026-11-23", 25)
        # Deterministic linear base for indices 0..23, then customize index 24 (cur)
        base_dxy = [100.0 + i * 0.1 for i in range(25)]
        base_y2 = [4.00] * 25
        base_y10 = [4.50] * 25

        # Construct exact deltas relative to index -1 (24):
        # idx 23 (1d): dxy=105.0, y2=4.10, y10=4.60 (spread=50)
        # idx 19 (5d): dxy=104.0, y2=4.20, y10=4.50 (spread=30)
        # idx 14 (10d): dxy=106.0, y2=4.30, y10=4.55 (spread=25)
        # idx 4 (20d): dxy=103.5, y2=4.40, y10=4.60 (spread=20)
        # idx 24 (cur): dxy=105.25, y2=4.05, y10=4.65 (spread=60)
        base_dxy[23], base_y2[23], base_y10[23] = 105.00, 4.10, 4.60
        base_dxy[19], base_y2[19], base_y10[19] = 104.00, 4.20, 4.50
        base_dxy[14], base_y2[14], base_y10[14] = 106.00, 4.30, 4.55
        base_dxy[4], base_y2[4], base_y10[4] = 103.50, 4.40, 4.60
        base_dxy[24], base_y2[24], base_y10[24] = 105.25, 4.05, 4.65

        rows = self._build_liq_rows(dates, base_dxy, base_y2, base_y10)
        tnx = {"price": 4.68, "source": "CNBC", "asOf": dates[-1] + "T21:00:00+00:00"}
        liq = ud.make_liquidity(rows, tnx, treasury_dates=set(dates), dxy_source="CNBC")

        self.assertIsNotNone(liq)
        assert liq is not None
        self.assertEqual(liq["asOfDate"], dates[-1])
        self.assertTrue(liq["continuity"]["ok"])
        self.assertEqual(liq["continuity"]["missingTreasuryDates"], [])

        # Exact 1d, 5d, 10d, 20d changes
        self.assertEqual(liq["changes"]["d1"]["baseDate"], dates[23])
        self.assertEqual(liq["changes"]["d1"]["dxy"], 0.25)
        self.assertEqual(liq["changes"]["d1"]["y2Bp"], -5)
        self.assertEqual(liq["changes"]["d1"]["y10Bp"], 5)
        self.assertEqual(liq["changes"]["d1"]["spreadBp"], 10)

        self.assertEqual(liq["changes"]["d5"]["baseDate"], dates[19])
        self.assertEqual(liq["changes"]["d5"]["dxy"], 1.25)     # up
        self.assertEqual(liq["changes"]["d5"]["spreadBp"], 30)  # up -> Q2

        self.assertEqual(liq["changes"]["d10"]["baseDate"], dates[14])
        self.assertEqual(liq["changes"]["d10"]["dxy"], -0.75)   # down
        self.assertEqual(liq["changes"]["d10"]["spreadBp"], 35) # up -> Q3

        self.assertEqual(liq["changes"]["d20"]["baseDate"], dates[4])
        self.assertEqual(liq["changes"]["d20"]["dxy"], 1.75)
        self.assertEqual(liq["changes"]["d20"]["y2Bp"], -35)
        self.assertEqual(liq["changes"]["d20"]["y10Bp"], 5)
        self.assertEqual(liq["changes"]["d20"]["spreadBp"], 40)

        self.assertEqual(liq["quadrant5"], 2)
        self.assertEqual(liq["quadrant10"], 3)
        self.assertTrue(liq["divergent"])

        # Verify all 4 quadrants + flat -> None directly and via make_liquidity
        self.assertEqual(ud.quadrant("up", "down"), 1)
        self.assertEqual(ud.quadrant("up", "up"), 2)
        self.assertEqual(ud.quadrant("down", "up"), 3)
        self.assertEqual(ud.quadrant("down", "down"), 4)
        self.assertIsNone(ud.quadrant("flat", "up"))
        self.assertIsNone(ud.quadrant("up", "flat"))
        self.assertIsNone(ud.quadrant("flat", "flat"))

        # Test Q1, Q4, and flat through make_liquidity
        for dxy_cur, spread_y10_cur, expected_q5 in [
            (105.00, 4.30, 1),  # dxy up (+1.0), spread 25 vs 30 (-5bp down) -> Q1
            (103.00, 4.30, 4),  # dxy down (-1.0), spread down -> Q4
            (104.00, 4.65, None),  # dxy flat (0.0), spread up -> None
            (105.00, 4.35, None),  # dxy up, spread flat (30 vs 30) -> None
        ]:
            mod_rows = [dict(r) for r in rows]
            mod_rows[-1]["dxy"] = dxy_cur
            mod_rows[-1]["y2"] = 4.05
            mod_rows[-1]["y10"] = spread_y10_cur
            mod_rows[-1]["spreadBp"] = round((spread_y10_cur - 4.05) * 100)
            res = ud.make_liquidity(mod_rows, tnx, treasury_dates=set(dates))
            assert res is not None
            self.assertEqual(res["quadrant5"], expected_q5)

    def test_15_day_gap_regression_2026_12_09_to_2026_12_24(self):
        # Continuous business days from 2026-11-12 through 2026-12-09 (20 days),
        # then a 15-calendar-day jump straight to 2026-12-24 (total 21 rows),
        # while Treasury has all trading dates in between (2026-12-10..2026-12-23).
        pre_dates = _make_weekdays("2026-11-12", 20)
        self.assertEqual(pre_dates[-1], "2026-12-09")
        gap_treasury_dates = _make_weekdays("2026-12-10", 10)  # 2026-12-10 .. 2026-12-23
        self.assertEqual(gap_treasury_dates[-1], "2026-12-23")

        gapped_dates = pre_dates + ["2026-12-24"]
        all_treasury_dates = set(pre_dates) | set(gap_treasury_dates) | {"2026-12-24"}

        rows = self._build_liq_rows(
            gapped_dates,
            [107.0 + i * 0.05 for i in range(len(gapped_dates))],
            [4.20] * len(gapped_dates),
            [4.55] * len(gapped_dates),
        )
        tnx = {"price": 4.58, "source": "CNBC", "asOf": "2026-12-24T21:00:00+00:00"}
        liq = ud.make_liquidity(rows, tnx, treasury_dates=all_treasury_dates)

        self.assertIsNotNone(liq)
        assert liq is not None
        cont = liq["continuity"]
        self.assertFalse(cont["ok"])
        self.assertEqual(cont["maxGapDays"], 15)
        self.assertEqual(cont["missingTreasuryDates"], gap_treasury_dates)

    def test_trailing_missing_treasury_dates_fails_continuity(self):
        # DXY stops on 2026-12-11 while Treasury publishes 5 more trading days through 2026-12-18.
        paired_dates = _make_weekdays("2026-11-12", 22)  # ends 2026-12-11
        trailing_dates = _make_weekdays("2026-12-14", 5)  # 2026-12-14 .. 2026-12-18
        rows = self._build_liq_rows(
            paired_dates,
            [106.0 + i * 0.05 for i in range(len(paired_dates))],
            [4.80] * len(paired_dates),
            [5.00] * len(paired_dates),
        )
        tnx = {"price": 5.02, "source": "CNBC", "asOf": paired_dates[-1] + "T21:00:00+00:00"}
        all_t_dates = set(paired_dates) | set(trailing_dates)
        liq = ud.make_liquidity(rows, tnx, treasury_dates=all_t_dates)
        assert liq is not None
        self.assertFalse(liq["continuity"]["ok"])
        self.assertEqual(liq["continuity"]["missingTreasuryDates"], trailing_dates)

    def test_year_rollover_dec_2026_to_jan_2027(self):
        # Parse two Treasury CSVs across year boundary (2026 + 2027) and pair with DXY
        dec_dates = _make_weekdays("2026-12-07", 19)  # 2026-12-07 .. 2026-12-31
        jan_dates = _make_weekdays("2027-01-04", 6)   # 2027-01-04 .. 2027-01-11 (Jan 1 holiday)
        all_dates = dec_dates + jan_dates

        def to_csv(ds):
            lines = ["Date,1 Mo,2 Yr,10 Yr"]
            for idx, d_iso in enumerate(ds):
                dt = date.fromisoformat(d_iso)
                lines.append(f"{dt.strftime('%m/%d/%Y')},4.10,{4.20 + idx * 0.01:.2f},{4.60 + idx * 0.02:.2f}")
            return "\n".join(lines)

        treasury = {}
        treasury.update(ud.parse_treasury_csv(to_csv(dec_dates)))
        treasury.update(ud.parse_treasury_csv(to_csv(jan_dates)))

        dxy_rows = [(d, round(107.0 + i * 0.08, 2)) for i, d in enumerate(all_dates)]
        liq_rows = ud.pair_liquidity_rows(treasury, dxy_rows, max_ffill_days=3)
        self.assertEqual(len(liq_rows), len(all_dates))
        self.assertEqual(liq_rows[0]["date"], "2026-12-07")
        self.assertEqual(liq_rows[-1]["date"], "2027-01-11")

        tnx = {"price": 4.72, "source": "CNBC", "asOf": "2027-01-11T21:00:00+00:00"}
        liq = ud.make_liquidity(liq_rows, tnx, treasury_dates=set(treasury.keys()))
        self.assertIsNotNone(liq)
        assert liq is not None
        self.assertEqual(liq["asOfDate"], "2027-01-11")
        # Dec 31 Thu -> Jan 4 Mon is 4 calendar days <= 5, so continuity is OK
        self.assertTrue(liq["continuity"]["ok"])
        self.assertEqual(liq["continuity"]["maxGapDays"], 4)
        self.assertEqual(liq["changes"]["d5"]["baseDate"], "2027-01-04")
        self.assertEqual(liq["changes"]["d10"]["baseDate"], "2026-12-25")

    def test_cross_check_independent_flag_true_vs_false(self):
        dates = _make_weekdays("2026-11-23", 22)
        rows = self._build_liq_rows(
            dates,
            [107.0 + i * 0.05 for i in range(len(dates))],
            [4.20] * len(dates),
            [4.55] * len(dates),
        )

        # Independent market sources -> True
        for src in ("CNBC", "Yahoo Finance", "TradingView"):
            tnx = {"price": 4.58, "source": src, "asOf": dates[-1] + "T21:00:00+00:00"}
            liq = ud.make_liquidity(rows, tnx, treasury_dates=set(dates))
            assert liq is not None
            self.assertTrue(liq["crossCheck"]["independent"], msg=f"expected True for {src}")
            self.assertEqual(liq["crossCheck"]["market10YSource"], src)
            self.assertAlmostEqual(liq["crossCheck"]["diffBp"], 3.0, places=1)

        # Non-independent Treasury / FRED DGS10 fallback sources -> False
        for src in ("美国财政部 (10Y Par Yield)", "U.S. Treasury 10Y", "FRED (DGS10)"):
            tnx = {"price": 4.55, "source": src, "asOf": dates[-1] + "T21:00:00+00:00"}
            liq = ud.make_liquidity(rows, tnx, treasury_dates=set(dates))
            assert liq is not None
            self.assertFalse(liq["crossCheck"]["independent"], msg=f"expected False for {src}")


class TestEndToEndBuildAndExitCode(OfflineTestCase):
    """End-to-end mocked build() verifying schemaVersion 2 and main() exit code behavior."""

    def _mock_healthy_sources(self):
        dates = _make_weekdays("2026-11-10", 33)  # 33 weekdays -> 31 spark & 32 liq series
        treasury = {
            d: (round(4.10 + i * 0.01, 2), round(4.50 + i * 0.02, 2))
            for i, d in enumerate(dates)
        }
        base_prices = {
            "^GSPC": 6000.0,
            "DX-Y.NYB": 107.0,
            "BTC-USD": 95000.0,
            "CL=F": 70.0,
            "GC=F": 2650.0,
            "^TNX": 4.50,
            "^VIX": 14.5,
            "HYG": 79.5,
        }

        def fake_cnbc_chart(symbol, timeout=12):
            b = base_prices[symbol]
            step = 0.02 if symbol == "^TNX" else (0.1 if symbol != "BTC-USD" else 100.0)
            rows = [(d, round(b + i * step, 3)) for i, d in enumerate(dates)]
            asof = dates[-1] + ("T00:00:00+00:00" if symbol == "BTC-USD" else "T21:00:00+00:00")
            return rows, asof

        quotes = {
            "BTC=": {
                "symbol": "BTC=",
                "last": "98500.00",
                "change": "+300.00",
                "last_time": dates[-1] + "T10:00:00.000-0500",
            }
        }
        return dates, treasury, fake_cnbc_chart, quotes

    def test_build_healthy_schema_v2_and_main_exits_0(self):
        dates, treasury, fake_cnbc_chart, quotes = self._mock_healthy_sources()

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "data", "latest_macro_data.json")
            with mock.patch.object(ud, "load_previous", return_value=None), \
                 mock.patch.object(ud, "treasury_series", return_value=treasury), \
                 mock.patch.object(ud, "cnbc_quotes_batch", return_value=quotes), \
                 mock.patch.object(ud, "cnbc_chart", side_effect=fake_cnbc_chart):
                doc = ud.build()

            self.assertEqual(doc["schemaVersion"], 2)
            self.assertFalse(doc["degraded"])
            self.assertEqual(doc["staleSymbols"], [])
            self.assertEqual(doc["altSymbols"], [])
            self.assertFalse(doc["liquidityStale"])
            self.assertEqual(doc["liquidityWarnings"], [])
            self.assertEqual(len(doc["macro"]), 8)
            for m in doc["macro"]:
                self.assertEqual(len(m["spark"]), 31)
                self.assertEqual(len(m["sparkDates"]), 31)
                self.assertFalse(m["stale"])
                self.assertEqual(m["source"], "CNBC")
            self.assertEqual(doc["marketAsOfDate"], dates[-1])
            self.assertIsNotNone(doc["liquidity"])
            self.assertTrue(doc["liquidity"]["continuity"]["ok"])
            self.assertTrue(doc["liquidity"]["crossCheck"]["independent"])
            self.assertEqual(len(doc["signals"]), 3)

            # Test main() writes file atomically and does not call sys.exit(2)
            with mock.patch.object(ud, "build", return_value=doc), \
                 mock.patch.object(ud, "__file__", os.path.join(tmpdir, "update_data.py")), \
                 mock.patch.object(sys, "stdout", new=io.StringIO()), \
                 mock.patch.object(sys, "stderr", new=io.StringIO()):
                ud.main()  # Should return cleanly without SystemExit
            self.assertTrue(os.path.exists(out_path))
            with open(out_path, encoding="utf-8") as f:
                written = json.load(f)
            self.assertEqual(written["schemaVersion"], 2)

    def test_main_exits_2_when_liquidity_stale_or_continuity_fails(self):
        dates, treasury, fake_cnbc_chart, quotes = self._mock_healthy_sources()
        # Drop 10 middle DXY dates so paired liquidity has a >5 day continuity gap
        drop_dates = set(dates[18:28])

        def gapped_cnbc_chart(symbol, timeout=12):
            rows, asof = fake_cnbc_chart(symbol, timeout=timeout)
            if symbol == "DX-Y.NYB":
                rows = [(d, v) for d, v in rows if d not in drop_dates]
            return rows, asof

        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(ud, "load_previous", return_value=None), \
                 mock.patch.object(ud, "treasury_series", return_value=treasury), \
                 mock.patch.object(ud, "cnbc_quotes_batch", return_value=quotes), \
                 mock.patch.object(ud, "cnbc_chart", side_effect=gapped_cnbc_chart):
                doc = ud.build()

            self.assertEqual(doc["schemaVersion"], 2)
            self.assertTrue(doc["liquidityStale"])
            self.assertTrue(doc["degraded"])
            self.assertFalse(doc["liquidity"]["continuity"]["ok"])
            self.assertGreater(doc["liquidity"]["continuity"]["maxGapDays"], 5)
            self.assertTrue(len(doc["liquidityWarnings"]) >= 1)

            with mock.patch.object(ud, "build", return_value=doc), \
                 mock.patch.object(ud, "__file__", os.path.join(tmpdir, "update_data.py")), \
                 mock.patch.object(sys, "stdout", new=io.StringIO()), \
                 mock.patch.object(sys, "stderr", new=io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    ud.main()
                self.assertEqual(cm.exception.code, 2)

    def test_main_exits_2_when_four_or_more_stale_symbols(self):
        dates, treasury, fake_cnbc_chart, quotes = self._mock_healthy_sources()
        with mock.patch.object(ud, "load_previous", return_value=None), \
             mock.patch.object(ud, "treasury_series", return_value=treasury), \
             mock.patch.object(ud, "cnbc_quotes_batch", return_value=quotes), \
             mock.patch.object(ud, "cnbc_chart", side_effect=fake_cnbc_chart):
            doc = ud.build()

        # Mark 4 symbols as stale
        doc["staleSymbols"] = ["^GSPC", "CL=F", "GC=F", "HYG"]
        doc["degraded"] = True

        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(ud, "build", return_value=doc), \
                 mock.patch.object(ud, "__file__", os.path.join(tmpdir, "update_data.py")), \
                 mock.patch.object(sys, "stdout", new=io.StringIO()), \
                 mock.patch.object(sys, "stderr", new=io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    ud.main()
                self.assertEqual(cm.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
