#!/usr/bin/env python3
"""A/B experiment comparing market-regime switches, entry/stop refinements, and bear-market alternatives."""

from __future__ import annotations

import json
import statistics
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

import analyze_pullback_pb_v23_independent_lifecycle as pbv23
from analyze_mwp_c_consolidation_parameter_sweep import make_base_exit
from analyze_recent_all_signal_backtest import detect_category
from analyze_recent_breakout_backtest import MIN_SIGNAL_VOLUME_SHARES
from benchmark_data import continuous_benchmark_closes, load_benchmark_series
from run_market_backtest import STRATEGIES, Row, csv_files, moving_average, prepare, read_rows

REPORT_DIR = Path("reports")
OUT_JSON = REPORT_DIR / "mwp_c_bear_regime_experiment.json"

ROUND_TRIP_COST_PCT = 0.585  # ~0.1425%*2*0.6 + 0.3% tax ~ 0.47%-0.585% (conservative 0.585%)
COOLDOWN_TRADING_DAYS = 10
BASE_EXIT_POLICY = make_base_exit(30, "high")
FORWARD_WINDOW_START = "2026-06-29"


def load_all_series() -> dict[tuple[str, str], tuple[list[Row], dict[str, list[float | None]], dict[str, int]]]:
    series: dict[tuple[str, str], tuple[list[Row], dict[str, list[float | None]], dict[str, int]]] = {}
    for path in csv_files():
        rows = read_rows(path)
        if len(rows) < 80:
            continue
        key = (rows[-1].market.upper(), rows[-1].stock_no)
        series[key] = (rows, prepare(rows), {row.date: i for i, row in enumerate(rows)})
    return series


def strategy_signal_for_category(
    rows: list[Row],
    indicators: dict[str, list[float | None]],
    i: int,
    wanted_category: str,
    require_ma20_slope_pos: bool = True,
) -> str | None:
    if rows[i].volume < MIN_SIGNAL_VOLUME_SHARES:
        return None
    if require_ma20_slope_pos:
        ma20 = indicators["ma20"][i]
        ma20_5 = indicators["ma20"][i - 5] if i >= 5 else None
        if not ma20 or not ma20_5 or ma20 <= ma20_5:
            return None
    reasons: list[str] = []
    for signal_fn in STRATEGIES.values():
        r = signal_fn(rows, indicators, i)
        if r:
            reasons.append(r)
    if not reasons:
        return None
    if detect_category({"reasons": reasons}) != wanted_category:
        return None
    return " / ".join(reasons)


def build_regime_map(bench_rows: list[Row]) -> dict[str, dict[str, Any]]:
    adj_closes = continuous_benchmark_closes(bench_rows)
    ma10 = moving_average(adj_closes, 10)
    ma20 = moving_average(adj_closes, 20)
    ma60 = moving_average(adj_closes, 60)
    regimes: dict[str, dict[str, Any]] = {}
    for i, row in enumerate(bench_rows):
        c = adj_closes[i]
        m10 = ma10[i]
        m20 = ma20[i]
        m60 = ma60[i]
        c_20ago = adj_closes[i - 20] if i >= 20 else None
        ret_20d = (c / c_20ago - 1.0) * 100.0 if c_20ago else 0.0
        if m20 is not None and m60 is not None:
            if c > m60 and m20 > m60:
                state = "BULL"
            elif c < m60 and m20 < m60:
                state = "BEAR"
            else:
                state = "CHOP"
        else:
            state = "CHOP"
        regimes[row.date] = {
            "state": state,
            "close": c,
            "ma10": m10,
            "ma20": m20,
            "ma60": m60,
            "ret_20d": ret_20d,
        }
    return regimes


