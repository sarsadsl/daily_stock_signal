#!/usr/bin/env python3
"""Build the MWP-C tracking payload.

The public page is now `mwp_c_strategy.html`. This builder keeps two streams separate:

- daily radar: recalculated after each data refresh, only for today's setup/status
- formal forward records: append-only paper-tracking cohorts keyed by signal date
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import analyze_pullback_pb_v23_independent_lifecycle as pbv23
from analyze_mwp_c_consolidation_parameter_sweep import make_base_exit
from alert_signals import group_matches_for_display
from benchmark_data import load_benchmark_series, market_regime_snapshot
from chip_data import load_chips_window
from analyze_mwp_technical_filter_experiment import BASE_VARIANT, indicator_pack, value_at
from analyze_recent_all_signal_backtest import detect_category
from analyze_recent_breakout_backtest import MIN_SIGNAL_VOLUME_SHARES
from analyze_pullback_pb_v20_fuzzy_addon import retest_ok
from run_market_backtest import STRATEGIES, Row, csv_files, prepare, read_rows
from signal_scoring import signal_score

REPORT_DIR = Path("reports")
BACKTEST_JSON = REPORT_DIR / "mwp_c_return_first_capped.json"
OUT_JSON = REPORT_DIR / "mwp_a_strategy_tracking.json"
FORWARD_JSON = REPORT_DIR / "mwp_c_forward_records.json"

STRATEGY_NAME = "報酬優先上限型主升段回檔策略"
STRATEGY_CODE = "MWP-C"
STRATEGY_CODE_MEANING = "報酬優先上限型主升段回檔策略"
ENTRY_DISCOUNT_PCT = 0.02
BASE_HARD_STOP_PCT = 0.07
BREAKEVEN_LOCK_TRIGGER_PCT = 0.15
BREAKEVEN_FLOOR_PCT = 0.008
ADDON_CATASTROPHIC_CLOSE_PCT = 0.15
ADDON_LIMIT_PER_MOTHER = int(BASE_VARIANT["max_addons"])
ADDON_MA20_BAND_PCT = float(BASE_VARIANT["ma20_band_pct"])
ADDON_MIN_WAIT = 2
ADDON_MAX_WAIT = 8
COOLDOWN_TRADING_DAYS = 10
BASE_EXIT_POLICY = make_base_exit(30, "high")
FORWARD_ACTIVE_STATUSES = {"持有中", "已進場", "open"}
FORWARD_PENDING_STATUSES = {"待次日開盤", "pending_next_open"}
FORWARD_FAILED_ENTRY_STATUSES = {"次日開盤未達進場條件", "entry_filter_failed"}
FORWARD_DUPLICATE_STATUS = "同股生命週期重複建單（已排除）"


SeriesMap = dict[tuple[str, str], tuple[list[Row], dict[str, list[float | None]], dict[str, int]]]

LEGACY_STATUS_MAP = {
    "pending_next_open": "待次日開盤",
    "open": "持有中",
    "exited": "已出場",
    "entry_filter_failed": "次日開盤未達進場條件",
}


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def normalize_status_text(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return LEGACY_STATUS_MAP.get(value, value)


def compact_summary(summary: dict[str, Any] | None) -> dict[str, Any]:
    if not summary:
        return {}
    return {
        key: summary.get(key)
        for key in (
            "trades",
            "units",
            "signals",
            "win_rate_pct",
            "avg_return_pct",
            "median_return_pct",
            "capital_return_pct",
            "best_return_pct",
            "worst_return_pct",
            "unresolved",
            "total_pnl",
            "capital_used",
        )
        if key in summary
    }


def stock_label(row: dict[str, Any]) -> str:
    name = row.get("stock_name") or ""
    return f"{row.get('stock_no', '')} {name}".strip()


def stock_key(row: dict[str, Any]) -> tuple[str, str]:
    return (str(row.get("market") or "").upper(), str(row.get("stock_no") or ""))


def lifecycle_key(row: dict[str, Any]) -> tuple[str, str, str]:
    return (*stock_key(row), str(row.get("signal_date") or ""))


def compact_unit(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "market": row.get("market"),
        "stock_no": row.get("stock_no"),
        "stock_name": row.get("stock_name"),
        "label": stock_label(row),
        "signal_date": row.get("signal_date"),
        "entry_date": row.get("entry_date"),
        "entry_price": row.get("entry_price"),
        "exit_date": row.get("exit_date"),
        "exit_price": row.get("exit_price"),
        "exit_reason": row.get("exit_reason"),
        "return_pct": row.get("return_pct"),
        "pnl": row.get("pnl"),
        "unit_type": row.get("unit_type"),
        "addon_number": row.get("addon_number"),
        "unresolved": bool(row.get("unresolved")),
        "holding_days": row.get("holding_days"),
        "valuation_date": row.get("valuation_date"),
        "latest_close": row.get("latest_close"),
        "historical_source_as_of_date": row.get("historical_source_as_of_date"),
        "source": row.get("source", "historical_backtest_mwp_c"),
    }


def compact_package(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "market": row.get("market"),
        "stock_no": row.get("stock_no"),
        "stock_name": row.get("stock_name"),
        "label": stock_label(row),
        "signal_date": row.get("signal_date"),
        "entry_date": row.get("entry_date"),
        "base_return_pct": row.get("base_return_pct"),
        "base_exit_date": row.get("base_exit_date"),
        "base_exit_reason": row.get("base_exit_reason"),
        "addon_count": row.get("addon_count"),
        "total_units": row.get("total_units"),
        "package_return_pct": row.get("package_return_pct"),
        "total_pnl": row.get("total_pnl"),
        "unresolved": bool(row.get("unresolved")),
        "source": "historical_backtest_mwp_c",
    }


def make_series_map() -> SeriesMap:
    output: SeriesMap = {}
    for path in csv_files():
        rows = read_rows(path)
        if len(rows) < 80:
            continue
        key = (rows[-1].market.upper(), rows[-1].stock_no)
        output[key] = (rows, prepare(rows), {row.date: index for index, row in enumerate(rows)})
    return output


def find_series(series: SeriesMap, market: str, stock_no: str) -> tuple[list[Row], dict[str, list[float | None]], dict[str, int]] | None:
    return pbv23.find_series(series, market, stock_no)


def latest_market_date(series: SeriesMap) -> str | None:
    dates = sorted({rows[-1].date for rows, _, _ in series.values() if rows})
    return dates[-1] if dates else None


def ma20_slope5_pct(rows: list[Row], index: int) -> float | None:
    indicators = indicator_pack(rows)
    ma20 = value_at(indicators["ma20"], index)
    ma20_5 = value_at(indicators["ma20"], index - 5)
    if not ma20 or not ma20_5:
        return None
    return round((ma20 / ma20_5 - 1) * 100, 4)


def make_match(path: Path, rows: list[Row], indicators: dict[str, list[float | None]], index: int, strategy: str, reason: str) -> dict[str, Any]:
    row = rows[index]
    return {
        "market": row.market.upper(),
        "stock_no": row.stock_no,
        "stock_name": row.stock_name,
        "date": row.date,
        "strategy": strategy,
        "reason": reason,
        **signal_score(rows, indicators, index, reason),
        "close": row.close,
        "volume": row.volume,
        "ma5": indicators["ma5"][index],
        "ma10": indicators["ma10"][index],
        "ma20": indicators["ma20"][index],
        "ma60": indicators["ma60"][index],
        "source": str(path),
        "row_index": index,
    }


def latest_pullback_matches(target_date: str) -> list[dict[str, Any]]:
    raw_matches: list[dict[str, Any]] = []
    path_by_stock: dict[tuple[str, str], Path] = {}
    for path in csv_files():
        rows = read_rows(path)
        if len(rows) < 80 or rows[-1].date != target_date:
            continue
        indicators = prepare(rows)
        index = len(rows) - 1
        path_by_stock[(rows[-1].market.upper(), rows[-1].stock_no)] = path
        if rows[index].volume < MIN_SIGNAL_VOLUME_SHARES:
            continue
        for strategy_name, signal in STRATEGIES.items():
            reason = signal(rows, indicators, index)
            if reason:
                raw_matches.append(make_match(path, rows, indicators, index, strategy_name, reason))

    grouped = group_matches_for_display(raw_matches)
    pullbacks = [item for item in grouped if detect_category(item) == "pullback"]
    for item in pullbacks:
        item["source"] = str(path_by_stock.get((str(item.get("market")).upper(), str(item.get("stock_no"))), item.get("source", "")))
        item["row_index"] = len(read_rows(Path(item["source"]))) - 1 if item.get("source") else item.get("row_index")
    return pullbacks


def active_package_by_stock(packages: list[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    output: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for package in packages:
        if package.get("unresolved"):
            output.setdefault(stock_key(package), []).append(package)
    return output


def historical_unit_key(row: dict[str, Any]) -> tuple[str, str, str]:
    """Return the mother-lifecycle key shared by a base and its add-ons."""

    return lifecycle_key(row)


def historical_unit_refresh_failure(row: dict[str, Any], reason: str) -> dict[str, Any]:
    """Keep an historical unit visible when its continuation cannot be calculated."""

    return {
        **row,
        "source": "historical_backtest_mwp_c_continued",
        "historical_refresh_status": reason,
    }


def _resolve_benchmark(
    benchmark_rows: list[Row] | None,
    benchmark_dates: dict[str, int] | None,
) -> tuple[list[Row], dict[str, int]]:
    if benchmark_rows is not None and benchmark_dates is not None:
        return benchmark_rows, benchmark_dates
    return load_benchmark_series()


def apply_breakeven_lock(
    entry: Row,
    rows: list[Row],
    entry_index: int,
    confirm_index: int | None,
    base_exit_data: dict[str, Any],
    lock_trigger_pct: float = BREAKEVEN_LOCK_TRIGGER_PCT,
    floor_pct: float = BREAKEVEN_FLOOR_PCT,
) -> dict[str, Any]:
    """After confirmation and >=15% unrealized gain, ratchet hard stop floor to +0.8% breakeven."""
    if confirm_index is None or entry.open <= 0:
        return base_exit_data
    base_exit_date = str(base_exit_data.get("exit_date") or rows[-1].date)
    breakeven_floor = entry.open * (1.0 + floor_pct)
    armed = False
    for index in range(entry_index, len(rows)):
        bar = rows[index]
        if bar.date > base_exit_date and not base_exit_data.get("unresolved"):
            break
        holding_days = index - entry_index + 1
        if armed:
            if bar.open <= breakeven_floor:
                ret = round((bar.open / entry.open - 1.0) * 100.0, 2)
                return {
                    **base_exit_data,
                    "exit_date": bar.date,
                    "exit_price": round(bar.open, 4),
                    "holding_days": holding_days,
                    "return_pct": ret,
                    "pnl": round(100_000 * ret / 100.0),
                    "exit_reason": "base_breakeven_gap_lock",
                    "unresolved": False,
                }
            if bar.low <= breakeven_floor:
                ret = round(floor_pct * 100.0, 2)
                return {
                    **base_exit_data,
                    "exit_date": bar.date,
                    "exit_price": round(breakeven_floor, 4),
                    "holding_days": holding_days,
                    "return_pct": ret,
                    "pnl": round(100_000 * ret / 100.0),
                    "exit_reason": "base_breakeven_lock",
                    "unresolved": False,
                }
        if index >= confirm_index and (bar.high / entry.open - 1.0) >= lock_trigger_pct:
            armed = True
    return base_exit_data


def _compute_atr14_at(rows: list[Row], idx: int) -> float:
    start = max(1, idx - 13)
    trs: list[float] = []
    for k in range(start, idx + 1):
        bar = rows[k]
        prev_c = rows[k - 1].close
        trs.append(max(bar.high - bar.low, abs(bar.high - prev_c), abs(bar.low - prev_c)))
    return (sum(trs) / len(trs)) if trs else (rows[idx].close * 0.03)


def _compute_ma_at(rows: list[Row], period: int, idx: int) -> float | None:
    if idx + 1 < period:
        return None
    return sum(r.close for r in rows[idx + 1 - period : idx + 1]) / float(period)


def _compute_market_chip_flow(
    series: SeriesMap,
    chips_dates: list[str],
    chips_by_date: dict[str, dict[str, list[int]]],
    target_date: str,
) -> dict[str, Any]:
    """計算全市場外資＋投信近 1 日／5 日／10 日累計淨買賣超（億元）。"""
    if not chips_dates or target_date not in chips_by_date:
        return {
            "available": False,
            "as_of_date": None,
            "net_1d_billion": None,
            "net_5d_billion": None,
            "net_10d_billion": None,
            "days_covered": 0,
            "state": "NO_CHIP_DATA",
            "label": "無籌碼資料",
        }

    recent_dates = chips_dates[-10:]
    daily_flows: list[tuple[str, float]] = []
    for d_str in recent_dates:
        day_map = chips_by_date.get(d_str) or {}
        total_ntd = 0.0
        for stock_key_str, vals in day_map.items():
            if ":" not in stock_key_str or len(vals) < 2:
                continue
            mkt, code = stock_key_str.split(":", 1)
            bundle = series.get((mkt, code))
            if not bundle:
                continue
            rows, _, dates = bundle
            r_idx = dates.get(d_str)
            if r_idx is None:
                continue
            close_px = rows[r_idx].close
            if close_px > 0:
                total_ntd += (vals[0] + vals[1]) * close_px
        daily_flows.append((d_str, total_ntd / 1e8))

    net_1d = round(daily_flows[-1][1], 1) if daily_flows else 0.0
    net_5d = round(sum(v for _, v in daily_flows[-5:]), 1) if daily_flows else 0.0
    net_10d = round(sum(v for _, v in daily_flows), 1) if daily_flows else 0.0

    if net_10d > -200.0:
        state = "ELITE_OPEN"
        label = "外投健康偏多（> -200億）"
    elif net_10d > -800.0:
        state = "CAUTIOUS_SCALE"
        label = "外投溫和調節（-800億～-200億）"
    else:
        state = "OUTFLOW_ALERT"
        label = "外投大幅撤退警戒（≤ -800億）"

    return {
        "available": True,
        "as_of_date": recent_dates[-1],
        "net_1d_billion": net_1d,
        "net_5d_billion": net_5d,
        "net_10d_billion": net_10d,
        "days_covered": len(daily_flows),
        "state": state,
        "label": label,
    }


def _extract_stock_chips(
    stock_key_str: str,
    stock_no: str,
    bar_volume: float,
    chips_dates: list[str],
    chips_by_date: dict[str, dict[str, list[int]]],
    tdcc_latest: dict[str, Any],
    has_today_chips: bool,
) -> dict[str, Any]:
    """提取單一標的當日與近 5 日三大法人、融資融券、當沖比與集保 400張／1000張大戶% 指標。"""
    tdcc_stocks = tdcc_latest.get("stocks") or {}
    tdcc_row = tdcc_stocks.get(stock_no)
    tdcc_400_pct = float(tdcc_row[0]) if tdcc_row and len(tdcc_row) >= 1 and tdcc_row[0] is not None else None
    tdcc_1000_pct = float(tdcc_row[1]) if tdcc_row and len(tdcc_row) >= 2 and tdcc_row[1] is not None else None
    tdcc_400_chg = float(tdcc_row[3]) if tdcc_row and len(tdcc_row) >= 4 and tdcc_row[3] is not None else None
    tdcc_date = tdcc_latest.get("date")

    if not has_today_chips:
        return {
            "has_chips": False,
            "foreign_net_lots": None,
            "trust_net_lots": None,
            "dealer_net_lots": None,
            "inst_net_lots": None,
            "inst_5d_lots": None,
            "margin_5d_chg": None,
            "short_1d_chg": None,
            "short_5d_chg": None,
            "margin_bal": None,
            "short_bal": None,
            "short_ratio_pct": None,
            "short_5d_growth_pct": None,
            "daytrade_pct": None,
            "tdcc_400_pct": tdcc_400_pct,
            "tdcc_1000_pct": tdcc_1000_pct,
            "tdcc_400_chg": tdcc_400_chg,
            "tdcc_date": tdcc_date,
        }

    recent_5 = chips_dates[-5:]
    cur_date = chips_dates[-1]
    rec0 = (chips_by_date.get(cur_date) or {}).get(stock_key_str) or [0, 0, 0, 0, 0, 0, 0, 0]
    f0, t0, d0, _mc0, mb0, sc0, sb0, dt0 = (rec0 + [0] * 8)[:8]

    inst_5d_shares = 0
    margin_5d_chg = 0
    short_5d_chg = 0
    for d_str in recent_5:
        r = (chips_by_date.get(d_str) or {}).get(stock_key_str)
        if not r:
            continue
        r8 = (r + [0] * 8)[:8]
        inst_5d_shares += r8[0] + r8[1] + r8[2]
        margin_5d_chg += r8[3]
        short_5d_chg += r8[5]

    sb_5ago = max(0, sb0 - short_5d_chg)
    if sb_5ago > 0:
        short_5d_growth_pct = round(((sb0 - sb_5ago) / float(sb_5ago)) * 100.0, 1)
    elif sb0 >= 200:
        short_5d_growth_pct = 100.0
    else:
        short_5d_growth_pct = 0.0

    short_ratio_pct = round((sb0 / float(mb0)) * 100.0, 1) if mb0 > 0 else 0.0
    daytrade_pct = round((dt0 / float(bar_volume)) * 100.0, 1) if bar_volume > 0 and dt0 > 0 else 0.0

    return {
        "has_chips": True,
        "foreign_net_lots": round(f0 / 1000.0, 1),
        "trust_net_lots": round(t0 / 1000.0, 1),
        "dealer_net_lots": round(d0 / 1000.0, 1),
        "inst_net_lots": round((f0 + t0 + d0) / 1000.0, 1),
        "inst_5d_lots": round(inst_5d_shares / 1000.0, 1),
        "margin_5d_chg": int(margin_5d_chg),
        "short_1d_chg": int(sc0),
        "short_5d_chg": int(short_5d_chg),
        "margin_bal": int(mb0),
        "short_bal": int(sb0),
        "short_ratio_pct": short_ratio_pct,
        "short_5d_growth_pct": short_5d_growth_pct,
        "daytrade_pct": daytrade_pct,
        "tdcc_400_pct": tdcc_400_pct,
        "tdcc_1000_pct": tdcc_1000_pct,
        "tdcc_400_chg": tdcc_400_chg,
        "tdcc_date": tdcc_date,
    }


def build_regime_engine_radar(
    series: SeriesMap,
    target_date: str,
    regime: dict[str, Any],
    chips_window: tuple[list[str], dict[str, dict[str, list[int]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """純做多四核籌碼雷達 3.0（雙層分級：💎 S級精銳 + 🚀 A級擴量）。

    經 2024–2026 完整三年全市場 2,002 檔（IS 訓練期＋2026 下半年嚴格 OOS Walk-Forward）
    與 1.0% 雙倍滑價實測驗證：
    - 💎 S級精銳（U5/U2 標準）：482~502 筆、PF 2.51~2.60（雙倍滑價 2.34~2.42）、三年淨利 +311萬~+314萬、MDD -10.5%、P/DD 5.93；OOS 半年 PF 4.89、淨利 +27.7 萬
    - 🚀 A級擴量（E1/E7 標準）：804~900 筆、PF 2.08~2.10（雙倍滑價 1.93~1.95）、三年淨利 +378萬~+438萬、P/DD 4.78~5.36；OOS 半年 38~57 筆均正報酬

    四大純做多核心：
    1) Stage-2 120日大起漲（首破120日高＋三大法人買超＋低當沖過熱濾網）
    2) RB25 高檔回測守季線再突破（回測5%~22%守季線再破25日高＋法人買超）
    3) Q7 高券資比融券軋空點火（券資比>=8%/12%＋5日融券增＋5日法人買＋帶量破5日高）
    4) Q3 資減券增法人買（破20日高＋法人買＋5日融資減＋融券大增）
    """
    if chips_window is None:
        chips_dates, chips_by_date, tdcc_latest = load_chips_window(target_date, window_days=20)
    else:
        chips_dates, chips_by_date, tdcc_latest = chips_window

    has_today_chips = bool(chips_dates and target_date in chips_by_date)
    market_chip_flow = _compute_market_chip_flow(series, chips_dates, chips_by_date, target_date)

    # 第一階段：計算全市場橫斷面 RS 百分位（20日與60日等權混合）以及全市場站上 MA20 廣度（b20）
    rs_scores: list[tuple[float, tuple[str, str]]] = []
    breadth_above_ma20 = 0
    breadth_valid = 0
    for key, (rows, indicators, dates) in series.items():
        idx = dates.get(target_date)
        if idx is None or idx < 65:
            continue
        c0 = rows[idx].close
        c20 = rows[idx - 20].close
        c60 = rows[idx - 60].close
        ma20_v = indicators.get("ma20", [None])[idx]
        ma60_v = indicators.get("ma60", [None])[idx]
        if ma20_v is not None and ma60_v is not None:
            breadth_valid += 1
            if c0 > float(ma20_v):
                breadth_above_ma20 += 1
        if c20 > 0 and c60 > 0:
            rs_scores.append((0.5 * (c0 / c20 - 1.0) + 0.5 * (c0 / c60 - 1.0), key))
    rs_scores.sort(key=lambda item: item[0])
    total_ranked = len(rs_scores)
    rs_pct_map: dict[tuple[str, str], float] = {
        key: round(((rank_idx + 1) / total_ranked) * 100.0, 1)
        for rank_idx, (_, key) in enumerate(rs_scores)
    } if total_ranked else {}
    breadth_ma20_pct = round((breadth_above_ma20 / breadth_valid) * 100.0, 1) if breadth_valid else 0.0
    breadth_overheat = breadth_ma20_pct >= 58.0

    stage2_candidates: list[dict[str, Any]] = []
    rebreakout_candidates: list[dict[str, Any]] = []
    squeeze_candidates: list[dict[str, Any]] = []

    # 3.1 乾淨對齊版候選（修復 Q3 首破20高 + RB25 量縮濾網 + Q7 破5日最高 + 嚴格60日天量）
    clean_stage2_candidates: list[dict[str, Any]] = []
    clean_rebreakout_candidates: list[dict[str, Any]] = []
    clean_squeeze_candidates: list[dict[str, Any]] = []

    # 逐檔紀錄兩版差異診斷資料（用於產出「誰被略掉 / 新增 / 改分級」與精確原因）
    v30_record_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    v31_record_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    diag_by_stock: dict[tuple[str, str], dict[str, Any]] = {}

    for key, (rows, indicators, dates) in series.items():
        market, stock_no = key
        idx = dates.get(target_date)
        if idx is None or idx < 125:
            continue
        bar = rows[idx]
        turnover_m = (bar.close * bar.volume) / 1_000_000.0
        if turnover_m < 80.0 or bar.volume < 500_000:
            continue
        rs_pct = rs_pct_map.get(key, 0.0)
        if rs_pct < 75.0:
            continue

        ma10 = indicators.get("ma10", [None])[idx]
        ma20 = indicators.get("ma20", [None])[idx]
        ma60 = indicators.get("ma60", [None])[idx]
        ma60_10 = indicators.get("ma60", [None])[idx - 10] if idx >= 10 else None
        ma120 = _compute_ma_at(rows, 120, idx)
        avg_vol20 = sum(r.volume for r in rows[idx - 20 : idx]) / 20.0
        avg_vol5 = sum(r.volume for r in rows[idx - 5 : idx]) / 5.0
        if avg_vol20 <= 0 or None in (ma10, ma20, ma60, ma60_10, ma120):
            continue
        if not (bar.close > float(ma10) > float(ma20) > float(ma60) >= float(ma120) * 0.98 and float(ma60) > float(ma60_10)):
            continue

        prev_c = rows[idx - 1].close
        span = bar.high - bar.low
        if prev_c <= 0 or span <= 0 or bar.close <= bar.open:
            continue
        day_ret = bar.close / prev_c - 1.0
        clv = (bar.close - bar.low) / span
        if clv < 0.68:
            continue
        vol_ratio = bar.volume / avg_vol20
        vma5_ratio = avg_vol5 / avg_vol20
        ext60 = bar.close / float(ma60) - 1.0
        max_vol60 = max(r.volume for r in rows[idx - 60 : idx])
        is_60d_blowoff_v30 = (bar.volume >= max_vol60 * 1.15) and (vol_ratio >= 4.5)
        is_60d_blowoff_strict = bar.volume > max_vol60

        atr14 = _compute_atr14_at(rows, idx)
        init_stop_dist = min(bar.close * 0.085, max(bar.close * 0.045, atr14 * 2.4))
        init_stop_price = round(bar.close - init_stop_dist, 2)
        init_stop_pct = round((init_stop_dist / bar.close) * 100.0, 1) if bar.close > 0 else 8.5
        pyramid_trigger_price = round(bar.close * 1.12, 2)

        stock_key_str = f"{market}:{stock_no}"
        chips = _extract_stock_chips(
            stock_key_str,
            stock_no,
            bar.volume,
            chips_dates,
            chips_by_date,
            tdcc_latest,
            has_today_chips,
        )
        inst_ok = (not has_today_chips) or ((chips["inst_net_lots"] or 0.0) > 0.0)
        dtr = float(chips["daytrade_pct"] or 0.0)
        broker_url = f"https://www.wantgoo.com/stock/{stock_no}/major-investors/main-trend"

        def _base_item(tier: str, engine_code: str, max_gap_pct: float, extra: dict[str, Any]) -> dict[str, Any]:
            tier_label = "💎 S級精銳" if tier == "S" else "🚀 A級擴量"
            entry_zone = f"{round(bar.close * 0.985, 2)}~{round(bar.close * (1.0 + max_gap_pct / 100.0), 2)}"
            return {
                "market": market,
                "stock_no": stock_no,
                "stock_name": bar.stock_name,
                "label": f"{stock_no} {bar.stock_name}".strip(),
                "date": bar.date,
                "engine": engine_code,
                "tier": tier,
                "tier_label": tier_label,
                "close": round(bar.close, 2),
                "day_ret_pct": round(day_ret * 100.0, 2),
                "clv": round(clv, 2),
                "turnover_m": round(turnover_m, 1),
                "rs_pct": rs_pct,
                "volume_ratio": round(vol_ratio, 2),
                "vma5_ratio": round(vma5_ratio, 2),
                "ext60_pct": round(ext60 * 100.0, 1),
                "atr14": round(atr14, 2),
                "init_stop_price": init_stop_price,
                "init_stop_pct": init_stop_pct,
                "pyramid_trigger_price": pyramid_trigger_price,
                "entry_zone": entry_zone,
                "max_gap_pct": max_gap_pct,
                "broker_url": broker_url,
                **chips,
                **extra,
            }

        prev_120_hi = max(r.close for r in rows[idx - 120 : idx])
        prev_day_120_hi = max(r.close for r in rows[idx - 121 : idx - 1])
        is_120_first = (bar.close > prev_120_hi) and (rows[idx - 1].close <= prev_day_120_hi)

        prev_5_close_hi = max(r.close for r in rows[idx - 5 : idx])
        prev_5_high_hi = max(r.high for r in rows[idx - 5 : idx])
        prev_20_hi = max(r.close for r in rows[idx - 20 : idx])
        prev_day_20_hi = max(r.close for r in rows[idx - 21 : idx - 1])
        is_20_first = (bar.close > prev_20_hi) and (rows[idx - 1].close <= prev_day_20_hi)

        diag_by_stock[key] = {
            "close": round(bar.close, 2),
            "prev_close": round(rows[idx - 1].close, 2),
            "vol": int(bar.volume),
            "max_vol60": int(max_vol60),
            "is_60d_blowoff_strict": is_60d_blowoff_strict,
            "is_60d_blowoff_v30": is_60d_blowoff_v30,
            "vma5_ratio": round(vma5_ratio, 2),
            "vol_ratio": round(vol_ratio, 2),
            "clv": round(clv, 2),
            "turnover_m": round(turnover_m, 1),
            "rs_pct": rs_pct,
            "day_ret_pct": round(day_ret * 100.0, 2),
            "ext60_pct": round(ext60 * 100.0, 1),
            "dtr": round(dtr, 1),
            "prev_5_close_hi": round(prev_5_close_hi, 2),
            "prev_5_high_hi": round(prev_5_high_hi, 2),
            "prev_20_hi": round(prev_20_hi, 2),
            "prev_day_20_hi": round(prev_day_20_hi, 2),
            "is_20_first": is_20_first,
            "short_1d": int(chips["short_1d_chg"] or 0) if has_today_chips else 0,
            "short_5d": int(chips["short_5d_chg"] or 0) if has_today_chips else 0,
            "short_5d_g": float(chips["short_5d_growth_pct"] or 0.0) if has_today_chips else 0.0,
        }

        # ------------------------------------------------------------------
        # 1. Stage-2 120日大起漲（3.0 現行原版 vs 3.1 乾淨對齊版）
        # ------------------------------------------------------------------
        if is_120_first and ext60 <= 0.30 and inst_ok:
            # 3.0 現行原版
            if not is_60d_blowoff_v30:
                is_s_30 = (
                    rs_pct >= 82.0
                    and turnover_m >= 100.0
                    and bar.volume >= 800_000
                    and clv >= 0.72
                    and day_ret >= 0.030
                    and vol_ratio >= 1.5
                    and vma5_ratio >= 0.90
                    and (not has_today_chips or dtr <= 50.0)
                )
                is_a_30 = (
                    rs_pct >= 80.0
                    and turnover_m >= 80.0
                    and clv >= 0.70
                    and day_ret >= 0.030
                    and vol_ratio >= 1.4
                    and vma5_ratio >= 0.85
                    and (not has_today_chips or dtr <= 52.0)
                )
                if is_s_30 or is_a_30:
                    tier = "S" if is_s_30 else "A"
                    max_gap = 1.5 if is_s_30 else 2.0
                    item_30 = _base_item(
                        tier,
                        "STAGE2_120",
                        max_gap,
                        {
                            "entry_hint": (
                                f"限開盤≤+{max_gap}%｜止損 {init_stop_price} (-{init_stop_pct}%)｜"
                                f"+10%保本與3.8×ATR吊燈｜達 {pyramid_trigger_price} (+12%) 零風險加碼1單位"
                            ),
                        },
                    )
                    stage2_candidates.append(item_30)
                    v30_record_map[(market, stock_no, "STAGE2_120")] = item_30

            # 3.1 乾淨對齊版（嚴格60日天量；S級對齊 Archive U5：vol>=500k、量比>=1.4）
            if not is_60d_blowoff_strict:
                is_s_31 = (
                    rs_pct >= 82.0
                    and turnover_m >= 100.0
                    and bar.volume >= 500_000
                    and clv >= 0.72
                    and day_ret >= 0.030
                    and vol_ratio >= 1.4
                    and vma5_ratio >= 0.90
                    and (not has_today_chips or dtr <= 50.0)
                )
                is_a_31 = (
                    rs_pct >= 80.0
                    and turnover_m >= 80.0
                    and clv >= 0.70
                    and day_ret >= 0.030
                    and vol_ratio >= 1.4
                    and vma5_ratio >= 0.85
                    and (not has_today_chips or dtr <= 52.0)
                )
                if is_s_31 or is_a_31:
                    tier = "S" if is_s_31 else "A"
                    max_gap = 1.5 if is_s_31 else 2.0
                    item_31 = _base_item(
                        tier,
                        "STAGE2_120",
                        max_gap,
                        {
                            "entry_hint": (
                                f"限開盤≤+{max_gap}%｜止損 {init_stop_price} (-{init_stop_pct}%)｜"
                                f"+10%保本與3.8×ATR吊燈｜達 {pyramid_trigger_price} (+12%) 零風險加碼1單位（需母單持有中）"
                            ),
                        },
                    )
                    clean_stage2_candidates.append(item_31)
                    v31_record_map[(market, stock_no, "STAGE2_120")] = item_31

        # ------------------------------------------------------------------
        # 2. RB25 高檔回測守季線再突破（3.0 現行原版 vs 3.1 乾淨對齊版）
        # ------------------------------------------------------------------
        if not is_120_first and ext60 <= 0.35 and inst_ok:
            prev_25_hi = max(r.close for r in rows[idx - 25 : idx])
            prev_day_25_hi = max(r.close for r in rows[idx - 26 : idx - 1])
            if bar.close > prev_25_hi and rows[idx - 1].close <= prev_day_25_hi:
                peak_idx = max(range(idx - 25, idx - 3), key=lambda k: rows[k].high)
                peak_hi = rows[peak_idx].high
                pb_low = min(r.low for r in rows[peak_idx + 1 : idx])
                pullback_pct = ((peak_hi - pb_low) / peak_hi) * 100.0 if peak_hi > 0 else 0.0
                if 5.0 <= pullback_pct <= 22.0 and pb_low >= float(ma60) * 0.97:
                    # 3.0 現行原版（無 vma5_ratio 量縮濾網、放寬 60 天量）
                    if not is_60d_blowoff_v30:
                        is_s_30 = (
                            rs_pct >= 82.0
                            and turnover_m >= 100.0
                            and bar.volume >= 800_000
                            and clv >= 0.72
                            and day_ret >= 0.030
                            and vol_ratio >= 1.4
                            and (not has_today_chips or dtr <= 50.0)
                        )
                        is_a_30 = (
                            rs_pct >= 80.0
                            and turnover_m >= 80.0
                            and clv >= 0.70
                            and day_ret >= 0.028
                            and vol_ratio >= 1.3
                            and (not has_today_chips or dtr <= 52.0)
                        )
                        if is_s_30 or is_a_30:
                            tier = "S" if is_s_30 else "A"
                            max_gap = 1.5 if is_s_30 else 2.0
                            item_30 = _base_item(
                                tier,
                                "RB25",
                                max_gap,
                                {
                                    "pullback_pct": round(pullback_pct, 1),
                                    "entry_hint": (
                                        f"回測-{round(pullback_pct, 1)}%守季線再破25日高｜限開盤≤+{max_gap}%｜"
                                        f"止損 {init_stop_price}｜達 {pyramid_trigger_price} (+12%) 加碼"
                                    ),
                                },
                            )
                            rebreakout_candidates.append(item_30)
                            v30_record_map[(market, stock_no, "RB25")] = item_30

                    # 3.1 乾淨對齊版（補回 vma5_ratio 量縮濾網、嚴格60日天量與 Archive 100M/800k/0.72/1.4x 門檻）
                    if not is_60d_blowoff_strict:
                        is_s_31 = (
                            rs_pct >= 82.0
                            and turnover_m >= 100.0
                            and bar.volume >= 800_000
                            and clv >= 0.72
                            and day_ret >= 0.030
                            and vol_ratio >= 1.4
                            and vma5_ratio >= 0.90
                            and (not has_today_chips or dtr <= 50.0)
                        )
                        is_a_31 = (
                            rs_pct >= 80.0
                            and turnover_m >= 100.0
                            and bar.volume >= 800_000
                            and clv >= 0.72
                            and day_ret >= 0.025
                            and vol_ratio >= 1.4
                            and vma5_ratio >= 0.85
                            and (not has_today_chips or dtr <= 52.0)
                        )
                        if is_s_31 or is_a_31:
                            tier = "S" if is_s_31 else "A"
                            max_gap = 1.5 if is_s_31 else 2.0
                            item_31 = _base_item(
                                tier,
                                "RB25",
                                max_gap,
                                {
                                    "pullback_pct": round(pullback_pct, 1),
                                    "entry_hint": (
                                        f"回測-{round(pullback_pct, 1)}%守季線再破25日高（VMA5/20 {round(vma5_ratio, 2)}）｜"
                                        f"限開盤≤+{max_gap}%｜止損 {init_stop_price}｜達 {pyramid_trigger_price} (+12%) 加碼"
                                    ),
                                },
                            )
                            clean_rebreakout_candidates.append(item_31)
                            v31_record_map[(market, stock_no, "RB25")] = item_31

        # ------------------------------------------------------------------
        # 3 & 4. 融券軋空點火（Q7）＋ 資減券增法人買（Q3）（3.0 原版 vs 3.1 乾淨版）
        # ------------------------------------------------------------------
        if has_today_chips and day_ret >= 0.025 and dtr <= 55.0:
            short_ratio = float(chips["short_ratio_pct"] or 0.0)
            short_5d = int(chips["short_5d_chg"] or 0)
            short_1d = int(chips["short_1d_chg"] or 0)
            margin_5d = int(chips["margin_5d_chg"] or 0)
            inst_5d = float(chips["inst_5d_lots"] or 0.0)
            inst_1d = float(chips["inst_net_lots"] or 0.0)
            short_5d_g = float(chips["short_5d_growth_pct"] or 0.0)

            # 3.0 現行原版（Q7 破5日收盤；Q3 無首破20高、100/200門檻）
            q7_s_30 = (
                bar.close > prev_5_close_hi
                and vol_ratio >= 1.25
                and inst_5d > 0.0
                and short_ratio >= 12.0
                and short_5d >= 150
            )
            q7_a_30 = (
                bar.close > prev_5_close_hi
                and vol_ratio >= 1.25
                and inst_5d > 0.0
                and short_ratio >= 8.0
                and short_5d >= 100
            )
            q3_hit_30 = (
                bar.close > prev_20_hi
                and inst_1d > 0.0
                and margin_5d <= 0
                and (
                    (short_1d >= 100 and (short_1d * 1000.0 / bar.volume) >= 0.015)
                    or (short_5d >= 200 and short_5d_g >= 30.0)
                )
            )
            if q7_s_30 or q7_a_30 or q3_hit_30:
                if q7_s_30:
                    tier = "S"
                    sq_type = "🔥 Q7高券資比軋空"
                elif q3_hit_30 and rs_pct >= 82.0 and dtr <= 50.0:
                    tier = "S"
                    sq_type = "🧲 Q3資減券增法人買"
                elif q7_a_30:
                    tier = "A"
                    sq_type = "🔥 Q7融券軋空擴量"
                else:
                    tier = "A"
                    sq_type = "🧲 Q3資減券增擴量"
                max_gap = 1.5 if tier == "S" else 2.0
                eng_30 = "Q7_SQUEEZE" if (q7_s_30 or q7_a_30) else "Q3_MARGIN_SHORT"
                item_30 = _base_item(
                    tier,
                    eng_30,
                    max_gap,
                    {
                        "squeeze_type": sq_type,
                        "entry_hint": (
                            f"{sq_type}（券資比 {short_ratio}% · 5日券+{short_5d}張）｜"
                            f"限開盤≤+{max_gap}%｜止損 {init_stop_price}｜達 {pyramid_trigger_price} (+12%) 加碼"
                        ),
                    },
                )
                squeeze_candidates.append(item_30)
                v30_record_map[(market, stock_no, eng_30)] = item_30

            # 3.1 乾淨對齊版（Q7 破5日最高價；Q3 補回首破20日收盤高 + Archive 80/150門檻 + ext60<=38%）
            if ext60 <= 0.38:
                q7_s_31 = (
                    bar.close > prev_5_high_hi
                    and vol_ratio >= 1.25
                    and inst_5d > 0.0
                    and short_ratio >= 12.0
                    and short_5d >= 150
                )
                q7_a_31 = (
                    bar.close > prev_5_high_hi
                    and vol_ratio >= 1.25
                    and inst_5d > 0.0
                    and short_ratio >= 8.0
                    and short_5d >= 100
                )
                q3_hit_31 = (
                    is_20_first
                    and inst_1d > 0.0
                    and margin_5d <= 0
                    and (
                        (short_1d >= 80 and (short_1d * 1000.0 / bar.volume) >= 0.012)
                        or (short_5d >= 150 and short_5d_g >= 25.0)
                    )
                )
                if q7_s_31 or q7_a_31 or q3_hit_31:
                    if q7_s_31:
                        tier = "S"
                        sq_type = "🔥 Q7高券資比軋空"
                        eng_31 = "Q7_SQUEEZE"
                    elif q3_hit_31:
                        tier = "S"
                        sq_type = "🧲 Q3首破20高資減券增"
                        eng_31 = "Q3_MARGIN_SHORT"
                    else:
                        tier = "A"
                        sq_type = "🔥 Q7融券軋空擴量"
                        eng_31 = "Q7_SQUEEZE"
                    max_gap = 1.5 if tier == "S" else 2.0
                    item_31 = _base_item(
                        tier,
                        eng_31,
                        max_gap,
                        {
                            "squeeze_type": sq_type,
                            "entry_hint": (
                                f"{sq_type}（券資比 {short_ratio}% · 5日券+{short_5d}張）｜"
                                f"限開盤≤+{max_gap}%｜止損 {init_stop_price}｜達 {pyramid_trigger_price} (+12%) 加碼"
                            ),
                        },
                    )
                    clean_squeeze_candidates.append(item_31)
                    v31_record_map[(market, stock_no, eng_31)] = item_31

    sort_key = lambda item: (1 if item["tier"] == "S" else 0, item["rs_pct"], item["turnover_m"])
    stage2_candidates.sort(key=sort_key, reverse=True)
    rebreakout_candidates.sort(key=sort_key, reverse=True)
    squeeze_candidates.sort(key=sort_key, reverse=True)
    clean_stage2_candidates.sort(key=sort_key, reverse=True)
    clean_rebreakout_candidates.sort(key=sort_key, reverse=True)
    clean_squeeze_candidates.sort(key=sort_key, reverse=True)

    macro_bull = bool(
        regime.get("close") is not None
        and regime.get("ma20") is not None
        and regime.get("ma60") is not None
        and float(regime["close"]) > float(regime["ma60"])
        and float(regime["ma20"]) > float(regime["ma60"])
    )
    flow_10d = market_chip_flow.get("net_10d_billion")
    flow_avail = bool(market_chip_flow.get("available"))
    chip_gate_s = (not flow_avail) or (flow_10d is not None and flow_10d > -200.0)
    chip_gate_a = (not flow_avail) or (flow_10d is not None and flow_10d > -800.0)

    if not macro_bull:
        rec_msg = f"🛡️ 空頭防禦中（0050 空頭，廣度 {breadth_ma20_pct}%）：僅供強勢軋空與領頭羊觀察，建議保留現金並對既有持股守 MA20"
    elif flow_avail and not chip_gate_a:
        rec_msg = f"🛡️ 外投撤退警戒（10日外投 {flow_10d:+.1f} 億 ≤ -800億）：暫緩追高開新倉，嚴守停損與既有部位保本"
    elif flow_avail and not chip_gate_s:
        rec_msg = f"🚀 A級謹慎擴量（10日外投 {flow_10d:+.1f} 億，廣度 {breadth_ma20_pct}%）：優先鎖定 💎 S級精銳與高券資比軋空，控管單筆倉位"
    elif breadth_overheat:
        rec_msg = f"⚠️ 多頭過熱警戒（廣度 {breadth_ma20_pct}% ≥ 58%）：優先篩選 💎 S級精銳並嚴格不追開盤跳空 > +1.5%"
    else:
        flow_txt = f"10日外投 {flow_10d:+.1f} 億" if flow_avail and flow_10d is not None else "純技術模式"
        rec_msg = f"💎 純做多四核開火（{flow_txt} · 廣度 {breadth_ma20_pct}%）：S級精銳 PF 2.60 ＋ A級擴量拚總利"

    # 3.1 乾淨版 A2（廣度 >= 58% 禁新倉）與 A4（廣度 >= 58% 降半倉不加碼）狀態與操作提示
    if not macro_bull:
        rec_msg_a2 = f"🛡️ 空頭防禦中（0050 空頭，廣度 {breadth_ma20_pct}%）：A2 乾淨版維持現金防禦，下方僅供觀察"
        rec_msg_a4 = f"🛡️ 空頭防禦中（0050 空頭，廣度 {breadth_ma20_pct}%）：A4 乾淨版維持現金防禦，下方僅供觀察"
    elif flow_avail and not chip_gate_a:
        rec_msg_a2 = f"🛡️ 外投撤退警戒（10日外投 {flow_10d:+.1f} 億 ≤ -800億）：A2 乾淨版暫緩開新倉"
        rec_msg_a4 = f"🛡️ 外投撤退警戒（10日外投 {flow_10d:+.1f} 億 ≤ -800億）：A4 乾淨版暫緩開新倉"
    elif breadth_overheat:
        rec_msg_a2 = f"⏸️ 廣度過熱禁新倉（MA20% {breadth_ma20_pct}% ≥ 58%）：A2 乾淨版暫停開新倉（3Y S級 PF 3.11 / OOS 6.33），下方標的僅供對照觀察"
        rec_msg_a4 = f"⚖️ 廣度過熱降半倉（MA20% {breadth_ma20_pct}% ≥ 58%）：A4 乾淨版單筆降為 0.5 單位且禁止 +12% 加碼（3Y S級 MDD -9.8% / P/DD 6.30）"
    elif flow_avail and not chip_gate_s:
        rec_msg_a2 = f"🚀 A級謹慎擴量（10日外投 {flow_10d:+.1f} 億，廣度 {breadth_ma20_pct}% < 58%）：S級籌碼閘門關閉，僅開放 A 級乾淨版"
        rec_msg_a4 = f"🚀 A級謹慎擴量（10日外投 {flow_10d:+.1f} 億，廣度 {breadth_ma20_pct}% < 58%）：S級籌碼閘門關閉，僅開放 A 級乾淨版"
    else:
        flow_txt = f"10日外投 {flow_10d:+.1f} 億" if flow_avail and flow_10d is not None else "純技術模式"
        rec_msg_a2 = f"💎 四核 3.1 乾淨版開火（{flow_txt} · 廣度 {breadth_ma20_pct}% < 58%）：S級 PF 3.11 / OOS 6.33 · A級 MDD -11.9%"
        rec_msg_a4 = f"💎 四核 3.1 乾淨版開火（{flow_txt} · 廣度 {breadth_ma20_pct}% < 58%）：全倉運作，過熱時自動降半倉不加碼"

    def _annotate_clean_items(items: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in items[:25]:
            cloned = dict(row)
            if mode == "a2" and breadth_overheat:
                cloned["position_scale"] = 0.0
                cloned["allow_pyramid"] = False
                cloned["breadth_blocked"] = True
                cloned["entry_hint"] = f"⏸️ 廣度過熱（{breadth_ma20_pct}%≥58%）A2 暫停開新倉（僅觀察）｜{row['entry_hint']}"
            elif mode == "a4" and breadth_overheat:
                cloned["position_scale"] = 0.5
                cloned["allow_pyramid"] = False
                cloned["breadth_blocked"] = False
                cloned["entry_hint"] = f"⚖️ 廣度過熱（{breadth_ma20_pct}%≥58%）A4 降半倉 0.5 單位・禁加碼｜{row['entry_hint']}"
            else:
                cloned["position_scale"] = 1.0
                cloned["allow_pyramid"] = True
                cloned["breadth_blocked"] = False
            out.append(cloned)
        return out

    # ------------------------------------------------------------------
    # 差異稽核計算：3.0 現行原版 vs 3.1 乾淨版（逐檔標註「誰被略掉、為何略掉」）
    # ------------------------------------------------------------------
    def _explain_drop(mkt: str, code: str, eng: str, item_30: dict[str, Any]) -> list[str]:
        d = diag_by_stock.get((mkt, code)) or {}
        reasons: list[str] = []
        if eng == "STAGE2_120":
            if d.get("is_60d_blowoff_strict"):
                reasons.append(f"爆 60 日天量（當日 {d['vol']//1000:,} 張 > 60 日最大 {d['max_vol60']//1000:,} 張）")
        elif eng == "RB25":
            if d.get("is_60d_blowoff_strict"):
                reasons.append(f"爆 60 日天量（當日 {d['vol']//1000:,} 張 > 60 日最大 {d['max_vol60']//1000:,} 張）")
            req_dry = 0.90 if item_30.get("tier") == "S" else 0.85
            if float(d.get("vma5_ratio", 0.0)) < req_dry:
                reasons.append(f"RB25 缺量縮整理（VMA5/VMA20 = {d.get('vma5_ratio')} < {req_dry}）")
            if float(d.get("turnover_m", 0.0)) < 100.0:
                reasons.append(f"RB25 成交額未達乾淨版門檻（{d.get('turnover_m')}M < 100M）")
            if int(d.get("vol", 0)) < 800_000:
                reasons.append(f"RB25 成交量未達乾淨版門檻（{int(d.get('vol', 0))//1000:,} 張 < 800 張）")
            if float(d.get("clv", 0.0)) < 0.72:
                reasons.append(f"RB25 收盤位置偏弱（CLV {d.get('clv')} < 0.72）")
            if float(d.get("vol_ratio", 0.0)) < 1.4:
                reasons.append(f"RB25 突破量能不足（量比 {d.get('vol_ratio')}x < 1.4x）")
        elif eng == "Q7_SQUEEZE":
            if float(d.get("close", 0.0)) <= float(d.get("prev_5_high_hi", 0.0)):
                reasons.append(
                    f"Q7 僅破 5 日收盤高（{d.get('prev_5_close_hi')}），未站上 5 日最高價（收 {d.get('close')} ≤ {d.get('prev_5_high_hi')}）"
                )
            if float(d.get("ext60_pct", 0.0)) > 38.0:
                reasons.append(f"距季線乖離過大（ext60 {d.get('ext60_pct')}% > 38%）")
        elif eng == "Q3_MARGIN_SHORT":
            if not d.get("is_20_first"):
                reasons.append(
                    f"Q3 非首日突破 20 日高（前日收 {d.get('prev_close')} 已高於前日20日高 {d.get('prev_day_20_hi')}，屬連漲追高）"
                )
            if float(d.get("ext60_pct", 0.0)) > 38.0:
                reasons.append(f"距季線乖離過大（ext60 {d.get('ext60_pct')}% > 38%）")
        return reasons or ["未達 3.1 乾淨對齊版門檻"]

    def _explain_add(mkt: str, code: str, eng: str, item_31: dict[str, Any]) -> list[str]:
        d = diag_by_stock.get((mkt, code)) or {}
        reasons: list[str] = []
        if eng == "STAGE2_120":
            if float(d.get("vol_ratio", 0.0)) < 1.5:
                reasons.append(f"S2 乾淨版量比門檻 1.4x（本檔 {d.get('vol_ratio')}x，3.0 門檻 1.5x）")
            if int(d.get("vol", 0)) < 800_000:
                reasons.append(f"S2 乾淨版量能門檻 500 張（本檔 {int(d.get('vol', 0))//1000:,} 張，3.0 門檻 800 張）")
        elif eng == "Q3_MARGIN_SHORT":
            reasons.append(
                f"Q3 乾淨版對齊 Archive 首破20日高＋門檻（當日券+{d.get('short_1d')}張 / 5日券+{d.get('short_5d')}張 · 增{d.get('short_5d_g')}%）"
            )
        elif eng == "RB25":
            if float(d.get("day_ret_pct", 0.0)) < 2.8:
                reasons.append(f"RB25 A級乾淨版漲幅門檻 2.5%（本檔 +{d.get('day_ret_pct')}%，3.0 門檻 2.8%）")
        return reasons or ["符合 3.1 乾淨對齊版 Archive 基準條件"]

    def _diff_entry(item: dict[str, Any], reasons: list[str], extra: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = {
            "market": item["market"],
            "stock_no": item["stock_no"],
            "stock_name": item["stock_name"],
            "label": item["label"],
            "engine": item["engine"],
            "tier": item["tier"],
            "tier_label": item["tier_label"],
            "close": item["close"],
            "rs_pct": item["rs_pct"],
            "volume_ratio": item["volume_ratio"],
            "vma5_ratio": item.get("vma5_ratio"),
            "ext60_pct": item.get("ext60_pct"),
            "daytrade_pct": item.get("daytrade_pct"),
            "inst_net_lots": item.get("inst_net_lots"),
            "broker_url": item.get("broker_url"),
            "reasons": reasons,
        }
        if extra:
            payload.update(extra)
        return payload

    dropped_in_clean: list[dict[str, Any]] = []
    added_in_clean: list[dict[str, Any]] = []
    tier_changed: list[dict[str, Any]] = []
    kept_both: list[dict[str, Any]] = []

    all_diff_keys = sorted(set(v30_record_map.keys()) | set(v31_record_map.keys()))
    for dkey in all_diff_keys:
        mkt, code, eng = dkey
        it30 = v30_record_map.get(dkey)
        it31 = v31_record_map.get(dkey)
        if it30 is not None and it31 is None:
            dropped_in_clean.append(_diff_entry(it30, _explain_drop(mkt, code, eng, it30)))
        elif it30 is None and it31 is not None:
            added_in_clean.append(_diff_entry(it31, _explain_add(mkt, code, eng, it31)))
        elif it30 is not None and it31 is not None:
            if it30["tier"] != it31["tier"]:
                ch_reason = (
                    f"分級調整：{it30['tier']}級 → {it31['tier']}級"
                    + ("（乾淨版符合 S 級基準）" if it31["tier"] == "S" else "（RB25/S2 未達乾淨版 S 級門檻）")
                )
                tier_changed.append(
                    _diff_entry(
                        it31,
                        [ch_reason],
                        {"from_tier": it30["tier"], "to_tier": it31["tier"]},
                    )
                )
            else:
                kept_both.append(_diff_entry(it31, ["3.0 與 3.1 乾淨版共同保留"]))

    if breadth_overheat:
        gate_diff_note = (
            f"今日全市場廣度 MA20% = {breadth_ma20_pct}%（≥ 58% 過熱）："
            f"3.0 原版僅警示；3.1 A2 會關閉總開關暫停開新倉；3.1 A4 改為降半倉（0.5單位）且禁加碼。"
        )
    else:
        gate_diff_note = (
            f"今日全市場廣度 MA20% = {breadth_ma20_pct}%（< 58% 未過熱）："
            f"A2 與 A4 廣度開關皆放行，兩版差異僅來自個股選股修復（Q3 首破20高 / RB25 量縮 / Q7 破5日最高 / 嚴格60日天量）。"
        )

    v30_variant = {
        "id": "v30_current",
        "label": "四籌 3.0 現行原版",
        "short_label": "3.0 現行原版",
        "version": "3.0-long-only-4core-chips",
        "summary_note": (
            "保留原線上 3.0 規則（Q3 無首破20高、RB25 無量縮濾網、廣度≥58%僅警示）。"
            "3Y S級 PF 2.66 (+312.5萬) / OOS PF 3.94；A級 PF 1.95 / OOS PF 2.31。"
        ),
        "macro_bull_gate_open": macro_bull,
        "dual_engine_gate_open": bool(macro_bull and chip_gate_a and not breadth_overheat),
        "s_tier_gate_open": bool(macro_bull and chip_gate_s),
        "a_tier_gate_open": bool(macro_bull and chip_gate_a),
        "breadth_action": "WARN_ONLY",
        "position_scale": 1.0,
        "recommended_engine": rec_msg,
        "stage2_breakout_candidates": stage2_candidates[:25],
        "rebreakout_candidates": rebreakout_candidates[:25],
        "squeeze_candidates": squeeze_candidates[:25],
        "total_candidates": len(stage2_candidates[:25]) + len(rebreakout_candidates[:25]) + len(squeeze_candidates[:25]),
    }

    a2_s2 = _annotate_clean_items(clean_stage2_candidates, "a2")
    a2_rb = _annotate_clean_items(clean_rebreakout_candidates, "a2")
    a2_sq = _annotate_clean_items(clean_squeeze_candidates, "a2")
    v31_clean_a2_variant = {
        "id": "v31_clean_a2",
        "label": "四籌 3.1 乾淨版＋廣度禁新倉（A2）",
        "short_label": "3.1 乾淨版 (A2禁新倉)",
        "version": "3.1-clean-breadth-block-a2",
        "summary_note": (
            "修復 Q3 首破20日高 + RB25 量縮濾網 + Q7 破5日最高 + 嚴格60日天量 + 廣度≥58%禁新倉。"
            "3Y S級 PF 3.11 (+291.1萬) / OOS PF 6.33；A級 PF 2.18 / MDD 降至 -11.9% / OOS PF 2.42。"
        ),
        "macro_bull_gate_open": macro_bull,
        "dual_engine_gate_open": bool(macro_bull and chip_gate_a and not breadth_overheat),
        "s_tier_gate_open": bool(macro_bull and chip_gate_s and not breadth_overheat),
        "a_tier_gate_open": bool(macro_bull and chip_gate_a and not breadth_overheat),
        "breadth_action": "BLOCK_NEW" if breadth_overheat else "OPEN",
        "position_scale": 0.0 if breadth_overheat else 1.0,
        "recommended_engine": rec_msg_a2,
        "stage2_breakout_candidates": a2_s2,
        "rebreakout_candidates": a2_rb,
        "squeeze_candidates": a2_sq,
        "total_candidates": len(a2_s2) + len(a2_rb) + len(a2_sq),
    }

    a4_s2 = _annotate_clean_items(clean_stage2_candidates, "a4")
    a4_rb = _annotate_clean_items(clean_rebreakout_candidates, "a4")
    a4_sq = _annotate_clean_items(clean_squeeze_candidates, "a4")
    v31_clean_a4_variant = {
        "id": "v31_clean_a4",
        "label": "四籌 3.1 乾淨版＋過熱降半倉（A4）",
        "short_label": "3.1 乾淨版 (A4降半倉)",
        "version": "3.1-clean-breadth-half-a4",
        "summary_note": (
            "同 3.1 乾淨選股修復；廣度≥58%時不硬禁，改為單筆降半倉（0.5單位）且禁加碼。"
            "3Y S級 PF 2.85 / MDD -9.8% / P/DD 6.30 / OOS PF 5.86；A級 PF 2.11 / MDD -12.9% / OOS PF 2.30。"
        ),
        "macro_bull_gate_open": macro_bull,
        "dual_engine_gate_open": bool(macro_bull and chip_gate_a),
        "s_tier_gate_open": bool(macro_bull and chip_gate_s),
        "a_tier_gate_open": bool(macro_bull and chip_gate_a),
        "breadth_action": "HALF_NO_PYRAMID" if breadth_overheat else "OPEN",
        "position_scale": 0.5 if breadth_overheat else 1.0,
        "recommended_engine": rec_msg_a4,
        "stage2_breakout_candidates": a4_s2,
        "rebreakout_candidates": a4_rb,
        "squeeze_candidates": a4_sq,
        "total_candidates": len(a4_s2) + len(a4_rb) + len(a4_sq),
    }

    p3b_dip_radar = _build_p3b_dip_radar(
        series=series,
        target_date=target_date,
        chips_dates=chips_dates,
        chips_by_date=chips_by_date,
        tdcc_latest=tdcc_latest,
        market_chip_flow=market_chip_flow,
        breadth_ma20_pct=breadth_ma20_pct,
        breadth_overheat=breadth_overheat,
        chip_gate_a=chip_gate_a,
    )

    return {
        "as_of_date": target_date,
        "version": "3.0-long-only-4core-chips",
        "default_variant": "v30_current",
        "chip_data_available": has_today_chips,
        "tdcc_date": tdcc_latest.get("date"),
        "macro_bull_gate_open": macro_bull,
        "dual_engine_gate_open": bool(macro_bull and chip_gate_a and not breadth_overheat),
        "s_tier_gate_open": bool(macro_bull and chip_gate_s),
        "a_tier_gate_open": bool(macro_bull and chip_gate_a),
        "market_breadth_ma20_pct": breadth_ma20_pct,
        "breadth_overheat": breadth_overheat,
        "market_chip_flow": market_chip_flow,
        "recommended_engine": rec_msg,
        "stage2_breakout_candidates": stage2_candidates[:25],
        "rebreakout_candidates": rebreakout_candidates[:25],
        "squeeze_candidates": squeeze_candidates[:25],
        # 多版本可切換資料包（保留 3.0 現行版 + 新增 3.1 乾淨版 A2 / A4）
        "variants": {
            "v30_current": v30_variant,
            "v31_clean_a2": v31_clean_a2_variant,
            "v31_clean_a4": v31_clean_a4_variant,
        },
        # 即時差異稽核（3.0 現行 vs 3.1 乾淨版：誰被略掉、誰新增、誰改分級）
        "comparison": {
            "baseline_id": "v30_current",
            "candidate_id": "v31_clean_a2",
            "summary": {
                "v30_total": len(v30_record_map),
                "v31_total": len(v31_record_map),
                "kept_count": len(kept_both),
                "dropped_count": len(dropped_in_clean),
                "added_count": len(added_in_clean),
                "tier_changed_count": len(tier_changed),
                "breadth_overheat": breadth_overheat,
                "breadth_ma20_pct": breadth_ma20_pct,
                "gate_diff_note": gate_diff_note,
            },
            "dropped_in_clean": dropped_in_clean,
            "added_in_clean": added_in_clean,
            "tier_changed": tier_changed,
            "kept_both": kept_both,
        },
        # 互補型急殺止跌法人承接引擎（P3b）
        "p3b_dip_radar": p3b_dip_radar,
        # 向後相容欄位別名
        "high_tight_flag_candidates": rebreakout_candidates[:25],
        "rs_breakout_candidates": stage2_candidates[:25],
        "deep_rebound_candidates": rebreakout_candidates[:25],
    }


def _simulate_p3b_swing_exit(
    rows: list[Row],
    entry_idx: int,
    *,
    stop_pct: float = 0.06,
    tp_pct: float = 0.12,
    max_hold: int = 15,
) -> dict[str, Any]:
    """模擬 P3b 快打版（-6% 停損 / +12% 停利 / 最多 15 天）供近期觸發清單對照檢驗。"""
    n = len(rows)
    ep = rows[entry_idx].open
    stop = ep * (1.0 - stop_pct)
    tp = ep * (1.0 + tp_pct)
    for j in range(entry_idx, n):
        bar = rows[j]
        hold = j - entry_idx
        if j > entry_idx:
            if bar.open <= stop:
                return {"status": "已出場", "exit_date": bar.date, "exit_price": round(bar.open, 2), "return_pct": round((bar.open / ep - 1.0) * 100.0, 2), "holding_days": hold + 1, "exit_reason": "跳空停損(-6%)", "unresolved": False}
            if bar.low <= stop:
                return {"status": "已出場", "exit_date": bar.date, "exit_price": round(stop, 2), "return_pct": round(-stop_pct * 100.0, 2), "holding_days": hold + 1, "exit_reason": "觸及停損(-6%)", "unresolved": False}
            if bar.open >= tp:
                return {"status": "已出場", "exit_date": bar.date, "exit_price": round(bar.open, 2), "return_pct": round((bar.open / ep - 1.0) * 100.0, 2), "holding_days": hold + 1, "exit_reason": "跳空停利(+12%)", "unresolved": False}
        else:
            if bar.low <= stop:
                return {"status": "已出場", "exit_date": bar.date, "exit_price": round(stop, 2), "return_pct": round(-stop_pct * 100.0, 2), "holding_days": 1, "exit_reason": "當日停損(-6%)", "unresolved": False}
        if bar.high >= tp:
            return {"status": "已出場", "exit_date": bar.date, "exit_price": round(tp, 2), "return_pct": round(tp_pct * 100.0, 2), "holding_days": hold + 1, "exit_reason": "達標停利(+12%)", "unresolved": False}
        if hold >= max_hold and j + 1 < n:
            ex_p = rows[j + 1].open
            return {"status": "已出場", "exit_date": rows[j + 1].date, "exit_price": round(ex_p, 2), "return_pct": round((ex_p / ep - 1.0) * 100.0, 2), "holding_days": hold + 2, "exit_reason": "15日時間出場", "unresolved": False}
    last_c = rows[-1].close
    return {
        "status": "持有中",
        "exit_date": rows[-1].date,
        "exit_price": round(last_c, 2),
        "unrealized_return_pct": round((last_c / ep - 1.0) * 100.0, 2),
        "return_pct": round((last_c / ep - 1.0) * 100.0, 2),
        "holding_days": n - entry_idx,
        "exit_reason": "持有中（最新收盤估值）",
        "unresolved": True,
    }


def _build_p3b_dip_radar(
    *,
    series: SeriesMap,
    target_date: str,
    chips_dates: list[str],
    chips_by_date: dict[str, dict[str, list[int]]],
    tdcc_latest: dict[str, Any],
    market_chip_flow: dict[str, Any],
    breadth_ma20_pct: float,
    breadth_overheat: bool,
    chip_gate_a: bool,
) -> dict[str, Any]:
    """P3b 多頭急殺止跌＋法人承接雷達（與四核 3.1 突破引擎高度互補）。

    實測驗證（2024–2026 三年全期 ＋ 2026 下半年 OOS）：
    - 單獨快打版（+12%停利/-6%停損/15天）：3Y 257股 PF 1.50 / MDD -6.1%；OOS 21股 勝率 81.0% / PF 6.77 / 扣前2檔 +10.1萬 (PF 4.82)
    - 與四核 3.1 S級(A2) 雙軌合併：3Y 412股 +342.6萬 (P/DD 6.10)；OOS 32股 勝率 68.8% / PF 6.47 / 扣前2檔轉正 +11.0萬 (PF 2.61)
    - 條件：C > MA60 >= MA120*0.98 且季線上揚 → 5日急殺 <= -6% 且破 MA10 → 當日止跌收高 CLV >= 0.55 ＋ 法人淨買超 > 0 ＋ 當沖 <= 50% ＋ 廣度 < 58%
    """
    has_today_chips = bool(chips_dates and target_date in chips_by_date)
    gate_open = bool(has_today_chips and (not breadth_overheat) and chip_gate_a)

    if not has_today_chips:
        status_note = "⚠️ 缺當日籌碼資料：P3b 需三大法人淨買超與當沖比確認，今日暫停篩選"
    elif not chip_gate_a:
        status_note = "🛡️ 外投大幅撤退警戒（10日外投 ≤ -800億）：P3b 暫停開新倉"
    elif breadth_overheat:
        status_note = f"⏸️ 全市場廣度過熱（MA20% = {breadth_ma20_pct}% ≥ 58%）：P3b 暫停開新倉（下方若有今日符合個股僅供觀察，可切換看「近20日觸發追蹤」驗收 K 線）"
    else:
        status_note = f"🟢 P3b 急殺承接開火（廣度 {breadth_ma20_pct}% < 58%，免 0050 多頭限制）：快打 +12%/-6%/15天 或 波段 3.5×ATR 吊燈"

    # 預先計算近 20 個有籌碼日期的全市場廣度（讓歷史抽樣嚴格套用 b20 < 58% 規則）
    recent_chip_dates = [d for d in chips_dates[-20:] if d <= target_date]
    b20_by_date: dict[str, float] = {}
    if recent_chip_dates:
        above_cnt: dict[str, int] = {d: 0 for d in recent_chip_dates}
        valid_cnt: dict[str, int] = {d: 0 for d in recent_chip_dates}
        for _k, (rows, indicators, dates) in series.items():
            ma20_arr = indicators.get("ma20", [])
            ma60_arr = indicators.get("ma60", [])
            for d_str in recent_chip_dates:
                ix = dates.get(d_str)
                if ix is None or ix < 65:
                    continue
                m20 = ma20_arr[ix]
                m60 = ma60_arr[ix]
                if m20 is not None and m60 is not None:
                    valid_cnt[d_str] += 1
                    if rows[ix].close > float(m20):
                        above_cnt[d_str] += 1
        for d_str in recent_chip_dates:
            b20_by_date[d_str] = round((above_cnt[d_str] / valid_cnt[d_str]) * 100.0, 1) if valid_cnt[d_str] else 100.0

    tdcc_stocks = tdcc_latest.get("stocks") or {}

    def _scan_one_date(d_str: str, require_breadth_ok: bool) -> list[dict[str, Any]]:
        day_chips = chips_by_date.get(d_str) or {}
        if not day_chips:
            return []
        d_b20 = b20_by_date.get(d_str, breadth_ma20_pct)
        if require_breadth_ok and d_b20 >= 58.0:
            return []
        hits: list[dict[str, Any]] = []
        for key, (rows, indicators, dates) in series.items():
            market, stock_no = key
            idx = dates.get(d_str)
            if idx is None or idx < 125:
                continue
            bar = rows[idx]
            turnover_m = (bar.close * bar.volume) / 1_000_000.0
            if turnover_m < 80.0 or bar.volume < 500_000:
                continue
            ma10 = indicators.get("ma10", [None])[idx]
            ma20 = indicators.get("ma20", [None])[idx]
            ma60 = indicators.get("ma60", [None])[idx]
            ma60_10 = indicators.get("ma60", [None])[idx - 10] if idx >= 10 else None
            ma120 = _compute_ma_at(rows, 120, idx)
            if None in (ma10, ma20, ma60, ma60_10, ma120):
                continue
            if not (bar.close > float(ma60) >= float(ma120) * 0.98 and float(ma60) > float(ma60_10)):
                continue
            if not (bar.close < float(ma10)):
                continue
            c5 = rows[idx - 5].close
            if c5 <= 0:
                continue
            ret5 = bar.close / c5 - 1.0
            if ret5 > -0.06:
                continue
            span = bar.high - bar.low
            if span <= 0:
                continue
            clv = (bar.close - bar.low) / span
            if clv < 0.55:
                continue
            rec = day_chips.get(f"{market}:{stock_no}")
            if not rec or len(rec) < 8:
                continue
            inst_shares = rec[0] + rec[1] + rec[2]
            if inst_shares <= 0:
                continue
            dt_pct = round((rec[7] / float(bar.volume)) * 100.0, 1) if bar.volume > 0 and rec[7] > 0 else 0.0
            if dt_pct > 50.0:
                continue

            avg_vol20 = sum(r.volume for r in rows[idx - 20 : idx]) / 20.0
            vol_ratio = round(bar.volume / avg_vol20, 2) if avg_vol20 > 0 else 1.0
            ext60_pct = round((bar.close / float(ma60) - 1.0) * 100.0, 1)
            dist_ma20_pct = round((bar.close / float(ma20) - 1.0) * 100.0, 1)
            inst_lots = round(inst_shares / 1000.0, 1)
            stop_px = round(bar.close * 0.94, 2)
            tp12_px = round(bar.close * 1.12, 2)
            entry_zone = f"{round(bar.close * 0.98, 2)}~{round(bar.close * 1.015, 2)}"
            tdcc_row = tdcc_stocks.get(stock_no)
            tdcc_400_pct = float(tdcc_row[0]) if tdcc_row and len(tdcc_row) >= 1 and tdcc_row[0] is not None else None
            broker_url = f"https://www.wantgoo.com/stock/{stock_no}/major-investors/main-trend"

            item: dict[str, Any] = {
                "market": market,
                "stock_no": stock_no,
                "stock_name": bar.stock_name,
                "label": f"{stock_no} {bar.stock_name}".strip(),
                "date": bar.date,
                "signal_date": bar.date,
                "engine": "P3B_DIP_INST",
                "close": round(bar.close, 2),
                "ret_5d_pct": round(ret5 * 100.0, 1),
                "clv": round(clv, 2),
                "turnover_m": round(turnover_m, 1),
                "volume_ratio": vol_ratio,
                "ext60_pct": ext60_pct,
                "dist_ma20_pct": dist_ma20_pct,
                "inst_net_lots": inst_lots,
                "daytrade_pct": dt_pct,
                "tdcc_400_pct": tdcc_400_pct,
                "breadth_ma20_pct": d_b20,
                "breadth_blocked": bool(d_b20 >= 58.0),
                "init_stop_price": stop_px,
                "take_profit_price": tp12_px,
                "entry_zone": entry_zone,
                "broker_url": broker_url,
                "entry_hint": (
                    f"{'⏸️ 廣度過熱暫停開新倉｜' if d_b20 >= 58.0 else ''}"
                    f"5日急殺 {round(ret5*100,1)}% 守季線(乖離+{ext60_pct}%)＋法人買 {inst_lots:+.0f}張｜"
                    f"限開盤 {entry_zone}｜止損 {stop_px}(-6%)｜快打停利 {tp12_px}(+12%/15日) 或 3.5×ATR吊燈"
                ),
            }

            # 若有隔日以後資料，計算實際開盤條件與快打版模擬進出（供近20日追蹤檢驗）
            if idx + 1 < len(rows):
                eb = rows[idx + 1]
                gap_pct = (eb.open / bar.close - 1.0) * 100.0 if bar.close > 0 else 0.0
                item["next_open"] = round(eb.open, 2)
                item["next_gap_pct"] = round(gap_pct, 2)
                if -2.0 <= gap_pct <= 1.5:
                    sim = _simulate_p3b_swing_exit(rows, idx + 1)
                    item.update({
                        "entry_date": eb.date,
                        "entry_price": round(eb.open, 2),
                        **sim,
                    })
                else:
                    item.update({
                        "status": "次日開盤超出區間",
                        "entry_date": eb.date,
                        "entry_price": round(eb.open, 2),
                        "exit_reason": f"開盤跳空 {gap_pct:+.2f}% 超出 -2%~+1.5% 略過",
                        "unresolved": False,
                    })
            else:
                item["status"] = "待次日開盤" if d_b20 < 58.0 else "廣度過熱觀察"
            hits.append(item)

        hits.sort(key=lambda x: (x["ret_5d_pct"], -x["inst_net_lots"]))
        return hits

    today_candidates = _scan_one_date(target_date, require_breadth_ok=False) if has_today_chips else []

    # 彙整近 20 個交易日中「廣度 < 58% 且次日開盤達標」之實戰追蹤單（同股 10 日冷卻去重）
    recent_signals: list[dict[str, Any]] = []
    last_seen_idx: dict[tuple[str, str], int] = {}
    for d_pos, d_str in enumerate(recent_chip_dates):
        if d_str == target_date:
            continue
        for hit in _scan_one_date(d_str, require_breadth_ok=True):
            if hit.get("status") not in ("已出場", "持有中"):
                continue
            sk = (hit["market"], hit["stock_no"])
            if d_pos - last_seen_idx.get(sk, -999) <= 10:
                continue
            last_seen_idx[sk] = d_pos
            recent_signals.append(hit)
    recent_signals.sort(key=lambda x: (str(x.get("signal_date") or ""), float(x.get("return_pct") or 0.0)), reverse=True)

    return {
        "as_of_date": target_date,
        "version": "p3b-dip-inst-1.0",
        "gate_open": gate_open,
        "breadth_ma20_pct": breadth_ma20_pct,
        "breadth_overheat": breadth_overheat,
        "chip_gate_ok": chip_gate_a,
        "recommended_note": status_note,
        "backtest_summary": (
            "獨立快打版（+12%/-6%/15日）：3年 257 股 PF 1.50、MDD -6.1%，2026 下半年 OOS 21 股勝率 81.0%、PF 6.77、扣前 2 檔 PF 4.82。"
            "與四核 3.1 S級(A2)雙軌合併後，OOS 32 股勝率 68.8%、PF 6.47、扣前 2 檔由虧轉正 +11.0 萬（PF 2.61）。"
        ),
        "candidates": today_candidates[:30],
        "recent_signals": recent_signals[:40],
        "counts": {
            "today": len(today_candidates),
            "recent_active": len(recent_signals),
            "recent_wins": sum(1 for x in recent_signals if float(x.get("return_pct") or 0) > 0),
        },
    }


def refresh_historical_unresolved_units(
    units: list[dict[str, Any]],
    series: SeriesMap,
    benchmark_rows: list[Row] | None = None,
    benchmark_dates: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Continue historical open units without making them formal forward positions.

    The MWP-C backtest is a frozen historical cohort.  Its rows marked
    ``unresolved`` must nevertheless continue through newly synced market data:
    an open unit is revalued at each latest close, and a triggered exit becomes a
    historical realized unit.  This function is intentionally pure and only
    receives backtest rows, so historical positions can never affect the formal
    forward-record lifecycle, radar, or same-stock cooldown.
    """

    resolved_benchmark_rows, resolved_benchmark_dates = _resolve_benchmark(benchmark_rows, benchmark_dates)
    source_units = [row for row in units if row.get("unresolved")]
    base_exits: dict[tuple[str, str, str], tuple[dict[str, Any], int, dict[str, int]]] = {}

    for unit in source_units:
        if unit.get("unit_type") != "base":
            continue
        bundle = find_series(series, str(unit.get("market")), str(unit.get("stock_no")))
        if not bundle:
            continue
        rows, indicators, dates = bundle
        signal_index = dates.get(str(unit.get("signal_date") or ""))
        entry_index = dates.get(str(unit.get("entry_date") or ""))
        if signal_index is None or entry_index is None:
            continue
        confirm_index, _ = pbv23.first_confirmation_index(
            rows, indicators, signal_index, entry_index, resolved_benchmark_rows, resolved_benchmark_dates,
        )
        base_exits[historical_unit_key(unit)] = (
            BASE_EXIT_POLICY(rows[entry_index], rows, indicators, signal_index, entry_index, confirm_index),
            entry_index,
            dates,
        )

    refreshed: list[dict[str, Any]] = []
    for unit in source_units:
        bundle = find_series(series, str(unit.get("market")), str(unit.get("stock_no")))
        if not bundle:
            refreshed.append(historical_unit_refresh_failure(unit, "series unavailable"))
            continue
        rows, indicators, dates = bundle
        signal_index = dates.get(str(unit.get("signal_date") or ""))
        entry_index = dates.get(str(unit.get("entry_date") or ""))
        if signal_index is None or entry_index is None:
            refreshed.append(historical_unit_refresh_failure(unit, "signal or entry date unavailable"))
            continue

        entry = rows[entry_index]
        if unit.get("unit_type") == "base":
            cached_base = base_exits.get(historical_unit_key(unit))
            if not cached_base:
                refreshed.append(historical_unit_refresh_failure(unit, "base exit unavailable"))
                continue
            exit_data = cached_base[0]
        else:
            confirm_index = dates.get(str(unit.get("confirm_date") or ""))
            if confirm_index is None:
                refreshed.append(historical_unit_refresh_failure(unit, "add-on confirmation unavailable"))
                continue
            exit_data = pbv23.structure_addon_exit(entry, rows, indicators, signal_index, entry_index, confirm_index)
            mother = base_exits.get(historical_unit_key(unit))
            if mother:
                base_exit_data, _, base_dates = mother
                base_exit_index = base_dates.get(str(base_exit_data.get("exit_date") or ""))
                exit_data = pbv23.sync_addon_exit_with_mother(
                    exit_data, entry, entry_index, base_exit_index, base_exit_data, dates,
                )

        refreshed.append({
            **unit,
            **exit_data,
            "source": "historical_backtest_mwp_c_continued",
            "historical_source_as_of_date": unit.get("exit_date"),
            "valuation_date": rows[-1].date,
            "latest_close": rows[-1].close,
            "historical_refresh_status": "continued",
        })
    return refreshed


