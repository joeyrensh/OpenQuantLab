#!/usr/bin/env python3
"""回测分析页面，支持按标签页恢复后台任务。"""

import asyncio
from contextlib import aclosing

from dash import dcc, html, Input, Output, State, callback, no_update, callback_context
import pandas as pd
import numpy as np
from datetime import datetime

from finance.dashreport.asgi import session_claims, session_role
from finance.dashreport.backtest_tasks import (
    backtest_capacity_detail, backtest_valuations, read_backtest_snapshot, snapshot_valuations,
    start_backtest_task, stream_backtest,
)
from finance.dashreport.chart_builder import ChartBuilder
from finance.dashreport.pages.chart_callback import ChartCallback
from finance.dashreport.utils import Header, make_dash_format_table
from finance.dashreport.data_loader import ReportDataLoader
from finance.utility.toolkit import ToolKit
from finance.utility.backtrader_exec import BacktraderExec
from finance import FINANCE_ROOT
from finance.utility.fileinfo import FileInfo
from finance.dashreport.pages.analysis_panel import BACKTEST_ANALYSIS_SCOPE, build_analysis_panel
from collections import defaultdict

# ---------- 统一排序工具函数 ----------
def sort_symbols_by_sector_pe(symbol_list, market, date_str):
    """按 Sector 字母序 + Industry 字母序 + 组内 PE 升序统一对股票列表排序"""
    if not symbol_list:
        return []

    dt = ""
    if date_str:
        try:
            dt = datetime.strptime(date_str, "%Y-%m-%d").strftime("%Y%m%d")
        except Exception:
            dt = ""

    # 1. 读取 Sector 和 Industry 信息
    f_industry = FINANCE_ROOT / (
        "cnstockinfo/industry.csv" if market == "cn" else "usstockinfo/industry.csv"
    )
    sector_dict = {}
    industry_dict = {}
    if f_industry.exists():
        try:
            cols_to_read = ["symbol"]
            temp_df = pd.read_csv(f_industry, nrows=1)

            # 检查并添加需要读取的列
            if "sector" in temp_df.columns:
                cols_to_read.append("sector")
            if "industry" in temp_df.columns:
                cols_to_read.append("industry")

            df_ind = pd.read_csv(f_industry, usecols=cols_to_read, dtype=str)

            if "sector" in df_ind.columns:
                sector_dict = df_ind.set_index("symbol")["sector"].to_dict()
            if "industry" in df_ind.columns:
                industry_dict = df_ind.set_index("symbol")["industry"].to_dict()
        except Exception as e:
            print(f"Failed to load industry file for sorting: {e}")

    # 2. 读取 PE 信息
    f_stock = FINANCE_ROOT / (
        f"cnstockinfo/stock_{dt}.csv"
        if market == "cn"
        else f"usstockinfo/stock_{dt}.csv"
    )
    pe_dict = {}
    if dt and f_stock.exists():
        try:
            cols_to_read = ["symbol"]
            temp_df = pd.read_csv(f_stock, nrows=1)
            if "pe" in temp_df.columns:
                cols_to_read.append("pe")
            df_stock = pd.read_csv(f_stock, usecols=cols_to_read, dtype=str)
            if "pe" in df_stock.columns:
                for _, row in df_stock.iterrows():
                    pe_val = row.get("pe")
                    if pe_val and pe_val != "nan":
                        try:
                            num = float(pe_val)
                            if not np.isnan(num):
                                pe_dict[row["symbol"]] = num
                        except (ValueError, TypeError):
                            pass
        except Exception as e:
            print(f"Failed to load stock file for sorting: {e}")

    # 3. 构造三元组排序 key: (sector, industry, pe)
    def sort_key(sym):
        # 处理 Sector
        sector = sector_dict.get(sym)
        sector_str = (
            "zzz" if (not sector or pd.isna(sector) or sector == "-") else str(sector)
        )

        # 处理 Industry
        industry = industry_dict.get(sym)
        industry_str = (
            "zzz"
            if (not industry or pd.isna(industry) or industry == "-")
            else str(industry)
        )

        # 处理 PE
        pe = pe_dict.get(sym)
        pe_num = pe if pe is not None else float("inf")

        return (sector_str, industry_str, pe_num)

    return sorted(symbol_list, key=sort_key)


# ---------- 耗时任务函数 ----------
def run_bt_task(stock_list, date_str, market, *, on_progress=None, log_dir=None, start_date=None):
    """Build the backtest result in the short-lived worker."""
    # A natural-language end date may land on a weekend/holiday (e.g. 2026-10-01)
    # where no bar exists, which would make every symbol ineligible. Snap it to the
    # latest real trading session on or before it. This covers chat + web backtests;
    # the scheduled main strategy uses run_strategy directly and is unaffected.
    try:
        requested = datetime.strptime(str(date_str).replace("-", ""), "%Y%m%d").date()
        floored = ToolKit.floor_trade_date(market, requested)
        if floored != requested:
            date_str = floored.strftime("%Y%m%d")
            if on_progress:
                on_progress(f"End date snapped to last trading session {date_str}")
    except Exception:
        pass
    stock_list = sort_symbols_by_sector_pe(stock_list, market, date_str)
    if on_progress:
        window = f" · from {start_date}" if start_date else ""
        on_progress(f"Backtest universe · {len(set(stock_list))} symbols · cutoff {date_str}{window}")
    pnl, c, tv, hist_data = run_bt(
        stock_list, date_str, market, on_progress=on_progress, log_dir=log_dir,
        start_date=start_date,
    )
    snapshot = read_backtest_snapshot(stock_list, date_str, market)
    tr, pos_detail_df = load_logs(stock_list, date_str, market, log_dir=log_dir, snapshot=snapshot)
    if on_progress:
        observations = 0 if pnl is None else len(pnl)
        on_progress(
            f"Results · {observations} return observations, {len(tr)} trades "
            f"and {len(pos_detail_df)} position records"
        )

    # hist_data 直接复用引擎已构建并复权过的逐 symbol 历史帧，不再第二次整段读盘，
    # 既省内存又保证图表与回测使用同一份数据。
    # 加载分红/拆股 actions 数据
    actions_data = load_actions_history(stock_list, date_str, market)

    pnl_data = (
        {
            "index": [str(x) for x in pnl.index.tolist()],
            "values": pnl.values.tolist(),
        }
        if pnl is not None and len(pnl) > 0
        else {}
    )
    returns = (
        ((1 + pnl).cumprod().iloc[-1] - 1) * 100
        if pnl is not None and len(pnl) > 0
        else 0
    )
    # 先构建 symbol -> 数据 的字典
    hist_dict = {df["symbol"].iloc[0]: df for df in hist_data if not df.empty}
    return {
        "pnl": pnl_data,
        "tr": tr,
        "stock_valuations": snapshot_valuations(snapshot),
        "pos_detail": (
            pos_detail_df.to_dict("records") if not pos_detail_df.empty else []
        ),
        "actions": actions_data,  # 传入 actions 数组
        "h": [
            (
                hist_dict[sym].iloc[:-1].to_dict("records")
                if sym in hist_dict and len(hist_dict[sym]) > 1
                else []
            )
            for sym in stock_list
        ],
        "s": stock_list,
        "c": c,
        "tv": tv,
        "returns": returns,
        "market": market,
        "date": date_str,
        "start_date": start_date,
    }