def trailing_exit_mwpc(
    entry: Row,
    rows: list[Row],
    indicators: dict[str, list[float | None]],
    signal_index: int,
    entry_index: int,
    confirm_index: int | None,
    hard_stop_pct: float = 0.07,
    trailing_trigger_pct: float = 0.10,
    trailing_drawdown_pct: float = 0.07,
) -> dict[str, Any]:
    """MWP-C consolidation exit enhanced with a profit-protection trailing stop."""
    base_res = BASE_EXIT_POLICY(entry, rows, indicators, signal_index, entry_index, confirm_index)
    # Walk bar-by-bar from entry_index to see if trailing protection triggers earlier than base_res
    base_exit_date = str(base_res.get("exit_date") or rows[-1].date)
    peak_close = entry.open
    armed = False
    ma10_list = indicators.get("ma10") or []

    for i in range(entry_index, len(rows) - 1):
        bar = rows[i]
        if bar.date > base_exit_date and not base_res.get("unresolved"):
            break
        if bar.close > peak_close:
            peak_close = bar.close
        if (peak_close / entry.open - 1.0) >= trailing_trigger_pct:
            armed = True

        # Hard stop check same as base
        stop_price = entry.open * (1.0 - hard_stop_pct)
        if i == entry_index and bar.open <= stop_price:
            return base_res
        if bar.low <= stop_price:
            return base_res

        if armed:
            ma10 = ma10_list[i] if i < len(ma10_list) else None
            dd_hit = bar.close <= peak_close * (1.0 - trailing_drawdown_pct)
            ma10_hit = ma10 is not None and bar.close < float(ma10)
            if dd_hit and ma10_hit:
                nxt = rows[i + 1]
                ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                return {
                    "exit_date": nxt.date,
                    "exit_price": round(nxt.open, 4),
                    "holding_days": (i + 1) - entry_index + 1,
                    "return_pct": ret,
                    "pnl": round(100_000 * ret / 100.0),
                    "exit_reason": "trailing_profit_protect",
                    "unresolved": False,
                }
    return base_res


def bear_oversold_rebound_signal(rows: list[Row], indicators: dict[str, list[float | None]], i: int) -> str | None:
    """Bear-market short-term mean-reversion signal: oversold + volume bullish reversal candle."""
    if i < 25:
        return None
    bar = rows[i]
    prev = rows[i - 1]
    if bar.volume < MIN_SIGNAL_VOLUME_SHARES:
        return None
    ma5 = indicators["ma5"][i]
    ma20 = indicators["ma20"][i]
    if ma5 is None or ma20 is None or ma20 <= 0:
        return None
    bias20 = (bar.close / float(ma20) - 1.0) * 100.0
    if bias20 > -5.5:
        return None
    recent_high = max(r.high for r in rows[i - 12 : i])
    if recent_high <= 0 or (bar.close / recent_high - 1.0) > -0.11:
        return None
    avg_vol = sum(r.volume for r in rows[i - 20 : i]) / 20.0
    if avg_vol <= 0 or bar.volume < avg_vol * 1.4:
        return None
    span = bar.high - bar.low
    if span <= 0 or bar.close <= bar.open:
        return None
    # Bullish reversal closing in upper half of day's range and reclaiming MA5 or previous close
    if (bar.close - bar.low) / span < 0.55:
        return None
    if bar.close <= prev.close and bar.close < float(ma5):
        return None
    return f"oversold_rebound_bias{bias20:.1f}%"


def exit_bear_rebound(entry: Row, rows: list[Row], entry_index: int) -> dict[str, Any]:
    stop_price = entry.open * 0.95  # -5% hard stop
    target_price = entry.open * 1.08  # +8% profit target
    sig_low = rows[entry_index - 1].low if entry_index > 0 else entry.low
    max_hold = 6

    for i in range(entry_index, len(rows)):
        bar = rows[i]
        days = i - entry_index + 1
        if bar.open <= stop_price:
            ret = round((bar.open / entry.open - 1.0) * 100.0, 2)
            return {"exit_date": bar.date, "exit_price": bar.open, "holding_days": days, "return_pct": ret, "exit_reason": "rebound_gap_stop5", "unresolved": False}
        if bar.low <= stop_price:
            ret = -5.0
            return {"exit_date": bar.date, "exit_price": round(stop_price, 4), "holding_days": days, "return_pct": ret, "exit_reason": "rebound_hard_stop5", "unresolved": False}
        if bar.high >= target_price:
            exit_p = max(bar.open, target_price) if bar.open >= target_price else target_price
            ret = round((exit_p / entry.open - 1.0) * 100.0, 2)
            return {"exit_date": bar.date, "exit_price": round(exit_p, 4), "holding_days": days, "return_pct": ret, "exit_reason": "rebound_tp8", "unresolved": False}
        if i + 1 < len(rows) and (days >= max_hold or bar.close < sig_low):
            nxt = rows[i + 1]
            ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
            reason = "rebound_break_siglow" if bar.close < sig_low else "rebound_time_stop"
            return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": reason, "unresolved": False}

    last = rows[-1]
    ret = round((last.close / entry.open - 1.0) * 100.0, 2)
    return {"exit_date": last.date, "exit_price": last.close, "holding_days": len(rows) - entry_index, "return_pct": ret, "exit_reason": "latest_close", "unresolved": True}


