#!/usr/bin/env python3
"""產出 reports/oos_strategy_audit_tracking.json：
針對 5 個核心策略測項，建立完整 2026 下半年 OOS（2026-06-24 ~ 2026-12-31）歷史追蹤清單，
完整收錄「持有中」、「已平倉」與「有訊號未進場（含具體攔截原因與事後模擬參考）」，
供 mwp_c_strategy.html 前端切換測項、篩選狀態、每頁10檔分頁與點擊卡片查看 K 線進出場點。
"""
from __future__ import annotations

import json
import os
import pickle
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

REPO = Path(r"C:\Users\Wei&Ting\.gemini\antigravity\scratch\daily-stock-gcp\repo")
ORIG_SCRATCH = Path(r"C:\Users\Wei&Ting\.gemini\antigravity\brain\4ad4deb5-bc13-42de-b0ad-ffc5e2eb459b\scratch")
CUR_SCRATCH = Path(r"C:\Users\Wei&Ting\.gemini\antigravity\brain\e07d488b-49a7-493e-8bd4-c521bb3c25b0\scratch")
OUT_JSON = REPO / "reports" / "oos_strategy_audit_tracking.json"

os.chdir(REPO)
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(ORIG_SCRATCH))
sys.path.insert(0, str(CUR_SCRATCH))
sys.path.insert(0, r"C:\Users\Wei&Ting\.gemini\antigravity-cli\brain\946a7876-4888-4302-933f-63a1d5ad78f3\scratch")

import analyze_3y_pure_tech_pro as pro
import analyze_3y_regime_and_engines as b3y
import analyze_mwp_c_bear_regime_experiment_v2 as exp2
import exp_ab_compare_20270102 as ab
import exp_nonbreakout_oos_20270102 as nb
import research_chips_alpha_v2 as cv2
import research_long_only_ultimate as lou
import research_next_level_alpha as nla
from benchmark_data import load_benchmark_series
from run_market_backtest import Row, csv_files, moving_average, prepare, read_rows

OOS_START = "2026-06-24"
COST_RT = 0.00585


