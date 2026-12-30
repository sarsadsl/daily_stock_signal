"""純做多四核籌碼雷達 3.0 與官方籌碼讀取模組離線單元測試。"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import build_mwp_a_strategy_tracking as tracking
import chip_data
from run_market_backtest import Row, prepare


def _make_dates(count: int = 140) -> list[str]:
    start = date(2026, 1, 1)
    return [(start + timedelta(days=i)).isoformat() for i in range(count)]


def _make_stage2_rows(code: str, name: str, dates: list[str], ret_pct: float = 0.06, vol: int = 5_000_000) -> list[Row]:
    rows: list[Row] = []
    for i, d in enumerate(dates):
        if i < 120:
            c = 80.0 + i * 0.20
            rows.append(Row("TWSE", code, name, d, c - 0.5, c + 1.0, c - 1.0, c, 2_000_000))
        elif i < len(dates) - 1:
            c = 102.5 + (i - 120) * 0.08
            rows.append(Row("TWSE", code, name, d, c - 0.3, c + 0.6, c - 0.6, c, 1_800_000))
        else:
            prev_c = rows[-1].close
            c = round(prev_c * (1.0 + ret_pct), 2)
            rows.append(Row("TWSE", code, name, d, prev_c + 0.5, c + 0.2, prev_c, c, vol))
    return rows


def _make_flat_universe(dates: list[str], count: int = 15) -> tracking.SeriesMap:
    series: tracking.SeriesMap = {}
    for k in range(1, count + 1):
        code = f"11{k:02d}"
        flat = [Row("TWSE", code, f"平盤{k}", d, 50.0, 50.5, 49.5, 50.0, 1_000_000) for d in dates]
        series[("TWSE", code)] = (flat, prepare(flat), {r.date: i for i, r in enumerate(flat)})
    return series


class ChipDataAndRadarV3Tests(unittest.TestCase):
    def test_load_chips_window_reads_daily_and_tdcc_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp)
            (cdir / "daily_2026-12-28.json").write_text(
                json.dumps({"TWSE:2330": [1_000_000, 500_000, 0, -100, 5000, 50, 800, 1_200_000]}),
                encoding="utf-8",
            )
            (cdir / "daily_2026-12-29.json").write_text(
                json.dumps({"TWSE:2330": [2_000_000, 300_000, 100_000, -50, 4950, 120, 920, 1_500_000]}),
                encoding="utf-8",
            )
            (cdir / "tdcc_latest.json").write_text(
                json.dumps({"date": "20261224", "stocks": {"2330": [85.2, 80.1, 1500000, 0.35]}}),
                encoding="utf-8",
            )
            dates, by_date, tdcc = chip_data.load_chips_window("2026-12-29", window_days=10, chips_dir=cdir)
            self.assertEqual(dates, ["2026-12-28", "2026-12-29"])
            self.assertEqual(by_date["2026-12-29"]["TWSE:2330"][0], 2_000_000)
            self.assertEqual(tdcc["date"], "20261224")
            self.assertAlmostEqual(tdcc["stocks"]["2330"][0], 85.2)

    def test_radar_v3_tiering_daytrade_and_inst_filters(self) -> None:
        """驗證 S 級精銳、當沖過熱過濾、法人賣超淘汰、金字塔加碼價與 TDCC 大戶欄位。"""
        dates = _make_dates(135)
        target_date = dates[-1]
        series = _make_flat_universe(dates, count=15)

        # 2330: 法人買超 + 低當沖 (25%) -> 應入選 💎 S 級精銳
        r_s = _make_stage2_rows("2330", "台積電", dates, ret_pct=0.06, vol=5_000_000)
        series[("TWSE", "2330")] = (r_s, prepare(r_s), {r.date: i for i, r in enumerate(r_s)})

        # 2317: 技術相同但當沖過熱 (65%) -> 應被淘汰
        r_dt = _make_stage2_rows("2317", "鴻海", dates, ret_pct=0.06, vol=5_000_000)
        series[("TWSE", "2317")] = (r_dt, prepare(r_dt), {r.date: i for i, r in enumerate(r_dt)})

        # 2308: 技術相同但三大法人賣超 -> 應被淘汰
        r_sell = _make_stage2_rows("2308", "台達電", dates, ret_pct=0.06, vol=5_000_000)
        series[("TWSE", "2308")] = (r_sell, prepare(r_sell), {r.date: i for i, r in enumerate(r_sell)})

        chips_by_date = {
            target_date: {
                "TWSE:2330": [1_500_000, 300_000, 0, -50, 2000, 20, 100, 1_250_000],   # 法人+1800張、當沖25%
                "TWSE:2317": [1_000_000, 200_000, 0, 0, 2000, 0, 100, 3_250_000],      # 當沖65% -> 淘汰
                "TWSE:2308": [-900_000, -100_000, 0, 0, 2000, 0, 100, 1_000_000],      # 法人賣超 -> 淘汰
            }
        }
        tdcc_latest = {"date": "20261224", "stocks": {"2330": [76.5, 70.2, 1200000, 0.85]}}
        regime = {"as_of_date": target_date, "close": 100.0, "ma20": 98.0, "ma60": 95.0, "gate_open": True}

        radar = tracking.build_regime_engine_radar(
            series, target_date, regime, chips_window=([target_date], chips_by_date, tdcc_latest),
        )
        self.assertTrue(radar["chip_data_available"])
        self.assertTrue(radar["market_chip_flow"]["available"])
        self.assertEqual(len(radar["stage2_breakout_candidates"]), 1)
        cand = radar["stage2_breakout_candidates"][0]
        self.assertEqual(cand["stock_no"], "2330")
        self.assertEqual(cand["tier"], "S")
        self.assertEqual(cand["tier_label"], "💎 S級精銳")
        self.assertAlmostEqual(cand["inst_net_lots"], 1800.0)
        self.assertAlmostEqual(cand["daytrade_pct"], 25.0)
        self.assertAlmostEqual(cand["tdcc_400_pct"], 76.5)
        self.assertAlmostEqual(cand["tdcc_400_chg"], 0.85)
        self.assertAlmostEqual(cand["pyramid_trigger_price"], round(cand["close"] * 1.12, 2))
        self.assertIn("2330", cand["broker_url"])

    def test_radar_v3_detects_q7_short_squeeze_and_outflow_gate(self) -> None:
        """驗證 Q7 高券資比融券軋空檢出，以及全市場外投撤退 ≤ -800 億時關閉總開關。"""
        dates = _make_dates(135)
        target_date = dates[-1]
        series = _make_flat_universe(dates, count=15)

        r_sq = _make_stage2_rows("3017", "奇鋐", dates, ret_pct=0.04, vol=3_500_000)
        series[("TWSE", "3017")] = (r_sq, prepare(r_sq), {r.date: i for i, r in enumerate(r_sq)})

        # 建立 5 日融券大增 + 高券資比 18% + 法人買超，另用平盤股製造全市場外投賣超 -900 億
        chips_dates = dates[-5:]
        chips_by_date: dict[str, dict[str, list[int]]] = {}
        for i, d in enumerate(chips_dates):
            day_map: dict[str, list[int]] = {
                "TWSE:3017": [400_000, 100_000, 0, -20, 2000, 40, 200 + i * 40, 900_000],
            }
            if i == len(chips_dates) - 1:
                # 1101 收盤 50 元，賣超 18 億股 = -900 億
                day_map["TWSE:1101"] = [-1_800_000_000, 0, 0, 0, 1000, 0, 0, 0]
            chips_by_date[d] = day_map

        regime = {"as_of_date": target_date, "close": 100.0, "ma20": 98.0, "ma60": 95.0, "gate_open": True}
        radar = tracking.build_regime_engine_radar(
            series, target_date, regime, chips_window=(chips_dates, chips_by_date, {}),
        )
        # 驗證 Q7 高券資比軋空檢出（券資比 360/2000 = 18%, 5日融券增 +200 張）
        self.assertEqual(len(radar["squeeze_candidates"]), 1)
        sq = radar["squeeze_candidates"][0]
        self.assertEqual(sq["stock_no"], "3017")
        self.assertEqual(sq["tier"], "S")
        self.assertEqual(sq["engine"], "Q7_SQUEEZE")
        self.assertGreaterEqual(sq["short_ratio_pct"], 12.0)
        self.assertGreaterEqual(sq["short_5d_chg"], 150)

        # 驗證外投撤退警戒總開關自動關閉
        self.assertLessEqual(radar["market_chip_flow"]["net_10d_billion"], -800.0)
        self.assertFalse(radar["s_tier_gate_open"])
        self.assertFalse(radar["a_tier_gate_open"])
        self.assertFalse(radar["dual_engine_gate_open"])


if __name__ == "__main__":
    unittest.main()