def rs_leader_breakout_signal(
    rows: list[Row],
    indicators: dict[str, list[float | None]],
    i: int,
    bench_ret_20d: float,
) -> str | None:
    """Counter-trend / main-wave RS leader breakout: 20d RS >> 0050, trend aligned, 20d high breakout with volume."""
    if i < 65:
        return None
    bar = rows[i]
    if bar.volume < MIN_SIGNAL_VOLUME_SHARES:
        return None
    ma10 = indicators["ma10"][i]
    ma20 = indicators["ma20"][i]
    ma60 = indicators["ma60"][i]
    ma20_5ago = indicators["ma20"][i - 5]
    if None in (ma10, ma20, ma60, ma20_5ago):
        return None
    if not (bar.close > float(ma10) > float(ma20) > float(ma60) and float(ma20) > float(ma20_5ago)):
        return None
    # Relative strength vs 0050 over 20 trading days >= +8%
    stock_ret_20d = (bar.close / rows[i - 20].close - 1.0) * 100.0
    rs_diff = stock_ret_20d - bench_ret_20d
    if rs_diff < 10.0:
        return None
    # Breakout to 20d high on strong green bar & volume expansion
    prev_20_high = max(r.close for r in rows[i - 20 : i])
    if bar.close <= prev_20_high:
        return None
    if bar.close <= bar.open or (bar.close / rows[i - 1].close - 1.0) < 0.025:
        return None
    avg_vol = sum(r.volume for r in rows[i - 20 : i]) / 20.0
    if avg_vol <= 0 or bar.volume < avg_vol * 1.5:
        return None
    # Avoid extreme overextension above MA20
    if (bar.close / float(ma20) - 1.0) > 0.18:
        return None
    return f"rs_leader_breakout_rs+{rs_diff:.1f}%"


def exit_rs_leader(entry: Row, rows: list[Row], indicators: dict[str, list[float | None]], entry_index: int) -> dict[str, Any]:
    stop_price = entry.open * 0.94  # -6% hard stop
    peak_close = entry.open
    ma10_list = indicators["ma10"]
    ma20_list = indicators["ma20"]

    for i in range(entry_index, len(rows)):
        bar = rows[i]
        days = i - entry_index + 1
        if bar.close > peak_close:
            peak_close = bar.close
        if bar.open <= stop_price:
            ret = round((bar.open / entry.open - 1.0) * 100.0, 2)
            return {"exit_date": bar.date, "exit_price": bar.open, "holding_days": days, "return_pct": ret, "exit_reason": "rs_gap_stop6", "unresolved": False}
        if bar.low <= stop_price:
            ret = -6.0
            return {"exit_date": bar.date, "exit_price": round(stop_price, 4), "holding_days": days, "return_pct": ret, "exit_reason": "rs_hard_stop6", "unresolved": False}
        if i + 1 < len(rows):
            ma10 = ma10_list[i]
            ma20 = ma20_list[i]
            gain = peak_close / entry.open - 1.0
            # Once gained >= 10%, protect with MA10; otherwise break MA20 exits
            if gain >= 0.10 and ma10 is not None and bar.close < float(ma10):
                nxt = rows[i + 1]
                ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": "rs_trailing_ma10", "unresolved": False}
            if ma20 is not None and bar.close < float(ma20):
                nxt = rows[i + 1]
                ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": "rs_break_ma20", "unresolved": False}

    last = rows[-1]
    ret = round((last.close / entry.open - 1.0) * 100.0, 2)
    return {"exit_date": last.date, "exit_price": last.close, "holding_days": len(rows) - entry_index, "return_pct": ret, "exit_reason": "latest_close", "unresolved": True}


