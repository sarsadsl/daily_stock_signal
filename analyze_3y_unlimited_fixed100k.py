#!/usr/bin/env python3
"""3-Year Unlimited-Capital Fixed-100k-Per-Trade Backtest (Max 50 Concurrent Positions, NO Compounding!).
Eliminates compounding amplification and small-slot luck bias so every signal's true expectancy
(win rate, avg net return, median return, profit factor, peak concurrent capital ROI, yearly breakdown)
is exposed honestly across 2024-04 ~ 2026-12 (1,994 stocks, after 0.585% round-trip cost, incl. unrealized).
"""

from __future__ import annotations

import json
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import analyze_3y_pure_tech_pro as pro
import analyze_3y_pure_tech_pro_v2 as pro2
import analyze_3y_regime_and_engines as b3y
import analyze_3y_rs90_leaders as rs90
import analyze_3y_true_ignition as ig
import analyze_mwp_c_bear_regime_experiment as exp1
import analyze_mwp_c_bear_regime_experiment_v2 as exp2
import analyze_pullback_pb_v23_independent_lifecycle as pbv23
from run_market_backtest import Row, moving_average, prepare, read_rows

OUT_JSON = Path("reports/mwp_c_3y_unlimited_fixed100k.json")
FIXED_UNIT_TWD = 100_000.0
ROUND_TRIP_COST_RATE = 0.00585
BUY_COST_RATE = 0.001425
SELL_COST_RATE = ROUND_TRIP_COST_RATE - BUY_COST_RATE


@dataclass
class UnitTrade:
    strategy: str
    market: str
    stock_no: str
    stock_name: str
    signal_date: str
    entry_date: str
    entry_price: float
    exit_date: str
    exit_price: float
    exit_reason: str
    unresolved: bool
    holding_days: int
    rank_score: float