# ---------- 原有业务函数（保持不变）----------
def run_bt(stocks, dt, m, *, on_progress=None, log_dir=None, start_date=None):
    return BacktraderExec(
        f"{m}_backtest", dt, test=True, stocklist=stocks, log_dir=log_dir,
    ).run_strategy(on_progress=on_progress, return_feeds=True, start_date=start_date)


def load_logs(stocks, dt, m, *, log_dir=None, snapshot=None):
    log_paths = FileInfo(dt, f"{m}_backtest", log_dir=log_dir)
    f = log_paths.get_file_path_trade
    logs = []
    if f.exists():
        df_logs = pd.read_csv(
            f, header=None, names=["i", "s", "d", "t", "p", "v", "st"]
        )
    else:
        df_logs = pd.DataFrame(columns=["i", "s", "d", "t", "p", "v", "st"])
    # 行业信息
    f_industry = FINANCE_ROOT / (
        "cnstockinfo/industry.csv" if m == "cn" else "usstockinfo/industry.csv"
    )
    if f_industry.exists():
        df_industry = pd.read_csv(f_industry, usecols=["symbol", "industry"], dtype=str)
        df_industry = df_industry[df_industry["symbol"].isin(stocks)]
    else:
        df_industry = pd.DataFrame(columns=["symbol", "industry"])
    if snapshot is None:
        snapshot = read_backtest_snapshot(stocks, dt, m)
    if not df_logs.empty:
        df_logs = df_logs.rename(
            columns={
                "s": "symbol",
                "d": "date",
                "t": "type",
                "p": "price",
                "v": "volume",
                "st": "strategy",
            }
        )
        df_logs["type"] = (
            df_logs["type"].map({"buy": "Buy", "sell": "Sell"}).fillna(df_logs["type"])
        )
        df_logs = df_logs.merge(df_industry, on="symbol", how="left")
        df_logs = df_logs.merge(snapshot, on="symbol", how="left")
        df_logs["industry"] = df_logs["industry"].fillna("-")
        df_logs["total_value"] = df_logs["total_value"].fillna("-")
        df_logs["pe"] = df_logs["pe"].fillna("-")
        # 1. 先将 close 和 price 强制转换为数值类型
        df_logs["close"] = pd.to_numeric(df_logs["close"], errors="coerce")
        df_logs["price"] = pd.to_numeric(df_logs["price"], errors="coerce")

        # 2. 计算基础盈亏比例
        calc_ratio = (df_logs["close"] - df_logs["price"]) / df_logs["price"]

        # 3. 根据 type == "Buy" 条件赋值，不满足条件的设为 "-"
        df_logs["pnl_ratio"] = np.where(df_logs["type"] == "Buy", calc_ratio, "-")
        logs = df_logs.to_dict("records")
    # 持仓明细
    pos_path = log_paths.get_file_path_position_detail
    if pos_path.exists():
        df_pos = pd.read_csv(
            pos_path, header=None, names=[f"col{i}" for i in range(1, 15)]
        )
        df_pos = df_pos.rename(
            columns={"col2": "symbol", "col3": "date", "col13": "strategy"}
        )[["symbol", "date", "strategy"]]
        df_pos["date"] = pd.to_datetime(df_pos["date"])
        df_pos = df_pos.sort_values(["symbol", "date"]).drop_duplicates(
            subset=["symbol", "date", "strategy"], keep="first"
        )
    else:
        df_pos = pd.DataFrame(columns=["symbol", "date", "strategy"])
    return logs, df_pos


