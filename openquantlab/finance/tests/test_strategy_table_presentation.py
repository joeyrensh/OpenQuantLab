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
            # Unknown symbols have no trailing dividend, so the map omits them and the frame
            # holds NaN: storage stays numeric and "-" is produced by the presentation layer.
            pd.DataFrame([{"SYMBOL": "ZZZNOTREAL", "NAME": "X", "PE": 10}]).to_csv(
                root / "cn_stockdetail.csv"
            )
            detail = ReportDataLoader.load("cn", ("detail",))["detail"]
            cols = detail["columns"]
            self.assertEqual(cols[cols.index("PE") + 1], "DIVIDEND")
            self.assertTrue(pd.isna(detail["df"].at[0, "DIVIDEND"]))
            self.assertEqual(detail["formats"]["DIVIDEND"], ("percent_signed",))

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

    def test_dividend_filters_and_sorts_numerically_for_query_clients(self):
        """Why DIVIDEND must not be stored as "4.41%".

        A percent string makes pd.to_numeric return all-NaN, so `DIVIDEND > 3` matched nothing
        at all (silently, not an error) and sorting fell back to lexicographic order, which puts
        10.00% below 9.00%. Dash must still show the percent and "-" for a stock with no payout.
        """
        with TemporaryDirectory() as directory, patch.object(ReportDataLoader, "DATA_PATH", Path(directory)):
            pd.DataFrame([
                {"SYMBOL": "AAA", "NAME": "A", "PE": 10},
                {"SYMBOL": "BBB", "NAME": "B", "PE": 11},
                {"SYMBOL": "CCC", "NAME": "C", "PE": 12},
                {"SYMBOL": "DDD", "NAME": "D", "PE": 13},
            ]).to_csv(Path(directory) / "cn_stockdetail.csv")
            # DDD has no trailing payout, so it is absent from the map: the cell must show "-".
            yields = {"AAA": 4.41, "BBB": 10.0, "CCC": 9.0}
            with patch.object(ReportDataLoader, "dividend_yield_map", classmethod(lambda cls, prefix: yields)):
                detail = ReportDataLoader.load("cn", ("detail",))["detail"]
                frame = detail["df"]
                self.assertTrue(pd.api.types.is_numeric_dtype(frame["DIVIDEND"]))

                with (
                    patch("finance.dashreport.utils.get_cn_specific_trade_date", return_value="20261214"),
                    patch("finance.dashreport.utils.ToolKit.score_and_select_symbols",
                          return_value=([], defaultdict(dict))),
                ):
                    component = make_dash_format_table(frame.copy(), detail["formats"], "cn", "2026-12-18", "detail")
                    grid = component.children[1].children[0]
                    self.assertEqual([row["DIVIDEND"] for row in grid.data],
                                     ["4.41%", "10.00%", "9.00%", "-"])

                query = StrategyQuery(view="cn", steps=[
                    {"op": "table", "table": "detail", "view": None},
                    {"op": "filter", "field": "DIVIDEND", "operator": "gt", "value": 3},
                    {"op": "sort", "field": "DIVIDEND", "direction": "desc"},
                ])
                result = execute_strategy_query(
                    query, tables=TABLES, get_dashboard=lambda _: {"as_of": None}, offset=0, limit=10,
                )
                self.assertEqual([row["DIVIDEND"] for row in result["rows"]], [10.0, 9.0, 4.41])

    def test_missing_dividend_row_is_absent_not_zero(self):
        """A stock with no trailing payout must stay null, not become 0%, which would sort last."""
        with TemporaryDirectory() as directory, patch.object(ReportDataLoader, "DATA_PATH", Path(directory)):
            pd.DataFrame([
                {"SYMBOL": "AAA", "NAME": "A", "PE": 10},
                {"SYMBOL": "ZZZ", "NAME": "Z", "PE": 11},
            ]).to_csv(Path(directory) / "cn_stockdetail.csv")
            with patch.object(ReportDataLoader, "dividend_yield_map",
                              classmethod(lambda cls, prefix: {"AAA": 5.0})):
                frame = ReportDataLoader.load("cn", ("detail",))["detail"]["df"]
                self.assertTrue(pd.isna(frame.loc[frame["SYMBOL"] == "ZZZ", "DIVIDEND"].iloc[0]))

                query = StrategyQuery(view="cn", steps=[
                    {"op": "table", "table": "detail", "view": None},
                    {"op": "filter", "field": "DIVIDEND", "operator": "gt", "value": 3},
                ])
                result = execute_strategy_query(
                    query, tables=TABLES, get_dashboard=lambda _: {"as_of": None}, offset=0, limit=10,
                )
                self.assertEqual([row["SYMBOL"] for row in result["rows"]], ["AAA"])

    def test_etf_table_shows_dash_for_missing_dividend(self):
        """The ETF Position Holding table is where the blank "-" regression was reported.

        cn_etf inherits its formats from DETAIL_SCHEMA (only IND/PE/ERP are excluded), so this
        guards the derived schema too, not just the one that was edited directly.
        """
        with TemporaryDirectory() as directory, patch.object(ReportDataLoader, "DATA_PATH", Path(directory)):
            pd.DataFrame([
                {"SYMBOL": "ETF510300", "NAME": "沪深300ETF", "TOTAL VALUE": 2775.4},
                {"SYMBOL": "ETF159530", "NAME": "机器人ETF", "TOTAL VALUE": 229.3},
            ]).to_csv(Path(directory) / "cnetf.csv")
            with patch.object(ReportDataLoader, "dividend_yield_map",
                              classmethod(lambda cls, prefix: {"ETF510300": 3.02})):
                etf = ReportDataLoader.load("cn", ("cn_etf",))["cn_etf"]
                self.assertEqual(etf["formats"]["DIVIDEND"], ("percent_signed",))

                with (
                    patch("finance.dashreport.utils.get_cn_specific_trade_date", return_value="20261214"),
                    patch("finance.dashreport.utils.ToolKit.score_and_select_symbols",
                          return_value=([], defaultdict(dict))),
                ):
                    component = make_dash_format_table(
                        etf["df"].copy(), etf["formats"], "cn", "2026-12-18", "cn_etf")
                    grid = component.children[1].children[0]
                    # SYMBOL is rewritten into a quote link for display, so key on the SYMBOL_o
                    # copy make_dash_format_table keeps for callbacks/highlighting.
                    cells = {row["SYMBOL_o"]: row["DIVIDEND"] for row in grid.data}
                    self.assertEqual(cells["ETF510300"], "3.02%")
                    self.assertEqual(cells["ETF159530"], "-")
                    self.assertEqual([row["DIVIDEND"] for row in grid.data], ["3.02%", "-"])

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
