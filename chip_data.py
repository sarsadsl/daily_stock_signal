#!/usr/bin/env python3
"""台股免費官方盤後籌碼自動同步與讀取模組。

資料來源（100% 官方免費免驗證碼）：
1. 上市三大法人買賣超：TWSE T86
2. 上市融資融券餘額：TWSE MI_MARGN
3. 上市每日當沖統計：TWSE TWTB4U
4. 上櫃三大法人買賣超：TPEX insti/dailyTrade
5. 上櫃融資融券餘額：TPEX margin/balance
6. 上櫃每日當沖統計：TPEX intraday/stat
7. 全市場集保大戶分級表（400張／1000張持股%）：TDCC OpenData (id=1-5)

輸出位置：
- data/chips/daily_{YYYY-MM-DD}.json：每日全市場精簡籌碼表
  結構：{ "TWSE:2330": [外資股, 投信股, 自營股, 融資增張, 融資餘張, 融券增張, 融券餘張, 當沖股] }
- data/chips/tdcc_latest.json：最新一週（及歷史週快照）集保大戶 400張/1000張持股比率
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import time
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
CHIPS_DIR = ROOT_DIR / "data" / "chips"
TDCC_LATEST_PATH = CHIPS_DIR / "tdcc_latest.json"
TDCC_HISTORY_DIR = CHIPS_DIR / "tdcc_weekly"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def _to_int(val: Any) -> int:
    if val is None:
        return 0
    s = str(val).replace(",", "").replace(" ", "").strip()
    if not s or s in ("--", "-", "N/A"):
        return 0
    try:
        return int(float(s))
    except ValueError:
        return 0


def _fetch_json(url: str, retries: int = 3, timeout: int = 15) -> dict[str, Any] | None:
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception:
            time.sleep(0.4 * (2 ** attempt))
    return None


def fetch_market_chips_for_date(date_str: str) -> dict[str, list[int]]:
    """抓取指定交易日全市場（上市＋上櫃）三大法人、融資融券與當沖資料。"""
    ymd = date_str.replace("-", "")
    y_m_d = date_str.replace("-", "/")
    out: dict[str, list[int]] = {}

    def ensure(key: str) -> list[int]:
        rec = out.get(key)
        if rec is None:
            rec = [0, 0, 0, 0, 0, 0, 0, 0]
            out[key] = rec
        return rec

    # 1. 上市三大法人 T86
    d_t86 = _fetch_json(f"https://www.twse.com.tw/rwd/zh/fund/T86?date={ymd}&selectType=ALLBUT0999&response=json")
    if d_t86 and d_t86.get("data"):
        for r in d_t86["data"]:
            if len(r) < 19:
                continue
            code = str(r[0]).strip()
            if code:
                rec = ensure(f"TWSE:{code}")
                rec[0] = _to_int(r[4]) + _to_int(r[7])
                rec[1] = _to_int(r[10])
                rec[2] = _to_int(r[11])

    # 2. 上市融資融券 MI_MARGN
    d_mg = _fetch_json(f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={ymd}&selectType=ALL&response=json")
    if d_mg and d_mg.get("tables") and len(d_mg["tables"]) >= 2:
        for r in d_mg["tables"][1].get("data") or []:
            if len(r) < 14:
                continue
            code = str(r[0]).strip()
            if code:
                rec = ensure(f"TWSE:{code}")
                m_prev, m_cur = _to_int(r[5]), _to_int(r[6])
                s_prev, s_cur = _to_int(r[11]), _to_int(r[12])
                rec[3] = m_cur - m_prev
                rec[4] = m_cur
                rec[5] = s_cur - s_prev
                rec[6] = s_cur

    # 3. 上市當沖 TWTB4U
    d_dt = _fetch_json(f"https://www.twse.com.tw/rwd/zh/dayTrading/TWTB4U?date={ymd}&response=json")
    if d_dt and d_dt.get("tables") and len(d_dt["tables"]) >= 2:
        for r in d_dt["tables"][-1].get("data") or []:
            if len(r) < 6:
                continue
            code = str(r[0]).strip()
            if code:
                ensure(f"TWSE:{code}")[7] = _to_int(r[3])

    # 4. 上櫃三大法人
    d_tp_in = _fetch_json(f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={y_m_d}&response=json")
    if d_tp_in and d_tp_in.get("tables"):
        for r in d_tp_in["tables"][0].get("data") or []:
            if len(r) < 24:
                continue
            code = str(r[0]).strip()
            if code:
                rec = ensure(f"TPEX:{code}")
                rec[0] = _to_int(r[10])
                rec[1] = _to_int(r[13])
                rec[2] = _to_int(r[22])

    # 5. 上櫃融資融券
    d_tp_mg = _fetch_json(f"https://www.tpex.org.tw/www/zh-tw/margin/balance?date={y_m_d}&response=json")
    if d_tp_mg and d_tp_mg.get("tables"):
        for r in d_tp_mg["tables"][0].get("data") or []:
            if len(r) < 16:
                continue
            code = str(r[0]).strip()
            if code:
                rec = ensure(f"TPEX:{code}")
                m_prev, m_cur = _to_int(r[2]), _to_int(r[6])
                s_prev, s_cur = _to_int(r[10]), _to_int(r[14])
                rec[3] = m_cur - m_prev
                rec[4] = m_cur
                rec[5] = s_cur - s_prev
                rec[6] = s_cur

    # 6. 上櫃當沖
    d_tp_dt = _fetch_json(f"https://www.tpex.org.tw/www/zh-tw/intraday/stat?type=Daily&date={y_m_d}&response=json")
    if d_tp_dt and d_tp_dt.get("tables") and len(d_tp_dt["tables"]) >= 2:
        for r in d_tp_dt["tables"][1].get("data") or []:
            if len(r) < 6:
                continue
            code = str(r[0]).strip()
            if code:
                ensure(f"TPEX:{code}")[7] = _to_int(r[3])

    return out


def sync_tdcc_weekly_latest(chips_dir: Path = CHIPS_DIR) -> dict[str, Any] | None:
    """從 TDCC 官方免費開放資料同步最新一週全市場 400張／1000張大戶持股比率並保留週快照。"""
    chips_dir.mkdir(parents=True, exist_ok=True)
    hist_dir = chips_dir / "tdcc_weekly"
    hist_dir.mkdir(parents=True, exist_ok=True)
    try:
        req = urllib.request.Request("https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5", headers=UA)
        raw = urllib.request.urlopen(req, timeout=20).read().decode("utf-8-sig", errors="ignore")
    except Exception as exc:
        print(f"[chip_data] TDCC 同步略過：{exc}", flush=True)
        return None

    by_code: dict[str, list[float]] = {}  # code -> [p400, p1000, holders]
    data_date = ""
    reader = csv.reader(io.StringIO(raw))
    next(reader, None)  # 略過表頭
    for row in reader:
        if len(row) < 6:
            continue
        dt_s = row[0].strip()
        code = row[1].strip()
        lvl = _to_int(row[2])
        holders = _to_int(row[3])
        try:
            pct = float(row[5].strip())
        except ValueError:
            pct = 0.0
        if not code:
            continue
        if dt_s and not data_date:
            data_date = dt_s
        rec = by_code.get(code)
        if rec is None:
            rec = [0.0, 0.0, 0]
            by_code[code] = rec
        if lvl in (12, 13, 14, 15):
            rec[0] = round(rec[0] + pct, 2)
        if lvl == 15:
            rec[1] = round(pct, 2)
        if lvl == 17:
            rec[2] = holders

    if not data_date or not by_code:
        return None

    payload = {"date": data_date, "stocks": by_code}
    (hist_dir / f"tdcc_{data_date}.json").write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")

    # 若有前一週快照，計算 400張大戶週增減
    weekly_files = sorted(hist_dir.glob("tdcc_*.json"))
    prev_stocks: dict[str, list[float]] = {}
    if len(weekly_files) >= 2:
        prev_payload = json.loads(weekly_files[-2].read_text(encoding="utf-8"))
        prev_stocks = prev_payload.get("stocks") or {}

    enriched: dict[str, list[float | None]] = {}
    for code, vals in by_code.items():
        prev = prev_stocks.get(code)
        chg_400 = round(vals[0] - float(prev[0]), 2) if prev else None
        enriched[code] = [vals[0], vals[1], vals[2], chg_400]

    latest_out = {"date": data_date, "stocks": enriched}
    (chips_dir / "tdcc_latest.json").write_text(json.dumps(latest_out, separators=(",", ":")), encoding="utf-8")
    return latest_out


def sync_recent_chips(target_date: str, days: int = 15, chips_dir: Path = CHIPS_DIR) -> dict[str, Any]:
    """補齊 target_date 往前最近 days 個工作日內缺少的每日全市場籌碼與最新 TDCC 集保大戶表。"""
    chips_dir.mkdir(parents=True, exist_ok=True)
    end_d = date.fromisoformat(target_date)
    synced: list[str] = []
    skipped: list[str] = []

    # 往回檢查最多 days*2 個日曆日，直到收集滿 days 個有效籌碼交易日
    cur = end_d
    found = 0
    for _ in range(days * 2 + 10):
        if found >= days:
            break
        if cur.weekday() < 5:
            d_str = cur.isoformat()
            fp = chips_dir / f"daily_{d_str}.json"
            if fp.exists() and fp.stat().st_size > 500:
                skipped.append(d_str)
                found += 1
            else:
                data = fetch_market_chips_for_date(d_str)
                if len(data) >= 100:
                    fp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
                    synced.append(d_str)
                    found += 1
        cur -= timedelta(days=1)

    tdcc = sync_tdcc_weekly_latest(chips_dir)
    return {
        "target_date": target_date,
        "synced_dates": synced,
        "existing_dates": len(skipped),
        "tdcc_date": tdcc.get("date") if tdcc else None,
    }


def load_chips_window(
    target_date: str,
    window_days: int = 20,
    chips_dir: Path = CHIPS_DIR,
) -> tuple[list[str], dict[str, dict[str, list[int]]], dict[str, Any]]:
    """讀取 <= target_date 最近 window_days 個有效交易日的籌碼資料與最新 TDCC 集保大戶表。

    回傳：(sorted_dates, {date_str: {"TWSE:2330": [f,t,d,mc,mb,sc,sb,dt]}}, tdcc_latest_dict)
    """
    if not chips_dir.exists():
        return [], {}, {}
    files = sorted(chips_dir.glob("daily_*.json"))
    selected_dates: list[str] = []
    by_date: dict[str, dict[str, list[int]]] = {}
    for fp in files:
        d_str = fp.stem.replace("daily_", "")
        if d_str <= target_date:
            selected_dates.append(d_str)
    selected_dates = selected_dates[-window_days:]
    for d_str in selected_dates:
        fp = chips_dir / f"daily_{d_str}.json"
        try:
            by_date[d_str] = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
    tdcc_fp = chips_dir / "tdcc_latest.json"
    tdcc_latest: dict[str, Any] = {}
    if tdcc_fp.exists():
        try:
            tdcc_latest = json.loads(tdcc_fp.read_text(encoding="utf-8"))
        except Exception:
            tdcc_latest = {}
    return selected_dates, by_date, tdcc_latest


def main() -> int:
    parser = argparse.ArgumentParser(description="同步台股免費官方三大法人、融資融券、當沖與集保大戶資料。")
    parser.add_argument("--as-of", default=date.today().isoformat(), help="目標基準日 YYYY-MM-DD")
    parser.add_argument("--days", type=int, default=15, help="確保往回補齊的交易日數（預設 15）")
    args = parser.parse_args()
    summary = sync_recent_chips(args.as_of, days=args.days)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