def load_full_oos_universe() -> tuple[list[Row], dict[str, dict], list[str], dict[str, bool], list, dict, dict, dict]:
    """使用 repo 最新價量（至 2026-12-31）＋ 3 年快取歷史價量前綴 ＋ 完整籌碼/當沖（快取 + data/chips）。"""
    with (ORIG_SCRATCH / "universe_3y_cache.pkl").open("rb") as fh:
        bench_3y, _reg3y, _dates3y, _gm3y, loaded_3y, _rs3y, _ew = pickle.load(fh)
    with (ORIG_SCRATCH / "chips_3y_cache.pkl").open("rb") as fh:
        chips_map = pickle.load(fh)
    with (ORIG_SCRATCH / "daytrade_3y_cache.pkl").open("rb") as fh:
        dt_map = pickle.load(fh)

    # 補入 repo/data/chips/daily_*.json 的最新官方籌碼與當沖（覆蓋至 2026-12-31）
    for fp in sorted((REPO / "data" / "chips").glob("daily_*.json")):
        d_str = fp.stem.replace("daily_", "")
        raw = json.loads(fp.read_text(encoding="utf-8"))
        for sk_str, vals in raw.items():
            if ":" not in sk_str or len(vals) < 8:
                continue
            mkt, code = sk_str.split(":", 1)
            k = (mkt.upper(), code)
            chips_map.setdefault(k, {})[d_str] = vals[:7]
            dt_map.setdefault(k, {})[d_str] = [vals[7], 0, 0]

    # 延伸 0050 基準至最新（2026-12-31）
    b_latest, _ = load_benchmark_series()
    by_date_b = {r.date: r for r in bench_3y}
    for r in b_latest:
        by_date_b[r.date] = r
    bench_all = [by_date_b[d] for d in sorted(by_date_b.keys())]
    regimes = exp2.build_strict_regime_map(bench_all)
    all_dates = [r.date for r in bench_all if r.date >= "2024-01-02"]
    gate_macro = {
        d: bool(regimes[d]["ma20"] and regimes[d]["ma60"] and regimes[d]["close"] > regimes[d]["ma60"] and regimes[d]["ma20"] > regimes[d]["ma60"])
        for d in all_dates
        if d in regimes
    }

    # 讀取 repo 最新全市場 CSV，將 2026-12-30 / 12-31 之後的新資料無縫接到 3y 序列尾端
    latest_csv_rows: dict[tuple[str, str], list[Row]] = {}
    max_stock_date = bench_all[-1].date
    for p in csv_files():
        rs = read_rows(p)
        if not rs:
            continue
        if rs[-1].date > max_stock_date:
            max_stock_date = rs[-1].date
        latest_csv_rows[(rs[-1].market.upper(), rs[-1].stock_no)] = rs

    # 若個股已更新至 2026-12-31 而 0050 基準尚停在前一日，沿用最新體制以納入當日訊號
    if max_stock_date > bench_all[-1].date:
        all_dates.append(max_stock_date)
        regimes[max_stock_date] = dict(regimes[bench_all[-1].date])
        gate_macro[max_stock_date] = gate_macro.get(bench_all[-1].date, False)

    merged_loaded = []
    seen_keys = set()
    for key, rows3, _ind3, _m120, _atr, _j in loaded_3y:
        seen_keys.add(key)
        ext = latest_csv_rows.get(key)
        if ext:
            last_d = rows3[-1].date
            extra = [r for r in ext if r.date > last_d]
            rows = list(rows3) + extra if extra else list(rows3)
        else:
            rows = list(rows3)
        if len(rows) < 130:
            continue
        jumps = b3y.split_jump_indices(rows)
        ind = prepare(rows)
        ma120 = moving_average([r.close for r in rows], 120)
        atr14 = pro.compute_atr(rows, 14)
        merged_loaded.append((key, rows, ind, ma120, atr14, jumps))

    # 補入 repo 有但 3y cache 沒有的新掛牌股（如長度 >= 130）
    for key, rs in latest_csv_rows.items():
        if key in seen_keys or len(rs) < 130:
            continue
        jumps = b3y.split_jump_indices(rs)
        ind = prepare(rs)
        ma120 = moving_average([r.close for r in rs], 120)
        atr14 = pro.compute_atr(rs, 14)
        merged_loaded.append((key, rs, ind, ma120, atr14, jumps))

    # 重算 OOS 期間每日橫斷面 RS 百分位與全市場廣度 b20
    oos_dates = [d for d in all_dates if d >= OOS_START]
    rs_by_date: dict[str, dict[tuple[str, str], float]] = {}
    above_cnt: dict[str, int] = defaultdict(int)
    valid_cnt: dict[str, int] = defaultdict(int)
    scores_by_date: dict[str, list[tuple[float, tuple[str, str]]]] = defaultdict(list)

    for key, rows, ind, _ma120, _atr14, jumps in merged_loaded:
        dmap = {r.date: i for i, r in enumerate(rows)}
        ma20_a, ma60_a = ind["ma20"], ind["ma60"]
        for d in oos_dates:
            ix = dmap.get(d)
            if ix is None or ix < 65:
                continue
            m20, m60 = ma20_a[ix], ma60_a[ix]
            if m20 is not None and m60 is not None:
                valid_cnt[d] += 1
                if rows[ix].close > float(m20):
                    above_cnt[d] += 1
            if not any(j in jumps for j in range(max(1, ix - 60), ix + 1)):
                c0, c20, c60 = rows[ix].close, rows[ix - 20].close, rows[ix - 60].close
                if c20 > 0 and c60 > 0:
                    scores_by_date[d].append((0.5 * (c0 / c20 - 1.0) + 0.5 * (c0 / c60 - 1.0), key))

    breadth_map = {d: round((above_cnt[d] / valid_cnt[d]) * 100.0, 1) for d in oos_dates if valid_cnt[d] > 0}
    for d, lst in scores_by_date.items():
        lst.sort(key=lambda x: x[0])
        tot = len(lst)
        rs_by_date[d] = {k: round(((idx + 1) / tot) * 100.0, 1) for idx, (_, k) in enumerate(lst)}

    mkt_chip = nla.build_market_chip_flow(merged_loaded, chips_map, all_dates)
    return bench_all, regimes, oos_dates, gate_macro, merged_loaded, rs_by_date, breadth_map, {
        "chips_map": chips_map,
        "dt_map": dt_map,
        "mkt_chip": mkt_chip,
    }


