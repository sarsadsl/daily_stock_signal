from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from benchmark_data import continuous_benchmark_closes, load_benchmark_series, sync_benchmark_row
from dashboard_server import sync_daily_market_data, sync_market_data
from run_market_backtest import Row


class DailyMarketSyncTests(unittest.TestCase):
    def test_required_target_date_rejects_fallback_data(self) -> None:
        with patch("dashboard_server.load_symbols", return_value=[]), patch(
            "dashboard_server.fetch_latest_daily_rows",
            return_value=(date(2026, 7, 29), {"twse": {}, "tpex": {}}),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "Market data for 2026-07-30 has not been published; latest available is 2026-07-29",
            ):
                sync_daily_market_data(
                    ["twse", "tpex"],
                    target_date=date(2026, 7, 30),
                    require_target_date=True,
                )

    def test_required_target_date_propagates_sync_failure(self) -> None:
        with patch(
            "dashboard_server.sync_daily_market_data",
            side_effect=RuntimeError("upstream data unavailable"),
        ):
            with self.assertRaisesRegex(RuntimeError, "upstream data unavailable"):
                sync_market_data(
                    ["twse", "tpex"],
                    limit=None,
                    target_date=date(2026, 7, 30),
                    require_target_date=True,
                )

    def test_sync_daily_market_data_persists_0050_benchmark_row(self) -> None:
        daily_0050 = {
            "market": "twse",
            "stock_no": "0050",
            "stock_name": "元大台灣50",
            "date": "2026-07-30",
            "roc_date": "115/07/30",
            "volume_shares": 50000000,
            "turnover_twd": 4500000000,
            "open": "90.00",
            "high": "91.00",
            "low": "89.50",
            "close": "90.80",
            "change": "+0.80",
            "transactions": 40000,
        }
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with (
                patch("dashboard_server.load_symbols", return_value=[]),
                patch(
                    "dashboard_server.fetch_latest_daily_rows",
                    return_value=(date(2026, 7, 30), {"twse": {"0050": daily_0050}, "tpex": {}}),
                ),
                patch("dashboard_server.write_reports"),
                patch("dashboard_server.load_benchmark_series", return_value=([daily_0050] * 70, {})),
                patch(
                    "dashboard_server.sync_benchmark_row",
                    side_effect=lambda row, target_date: sync_benchmark_row(row, target_date, data_dir=data_dir),
                ),
            ):
                ok = sync_daily_market_data(["twse", "tpex"], target_date=date(2026, 7, 30))
            self.assertTrue(ok)
            rows, dates = load_benchmark_series(data_dir=data_dir)
            self.assertEqual(len(rows), 1)
            self.assertIn("2026-07-30", dates)
            self.assertAlmostEqual(rows[0].close, 90.80)

    def test_continuous_benchmark_closes_adjusts_one_for_four_split(self) -> None:
        rows = [
            Row("TWSE", "0050", "元大台灣50", "2025-06-10", 184.9, 188.9, 184.9, 188.65, 31_483_080),
            Row("TWSE", "0050", "元大台灣50", "2025-06-18", 47.50, 47.72, 47.14, 47.57, 252_639_825),
            Row("TWSE", "0050", "元大台灣50", "2025-06-19", 47.50, 47.55, 47.02, 47.10, 173_652_638),
        ]
        adjusted = continuous_benchmark_closes(rows)
        self.assertAlmostEqual(adjusted[0], 188.65 / 4.0, places=3)
        self.assertAlmostEqual(adjusted[1], 47.57, places=3)
        self.assertAlmostEqual(adjusted[2], 47.10, places=3)


if __name__ == "__main__":
    unittest.main()