def load_actions_history(stocks, dt, m):
    """
    加载并过滤除权分红、拆合股等复权行为历史数据
    Schema: symbol / date / dividend / split_ratio
    """
    try:
        # 1. 匹配准确的文件名路径
        actions_file_name = f"{m}_stock_actions_history.csv"
        actions_path = FINANCE_ROOT / (
            f"cnstockinfo/{actions_file_name}"
            if m == "cn"
            else f"usstockinfo/{actions_file_name}"
        )

        if not actions_path.exists():
            return []

        # 2. 读取 CSV 数据
        df_actions = pd.read_csv(
            actions_path,
            usecols=["symbol", "date", "dividend", "split_ratio"],
            dtype={"symbol": str, "date": str},
        )

        if df_actions.empty:
            return []

        # 3. 过滤目标股票列表
        df_actions = df_actions[df_actions["symbol"].isin(stocks)].copy()

        # 4. 数值转换并过滤掉无效记录（dividend 为 0 且 split_ratio 为 1/0 的无行为记录）
        df_actions["dividend"] = pd.to_numeric(
            df_actions["dividend"], errors="coerce"
        ).fillna(0)
        df_actions["split_ratio"] = pd.to_numeric(
            df_actions["split_ratio"], errors="coerce"
        ).fillna(1)

        # 只保留有实质分红或拆合股行为的数据
        df_actions = df_actions[
            (df_actions["dividend"] > 0) | (df_actions["split_ratio"] != 1)
        ]

        if df_actions.empty:
            return []

        # 5. 格式化 date 格式统一为 YYYY-MM-DD
        df_actions["date"] = pd.to_datetime(df_actions["date"]).dt.strftime("%Y-%m-%d")

        return df_actions.to_dict("records")
    except Exception as e:
        print(f"加载 actions history 异常: {e}")
        return []


def get_default_date(market="cn"):
    _, trade_date = FileInfo.latest_stock_snapshot(market)
    return trade_date.strftime("%Y%m%d") if trade_date else None


