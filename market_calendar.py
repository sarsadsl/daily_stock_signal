"""Resolve Taiwan market trading dates from the official TWSE calendar."""

from __future__ import annotations

import argparse
import json
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fetch_daily_trades import parse_iso_date, request_json


TAIPEI_TZ = timezone(timedelta(hours=8), name="Asia/Taipei")
TWSE_HOLIDAY_URL = "https://www.twse.com.tw/holidaySchedule/holidaySchedule"
TRADING_DAY_MARKERS = ("開始交易", "最後交易日")
CALENDAR_REQUEST_ATTEMPTS = 3
CALENDAR_RETRY_DELAY_SECONDS = 5
DAILY_DATA_READY_HOUR_TAIPEI = 18
# Emergency closures are announced separately and may be absent from the annual
# holiday API. Only add dates confirmed by an exchange announcement; a failed
# market-data request alone must never turn a trading day into a holiday.
# TWSE announcement dated 2026-10-22: 115年10月23日休市一天
# https://investoredu.twse.com.tw/pages/TWSE_HotNews.aspx
CONFIRMED_EMERGENCY_CLOSURES = {
    date(2026, 10, 23): "薔琵颱風：集中交易市場及櫃買市場全日休市",
}
# Cross-check individual dated closure notices even if a same-year calendar is
# incomplete. 2026-12-25: TWSE 1150207467; 2027-01-01: TWSE 1150207652.
CONFIRMED_HOLIDAY_CLOSURES = {date(2026, 12, 25), date(2027, 1, 1)}


# Annual schedules can roll over to the upcoming year before December ends.
# These reviewed fallback windows describe scheduled *stock* trading days only;
# a live, valid TWSE calendar takes precedence and the daily market-data freshness
# check remains mandatory. Never infer a closure from a missing market-data row.
# 2026 year-end: TWSE notice 1150207467 (2026-12-11), plus TPEx stock schedule:
# https://www.twse.com.tw/zh/announcement/announcement/detail.html?1406F680F50611F19A80005056BE3760=
# https://www.tpex.org.tw/storage/eb_data/11411/114007545811-1.pdf
# 2027: official TWSE annual schedule retrieved 2026-12-25 (queryYear=2027):
# https://www.twse.com.tw/zh/trading/holiday.html
# Weekend closures are handled independently below.
OFFICIAL_CALENDAR_FALLBACKS = (
    (date(2026, 12, 25), date(2026, 12, 31), frozenset({date(2026, 12, 25)})),
    (date(2027, 1, 1), date(2027, 12, 31), frozenset(
        date.fromisoformat(day) for day in (
            "2027-01-01", "2027-02-02", "2027-02-03", "2027-02-04", "2027-02-05",
            "2027-02-08", "2027-02-09", "2027-02-10", "2027-03-01", "2027-04-05",
            "2027-04-06", "2027-04-30", "2027-06-09", "2027-09-15", "2027-09-28",
            "2027-10-11", "2027-10-25", "2027-12-24", "2027-12-31",
        )
    )),
)


def resolve_target_date(value: str, now: datetime | None = None) -> date:
    if value:
        return parse_iso_date(value)
    current = now or datetime.now(TAIPEI_TZ)
    if current.tzinfo is not None:
        current = current.astimezone(TAIPEI_TZ)
    target = current.date()
    if current.hour < DAILY_DATA_READY_HOUR_TAIPEI:
        target -= timedelta(days=1)
    return target