def summarize_track_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    entered = [r for r in records if r["status"] in ("已平倉", "持有中")]
    holding = [r for r in entered if r["status"] == "持有中"]
    exited = [r for r in entered if r["status"] == "已平倉"]
    skipped = [r for r in records if r["status"] == "有訊號未進場"]

    by_stock: dict[str, float] = defaultdict(float)
    gp = gl = 0.0
    for r in entered:
        ret = r.get("return_pct")
        if ret is None:
            continue
        w = float(r.get("position_scale", 1.0) or 1.0)
        pnl = 100_000.0 * w * (float(ret) / 100.0)
        by_stock[r["stock_no"]] += pnl
        if pnl > 0:
            gp += pnl
        else:
            gl += abs(pnl)

    tot_pnl = round(sum(by_stock.values()))
    pf = round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0)
    wins_stk = sum(1 for v in by_stock.values() if v > 0)
    n_stk = len(by_stock)
    ranked = sorted(by_stock.items(), key=lambda kv: kv[1], reverse=True)
    rem = ranked[2:]
    rem_pnl = round(sum(v for _, v in rem))
    rgp = sum(v for _, v in rem if v > 0)
    rgl = abs(sum(v for _, v in rem if v <= 0))
    rpf = round(rgp / rgl, 2) if rgl > 0 else (99.0 if rgp > 0 else 0.0)

    skip_breakdown: dict[str, int] = defaultdict(int)
    for r in skipped:
        skip_breakdown[str(r.get("skip_category") or "其他")] += 1

    return {
        "total_signals": len(records),
        "entered_count": len(entered),
        "entered_stocks": n_stk,
        "holding_count": len(holding),
        "exited_count": len(exited),
        "skipped_count": len(skipped),
        "skip_breakdown": dict(skip_breakdown),
        "stock_win_pct": round(wins_stk / n_stk * 100.0, 1) if n_stk else 0.0,
        "pf": pf,
        "total_pnl": tot_pnl,
        "ex_top2_pnl": rem_pnl,
        "ex_top2_pf": rpf,
    }


