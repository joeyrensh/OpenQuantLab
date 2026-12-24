import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from dash import Dash
import pandas as pd

from finance.dashreport import backtest_tasks
from finance.dashreport.chat_state import ChatState
from finance.dashreport.pages import backtest_page


class BacktestKlineTest(TestCase):
    def test_valuation_uses_backtest_snapshot_outside_trade_window(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            stock_dir = root / "usstockinfo"
            stock_dir.mkdir()
            header = "symbol,name,total_value,pe,close\n"
            (stock_dir / "stock_20261120.csv").write_text(
                header + "CRCT,Cricut Inc.,2200000000,23,6\n", encoding="utf-8",
            )
            (stock_dir / "stock_20261123.csv").write_text(
                header + "CRCT,Cricut Inc.,9900000000,99,7\n", encoding="utf-8",
            )
            (stock_dir / "us_backtest_trade_logs.csv").write_text(
                "1,CRCT,2026-03-20,buy,5,100,多头排列\n", encoding="utf-8",
            )
            history = pd.DataFrame({
                "symbol": "CRCT", "datetime": ["2026-03-20", "2026-11-19", "2026-11-20", "2026-11-23"],
                "open": 5, "high": 6, "low": 4, "close": 5.5, "volume": 100,
            })
            callbacks = {}

            def register(output, *_args, **_kwargs):
                def capture(callback):
                    if getattr(output, "component_id", None) == "backtest-kline-charts":
                        callbacks["kline"] = callback
                    return callback
                return capture

            with (
                patch("finance.utility.fileinfo.FINANCE_ROOT", root),
                patch.object(backtest_page, "FINANCE_ROOT", root),
                patch.object(backtest_page, "run_bt", return_value=(None, 0, 0)),
                patch.object(backtest_page, "load_hist", return_value=[history]),
                patch.object(backtest_page.ToolKit, "get_config", side_effect=lambda _key, *, default: default),
                patch.object(backtest_page, "callback", side_effect=register),
            ):
                result = backtest_page.run_bt_task(["CRCT"], "20261120", "us")
                self.assertEqual(result["stock_valuations"], {"CRCT": {"total_value": 22.0, "pe": 23.0}})
                self.assertEqual(result["tr"][0]["total_value"], 22.0)
                backtest_page.BacktestPage(Dash(__name__))
                for saved_result in (result, {key: value for key, value in result.items() if key != "stock_valuations"}):
                    for width, show_buy in ((1440, True), (390, False)):
                        with self.subTest(width=width, embedded="stock_valuations" in saved_result):
                            chart = callbacks["kline"](saved_result, "light", width).children[0].children.figure
                            legend = next(trace.name for trace in chart.data if trace.type == "bar")
                            self.assertEqual(legend, "(Cap: 22 | PE: 23)")
                            self.assertEqual(any(trace.text == "B" for trace in chart.data if trace.type == "scatter"),
                                             show_buy)


class BacktestAccountCapacityTest(TestCase):
    """Backtest admission follows the account, not the browser, device or tab."""

    LIMITS = {
        "per_account_concurrency": 2,
        "global_concurrency": 6,
        "global_backtest_concurrency": 4,
        "cron_concurrency": 1,
    }

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        fake_psutil = SimpleNamespace(
            Process=lambda pid: SimpleNamespace(create_time=lambda: 1.0, status=lambda: "running"),
            STATUS_ZOMBIE="zombie",
            # _process_is_running guards with these exception types as well.
            NoSuchProcess=LookupError,
            AccessDenied=PermissionError,
        )
        for started in (
            patch.dict(os.environ, {"OPENQUANT_DASH_AUTH_DB": str(root / "auth.sqlite3")}),
            patch.object(backtest_tasks, "_TASK_DIR", root / "tasks"),
            patch.object(backtest_tasks, "_DB", root / "tasks" / "tasks.sqlite3"),
            patch.object(backtest_tasks, "get_task_limits", return_value=dict(self.LIMITS)),
            patch.object(backtest_tasks, "psutil", fake_psutil),
            patch.object(
                backtest_tasks.subprocess, "Popen",
                return_value=SimpleNamespace(pid=424242, wait=lambda: 0),
            ),
        ):
            started.start()
            self.addCleanup(started.stop)

    def limits(self, **overrides):
        # The two ceilings must be varied independently, otherwise a pool refusal
        # hides an account refusal and the test proves nothing.
        backtest_tasks.get_task_limits.return_value = {**self.LIMITS, **overrides}

    def submit(self, account, tab):
        return backtest_tasks.start_backtest_task(["CRCT"], "20261120", "us", account=account, tab_id=tab)

    def test_account_ceiling_is_independent_per_account(self):
        self.limits(per_account_concurrency=2, global_backtest_concurrency=4)
        self.assertIsNotNone(self.submit("acct-a", "tab-1"))
        self.assertIsNotNone(self.submit("acct-a", "tab-2"))
        self.assertIsNone(self.submit("acct-a", "tab-3"))
        # A saturated account must not consume another account's capacity.
        self.assertIsNotNone(self.submit("acct-b", "tab-1"))
        detail = backtest_tasks.backtest_capacity_detail("acct-a")
        self.assertEqual((detail["account_active"], detail["pool_active"]), (2, 3))

    def test_refused_submission_releases_the_reservation(self):
        self.limits(per_account_concurrency=1, global_backtest_concurrency=4)
        self.assertIsNotNone(self.submit("acct-a", "tab-1"))
        for attempt in range(3):
            self.assertIsNone(self.submit("acct-a", f"tab-{attempt + 2}"))
        detail = backtest_tasks.backtest_capacity_detail("acct-a")
        self.assertEqual(detail["account_active"], 1)
        self.assertEqual([item["kind"] for item in detail["tasks"]], ["backtest"])

    def test_pool_ceiling_releases_the_account_slot_of_a_refused_run(self):
        self.limits(per_account_concurrency=4, global_backtest_concurrency=2)
        self.assertIsNotNone(self.submit("acct-a", "tab-1"))
        self.assertIsNotNone(self.submit("acct-b", "tab-1"))
        self.assertIsNone(self.submit("acct-c", "tab-1"))
        self.assertEqual(backtest_tasks.backtest_capacity_detail("acct-c")["account_active"], 0)

    def test_same_tab_cannot_stack_runs(self):
        self.limits(per_account_concurrency=4, global_backtest_concurrency=4)
        self.assertIsNotNone(self.submit("acct-a", "tab-1"))
        self.assertIsNone(self.submit("acct-a", "tab-1"))
        self.assertEqual(backtest_tasks.backtest_capacity_detail("acct-a")["account_active"], 1)

    def test_releasing_a_finished_run_frees_the_account_slot(self):
        self.limits(per_account_concurrency=1, global_backtest_concurrency=4)
        first = self.submit("acct-a", "tab-1")
        self.assertIsNotNone(first)
        self.assertIsNone(self.submit("acct-a", "tab-2"))
        self.assertTrue(ChatState().release_task(first))
        self.assertIsNotNone(self.submit("acct-a", "tab-3"))

    def test_two_accounts_may_reuse_the_same_tab_identifier(self):
        # A tab id only blocks the runs of the account that owns it, so two accounts
        # that happen to send the same id never queue behind each other.
        self.limits(per_account_concurrency=4, global_backtest_concurrency=4)
        self.assertIsNotNone(self.submit("acct-a", "tab-1"))
        self.assertIsNotNone(self.submit("acct-b", "tab-1"))
        # The owning account is still limited to one run per tab.
        self.assertIsNone(self.submit("acct-a", "tab-1"))
        self.assertEqual(
            (backtest_tasks.backtest_capacity_detail("acct-a")["account_active"],
             backtest_tasks.backtest_capacity_detail("acct-b")["account_active"]),
            (1, 1),
        )

    def test_submission_without_an_account_faces_only_the_pool_limit(self):
        self.limits(global_backtest_concurrency=2)
        for tab in ("tab-1", "tab-2"):
            self.assertIsNotNone(backtest_tasks.start_backtest_task(["CRCT"], "20261120", "us", tab_id=tab))
        self.assertIsNone(backtest_tasks.start_backtest_task(["CRCT"], "20261120", "us", tab_id="tab-3"))
        detail = backtest_tasks.backtest_capacity_detail(None)
        self.assertEqual((detail["account_active"], detail["pool_active"]), (0, 2))