def simulate_fixed_unit(
    label: str,
    candidates: list[UnitTrade],
    all_dates: list[str],
    gate_by_date: dict[str, bool] | None,
    close_lookup: dict[tuple[str, str], dict[str, float]],
    *,
    max_concurrent: int = 50,
    fixed_unit_twd: float = FIXED_UNIT_TWD,
) -> dict[str, Any]:
    """Fixed 100k per trade, unlimited capital, up to max_concurrent=50 open positions, daily MTM."""
    by_entry: dict[str, list[UnitTrade]] = defaultdict(list)
    for c in candidates:
        if gate_by_date is not None and not gate_by_date.get(c.signal_date, False):
            continue
        by_entry[c.entry_date].append(c)
    for d in by_entry:
        by_entry[d].sort(key=lambda x: x.rank_score, reverse=True)

    open_positions: list[dict[str, Any]] = []
    closed_trades: list[dict[str, Any]] = []
    last_buy: dict[tuple[str, str], int] = {}

    cum_realized_pnl = 0.0
    peak_concurrent = 0
    peak_pnl_curve = 0.0
    max_dd_twd = 0.0
    daily_pnl_curve: list[tuple[str, float, int]] = []

    for d_idx, d in enumerate(all_dates):
        # 1. Close exiting trades
        still_open = []
        for pos in open_positions:
            t: UnitTrade = pos["trade"]
            if not t.unresolved and t.exit_date <= d:
                proceeds = pos["shares"] * t.exit_price * (1.0 - SELL_COST_RATE)
                pnl = proceeds - pos["cost_basis"]
                ret_net = (proceeds / pos["cost_basis"] - 1.0) * 100.0
                cum_realized_pnl += pnl
                closed_trades.append({
                    "stock_no": t.stock_no,
                    "strategy": t.strategy,
                    "signal_date": t.signal_date,
                    "entry_date": t.entry_date,
                    "exit_date": t.exit_date,
                    "year": t.entry_date[:4],
                    "pnl": round(pnl),
                    "ret_net_pct": round(ret_net, 2),
                    "holding_days": t.holding_days,
                    "exit_reason": t.exit_reason,
                })
            else:
                still_open.append(pos)
        open_positions = still_open

        # 2. Open new positions (fixed 100k each, up to max_concurrent=50, no same-stock overlap or 10d cooldown)
        held_keys = {(p["trade"].market, p["trade"].stock_no) for p in open_positions}
        for cand in by_entry.get(d, []):
            if len(open_positions) >= max_concurrent:
                break
            sk = (cand.market, cand.stock_no)
            if sk in held_keys or d_idx - last_buy.get(sk, -999) <= 10:
                continue
            shares = (fixed_unit_twd / (1.0 + BUY_COST_RATE)) / cand.entry_price
            cost_basis = shares * cand.entry_price * (1.0 + BUY_COST_RATE)
            open_positions.append({"trade": cand, "shares": shares, "cost_basis": cost_basis, "last_px": cand.entry_price})
            held_keys.add(sk)
            last_buy[sk] = d_idx

        # 3. Daily MTM cumulative PnL (realized + unrealized, forward-fill last known close on missing/halted days)
        unrl_today = 0.0
        for pos in open_positions:
            t = pos["trade"]
            day_px = close_lookup.get((t.market, t.stock_no), {}).get(d)
            if day_px is not None and day_px > 0:
                pos["last_px"] = day_px
            px = pos["last_px"]
            unrl_today += pos["shares"] * px - pos["cost_basis"]

        total_pnl_today = cum_realized_pnl + unrl_today
        peak_concurrent = max(peak_concurrent, len(open_positions))
        peak_pnl_curve = max(peak_pnl_curve, total_pnl_today)
        dd_twd = total_pnl_today - peak_pnl_curve
        if dd_twd < max_dd_twd:
            max_dd_twd = dd_twd
        daily_pnl_curve.append((d, total_pnl_today, len(open_positions)))

    end_date = all_dates[-1]
    end_unrl_list = []
    for pos in open_positions:
        t = pos["trade"]
        day_px = close_lookup.get((t.market, t.stock_no), {}).get(end_date)
        px = day_px if (day_px is not None and day_px > 0) else pos["last_px"]
        unrl = pos["shares"] * px - pos["cost_basis"]
        end_unrl_list.append({
            "year": t.entry_date[:4],
            "pnl": round(unrl),
            "ret_pct": round((unrl / pos["cost_basis"]) * 100.0, 2),
        })

    realized_total = round(sum(t["pnl"] for t in closed_trades))
    unrealized_total = round(sum(x["pnl"] for x in end_unrl_list))
    combined_total = realized_total + unrealized_total

    net_rets = [t["ret_net_pct"] for t in closed_trades]
    wins = [r for r in net_rets if r > 0]
    losses = [r for r in net_rets if r <= 0]
    gp = sum(t["pnl"] for t in closed_trades if t["pnl"] > 0)
    gl = abs(sum(t["pnl"] for t in closed_trades if t["pnl"] <= 0))
    pf = round(gp / gl, 2) if gl > 0 else (99.9 if gp > 0 else 0.0)
    peak_capital = max(1, peak_concurrent) * fixed_unit_twd
    roi_on_peak_cap = round(combined_total / peak_capital * 100.0, 2)
    dd_pct_of_peak_cap = round(max_dd_twd / peak_capital * 100.0, 2)

    # Yearly breakdown (by entry year, incl. unrealized at end)
    by_year = {}
    for yr in ("2024", "2025", "2026"):
        yc = [t for t in closed_trades if t["year"] == yr]
        yu = [x for x in end_unrl_list if x["year"] == yr]
        y_rets = [t["ret_net_pct"] for t in yc]
        y_wins = [r for r in y_rets if r > 0]
        y_gp = sum(t["pnl"] for t in yc if t["pnl"] > 0)
        y_gl = abs(sum(t["pnl"] for t in yc if t["pnl"] <= 0))
        y_pf = round(y_gp / y_gl, 2) if y_gl > 0 else (99.9 if y_gp > 0 else 0.0)
        y_pnl = sum(t["pnl"] for t in yc) + sum(x["pnl"] for x in yu)
        by_year[yr] = {
            "closed": len(yc),
            "open": len(yu),
            "win_rate_pct": round(len(y_wins) / len(yc) * 100.0, 2) if yc else 0.0,
            "avg_net_ret_pct": round(statistics.mean(y_rets), 2) if y_rets else 0.0,
            "pf": y_pf,
            "total_pnl": round(y_pnl),
        }

    return {
        "label": label,
        "closed": len(closed_trades),
        "open": len(open_positions),
        "peak_concurrent": peak_concurrent,
        "peak_capital_twd": round(peak_capital),
        "win_rate_net_pct": round(len(wins) / len(closed_trades) * 100.0, 2) if closed_trades else 0.0,
        "avg_net_ret_pct": round(statistics.mean(net_rets), 2) if net_rets else 0.0,
        "median_net_ret_pct": round(statistics.median(net_rets), 2) if net_rets else 0.0,
        "avg_win_pct": round(statistics.mean(wins), 2) if wins else 0.0,
        "avg_loss_pct": round(statistics.mean(losses), 2) if losses else 0.0,
        "profit_factor": pf,
        "realized_pnl_twd": realized_total,
        "unrealized_pnl_twd": unrealized_total,
        "combined_pnl_twd": combined_total,
        "roi_on_peak_capital_pct": roi_on_peak_cap,
        "max_dd_twd": round(max_dd_twd),
        "max_dd_pct_of_peak_cap": dd_pct_of_peak_cap,
        "by_year": by_year,
    }


