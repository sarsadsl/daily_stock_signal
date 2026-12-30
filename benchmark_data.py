#!/usr/bin/env python3
"""0050 benchmark CSV loading, continuous split adjustment, and daily sync helpers."""

from __future__ import annotations

import csv
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from fetch_daily_trades import FIELDS
from run_market_backtest import Row, read_rows

DEFAULT_DATA_DIR = Path("data")
DEFAULT_BENCHMARK_FILENAME = "benchmark_0050_latest.csv"


def find_benchmark_csvs(data_dir: Path = DEFAULT_DATA_DIR) -> list[Path]:
    """Locate 0050 benchmark CSV files ordered from oldest/lowest priority to latest."""
    candidates: list[Path] = []
    if data_dir.exists():
        candidates.extend(sorted(data_dir.glob("benchmark_0050_*.csv")))
        twse_dir = data_dir / "all_twse"
        if twse_dir.exists():
            candidates.extend(sorted(twse_dir.glob("0050_*.csv")))
    # Ensure benchmark_0050_latest.csv takes precedence if overlapping dates exist.
    latest_path = data_dir / DEFAULT_BENCHMARK_FILENAME
    ordered = [path for path in candidates if path != latest_path]
    if latest_path.exists():
        ordered.append(latest_path)
    return ordered


def load_benchmark_series(
    data_dir: Path = DEFAULT_DATA_DIR,
    csv_path: Path | None = None,
) -> tuple[list[Row], dict[str, int]]:
    """Load deduplicated 0050 benchmark rows and date-index mapping sorted by date."""
    paths = [csv_path] if csv_path is not None else find_benchmark_csvs(data_dir)
    by_date: dict[str, Row] = {}
    for path in paths:
        if not path.exists():
            continue
        for row in read_rows(path):
            by_date[row.date] = row
    if not by_date:
        return [], {}
    rows = [by_date[key] for key in sorted(by_date)]
    dates = {row.date: index for index, row in enumerate(rows)}
    return rows, dates


def _read_raw_csv_dict(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8-sig", newline="") as csvfile:
        return list(csv.DictReader(csvfile))


def _write_raw_csv_dict(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in FIELDS})


def sync_benchmark_row(
    daily_row: dict[str, Any] | None,
    target_date: date,
    data_dir: Path = DEFAULT_DATA_DIR,
    keep_days: int = 730,
) -> Path | None:
    """Merge a daily 0050 row into data/benchmark_0050_latest.csv, preserving history."""
    if not daily_row:
        return None

    target_path = data_dir / DEFAULT_BENCHMARK_FILENAME
    merged: dict[str, dict[str, Any]] = {}
    for path in find_benchmark_csvs(data_dir):
        if not path.exists():
            continue
        for row in _read_raw_csv_dict(path):
            row_date = str(row.get("date") or "").strip()
            if row_date:
                merged[row_date] = row

    row_date = str(daily_row.get("date") or target_date.isoformat()).strip()
    if row_date:
        row_copy = dict(daily_row)
        if not row_copy.get("stock_name"):
            row_copy["stock_name"] = "元大台灣50"
        if not row_copy.get("stock_no"):
            row_copy["stock_no"] = "0050"
        if not row_copy.get("market"):
            row_copy["market"] = "twse"
        merged[row_date] = row_copy

    cutoff = (target_date - timedelta(days=keep_days)).isoformat()
    filtered = [merged[key] for key in sorted(merged) if key >= cutoff]
    _write_raw_csv_dict(target_path, filtered)
    return target_path


def continuous_benchmark_closes(rows: list[Row], split_ratio_threshold: float = 0.45) -> list[float]:
    """Return split-adjusted 0050 closes scaled to the latest price level.

    Handles events like the June 2025 1-for-4 0050 ETF split (approx. 0.25x drop)
    by rescaling pre-split closes so moving averages and regime filters remain continuous.
    """
    if not rows:
        return []
    adjusted = [float(row.close) for row in rows]
    factor = 1.0
    # Walk backwards from the latest bar and rescale pre-split history into today's units.
    for index in range(len(rows) - 1, 0, -1):
        prev_close = float(rows[index - 1].close)
        curr_close = float(rows[index].close)
        if prev_close > 0 and curr_close > 0 and (curr_close / prev_close) <= split_ratio_threshold:
            # Estimate clean integer split ratio when close to 1:N (e.g. 4.0 in 2025-06-18).
            raw_ratio = prev_close / curr_close
            rounded_ratio = round(raw_ratio)
            step_factor = float(rounded_ratio) if rounded_ratio >= 2 and abs(raw_ratio - rounded_ratio) / rounded_ratio <= 0.15 else raw_ratio
            factor *= step_factor
        adjusted[index - 1] = adjusted[index - 1] / factor if index - 1 < len(rows) - 1 else adjusted[index - 1]
    # Re-apply cleanly via per-index cumulative backward factors.
    factors = [1.0] * len(rows)
    running = 1.0
    for index in range(len(rows) - 1, 0, -1):
        prev_close = float(rows[index - 1].close)
        curr_close = float(rows[index].close)
        if prev_close > 0 and curr_close > 0 and (curr_close / prev_close) <= split_ratio_threshold:
            raw_ratio = prev_close / curr_close
            rounded_ratio = round(raw_ratio)
            step_factor = float(rounded_ratio) if rounded_ratio >= 2 and abs(raw_ratio - rounded_ratio) / rounded_ratio <= 0.15 else raw_ratio
            running *= step_factor
        factors[index - 1] = running
    return [round(float(row.close) / factor_val, 4) for row, factor_val in zip(rows, factors)]


