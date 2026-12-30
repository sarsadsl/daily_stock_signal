#!/usr/bin/env python3
"""3-Year Full-Market Backtest (2024-01 ~ 2026-12, ~1,994 stocks) across all bull/chop/bear cycles.
Includes:
- Split-adjusted continuous 0050 benchmark (handling June 2025 1:4 split cleanly)
- Corporate-action / split / capital-reduction anomaly guards per stock
- Year-by-year breakdown (2024, 2025, 2026) + realized & unrealized PnL after 0.585% cost
"""

from __future__ import annotations

import json
import statistics
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import analyze_mwp_c_bear_regime_experiment as exp1
import analyze_mwp_c_bear_regime_experiment_v2 as exp2
import analyze_pullback_pb_v23_independent_lifecycle as pbv23
from analyze_mwp_c_consolidation_parameter_sweep import make_base_exit
from benchmark_data import continuous_benchmark_closes
from run_market_backtest import Row, prepare, read_rows
from signal_scoring import signal_score

RESEARCH_TWSE = Path("data/research_3y_twse")
RESEARCH_TPEX = Path("data/research_3y_tpex")
BENCHMARK_4Y = Path("data/research_benchmark_0050_2023_2026.csv")
OUT_JSON = Path("reports/mwp_c_3y_regime_backtest.json")

ROUND_TRIP_COST_PCT = 0.585
BASE_EXIT_POLICY = make_base_exit(30, "high")


def load_adjusted_benchmark() -> tuple[list[Row], dict[str, int]]:
    raw = read_rows(BENCHMARK_4Y)
    adj_closes = continuous_benchmark_closes(raw)
    adjusted_rows: list[Row] = []
    for r, adj_c in zip(raw, adj_closes):
        factor = r.close / adj_c if adj_c > 0 else 1.0
        adjusted_rows.append(
            Row(
                market=r.market,
                stock_no=r.stock_no,
                stock_name=r.stock_name,
                date=r.date,
                open=round(r.open / factor, 4),
                high=round(r.high / factor, 4),
                low=round(r.low / factor, 4),
                close=round(adj_c, 4),
                volume=r.volume,
            )
        )
    return adjusted_rows, {r.date: i for i, r in enumerate(adjusted_rows)}


def split_jump_indices(rows: list[Row]) -> set[int]:
    """Detect non-limit corporate action jumps (e.g. capital reduction / stock split >35% overnight)."""
    bad: set[int] = set()
    for i in range(1, len(rows)):
        prev_c = rows[i - 1].close
        if prev_c <= 0:
            continue
        ratio = rows[i].close / prev_c
        if ratio < 0.62 or ratio > 1.45:
            bad.add(i)
    return bad


def exit_mwpc_with_breakeven(
    entry: Row,
    rows: list[Row],
    indicators: dict[str, list[float | None]],
    signal_index: int,
    entry_index: int,
    confirm_index: int | None,
    lock_trigger_pct: float = 0.15,
) -> dict[str, Any]:
    """MWP-C 30d structure let-fly exit, PLUS breakeven lock (+0.8%) once confirmed and >= +15%."""
    base_res = BASE_EXIT_POLICY(entry, rows, indicators, signal_index, entry_index, confirm_index)
    if confirm_index is None:
        return base_res

    base_exit_date = str(base_res.get("exit_date") or rows[-1].date)
    breakeven_floor = entry.open * 1.008
    armed = False

    for i in range(entry_index, len(rows)):
        bar = rows[i]
        if bar.date > base_exit_date and not base_res.get("unresolved"):
            break
        days = i - entry_index + 1
        if armed:
            if bar.open <= breakeven_floor:
                ret = round((bar.open / entry.open - 1.0) * 100.0, 2)
                return {
                    "exit_date": bar.date,
                    "exit_price": bar.open,
                    "holding_days": days,
                    "return_pct": ret,
                    "exit_reason": "mwpc_breakeven_gap",
                    "unresolved": False,
                }
            if bar.low <= breakeven_floor:
                return {
                    "exit_date": bar.date,
                    "exit_price": round(breakeven_floor, 4),
                    "holding_days": days,
                    "return_pct": 0.8,
                    "exit_reason": "mwpc_breakeven_lock",
                    "unresolved": False,
                }
        if i >= confirm_index and (bar.high / entry.open - 1.0) >= lock_trigger_pct:
            armed = True
    return base_res


