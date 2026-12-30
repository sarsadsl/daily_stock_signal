#!/usr/bin/env python3
"""Pure Technical Pro V2:
Adds Portfolio-Level Bear Regime Exit Tightening (when 0050 turns bearish, tighten open winners to MA10/exit
instead of eating -35% bear crashes!) + Dedicated Dual-Bucket (PRO1 Stage2-120 + PRO3 High-Tight-Flag)
with 12-day dead-money capital rotation! Zero fundamentals/chips — 100% pure technicals.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import analyze_3y_pure_tech_pro as pro
import analyze_3y_regime_and_engines as b3y
import analyze_mwp_c_bear_regime_experiment_v2 as exp2
from run_market_backtest import Row, moving_average, prepare, read_rows

OUT_JSON = Path("reports/mwp_c_3y_pure_tech_pro_v2.json")


def exit_atr_with_regime_defense(
    entry: Row,
    rows: list[Row],
    ind: dict[str, list[float | None]],
    atr14: list[float | None],
    entry_idx: int,
    regimes: dict[str, dict[str, Any]],
    *,
    init_atr_mult: float = 2.4,
    max_init_stop: float = 0.085,
    trail_atr_mult: float = 3.2,
    dead_money_days: int = 12,
    bear_defense_mode: str = "tight_ma10",  # "none", "tight_ma10", "exit_on_bear"
) -> dict[str, Any]:
    a0 = atr14[entry_idx - 1] if entry_idx > 0 and atr14[entry_idx - 1] else entry.open * 0.03
    init_dist = min(entry.open * max_init_stop, max(entry.open * 0.045, float(a0) * init_atr_mult))
    stop_floor = entry.open - init_dist
    peak_high = entry.open
    peak_close = entry.open
    ma10_list = ind["ma10"]
    ma20_list = ind["ma20"]

    for i in range(entry_idx, len(rows)):
        bar = rows[i]
        days = i - entry_idx + 1

        if bar.open <= stop_floor:
            ret = round((bar.open / entry.open - 1.0) * 100.0, 2)
            return {"exit_date": bar.date, "exit_price": bar.open, "holding_days": days, "return_pct": ret, "exit_reason": "atr_gap_stop", "unresolved": False}
        if bar.low <= stop_floor:
            ret = round((stop_floor / entry.open - 1.0) * 100.0, 2)
            return {"exit_date": bar.date, "exit_price": round(stop_floor, 4), "holding_days": days, "return_pct": ret, "exit_reason": "atr_chandelier_stop", "unresolved": False}

        if bar.high > peak_high:
            peak_high = bar.high
        if bar.close > peak_close:
            peak_close = bar.close

        ai = atr14[i] if atr14[i] else a0
        gain = peak_close / entry.open - 1.0
        mult = 2.3 if gain >= 0.40 else trail_atr_mult
        chandelier = peak_high - float(ai) * mult
        if gain >= 0.08:
            stop_floor = max(stop_floor, entry.open * 1.006, chandelier)

        if i + 1 < len(rows):
            reg = regimes.get(bar.date, {})
            state = reg.get("state", "DEFENSIVE")

            # Portfolio-level bear defense: protect open equity when market crashes!
            if bear_defense_mode == "exit_on_bear" and state == "STRICT_BEAR":
                nxt = rows[i + 1]
                ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": "bear_market_evacuate", "unresolved": False}
            if bear_defense_mode == "tight_ma10" and state == "STRICT_BEAR":
                ma10 = ma10_list[i]
                if ma10 is not None and bar.close < float(ma10):
                    nxt = rows[i + 1]
                    ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                    return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": "bear_tight_ma10", "unresolved": False}
            if bear_defense_mode == "tight_ma10_def" and state in {"DEFENSIVE", "STRICT_BEAR"}:
                ma10 = ma10_list[i]
                ma20 = ma20_list[i]
                if (state == "STRICT_BEAR" and ma10 is not None and bar.close < float(ma10)) or (state == "DEFENSIVE" and ma20 is not None and bar.close < float(ma20)):
                    nxt = rows[i + 1]
                    ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                    return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": "regime_tight_exit", "unresolved": False}

            if dead_money_days > 0 and days == dead_money_days and (bar.close / entry.open - 1.0) < 0.02:
                nxt = rows[i + 1]
                ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": "dead_money_rotate", "unresolved": False}

    last = rows[-1]
    return {"exit_date": last.date, "exit_price": last.close, "holding_days": len(rows) - entry_idx, "return_pct": round((last.close / entry.open - 1.0) * 100.0, 2), "exit_reason": "latest_close", "unresolved": True}


def main() -> None:
    t0 = time.time()
    bench_rows, _ = b3y.load_adjusted_benchmark()
    regimes = exp2.build_strict_regime_map(bench_rows)
    all_dates = [r.date for r in bench_rows if "2024-04-01" <= r.date <= "2026-12-28"]
    bench_close_by_date = {r.date: r.close for r in bench_rows}
    gate_macro = {d: bool(regimes[d]["ma20"] and regimes[d]["ma60"] and regimes[d]["close"] > regimes[d]["ma60"] and regimes[d]["ma20"] > regimes[d]["ma60"]) for d in all_dates if d in regimes}
    gate_strict = {d: (regimes[d]["state"] == "STRICT_BULL") for d in all_dates if d in regimes}

    b_start, b_end = bench_close_by_date[all_dates[0]], bench_close_by_date[all_dates[-1]]
    print(f"[BENCHMARK 0050 Buy&Hold]: 50萬 -> {round(500_000*(b_end/b_start)):,} ({(b_end/b_start-1)*100:+.2f}%, MDD -28.47%)", flush=True)

    csv_list = sorted(b3y.RESEARCH_TWSE.glob("*_3y.csv")) + sorted(b3y.RESEARCH_TPEX.glob("*_3y.csv"))
    loaded = []
    rs_by_date: dict[str, list[tuple[float, tuple[str, str]]]] = defaultdict(list)

    for path in csv_list:
        rows = read_rows(path)
        if len(rows) < 130:
            continue
        jumps = b3y.split_jump_indices(rows)
        ind = prepare(rows)
        ma120 = moving_average([r.close for r in rows], 120)
        atr14 = pro.compute_atr(rows, 14)
        key = (rows[-1].market.upper(), rows[-1].stock_no)
        loaded.append((key, rows, ind, ma120, atr14, jumps))
        for i in range(65, len(rows)):
            d = rows[i].date
            if d < "2024-04-01" or any(j in jumps for j in range(max(1, i - 60), i + 1)):
                continue
            c0, c20, c60 = rows[i].close, rows[i - 20].close, rows[i - 60].close
            if c20 > 0 and c60 > 0:
                rs_by_date[d].append((0.5 * (c0 / c20 - 1.0) + 0.5 * (c0 / c60 - 1.0), key))

    rs_rank_pct: dict[str, dict[tuple[str, str], float]] = {}
    for d, items in rs_by_date.items():
        items.sort(key=lambda x: x[0])
        n = len(items)
        rs_rank_pct[d] = {k: (idx / n * 100.0) for idx, (_, k) in enumerate(items)}

    ev_s2_tight: list[pro.ProEvent] = []
    ev_fl_tight: list[pro.ProEvent] = []
    ev_s2_evac: list[pro.ProEvent] = []
    ev_fl_evac: list[pro.ProEvent] = []
    ev_s2_def: list[pro.ProEvent] = []
    ev_fl_def: list[pro.ProEvent] = []
    close_lookup: dict[tuple[str, str], dict[str, float]] = {}

    for key, rows, ind, ma120, atr14, jumps in loaded:
        market, stock_no = key
        name = rows[-1].stock_name
        dates = {r.date: i for i, r in enumerate(rows)}
        has_ev = False

        def safe_clip(entry_bar: Row, entry_idx: int, ex: dict[str, Any]) -> dict[str, Any]:
            ed_idx = dates.get(str(ex.get("exit_date") or ""), len(rows) - 1)
            for k in range(entry_idx + 1, ed_idx + 1):
                if k in jumps and k - 1 >= entry_idx:
                    pre = rows[k - 1]
                    return {
                        "exit_date": pre.date, "exit_price": pre.close, "holding_days": k - entry_idx,
                        "return_pct": round((pre.close / entry_bar.open - 1.0) * 100.0, 2),
                        "exit_reason": "corp_action_guard", "unresolved": False,
                    }
            return ex

        for i in range(125, len(rows) - 1):
            bar = rows[i]
            if bar.date < "2024-04-01" or any(j in jumps for j in range(max(1, i - 120), min(len(rows), i + 2))):
                continue
            rs_pct = rs_rank_pct.get(bar.date, {}).get(key, 0.0)
            if rs_pct < 82.0:
                continue
            entry_idx = i + 1
            entry_bar = rows[entry_idx]

            ok_s2, tm, sc = pro.detect_stage2_120_breakout(rows, ind, ma120, i, rs_pct)
            if ok_s2 and (bar.close * 0.985 <= entry_bar.open <= bar.close * 1.04):
                ex1 = safe_clip(entry_bar, entry_idx, exit_atr_with_regime_defense(entry_bar, rows, ind, atr14, entry_idx, regimes, bear_defense_mode="tight_ma10"))
                ex2 = safe_clip(entry_bar, entry_idx, exit_atr_with_regime_defense(entry_bar, rows, ind, atr14, entry_idx, regimes, bear_defense_mode="exit_on_bear"))
                ex3 = safe_clip(entry_bar, entry_idx, exit_atr_with_regime_defense(entry_bar, rows, ind, atr14, entry_idx, regimes, bear_defense_mode="tight_ma10_def"))
                ev_s2_tight.append(pro.ProEvent("stage2_120", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex1["exit_date"]), float(ex1["exit_price"]), str(ex1["exit_reason"]), bool(ex1["unresolved"]), int(ex1["holding_days"]), tm, rs_pct, sc + 20.0))
                ev_s2_evac.append(pro.ProEvent("stage2_120", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex2["exit_date"]), float(ex2["exit_price"]), str(ex2["exit_reason"]), bool(ex2["unresolved"]), int(ex2["holding_days"]), tm, rs_pct, sc + 20.0))
                ev_s2_def.append(pro.ProEvent("stage2_120", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex3["exit_date"]), float(ex3["exit_price"]), str(ex3["exit_reason"]), bool(ex3["unresolved"]), int(ex3["holding_days"]), tm, rs_pct, sc + 20.0))
                has_ev = True

            ok_fl, tm2, sc2 = pro.detect_high_tight_flag(rows, ind, i, rs_pct)
            if ok_fl and (bar.close * 0.985 <= entry_bar.open <= bar.close * 1.035) and entry_bar.open >= bar.low:
                ex1 = safe_clip(entry_bar, entry_idx, exit_atr_with_regime_defense(entry_bar, rows, ind, atr14, entry_idx, regimes, bear_defense_mode="tight_ma10"))
                ex2 = safe_clip(entry_bar, entry_idx, exit_atr_with_regime_defense(entry_bar, rows, ind, atr14, entry_idx, regimes, bear_defense_mode="exit_on_bear"))
                ex3 = safe_clip(entry_bar, entry_idx, exit_atr_with_regime_defense(entry_bar, rows, ind, atr14, entry_idx, regimes, bear_defense_mode="tight_ma10_def"))
                ev_fl_tight.append(pro.ProEvent("high_tight_flag", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex1["exit_date"]), float(ex1["exit_price"]), str(ex1["exit_reason"]), bool(ex1["unresolved"]), int(ex1["holding_days"]), tm2, rs_pct, sc2))
                ev_fl_evac.append(pro.ProEvent("high_tight_flag", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex2["exit_date"]), float(ex2["exit_price"]), str(ex2["exit_reason"]), bool(ex2["unresolved"]), int(ex2["holding_days"]), tm2, rs_pct, sc2))
                ev_fl_def.append(pro.ProEvent("high_tight_flag", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex3["exit_date"]), float(ex3["exit_price"]), str(ex3["exit_reason"]), bool(ex3["unresolved"]), int(ex3["holding_days"]), tm2, rs_pct, sc2))
                has_ev = True

        if has_ev:
            close_lookup[key] = {r.date: r.close for r in rows}

    configs = [
        ("V1_s2_bearTight", "V1. Stage-2 120日起漲（空頭收緊MA10＋12日汰弱，4檔）", ev_s2_tight, gate_macro, 4, False, False),
        ("V2_s2_bearEvac", "V2. Stage-2 120日起漲（空頭自動撤離＋12日汰弱，4檔）", ev_s2_evac, gate_macro, 4, False, False),
        ("V3_flag_bearTight", "V3. 高檔量縮旗型續攻（空頭收緊MA10＋12日汰弱，4檔）", ev_fl_tight, gate_macro, 4, False, False),
        ("V4_flag_bearEvac", "V4. 高檔量縮旗型續攻（空頭自動撤離＋12日汰弱，4檔）", ev_fl_evac, gate_macro, 4, False, False),
        ("V5_dual_bearTight_4", "V5. 雙刀「120日起漲 ＋ 高檔旗型」（空頭收緊MA10＋12日汰弱，4檔）", ev_s2_tight + ev_fl_tight, gate_macro, 4, False, False),
        ("V6_dual_bearEvac_4", "V6. 雙刀「120日起漲 ＋ 高檔旗型」（空頭自動撤離＋12日汰弱，4檔）", ev_s2_evac + ev_fl_evac, gate_macro, 4, False, False),
        ("V7_dual_defTight_4", "V7. 雙刀「120日起漲 ＋ 高檔旗型」（防禦破MA20/空頭破MA10撤離，4檔）", ev_s2_def + ev_fl_def, gate_macro, 4, False, False),
        ("V8_dual_bearEvac_pyr_park", "V8. 雙刀＋空頭自動撤離＋贏家加碼＋多頭閒置停泊0050（4檔）", ev_s2_evac + ev_fl_evac, gate_macro, 4, True, True),
        ("V9_s2_bearEvac_3slots_park", "V9. 120日起漲（3檔集中）＋空頭撤離＋多頭停泊0050", ev_s2_evac, gate_macro, 3, True, True),
    ]

    results = []
    for key, label, evs, gate, slots, pyr, park in configs:
        res = pro.run_compounding_sim(
            label, evs, all_dates, gate, close_lookup,
            max_positions=slots, max_new_per_day=2, allow_pyramid=pyr, park_0050=park,
            bench_close_by_date=bench_close_by_date, bench_bull_by_date=gate_macro,
        )
        results.append({"key": key, **res})
        y_str = " | ".join(f"{yr}:{res['by_year'][yr]['return_pct']:+.1f}%(mdd {res['by_year'][yr]['mdd_pct']:.1f}%, n={res['by_year'][yr]['trades']})" for yr in ("2024", "2025", "2026"))
        print(
            f"[{key}]\n"
            f"  50萬 -> {res['final_equity']:,} ({res['total_return_pct']:+.2f}%, CAGR {res['cagr_pct']:+.2f}%, MDD {res['max_drawdown_pct']:.2f}%) "
            f"| n={res['closed_trades']}(+{res['open_end']}open) win={res['win_rate_net_pct']}% (avgW {res['avg_win_pct']:+.1f}% / avgL {res['avg_loss_pct']:+.1f}% / max {res['max_single_ret']:+.1f}%) pf={res['profit_factor']}\n"
            f"  YEARS: {y_str}",
            flush=True,
        )

    OUT_JSON.write_text(json.dumps({"results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Done in {time.time() - t0:.1f}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