def entry_filter_discount2(sig_close: float, next_open: float) -> bool:
    return next_open <= sig_close * 0.98


def entry_filter_normal(sig_close: float, next_open: float) -> bool:
    # Avoid extreme gap down knives (<-2.5%) AND avoid chasing extreme gap ups (>+2.5%)
    return sig_close * 0.975 <= next_open <= sig_close * 1.025


def entry_filter_flat_to_up(sig_close: float, next_open: float) -> bool:
    # Strictly avoid red gap downs: open between -1.0% and +3.0%
    return sig_close * 0.99 <= next_open <= sig_close * 1.03


def summarize_trades(trades: list[dict[str, Any]], label: str, window_start: str | None = None) -> dict[str, Any]:
    subset = [t for t in trades if window_start is None or t["signal_date"] >= window_start]
    closed = [t for t in subset if not t["unresolved"]]
    open_pos = [t for t in subset if t["unresolved"]]
    closed_sorted = sorted(closed, key=lambda t: (t["exit_date"], t["entry_date"], t["stock_no"]))

    net_returns = [t["return_pct"] - ROUND_TRIP_COST_PCT for t in closed_sorted]
    gross_returns = [t["return_pct"] for t in closed_sorted]
    net_pnls = [round(t["position_twd"] * (t["return_pct"] - ROUND_TRIP_COST_PCT) / 100.0) for t in closed_sorted]
    gross_pnls = [round(t["position_twd"] * t["return_pct"] / 100.0) for t in closed_sorted]

    wins = [r for r in net_returns if r > 0]
    losses = [r for r in net_returns if r <= 0]
    gross_profit_twd = sum(p for p in net_pnls if p > 0)
    gross_loss_twd = abs(sum(p for p in net_pnls if p <= 0))
    profit_factor = round(gross_profit_twd / gross_loss_twd, 2) if gross_loss_twd > 0 else (99.9 if gross_profit_twd > 0 else 0.0)

    # Max consecutive losses & equity curve drawdown (sequential by exit date)
    max_consec_loss = 0
    curr_loss = 0
    equity = 0
    peak_eq = 0
    max_dd = 0
    for r, pnl in zip(net_returns, net_pnls):
        if r <= 0:
            curr_loss += 1
            max_consec_loss = max(max_consec_loss, curr_loss)
        else:
            curr_loss = 0
        equity += pnl
        peak_eq = max(peak_eq, equity)
        max_dd = min(max_dd, equity - peak_eq)

    hard_stops = sum(1 for t in closed if "stop" in str(t["exit_reason"]))
    return {
        "label": label,
        "total_entered": len(subset),
        "closed": len(closed),
        "open": len(open_pos),
        "win_count_net": len(wins),
        "win_rate_net_pct": round(len(wins) / len(closed) * 100.0, 2) if closed else 0.0,
        "avg_gross_ret_pct": round(statistics.mean(gross_returns), 2) if gross_returns else 0.0,
        "avg_net_ret_pct": round(statistics.mean(net_returns), 2) if net_returns else 0.0,
        "median_net_ret_pct": round(statistics.median(net_returns), 2) if net_returns else 0.0,
        "net_total_pnl_twd": sum(net_pnls),
        "gross_total_pnl_twd": sum(gross_pnls),
        "profit_factor": profit_factor,
        "stop_loss_count": hard_stops,
        "max_consec_losses": max_consec_loss,
        "max_drawdown_twd": max_dd,
        "open_unrealized_pnl_twd": sum(round(t["position_twd"] * t["return_pct"] / 100.0) for t in open_pos),
    }


