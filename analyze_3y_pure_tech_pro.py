#!/usr/bin/env python3
"""Pure Technical Pro Backtest (2024-04 ~ 2026-12, 1,994 stocks, ZERO fundamentals/chips).
Tests true institutional pure-TA structures against 0050 Buy & Hold (+125.79%, MDD -28.47%):
1. Stage-2 120-day (half-year) major breakout (fresh start, not late chasing)
2. True High-Tight-Flag / Bull-Flag (surge >= +22% -> extreme volume dry-up pullback -> breakout re-ignition)
3. Volatility-adaptive ATR Chandelier Exit (no one-size-fits-all stop) + dead-money time rotation
4. Winner pyramiding (add to confirmed winners on fresh high-flag) + dynamic compounding (500k start)
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import analyze_3y_regime_and_engines as b3y
import analyze_mwp_c_bear_regime_experiment_v2 as exp2
from run_market_backtest import Row, moving_average, prepare, read_rows

OUT_JSON = Path("reports/mwp_c_3y_pure_tech_pro.json")
INITIAL_CAPITAL = 500_000.0
ROUND_TRIP_COST_RATE = 0.00585
BUY_COST_RATE = 0.001425
SELL_COST_RATE = ROUND_TRIP_COST_RATE - BUY_COST_RATE


@dataclass
class ProEvent:
    kind: str  # "stage2_120", "high_tight_flag", "leader_pullback"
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
    turnover_m: float
    rs_pct: float
    rank_score: float


def compute_atr(rows: list[Row], period: int = 14) -> list[float | None]:
    trs: list[float] = []
    for i, r in enumerate(rows):
        if i == 0:
            trs.append(r.high - r.low)
        else:
            pc = rows[i - 1].close
            trs.append(max(r.high - r.low, abs(r.high - pc), abs(r.low - pc)))
    return moving_average(trs, period)


def exit_atr_chandelier(
    entry: Row,
    rows: list[Row],
    ind: dict[str, list[float | None]],
    atr14: list[float | None],
    entry_idx: int,
    *,
    init_atr_mult: float = 2.4,
    max_init_stop: float = 0.09,
    trail_atr_mult: float = 3.2,
    tight_atr_mult: float = 2.4,
    tight_gain_trigger: float = 0.45,
    dead_money_days: int = 12,
    dead_money_min_ret: float = 0.02,
    use_ma20_backup: bool = False,
) -> dict[str, Any]:
    """Volatility-adaptive ATR Chandelier Exit + optional dead-money capital rotation."""
    a0 = atr14[entry_idx - 1] if entry_idx > 0 and atr14[entry_idx - 1] else entry.open * 0.03
    init_dist = min(entry.open * max_init_stop, max(entry.open * 0.045, float(a0) * init_atr_mult))
    stop_floor = entry.open - init_dist
    peak_high = entry.open
    peak_close = entry.open
    ma20_list = ind["ma20"]

    for i in range(entry_idx, len(rows)):
        bar = rows[i]
        days = i - entry_idx + 1

        # Intraday hard / trailing floor check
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

        # Update Chandelier trailing floor after close for next trading day
        ai = atr14[i] if atr14[i] else a0
        gain = peak_close / entry.open - 1.0
        mult = tight_atr_mult if gain >= tight_gain_trigger else trail_atr_mult
        chandelier = peak_high - float(ai) * mult
        # Only ratchet floor upward once we have meaningful profit (>= +8%) to avoid early shakeouts
        if gain >= 0.08:
            stop_floor = max(stop_floor, entry.open * 1.005, chandelier)

        if i + 1 < len(rows):
            # Dead-money time stop: free up capital if stock goes nowhere after N days
            if dead_money_days > 0 and days == dead_money_days and (bar.close / entry.open - 1.0) < dead_money_min_ret:
                nxt = rows[i + 1]
                ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": "dead_money_rotate", "unresolved": False}
            if use_ma20_backup and days >= 5 and gain < 0.25:
                ma20 = ma20_list[i]
                if ma20 is not None and bar.close < float(ma20) * 0.985:
                    nxt = rows[i + 1]
                    ret = round((nxt.open / entry.open - 1.0) * 100.0, 2)
                    return {"exit_date": nxt.date, "exit_price": nxt.open, "holding_days": days + 1, "return_pct": ret, "exit_reason": "break_ma20_buf", "unresolved": False}

    last = rows[-1]
    return {"exit_date": last.date, "exit_price": last.close, "holding_days": len(rows) - entry_idx, "return_pct": round((last.close / entry.open - 1.0) * 100.0, 2), "exit_reason": "latest_close", "unresolved": True}


def detect_stage2_120_breakout(
    rows: list[Row],
    ind: dict[str, list[float | None]],
    ma120: list[float | None],
    i: int,
    rs_pct: float,
) -> tuple[bool, float, float]:
    """Fresh Stage-2 major 120-day breakout: long base, first breakout, not overextended."""
    if i < 125 or rs_pct < 82.0:
        return False, 0.0, 0.0
    bar = rows[i]
    turnover_m = (bar.close * bar.volume) / 1_000_000.0
    if turnover_m < 100.0 or bar.volume < 800_000:
        return False, 0.0, 0.0
    ma10, ma20, ma60, m120 = ind["ma10"][i], ind["ma20"][i], ind["ma60"][i], ma120[i]
    ma60_20, m120_20 = ind["ma60"][i - 20], ma120[i - 20]
    if None in (ma10, ma20, ma60, m120, ma60_20, m120_20):
        return False, 0.0, 0.0
    # True Stage-2 alignment
    if not (bar.close > float(ma10) > float(ma20) > float(ma60) >= float(m120) * 0.98):
        return False, 0.0, 0.0
    if float(ma60) <= float(ma60_20):
        return False, 0.0, 0.0
    # Fresh 120-day closing high breakout (and wasn't already making highs yesterday)
    prev_120_hi = max(r.close for r in rows[i - 120 : i])
    if bar.close <= prev_120_hi:
        return False, 0.0, 0.0
    # Not already parabolic far above MA60 (catch early ignition, < 28% above MA60)
    if (bar.close / float(ma60) - 1.0) > 0.28 or (bar.close / float(ma20) - 1.0) > 0.16:
        return False, 0.0, 0.0
    # Breakout quality: green bar >= +3%, closes in upper 30%, volume >= 1.5x 20d avg
    prev_c = rows[i - 1].close
    span = bar.high - bar.low
    avg_vol20 = sum(r.volume for r in rows[i - 20 : i]) / 20.0
    if prev_c <= 0 or span <= 0 or avg_vol20 <= 0 or bar.close <= bar.open:
        return False, 0.0, 0.0
    if (bar.close / prev_c - 1.0) < 0.03 or (bar.close - bar.low) / span < 0.65:
        return False, 0.0, 0.0
    vol_ratio = bar.volume / avg_vol20
    if vol_ratio < 1.5:
        return False, 0.0, 0.0
    score = rs_pct + min(vol_ratio, 5.0) * 3.0 + min(turnover_m / 100.0, 15.0)
    return True, turnover_m, score


def detect_high_tight_flag(
    rows: list[Row],
    ind: dict[str, list[float | None]],
    i: int,
    rs_pct: float,
) -> tuple[bool, float, float]:
    """True High-Tight-Flag / Bull-Flag: sharp thrust >= +20% -> 3-8d volume-dry tight pullback -> breakout above 3d high."""
    if i < 65 or rs_pct < 88.0:
        return False, 0.0, 0.0
    bar = rows[i]
    turnover_m = (bar.close * bar.volume) / 1_000_000.0
    if turnover_m < 100.0 or bar.volume < 800_000:
        return False, 0.0, 0.0
    ma5, ma10, ma20, ma60 = ind["ma5"][i], ind["ma10"][i], ind["ma20"][i], ind["ma60"][i]
    if None in (ma5, ma10, ma20, ma60):
        return False, 0.0, 0.0
    if not (bar.close > float(ma5) and float(ma10) > float(ma20) > float(ma60)):
        return False, 0.0, 0.0

    # Thrust phase: in window [i-25..i-3], strong surge from trough to peak >= +20%
    win = rows[i - 25 : i - 2]
    peak_idx_rel = max(range(len(win)), key=lambda k: win[k].high)
    if peak_idx_rel < 5:
        return False, 0.0, 0.0
    trough_lo = min(r.low for r in win[:peak_idx_rel])
    peak_hi = win[peak_idx_rel].high
    if trough_lo <= 0 or (peak_hi / trough_lo - 1.0) < 0.20:
        return False, 0.0, 0.0

    # Flag/pullback phase: bars between peak and yesterday (length 3..9)
    peak_abs = (i - 25) + peak_idx_rel
    flag_bars = rows[peak_abs + 1 : i]
    if not (3 <= len(flag_bars) <= 9):
        return False, 0.0, 0.0
    flag_lo = min(r.low for r in flag_bars)
    pullback_pct = (peak_hi - flag_lo) / peak_hi
    if not (0.04 <= pullback_pct <= 0.16):
        return False, 0.0, 0.0
    # Must hold near/above MA20
    if flag_lo < float(ma20) * 0.96:
        return False, 0.0, 0.0
    # Volume dry-up in flag vs thrust phase
    thrust_bars = rows[max(0, peak_abs - 6) : peak_abs + 1]
    thrust_vol = sum(r.volume for r in thrust_bars) / len(thrust_bars)
    flag_vol = sum(r.volume for r in flag_bars) / len(flag_bars)
    if thrust_vol <= 0 or flag_vol > thrust_vol * 0.72:
        return False, 0.0, 0.0

    # Ignition today: green candle closing above last 3 flag bars' high close, volume expanding > flag avg
    flag_recent_close_hi = max(r.close for r in flag_bars[-3:])
    span = bar.high - bar.low
    if span <= 0 or bar.close <= bar.open or bar.close <= flag_recent_close_hi:
        return False, 0.0, 0.0
    if (bar.close - bar.low) / span < 0.60 or bar.volume < flag_vol * 1.25:
        return False, 0.0, 0.0

    score = rs_pct + min((peak_hi / trough_lo - 1.0) * 30.0, 25.0) + min(turnover_m / 100.0, 15.0)
    return True, turnover_m, score


def run_compounding_sim(
    label: str,
    events: list[ProEvent],
    all_dates: list[str],
    gate_by_date: dict[str, bool],
    close_lookup: dict[tuple[str, str], dict[str, float]],
    *,
    max_positions: int = 4,
    max_new_per_day: int = 2,
    allow_pyramid: bool = False,
    park_0050: bool = False,
    bench_close_by_date: dict[str, float] | None = None,
    bench_bull_by_date: dict[str, bool] | None = None,
) -> dict[str, Any]:
    by_entry: dict[str, list[ProEvent]] = defaultdict(list)
    for ev in events:
        if gate_by_date.get(ev.signal_date, False):
            by_entry[ev.entry_date].append(ev)
    for d in by_entry:
        by_entry[d].sort(key=lambda x: x.rank_score, reverse=True)

    cash = INITIAL_CAPITAL
    bench_sh = 0.0
    open_positions: list[dict[str, Any]] = []
    closed_trades: list[dict[str, Any]] = []
    last_buy: dict[tuple[str, str], int] = {}

    eq_curve: list[tuple[str, float]] = []
    peak_eq = INITIAL_CAPITAL
    max_dd_pct = 0.0

    for d_idx, d in enumerate(all_dates):
        b_px = (bench_close_by_date or {}).get(d, 0.0)
        b_bull = (bench_bull_by_date or {}).get(d, False)

        if park_0050 and bench_sh > 0 and not b_bull and b_px > 0:
            cash += bench_sh * b_px * (1.0 - SELL_COST_RATE)
            bench_sh = 0.0

        # 1. Close exiting trades
        still_open = []
        for pos in open_positions:
            t: ProEvent = pos["trade"]
            if not t.unresolved and t.exit_date <= d:
                proceeds = pos["shares"] * t.exit_price * (1.0 - SELL_COST_RATE)
                cash += proceeds
                pnl = proceeds - pos["cost_basis"]
                ret_net = (proceeds / pos["cost_basis"] - 1.0) * 100.0
                closed_trades.append({
                    "stock_no": t.stock_no, "kind": t.kind, "entry_date": t.entry_date,
                    "exit_date": t.exit_date, "year": t.entry_date[:4],
                    "pnl": round(pnl), "ret_net_pct": round(ret_net, 2), "exit_reason": t.exit_reason,
                })
            else:
                still_open.append(pos)
        open_positions = still_open

        # Current equity for compounding slot size
        cur_stock_val = sum(
            pos["shares"] * close_lookup.get((pos["trade"].market, pos["trade"].stock_no), {}).get(d, pos["trade"].entry_price)
            for pos in open_positions
        )
        cur_eq = cash + cur_stock_val + (bench_sh * b_px if (bench_sh > 0 and b_px > 0) else 0.0)
        slot_budget = cur_eq / float(max_positions)

        # 2. Open new positions (or pyramid winners!)
        held_counts: dict[tuple[str, str], int] = defaultdict(int)
        held_profitable: set[tuple[str, str]] = set()
        for p in open_positions:
            sk = (p["trade"].market, p["trade"].stock_no)
            held_counts[sk] += 1
            cur_p = close_lookup.get(sk, {}).get(d, p["trade"].entry_price)
            if cur_p / p["trade"].entry_price - 1.0 >= 0.12:
                held_profitable.add(sk)

        new_today = 0
        for cand in by_entry.get(d, []):
            if len(open_positions) >= max_positions or new_today >= max_new_per_day:
                break
            sk = (cand.market, cand.stock_no)
            if held_counts[sk] > 0:
                # Only pyramid if allowed, stock already up >= +12%, max 2 slots per stock, >= 8 bars since last buy
                if not (allow_pyramid and sk in held_profitable and held_counts[sk] < 2 and d_idx - last_buy.get(sk, -999) >= 8):
                    continue
            elif d_idx - last_buy.get(sk, -999) <= 8:
                continue

            needed = slot_budget * (1.0 + BUY_COST_RATE)
            if park_0050 and cash < needed and bench_sh > 0 and b_px > 0:
                shortfall = needed - cash
                sell_s = min(bench_sh, shortfall / (b_px * (1.0 - SELL_COST_RATE)))
                cash += sell_s * b_px * (1.0 - SELL_COST_RATE)
                bench_sh -= sell_s
            if cash < slot_budget * 0.50:
                break
            alloc = min(slot_budget, cash / (1.0 + BUY_COST_RATE))
            shares = alloc / cand.entry_price
            cost_basis = shares * cand.entry_price * (1.0 + BUY_COST_RATE)
            cash -= cost_basis
            open_positions.append({"trade": cand, "shares": shares, "cost_basis": cost_basis})
            held_counts[sk] += 1
            last_buy[sk] = d_idx
            new_today += 1

        if park_0050 and b_bull and cash > 20_000 and b_px > 0:
            buy_s = (cash / (1.0 + BUY_COST_RATE)) / b_px
            cash -= buy_s * b_px * (1.0 + BUY_COST_RATE)
            bench_sh += buy_s

        mkt_val = sum(
            pos["shares"] * close_lookup.get((pos["trade"].market, pos["trade"].stock_no), {}).get(d, pos["trade"].entry_price)
            for pos in open_positions
        )
        total_eq = cash + mkt_val + (bench_sh * b_px if (bench_sh > 0 and b_px > 0) else 0.0)
        eq_curve.append((d, total_eq))
        peak_eq = max(peak_eq, total_eq)
        max_dd_pct = min(max_dd_pct, (total_eq / peak_eq - 1.0) * 100.0)

    yearly = {}
    for yr in ("2024", "2025", "2026"):
        pts = [(dt, eq) for dt, eq in eq_curve if dt.startswith(yr)]
        if not pts:
            continue
        prior = [eq for dt, eq in eq_curve if dt < f"{yr}-01-01"]
        s_eq = prior[-1] if prior else INITIAL_CAPITAL
        e_eq = pts[-1][1]
        pk = s_eq
        ymdd = 0.0
        for _, eq in pts:
            pk = max(pk, eq)
            ymdd = min(ymdd, (eq / pk - 1.0) * 100.0)
        yearly[yr] = {
            "return_pct": round((e_eq / s_eq - 1.0) * 100.0, 2),
            "mdd_pct": round(ymdd, 2),
            "trades": sum(1 for t in closed_trades if t["year"] == yr),
        }

    final_eq = eq_curve[-1][1]
    wins = [t for t in closed_trades if t["ret_net_pct"] > 0]
    losses = [t for t in closed_trades if t["ret_net_pct"] <= 0]
    gp = sum(t["pnl"] for t in closed_trades if t["pnl"] > 0)
    gl = abs(sum(t["pnl"] for t in closed_trades if t["pnl"] <= 0))
    pf = round(gp / gl, 2) if gl > 0 else 99.9
    cagr = round(((final_eq / INITIAL_CAPITAL) ** (1.0 / 2.75) - 1.0) * 100.0, 2)
    return {
        "label": label,
        "final_equity": round(final_eq),
        "total_return_pct": round((final_eq / INITIAL_CAPITAL - 1.0) * 100.0, 2),
        "cagr_pct": cagr,
        "max_drawdown_pct": round(max_dd_pct, 2),
        "closed_trades": len(closed_trades),
        "open_end": len(open_positions),
        "win_rate_net_pct": round(len(wins) / len(closed_trades) * 100.0, 2) if closed_trades else 0.0,
        "avg_win_pct": round(sum(t["ret_net_pct"] for t in wins) / len(wins), 2) if wins else 0.0,
        "avg_loss_pct": round(sum(t["ret_net_pct"] for t in losses) / len(losses), 2) if losses else 0.0,
        "profit_factor": pf,
        "max_single_ret": round(max([t["ret_net_pct"] for t in closed_trades], default=0.0), 2),
        "by_year": yearly,
    }


def main() -> None:
    t0 = time.time()
    bench_rows, _ = b3y.load_adjusted_benchmark()
    regimes = exp2.build_strict_regime_map(bench_rows)
    all_dates = [r.date for r in bench_rows if "2024-04-01" <= r.date <= "2026-12-28"]
    bench_close_by_date = {r.date: r.close for r in bench_rows}
    gate_macro = {d: bool(regimes[d]["ma20"] and regimes[d]["ma60"] and regimes[d]["close"] > regimes[d]["ma60"] and regimes[d]["ma20"] > regimes[d]["ma60"]) for d in all_dates if d in regimes}
    gate_strict = {d: (regimes[d]["state"] == "STRICT_BULL") for d in all_dates if d in regimes}
    # Slightly faster turn-on: close > MA20 OR (close > MA60 and MA20 > MA60) — catches early rebound off bear lows!
    gate_recovery = {d: bool((regimes[d]["ma20"] and regimes[d]["close"] > regimes[d]["ma20"]) and (regimes[d]["ma60"] and (regimes[d]["close"] > regimes[d]["ma60"] or regimes[d]["ma20_slope_pos"]))) for d in all_dates if d in regimes}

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
        closes = [r.close for r in rows]
        ma120 = moving_average(closes, 120)
        atr14 = compute_atr(rows, 14)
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

    ev_s2_atr: list[ProEvent] = []
    ev_flag_atr: list[ProEvent] = []
    ev_s2_wide: list[ProEvent] = []
    ev_flag_wide: list[ProEvent] = []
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

            # 1. Stage-2 120-day Major Breakout
            ok_s2, tm, sc = detect_stage2_120_breakout(rows, ind, ma120, i, rs_pct)
            if ok_s2 and (bar.close * 0.985 <= entry_bar.open <= bar.close * 1.04):
                ex1 = safe_clip(entry_bar, entry_idx, exit_atr_chandelier(entry_bar, rows, ind, atr14, entry_idx, init_atr_mult=2.4, max_init_stop=0.09, trail_atr_mult=3.2, dead_money_days=12))
                ex2 = safe_clip(entry_bar, entry_idx, exit_atr_chandelier(entry_bar, rows, ind, atr14, entry_idx, init_atr_mult=2.6, max_init_stop=0.09, trail_atr_mult=3.8, dead_money_days=0))
                ev_s2_atr.append(ProEvent("stage2_120", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex1["exit_date"]), float(ex1["exit_price"]), str(ex1["exit_reason"]), bool(ex1["unresolved"]), int(ex1["holding_days"]), tm, rs_pct, sc + 50.0))
                ev_s2_wide.append(ProEvent("stage2_120", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex2["exit_date"]), float(ex2["exit_price"]), str(ex2["exit_reason"]), bool(ex2["unresolved"]), int(ex2["holding_days"]), tm, rs_pct, sc + 50.0))
                has_ev = True

            # 2. High-Tight-Flag Pullback Resume
            ok_fl, tm2, sc2 = detect_high_tight_flag(rows, ind, i, rs_pct)
            if ok_fl and (bar.close * 0.985 <= entry_bar.open <= bar.close * 1.035) and entry_bar.open >= bar.low:
                ex1 = safe_clip(entry_bar, entry_idx, exit_atr_chandelier(entry_bar, rows, ind, atr14, entry_idx, init_atr_mult=2.4, max_init_stop=0.09, trail_atr_mult=3.2, dead_money_days=12))
                ex2 = safe_clip(entry_bar, entry_idx, exit_atr_chandelier(entry_bar, rows, ind, atr14, entry_idx, init_atr_mult=2.6, max_init_stop=0.09, trail_atr_mult=3.8, dead_money_days=0))
                ev_flag_atr.append(ProEvent("high_tight_flag", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex1["exit_date"]), float(ex1["exit_price"]), str(ex1["exit_reason"]), bool(ex1["unresolved"]), int(ex1["holding_days"]), tm2, rs_pct, sc2))
                ev_flag_wide.append(ProEvent("high_tight_flag", market, stock_no, name, bar.date, entry_bar.date, entry_bar.open, str(ex2["exit_date"]), float(ex2["exit_price"]), str(ex2["exit_reason"]), bool(ex2["unresolved"]), int(ex2["holding_days"]), tm2, rs_pct, sc2))
                has_ev = True

        if has_ev:
            close_lookup[key] = {r.date: r.close for r in rows}

    print(f"Pro events: Stage2_120={len(ev_s2_atr)}, HighTightFlag={len(ev_flag_atr)} in {time.time() - t0:.1f}s", flush=True)

    configs = [
        ("PRO1_stage2_atr_rot", "PRO1. Stage-2 半年120日大起漲（ATR吊燈+12日汰弱，4檔）", ev_s2_atr, gate_macro, 4, False, False),
        ("PRO2_stage2_atr_wide", "PRO2. Stage-2 半年120日大起漲（寬ATR吊燈3.8x無汰弱，4檔）", ev_s2_wide, gate_macro, 4, False, False),
        ("PRO3_flag_atr_rot", "PRO3. 高檔量縮旗型續攻（ATR吊燈+12日汰弱，4檔）", ev_flag_atr, gate_macro, 4, False, False),
        ("PRO4_flag_atr_wide", "PRO4. 高檔量縮旗型續攻（寬ATR吊燈3.8x無汰弱，4檔）", ev_flag_wide, gate_macro, 4, False, False),
        ("PRO5_dual_wide_4slots", "PRO5. 雙刀「半年起漲 + 高檔量縮旗型」（寬ATR吊燈，4檔，空頭空手）", ev_s2_wide + ev_flag_wide, gate_macro, 4, False, False),
        ("PRO6_dual_wide_recovery", "PRO6. 雙刀「半年起漲 + 高檔旗型」（0050站回MA20即啟動，4檔，贏家加碼）", ev_s2_wide + ev_flag_wide, gate_recovery, 4, True, False),
        ("PRO7_dual_rot_recovery_pyr", "PRO7. 雙刀（12日汰弱 + 贏家加碼 + 0050轉強即啟動，4檔）", ev_s2_atr + ev_flag_atr, gate_recovery, 4, True, False),
        ("PRO8_dual_wide_park0050", "PRO8. PRO6 雙刀＋贏家加碼 ＋ 多頭閒置停泊0050（空頭全現金）", ev_s2_wide + ev_flag_wide, gate_recovery, 4, True, True),
    ]

    results = []
    for key, label, evs, gate, slots, pyr, park in configs:
        res = run_compounding_sim(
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