def formal_forward_packages(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build package-like views for active formal mothers only."""

    output: list[dict[str, Any]] = []
    for record in records:
        if record.get("unit_type") not in {None, "base"}:
            continue
        if normalize_status_text(record.get("status")) not in FORWARD_ACTIVE_STATUSES:
            continue
        mother_signal_date = str(record.get("signal_date") or "")
        children = [
            candidate for candidate in records
            if candidate.get("unit_type") == "addon"
            and stock_key(candidate) == stock_key(record)
            and str(candidate.get("mother_signal_date") or "") == mother_signal_date
        ]
        same_stock_buy_dates = [
            str(candidate.get("entry_date")) for candidate in records
            if stock_key(candidate) == stock_key(record) and candidate.get("entry_date")
        ]
        output.append({
            **record,
            "addon_count": len(children),
            "same_stock_buy_signal_entry_dates": same_stock_buy_dates,
            "source": "formal_forward_record",
        })
    return output


def formal_forward_open_units(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return actual formal positions for the dashboard's exit radar."""

    return [
        {**record, "unit_type": record.get("unit_type") or "base"}
        for record in records
        if normalize_status_text(record.get("status")) in FORWARD_ACTIVE_STATUSES and record.get("entry_date")
    ]


def recent_formal_buy_block(row: dict[str, Any], packages: list[dict[str, Any]], series: SeriesMap, signal_date: str) -> str | None:
    bundle = find_series(series, str(row.get("market")), str(row.get("stock_no")))
    if not bundle:
        return None
    _, _, dates = bundle
    signal_index = dates.get(signal_date)
    if signal_index is None:
        return None
    candidates = [
        str(package.get("entry_date"))
        for package in packages
        if stock_key(package) == stock_key(row) and str(package.get("entry_date") or "") in dates
    ]
    for date_text in candidates:
        distance = signal_index - dates[date_text]
        if 0 <= distance <= COOLDOWN_TRADING_DAYS:
            return f"same-stock buy cooldown: {date_text}"
    return None


def forward_record_entry_index(
    record: dict[str, Any],
    rows: list[Row],
    dates: dict[str, int],
    target_index: int,
) -> int | None:
    """Return a formal forward record's actual or determinable base-entry index.

    The daily radar is built before forward records are updated for the current
    market date. For a prior pending record, derive today's next-open outcome
    so its same-stock lifecycle can still block a duplicate signal.
    """

    status = normalize_status_text(record.get("status"))
    if status in FORWARD_FAILED_ENTRY_STATUSES or status == FORWARD_DUPLICATE_STATUS:
        return None

    entry_index = dates.get(str(record.get("entry_date") or ""))
    if entry_index is not None:
        return entry_index

    if status not in FORWARD_PENDING_STATUSES:
        return None

    signal_index = dates.get(str(record.get("signal_date") or ""))
    if signal_index is None:
        return None
    expected_entry_index = signal_index + 1
    if expected_entry_index > target_index or expected_entry_index >= len(rows):
        return None

    limit = float(record.get("entry_limit_price") or 0)
    if limit and rows[expected_entry_index].open > limit:
        return None
    return expected_entry_index


def forward_record_lifecycle_block(
    row: dict[str, Any],
    forward_records: list[dict[str, Any]],
    series: SeriesMap,
    signal_date: str,
) -> str | None:
    """Return a same-stock blocker from formal tracking records, if any.

    Backtest packages do not contain forward trades created after the frozen
    backtest date. Those records must therefore participate in both the active
    mother check and the same-stock buy cooldown.
    """

    bundle = find_series(series, str(row.get("market")), str(row.get("stock_no")))
    if not bundle:
        return None
    rows, _, dates = bundle
    target_index = dates.get(signal_date)
    if target_index is None:
        return None

    for record in forward_records:
        if record.get("unit_type") not in {None, "base"} or stock_key(record) != stock_key(row):
            continue
        if str(record.get("signal_date") or "") == signal_date:
            # A same-date rebuild is evaluating the record already created for
            # this candidate, so it must not block itself.
            continue

        status = normalize_status_text(record.get("status"))
        entry_index = forward_record_entry_index(record, rows, dates, target_index)
        entry_date = rows[entry_index].date if entry_index is not None else record.get("entry_date")

        if status in FORWARD_ACTIVE_STATUSES:
            return f"same-stock active formal mother: {entry_date or 'pending entry'}"

        if entry_index is not None:
            distance = target_index - entry_index
            if 0 <= distance <= COOLDOWN_TRADING_DAYS:
                return f"same-stock formal buy cooldown: {entry_date}"
    return None


def reconcile_duplicate_forward_mothers(
    records: list[dict[str, Any]],
    series: SeriesMap,
) -> bool:
    """Retire already-recorded duplicate forward mothers without deleting audit data."""

    changed = False
    accepted_by_stock: dict[tuple[str, str], list[dict[str, Any]]] = {}
    ordered = sorted(
        (record for record in records if record.get("unit_type") in {None, "base"}),
        key=lambda record: (str(record.get("signal_date") or ""), str(record.get("id") or "")),
    )

    for record in ordered:
        status = normalize_status_text(record.get("status"))
        if status in FORWARD_FAILED_ENTRY_STATUSES or status == FORWARD_DUPLICATE_STATUS:
            continue

        bundle = find_series(series, str(record.get("market")), str(record.get("stock_no")))
        if not bundle:
            continue
        rows, _, dates = bundle
        signal_date = str(record.get("signal_date") or "")
        signal_index = dates.get(signal_date)
        if signal_index is None:
            continue
        entry_index = forward_record_entry_index(record, rows, dates, signal_index)
        if entry_index is None:
            continue

        reject_reason = None
        for prior in accepted_by_stock.get(stock_key(record), []):
            prior_entry_index = forward_record_entry_index(prior, rows, dates, signal_index)
            if prior_entry_index is None:
                continue
            prior_exit_index = dates.get(str(prior.get("exit_date") or ""))
            if prior_entry_index <= signal_index and (
                prior_exit_index is None or signal_index <= prior_exit_index
            ):
                reject_reason = f"same-stock active formal mother: {rows[prior_entry_index].date}"
                break
            if 0 <= signal_index - prior_entry_index <= COOLDOWN_TRADING_DAYS:
                reject_reason = f"same-stock formal buy cooldown: {rows[prior_entry_index].date}"
                break

        if reject_reason:
            if record.get("status") != FORWARD_DUPLICATE_STATUS:
                record.update({
                    "status": FORWARD_DUPLICATE_STATUS,
                    "base_status": FORWARD_DUPLICATE_STATUS,
                    "unresolved": False,
                    "lifecycle_filter_reject_reason": reject_reason,
                })
                changed = True
            continue

        accepted_by_stock.setdefault(stock_key(record), []).append(record)
    return changed


def radar_row(kind: str, row: dict[str, Any], **extra: Any) -> dict[str, Any]:
    label = extra.pop("label", None) or stock_label(row)
    return {
        "radar_kind": kind,
        "category": kind,
        "market": row.get("market"),
        "stock_no": row.get("stock_no"),
        "stock_name": row.get("stock_name"),
        "label": label,
        "date": row.get("date") or row.get("signal_date"),
        "signal_date": row.get("signal_date") or row.get("date"),
        "strategy": row.get("strategy"),
        "reason": row.get("reason") or " / ".join(row.get("reasons") or []),
        "score": row.get("score"),
        "score_label": row.get("score_label"),
        "close": row.get("close") or row.get("signal_close"),
        "volume": row.get("volume"),
        "ma20": row.get("ma20"),
        "ma60": row.get("ma60"),
        "ma20_slope5_pct": row.get("ma20_slope5_pct"),
        "entry_limit_price": row.get("entry_limit_price"),
        "next_open": row.get("next_open"),
        "volume_ratio": row.get("volume_ratio"),
        "weighted_score": row.get("weighted_score"),
        "tracking_note": extra.pop("tracking_note", ""),
        **extra,
    }


def mother_candidate_rows(
    target_date: str,
    series: SeriesMap,
    packages: list[dict[str, Any]],
    forward_records: list[dict[str, Any]] | None = None,
    regime: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    new_mothers: list[dict[str, Any]] = []
    watchlist: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    active_by_stock = active_package_by_stock(packages)
    forward_records = forward_records or []
    regime_gate_open = True if regime is None else bool(regime.get("gate_open", True))

    for item in latest_pullback_matches(target_date):
        bundle = find_series(series, str(item.get("market")), str(item.get("stock_no")))
        if not bundle:
            continue
        rows, _, dates = bundle
        signal_index = dates.get(target_date)
        if signal_index is None:
            continue
        slope = ma20_slope5_pct(rows, signal_index)
        next_open = rows[signal_index + 1].open if signal_index + 1 < len(rows) else None
        max_entry = round(float(item["close"]) * (1 - ENTRY_DISCOUNT_PCT), 4)
        failed: list[str] = []
        if not regime_gate_open and regime is not None:
            failed.append(f"大盤體制防禦（{regime.get('label', '非多頭')}，總開關已暫停 Pullback 新母單）")
        if slope is None or slope <= 0:
            failed.append("MA20 5-day slope <= 0")
        if next_open is not None and next_open > max_entry:
            failed.append("次日開盤價未達 2% 折價進場條件")

        enriched = {**item, "ma20_slope5_pct": slope, "entry_limit_price": max_entry, "next_open": next_open}
        active = active_by_stock.get(stock_key(item), [])
        cooldown_reason = recent_formal_buy_block(item, packages, series, target_date)
        forward_block_reason = forward_record_lifecycle_block(item, forward_records, series, target_date)
        if active:
            blocked.append(
                radar_row(
                    "cooldown_blocked",
                    enriched,
                    tracking_note="此檔個股已有母單生命週期仍在進行中，因此本次禁止重複建立新母單。",
                    block_reason=f"同股已有母單，禁止重複建單（母單進場日：{active[0].get('entry_date')}）",
                )
            )
        elif forward_block_reason:
            blocked.append(
                radar_row(
                    "cooldown_blocked",
                    enriched,
                    tracking_note="正式追蹤已有同股母單生命週期或近期買進紀錄，因此本次不建立新母單。",
                    block_reason=forward_block_reason,
                )
            )
        elif cooldown_reason and not failed:
            blocked.append(
                radar_row(
                    "cooldown_blocked",
                    enriched,
                    tracking_note="此檔個股仍在 10 個交易日同股排除期間內，因此本次不建立新母單。",
                    block_reason="同股仍在排除期間內",
                )
            )
        elif failed:
            watchlist.append(
                radar_row(
                    "watchlist_near_miss",
                    enriched,
                    tracking_note="今日有回檔訊號，但尚未完全符合 MWP-C 母單正式條件。",
                    failed_checks=failed,
                )
            )
        else:
            status = "新訊號（隔日開盤進場）" if next_open is None else "已符合進場條件"
            new_mothers.append(
                radar_row(
                    "new_mother_candidate",
                    enriched,
                    tracking_note="今日正式符合 MWP-C 母單條件，會納入今日雷達，並寫入正式追蹤名單。",
                    entry_status=status,
                )
            )
    return new_mothers, watchlist, blocked


def addon_candidate_for_package(
    package: dict[str, Any],
    series: SeriesMap,
    target_date: str,
    benchmark_rows: list[Row] | None = None,
    benchmark_dates: dict[str, int] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if int(package.get("addon_count") or 0) >= ADDON_LIMIT_PER_MOTHER:
        return None, None
    resolved_benchmark_rows, resolved_benchmark_dates = _resolve_benchmark(benchmark_rows, benchmark_dates)
    bundle = find_series(series, str(package.get("market")), str(package.get("stock_no")))
    if not bundle:
        return None, None
    rows, indicators, dates = bundle
    latest_index = dates.get(target_date)
    signal_index = dates.get(str(package.get("signal_date")))
    base_entry_index = dates.get(str(package.get("entry_date")))
    if latest_index is None or signal_index is None or base_entry_index is None or latest_index <= base_entry_index:
        return None, None

    blocker_indices = [base_entry_index]
    for date_text in package.get("same_stock_buy_signal_entry_dates") or []:
        if str(date_text) in dates and dates[str(date_text)] < latest_index:
            blocker_indices.append(dates[str(date_text)])
    if any(0 <= latest_index - buy_index <= COOLDOWN_TRADING_DAYS for buy_index in blocker_indices):
        return None, radar_row(
            "cooldown_blocked",
            package,
            date=target_date,
            tracking_note="此檔個股的加碼訊號仍在 10 個交易日同股排除期間內，因此本次不建立加碼單。",
            block_reason="同股加碼排除期間",
        )

    if not retest_ok(rows, indicators, latest_index, ADDON_MA20_BAND_PCT):
        return None, None

    confirm_reason: str | None = None
    confirm_date: str | None = None
    start = max(base_entry_index, latest_index - ADDON_MAX_WAIT)
    end = latest_index - ADDON_MIN_WAIT
    for cursor in range(start, end + 1):
        reason = pbv23.confirmation_reason(
            rows, indicators, signal_index, base_entry_index, cursor, resolved_benchmark_rows, resolved_benchmark_dates,
        )
        if reason:
            confirm_reason = reason
            confirm_date = rows[cursor].date
            break
    if not confirm_reason:
        return None, None

    candidate = radar_row(
        "addon_candidate",
        package,
        date=target_date,
        close=rows[latest_index].close,
        ma20=indicators["ma20"][latest_index],
        tracking_note="母單仍在持有中，且今日符合 MWP-C 加碼條件。",
        mother_signal_date=package.get("signal_date"),
        confirm_date=confirm_date,
        confirm_reason=confirm_reason,
        entry_status="新訊號（隔日開盤進場）" if latest_index + 1 >= len(rows) else "已符合進場條件",
        addon_number=int(package.get("addon_count") or 0) + 1,
    )
    return candidate, None


def exit_candidate_for_unit(
    unit: dict[str, Any],
    series: SeriesMap,
    target_date: str,
    benchmark_rows: list[Row] | None = None,
    benchmark_dates: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    resolved_benchmark_rows, resolved_benchmark_dates = _resolve_benchmark(benchmark_rows, benchmark_dates)
    bundle = find_series(series, str(unit.get("market")), str(unit.get("stock_no")))
    if not bundle:
        return None
    rows, indicators, dates = bundle
    latest_index = dates.get(target_date)
    if latest_index is None:
        return None
    latest = rows[latest_index]
    entry_price = float(unit.get("entry_price") or 0)
    if entry_price <= 0:
        return None

    reason = None
    if unit.get("unit_type") == "base":
        signal_index = dates.get(str(unit.get("signal_date") or ""))
        entry_index = dates.get(str(unit.get("entry_date") or ""))
        if signal_index is None or entry_index is None:
            return None
        confirm_index, _ = pbv23.first_confirmation_index(
            rows, indicators, signal_index, entry_index, resolved_benchmark_rows, resolved_benchmark_dates,
        )
        exit_data = apply_breakeven_lock(
            rows[entry_index],
            rows,
            entry_index,
            confirm_index,
            BASE_EXIT_POLICY(entry=rows[entry_index], rows=rows, indicators=indicators, signal_index=signal_index, entry_index=entry_index, confirm_index=confirm_index),
        )
        if not exit_data.get("unresolved") and str(exit_data.get("exit_date") or "") == target_date:
            exit_reason = str(exit_data.get("exit_reason") or "")
            if "hard_stop" in exit_reason:
                reason = "母單觸發 7% 停損"
            elif "breakeven" in exit_reason:
                reason = "母單確認+15%後回測保本線，落袋保護出場"
            elif "catastrophic" in exit_reason:
                reason = "母單觸發災難停損"
            elif "consolidation_structure_close_break" in exit_reason:
                reason = "母單跌破 MA20 與 30 日整理低點，隔日開盤出場"
    else:
        if latest.close <= entry_price * (1 - ADDON_CATASTROPHIC_CLOSE_PCT):
            reason = "觸發災難停損"
        else:
            ma20 = indicators["ma20"][latest_index]
            structure_low = unit.get("structure_low")
            if ma20 and structure_low and latest.close < float(ma20) and latest.close < float(structure_low):
                reason = "跌破 MA20 與結構低點，隔日開盤出場"

    if not reason:
        return None
    return radar_row(
        "exit_candidate",
        unit,
        date=target_date,
        close=latest.close,
        ma20=indicators["ma20"][latest_index],
        tracking_note="這筆持有部位今日已進入出場觀察狀態。",
        exit_signal=reason,
        unit_type=unit.get("unit_type"),
        addon_number=unit.get("addon_number"),
    )


def build_daily_radar(
    backtest: dict[str, Any],
    series: SeriesMap,
    forward_records: list[dict[str, Any]] | None = None,
    benchmark_rows: list[Row] | None = None,
    benchmark_dates: dict[str, int] | None = None,
    regime: dict[str, Any] | None = None,
) -> dict[str, Any]:
    resolved_benchmark_rows, resolved_benchmark_dates = _resolve_benchmark(benchmark_rows, benchmark_dates)
    target_date = latest_market_date(series)
    resolved_regime = regime if regime is not None else market_regime_snapshot(resolved_benchmark_rows, target_date)
    empty = {
        "as_of_date": target_date,
        "regime": resolved_regime,
        "new_mother_candidates": [],
        "addon_candidates": [],
        "watchlist_near_misses": [],
        "exit_candidates": [],
        "cooldown_blocked": [],
        "all": [],
    }
    if not target_date:
        return empty

    # Daily radar is the formal tracking stream. Historical backtest positions
    # never create or block formal candidates, add-ons, or exit alerts.
    forward_records = forward_records or []
    packages = formal_forward_packages(forward_records)
    units = formal_forward_open_units(forward_records)
    new_mothers, watchlist, blocked = mother_candidate_rows(
        target_date,
        series,
        packages,
        forward_records,
        regime=resolved_regime,
    )

    addon_candidates: list[dict[str, Any]] = []
    for package in packages:
        if not package.get("unresolved"):
            continue
        candidate, addon_block = addon_candidate_for_package(
            package, series, target_date, resolved_benchmark_rows, resolved_benchmark_dates,
        )
        if candidate:
            addon_candidates.append(candidate)
        if addon_block:
            blocked.append(addon_block)

    exit_candidates = [
        candidate
        for unit in units
        if unit.get("unresolved")
        for candidate in [exit_candidate_for_unit(unit, series, target_date, resolved_benchmark_rows, resolved_benchmark_dates)]
        if candidate
    ]

    flattened = new_mothers + addon_candidates + watchlist + exit_candidates + blocked
    return {
        "as_of_date": target_date,
        "regime": resolved_regime,
        "new_mother_candidates": new_mothers,
        "addon_candidates": addon_candidates,
        "watchlist_near_misses": watchlist,
        "exit_candidates": exit_candidates,
        "cooldown_blocked": blocked,
        "all": flattened,
    }


def forward_record_id(row: dict[str, Any], unit_type: str, addon_number: int | None = None) -> str:
    suffix = f":addon:{addon_number}" if unit_type == "addon" else ":base"
    mother = row.get("mother_signal_date") or row.get("signal_date") or row.get("date")
    return f"{str(row.get('market')).upper()}:{row.get('stock_no')}:{mother}{suffix}"


def append_forward_candidates(records: list[dict[str, Any]], radar: dict[str, Any]) -> bool:
    by_id = {record.get("id"): record for record in records}
    existing = set(by_id)
    changed = False
    for row in radar.get("new_mother_candidates", []):
        record_id = forward_record_id(row, "base")
        if record_id in existing:
            record = by_id[record_id]
            for key in ("signal_close", "entry_limit_price", "ma20_slope5_pct"):
                if record.get(key) is None and row.get(key) is not None:
                    record[key] = row.get(key)
                    changed = True
            continue
        records.append({
            "id": record_id,
            "source": "mwp_c_exact_daily_scanner",
            "status": "待次日開盤",
            "base_status": "待次日開盤",
            "addon_status": "-",
            "unit_type": "base",
            "market": row.get("market"),
            "stock_no": row.get("stock_no"),
            "stock_name": row.get("stock_name"),
            "label": row.get("label"),
            "signal_date": row.get("signal_date"),
            "signal_close": row.get("close"),
            "entry_limit_price": row.get("entry_limit_price"),
            "ma20_slope5_pct": row.get("ma20_slope5_pct"),
            "created_from_radar_date": radar.get("as_of_date"),
            "unresolved": True,
        })
        existing.add(record_id)
        changed = True

    for row in radar.get("addon_candidates", []):
        addon_number = int(row.get("addon_number") or 1)
        record_id = forward_record_id(row, "addon", addon_number)
        if record_id in existing:
            continue
        records.append({
            "id": record_id,
            "source": "mwp_c_exact_daily_scanner",
            "status": "待次日開盤",
            "base_status": "-",
            "addon_status": "待次日開盤",
            "unit_type": "addon",
            "addon_number": addon_number,
            "market": row.get("market"),
            "stock_no": row.get("stock_no"),
            "stock_name": row.get("stock_name"),
            "label": row.get("label"),
            "signal_date": row.get("signal_date"),
            "mother_signal_date": row.get("mother_signal_date"),
            "entry_trigger_date": radar.get("as_of_date"),
            "confirm_date": row.get("confirm_date"),
            "confirm_reason": row.get("confirm_reason"),
            "created_from_radar_date": radar.get("as_of_date"),
            "unresolved": True,
        })
        existing.add(record_id)
        changed = True
    return changed


def update_forward_record(
    record: dict[str, Any],
    series: SeriesMap,
    benchmark_rows: list[Row] | None = None,
    benchmark_dates: dict[str, int] | None = None,
) -> bool:
    if record.get("status") in {"已出場", "次日開盤未達進場條件", FORWARD_DUPLICATE_STATUS}:
        return False
    resolved_benchmark_rows, resolved_benchmark_dates = _resolve_benchmark(benchmark_rows, benchmark_dates)
    bundle = find_series(series, str(record.get("market")), str(record.get("stock_no")))
    if not bundle:
        return False
    rows, indicators, dates = bundle
    signal_date = str(record.get("signal_date") or record.get("mother_signal_date") or "")
    signal_index = dates.get(signal_date)
    if signal_index is None:
        return False

    changed = False
    entry_index = dates.get(str(record.get("entry_date") or ""))
    if entry_index is None and signal_index + 1 < len(rows):
        entry_index = signal_index + 1
        entry = rows[entry_index]
        if record.get("unit_type") == "base":
            limit = float(record.get("entry_limit_price") or 0)
            if limit and entry.open > limit:
                record.update({
                    "status": "次日開盤未達進場條件",
                    "base_status": "次日開盤未達進場條件",
                    "entry_date": entry.date,
                    "entry_price": round(entry.open, 4),
                    "unresolved": False,
                })
                return True
        record.update({
            "status": "持有中",
            "base_status": "持有中" if record.get("unit_type") == "base" else record.get("base_status", "-"),
            "addon_status": "持有中" if record.get("unit_type") == "addon" else record.get("addon_status", "-"),
            "entry_date": entry.date,
            "entry_price": round(entry.open, 4),
            "unresolved": True,
        })
        changed = True

    if entry_index is None or record.get("status") != "持有中":
        return changed

    entry = rows[entry_index]
    if record.get("unit_type") == "base":
        confirm_index, confirm_reason = pbv23.first_confirmation_index(
            rows, indicators, signal_index, entry_index, resolved_benchmark_rows, resolved_benchmark_dates,
        )
        exit_data = apply_breakeven_lock(
            entry,
            rows,
            entry_index,
            confirm_index,
            BASE_EXIT_POLICY(entry, rows, indicators, signal_index, entry_index, confirm_index),
        )
        if confirm_reason and not record.get("confirm_reason"):
            record["confirm_reason"] = confirm_reason
            record["confirm_date"] = rows[confirm_index].date if confirm_index is not None else None
            changed = True
    else:
        confirm_index = dates.get(str(record.get("confirm_date") or ""))
        if confirm_index is None:
            return changed
        exit_data = pbv23.structure_addon_exit(entry, rows, indicators, signal_index, entry_index, confirm_index)

    record["unrealized_return_pct"] = round((rows[-1].close / entry.open - 1) * 100, 2)
    changed = True
    if not exit_data.get("unresolved") and exit_data.get("exit_reason") != "latest_close":
        record.update({
            "status": "已出場",
            "base_status": "已出場" if record.get("unit_type") == "base" else record.get("base_status", "-"),
            "addon_status": "已出場" if record.get("unit_type") == "addon" else record.get("addon_status", "-"),
            "exit_date": exit_data.get("exit_date"),
            "exit_price": exit_data.get("exit_price"),
            "exit_reason": exit_data.get("exit_reason"),
            "return_pct": exit_data.get("return_pct"),
            "holding_days": exit_data.get("holding_days"),
            "unresolved": False,
        })
    for key in ("initial_structure_low", "final_structure_low", "dynamic_structure_update_count", "dynamic_structure_policy"):
        if exit_data.get(key) is not None and record.get(key) != exit_data.get(key):
            record[key] = exit_data.get(key)
            changed = True
    return changed


def sync_forward_records(
    radar: dict[str, Any],
    series: SeriesMap,
    records: list[dict[str, Any]] | None = None,
    benchmark_rows: list[Row] | None = None,
    benchmark_dates: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    if records is None:
        records = load_json(FORWARD_JSON, [])
    resolved_benchmark_rows, resolved_benchmark_dates = _resolve_benchmark(benchmark_rows, benchmark_dates)
    changed = append_forward_candidates(records, radar)
    for record in records:
        for key in ("status", "base_status", "addon_status"):
            normalized = normalize_status_text(record.get(key))
            if normalized != record.get(key):
                record[key] = normalized
                changed = True
        changed = update_forward_record(record, series, resolved_benchmark_rows, resolved_benchmark_dates) or changed
    changed = reconcile_duplicate_forward_mothers(records, series) or changed
    records.sort(key=lambda row: (str(row.get("signal_date") or ""), str(row.get("id") or "")), reverse=True)
    if changed or not FORWARD_JSON.exists():
        write_json(FORWARD_JSON, records)
    return records


def build_strategy(backtest: dict[str, Any]) -> dict[str, Any]:
    strategy_source = backtest.get("strategy", {})
    return {
        "name": STRATEGY_NAME,
        "code": STRATEGY_CODE,
        "code_meaning": STRATEGY_CODE_MEANING,
        "title": f"{STRATEGY_CODE} {STRATEGY_NAME}",
        "status": "回測版本已確立，追蹤中。",
        "description": "MWP-C 先從主升段回檔訊號中，保留次日開盤相對訊號日收盤折價 2% 的母單候選，再套用 MA20 5 日斜率濾網與低頻加碼規則。每個母單生命週期最多 1 筆加碼，MA20 回測帶 1.9%，並把母單出場升級成 30 日整理低點保護，正式回測的總進場單位控制在 300 以內。",
        "entry_rule": "母單訊號來自主升段中的回檔買點掃描；股價需出現符合條件的回檔型態，並通過 MA20 5 日斜率大於 0、同股生命週期乾淨、以及 10 個交易日同股排除期間等檢查。正式進場還必須滿足次一交易日開盤價 <= 訊號日收盤價 x 0.98。",
        "main_uptrend_pullback_items": [
            "股價原本就處於主升段：20MA > 60MA，收盤價位於 60MA 之上，且 60MA 近 20 個交易日斜率 >= 3%。",
            "近一段時間曾出現突破或轉強跡象，不是長期弱勢後的隨機反彈。",
            "回檔型態一：回測 20MA 附近後守住，條件可寫成 low <= 20MA x 1.03 且 close >= 20MA x 0.98。",
            "回檔型態二：前一天收盤跌到 20MA 下方，今天重新收回 20MA 之上。",
            "回檔型態三：回測 10MA 後止穩，條件可寫成 low <= 10MA x 1.02、close >= 10MA、close >= open，且最近 3 天形成新的短線回檔低點。",
            "月線回檔型態還要搭配月線結構沒有剛發生明顯轉弱，避免把趨勢已壞掉的個股當成健康回檔。",
        ],
        "entry_rule_items": [
            "大盤總開關開啟：0050 需站上 MA20 與 MA60、MA20 > MA60 且斜率 > 0（非多頭自動進入防禦觀望，不新開 Pullback 母單）。",
            "必須先出現上面任一種主升段回檔型態。",
            "20MA 5 日斜率 > 0。",
            "同一檔股票不能已有仍在進行中的母單生命週期。",
            "同一檔股票需通過 10 個交易日同股排除期間，避免太密集重複進場。",
            "正式進場還必須滿足次一交易日開盤價 <= 訊號日收盤價 x 0.98。",
        ],
        "addon_rule": "加碼訊號只允許出現在母單仍持有期間；每個母單生命週期最多 1 筆加碼，必須回測 MA20 1.9% 範圍內，且前 10 個交易日不能有同股買進或買進候選。加碼單本身仍沿用原本固定結構低點，不跟著 30 日整理低點一起上移。",
        "risk_rule": "母單有 7% 硬停損；一旦確認強於 0050 且最高浮盈曾達 +15% 以上，硬停損會自動上移至 +0.8% 保本線（鎖住本金與手續費）；只有在盤中高點突破前一段 30 日整理區高點後，才會將防守線上移成 30 日區間低點並守到跌破 MA20 與整理低點隔日開盤出場。",
        "risk_rule_items": [
            "母單進場後立即有 7% 硬停損；若隔日跳空低於停損價，則以開盤價出場。",
            "母單取得 0050 確認且盤中最高浮盈曾達 +15% 以上後，強制將底線上移至 +0.8% 保本線，杜絕大賺抱回虧損。",
            "母單若盤中高點突破前一段 30 日整理區高點，就把那段 30 日區間最低 low 上移成新的整理低點防守線。",
            "母單收盤若同時跌破 MA20 與最新 30 日整理低點，採隔日開盤出場。",
            "加碼單仍沿用原本固定結構低點；收盤跌破 MA20 與固定結構低點時出場，另保留 15% 收盤災難停損。",
            "只要母單先出場，所有仍持有中的加碼單都會同步關閉。",
        ],
        "take_profit_rule": "不設固定獲利上限！確認並獲利超過 +15% 後即啟動「+0.8% 保本線」防守，其餘空間交給「MA20 + 最新 30 日整理低點」讓強勢主升段盡情發揮。未觸發前以最新收盤價估值。",
        "technical_filter": "0050 多頭總開關 + MA20 5 日斜率大於 0 + 確認後+15%保本鎖利",
        "source_title": strategy_source.get("title"),
    }


def run() -> dict[str, Any]:
    backtest = load_json(BACKTEST_JSON, {})
    framework_summary = backtest.get("framework_summary", {})
    units = backtest.get("units", [])
    packages = backtest.get("packages", [])
    baseline = backtest.get("baseline_without_filter", {})
    series = make_series_map()
    benchmark_rows, benchmark_dates = load_benchmark_series()
    target_date = latest_market_date(series)
    regime = market_regime_snapshot(benchmark_rows, target_date)
    forward_records = load_json(FORWARD_JSON, [])
    radar = build_daily_radar(backtest, series, forward_records, benchmark_rows, benchmark_dates, regime=regime)
    forward_records = sync_forward_records(radar, series, forward_records, benchmark_rows, benchmark_dates)
    regime_engine_radar = build_regime_engine_radar(series, target_date or "", regime) if target_date else {}

    continued_historical_units = refresh_historical_unresolved_units(units, series, benchmark_rows, benchmark_dates)
    unresolved_units = [compact_unit(row) for row in continued_historical_units if row.get("unresolved")]
    realized_units = [compact_unit(row) for row in units if not row.get("unresolved")]
    realized_units.extend(compact_unit(row) for row in continued_historical_units if not row.get("unresolved"))
    unresolved_packages = [compact_package(row) for row in packages if row.get("unresolved")]
    unresolved_units.sort(key=lambda row: (float(row.get("return_pct") or 0), str(row.get("signal_date") or "")), reverse=True)
    realized_units.sort(key=lambda row: (str(row.get("exit_date") or ""), float(row.get("pnl") or 0)), reverse=True)
    unresolved_packages.sort(key=lambda row: (float(row.get("package_return_pct") or 0), str(row.get("signal_date") or "")), reverse=True)

    sig_dates = [str(row.get("signal_date") or "") for row in units if row.get("signal_date")]
    period_start = min(sig_dates) if sig_dates else "2025-09-19"
    period_end = str(max((row.get("exit_date") or "" for row in units if row.get("exit_date")), default="2026-06-29"))
    period_label = f"{period_start} ～ {period_end}"

    return {
        "strategy": build_strategy(backtest),
        "backtest": {
            "period_label": period_label,
            "baseline_full_units": compact_summary(baseline.get("full_units")),
            "baseline_random_unit_stock_test": baseline.get("random_unit_stock_test"),
            "baseline_random_package_stock_test": baseline.get("random_package_stock_test"),
            "mwp_c_full_units": compact_summary((framework_summary.get("chronological_unit") or {}).get("full")),
            "mwp_c_full_packages": compact_summary((framework_summary.get("chronological_package") or {}).get("full")),
            "mwp_c_base_units": compact_summary(framework_summary.get("base_units")),
            "mwp_c_addon_units": compact_summary(framework_summary.get("addon_units")),
            "mwp_c_random_unit_stock_test": (backtest.get("unit_random_statistics") or {}).get("stock_test"),
            "mwp_c_random_package_stock_test": (backtest.get("package_random_statistics") or {}).get("stock_test"),
            "selected_lifecycles": framework_summary.get("selected_lifecycles"),
            "selected_units": framework_summary.get("selected_units"),
            "excluded_lifecycles": framework_summary.get("excluded_lifecycles"),
            "excluded_units": framework_summary.get("excluded_units"),
            "stop_loss_lifecycle_rate_pct": framework_summary.get("stop_loss_lifecycle_rate_pct"),
            "lifecycle_violations": framework_summary.get("lifecycle_violations"),
            "no_addon_full": compact_summary(baseline.get("full_units")),
            "no_addon_random_stock_test": baseline.get("random_unit_stock_test"),
            "addon_full_units": compact_summary((framework_summary.get("chronological_unit") or {}).get("full")),
            "addon_base_units": compact_summary(framework_summary.get("base_units")),
            "addon_addon_units": compact_summary(framework_summary.get("addon_units")),
            "addon_random_unit_stock_test": (backtest.get("unit_random_statistics") or {}).get("stock_test"),
            "addon_random_package_stock_test": (backtest.get("package_random_statistics") or {}).get("stock_test"),
        },
        "tracking": {
            "as_of_daily_signal_date": radar.get("as_of_date"),
            "market_regime": regime,
            "regime_engine_radar": regime_engine_radar,
            "daily_mwp_c_radar": radar,
            "daily_pullback_radar_candidates": radar.get("all", []),
            "formal_forward_records": forward_records,
            "formal_forward_note": "這裡只記錄正式追蹤名單。訊號一旦在當日成立，就以該訊號日鎖定 cohort，之後只用未來資料更新進場、持有、出場與報酬，不回頭補做事後挑選。",
            "historical_tracking_note": "歷史回測在資料截止日仍未出場的單位會每日續算；持有中的單位以最新收盤估值，觸發出場後會轉入歷史已實現損益。這條歷史資料流不參與正式追蹤、雷達或同股冷卻判定。",
            "historical_unresolved_units": unresolved_units,
            "historical_realized_units": realized_units,
            "historical_unresolved_packages": unresolved_packages,
        },
        "source_reports": {
            "backtest": "mwp_c_return_first_capped.json",
            "baseline_reference": "mwp_c_return_first_capped.json#baseline_without_filter",
            "technical_filter_experiment": "mwp_technical_filter_experiment.json",
            "daily_radar": "由 build_mwp_a_strategy_tracking.py 內的 MWP-C 精準掃描器產生",
            "formal_forward_records": "mwp_c_forward_records.json",
        },
    }


def main() -> None:
    payload = run()
    write_json(OUT_JSON, payload)
    radar = payload["tracking"]["daily_mwp_c_radar"]
    print(json.dumps({
        "output": str(OUT_JSON),
        "forward_records": str(FORWARD_JSON),
        "strategy": payload["strategy"]["code"],
        "tracking_counts": {
            "new_mother_candidates": len(radar["new_mother_candidates"]),
            "addon_candidates": len(radar["addon_candidates"]),
            "watchlist_near_misses": len(radar["watchlist_near_misses"]),
            "exit_candidates": len(radar["exit_candidates"]),
            "cooldown_blocked": len(radar["cooldown_blocked"]),
            "formal_forward_records": len(payload["tracking"]["formal_forward_records"]),
            "historical_unresolved_units": len(payload["tracking"]["historical_unresolved_units"]),
            "historical_realized_units": len(payload["tracking"]["historical_realized_units"]),
        },
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