def _simple_ma(values: list[float], period: int, index: int) -> float | None:
    if index + 1 < period:
        return None
    window = values[index + 1 - period : index + 1]
    return sum(window) / float(period)


def market_regime_snapshot(
    benchmark_rows: list[Row],
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """Evaluate 0050 split-adjusted market regime up to ``as_of_date`` (no lookahead).

    Returns ``gate_open=True`` when 0050 is not available or lacks 60 bars so unit
    tests with synthetic series are not unexpectedly blocked.
    """
    if not benchmark_rows:
        return {
            "as_of_date": as_of_date,
            "state": "UNKNOWN",
            "label": "未載入 0050 基準",
            "gate_open": True,
            "ret_20d": 0.0,
            "summary": "尚未載入 0050 基準資料，維持預設放行。",
        }

    target_idx = len(benchmark_rows) - 1
    if as_of_date:
        matched = [idx for idx, row in enumerate(benchmark_rows) if row.date <= as_of_date]
        if not matched:
            return {
                "as_of_date": as_of_date,
                "state": "UNKNOWN",
                "label": "無對應基準日期",
                "gate_open": True,
                "ret_20d": 0.0,
                "summary": f"基準尚未涵蓋 {as_of_date}，維持預設放行。",
            }
        target_idx = matched[-1]

    adj_closes = continuous_benchmark_closes(benchmark_rows)
    close = adj_closes[target_idx]
    ma20 = _simple_ma(adj_closes, 20, target_idx)
    ma20_5ago = _simple_ma(adj_closes, 20, target_idx - 5) if target_idx >= 5 else None
    ma60 = _simple_ma(adj_closes, 60, target_idx)
    c_20ago = adj_closes[target_idx - 20] if target_idx >= 20 else None
    ret_20d = round((close / c_20ago - 1.0) * 100.0, 2) if c_20ago else 0.0
    slope5 = round((ma20 / ma20_5ago - 1.0) * 100.0, 2) if ma20 and ma20_5ago else None

    if ma20 is None or ma60 is None or slope5 is None:
        return {
            "as_of_date": benchmark_rows[target_idx].date,
            "state": "UNKNOWN",
            "label": "基準均線暖機中",
            "gate_open": True,
            "close": round(close, 2),
            "ma20": round(ma20, 2) if ma20 else None,
            "ma60": round(ma60, 2) if ma60 else None,
            "ma20_slope5_pct": slope5,
            "ret_20d": ret_20d,
            "summary": "0050 均線天數不足 65 日，維持預設放行。",
        }

    if close > ma20 > ma60 and slope5 > 0:
        state = "STRICT_BULL"
        label = "多頭順風（開火）"
        gate_open = True
        summary = "0050 站穩月線與季線且均線多頭上揚，Pullback 與 RS 領先突破總開關開啟。"
    elif close < ma20 and close < ma60 and slope5 <= 0:
        state = "STRICT_BEAR"
        label = "空頭逆風（總開關關閉）"
        gate_open = False
        summary = "0050 跌破月線與季線且月線下彎，總開關已暫停 Pullback 新建單，僅提供空頭深度超跌觀察。"
    else:
        state = "DEFENSIVE"
        label = "震盪防禦（總開關關閉）"
        gate_open = False
        summary = "0050 處於均線修正／震盪防禦期，總開關已暫停 Pullback 新建單以避免盤頭接刀。"

    return {
        "as_of_date": benchmark_rows[target_idx].date,
        "state": state,
        "label": label,
        "gate_open": gate_open,
        "close": round(close, 2),
        "ma20": round(ma20, 2),
        "ma60": round(ma60, 2),
        "ma20_slope5_pct": slope5,
        "ret_20d": ret_20d,
        "summary": summary,
    }