def main() -> None:
    t0 = time.time()
    bench_rows, bench_dates = b3y.load_adjusted_benchmark()
    regimes = exp2.build_strict_regime_map(bench_rows)
    all_dates = [r.date for r in bench_rows if "2024-01-02" <= r.date <= "2026-12-29"]
    gate_macro = {d: bool(regimes[d]["ma20"] and regimes[d]["ma60"] and regimes[d]["close"] > regimes[d]["ma60"] and regimes[d]["ma20"] > regimes[d]["ma60"]) for d in all_dates if d in regimes}
    gate_strict = {d: (regimes[d]["state"] == "STRICT_BULL") for d in all_dates if d in regimes}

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
            if d < "2024-01-02" or any(j in jumps for j in range(max(1, i - 60), i + 1)):
                continue
            c0, c20, c60 = rows[i].close, rows[i - 20].close, rows[i - 60].close
            if c20 > 0 and c60 > 0:
                rs_by_date[d].append((0.5 * (c0 / c20 - 1.0) + 0.5 * (c0 / c60 - 1.0), key))

    rs_rank_pct: dict[str, dict[tuple[str, str], float]] = {}
    for d, items in rs_by_date.items():
        items.sort(key=lambda x: x[0])
        n = len(items)
        rs_rank_pct[d] = {k: (idx / n * 100.0) for idx, (_, k) in enumerate(items)}

    print(f"Prepared {len(loaded)} stocks + RS ranks in {time.time() - t0:.1f}s", flush=True)

    pools: dict[str, list[UnitTrade]] = defaultdict(list)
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
            if bar.date < "2024-01-02" or any(j in jumps for j in range(max(1, i - 120), min(len(rows), i + 2))):
                continue
            reg = regimes.get(bar.date)
            if not reg:
                continue
            entry_idx = i + 1
            entry_bar = rows[entry_idx]
            rs_pct = rs_rank_pct.get(bar.date, {}).get(key, 0.0)

            if rs_pct < 82.0:
                continue

            # B. Stage-2 120d Major Breakout (PRO1 / V1)
            ok_s2, tm, sc = pro.detect_stage2_120_breakout(rows, ind, ma120, i, rs_pct)
            if ok_s2 and (bar.close * 0.985 <= entry_bar.open <= bar.close * 1.04):
                ex_p1 = safe_clip(entry_bar, entry_idx, pro.exit_atr_chandelier(entry_bar, rows, ind, atr14, entry_idx, init_atr_mult=2.4, max_init_stop=0.09, trail_atr_mult=3.2, dead_money_days=12))
                ex_v1 = safe_clip(entry_bar, entry_idx, pro2.exit_atr_with_regime_defense(entry_bar, rows, ind, atr14, entry_idx, regimes, bear_defense_mode="tight_ma10"))
                pools["pro1_s2"].append(UnitTrade("stage2_120", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex_p1["exit_date"]), float(ex_p1["exit_price"]), str(ex_p1["exit_reason"]), bool(ex_p1["unresolved"]), int(ex_p1["holding_days"]), sc))
                pools["v1_s2_tight"].append(UnitTrade("stage2_120", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex_v1["exit_date"]), float(ex_v1["exit_price"]), str(ex_v1["exit_reason"]), bool(ex_v1["unresolved"]), int(ex_v1["holding_days"]), sc))
                has_ev = True

            # C. High-Tight-Flag Pullback Resume (V3 / V4 / PRO3)
            ok_fl, tm2, sc2 = pro.detect_high_tight_flag(rows, ind, i, rs_pct)
            if ok_fl and (bar.close * 0.985 <= entry_bar.open <= bar.close * 1.035) and entry_bar.open >= bar.low:
                ex_v3 = safe_clip(entry_bar, entry_idx, pro2.exit_atr_with_regime_defense(entry_bar, rows, ind, atr14, entry_idx, regimes, bear_defense_mode="tight_ma10"))
                ex_v4 = safe_clip(entry_bar, entry_idx, pro2.exit_atr_with_regime_defense(entry_bar, rows, ind, atr14, entry_idx, regimes, bear_defense_mode="exit_on_bear"))
                ex_p3 = safe_clip(entry_bar, entry_idx, pro.exit_atr_chandelier(entry_bar, rows, ind, atr14, entry_idx, init_atr_mult=2.4, max_init_stop=0.09, trail_atr_mult=3.2, dead_money_days=12))
                pools["v3_flag_tight"].append(UnitTrade("high_tight_flag", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex_v3["exit_date"]), float(ex_v3["exit_price"]), str(ex_v3["exit_reason"]), bool(ex_v3["unresolved"]), int(ex_v3["holding_days"]), sc2))
                pools["v4_flag_evac"].append(UnitTrade("high_tight_flag", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex_v4["exit_date"]), float(ex_v4["exit_price"]), str(ex_v4["exit_reason"]), bool(ex_v4["unresolved"]), int(ex_v4["holding_days"]), sc2))
                pools["pro3_flag"].append(UnitTrade("high_tight_flag", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex_p3["exit_date"]), float(ex_p3["exit_price"]), str(ex_p3["exit_reason"]), bool(ex_p3["unresolved"]), int(ex_p3["holding_days"]), sc2))
                has_ev = True

            # D. S6 RS90+ Institutional Ignition Breakout (Wide Structure Exit)
            if rs_pct >= 90.0:
                ok_ig, tm3, rsd3, _ = ig.detect_ignition_breakout(rows, ind, i, reg["ret_20d"])
                if ok_ig and (bar.close * 0.99 <= entry_bar.open <= bar.close * 1.035):
                    ex_s6 = safe_clip(entry_bar, entry_idx, rs90.exit_structure_wide(entry_bar, rows, ind, entry_idx, 0.08, 0.15))
                    pools["s6_ig"].append(UnitTrade("s6_ignition", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex_s6["exit_date"]), float(ex_s6["exit_price"]), str(ex_s6["exit_reason"]), bool(ex_s6["unresolved"]), int(ex_s6["holding_days"]), rs_pct))
                    has_ev = True

        if has_ev:
            close_lookup[key] = {r.date: r.close for r in rows}

    configs = [
        ("U3_V3_flag_bearTight", "U3. V3 高檔量縮旗型續攻（空頭收緊MA10＋12日汰弱，每檔10萬/最多50檔）", pools["v3_flag_tight"], gate_macro),
        ("U4_V4_flag_bearEvac", "U4. V4 高檔量縮旗型續攻（空頭全撤離＋12日汰弱，每檔10萬/最多50檔）", pools["v4_flag_evac"], gate_macro),
        ("U5_PRO3_flag_noBearExit", "U5. PRO3 高檔量縮旗型續攻（僅ATR吊燈＋12日汰弱，無空頭撤離）", pools["pro3_flag"], gate_macro),
        ("U6_PRO1_stage2_120", "U6. PRO1 Stage-2 120日大起漲（ATR吊燈＋12日汰弱，每檔10萬/最多50檔）", pools["pro1_s2"], gate_macro),
        ("U7_V1_stage2_bearTight", "U7. V1 Stage-2 120日大起漲（空頭收緊MA10＋12日汰弱，每檔10萬/最多50檔）", pools["v1_s2_tight"], gate_macro),
        ("U9_dual_V3_plus_PRO1", "U9. 雙刀合體（V3 高檔量縮旗型 ＋ PRO1 120日大起漲，最多50檔）", pools["v3_flag_tight"] + pools["pro1_s2"], gate_macro),
        ("U9b_dual_V3_plus_V1", "U9b. 雙刀合體（V3 高檔量縮旗型 ＋ V1 120日大起漲雙空頭保護，最多50檔）", pools["v3_flag_tight"] + pools["v1_s2_tight"], gate_macro),
    ]

    results = []
    for key, label, pool, gate in configs:
        res = simulate_fixed_unit(label, pool, all_dates, gate, close_lookup, max_concurrent=50, fixed_unit_twd=FIXED_UNIT_TWD)
        results.append({"key": key, **res})
        y_str = " | ".join(
            f"{yr}:{res['by_year'][yr]['total_pnl']:+,}(n={res['by_year'][yr]['closed']}+{res['by_year'][yr]['open']}, win={res['by_year'][yr]['win_rate_pct']}%, pf={res['by_year'][yr]['pf']})"
            for yr in ("2024", "2025", "2026")
        )
        print(
            f"[{key}]\n"
            f"  n={res['closed']}(+{res['open']}open) peakHold={res['peak_concurrent']}檔(峰值資金{res['peak_capital_twd']/10000:.0f}萬) "
            f"| win={res['win_rate_net_pct']}% avg={res['avg_net_ret_pct']:+.2f}% med={res['median_net_ret_pct']:+.2f}% (W {res['avg_win_pct']:+.1f}% / L {res['avg_loss_pct']:+.1f}%) pf={res['profit_factor']}\n"
            f"  PnL: real={res['realized_pnl_twd']:+,} + unrl={res['unrealized_pnl_twd']:+,} = TOTAL {res['combined_pnl_twd']:+,} (ROI on PeakCap {res['roi_on_peak_capital_pct']:+.1f}%, MDD {res['max_dd_twd']:,} / {res['max_dd_pct_of_peak_cap']:.1f}%)\n"
            f"  YEARS: {y_str}",
            flush=True,
        )

    OUT_JSON.write_text(json.dumps({"fixed_unit_twd": FIXED_UNIT_TWD, "max_concurrent": 50, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Done in {time.time() - t0:.1f}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
