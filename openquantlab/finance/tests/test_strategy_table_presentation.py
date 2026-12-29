from collections import defaultdict
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pandas as pd

from finance.dashreport.data_loader import ETF_EXCLUDED_COLUMNS, ReportDataLoader
from finance.dashreport.gateway import PREFIX, register_mobile_chat
from finance.dashreport.utils import make_dash_format_table
from finance.mcp_service.operations import TABLES, table_rows
from finance.utility.strategy_query import StrategyQuery, execute_strategy_query


class StrategyTablePresentationTest(TestCase):
    def test_holdings_align_columns_and_preserve_available_values(self):
        with TemporaryDirectory() as directory, patch.object(ReportDataLoader, "DATA_PATH", Path(directory)):
            root = Path(directory)
            for view in ("cn", "us", "cn_dynamic", "us_dynamic"):
                with self.subTest(view=view):
                    pd.DataFrame([{"STRATEGY": "多头排列", "SYMBOL": "S", "STRATEGY CNT": 7, "NAME": "Stock"}]).to_csv(
                        root / f"{view}_stockdetail.csv",
                    )
                    holdings = ReportDataLoader.load(view, ("detail",))["detail"]
                    self.assertEqual(holdings["columns"][-2:], ["STRATEGY CNT", "STRATEGY"])
                    self.assertEqual(holdings["df"].at[0, "STRATEGY CNT"], 7)

            etf_path = root / "cnetf.csv"
            pd.DataFrame([{
                "SYMBOL": "ETF510300", "NAME": "ETF", "STRATEGY": "多头排列", "PE": 12, "ERP": 3, "IND": "旧列",
            }]).to_csv(etf_path)
            old = ReportDataLoader._load_cnetf("cn")
            self.assertEqual(old["columns"], [key for key in holdings["columns"] if key not in ETF_EXCLUDED_COLUMNS])
            self.assertFalse(ETF_EXCLUDED_COLUMNS.intersection(old["df"].columns))
            self.assertTrue(pd.isna(old["df"].at[0, "STRATEGY CNT"]))

            pd.DataFrame([{"STRATEGY CNT": 3, "SYMBOL": "ETF510300", "NAME": "ETF", "MAX DD": -0.05}]).to_csv(etf_path)
            new = ReportDataLoader._load_cnetf("cn")
            self.assertEqual(new["df"].at[0, "STRATEGY CNT"], 3)
            self.assertEqual(new["df"].at[0, "MAX DD"], -0.05)

    def test_dividend_column_position_and_default(self):
        with TemporaryDirectory() as directory, patch.object(ReportDataLoader, "DATA_PATH", Path(directory)):
            root = Path(directory)
            # Unknown symbols (no trailing dividend / not in the market snapshot) render as "-".
            pd.DataFrame([{"SYMBOL": "ZZZNOTREAL", "NAME": "X", "PE": 10}]).to_csv(
                root / "cn_stockdetail.csv"
            )
            detail = ReportDataLoader.load("cn", ("detail",))["detail"]
            cols = detail["columns"]
            self.assertEqual(cols[cols.index("PE") + 1], "DIVIDEND")
            self.assertEqual(detail["df"].at[0, "DIVIDEND"], "-")
            self.assertEqual(detail["formats"]["DIVIDEND"], ("text",))

            pd.DataFrame([{"SYMBOL": "ZZZNOTREAL", "NAME": "X", "PE": 10}]).to_csv(
                root / "cn_stockdetail_short.csv"
            )
            short = ReportDataLoader.load("cn", ("detail_short",))["detail_short"]
            scols = short["columns"]
            self.assertEqual(scols[scols.index("PE") + 1], "DIVIDEND")

            # ETF excludes PE, so DIVIDEND must land right after Mkt Cap (TOTAL VALUE).
            pd.DataFrame([{"SYMBOL": "ZZZNOTREAL", "NAME": "X"}]).to_csv(root / "cnetf.csv")
            etf = ReportDataLoader.load("cn", ("cn_etf",))["cn_etf"]
            ecol = etf["columns"]
            self.assertEqual(ecol[ecol.index("TOTAL VALUE") + 1], "DIVIDEND")

    def test_dash_and_chat_share_labels_column_order_and_pinning(self):
        state_dir = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"OPENQUANT_DASH_AUTH_DB": str(Path(state_dir) / "auth.sqlite3")}))
        app = FastAPI()
        register_mobile_chat(app, lambda: {"role": "admin", "sid": "table-layout-test", "user_id": "table-layout-user"})
        with TestClient(app, base_url="https://chat.test") as client:
            presentation = client.get(PREFIX + "/session").json()["table_presentation"]
        self.assertEqual(presentation["labels"]["STRATEGY CNT"], "Strat Int")

        with TemporaryDirectory() as directory, patch.object(ReportDataLoader, "DATA_PATH", Path(directory)):
            root = Path(directory)
            fields = {"SYMBOL": "SH600000", "NAME": "Bank", "IND": "银行", "STRATEGY CNT": 4,
                      "STRATEGY": "多头排列", "DAILY RETURN": "[0.03]", "ERP": 3.1, "PNL RATIO": 0.125}
            for kind, filename, pin in (
                ("detail", "cn_stockdetail.csv", "NAME"),
                ("detail_short", "cn_stockdetail_short.csv", "NAME"),
                ("cn_etf", "cnetf.csv", "NAME"),
                ("category", "cn_category.csv", "IND"),
            ):
                with (
                    self.subTest(kind=kind),
                    patch("finance.dashreport.utils.get_cn_specific_trade_date", return_value="20261214"),
                    patch("finance.dashreport.utils.ToolKit.score_and_select_symbols", return_value=([], defaultdict(dict))),
                ):
                    schema = ReportDataLoader.TABLE_SCHEMAS[kind]
                    row = {key: value for key, value in fields.items() if key in schema["columns"]}
                    if kind == "category":
                        row["PROFIT TREND"] = '<img src="data:image/svg+xml;base64,PHN2Zy8+">'
                    pd.DataFrame([row]).to_csv(root / filename)
                    data = ReportDataLoader.load("cn", (kind,))[kind]
                    table = make_dash_format_table(data["df"], data["formats"], "cn", "2026-12-18", kind)
                    dash_grid = table.children[1].children[0]
                    expected = presentation["tables"][kind]
                    columns = expected["columns"]
                    self.assertEqual([column["id"] for column in dash_grid.columns], columns)
                    self.assertEqual([column["name"] for column in dash_grid.columns],
                                     [presentation["labels"].get(column, column) for column in columns])
                    self.assertEqual(getattr(table, "data-mobile-pinned-column"), pin)
                    self.assertEqual(expected["pinned_column"], pin)
                    if kind == "cn_etf":
                        self.assertTrue(ETF_EXCLUDED_COLUMNS.issubset(expected["hidden_columns"]))
                    elif kind == "detail":
                        self.assertTrue(ETF_EXCLUDED_COLUMNS.issubset(columns))
                    if kind in {"detail", "cn_etf"}:
                        self.assertEqual(dash_grid.data[0]["STRATEGY CNT"], 4)
                        self.assertNotIn("DAILY RETURN", dash_grid.data[0])
                    chat_rows = table_rows("cn", kind, None, None, 0, 10)["rows"]
                    self.assertEqual([key for key in chat_rows[0] if key not in presentation["hidden_columns"]], columns)
                    query = StrategyQuery(view="cn", steps=[{"op": "table", "table": kind, "view": None}])
                    result = execute_strategy_query(
                        query, tables=TABLES, get_dashboard=lambda _: {"as_of": None}, offset=0, limit=10,
                    )
                    self.assertEqual(list(result["rows"][0]), columns)
