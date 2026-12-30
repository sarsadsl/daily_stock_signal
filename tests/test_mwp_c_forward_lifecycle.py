from __future__ import annotations

import unittest
from unittest.mock import patch

import build_mwp_a_strategy_tracking as tracking
from run_market_backtest import Row


def make_series(
    stock_no: str,
    stock_name: str,
    dates: list[str],
    market: str = "TWSE",
) -> tracking.SeriesMap:
    rows = [
        Row(market, stock_no, stock_name, date, 97.0, 101.0, 96.0, 100.0, 100_000)
        for date in dates
    ]
    return {
        (market, stock_no): (
            rows,
            {},
            {row.date: index for index, row in enumerate(rows)},
        )
    }


def candidate(stock_no: str, stock_name: str, date: str, market: str) -> dict[str, object]:
    return {
        "market": market,
        "stock_no": stock_no,
        "stock_name": stock_name,
        "date": date,
        "signal_date": date,
        "close": 100.0,
        "strategy": "pullback",
        "reason": "test",
    }


class ForwardMotherLifecycleTests(unittest.TestCase):
    def assert_candidate_is_blocked(
        self,
        series: tracking.SeriesMap,
        target_date: str,
        records: list[dict[str, object]],
        expected_reason: str,
    ) -> None:
        stock_no = str(records[0]["stock_no"])
        stock_name = "台半" if stock_no == "5425" else "銘異"
        market = str(records[0]["market"])
        with (
            patch.object(tracking, "latest_pullback_matches", return_value=[candidate(stock_no, stock_name, target_date, market)]),
            patch.object(tracking, "ma20_slope5_pct", return_value=1.0),
        ):
            new_mothers, _, blocked = tracking.mother_candidate_rows(
                target_date,
                series,
                [],
                records,
            )

        self.assertEqual(new_mothers, [])
        self.assertEqual(len(blocked), 1)
        self.assertIn(expected_reason, str(blocked[0]["block_reason"]))

    def test_pending_mother_that_enters_today_blocks_a_duplicate_signal(self) -> None:
        """銘異：7/1 訊號在 7/2 進場，不能再建立 7/2 母單。"""
        series = make_series("3060", "銘異", ["2026-07-01", "2026-07-02", "2026-07-03"])
        records = [{
            "id": "TWSE:3060:2026-07-01:base",
            "unit_type": "base",
            "market": "TWSE",
            "stock_no": "3060",
            "signal_date": "2026-07-01",
            "status": "待次日開盤",
            "entry_limit_price": 100.0,
        }]

        self.assert_candidate_is_blocked(series, "2026-07-02", records, "formal buy cooldown")

    def test_exited_mother_still_enforces_same_stock_cooldown(self) -> None:
        """台半：同日停損的 7/13 母單，仍必須擋住當天的新訊號。"""
        series = make_series("5425", "台半", ["2026-07-08", "2026-07-13", "2026-07-14"], "TPEX")
        records = [{
            "id": "TPEX:5425:2026-07-08:base",
            "unit_type": "base",
            "market": "TPEX",
            "stock_no": "5425",
            "signal_date": "2026-07-08",
            "entry_date": "2026-07-13",
            "exit_date": "2026-07-13",
            "status": "已出場",
        }]

        self.assert_candidate_is_blocked(series, "2026-07-13", records, "formal buy cooldown")

    def test_existing_duplicate_mother_is_retired_without_deleting_the_audit_record(self) -> None:
        series = make_series("3060", "銘異", ["2026-07-01", "2026-07-02", "2026-07-03", "2026-07-14"])
        records: list[dict[str, object]] = [
            {
                "id": "TWSE:3060:2026-07-01:base",
                "unit_type": "base",
                "market": "TWSE",
                "stock_no": "3060",
                "signal_date": "2026-07-01",
                "entry_date": "2026-07-02",
                "status": "持有中",
                "unresolved": True,
            },
            {
                "id": "TWSE:3060:2026-07-02:base",
                "unit_type": "base",
                "market": "TWSE",
                "stock_no": "3060",
                "signal_date": "2026-07-02",
                "entry_date": "2026-07-03",
                "exit_date": "2026-07-14",
                "status": "已出場",
                "unresolved": False,
            },
        ]

        self.assertTrue(tracking.reconcile_duplicate_forward_mothers(records, series))
        self.assertEqual(records[1]["status"], tracking.FORWARD_DUPLICATE_STATUS)
        self.assertFalse(records[1]["unresolved"])
        self.assertIn("active formal mother", str(records[1]["lifecycle_filter_reject_reason"]))

    def test_update_forward_record_resolves_and_passes_non_empty_benchmark(self) -> None:
        """修正迴歸測試：update_forward_record 不可再傳入空 [], {} 給 first_confirmation_index。"""
        bench_rows = [
            Row("TWSE", "0050", "元大台灣50", "2026-07-01", 80.0, 80.5, 79.5, 80.0, 1_000_000),
            Row("TWSE", "0050", "元大台灣50", "2026-07-02", 80.0, 80.5, 79.5, 80.0, 1_000_000),
            Row("TWSE", "0050", "元大台灣50", "2026-07-03", 80.0, 80.5, 79.5, 80.0, 1_000_000),
            Row("TWSE", "0050", "元大台灣50", "2026-07-04", 80.0, 80.5, 79.5, 80.0, 1_000_000),
        ]
        bench_dates = {row.date: index for index, row in enumerate(bench_rows)}
        rows = [
            Row("TWSE", "2330", "台積電", "2026-07-01", 98.0, 100.0, 97.0, 99.0, 1_000_000),
            Row("TWSE", "2330", "台積電", "2026-07-02", 96.0, 99.0, 95.5, 98.0, 1_000_000),
            Row("TWSE", "2330", "台積電", "2026-07-03", 99.0, 105.0, 98.5, 104.0, 2_000_000),
            Row("TWSE", "2330", "台積電", "2026-07-04", 104.0, 106.0, 103.0, 105.0, 1_800_000),
        ]
        series = {
            ("TWSE", "2330"): (
                rows,
                {
                    "ma5": [98.0, 98.0, 100.0, 102.0],
                    "ma10": [97.0, 97.0, 98.0, 99.0],
                    "ma20": [96.0, 96.0, 97.0, 97.5],
                    "vol20": [1_000_000.0, 1_000_000.0, 1_000_000.0, 1_000_000.0],
                },
                {row.date: index for index, row in enumerate(rows)},
            )
        }
        record: dict[str, object] = {
            "id": "TWSE:2330:2026-07-01:base",
            "unit_type": "base",
            "market": "TWSE",
            "stock_no": "2330",
            "signal_date": "2026-07-01",
            "entry_date": "2026-07-02",
            "entry_price": 96.0,
            "status": "持有中",
            "unresolved": True,
        }
        captured_benchmarks: list[tuple[int, int]] = []
        orig_fn = tracking.pbv23.first_confirmation_index

        def spy_confirm(r, ind, s_idx, e_idx, b_rows, b_dates):
            captured_benchmarks.append((len(b_rows), len(b_dates)))
            return orig_fn(r, ind, s_idx, e_idx, b_rows, b_dates)

        with (
            patch.object(tracking, "load_benchmark_series", return_value=(bench_rows, bench_dates)),
            patch.object(tracking.pbv23, "first_confirmation_index", side_effect=spy_confirm),
        ):
            changed = tracking.update_forward_record(record, series)

        self.assertTrue(changed)
        self.assertEqual(captured_benchmarks, [(4, 4)])
        self.assertEqual(record.get("confirm_date"), "2026-07-03")
        self.assertIn("stronger_than_0050", str(record.get("confirm_reason")))
        self.assertIsNotNone(record.get("initial_structure_low"))

    def test_addon_and_exit_candidates_forward_loaded_benchmark(self) -> None:
        """加碼與出場雷達呼叫時也必須傳入載入的 0050 benchmark。"""
        dates = [f"2026-07-{day:02d}" for day in range(1, 17)]
        series = make_series("2330", "台積電", dates)
        rows, indicators, _ = series[("TWSE", "2330")]
        indicators["ma20"] = [99.0] * len(rows)
        bench_rows = [
            Row("TWSE", "0050", "元大台灣50", d, 80.0, 80.5, 79.5, 80.0, 1_000_000)
            for d in dates
        ]
        bench_dates = {row.date: index for index, row in enumerate(bench_rows)}
        pkg = {
            "market": "TWSE",
            "stock_no": "2330",
            "stock_name": "台積電",
            "signal_date": "2026-07-01",
            "entry_date": "2026-07-02",
            "entry_price": 97.0,
            "unit_type": "base",
            "addon_count": 0,
            "same_stock_buy_signal_entry_dates": [],
            "unresolved": True,
        }
        seen_confirm: list[int] = []
        seen_first: list[int] = []

        def spy_reason(*args):
            seen_confirm.append(len(args[5]))
            return None

        def spy_first(*args):
            seen_first.append(len(args[4]))
            return (None, None)

        with (
            patch.object(tracking, "load_benchmark_series", return_value=(bench_rows, bench_dates)),
            patch.object(tracking, "retest_ok", return_value=True),
            patch.object(tracking.pbv23, "confirmation_reason", side_effect=spy_reason),
            patch.object(tracking.pbv23, "first_confirmation_index", side_effect=spy_first),
        ):
            tracking.addon_candidate_for_package(pkg, series, "2026-07-16")
            tracking.exit_candidate_for_unit(pkg, series, "2026-07-16")

        self.assertTrue(all(count == len(dates) for count in seen_confirm) and len(seen_confirm) >= 1)
        self.assertEqual(seen_first, [len(dates)])

    def test_market_regime_gate_blocks_new_mothers_when_bearish(self) -> None:
        """大盤牛熊總開關關閉時，回檔訊號應轉入觀察名單而非建立新母單。"""
        series = make_series("2330", "台積電", ["2026-12-24", "2026-12-28"])
        bear_regime = {
            "as_of_date": "2026-12-28",
            "state": "STRICT_BEAR",
            "label": "空頭逆風（總開關關閉）",
            "gate_open": False,
        }
        with (
            patch.object(tracking, "latest_pullback_matches", return_value=[candidate("2330", "台積電", "2026-12-28", "TWSE")]),
            patch.object(tracking, "ma20_slope5_pct", return_value=1.0),
        ):
            new_mothers, watchlist, _blocked = tracking.mother_candidate_rows(
                "2026-12-28",
                series,
                [],
                [],
                regime=bear_regime,
            )

        self.assertEqual(new_mothers, [])
        self.assertEqual(len(watchlist), 1)
        self.assertTrue(any("大盤體制防禦" in str(msg) for msg in watchlist[0]["failed_checks"]))

    def test_apply_breakeven_lock_protects_confirmed_winner(self) -> None:
        """取得確認且浮盈達 +15% 後跌破保本線時，應在 +0.8% 觸發保本出場而非抱回 -7%。"""
        rows = [
            Row("TWSE", "2330", "台積電", "2026-07-01", 100.0, 101.0, 99.0, 100.0, 1_000_000),
            Row("TWSE", "2330", "台積電", "2026-07-02", 100.0, 105.0, 99.0, 104.0, 1_000_000),
            Row("TWSE", "2330", "台積電", "2026-07-03", 104.0, 118.0, 104.0, 116.0, 1_500_000),
            Row("TWSE", "2330", "台積電", "2026-07-04", 105.0, 106.0, 99.0, 99.5, 1_200_000),
        ]
        base_res = {
            "exit_date": "2026-07-10",
            "exit_price": 93.0,
            "holding_days": 8,
            "return_pct": -7.0,
            "pnl": -7_000,
            "exit_reason": "base_hard_stop7",
            "unresolved": False,
        }
        res = tracking.apply_breakeven_lock(rows[1], rows, entry_index=1, confirm_index=2, base_exit_data=base_res)
        self.assertFalse(res["unresolved"])
        self.assertEqual(res["exit_reason"], "base_breakeven_lock")
        self.assertAlmostEqual(res["return_pct"], 0.8)

    def test_regime_engine_radar_detects_stage2_120_breakout_with_atr_stop(self) -> None:
        """Stage-2 120日強攻大起漲 2.0 應能檢出強勢主流突破、計算 ATR 止損並輸出 ±1.5% 不追高開盤區間。"""
        from datetime import date, timedelta
        from run_market_backtest import prepare

        start = date(2026, 1, 1)
        dates = [(start + timedelta(days=i)).isoformat() for i in range(135)]
        # 建立穩步上揚底座並在最後一日首度強攻突破 120 日收盤新高（前一日不破 120 日高）
        strong_rows = []
        for i, d in enumerate(dates):
            if i < 120:
                c = 80.0 + i * 0.20
                strong_rows.append(Row("TWSE", "2330", "台積電", d, c - 0.5, c + 1.0, c - 1.0, c, 2_000_000))
            elif i < 134:
                # 在 120 日高點下方狹幅整理，讓最後一日成為首度突破 120 日收盤新高
                c = 102.5 + (i - 120) * 0.08
                strong_rows.append(Row("TWSE", "2330", "台積電", d, c - 0.3, c + 0.6, c - 0.6, c, 1_800_000))
            else:
                prev_c = strong_rows[-1].close
                c = round(prev_c * 1.06, 2)
                strong_rows.append(Row("TWSE", "2330", "台積電", d, prev_c + 0.5, c + 0.2, prev_c, c, 5_000_000))

        series: tracking.SeriesMap = {
            ("TWSE", "2330"): (strong_rows, prepare(strong_rows), {r.date: i for i, r in enumerate(strong_rows)}),
        }
        for k in range(1, 10):
            code = f"110{k}"
            flat = [Row("TWSE", code, f"平盤{k}", d, 50.0, 50.5, 49.5, 50.0, 1_000_000) for d in dates]
            series[("TWSE", code)] = (flat, prepare(flat), {r.date: i for i, r in enumerate(flat)})

        regime = {"as_of_date": dates[-1], "close": 100.0, "ma20": 98.0, "ma60": 95.0, "gate_open": True}
        radar = tracking.build_regime_engine_radar(series, dates[-1], regime)
        self.assertTrue(radar["macro_bull_gate_open"])
        self.assertTrue(radar["dual_engine_gate_open"])
        self.assertLess(radar["market_breadth_ma20_pct"], 58.0)
        self.assertEqual(len(radar["stage2_breakout_candidates"]), 1)
        cand = radar["stage2_breakout_candidates"][0]
        self.assertEqual(cand["stock_no"], "2330")
        self.assertGreaterEqual(cand["rs_pct"], 90.0)
        self.assertGreaterEqual(cand["clv"], 0.72)
        self.assertLess(cand["init_stop_price"], cand["close"])
        self.assertIn(str(round(cand["close"] * 1.015, 2)), cand["entry_zone"])

    def test_regime_engine_radar_detects_pullback_rebreakout_rb25(self) -> None:
        """高檔回測守支撐→再突破續攻 RB25 應能檢出回測季線上方後帶量再破 25 日新高的領頭羊。"""
        from datetime import date, timedelta
        from run_market_backtest import prepare

        start = date(2026, 1, 1)
        dates = [(start + timedelta(days=i)).isoformat() for i in range(140)]
        rb_rows = []
        for i, d in enumerate(dates):
            if i < 115:
                # 先走一段主升段，且第 80 天曾留一個更高前高 135 使今日不是 120 日首破
                c = 70.0 + i * 0.42
                if i == 80:
                    c = 135.0
                rb_rows.append(Row("TWSE", "2454", "聯發科", d, c - 0.5, c + 1.0, c - 1.0, c, 2_000_000))
            elif i < 122:
                # 區間波段高點約 126
                c = 120.0 + (i - 115) * 1.0
                rb_rows.append(Row("TWSE", "2454", "聯發科", d, c - 0.5, c + 1.0, c - 0.8, c, 2_200_000))
            elif i < 139:
                # 高檔回測約 -9%（低點 ~115 仍守住季線 MA60）後逐步築底回升至 124
                offset = i - 122
                c = 115.5 + offset * 0.52
                rb_rows.append(Row("TWSE", "2454", "聯發科", d, c - 0.4, c + 0.6, c - 0.7, c, 1_500_000))
            else:
                # 最後一日實體長紅帶量再破 25 日收盤新高（>126 但 <135，純 RB25 續攻）
                prev_c = rb_rows[-1].close
                c = round(prev_c * 1.045, 2)
                rb_rows.append(Row("TWSE", "2454", "聯發科", d, prev_c + 0.4, c + 0.2, prev_c, c, 4_200_000))

        series: tracking.SeriesMap = {
            ("TWSE", "2454"): (rb_rows, prepare(rb_rows), {r.date: i for i, r in enumerate(rb_rows)}),
        }
        for k in range(1, 10):
            code = f"120{k}"
            flat = [Row("TWSE", code, f"平盤{k}", d, 50.0, 50.5, 49.5, 50.0, 1_000_000) for d in dates]
            series[("TWSE", code)] = (flat, prepare(flat), {r.date: i for i, r in enumerate(flat)})

        regime = {"as_of_date": dates[-1], "close": 100.0, "ma20": 98.0, "ma60": 95.0, "gate_open": True}
        radar = tracking.build_regime_engine_radar(series, dates[-1], regime)
        self.assertEqual(len(radar["rebreakout_candidates"]), 1)
        cand = radar["rebreakout_candidates"][0]
        self.assertEqual(cand["stock_no"], "2454")
        self.assertGreaterEqual(cand["pullback_pct"], 5.0)
        self.assertGreaterEqual(cand["clv"], 0.72)


if __name__ == "__main__":
    unittest.main()