def simulate_track(
    raw_signals: list[dict[str, Any]],
    oos_dates: list[str],
    *,
    is_p3b: bool = False,
    p3b_mode: str = "swing12",   # swing12 | trail
    breadth_mode: str = "warn",  # warn | block | half
    require_macro: bool = True,
    s10_gate_s: float = -200.0,
    s10_gate_a: float = -800.0,
) -> list[dict[str, Any]]:
    """逐日依真實交易順序判定每一筆訊號是「持有中 / 已平倉 / 有訊號未進場（附精準原因與事後參考）」。"""
    by_sig_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in raw_signals:
        by_sig_date[s["signal_date"]].append(s)

    date_idx_map = {d: idx for idx, d in enumerate(oos_dates)}
    # 追蹤目前持倉與冷卻（依 (market, stock_no)）
    open_until: dict[tuple[str, str], str] = {}
    last_entry_di: dict[tuple[str, str], int] = {}

    out_records: list[dict[str, Any]] = []

    for di, d in enumerate(oos_dates):
        day_sigs = by_sig_date.get(d, [])
        # 同日依分數由高到低
        day_sigs.sort(key=lambda x: (1 if x.get("tier") == "S" else 0, x.get("rank_score", 0.0)), reverse=True)
        for s in day_sigs:
            mkt, code = s["market"], s["stock_no"]
            sk = (mkt, code)
            b20 = float(s["breadth_ma20_pct"])
            s10 = float(s["s10_billion"])
            macro = bool(s["macro_bull"])
            tier = s.get("tier") or ""
            max_gap = float(s["max_gap_pct"])
            min_gap = float(s["min_gap_pct"])
            next_open = s.get("next_open")
            next_gap = s.get("next_gap_pct")
            sim = s["sim_trail"] if (is_p3b and p3b_mode == "trail") else s["sim_main"]

            # 判斷是否被擋下（依序檢查：待次日開盤 -> 大盤開關 -> 廣度過熱 -> 同股持有/冷卻 -> 次日開盤跳空）
            skip_cat = None
            skip_reason = None
            pos_scale = 1.0

            if next_open is None:
                skip_cat = "待次日開盤"
                skip_reason = f"最新交易日 {d} 訊號，尚未到達次一交易日開盤"
            elif require_macro and not macro:
                skip_cat = "大盤空頭攔截"
                skip_reason = f"0050 空頭防禦（非多頭架構，廣度 {b20}%）"
            elif (not is_p3b) and tier == "S" and s10 <= s10_gate_s:
                skip_cat = "外投撤退攔截"
                skip_reason = f"10日外投 {s10:+.0f} 億 ≤ {s10_gate_s:.0f} 億（S級籌碼閘門關閉）"
            elif s10 <= s10_gate_a:
                skip_cat = "外投撤退攔截"
                skip_reason = f"10日外投 {s10:+.0f} 億 ≤ {s10_gate_a:.0f} 億（外投大幅提款警戒）"
            elif breadth_mode == "block" and b20 >= 58.0:
                skip_cat = "廣度過熱攔截"
                skip_reason = f"全市場廣度 MA20% = {b20}% ≥ 58% 過熱，規則暫停開新倉"
            else:
                if breadth_mode == "half" and b20 >= 58.0:
                    pos_scale = 0.5
                # 檢查同股是否仍在持有或 10 日冷卻期
                cur_open_exit = open_until.get(sk)
                if cur_open_exit is not None and cur_open_exit > d:
                    skip_cat = "同股持倉/冷卻"
                    skip_reason = f"同股已有前筆部位持有中（至 {cur_open_exit}）"
                elif di - last_entry_di.get(sk, -999) <= 10:
                    skip_cat = "同股持倉/冷卻"
                    skip_reason = "同股 10 個交易日冷卻期內不重複建單"
                elif next_gap is not None and not (min_gap <= next_gap <= max_gap):
                    skip_cat = "開盤跳空超區間"
                    skip_reason = f"次日開盤 {next_open}（跳空 {next_gap:+.2f}%），超出限價區間 {min_gap:+.1f}%～{max_gap:+.1f}%"

            rec_base = {
                "market": mkt,
                "stock_no": code,
                "stock_name": s["stock_name"],
                "label": s["label"],
                "engine": s["engine"],
                "tier": tier,
                "tier_label": s.get("tier_label") or "",
                "signal_date": d,
                "signal_close": s["signal_close"],
                "close": s["signal_close"],
                "rs_pct": s.get("rs_pct"),
                "ret_5d_pct": s.get("ret_5d_pct"),
                "clv": s.get("clv"),
                "volume_ratio": s.get("volume_ratio"),
                "vma5_ratio": s.get("vma5_ratio"),
                "ext60_pct": s.get("ext60_pct"),
                "inst_net_lots": s.get("inst_net_lots"),
                "daytrade_pct": s.get("daytrade_pct"),
                "breadth_ma20_pct": b20,
                "s10_billion": round(s10, 1),
                "init_stop_price": s.get("init_stop_price"),
                "take_profit_price": s.get("take_profit_price"),
                "pyramid_trigger_price": s.get("pyramid_trigger_price"),
                "entry_zone": s.get("entry_zone"),
                "next_open": next_open,
                "next_gap_pct": next_gap,
                "position_scale": pos_scale,
                "broker_url": f"https://www.wantgoo.com/stock/{code}/major-investors/main-trend",
            }

            if skip_cat is not None:
                hyp_ret = None
                if sim is not None:
                    hyp_ret = round(float(sim["gross_ret_pct"]) - COST_RT * 100.0, 2)
                out_records.append({
                    **rec_base,
                    "status": "有訊號未進場",
                    "skip_category": skip_cat,
                    "skip_reason": skip_reason,
                    "hypothetical_ret_pct": hyp_ret,
                    "hypothetical_exit_date": sim["exit_date"] if sim else None,
                    "hypothetical_exit_price": sim["exit_price"] if sim else None,
                    "hypothetical_exit_reason": sim["exit_reason"] if sim else None,
                })
            else:
                net_ret = round(float(sim["gross_ret_pct"]) - COST_RT * 100.0, 2)
                st_text = "持有中" if sim["unresolved"] else "已平倉"
                open_until[sk] = "9999-12-31" if sim["unresolved"] else str(sim["exit_date"])
                last_entry_di[sk] = di
                out_records.append({
                    **rec_base,
                    "status": st_text,
                    "entry_date": s["entry_date"],
                    "entry_price": s["next_open"],
                    "exit_date": sim["exit_date"],
                    "exit_price": sim["exit_price"],
                    "exit_reason": sim["exit_reason"],
                    "holding_days": sim["holding_days"],
                    "return_pct": net_ret,
                    "unrealized_return_pct": net_ret if sim["unresolved"] else None,
                    "unresolved": bool(sim["unresolved"]),
                })

    out_records.sort(key=lambda x: (str(x["signal_date"]), 1 if x["status"] == "持有中" else (0 if x["status"] == "已平倉" else -1)), reverse=True)
    return out_records