def exit_fixed_tp(entry: Row, rows: list[Row], entry_idx: int, hard_stop: float = 0.07, tp_pct: float = 0.20) -> dict[str, Any]:
    stop_p = entry.open * (1.0 - hard_stop)
    tp_p = entry.open * (1.0 + tp_pct)
    for i in range(entry_idx, len(rows)):
        bar = rows[i]
        days = i - entry_idx + 1
        if bar.open <= stop_p:
            ret = round((bar.open / entry.open - 1.0) * 100.0, 2)
            return {"exit_date": bar.date, "exit_price": bar.open, "holding_days": days, "return_pct": ret, "exit_reason": "gap_stop", "unresolved": False}
        if bar.low <= stop_p:
            return {"exit_date": bar.date, "exit_price": round(stop_p, 4), "holding_days": days, "return_pct": round(-hard_stop * 100, 2), "exit_reason": "hard_stop", "unresolved": False}
        if bar.open >= tp_p:
            ret = round((bar.open / entry.open - 1.0) * 100.0, 2)
            return {"exit_date": bar.date, "exit_price": bar.open, "holding_days": days, "return_pct": ret, "exit_reason": f"fixed_tp_{int(tp_pct*100)}", "unresolved": False}
        if bar.high >= tp_p:
            return {"exit_date": bar.date, "exit_price": round(tp_p, 4), "holding_days": days, "return_pct": round(tp_pct * 100, 2), "exit_reason": f"fixed_tp_{int(tp_pct*100)}", "unresolved": False}
    last = rows[-1]
    return {"exit_date": last.date, "exit_price": last.close, "holding_days": len(rows) - entry_idx, "return_pct": round((last.close / entry.open - 1.0) * 100.0, 2), "exit_reason": "latest_close", "unresolved": True}


def exit_ratchet_let_fly(entry: Row, rows: list[Row], indicators: dict[str, list[float | None]], entry_idx: int, hard_stop: float = 0.06) -> dict[str, Any]:
    stop_floor = entry.open * (1.0 - hard_stop)
    peak_close = entry.open
    stage = 0
    ma10_list = indicators["ma10"]
    ma20_list = indicators["ma20"]

    for i in range(entry_idx, len(rows)):
        bar = rows[i]
        days = i - entry_idx + 1
        if bar.open <= stop_floor:
            ret = round((bar.open / entry.open - 1.0) * 100.0, 2)
            return {"exit_date": bar.date, "exit_price": bar.open, "holding_days": days, "return_pct": ret, "exit_reason": f"gap_floor_s{stage}", "unresolved": False}
        if bar.low <= stop_floor:
            ret = round((stop_floor / entry.open - 1.0) * 100.0, 2)
            return {"exit_date": bar.date, "exit_price": round(stop_floor, 4), "holding_days": days, "return_pct": ret, "exit_reason": f"hit_floor_s{stage}", "unresolved": False}

        if bar.close > peak_close:
            peak_close = bar.close
        if (bar.high / entry.open - 1.0) >= 0.08 or (peak_close / entry.open - 1.0) >= 0.08:
            if stage < 1:
                stage = 1
                stop_floor = max(stop_floor, entry.open * 1.008)
        if (peak_close / entry.open - 1.0) >= 0.18:
            stage = 2

        if i + 1 < len(rows):
            ma10 = ma10_list[i]
            ma20 = ma20_list[i]
            if stage == 1 and ma20 is not None and bar.close < float(ma20):
                nxt = rows[i + 1]
                ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": "trail_s1_ma20", "unresolved": False}
            if stage == 2 and ma10 is not None and bar.close < float(ma10):
                nxt = rows[i + 1]
                ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": "trail_s2_ma10", "unresolved": False}

    last = rows[-1]
    return {"exit_date": last.date, "exit_price": last.close, "holding_days": len(rows) - entry_idx, "return_pct": round((last.close / entry.open - 1.0) * 100.0, 2), "exit_reason": "latest_close", "unresolved": True}


