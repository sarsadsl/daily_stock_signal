#!/usr/bin/env python3
"""Focused round-2 experiment: strict MA20+MA60 market gate, tight RS leader, and deep bear rebound."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import analyze_mwp_c_bear_regime_experiment as exp1
from benchmark_data import continuous_benchmark_closes, load_benchmark_series
from run_market_backtest import moving_average
from signal_scoring import signal_score

OUT_JSON = Path("reports/mwp_c_bear_regime_experiment_v2.json")


def build_strict_regime_map(bench_rows: list[Any]) -> dict[str, dict[str, Any]]:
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
        m20_5ago = ma20[i - 5] if i >= 5 else None
        c_20ago = adj_closes[i - 20] if i >= 20 else None
        ret_20d = (c / c_20ago - 1.0) * 100.0 if c_20ago else 0.0
        ma20_slope_pos = m20 is not None and m20_5ago is not None and m20 > m20_5ago
        # Strict bull: above BOTH MA20 and MA60, MA20 > MA60, and MA20 rising
        strict_bull = bool(m20 and m60 and c > m20 > m60 and ma20_slope_pos)
        # Bear: below MA20 and (below MA60 or MA20 falling)
        strict_bear = bool(m20 and m60 and c < m20 and c < m60 and not ma20_slope_pos)
        state = "STRICT_BULL" if strict_bull else ("STRICT_BEAR" if strict_bear else "DEFENSIVE")
        regimes[row.date] = {
            "state": state,
            "close": c,
            "ma10": m10,
            "ma20": m20,
            "ma60": m60,
            "ma20_slope_pos": ma20_slope_pos,
            "ret_20d": ret_20d,
        }
    return regimes


def deep_rebound_signal(rows: list[Any], indicators: dict[str, list[float | None]], i: int) -> str | None:
    """High-conviction oversold reversal: deeper 20d stretch (<= -9%) + capitulation/reversal candle."""
    if i < 25 or rows[i].volume < 1_500_000:
        return None
    bar = rows[i]
    ma20 = indicators["ma20"][i]
    if ma20 is None or ma20 <= 0:
        return None
    bias20 = (bar.close / float(ma20) - 1.0) * 100.0
    if bias20 > -9.0:
        return None
    recent_high = max(r.high for r in rows[i - 12 : i])
    if recent_high <= 0 or (bar.close / recent_high - 1.0) > -0.15:
        return None
    avg_vol = sum(r.volume for r in rows[i - 20 : i]) / 20.0
    if avg_vol <= 0 or bar.volume < avg_vol * 1.6:
        return None
    span = bar.high - bar.low
    if span <= 0 or bar.close <= bar.open:
        return None
    if (bar.close - bar.low) / span < 0.65:
        return None
    return f"deep_rebound_bias{bias20:.1f}%"


def exit_pullback_trail_tight(entry: Any, rows: list[Any], indicators: dict[str, list[float | None]], entry_index: int) -> dict[str, Any]:
    """Pullback exit with -6% hard stop and +6% activation -> break MA10 or 5% trail."""
    stop_price = entry.open * 0.94
    peak_close = entry.open
    armed = False
    ma10_list = indicators["ma10"]
    for i in range(entry_index, len(rows)):
        bar = rows[i]
        days = i - entry_index + 1
        if bar.close > peak_close:
            peak_close = bar.close
        if peak_close / entry.open - 1.0 >= 0.06:
            armed = True
        if bar.open <= stop_price:
            ret = round((bar.open / entry.open - 1.0) * 100.0, 2)
            return {"exit_date": bar.date, "exit_price": bar.open, "holding_days": days, "return_pct": ret, "exit_reason": "pb_gap_stop6", "unresolved": False}
        if bar.low <= stop_price:
            return {"exit_date": bar.date, "exit_price": round(stop_price, 4), "holding_days": days, "return_pct": -6.0, "exit_reason": "pb_hard_stop6", "unresolved": False}
        if armed and i + 1 < len(rows):
            ma10 = ma10_list[i]
            if (ma10 is not None and bar.close < float(ma10)) or (bar.close <= peak_close * 0.95):
                nxt = rows[i + 1]
                ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": "pb_trail_protect", "unresolved": False}
    last = rows[-1]
    ret = round((last.close / entry.open - 1.0) * 100.0, 2)
    return {"exit_date": last.date, "exit_price": last.close, "holding_days": len(rows) - entry_index, "return_pct": ret, "exit_reason": "latest_close", "unresolved": True}


def exit_rs_tight(entry: Any, rows: list[Any], indicators: dict[str, list[float | None]], entry_index: int) -> dict[str, Any]:
    """Momentum breakout exit: -5% hard stop, exit immediately on close below MA10."""
    stop_price = entry.open * 0.95
    ma10_list = indicators["ma10"]
    for i in range(entry_index, len(rows)):
        bar = rows[i]
        days = i - entry_index + 1
        if bar.open <= stop_price:
            ret = round((bar.open / entry.open - 1.0) * 100.0, 2)
            return {"exit_date": bar.date, "exit_price": bar.open, "holding_days": days, "return_pct": ret, "exit_reason": "rs_gap_stop5", "unresolved": False}
        if bar.low <= stop_price:
            return {"exit_date": bar.date, "exit_price": round(stop_price, 4), "holding_days": days, "return_pct": -5.0, "exit_reason": "rs_hard_stop5", "unresolved": False}
        if i + 1 < len(rows):
            ma10 = ma10_list[i]
            if ma10 is not None and bar.close < float(ma10):
                nxt = rows[i + 1]
                ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": "rs_break_ma10", "unresolved": False}
    last = rows[-1]
    ret = round((last.close / entry.open - 1.0) * 100.0, 2)
    return {"exit_date": last.date, "exit_price": last.close, "holding_days": len(rows) - entry_index, "return_pct": ret, "exit_reason": "latest_close", "unresolved": True}


def run_v2() -> None:
    t0 = time.time()
    bench_rows, _ = load_benchmark_series()
    regimes = build_strict_regime_map(bench_rows)
    series = exp1.load_all_series()

    state_counts = {}
    for d, r in regimes.items():
        if d >= "2026-03-01":
            state_counts[r["state"]] = state_counts.get(r["state"], 0) + 1
    print(f"2026-03..12 strict regime days: {state_counts}", flush=True)

    pb_strict_trades = []
    pb_strict_score4_trades = []
    bo_strict_trades = []
    rs_strict_trades = []
    deep_reb_trades = []

    for (market, stock_no), (rows, indicators, dates) in series.items():
        last_pb = -999
        last_bo = -999
        last_rs = -999
        last_reb = -999

        for i in range(60, len(rows) - 1):
            bar = rows[i]
            reg = regimes.get(bar.date)
            if not reg:
                continue
            state = reg["state"]
            entry_idx = i + 1
            entry_bar = rows[entry_idx]

            # 1. Strict Bull Pullback (normal open + tight trail)
            if state == "STRICT_BULL" and i - last_pb > 10:
                reason = exp1.strategy_signal_for_category(rows, indicators, i, "pullback", True)
                if reason and exp1.entry_filter_normal(bar.close, entry_bar.open):
                    last_pb = entry_idx
                    ex = exit_pullback_trail_tight(entry_bar, rows, indicators, entry_idx)
                    sc = signal_score(rows, indicators, i, reason)
                    t = {
                        "market": market, "stock_no": stock_no, "stock_name": bar.stock_name,
                        "signal_date": bar.date, "entry_date": entry_bar.date, "position_twd": 100_000,
                        **ex,
                    }
                    pb_strict_trades.append(t)
                    if (sc.get("score") or 0) >= 4:
                        pb_strict_score4_trades.append(t)

            # 2. Strict Bull Original Breakout (MA10 trail)
            if state == "STRICT_BULL" and i - last_bo > 10:
                reason = exp1.strategy_signal_for_category(rows, indicators, i, "breakout", True)
                if reason and exp1.entry_filter_flat_to_up(bar.close, entry_bar.open):
                    last_bo = entry_idx
                    ex = exit_rs_tight(entry_bar, rows, indicators, entry_idx)
                    bo_strict_trades.append({
                        "market": market, "stock_no": stock_no, "stock_name": bar.stock_name,
                        "signal_date": bar.date, "entry_date": entry_bar.date, "position_twd": 100_000,
                        **ex,
                    })

            # 3. Strict Bull RS Leader Breakout (RS>+10% + MA10 trail)
            if state == "STRICT_BULL" and i - last_rs > 10:
                reason = exp1.rs_leader_breakout_signal(rows, indicators, i, reg["ret_20d"])
                if reason and exp1.entry_filter_flat_to_up(bar.close, entry_bar.open):
                    last_rs = entry_idx
                    ex = exit_rs_tight(entry_bar, rows, indicators, entry_idx)
                    rs_strict_trades.append({
                        "market": market, "stock_no": stock_no, "stock_name": bar.stock_name,
                        "signal_date": bar.date, "entry_date": entry_bar.date, "position_twd": 100_000,
                        **ex,
                    })

            # 4. Bear / Defensive Deep Oversold Rebound (50k half unit)
            if state in {"DEFENSIVE", "STRICT_BEAR"} and i - last_reb > 10:
                reason = deep_rebound_signal(rows, indicators, i)
                if reason and (bar.close * 0.97 <= entry_bar.open <= bar.close * 1.02):
                    last_reb = entry_idx
                    ex = exp1.exit_bear_rebound(entry_bar, rows, entry_idx)
                    deep_reb_trades.append({
                        "market": market, "stock_no": stock_no, "stock_name": bar.stock_name,
                        "signal_date": bar.date, "entry_date": entry_bar.date, "position_twd": 50_000,
                        **ex,
                    })

    groups = [
        ("V2_1_pb_strict_bull_trail6", "V2-1. 嚴格多頭(0050>MA20>MA60) 回檔 + 保本移動停利", pb_strict_trades),
        ("V2_2_pb_strict_bull_score4", "V2-2. 嚴格多頭 回檔 + 高評分(>=4分) + 保本移動停利", pb_strict_score4_trades),
        ("V2_3_bo_strict_bull_ma10", "V2-3. 嚴格多頭 系統原突破 + MA10移動停利(-5%停損)", bo_strict_trades),
        ("V2_4_rs_strict_bull_ma10", "V2-4. 嚴格多頭 RS強勢領先突破 + MA10停利(-5%停損)", rs_strict_trades),
        ("V2_5_deep_bear_rebound", "V2-5. 空頭/防禦 深度超跌(<-9%乖離)反彈短打(5萬半倉)", deep_reb_trades),
        ("V2_6_combo_rs_plus_deep_reb", "V2-6. 雙引擎組合（多頭 RS突破 + 空頭 深度超跌反彈）", rs_strict_trades + deep_reb_trades),
        ("V2_7_combo_pb4_plus_deep_reb", "V2-7. 雙引擎組合（多頭 高分回檔 + 空頭 深度超跌反彈）", pb_strict_score4_trades + deep_reb_trades),
    ]

    output = []
    for key, label, trades in groups:
        full_sum = exp1.summarize_trades(trades, label, window_start=None)
        h2_sum = exp1.summarize_trades(trades, label, window_start=exp1.FORWARD_WINDOW_START)
        output.append({"key": key, "label": label, "full_2026": full_sum, "h2_2026": h2_sum})
        print(
            f"[{key}]\n"
            f"  ALL(2026): n={full_sum['closed']}(+{full_sum['open']}open) win={full_sum['win_rate_net_pct']}% avg={full_sum['avg_net_ret_pct']}% pf={full_sum['profit_factor']} net={full_sum['net_total_pnl_twd']:+,} dd={full_sum['max_drawdown_twd']:,}\n"
            f"  H2(>=0629): n={h2_sum['closed']}(+{h2_sum['open']}open) win={h2_sum['win_rate_net_pct']}% avg={h2_sum['avg_net_ret_pct']}% pf={h2_sum['profit_factor']} net={h2_sum['net_total_pnl_twd']:+,} dd={h2_sum['max_drawdown_twd']:,}",
            flush=True,
        )

    OUT_JSON.write_text(json.dumps({"results": output}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Done in {time.time() - t0:.1f}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    run_v2()