def precompute_signals(
    series: dict[tuple[str, str], tuple[list[Row], dict[str, list[float | None]], dict[str, int]]],
    regimes: dict[str, dict[str, Any]],
) -> dict[tuple[str, str], list[tuple[int, str, str, str]]]:
    """Scan each stock once to emit candidate (bar_index, engine_type, reason, regime_state) events."""
    events_by_stock: dict[tuple[str, str], list[tuple[int, str, str, str]]] = {}
    for key, (rows, indicators, _dates) in series.items():
        stock_events: list[tuple[int, str, str, str]] = []
        ma20_list = indicators["ma20"]
        for i in range(60, len(rows) - 1):
            bar = rows[i]
            reg = regimes.get(bar.date)
            if not reg:
                continue
            state = reg["state"]
            if bar.volume >= MIN_SIGNAL_VOLUME_SHARES:
                ma20 = ma20_list[i]
                ma20_5 = ma20_list[i - 5]
                if ma20 and ma20_5 and ma20 > ma20_5:
                    reasons: list[str] = []
                    for signal_fn in STRATEGIES.values():
                        r = signal_fn(rows, indicators, i)
                        if r:
                            reasons.append(r)
                    if reasons:
                        cat = detect_category({"reasons": reasons})
                        eng = "pullback" if cat == "pullback" else "orig_breakout"
                        stock_events.append((i, eng, " / ".join(reasons), state))
            reb = bear_oversold_rebound_signal(rows, indicators, i)
            if reb:
                stock_events.append((i, "rebound", reb, state))
            rs = rs_leader_breakout_signal(rows, indicators, i, reg["ret_20d"])
            if rs:
                stock_events.append((i, "rs_leader", rs, state))
        if stock_events:
            events_by_stock[key] = stock_events
    return events_by_stock


