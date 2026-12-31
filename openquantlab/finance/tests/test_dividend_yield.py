"""Tests for the trailing-12-month dividend yield map used by the strategy tables.

The yield is cash dividends per share in the trailing year divided by the latest close, stored
as a percent NUMBER (3.0 means 3.00%) so the strategy tables stay filterable and numerically
sortable; anything missing is simply absent, and the percent_signed column format renders "x.xx%"
or "-" at display time. These use synthetic snapshot/actions files so the math is checked
without live data.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from finance.dashreport.data_loader import ReportDataLoader


class DividendYieldMapTest(TestCase):
    def _write(self, root: Path, name: str, text: str):
        (root / name).write_text(text, encoding="utf-8")

    def test_ttm_window_latest_close_and_exclusions(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Snapshot dated 20260601 -> trailing window is 2025-06-01 .. 2026-06-01.
            self._write(root, "stock_20260601.csv", "symbol,name,close\nAAA,X,100.0\nBBB,Y,50.0\nCCC,Z,\n")
            self._write(root, "actions.csv", "symbol,date,dividend,split_ratio\n"
                "AAA,2026-01-15,2.0,1.0\n"     # in window -> counts
                "AAA,2026-04-20,1.0,1.0\n"     # in window -> counts (sum 3.0 / 100 = 3.00%)
                "AAA,2024-12-31,5.0,1.0\n"     # out of window -> ignored
                "BBB,2026-03-01,1.0,1.0\n"     # 1.0 / 50 = 2.00%
                "CCC,2026-03-01,1.0,1.0\n"     # no/blank close -> absent
                "DDD,2026-03-01,1.0,1.0\n"     # not in snapshot -> absent
            )
            yields = ReportDataLoader._compute_dividend_yield_map(root / "actions.csv", root / "stock_20260601.csv")
            self.assertEqual(yields.get("AAA"), 3.0)   # 3.0 per share / 100.0 close, in percent
            self.assertEqual(yields.get("BBB"), 2.0)
            self.assertNotIn("CCC", yields)   # missing price
            self.assertNotIn("DDD", yields)   # missing price

    def test_no_dividends_returns_empty(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "stock_20260601.csv", "symbol,close\nAAA,100.0\n")
            self._write(root, "actions.csv", "symbol,date,dividend,split_ratio\n")
            self.assertEqual(ReportDataLoader._compute_dividend_yield_map(root / "actions.csv", root / "stock_20260601.csv"), {})

    def test_missing_files_degrade_to_empty(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(ReportDataLoader._compute_dividend_yield_map(root / "nope.csv", root / "nope2.csv"), {})

    def test_latest_snapshot_path_picks_max_date(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "stock_20260101.csv", "symbol,close\nA,1\n")
            self._write(root, "stock_20260615.csv", "symbol,close\nA,1\n")
            self._write(root, "stock_20250101.csv", "symbol,close\nA,1\n")
            self._write(root, "cn_stock_actions_history.csv", "symbol,date,dividend\n")
            latest = ReportDataLoader._latest_snapshot_path(root)
            self.assertEqual(latest.name, "stock_20260615.csv")

    def test_base_market_mapping(self):
        self.assertEqual(ReportDataLoader._base_market("cn_dynamic"), "cn")
        self.assertEqual(ReportDataLoader._base_market("us_special"), "us")
        self.assertEqual(ReportDataLoader._base_market("cn"), "cn")