def main() -> None:
    t0 = time.time()
    bench_all, regimes, oos_dates, gate_macro, loaded, rs_by_date, breadth_map, aux = load_full_oos_universe()
    chips_map = aux["chips_map"]
    dt_map = aux["dt_map"]
    mkt_chip = aux["mkt_chip"]
    print(f"Loaded OOS universe: {len(loaded)} stocks, {len(oos_dates)} OOS days ({oos_dates[0]} ~ {oos_dates[-1]}) in {time.time()-t0:.1f}s", flush=True)

    raw_v30: list[dict[str, Any]] = []
    raw_v31: list[dict[str, Any]] = []
    raw_p3b: list[dict[str, Any]] = []

    oos_set = set(oos_dates)
    for key, rows, ind, ma120_a, atr14_a, jumps in loaded:
        market, stock_no = key
        name = rows[-1].stock_name
        n = len(rows)
        dates = {r.date: idx for idx, r in enumerate(rows)}
        c_arr = [cv2.chip_tuple(chips_map, key, r.date) for r in rows]
        ma10_a, ma20_a, ma60_a = ind["ma10"], ind["ma20"], ind["ma60"]

        for i in range(125, n):
            bar = rows[i]
            if bar.date not in oos_set:
                continue
            if any(j in jumps for j in range(max(1, i - 60), min(n, i + 2))):
                continue
            turn_m = (bar.close * bar.volume) / 1e6
            if turn_m < 80.0 or bar.volume < 500_000:
                continue
            ma10, ma20, ma60 = ma10_a[i], ma20_a[i], ma60_a[i]
            ma60_10 = ma60_a[i - 10]
            m120 = ma120_a[i]
            if None in (ma10, ma20, ma60, ma60_10, m120):
                continue
            rng = bar.high - bar.low
            if rng <= 0:
                continue
            clv = (bar.close - bar.low) / rng
            b20 = breadth_map.get(bar.date, 50.0)
            s10 = mkt_chip.get(bar.date, {}).get("s10", 0.0)
            macro = gate_macro.get(bar.date, False)
            rs_pct = rs_by_date.get(bar.date, {}).get(key, 0.0)
            f0, t0_sh, d0, _mc0, mb0, sc0, sb0 = c_arr[i]
            inst0 = f0 + t0_sh + d0
            dtr0 = lou.dt_ratio_at(dt_map, key, bar.date, bar.volume) or 0.0
            ext60 = bar.close / float(ma60) - 1.0
            avg_vol20 = sum(r.volume for r in rows[i - 20 : i]) / 20.0
            avg_vol5 = sum(r.volume for r in rows[i - 5 : i]) / 5.0
            if avg_vol20 <= 0:
                continue
            vr = bar.volume / avg_vol20
            dry = avg_vol5 / avg_vol20

            ei = i + 1 if i + 1 < n else None
            eb = rows[ei] if ei is not None and rows[ei].open > 0 else None
            next_open = round(eb.open, 2) if eb else None
            next_gap_pct = round((eb.open / bar.close - 1.0) * 100.0, 2) if eb else None

            def run_exit(mode: str) -> dict[str, Any] | None:
                if eb is None or ei is None:
                    return None
                if mode == "p3b_swing":
                    ex = nb.exit_swing_meanrev(eb, rows, ind, ei, stop_pct=0.06, tp_pct=0.12, max_hold=15, exit_below_ma20=False)
                elif mode == "p3b_trail":
                    ex, _ = ab.exit_with_options(eb, bar, rows, ind, atr14_a, ei, regimes, max_init_stop=0.07, trail_atr_mult=3.5)
                else:
                    ex, _ = ab.exit_with_options(eb, bar, rows, ind, atr14_a, ei, regimes)
                ex = ab.apply_corp_guard(rows, dates, jumps, ei, ex)
                return {
                    "exit_date": str(ex["exit_date"]),
                    "exit_price": round(float(ex["exit_price"]), 2),
                    "exit_reason": str(ex["exit_reason"]),
                    "holding_days": int(ex["holding_days"]),
                    "unresolved": bool(ex["unresolved"]),
                    "gross_ret_pct": round((float(ex["exit_price"]) / eb.open - 1.0) * 100.0, 2),
                }

            # ==============================================================
            # 1) P3b 候選訊號（不先濾廣度/外投/跳空，讓 simulate_track 完整標註為何未進場！）
            # ==============================================================
            if (
                bar.close > float(ma60) >= float(m120) * 0.98 and float(ma60) > float(ma60_10)
                and bar.close < float(ma10)
                and clv >= 0.55 and inst0 > 0 and dtr0 <= 0.50
            ):
                ret5 = bar.close / rows[i - 5].close - 1.0
                if ret5 <= -0.06:
                    raw_p3b.append({
                        "market": market, "stock_no": stock_no, "stock_name": name,
                        "label": f"{stock_no} {name}".strip(),
                        "engine": "P3B_DIP_INST", "tier": "", "tier_label": "🛡️ P3b急殺",
                        "signal_date": bar.date, "signal_close": round(bar.close, 2),
                        "entry_date": eb.date if eb else None,
                        "next_open": next_open, "next_gap_pct": next_gap_pct,
                        "min_gap_pct": -2.0, "max_gap_pct": 1.5,
                        "rs_pct": rs_pct, "ret_5d_pct": round(ret5 * 100.0, 1),
                        "clv": round(clv, 2), "volume_ratio": round(vr, 2), "vma5_ratio": round(dry, 2),
                        "ext60_pct": round(ext60 * 100.0, 1),
                        "inst_net_lots": round(inst0 / 1000.0, 1), "daytrade_pct": round(dtr0 * 100.0, 1),
                        "breadth_ma20_pct": b20, "s10_billion": s10, "macro_bull": macro,
                        "init_stop_price": round(bar.close * 0.94, 2),
                        "take_profit_price": round(bar.close * 1.12, 2),
                        "entry_zone": f"{round(bar.close * 0.98, 2)}~{round(bar.close * 1.015, 2)}",
                        "rank_score": 100.0 - ret5 * 100.0,
                        "sim_main": run_exit("p3b_swing"),
                        "sim_trail": run_exit("p3b_trail"),
                    })

            # ==============================================================
            # 2) 四核 3.0 現行 vs 四核 3.1 乾淨版（個股條件通過即收錄，大盤/廣度/跳空由模擬器精準標記）
            # ==============================================================
            if not (bar.close > float(ma10) > float(ma20) > float(ma60) >= float(m120) * 0.98 and float(ma60) > float(ma60_10)):
                continue
            if bar.close <= bar.open or clv < 0.68 or rs_pct < 75.0:
                continue
            day_ret = bar.close / rows[i - 1].close - 1.0
            if day_ret < 0.025:
                continue

            max_vol60 = max(r.volume for r in rows[i - 60 : i])
            blowoff_30 = (bar.volume >= max_vol60 * 1.15) and (vr >= 4.5)
            blowoff_31 = bar.volume > max_vol60
            prev120 = max(r.close for r in rows[i - 120 : i])
            prev120_d = max(r.close for r in rows[i - 121 : i - 1])
            is_120_first = (bar.close > prev120) and (rows[i - 1].close <= prev120_d)

            prev25 = max(r.close for r in rows[i - 25 : i])
            prev25_d = max(r.close for r in rows[i - 26 : i - 1])
            rb_shape = False
            if (not is_120_first) and bar.close > prev25 and rows[i - 1].close <= prev25_d:
                peak_idx = max(range(i - 25, i - 3), key=lambda k: rows[k].high)
                peak_hi = rows[peak_idx].high
                pb_low = min(r.low for r in rows[peak_idx + 1 : i])
                dd = (1.0 - pb_low / peak_hi) if peak_hi > 0 else 0.0
                if 0.05 <= dd <= 0.22 and pb_low >= float(ma60) * 0.97:
                    rb_shape = True

            prev5_c = max(r.close for r in rows[i - 5 : i])
            prev5_h = max(r.high for r in rows[i - 5 : i])
            prev20_c = max(r.close for r in rows[i - 20 : i])
            prev20_d = max(r.close for r in rows[i - 21 : i - 1])
            brk20_first = (bar.close > prev20_c) and (rows[i - 1].close <= prev20_d)

            inst_5d = sum(c_arr[k][0] + c_arr[k][1] + c_arr[k][2] for k in range(i - 4, i + 1))
            sc_5d = sum(c_arr[k][5] for k in range(i - 4, i + 1))
            mc_5d = sum(c_arr[k][3] for k in range(i - 4, i + 1))
            sr = (sb0 / mb0) if mb0 > 0 else 0.0
            sc0_pct = (sc0 * 1000.0) / bar.volume if bar.volume > 0 else 0.0
            sb_5ago = max(0, sb0 - sc_5d)
            sc5_g_prod = ((sb0 - sb_5ago) / float(sb_5ago)) if sb_5ago > 0 else (1.0 if sb0 >= 200 else 0.0)
            sc5_g_arch = (sc_5d / max(c_arr[i - 5][6], 50)) if sc_5d > 0 else 0.0

            # 判斷 3.0 現行命中（優先 S 級）
            hit30 = None
            if is_120_first and ext60 <= 0.30 and (not blowoff_30) and inst0 > 0:
                if rs_pct >= 82 and turn_m >= 100 and bar.volume >= 800_000 and clv >= 0.72 and day_ret >= 0.03 and vr >= 1.5 and dry >= 0.90 and dtr0 <= 0.50:
                    hit30 = ("S", "STAGE2_120", 1.5)
                elif rs_pct >= 80 and turn_m >= 80 and clv >= 0.70 and day_ret >= 0.03 and vr >= 1.4 and dry >= 0.85 and dtr0 <= 0.52:
                    hit30 = ("A", "STAGE2_120", 2.0)
            if hit30 is None and rb_shape and ext60 <= 0.35 and (not blowoff_30) and inst0 > 0:
                if rs_pct >= 82 and turn_m >= 100 and bar.volume >= 800_000 and clv >= 0.72 and day_ret >= 0.03 and vr >= 1.4 and dtr0 <= 0.50:
                    hit30 = ("S", "RB25", 1.5)
                elif rs_pct >= 80 and turn_m >= 80 and clv >= 0.70 and day_ret >= 0.028 and vr >= 1.3 and dtr0 <= 0.52:
                    hit30 = ("A", "RB25", 2.0)
            if hit30 is None and dtr0 <= 0.55:
                q7_s = bar.close > prev5_c and vr >= 1.25 and inst_5d > 0 and sr >= 0.12 and sc_5d >= 150
                q7_a = bar.close > prev5_c and vr >= 1.25 and inst_5d > 0 and sr >= 0.08 and sc_5d >= 100
                q3_h = bar.close > prev20_c and inst0 > 0 and mc_5d <= 0 and ((sc0 >= 100 and sc0_pct >= 0.015) or (sc_5d >= 200 and sc5_g_prod >= 0.30))
                if q7_s:
                    hit30 = ("S", "Q7_SQUEEZE", 1.5)
                elif q3_h and rs_pct >= 82 and dtr0 <= 0.50:
                    hit30 = ("S", "Q3_MARGIN_SHORT", 1.5)
                elif q7_a:
                    hit30 = ("A", "Q7_SQUEEZE", 2.0)
                elif q3_h:
                    hit30 = ("A", "Q3_MARGIN_SHORT", 2.0)

            # 判斷 3.1 乾淨版命中
            hit31 = None
            if is_120_first and ext60 <= 0.30 and (not blowoff_31) and inst0 > 0:
                if rs_pct >= 82 and turn_m >= 100 and clv >= 0.72 and day_ret >= 0.03 and vr >= 1.4 and dry >= 0.90 and dtr0 <= 0.50:
                    hit31 = ("S", "STAGE2_120", 1.5)
                elif rs_pct >= 80 and turn_m >= 80 and clv >= 0.70 and day_ret >= 0.03 and vr >= 1.4 and dry >= 0.85 and dtr0 <= 0.52:
                    hit31 = ("A", "STAGE2_120", 2.0)
            if hit31 is None and rb_shape and ext60 <= 0.35 and (not blowoff_31) and inst0 > 0:
                if rs_pct >= 82 and turn_m >= 100 and bar.volume >= 800_000 and clv >= 0.72 and day_ret >= 0.03 and vr >= 1.4 and dry >= 0.90 and dtr0 <= 0.50:
                    hit31 = ("S", "RB25", 1.5)
                elif rs_pct >= 80 and turn_m >= 100 and bar.volume >= 800_000 and clv >= 0.72 and day_ret >= 0.025 and vr >= 1.4 and dry >= 0.85 and dtr0 <= 0.52:
                    hit31 = ("A", "RB25", 2.0)
            if hit31 is None and dtr0 <= 0.55 and ext60 <= 0.38:
                q7_s = bar.close > prev5_h and vr >= 1.25 and inst_5d > 0 and sr >= 0.12 and sc_5d >= 150
                q7_a = bar.close > prev5_h and vr >= 1.25 and inst_5d > 0 and sr >= 0.08 and sc_5d >= 100
                q3_h = brk20_first and inst0 > 0 and mc_5d <= 0 and ((sc0 >= 80 and sc0_pct >= 0.012) or (sc_5d >= 150 and sc5_g_arch >= 0.25))
                if q7_s:
                    hit31 = ("S", "Q7_SQUEEZE", 1.5)
                elif q3_h:
                    hit31 = ("S", "Q3_MARGIN_SHORT", 1.5)
                elif q7_a:
                    hit31 = ("A", "Q7_SQUEEZE", 2.0)

            if hit30 or hit31:
                sim_4c = run_exit("4core")
                atr_v = atr14_a[i] or (bar.close * 0.03)
                stop_dist = min(bar.close * 0.085, max(bar.close * 0.045, atr_v * 2.4))
                stop_px = round(bar.close - stop_dist, 2)
                pyr_px = round(bar.close * 1.12, 2)

                def mk_item(hit_t):
                    tier, eng, mg = hit_t
                    return {
                        "market": market, "stock_no": stock_no, "stock_name": name,
                        "label": f"{stock_no} {name}".strip(),
                        "engine": eng, "tier": tier, "tier_label": "💎 S級" if tier == "S" else "🚀 A級",
                        "signal_date": bar.date, "signal_close": round(bar.close, 2),
                        "entry_date": eb.date if eb else None,
                        "next_open": next_open, "next_gap_pct": next_gap_pct,
                        "min_gap_pct": -1.5, "max_gap_pct": mg,
                        "rs_pct": rs_pct, "ret_5d_pct": None,
                        "clv": round(clv, 2), "volume_ratio": round(vr, 2), "vma5_ratio": round(dry, 2),
                        "ext60_pct": round(ext60 * 100.0, 1),
                        "inst_net_lots": round(inst0 / 1000.0, 1), "daytrade_pct": round(dtr0 * 100.0, 1),
                        "breadth_ma20_pct": b20, "s10_billion": s10, "macro_bull": macro,
                        "init_stop_price": stop_px, "pyramid_trigger_price": pyr_px,
                        "entry_zone": f"{round(bar.close * 0.985, 2)}~{round(bar.close * (1 + mg / 100.0), 2)}",
                        "rank_score": rs_pct * 2.0 + vr * 4.0,
                        "sim_main": sim_4c,
                        "sim_trail": sim_4c,
                    }

                if hit30:
                    raw_v30.append(mk_item(hit30))
                if hit31:
                    raw_v31.append(mk_item(hit31))

    # 執行 5 個測項的完整 OOS 追蹤
    tracks = {
        "p3b_swing": {
            "id": "p3b_swing",
            "label": "P3b 急殺止跌法人承接（快打 +12%/-6%/15日）",
            "short_label": "P3b 快打版",
            "description": "免 0050 多頭限制，廣度<58%＋外投>-800億＋5日急殺≤-6%破10MA＋法人買超＋當沖≤50%。完整列出已平倉、持有中與所有被擋/未進場訊號。",
            "records": simulate_track(raw_p3b, oos_dates, is_p3b=True, p3b_mode="swing12", breadth_mode="block", require_macro=False),
        },
        "p3b_trail": {
            "id": "p3b_trail",
            "label": "P3b 急殺止跌法人承接（波段吊燈 3.5×ATR）",
            "short_label": "P3b 波段版",
            "description": "同 P3b 進場條件，出場改為 -7% 初損 ＋ +10% 保本 ＋ 3.5×ATR 移動停利，方便對照同一批急殺股用快打 vs 波段的出場差異。",
            "records": simulate_track(raw_p3b, oos_dates, is_p3b=True, p3b_mode="trail", breadth_mode="block", require_macro=False),
        },
        "v31_clean_a2": {
            "id": "v31_clean_a2",
            "label": "四核 3.1 乾淨版＋廣度禁新倉（A2）",
            "short_label": "四核 3.1 (A2)",
            "description": "修復 Q3 首破20高、RB25 量縮、Q7 破5日最高、嚴格60日天量，且 MA20%≥58% 暫停開新倉。含所有已平倉、持有中及被過熱/空頭/跳空擋掉之訊號。",
            "records": simulate_track(raw_v31, oos_dates, is_p3b=False, breadth_mode="block", require_macro=True),
        },
        "v31_clean_a4": {
            "id": "v31_clean_a4",
            "label": "四核 3.1 乾淨版＋過熱降半倉（A4）",
            "short_label": "四核 3.1 (A4)",
            "description": "同四核 3.1 乾淨選股，廣度≥58%時改為半倉(0.5x)不加碼。",
            "records": simulate_track(raw_v31, oos_dates, is_p3b=False, breadth_mode="half", require_macro=True),
        },
        "v30_current": {
            "id": "v30_current",
            "label": "四核 3.0 現行原版（S+A 級）",
            "short_label": "四核 3.0 原版",
            "description": "保留原線上 3.0 規則（廣度過熱僅警示、無首破20高/RB量縮），便於與 3.1 A2 逐檔對照。",
            "records": simulate_track(raw_v30, oos_dates, is_p3b=False, breadth_mode="warn", require_macro=True),
        },
    }

    for tid, tobj in tracks.items():
        tobj["summary"] = summarize_track_records(tobj["records"])
        s = tobj["summary"]
        print(
            f"  [{tid:13s}] 總訊號={s['total_signals']:3d} | 進場={s['entered_count']:2d} (持有={s['holding_count']}, 平倉={s['exited_count']}, 股勝={s['stock_win_pct']:4.1f}%, PF={s['pf']:4.2f}, 淨利={s['total_pnl']/10000:+5.1f}萬, 扣2={s['ex_top2_pnl']/10000:+5.1f}萬/PF{s['ex_top2_pf']:4.2f}) | 未進場={s['skipped_count']:3d} {s['skip_breakdown']}",
            flush=True,
        )

    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "period_start": OOS_START,
        "period_end": oos_dates[-1],
        "default_track": "p3b_swing",
        "tracks": tracks,
    }
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    size_kb = OUT_JSON.stat().st_size / 1024.0
    print(f"\nSaved -> {OUT_JSON} ({size_kb:.1f} KB) in {time.time()-t0:.1f}s", flush=True)


if __name__ == "__main__":
    main()