class BacktestPage:
    def __init__(self, app, market="cn"):
        self.app = app
        self.market = market
        self.cb = ChartBuilder()
        self.register_callbacks()

    def register_callbacks(self):
        self.app.clientside_callback(
            """
            async function(_) {
                const ownerKey = "backtest-tab-owner";
                const newId = () => {
                    const bytes = window.crypto.getRandomValues(new Uint8Array(16));
                    return Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
                };
                const claim = id => new Promise((resolve, reject) => {
                    // Hold the claim for the life of this document so copied tabs get a new ID.
                    navigator.locks.request("openquantlab-backtest:" + id, {ifAvailable: true}, lock => {
                        resolve(Boolean(lock));
                        if (lock) return new Promise(() => {});
                    }).catch(reject);
                });

                const savedId = sessionStorage.getItem(ownerKey);
                let copied = false;
                try {
                    copied = Boolean(savedId && window.opener?.sessionStorage.getItem(ownerKey) === savedId);
                } catch {
                    // A cross-origin opener cannot share this tab's storage.
                }
                let id = !copied && savedId ? savedId : newId();
                if (navigator.locks) {
                    try {
                        if (!(await claim(id))) {
                            copied = true;
                            id = newId();
                            await claim(id);
                        }
                    } catch {
                        // Some browser modes disable locks. The opener check still applies.
                    }
                }
                sessionStorage.setItem(ownerKey, id);
                return [id, copied ? true : window.dash_clientside.no_update];
            }
            """,
            Output("backtest-tab-id", "data"),
            Output("backtest-tab-task-id", "clear_data"),
            Input("url", "id"),
        )

        # ---------- 1. 初始化日期 ----------
        @callback(
            Output("backtest-date", "date"),
            Input("backtest-market", "value"),
            prevent_initial_call=False,
        )
        def init_date(market):
            default = get_default_date(market or "cn")
            return datetime.strptime(default, "%Y%m%d").strftime("%Y-%m-%d") if default else None

        # ---------- 2. 加载股票列表 ----------
        @callback(
            [
                Output("backtest-stocks", "value"),
                Output("backtest-full-list", "data"),
                Output("backtest-page", "data"),
                Output("backtest-refresh", "children"),
                Output("selected-symbols-store", "data", allow_duplicate=True),
            ],
            [
                Input("backtest-market", "value"),
                Input("backtest-date", "date"),
            ],
            [State("selected-symbols-store", "data")],
            prevent_initial_call="initial_duplicate",
        )
        def load_stock_list(market, date_str, stored_data):
            if not market:
                return no_update, no_update, no_update, no_update, no_update

            # ---------------- 带参数跳转 ----------------
            if stored_data and isinstance(stored_data, dict):
                symbols = stored_data.get("symbols", [])

                if symbols:
                    symbols = sort_symbols_by_sector_pe(symbols, market, date_str)
                    stocks_value = ",".join(symbols)
                    total = len(symbols)
                    button_text = f"Total: {total}"

                    # 赋值并清空 Store
                    return (
                        stocks_value,  # 1. backtest-stocks
                        symbols,  # 2. backtest-full-list
                        0,  # 3. backtest-page
                        button_text,  # 4. backtest-refresh
                        None,  # 5. 清空 store
                    )
            file_path = FINANCE_ROOT / (
                "cnstockinfo/dynamic_list.csv"
                if market == "cn"
                else "usstockinfo/dynamic_list.csv"
            )
            symbols = []
            if file_path.exists():
                try:
                    df = pd.read_csv(file_path, usecols=["symbol"], dtype=str)
                    symbols = df["symbol"].dropna().astype(str).str.strip().tolist()
                    symbols = [s for s in symbols if s]
                except Exception as e:
                    print(f"Failed to load the stock list: {e}")
                    symbols = []
            if not symbols:
                symbols = (
                    ["SZ002077", "SZ002119"]
                    if market == "cn"
                    else ["AAPL", "MSFT", "GOOGL"]
                )
            # 统一按 Sector 字母序 + PE 升序排序
            symbols = sort_symbols_by_sector_pe(symbols, market, date_str)
            # 分页每页6个
            total = len(symbols)
            start = 0
            end = min(6, total)
            current_stocks = symbols[start:end]
            button_text = f"{1}-{end} / {total}"

            return ",".join(current_stocks), symbols, 0, button_text, no_update

        # ---------- 3. 分页翻页 ----------
        @callback(
            [
                Output("backtest-stocks", "value", allow_duplicate=True),
                Output("backtest-page", "data", allow_duplicate=True),
                Output("backtest-refresh", "children", allow_duplicate=True),
            ],
            [
                Input("backtest-refresh", "n_clicks"),
                Input("backtest-next", "n_clicks"),
                Input("backtest-prev", "n_clicks"),
            ],
            State("backtest-full-list", "data"),
            State("backtest-page", "data"),
            prevent_initial_call=True,
        )
        def refresh_stocks(n_clicks, next_clicks, prev_clicks, full_list, current_page):
            ctx = callback_context
            trigger = (
                ctx.triggered[0]["prop_id"].split(".")[0] if ctx.triggered else None
            )
            if not full_list:
                return "", 0, "0-0"
            total = len(full_list)
            page_size = 6
            max_page = (total - 1) // page_size if total > 0 else 0
            if trigger == "backtest-next":
                next_page = 0 if current_page == max_page else current_page + 1
            elif trigger == "backtest-prev":
                next_page = max_page if current_page == 0 else current_page - 1
            else:
                next_page = current_page
            start = next_page * page_size
            end = min(start + page_size, total)
            if start >= total:
                start = 0
                end = min(page_size, total)
                next_page = 0
            current_stocks = full_list[start:end]
            button_text = f"{start + 1}-{end} / {total}"
            return ",".join(current_stocks), next_page, button_text

        # Resume the tab's run when the panel remounts or its task ID changes.
        @callback(
            Output("backtest-run", "disabled"),
            Output("backtest-run", "children"),
            Output("backtest-run", "className"),
            Output("backtest-progress", "style"),
            Output("backtest-status", "children"),
            Output("backtest-data", "data"),
            Input("backtest-tab-task-id", "modified_timestamp"),
            Input("backtest-tab-id", "data"),
            State("backtest-tab-task-id", "data"),
        )
        async def watch_backtest(_modified, tab_id, task_id):
            if not tab_id or session_role() is None or not task_id:
                return

            button_class = "bt-run"
            shown_running = False
            async with aclosing(stream_backtest(task_id)) as states:
                async for task in states:
                    status = task.get("status")
                    if status == "running":
                        message = task.get("progress") or "Backtest task submitted, running in background..."
                        if shown_running:
                            yield no_update, no_update, no_update, no_update, message, no_update
                        else:
                            yield True, "Backtesting…", button_class + " running", {"display": "block"}, message, None
                            shown_running = True
                        continue

                    result = task.get("result")
                    if status == "done" and result:
                        result = {**result, "run_id": task_id}
                        message = html.Span("Backtest complete", className="backtest-status-success")
                    elif status == "failed":
                        message = html.Span(
                            f"Backtest failed: {task.get('error') or 'Unknown error'}",
                            className="backtest-status-error",
                        )
                    else:
                        message = ""
                    yield False, "Run Backtest", button_class, {"display": "none"}, message, result

        @callback(
            Output("backtest-tab-task-id", "data"),
            Output("backtest-status", "children", allow_duplicate=True),
            Input("backtest-run", "n_clicks"),
            State("backtest-market", "value"),
            State("backtest-date", "date"),
            State("backtest-stocks", "value"),
            State("backtest-tab-task-id", "data"),
            State("backtest-tab-id", "data"),
            State("backtest-run", "disabled"),
            prevent_initial_call=True,
        )
        async def submit_backtest(
            n_clicks, market, date, stocks, previous_task_id, tab_id, is_running,
        ):
            claims = session_claims()
            if claims.get("role") is None or not n_clicks or not stocks or is_running:
                return no_update, no_update
            if not tab_id:
                return no_update, "This tab is still loading. Try again once it is ready."
            stock_list = [s.strip() for s in stocks.split(",") if s.strip()]
            if not stock_list:
                return no_update, "Please enter valid stock codes"
            try:
                date_str = datetime.strptime(date, "%Y-%m-%d").strftime("%Y%m%d") if date else get_default_date(market)
                if date_str is None:
                    return no_update, f"No local price history is available for the {market.upper()} market."
                symbols = await asyncio.to_thread(FileInfo.resolve_backtest_symbols, market, stock_list)
                task_id = await asyncio.to_thread(
                    start_backtest_task, symbols, date_str, market,
                    previous_task_id=previous_task_id, tab_id=tab_id, account=claims.get("user_id"),
                )
                if task_id is None:
                    # Say which ceiling was hit: waiting for an own task helps for the
                    # account quota, but not when the server pool is what is saturated.
                    capacity = await asyncio.to_thread(backtest_capacity_detail, claims.get("user_id"))
                    if capacity["pool_active"] >= capacity["global_backtest"]:
                        return no_update, (
                            f"The backtest pool is full ({capacity['global_backtest']} concurrent runs). "
                            "Wait for an active run to finish."
                        )
                    if claims.get("user_id") and capacity["account_active"] >= capacity["per_account"]:
                        return no_update, (
                            f"This account already has {capacity['account_active']} task(s) running "
                            f"(limit {capacity['per_account']}, shared with AI analysis). Wait for one to finish."
                        )
                    return no_update, "This tab already has a backtest running. Wait for it to finish."
                return task_id, "Backtest task submitted, running in background..."
            except Exception as exc:
                print(f"Failed to submit task: {exc}")
                return no_update, f"Failed to submit task: {exc}"

        @callback(
            Output("backtest-results", "hidden"),
            Output("backtest-empty", "hidden"),
            Output("backtest-result-metrics", "children"),
            Output("backtest-result-context", "children"),
            Input("backtest-data", "data"),
        )
        def present_results(data):
            if not data:
                return True, False, [], ""
            market = data.get("market")
            market_label = "US equities" if market == "us" else "A-shares"
            currency = "USD" if market == "us" else "CNY"
            trade_date = data.get("date") or ""
            if len(trade_date) == 8 and trade_date.isdigit():
                trade_date = datetime.strptime(trade_date, "%Y%m%d").date().isoformat()
            symbol_count = len(data.get("s") or [])
            portfolio_return = data.get("returns")
            return_style = ""
            if portfolio_return:
                return_style = " backtest-metric-positive" if portfolio_return > 0 else " backtest-metric-negative"
            metrics = [
                ("Total return", f"{portfolio_return:+.2f}%" if portfolio_return is not None else "—", return_style),
                ("Ending value", f"{data['tv']:,.0f} {currency}", ""),
                ("Ending cash", f"{data['c']:,.0f} {currency}", ""),
                ("Instruments tested", str(symbol_count), ""),
            ]
            return False, True, [
                html.Div([html.Span(label), html.Strong(value)], className="backtest-metric" + style)
                for label, value, style in metrics
            ], f"{market_label} · {trade_date}" if trade_date else market_label

        # ---------- 7. 收益与回撤图表 ----------
        @callback(
            [
                Output("backtest-pnl-chart", "children"),
                Output("backtest-annual-return-metrics", "children"),
                Output("backtest-annual-return-metrics", "style"),
            ],
            Input("backtest-data", "data"),
            Input("current-theme", "data"),
            Input("client-width", "data"),
            prevent_initial_call=True,
            compress_payload=True,
            compress_threshold=5_000,
        )
        def up_pnl(d, theme, client_width):
            if not d or not d.get("pnl") or not d["pnl"].get("index"):
                return (
                    html.Div(
                        "Run backtest",
                        style={
                            "color": "#999",
                            "padding": "60px",
                            "textAlign": "center",
                        },
                    ),
                    [],
                    {"display": "none"},
                )
            pnl = pd.Series(d["pnl"]["values"], index=pd.to_datetime(d["pnl"]["index"]))
            width = client_width or 1440
            figure = self.cb.annual_return(
                page="backtest",
                pnl=pnl,
                theme=theme,
                client_width=width,
                chart_time_range=ToolKit.get_config(
                    "chart_display.chart_time_range", default=120
                ),
            )
            if width > 550:
                figure.update_traces(
                    line_width=1.5,
                    selector={"type": "scatter", "mode": "lines", "name": "Cum. Return"},
                )
            metrics = ChartCallback.build_annual_return_metrics(
                (figure.layout.meta or {}).get("annual_metrics", [])
            )
            return (
                dcc.Graph(
                    figure=figure,
                    config={
                        "displayModeBar": False,
                        "doubleClick": False,
                        "responsive": True,
                    },
                    style={
                        "margin": 0,
                        "padding": 0,
                        "width": "100%",
                        "height": "100%",
                    },
                    mathjax=True,
                ),
                metrics,
                {"display": "grid"},
            )

        @callback(
            Output("backtest-kline-charts", "children"),
            Input("backtest-data", "data"),
            Input("current-theme", "data"),
            Input("client-width", "data"),
            prevent_initial_call=True,
            compress_payload=True,
            compress_threshold=5_000,
        )
        def uk(d, theme, client_width):
            if not d or not d.get("h"):
                return html.Div(
                    "Run backtest",
                    style={"color": "#999", "padding": "60px", "textAlign": "center"},
                )

            stocks = d.get("s", [])
            histories = d.get("h", [])
            all_tr = d.get("tr", [])
            all_pos = d.get("pos_detail", [])
            all_actions = d.get("actions", [])
            valuations = backtest_valuations(d)

            width = client_width or 1440
            kline_limit = ToolKit.get_config("chart_display.kline_limit", default=10)
            kline_time_range = ToolKit.get_config(
                "chart_display.min_kline_time_range", default=200
            )
            market = d.get("market", "cn")
            days_offset = kline_time_range if width < 550 else kline_time_range * 2

            # -----------------------------------------------------------------
            # 💡 核心优化 1：O(1) 哈希预分组（在循环外只扫一次列表，消除内部几千次迭代）
            # -----------------------------------------------------------------
            tr_map = defaultdict(list)
            for t in all_tr:
                sym = t.get("symbol")
                if sym:
                    tr_map[sym].append(t)

            pos_map = defaultdict(list)
            for p in all_pos:
                sym = p.get("symbol")
                if sym:
                    pos_map[sym].append(p)

            actions_map = defaultdict(list)
            for a in all_actions:
                sym = a.get("symbol")
                if sym:
                    actions_map[sym].append(a)

            total_items = min(kline_limit, len(histories))
            charts = []

            # -----------------------------------------------------------------
            # 💡 核心优化 2：单线程线性推导（消除多线程 GIL 锁竞争开销，100% 保持顺序）
            # -----------------------------------------------------------------
            for i in range(total_items):
                symbol = stocks[i] if i < len(stocks) else f"S{i}"
                stock_raw = histories[i]

                stock_data = pd.DataFrame(stock_raw)
                if not stock_data.empty and "datetime" in stock_data.columns:
                    stock_data["datetime"] = pd.to_datetime(stock_data["datetime"])
                    stock_data = stock_data.sort_values("datetime")
                    cutoff = stock_data["datetime"].max() - pd.Timedelta(
                        days=days_offset
                    )
                    stock_data = stock_data[stock_data["datetime"] >= cutoff]

                # 直接 O(1) 字典查找，不再使用 [t for t in all_tr if ...]
                filtered_tr = tr_map.get(symbol, [])
                filtered_pos = pos_map.get(symbol, [])
                filtered_actions = actions_map.get(symbol, [])

                is_last = i == total_items - 1
                base_style = {
                    "margin": 0,
                    "padding": 0,
                    "width": "100%",
                    "height": "100%",
                    "aspectRatio": "var(--dash-chart-aspect-ratio, 2.2)",
                }
                if is_last:
                    base_style["marginBottom"] = "5px"

                fig = self.cb.kl_fig(
                    his=stock_data,
                    trades=filtered_tr,
                    pos_detail=filtered_pos,
                    market=market,
                    actions=filtered_actions,
                    symbol=symbol,
                    theme=theme,
                    client_width=width,
                    stock_valuation=valuations.get(symbol),
                )

                charts.append(
                    html.Div(
                        dcc.Graph(
                            figure=fig,
                            config={
                                "displayModeBar": False,
                                "scrollZoom": False,
                                "doubleClick": False,
                                "responsive": True,
                            },
                        ),
                        style=base_style,
                    )
                )

            return html.Div(
                charts, style={"display": "block", "width": "100%", "height": "auto"}
            )

        # ---------- 9. 交易记录 ----------
        @callback(
            Output("backtest-trade-table", "children"),
            Input("backtest-data", "data"),
            Input("current-theme", "data"),
            Input("client-width", "data"),
            prevent_initial_call=True,
            compress_payload=True,
            compress_threshold=5_000,
        )
        def update_trade_table(data, theme, client_width):
            if not data or not data.get("tr"):
                return html.Div(
                    "No trade records available",
                    style={"color": "#999", "padding": "60px", "textAlign": "center"},
                )
            tr = data.get("tr", [])
            df = pd.DataFrame(tr)
            if df.empty:
                return html.Div(
                    "No trade records available",
                    style={"color": "#999", "padding": "60px", "textAlign": "center"},
                )
            rename_map = {
                "symbol": "SYMBOL",
                "industry": "INDUSTRY",
                "name": "NAME",
                "total_value": "TOTAL VALUE",
                "pe": "PE",
                "date": "DATE",
                "type": "TYPE",
                "price": "PRICE",
                "pnl_ratio": "PNL RATIO",
                "volume": "VOLUME",
                "strategy": "STRATEGY",
            }
            df = df.rename(columns=rename_map)
            cols = [v for k, v in rename_map.items() if v in df.columns]
            market = data.get("market", "cn")
            # Trailing-12-month dividend yield (latest close), consistent with the strategy
            # tables. Inserted right after P/E.
            dividend_map = ReportDataLoader.dividend_yield_map(market)
            # Numeric percent value (4.41 == 4.41%), NaN when absent: this frame feeds both the
            # table and the query engine, and the percent_signed format below renders "x.xx%"/"-".
            df["DIVIDEND"] = (
                pd.to_numeric(
                    df["SYMBOL"].astype(str).str.strip().str.upper().map(dividend_map),
                    errors="coerce",
                )
                if "SYMBOL" in df.columns else float("nan")
            )
            if "PE" in cols:
                cols.insert(cols.index("PE") + 1, "DIVIDEND")
            else:
                cols.append("DIVIDEND")
            df = df[cols]
            cols_format = {
                "DATE": ("date", "format"),
                "TOTAL VALUE": ("float",),
                "PRICE": ("float",),
                "PNL RATIO": ("ratio", "format"),
                "VOLUME": ("float",),
                "INDUSTRY": ("text",),
                "PE": ("float",),
                "DIVIDEND": ("percent_signed",),
                "TYPE": ("text", "format"),
            }
            stock_list = data.get("s", [])
            symbol_order = {sym: i for i, sym in enumerate(stock_list)}
            df["_order"] = df["SYMBOL"].map(symbol_order)
            df = (
                df.sort_values(["_order", "DATE"], ascending=[True, False])
                .groupby("SYMBOL", sort=False, as_index=False)
                .head(1)
            )
            df = df.drop(columns=["_order"])
            trade_date = get_default_date(market)
            return make_dash_format_table(df, cols_format, market, trade_date, "trade")

        # ---------- 更新股票摘要 ----------
        @self.app.callback(
            Output("backtest-stock-summary", "children"),
            Input("backtest-stocks", "value"),
            Input("backtest-market", "value"),
            Input("backtest-date", "date"),
            prevent_initial_call=False,
        )
        def update_stock_summary(stocks_str, market, date_str):
            if not stocks_str:
                return "Please enter stock symbols."
            stock_list = [s.strip().upper() for s in stocks_str.split(",") if s.strip()]
            if not stock_list:
                return "Please enter valid stock symbols."

            try:
                dt = datetime.strptime(date_str, "%Y-%m-%d").strftime("%Y%m%d")

                # 1. 读取行业及板块信息
                f_industry = FINANCE_ROOT / (
                    "cnstockinfo/industry.csv"
                    if market == "cn"
                    else "usstockinfo/industry.csv"
                )
                df_industry = pd.DataFrame(columns=["symbol", "sector", "industry"])
                if f_industry.exists():
                    cols_to_read = ["symbol", "industry"]
                    temp_df = pd.read_csv(f_industry, nrows=1)
                    if "sector" in temp_df.columns:
                        cols_to_read.append("sector")

                    df_industry = pd.read_csv(
                        f_industry, usecols=cols_to_read, dtype=str
                    )
                    df_industry = df_industry[df_industry["symbol"].isin(stock_list)]

                # 2. 读取最新股票名称、市值与 PE
                f_latest = FINANCE_ROOT / (
                    f"cnstockinfo/stock_{dt}.csv"
                    if market == "cn"
                    else f"usstockinfo/stock_{dt}.csv"
                )
                df_latest = pd.DataFrame(
                    columns=["symbol", "name", "total_value", "pe"]
                )
                if f_latest.exists():
                    cols_to_read = ["symbol", "name"]
                    temp_df = pd.read_csv(f_latest, nrows=1)
                    for col in ["total_value", "pe"]:
                        if col in temp_df.columns:
                            cols_to_read.append(col)

                    df_latest = pd.read_csv(f_latest, usecols=cols_to_read, dtype=str)
                    df_latest = df_latest[df_latest["symbol"].isin(stock_list)]

                # 3. 合并数据
                df = pd.merge(df_industry, df_latest, on="symbol", how="outer")
                df = df.dropna(subset=["symbol"]).copy()

                # 补全缺失值方便排序
                df["sector"] = df["sector"].fillna("-")
                df["industry"] = df["industry"].fillna("-")

                # 转换 PE 为数值辅助排序 (把无法转为 float 的或 NaN 设置为无穷大 inf，排在最后)
                def parse_pe_num(val):
                    try:
                        num = float(val)
                        return num if not np.isnan(num) else float("inf")
                    except (ValueError, TypeError):
                        return float("inf")

                df["_pe_num"] = df["pe"].apply(parse_pe_num)

                # ---------------- 先按 Sector 分组，组内按 PE 升序 ----------------
                df["_sector_sort"] = df["sector"].apply(
                    lambda x: "zzz" if x == "-" else x
                )
                df["_industry_sort"] = df["industry"].apply(
                    lambda x: "zzz" if x == "-" else x
                )
                df = df.sort_values(
                    by=["_sector_sort", "_industry_sort", "_pe_num"],
                    ascending=[True, True, True],
                )

                if df.empty:
                    return "No information found for the given symbols."

                # 4. 生成纯 HTML 字符串给 dcc.Markdown 渲染
                df_list = df.to_dict("records")
                total_rows = len(df_list)

                html_lines = [
                    '<table class="custom-symbol-table">',
                    "  <thead>",
                    "    <tr>",
                    "      <th>Symbol/Name</th>",
                    "      <th>Sector</th>",
                    "      <th>MCap</th>",
                    "      <th>PE</th>",
                    "    </tr>",
                    "  </thead>",
                    "  <tbody>",
                ]

                for i, row in enumerate(df_list):
                    sym = row["symbol"]
                    name = row.get("name", "-") if pd.notna(row.get("name")) else "-"
                    industry = (
                        row.get("industry", "-")
                        if pd.notna(row.get("industry"))
                        else "-"
                    )
                    sector = (
                        row.get("sector", "-") if pd.notna(row.get("sector")) else "-"
                    )

                    # PE 格式化
                    pe_num = row["_pe_num"]
                    pe_str = f"{int(round(pe_num))}" if pe_num != float("inf") else "-"

                    # 市值格式化
                    val_raw = row.get("total_value")
                    try:
                        val_num = float(val_raw)
                        val_str = (
                            f"{val_num / 1e8:.1f}亿"
                            if val_num >= 1e8
                            else f"{val_num / 1e4:.0f}万"
                        )
                    except (ValueError, TypeError):
                        val_str = "-"

                    cat_str = (
                        f"{sector}-<b>{industry}</b>"
                        if sector != "-"
                        else f"<b>{industry}</b>"
                    )

                    # 判断是否是当前 Sector 的最后一行，用来打标记画分割线
                    is_group_end = (i == total_rows - 1) or (
                        df_list[i + 1]["sector"] != sector
                    )
                    tr_class = ' class="sector-group-end"' if is_group_end else ""

                    row_html = (
                        f"    <tr{tr_class}>"
                        f"<td>{sym}-<b>{name}</b></td>"
                        f"<td>{cat_str}</td>"
                        f"<td><b>{val_str}</b></td>"
                        f"<td><b>{pe_str}</b></td>"
                        f"</tr>"
                    )
                    html_lines.append(row_html)

                html_lines.append("  </tbody>")
                html_lines.append("</table>")

                return "\n".join(html_lines)

            except Exception as e:
                print(f"Error updating stock summary: {e}")
                return f"Error loading stock info: {e}"

    # ---------- 布局构建 ----------
    def build_control_panel(self):
        default_date = get_default_date("cn")
        return html.Div(
            [
                html.Section(
                    [
                        html.H2("Run setup", className="backtest-panel-heading"),
                        html.Div(
                            [
                                html.Fieldset(
                                    [
                                        html.Legend("Market"),
                                        dcc.RadioItems(
                                            id="backtest-market",
                                            options=[
                                                {"label": "A-shares", "value": "cn"},
                                                {"label": "US equities", "value": "us"},
                                            ],
                                            value=None,
                                            inline=True,
                                            className="backtest-market-picker",
                                        ),
                                    ],
                                    className="backtest-market-control",
                                ),
                                html.Div(
                                    [
                                        html.Label("As-of date", htmlFor="backtest-date"),
                                        dcc.DatePickerSingle(
                                            id="backtest-date",
                                            date=datetime.strptime(default_date, "%Y%m%d").date() if default_date else None,
                                            display_format="YYYY-MM-DD",
                                            placeholder="Select date",
                                            className="custom-date-picker backtest-label",
                                        ),
                                    ],
                                    className="backtest-date-control",
                                ),
                            ],
                            className="backtest-input-grid",
                        ),
                        html.Div(
                            [
                                html.Label("Symbols", htmlFor="backtest-stocks"),
                                dcc.Input(
                                    id="backtest-stocks",
                                    type="text",
                                    value="SZ002077,SZ002119",
                                    placeholder="e.g. SZ002077, SZ002119",
                                    className="backtest-label custom-input",
                                    autoComplete="off",
                                    spellCheck=False,
                                ),
                                html.P("Separate stock codes or company names with commas.",
                                       className="backtest-help"),
                            ],
                            className="backtest-symbol-field",
                        ),
                        html.Div(
                            [
                                html.Button(
                                    "Run Backtest",
                                    id="backtest-run",
                                    n_clicks=0,
                                    className="bt-run",
                                ),
                                html.Div(
                                    [
                                        html.Span(className="backtest-status-dot", **{"aria-hidden": "true"}),
                                        html.Div("Ready to run", id="backtest-status", role="status"),
                                    ],
                                    className="backtest-status-box",
                                ),
                            ],
                            className="backtest-run-controls",
                        ),
                        html.Div(
                            html.Div(className="backtest-progress-track"),
                            id="backtest-progress",
                            role="progressbar",
                            **{"aria-label": "Backtest in progress"},
                            style={"display": "none"},
                        ),
                    ],
                    className="backtest-panel backtest-setup",
                ),
                html.Section(
                    [
                        html.Div(
                            [
                                html.H2("Selected instruments", className="backtest-panel-heading"),
                                html.Div(
                                    [
                                        html.Button("‹", id="backtest-prev", n_clicks=0,
                                                    **{"aria-label": "Previous symbol group"}),
                                        html.Button("Load list", id="backtest-refresh", n_clicks=0, title="Reload current symbol group",
                                                    **{"aria-label": "Reload current symbol group"}),
                                        html.Button("›", id="backtest-next", n_clicks=0,
                                                    **{"aria-label": "Next symbol group"}),
                                    ],
                                    className="backtest-list-nav",
                                    role="group",
                                    **{"aria-label": "Symbol groups"},
                                ),
                            ],
                            className="backtest-panel-toolbar",
                        ),
                        dcc.Markdown(
                            id="backtest-stock-summary",
                            className="backtest-instruments symbol_summary_box",
                            dangerously_allow_html=True,
                            children="Loading instrument details…",
                        ),
                        html.P("Use the arrows to browse the market’s dynamic list.", className="backtest-help"),
                    ],
                    className="backtest-panel backtest-selection",
                ),
            ],
            className="backtest-setup-grid",
        )

    def build_annual_return_card(self):
        return html.Details(
            [
                html.Summary(html.H6("Returns & drawdowns", className="subtitle padded")),
                html.P(
                    "Review cumulative returns and portfolio drawdown over the test period.",
                    className="text-secondary small page-sub-desc",
                ),
                html.Div(
                    [
                        html.Div(
                            className="chart-container",
                            children=[
                                dcc.Loading(
                                    id="loading-backtest-pnl",
                                    type="circle",
                                    delay_hide=1000,
                                    color="var(--blue-line-color)",
                                    fullscreen=False,
                                    children=html.Div(
                                        id="backtest-pnl-chart",
                                        style={
                                            "margin": 0,
                                            "padding": 0,
                                            "width": "100%",
                                            "height": "100%",
                                        },
                                    ),
                                )
                            ],
                        ),
                        html.Div(
                            id="backtest-annual-return-metrics",
                            className="annual-return-metrics",
                            style={"display": "none"},
                        ),
                    ],
                    className="annual-return-layout",
                    style={
                        "display": "grid",
                        "width": "100%",
                    },
                ),
            ],
            id="backtest-returns",
            className="backtest-result-card backtest-chart-card annual-return-card",
            open=True,
        )

    def build_kline_card(self):
        return html.Details(
            [
                html.Summary(html.H6("Candlestick charts & trade signals", className="subtitle padded")),
                html.P(
                    "Inspect price action with historical buy and sell signals.",
                    className="text-secondary small page-sub-desc",
                ),
                html.Div(
                    className="chart-container",
                    children=[
                        dcc.Loading(
                            id="loading-backtest-kline",
                            type="circle",
                            delay_hide=1000,
                            color="var(--blue-line-color)",
                            fullscreen=False,
                            children=[
                                html.Div(
                                    id="backtest-kline-charts",
                                    style={
                                        "margin": 0,
                                        "padding": 0,
                                        "width": "100%",
                                        "height": "100%",
                                        "overflowY": "visible",
                                    },
                                )
                            ],
                        )
                    ],
                    style={"display": "block", "width": "100%"},
                ),
            ],
            id="backtest-candlesticks",
            className="backtest-result-card backtest-chart-card",
            open=True,
        )

    def build_trade_log_card(self):
        return html.Section(
            [
                html.H6("Trade log", className="subtitle padded"),
                html.P(
                    "Latest recorded trade for each instrument.",
                    className="text-secondary small page-sub-desc",
                ),
                html.Div(
                    dcc.Loading(
                        id="loading-backtest-table",
                        type="circle",
                        delay_hide=1000,
                        color="var(--blue-line-color)",
                        target_components={"backtest-trade-table": "children"},
                        children=html.Div(id="backtest-trade-table"),
                    ),
                    className="table_custom",
                ),
            ],
            id="backtest-trades",
            className="backtest-table-card backtest-result-card",
        )

    def get_layout(self):

        return html.Div(
            [
                dcc.Store(id="backtest-data", data=None),
                dcc.Store(id="backtest-full-list", data=[]),
                dcc.Store(id="backtest-page", data=0),
                html.Header(
                    [
                        html.H1("Backtest"),
                        html.P("Test a strategy on historical market data and review its trades and returns."),
                    ],
                    className="backtest-heading",
                ),
                self.build_control_panel(),
                html.Section(
                    [
                        html.H2("Results"),
                        html.P("Run a backtest to see returns, drawdowns, candlestick charts, and trades.",
                               className="backtest-empty-ready"),
                        html.P("Results will appear after this run completes.", className="backtest-empty-running"),
                    ],
                    id="backtest-empty",
                    className="backtest-panel backtest-empty",
                ),
                html.Section(
                    [
                        html.Header(
                            [
                                html.Div(
                                    [
                                        html.H2("Results"),
                                        html.P(id="backtest-result-context", className="backtest-result-context"),
                                    ],
                                ),
                                html.Nav(
                                    [
                                        html.A("Returns", href="#backtest-returns"),
                                        html.A("Candlesticks", href="#backtest-candlesticks"),
                                        html.A("Trade log", href="#backtest-trades"),
                                    ],
                                    **{"aria-label": "Backtest results"},
                                ),
                            ],
                            className="backtest-results-heading",
                        ),
                        html.Div(id="backtest-result-metrics", className="backtest-result-metrics"),
                        self.build_annual_return_card(),
                        self.build_kline_card(),
                        self.build_trade_log_card(),
                        build_analysis_panel(BACKTEST_ANALYSIS_SCOPE, None),
                    ],
                    id="backtest-results",
                    className="backtest-results",
                    hidden=True,
                ),
            ],
            className="page backtest-page",
        )