def fetch_twse_calendar(year: int) -> list[list[str]]:
    for attempt in range(1, CALENDAR_REQUEST_ATTEMPTS + 1):
        try:
            payload: dict[str, Any] = request_json(
                TWSE_HOLIDAY_URL,
                {"response": "json", "queryYear": str(year - 1911)},
            )
            break
        except (RuntimeError, ValueError) as exc:
            if attempt == CALENDAR_REQUEST_ATTEMPTS:
                raise RuntimeError("TWSE holiday calendar request failed after retries.") from exc
            delay = CALENDAR_RETRY_DELAY_SECONDS * attempt
            print(
                f"TWSE holiday calendar request failed (attempt "
                f"{attempt}/{CALENDAR_REQUEST_ATTEMPTS}); retrying in {delay}s."
            )
            time.sleep(delay)

    if not isinstance(payload, dict) or payload.get("stat") != "ok":
        raise RuntimeError("TWSE holiday calendar returned an unsuccessful response.")
    # The endpoint reports the Gregorian year, but accept its equivalent ROC
    # year as well. Never silently use a different year's dates.
    if str(payload.get("queryYear")) not in {str(year), str(year - 1911)}:
        raise RuntimeError(
            f"TWSE holiday calendar year mismatch: requested {year}, "
            f"received {payload.get('queryYear')!r}."
        )
    rows = payload.get("data")
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("TWSE holiday calendar returned empty or invalid data.")
    for row in rows:
        if not isinstance(row, list) or len(row) < 2 or not isinstance(row[0], str):
            raise RuntimeError("TWSE holiday calendar returned a malformed row.")
        try:
            day = date.fromisoformat(row[0])
        except ValueError as exc:
            raise RuntimeError("TWSE holiday calendar returned an invalid date.") from exc
        if day.year != year or day.isoformat() != row[0]:
            raise RuntimeError(f"TWSE holiday calendar row year/date mismatch: {row[0]!r}.")
    return rows


def is_twse_trading_day(target_date: date) -> bool:
    if (target_date.weekday() >= 5 or target_date in CONFIRMED_EMERGENCY_CLOSURES
            or target_date in CONFIRMED_HOLIDAY_CLOSURES):
        return False

    try:
        calendar = fetch_twse_calendar(target_date.year)
    except RuntimeError as exc:
        for start, end, closed in OFFICIAL_CALENDAR_FALLBACKS:
            if start <= target_date <= end:
                print(f"{exc} Using reviewed official stock-calendar fallback for {target_date}.")
                return target_date not in closed
        # An unknown calendar is not a holiday or a confirmed trading day.
        # Fail visibly outside reviewed coverage, rather than advancing tracking.
        raise

    entries = [row for row in calendar if row[0] == target_date.isoformat()]
    if not entries:
        return True

    return any(
        any(marker in " ".join(str(value) for value in row[1:]) for marker in TRADING_DAY_MARKERS)
        for row in entries
    )


def write_github_output(path: Path, target_date: date, is_trading_day: bool) -> None:
    with path.open("a", encoding="utf-8") as output:
        output.write(f"target_date={target_date.isoformat()}\n")
        output.write(f"is_trading_day={'true' if is_trading_day else 'false'}\n")


def missing_trading_dates(tracking_path: Path, target_date: date) -> list[date]:
    tracking = json.loads(tracking_path.read_text(encoding="utf-8"))
    last_date_text = tracking.get("tracking", {}).get("as_of_daily_signal_date")
    if not last_date_text:
        raise ValueError(f"Missing tracking.as_of_daily_signal_date in {tracking_path}.")
    last_date = parse_iso_date(last_date_text)
    if target_date < last_date:
        raise ValueError(f"Target date {target_date} precedes completed tracking date {last_date}.")
    missing: list[date] = []
    cursor = last_date + timedelta(days=1)
    while cursor < target_date:
        if is_twse_trading_day(cursor):
            missing.append(cursor)
        cursor += timedelta(days=1)
    return missing


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Resolve whether a Taiwan market date is an official TWSE trading day."
    )
    parser.add_argument("--date", default="", help="Target date in YYYY-MM-DD. By default, use the latest completed Taiwan market day: today from 18:00 Taipei time, otherwise yesterday.")
    parser.add_argument("--github-output", type=Path, help="Optional GitHub Actions output file.")
    parser.add_argument("--missing-since-tracking", type=Path, help="List trading dates after the tracker's last completed date and before --date.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    target_date = resolve_target_date(args.date)
    is_trading_day = is_twse_trading_day(target_date)
    print(f"Target market date: {target_date.isoformat()}")
    print(f"TWSE trading day: {'yes' if is_trading_day else 'no'}")
    if args.github_output:
        write_github_output(args.github_output, target_date, is_trading_day)
    if args.missing_since_tracking:
        missing = missing_trading_dates(args.missing_since_tracking, target_date)
        dates_text = ",".join(item.isoformat() for item in missing)
        print(f"Missing trading dates: {dates_text or '(none)'}")
        if args.github_output:
            with args.github_output.open("a", encoding="utf-8") as output:
                output.write(f"missing_dates={dates_text}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