def summarize_trades(trades: list[dict[str, Any]], label: str) -> dict[str, Any]:
    def _calc(subset: list[dict[str, Any]]) -> dict[str, Any]:
        closed = sorted([t for t in subset if not t["unresolved"]], key=lambda t: (t["exit_date"], t["entry_date"], t["stock_no"]))
        open_it = [t for t in subset if t["unresolved"]]
        net_rets = [t["return_pct"] - ROUND_TRIP_COST_PCT for t in closed]
        net_pnls = [round(t["position_twd"] * (t["return_pct"] - ROUND_TRIP_COST_PCT) / 100.0) for t in closed]
        unrl_pnl = sum(round(t["position_twd"] * t["return_pct"] / 100.0) for t in open_it)
        wins = [r for r in net_rets if r > 0]
        gp = sum(p for p in net_pnls if p > 0)
        gl = abs(sum(p for p in net_pnls if p <= 0))
        pf = round(gp / gl, 2) if gl > 0 else (99.9 if gp > 0 else 0.0)
        max_consec = 0
        cur = 0
        eq = 0
        pk = 0
        mdd = 0
        for r, p in zip(net_rets, net_pnls):
            cur = cur + 1 if r <= 0 else 0
            max_consec = max(max_consec, cur)
            eq += p
            pk = max(pk, eq)
            mdd = min(mdd, eq - pk)
        return {
            "closed": len(closed),
            "open": len(open_it),
            "win_rate_net_pct": round(len(wins) / len(closed) * 100.0, 2) if closed else 0.0,
            "avg_net_ret_pct": round(statistics.mean(net_rets), 2) if net_rets else 0.0,
            "pf": pf,
            "realized_net_pnl": sum(net_pnls),
            "unrealized_pnl": unrl_pnl,
            "total_pnl": sum(net_pnls) + unrl_pnl,
            "max_drawdown": mdd,
            "max_consec_loss": max_consec,
            "max_single_ret_pct": round(max(t["return_pct"] for t in subset), 2) if subset else 0.0,
        }

    by_year = {}
    for y in ("2024", "2025", "2026"):
        sub = [t for t in trades if t["signal_date"].startswith(y)]
        by_year[y] = _calc(sub)
    return {"label": label, "all_3y": _calc(trades), "by_year": by_year}