def run_strategy_variant(
    series: dict[tuple[str, str], tuple[list[Row], dict[str, list[float | None]], dict[str, int]]],
    events_by_stock: dict[tuple[str, str], list[tuple[int, str, str, str]]],
    bench_rows: list[Row],
    bench_dates: dict[str, int],
    *,
    allowed_regimes: set[str],
    signal_mode: str,  # "pullback", "orig_breakout", "rebound", "rs_leader", "combo_pb_rebound", "combo_pb_rs"
    entry_mode: str,   # "discount2", "normal", "flat_up"
    trailing_protect: bool = False,
    include_addons: bool = False,
    position_twd: int = 100_000,
    bear_position_twd: int = 50_000,
) -> list[dict[str, Any]]:
    trades: list[dict[str, Any]] = []

    for key, stock_events in events_by_stock.items():
        market, stock_no = key
        rows, indicators, dates = series[key]
        active_until_idx = -1
        last_buy_idx = -999
        for i, ev_engine, reason, state in stock_events:
            if i <= active_until_idx:
                continue
            if i - last_buy_idx <= COOLDOWN_TRADING_DAYS:
                continue
            if state not in allowed_regimes:
                continue

            engine = None
            unit_size = position_twd
            if signal_mode in {"pullback", "orig_breakout"} and ev_engine == signal_mode:
                engine = ev_engine
            elif signal_mode == "rebound" and ev_engine == "rebound":
                engine = "rebound"
                unit_size = bear_position_twd
            elif signal_mode == "rs_leader" and ev_engine == "rs_leader":
                engine = "rs_leader"
                unit_size = position_twd if state == "BULL" else bear_position_twd
            elif signal_mode == "combo_pb_rebound":
                if state == "BULL" and ev_engine == "pullback":
                    engine = "pullback"
                elif state != "BULL" and ev_engine == "rebound":
                    engine = "rebound"
                    unit_size = bear_position_twd
            elif signal_mode == "combo_pb_rs":
                if state == "BULL" and ev_engine == "pullback":
                    engine = "pullback"
                elif state != "BULL" and ev_engine == "rs_leader":
                    engine = "rs_leader"
                    unit_size = bear_position_twd

            if not engine:
                continue

            sig_bar = rows[i]
            entry_idx = i + 1
            entry_bar = rows[entry_idx]
            if engine == "pullback":
                if entry_mode == "discount2" and not entry_filter_discount2(sig_bar.close, entry_bar.open):
                    continue
                if entry_mode == "normal" and not entry_filter_normal(sig_bar.close, entry_bar.open):
                    continue
                if entry_mode == "flat_up" and not entry_filter_flat_to_up(sig_bar.close, entry_bar.open):
                    continue
            elif engine == "rebound":
                if not (sig_bar.close * 0.97 <= entry_bar.open <= sig_bar.close * 1.02):
                    continue
            elif engine in {"rs_leader", "orig_breakout"}:
                if not entry_filter_flat_to_up(sig_bar.close, entry_bar.open):
                    continue

            last_buy_idx = entry_idx
            if engine == "pullback":
                conf_idx, _ = pbv23.first_confirmation_index(rows, indicators, i, entry_idx, bench_rows, bench_dates)
                if trailing_protect:
                    ex = trailing_exit_mwpc(entry_bar, rows, indicators, i, entry_idx, conf_idx)
                else:
                    ex = BASE_EXIT_POLICY(entry_bar, rows, indicators, i, entry_idx, conf_idx)
            elif engine == "rebound":
                ex = exit_bear_rebound(entry_bar, rows, entry_idx)
            else:
                ex = exit_rs_leader(entry_bar, rows, indicators, entry_idx)

            exit_idx = dates.get(str(ex["exit_date"])) if not ex["unresolved"] else (len(rows) - 1)
            active_until_idx = exit_idx if exit_idx is not None else entry_idx

            trades.append({
                "market": market,
                "stock_no": stock_no,
                "stock_name": sig_bar.stock_name,
                "engine": engine,
                "regime": state,
                "signal_date": sig_bar.date,
                "entry_date": entry_bar.date,
                "entry_price": entry_bar.open,
                "position_twd": unit_size,
                **ex,
            })

            if include_addons and engine == "pullback":
                addons = pbv23.scan_addons(
                    {"market": market, "stock_no": stock_no, "stock_name": sig_bar.stock_name, "signal_date": sig_bar.date, "same_stock_buy_signal_entry_dates": []},
                    rows, indicators, dates, i, entry_idx, bench_rows, bench_dates,
                    {"id": "exp", "max_addons": 5, "min_spacing": 5},
                    base_exit_index=(dates.get(str(ex["exit_date"])) if not ex["unresolved"] else None),
                    base_exit_data=ex,
                )
                for ad in addons:
                    trades.append({
                        "market": market,
                        "stock_no": stock_no,
                        "stock_name": sig_bar.stock_name,
                        "engine": "pullback_addon",
                        "regime": state,
                        "signal_date": ad.get("signal_date", sig_bar.date),
                        "entry_date": ad["entry_date"],
                        "entry_price": ad["entry_price"],
                        "position_twd": unit_size,
                        "exit_date": ad["exit_date"],
                        "exit_price": ad["exit_price"],
                        "holding_days": ad["holding_days"],
                        "return_pct": ad["return_pct"],
                        "exit_reason": ad["exit_reason"],
                        "unresolved": ad["unresolved"],
                    })

    return trades


