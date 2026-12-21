from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from dash import Dash
import pandas as pd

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
