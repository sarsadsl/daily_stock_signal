from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from market_calendar import fetch_twse_calendar, is_twse_trading_day, missing_trading_dates, resolve_target_date, write_github_output


class MarketCalendarTests(unittest.TestCase):
    def test_retries_temporary_calendar_request_failures(self) -> None:
        payload = {"stat": "ok", "queryYear": 2026, "data": [["2026-12-25", "行憲紀念日", "休市"]]}
        with patch(
            "market_calendar.request_json",
            side_effect=[RuntimeError("HTTP 307 from TWSE"), payload],
        ), patch("market_calendar.time.sleep") as sleep:
            self.assertEqual(fetch_twse_calendar(2026), payload["data"])

        sleep.assert_called_once_with(5)

    def test_rejects_wrong_calendar_year(self) -> None:
        with patch("market_calendar.request_json", return_value={
            "stat": "ok", "queryYear": 2027, "data": [["2027-01-01", "元旦"]],
        }):
            with self.assertRaisesRegex(RuntimeError, "year mismatch"):
                fetch_twse_calendar(2026)

    def test_rejects_empty_calendar_even_when_year_matches(self) -> None:
        with patch("market_calendar.request_json", return_value={
            "stat": "ok", "queryYear": 2026, "data": [],
        }):
            with self.assertRaisesRegex(RuntimeError, "empty or invalid data"):
                fetch_twse_calendar(2026)

    def test_rejects_rows_from_wrong_year(self) -> None:
        with patch("market_calendar.request_json", return_value={
            "stat": "ok", "queryYear": 2026, "data": [["2027-01-01", "元旦"]],
        }):
            with self.assertRaisesRegex(RuntimeError, "row year/date mismatch"):
                fetch_twse_calendar(2026)

    def test_rejects_missing_year_and_malformed_dates(self) -> None:
        for payload in (
            {"stat": "ok", "data": [["2026-12-25", "休市"]]},
            {"stat": "ok", "queryYear": 2026, "data": [["not-a-date", "休市"]]},
            {"stat": "ok", "queryYear": 2026, "data": ["2026-12-25"]},
        ):
            with self.subTest(payload=payload), patch("market_calendar.request_json", return_value=payload):
                with self.assertRaises(RuntimeError):
                    fetch_twse_calendar(2026)

    def test_confirmed_year_end_holidays_skip_even_if_live_calendar_is_incomplete(self) -> None:
        with patch("market_calendar.fetch_twse_calendar") as calendar:
            self.assertFalse(is_twse_trading_day(date(2026, 12, 25)))
            self.assertFalse(is_twse_trading_day(date(2027, 1, 1)))
        calendar.assert_not_called()

    def test_wrong_year_fallback_keeps_december_28_and_31_open(self) -> None:
        with patch("market_calendar.request_json", return_value={
            "stat": "ok", "queryYear": 2027, "data": [["2027-01-01", "元旦"]],
        }):
            self.assertTrue(is_twse_trading_day(date(2026, 12, 28)))
            self.assertTrue(is_twse_trading_day(date(2026, 12, 31)))

    def test_2027_fallback_keeps_spring_festival_settlement_days_closed(self) -> None:
        with patch("market_calendar.fetch_twse_calendar", side_effect=RuntimeError("year mismatch")):
            self.assertFalse(is_twse_trading_day(date(2027, 2, 2)))
            self.assertFalse(is_twse_trading_day(date(2027, 2, 10)))
            self.assertTrue(is_twse_trading_day(date(2027, 2, 11)))

    def test_unknown_year_does_not_silently_treat_weekday_as_trading(self) -> None:
        with patch("market_calendar.fetch_twse_calendar", side_effect=RuntimeError("year mismatch")):
            with self.assertRaisesRegex(RuntimeError, "year mismatch"):
                is_twse_trading_day(date(2028, 1, 3))

    def test_valid_live_calendar_takes_precedence_over_fallback(self) -> None:
        with patch("market_calendar.fetch_twse_calendar", return_value=[
            ["2027-01-04", "公告臨時休市", "市場無交易"],
        ]):
            self.assertFalse(is_twse_trading_day(date(2027, 1, 4)))

    def test_year_end_backfill_skips_holiday_and_weekend(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tracking = Path(tmpdir) / "tracking.json"
            tracking.write_text('{"tracking":{"as_of_daily_signal_date":"2026-12-24"}}', encoding="utf-8")
            with patch("market_calendar.fetch_twse_calendar", side_effect=RuntimeError("year mismatch")):
                self.assertEqual(missing_trading_dates(tracking, date(2026, 12, 29)), [date(2026, 12, 28)])

    def test_weekends_do_not_request_the_calendar(self) -> None:
        with patch("market_calendar.fetch_twse_calendar") as calendar:
            self.assertFalse(is_twse_trading_day(date(2026, 8, 1)))
        calendar.assert_not_called()

    def test_official_holiday_is_not_a_trading_day(self) -> None:
        with patch(
            "market_calendar.fetch_twse_calendar",
            return_value=[["2026-10-09", "國慶日", "補假"]],
        ):
            self.assertFalse(is_twse_trading_day(date(2026, 10, 9)))

    def test_confirmed_typhoon_closure_does_not_depend_on_annual_calendar(self) -> None:
        with patch("market_calendar.fetch_twse_calendar") as calendar:
            self.assertFalse(is_twse_trading_day(date(2026, 10, 23)))
        calendar.assert_not_called()

    def test_october_27_remains_a_trading_day(self) -> None:
        with patch("market_calendar.fetch_twse_calendar", return_value=[]):
            self.assertTrue(is_twse_trading_day(date(2026, 10, 27)))

    def test_october_27_backfill_is_not_blocked_by_typhoon_closure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tracking = Path(tmpdir) / "tracking.json"
            tracking.write_text('{"tracking":{"as_of_daily_signal_date":"2026-10-22"}}', encoding="utf-8")
            with patch("market_calendar.fetch_twse_calendar", return_value=[
                ["2026-10-26", "臺灣光復暨金門古寧頭大捷紀念日", "補假"],
            ]):
                self.assertEqual(missing_trading_dates(tracking, date(2026, 10, 27)), [])

    def test_calendar_trading_marker_is_a_trading_day(self) -> None:
        with patch(
            "market_calendar.fetch_twse_calendar",
            return_value=[["2026-02-23", "農曆春節後開始交易日", "開始交易"]],
        ):
            self.assertTrue(is_twse_trading_day(date(2026, 2, 23)))

    def test_resolves_blank_date_in_taipei_time(self) -> None:
        now = datetime(2026, 7, 30, 23, 30)
        self.assertEqual(resolve_target_date("", now=now), date(2026, 7, 30))

    def test_delayed_scheduled_run_uses_previous_market_date(self) -> None:
        now = datetime(2026, 10, 6, 2, 57, tzinfo=timezone(timedelta(hours=8)))
        self.assertEqual(resolve_target_date("", now=now), date(2026, 10, 5))

    def test_normal_evening_run_uses_today(self) -> None:
        now = datetime(2026, 10, 6, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(resolve_target_date("", now=now), date(2026, 10, 6))

    def test_explicit_backfill_date_is_not_changed(self) -> None:
        now = datetime(2026, 10, 6, 2, 57, tzinfo=timezone(timedelta(hours=8)))
        self.assertEqual(resolve_target_date("2026-09-29", now=now), date(2026, 9, 29))

    def test_writes_github_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            output = Path(tmpdir) / "github-output"
            write_github_output(output, date(2026, 7, 30), True)
            self.assertEqual(
                output.read_text(encoding="utf-8"),
                "target_date=2026-07-30\nis_trading_day=true\n",
            )

    def test_missing_dates_skip_weekends_and_holidays(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tracking = Path(tmpdir) / "tracking.json"
            tracking.write_text('{"tracking":{"as_of_daily_signal_date":"2026-09-24"}}', encoding="utf-8")
            with patch("market_calendar.is_twse_trading_day", side_effect=lambda day: day.isoformat() in {
                "2026-09-29", "2026-09-30", "2026-10-01", "2026-10-02"
            }):
                self.assertEqual(
                    missing_trading_dates(tracking, date(2026, 10, 5)),
                    [date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 1), date(2026, 10, 2)],
                )

    def test_backfill_cannot_move_tracking_backwards(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tracking = Path(tmpdir) / "tracking.json"
            tracking.write_text('{"tracking":{"as_of_daily_signal_date":"2026-10-05"}}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "precedes completed tracking date"):
                missing_trading_dates(tracking, date(2026, 9, 29))


if __name__ == "__main__":
    unittest.main()