def main() -> None:
    t0 = time.time()
    bench_rows, bench_dates = load_benchmark_series()
    regimes = build_regime_map(bench_rows)
    series = load_all_series()
    print(f"Loaded {len(series)} stocks and {len(bench_rows)} benchmark rows in {time.time() - t0:.1f}s", flush=True)
    events_by_stock = precompute_signals(series, regimes)
    total_ev = sum(len(v) for v in events_by_stock.values())
    print(f"Precomputed {total_ev} candidate events across {len(events_by_stock)} stocks in {time.time() - t0:.1f}s", flush=True)

    configs = [
        ("A1_raw_mwpc_base", "A1. 原 MWP-C 母單（無濾網 + 折價-2%接刀）", {"BULL", "CHOP", "BEAR"}, "pullback", "discount2", False, False),
        ("A2_raw_mwpc_with_addons", "A2. 原 MWP-C 含加碼（無濾網 + 折價-2%）", {"BULL", "CHOP", "BEAR"}, "pullback", "discount2", False, True),
        ("A3_mwpc_normal_open", "A3. 原 MWP-C 改正常開盤買（-2.5%~+2.5%，無大盤濾網）", {"BULL", "CHOP", "BEAR"}, "pullback", "normal", False, False),
        ("B1_bull_only_discount2", "B1. 0050 多頭總開關（僅 BULL + 原折價-2%）", {"BULL"}, "pullback", "discount2", False, False),
        ("B2_bull_only_normal_open", "B2. 0050 多頭總開關 + 正常開盤買（-2.5%~+2.5%）", {"BULL"}, "pullback", "normal", False, False),
        ("B3_bull_normal_trailing", "B3. 多頭總開關 + 正常開盤 + +10%啟動移動停利", {"BULL"}, "pullback", "normal", True, False),
        ("C_bear_rebound_only", "C. 僅震盪/空頭（CHOP/BEAR）：超跌止跌反彈短打（5萬半倉）", {"CHOP", "BEAR"}, "rebound", "normal", False, False),
        ("D_rs_leader_all_regime", "D. 強勢領先突破（RS>+10% + MA多頭，多頭10萬/非多5萬）", {"BULL", "CHOP", "BEAR"}, "rs_leader", "flat_up", False, False),
        ("D2_rs_leader_bear_chop", "D2. 僅震盪/空頭：逆勢 RS>+10% 領先突破（5萬半倉）", {"CHOP", "BEAR"}, "rs_leader", "flat_up", False, False),
        ("F_orig_breakout_all", "F1. 系統內建突破策略（無大盤濾網，開盤 -1%~+3%，10萬）", {"BULL", "CHOP", "BEAR"}, "orig_breakout", "flat_up", False, False),
        ("F2_orig_breakout_bull", "F2. 系統內建突破策略（僅 BULL 多頭，開盤 -1%~+3%，10萬）", {"BULL"}, "orig_breakout", "flat_up", False, False),
        ("E1_combo_b2_plus_rebound", "E1. 雙引擎（多頭 B2 回檔 + 空頭 C 反彈短打）", {"BULL", "CHOP", "BEAR"}, "combo_pb_rebound", "normal", False, False),
        ("E2_combo_b2_plus_rs", "E2. 雙引擎（多頭 B2 回檔 + 空頭 D2 逆勢領先突破）", {"BULL", "CHOP", "BEAR"}, "combo_pb_rs", "normal", False, False),
        ("E3_combo_b3_plus_rs", "E3. 雙引擎（多頭 B3 含移動停利 + 空頭 D2 逆勢突破）", {"BULL", "CHOP", "BEAR"}, "combo_pb_rs", "normal", True, False),
    ]

    results = []
    for key, label, allowed, sig_m, ent_m, trail, addons in configs:
        trades = run_strategy_variant(
            series, events_by_stock, bench_rows, bench_dates,
            allowed_regimes=allowed,
            signal_mode=sig_m,
            entry_mode=ent_m,
            trailing_protect=trail,
            include_addons=addons,
        )
        full_sum = summarize_trades(trades, label, window_start=None)
        h2_sum = summarize_trades(trades, label, window_start=FORWARD_WINDOW_START)
        results.append({
            "key": key,
            "label": label,
            "full_2026": full_sum,
            "h2_2026_forward_window": h2_sum,
        })
        print(
            f"[{key}]\n"
            f"  ALL(2026): n={full_sum['closed']}(+{full_sum['open']}open) win={full_sum['win_rate_net_pct']}% avg={full_sum['avg_net_ret_pct']}% pf={full_sum['profit_factor']} net={full_sum['net_total_pnl_twd']:+,} dd={full_sum['max_drawdown_twd']:,} consecL={full_sum['max_consec_losses']}\n"
            f"  H2(>=0629): n={h2_sum['closed']}(+{h2_sum['open']}open) win={h2_sum['win_rate_net_pct']}% avg={h2_sum['avg_net_ret_pct']}% pf={h2_sum['profit_factor']} net={h2_sum['net_total_pnl_twd']:+,} dd={h2_sum['max_drawdown_twd']:,} consecL={h2_sum['max_consec_losses']}",
            flush=True,
        )

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "round_trip_cost_pct": ROUND_TRIP_COST_PCT,
        "forward_window_start": FORWARD_WINDOW_START,
        "benchmark_range": f"{bench_rows[0].date}..{bench_rows[-1].date}",
        "results": results,
    }
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSaved experiment report to {OUT_JSON} in {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