def main() -> None:
    t0 = time.time()
    bench_rows, bench_dates = load_adjusted_benchmark()
    regimes = exp2.build_strict_regime_map(bench_rows)

    csv_list = sorted(RESEARCH_TWSE.glob("*_3y.csv")) + sorted(RESEARCH_TPEX.glob("*_3y.csv"))
    print(f"Scanning {len(csv_list)} 3-year stock CSVs...", flush=True)

    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for idx_file, path in enumerate(csv_list, 1):
        rows = read_rows(path)
        if len(rows) < 120:
            continue
        jumps = split_jump_indices(rows)
        indicators = prepare(rows)
        dates = {r.date: i for i, r in enumerate(rows)}
        market = rows[-1].market.upper()
        stock_no = rows[-1].stock_no
        name = rows[-1].stock_name

        # Track independent cooldowns per strategy track
        last_r1 = -999
        last_r2 = -999
        last_pb4 = -999
        last_rs = -999
        last_reb = -999

        for i in range(60, len(rows) - 1):
            # Guard against corporate split/reduction jumps near signal or entry
            if any(j in jumps for j in range(max(1, i - 60), min(len(rows), i + 2))):
                continue
            bar = rows[i]
            reg = regimes.get(bar.date)
            if not reg:
                continue
            state = reg["state"]
            entry_idx = i + 1
            entry_bar = rows[entry_idx]

            def safe_clip_exit(ex: dict[str, Any]) -> dict[str, Any]:
                # If a stock splits/reduces capital while holding, stop valuation before jump
                ed = str(ex.get("exit_date") or "")
                ed_idx = dates.get(ed, len(rows) - 1)
                for k in range(entry_idx + 1, ed_idx + 1):
                    if k in jumps and k - 1 >= entry_idx:
                        pre = rows[k - 1]
                        ret = round((pre.close / entry_bar.open - 1.0) * 100.0, 2)
                        return {
                            "exit_date": pre.date,
                            "exit_price": pre.close,
                            "holding_days": k - entry_idx,
                            "return_pct": ret,
                            "exit_reason": "corp_action_guard",
                            "unresolved": False,
                        }
                return ex

            # Pullback checks
            pb_reason = exp1.strategy_signal_for_category(rows, indicators, i, "pullback", True)
            if pb_reason:
                if exp1.entry_filter_discount2(bar.close, entry_bar.open):
                    if i - last_r1 > 10:
                        last_r1 = entry_idx
                        conf_idx, _ = pbv23.first_confirmation_index(rows, indicators, i, entry_idx, bench_rows, bench_dates)
                        ex = safe_clip_exit(BASE_EXIT_POLICY(entry_bar, rows, indicators, i, entry_idx, conf_idx))
                        buckets["R1_orig_mwpc_3y"].append({
                            "market": market, "stock_no": stock_no, "stock_name": name,
                            "signal_date": bar.date, "entry_date": entry_bar.date, "position_twd": 100_000, **ex,
                        })
                    if state == "STRICT_BULL" and i - last_r2 > 10:
                        last_r2 = entry_idx
                        conf_idx, _ = pbv23.first_confirmation_index(rows, indicators, i, entry_idx, bench_rows, bench_dates)
                        ex = safe_clip_exit(BASE_EXIT_POLICY(entry_bar, rows, indicators, i, entry_idx, conf_idx))
                        buckets["R2_strict_bull_mwpc_3y"].append({
                            "market": market, "stock_no": stock_no, "stock_name": name,
                            "signal_date": bar.date, "entry_date": entry_bar.date, "position_twd": 100_000, **ex,
                        })

                if state == "STRICT_BULL" and i - last_pb4 > 10 and exp1.entry_filter_normal(bar.close, entry_bar.open):
                    sc = signal_score(rows, indicators, i, pb_reason)
                    if (sc.get("score") or 0) >= 4:
                        last_pb4 = entry_idx
                        conf_idx, _ = pbv23.first_confirmation_index(rows, indicators, i, entry_idx, bench_rows, bench_dates)
                        ex_be = safe_clip_exit(exit_mwpc_with_breakeven(entry_bar, rows, indicators, i, entry_idx, conf_idx, 0.15))
                        ex_tp = safe_clip_exit(exit_fixed_tp(entry_bar, rows, entry_idx, 0.07, 0.20))
                        base_meta = {
                            "market": market, "stock_no": stock_no, "stock_name": name,
                            "signal_date": bar.date, "entry_date": entry_bar.date, "position_twd": 100_000,
                        }
                        buckets["R3_pb4_breakeven_fly_3y"].append({**base_meta, **ex_be})
                        buckets["R4_pb4_fixed_tp20_3y"].append({**base_meta, **ex_tp})

            # Strict Bull RS Leader Breakout
            if state == "STRICT_BULL" and i - last_rs > 10:
                rs_reason = exp1.rs_leader_breakout_signal(rows, indicators, i, reg["ret_20d"])
                if rs_reason and exp1.entry_filter_flat_to_up(bar.close, entry_bar.open):
                    last_rs = entry_idx
                    ex = safe_clip_exit(exit_ratchet_let_fly(entry_bar, rows, indicators, entry_idx, 0.06))
                    buckets["R5_rs_leader_ratchet_3y"].append({
                        "market": market, "stock_no": stock_no, "stock_name": name,
                        "signal_date": bar.date, "entry_date": entry_bar.date, "position_twd": 100_000, **ex,
                    })

            # Defensive/Bear Deep Oversold Rebound (50k half unit)
            if state in {"DEFENSIVE", "STRICT_BEAR"} and i - last_reb > 10:
                reb_reason = exp2.deep_rebound_signal(rows, indicators, i)
                if reb_reason and (bar.close * 0.97 <= entry_bar.open <= bar.close * 1.02):
                    last_reb = entry_idx
                    ex = safe_clip_exit(exp1.exit_bear_rebound(entry_bar, rows, entry_idx))
                    buckets["R6_bear_rebound_3y"].append({
                        "market": market, "stock_no": stock_no, "stock_name": name,
                        "signal_date": bar.date, "entry_date": entry_bar.date, "position_twd": 50_000, **ex,
                    })

        if idx_file % 400 == 0:
            print(f"Processed {idx_file}/{len(csv_list)} stocks in {time.time() - t0:.1f}s...", flush=True)

    # Combo strategies
    buckets["R7_combo_rs_plus_reb_3y"] = buckets["R5_rs_leader_ratchet_3y"] + buckets["R6_bear_rebound_3y"]
    buckets["R8_combo_all3_tp20_3y"] = buckets["R4_pb4_fixed_tp20_3y"] + buckets["R5_rs_leader_ratchet_3y"] + buckets["R6_bear_rebound_3y"]
    buckets["R9_combo_all3_befly_3y"] = buckets["R3_pb4_breakeven_fly_3y"] + buckets["R5_rs_leader_ratchet_3y"] + buckets["R6_bear_rebound_3y"]

    labels = {
        "R1_orig_mwpc_3y": "R1. 原版 MWP-C（無開關 + -2%接刀 + 修0050）",
        "R2_strict_bull_mwpc_3y": "R2. 原版 MWP-C + 嚴格多頭總開關",
        "R3_pb4_breakeven_fly_3y": "R3. 多頭高分回檔 + +15%保本後讓30日結構飛",
        "R4_pb4_fixed_tp20_3y": "R4. 多頭高分回檔 + 固定停利 +20%",
        "R5_rs_leader_ratchet_3y": "R5. 多頭 RS 領先突破 + 階梯保本均線飛",
        "R6_bear_rebound_3y": "R6. 空頭/防禦 深度超跌反彈短打(5萬半倉)",
        "R7_combo_rs_plus_reb_3y": "R7. 雙引擎（多頭 RS突破 + 空頭 反彈短打）",
        "R8_combo_all3_tp20_3y": "R8. 三引擎（多頭 RS突破 + 回檔+20%停利 + 空頭反彈）",
        "R9_combo_all3_befly_3y": "R9. 三引擎（多頭 RS突破 + 回檔保本飛 + 空頭反彈）",
    }

    report = []
    for key, label in labels.items():
        summary = summarize_trades(buckets[key], label)
        report.append({"key": key, **summary})
        a = summary["all_3y"]
        y_str = " | ".join(f"{yr}:{summary['by_year'][yr]['total_pnl']:+,}(pf={summary['by_year'][yr]['pf']})" for yr in ("2024", "2025", "2026"))
        print(
            f"[{key}]\n"
            f"  3Y ALL: closed={a['closed']}(+{a['open']}open) win={a['win_rate_net_pct']}% avg={a['avg_net_ret_pct']}% pf={a['pf']} "
            f"realized={a['realized_net_pnl']:+,} unrl={a['unrealized_pnl']:+,} TOTAL={a['total_pnl']:+,} dd={a['max_drawdown']:,}\n"
            f"  YEARS : {y_str}",
            flush=True,
        )

    OUT_JSON.write_text(json.dumps({"results": report}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Completed 3Y backtest in {time.time() - t0:.1f}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
