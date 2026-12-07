#!/usr/bin/env python3
"""回测分析页面 - 异步轮询版（单任务，30秒轮询，页面刷新状态恢复）"""

from dash import dcc, html, Input, Output, State, callback, no_update, callback_context
import dash_bootstrap_components as dbc
import pandas as pd
import numpy as np
from datetime import datetime
import multiprocessing
from multiprocessing import Manager

from finance.dashreport.chart_builder import ChartBuilder
from finance.dashreport.pages.chart_callback import ChartCallback
from finance.dashreport.utils import Header, make_dash_format_table
from finance.utility.toolkit import ToolKit
from finance.utility.backtrader_exec import BacktraderExec
from finance.utility.tickerinfo import TickerInfo
from finance import FINANCE_ROOT
from finance.dashreport.data_loader import ReportDataLoader
from finance.dashreport.pages.common_prompt_presets import common_prompt_buttons
from threading import Lock
from collections import defaultdict

BACKTEST_LOCK = Lock()

# 固定任务ID (单任务模式)
SINGLE_TASK_ID = "SINGLE_BACKTEST_TASK"

# 跨进程任务状态存储 (使用 Manager)
_manager = Manager()
task_state = _manager.dict()
task_state["status"] = "idle"  # idle, running, done, failed
task_state["result"] = None
task_state["error"] = None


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
def run_bt_task(stock_list, date_str, market):
    """在子进程中执行回测并更新 task_state"""
    try:
        pnl, c, tv = run_bt(stock_list, date_str, market)
        tr, pos_detail_df = load_logs(stock_list, date_str, market)

        hist_data = load_hist(stock_list, date_str, market)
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
        data = {
            "pnl": pnl_data,
            "tr": tr,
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
        }
        task_state["status"] = "done"
        task_state["result"] = data
    except Exception as e:
        import traceback

        traceback.print_exc()
        task_state["status"] = "failed"
        task_state["error"] = str(e)


# ---------- 原有业务函数（保持不变）----------
def run_bt(stocks, dt, m):
    return BacktraderExec(
        f"{m}_backtest", dt, test=True, stocklist=stocks
    ).run_strategy()


def load_logs(stocks, dt, m):
    f = FINANCE_ROOT / (
        "cnstockinfo/cn_backtest_trade_logs.csv"
        if m == "cn"
        else "usstockinfo/us_backtest_trade_logs.csv"
    )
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
    # 最新股票信息
    f_latest_info = FINANCE_ROOT / (
        f"cnstockinfo/stock_{dt}.csv" if m == "cn" else f"usstockinfo/stock_{dt}.csv"
    )
    if f_latest_info.exists():
        df_latest = pd.read_csv(
            f_latest_info,
            usecols=["symbol", "name", "total_value", "pe", "close"],
            dtype=str,
        )
        df_latest = df_latest[df_latest["symbol"].isin(stocks)]
    else:
        df_latest = pd.DataFrame(
            columns=["symbol", "name", "total_value", "pe", "close"]
        )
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
        df_logs = df_logs.merge(df_latest, on="symbol", how="left")
        df_logs["industry"] = df_logs["industry"].fillna("-")
        df_logs["total_value"] = (
            pd.to_numeric(df_logs["total_value"], errors="coerce") / 100000000
        ).round(2)
        df_logs["total_value"] = df_logs["total_value"].fillna("-")
        df_logs["pe"] = (
            pd.to_numeric(df_logs["pe"], errors="coerce").round(2).fillna("-")
        )
        # 1. 先将 close 和 price 强制转换为数值类型
        df_logs["close"] = pd.to_numeric(df_logs["close"], errors="coerce")
        df_logs["price"] = pd.to_numeric(df_logs["price"], errors="coerce")

        # 2. 计算基础盈亏比例
        calc_ratio = (df_logs["close"] - df_logs["price"]) / df_logs["price"]

        # 3. 根据 type == "Buy" 条件赋值，不满足条件的设为 "-"
        df_logs["pnl_ratio"] = np.where(df_logs["type"] == "Buy", calc_ratio, "-")
        logs = df_logs.to_dict("records")
    # 持仓明细
    pos_path = FINANCE_ROOT / (
        "cnstockinfo/cn_backtest_position_detail.csv"
        if m == "cn"
        else "usstockinfo/us_backtest_position_detail.csv"
    )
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


def load_hist(stocks, dt, m):
    return (
        TickerInfo(dt, f"{m}_backtest").get_backtrader_data_feed_testonly(stocks) or []
    )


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


def get_end_date_from_prefix(prefix: str) -> str:
    data = ReportDataLoader.load(prefix=prefix, datasets=("overall",))
    df_overall = data.get("overall")
    if df_overall is not None and not df_overall.empty:
        end_date = df_overall.at[0, "end_date"]
        if isinstance(end_date, pd.Timestamp):
            return end_date.strftime("%Y%m%d")
        else:
            return str(end_date).replace("-", "")
    return datetime.now().strftime("%Y%m%d")


def get_default_date(market="cn"):
    try:
        return get_end_date_from_prefix(market)
    except Exception:
        try:
            if market == "us":
                return ToolKit.get_us_latest_trade_date(0)
            else:
                return ToolKit.get_cn_latest_trade_date(0)
        except:
            return datetime.now().strftime("%Y%m%d")


class BacktestPage:
    def __init__(self, app, market="cn"):
        self.app = app
        self.market = market
        self.cb = ChartBuilder()
        self.register_callbacks()

    def register_callbacks(self):
        # ---------- 1. 初始化日期 ----------
        @callback(
            Output("backtest-date", "date"),
            Input("backtest-market", "value"),
            prevent_initial_call=False,
        )
        def init_date(market):
            default = get_default_date(market or "cn")
            if default:
                return datetime.strptime(default, "%Y%m%d").strftime("%Y-%m-%d")
            return no_update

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

        # ---------- 4. 页面刷新恢复状态（单次触发）----------
        @callback(
            [
                Output("backtest-task-id", "data"),
                Output("backtest-run", "disabled"),
                Output("backtest-run", "children"),
                Output("backtest-run", "className"),
                Output("backtest-progress", "style"),
                Output("backtest-status", "children"),
                Output("backtest-poll-interval", "disabled"),
                Output("backtest-data", "data"),
            ],
            Input("backtest-recover-trigger", "n_intervals"),
            prevent_initial_call=False,
        )
        def recover_state(n):
            status = task_state.get("status", "idle")
            # 锁清理：如果任务不在运行中，但锁被意外占用，则强制释放
            if status != "running" and BACKTEST_LOCK.locked():
                BACKTEST_LOCK.release()
                print("WARNING: Residual lock detected; forcibly released.")
            if status == "running":
                # 任务仍在运行中
                return (
                    SINGLE_TASK_ID,
                    True,
                    "Backtesting…",
                    "btn btn-primary backtest-label progress-btn running",
                    {"display": "block"},
                    "Backtest task submitted, running in background...",
                    False,
                    None,
                )
            elif status == "done":
                result = task_state.get("result")
                if result:
                    returns = result.get("returns", 0)
                    status_text = f"Backtest completed | Return: {returns:+.2f}% | Cash: {result['c']:,.0f} | Total: {result['tv']:,.0f}"
                    # 任务已完成，重置状态为 idle（便于下次提交）
                    task_state["status"] = "idle"
                    return (
                        None,
                        False,
                        "Run Backtest",
                        "btn btn-primary backtest-label progress-btn",
                        {"display": "none"},
                        status_text,
                        True,
                        result,
                    )
            elif status == "failed":
                error = task_state.get("error", "unknown error")
                task_state["status"] = "idle"
                return (
                    None,
                    False,
                    "Run Backtest",
                    "btn btn-primary backtest-label progress-btn",
                    {"display": "none"},
                    f"Backtest failed: {error}",
                    True,
                    None,
                )
            # idle 或其他
            return (
                None,
                False,
                "Run Backtest",
                "btn btn-primary backtest-label progress-btn",
                {"display": "none"},
                "",
                True,
                None,
            )

        # ---------- 5. 提交回测任务 ----------
        @callback(
            [
                Output("backtest-task-id", "data", allow_duplicate=True),
                Output("backtest-run", "disabled", allow_duplicate=True),
                Output("backtest-run", "children", allow_duplicate=True),
                Output("backtest-run", "className", allow_duplicate=True),
                Output("backtest-progress", "style", allow_duplicate=True),
                Output("backtest-status", "children", allow_duplicate=True),
                Output("backtest-poll-interval", "disabled", allow_duplicate=True),
            ],
            Input("backtest-run", "n_clicks"),
            [
                State("backtest-market", "value"),
                State("backtest-date", "date"),
                State("backtest-stocks", "value"),
            ],
            prevent_initial_call=True,
        )
        def submit_backtest(n_clicks, market, date, stocks):
            if not n_clicks or not stocks:
                return (
                    no_update,
                    no_update,
                    no_update,
                    no_update,
                    no_update,
                    no_update,
                    no_update,
                )
            # 防御：如果锁被占用但任务状态不是 running，强制释放锁
            if BACKTEST_LOCK.locked() and task_state.get("status") != "running":
                BACKTEST_LOCK.release()
                print("WARNING: Clean up residual locks before committing.")
            if not BACKTEST_LOCK.acquire(blocking=False):
                return (
                    None,
                    False,
                    "Run Backtest",
                    "btn btn-primary backtest-label progress-btn",
                    {"display": "none"},
                    "System is currently running backtest, please wait",
                    True,
                )
            stock_list = [s.strip().upper() for s in stocks.split(",") if s.strip()]
            if not stock_list:
                BACKTEST_LOCK.release()
                return (
                    None,
                    False,
                    "Run Backtest",
                    "btn btn-primary backtest-label progress-btn",
                    {"display": "none"},
                    "Please enter valid stock codes",
                    True,
                )
            try:
                date_obj = datetime.strptime(date, "%Y-%m-%d")
                date_str = date_obj.strftime("%Y%m%d")
                # 按照统一规则对输入列表做一次排序
                stock_list = sort_symbols_by_sector_pe(stock_list, market, date)
                # 重置任务状态
                task_state["status"] = "running"
                task_state["result"] = None
                task_state["error"] = None
                # 启动子进程
                p = multiprocessing.Process(
                    target=run_bt_task, args=(stock_list, date_str, market)
                )
                p.start()
                # 注意：锁不释放，等待任务完成后释放
                return (
                    SINGLE_TASK_ID,
                    True,
                    "Backtesting…",
                    "btn btn-primary backtest-label progress-btn running",
                    {"display": "block"},
                    "Backtest task submitted, running in background...",
                    False,
                )
            except Exception as e:
                BACKTEST_LOCK.release()
                print(f"Failed to submit task: {e}")
                return (
                    None,
                    False,
                    "Run Backtest",
                    "btn btn-primary backtest-label progress-btn",
                    {"display": "none"},
                    f"Failed to submit task: {e}",
                    True,
                )

        # ---------- 6. 轮询任务状态（30秒）----------
        @callback(
            [
                Output("backtest-data", "data", allow_duplicate=True),
                Output("backtest-status", "children", allow_duplicate=True),
                Output("backtest-run", "disabled", allow_duplicate=True),
                Output("backtest-run", "children", allow_duplicate=True),
                Output("backtest-run", "className", allow_duplicate=True),
                Output("backtest-progress", "style", allow_duplicate=True),
                Output("backtest-poll-interval", "disabled", allow_duplicate=True),
                Output("backtest-task-id", "data", allow_duplicate=True),
            ],
            Input("backtest-poll-interval", "n_intervals"),
            State("backtest-task-id", "data"),
            prevent_initial_call=True,
        )
        def poll_backtest_result(n_intervals, stored_task_id):
            if stored_task_id != SINGLE_TASK_ID:
                return (
                    None,
                    "",
                    False,
                    "Run Backtest",
                    "btn btn-primary backtest-label progress-btn",
                    {"display": "none"},
                    True,
                    no_update,
                )
            status = task_state.get("status", "idle")
            if status == "running":
                # 任务未完成：无需更新任何前端组件（提示文本保持不变）
                return [no_update] * 8
            elif status == "done":
                result = task_state.get("result")
                if result:
                    returns = result.get("returns", 0)
                    status_text = f"Backtest completed | Return: {returns:+.2f}% | Cash: {result['c']:,.0f} | Total: {result['tv']:,.0f}"
                    BACKTEST_LOCK.release()
                    task_state["status"] = "idle"
                    return (
                        result,
                        status_text,
                        False,
                        "Run Backtest",
                        "btn btn-primary backtest-label progress-btn",
                        {"display": "none"},
                        True,
                        None,
                    )
            elif status == "failed":
                error = task_state.get("error", "Unknown error")
                BACKTEST_LOCK.release()
                task_state["status"] = "idle"
                return (
                    None,
                    f"Backtest failed: {error}",
                    False,
                    "Run Backtest",
                    "btn btn-primary backtest-label progress-btn",
                    {"display": "none"},
                    True,
                    None,
                )
            # 其他情况，禁用轮询
            return (
                None,
                "",
                False,
                "Run Backtest",
                "btn btn-primary backtest-label progress-btn",
                {"display": "none"},
                True,
                no_update,
            )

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
                    "aspectRatio": 1.6 if width <= 550 else 2.2,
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
            df = df[[v for k, v in rename_map.items() if v in df.columns]]
            cols_format = {
                "DATE": ("date", "format"),
                "PRICE": ("float",),
                "PNL RATIO": ("ratio", "format"),
                "VOLUME": ("float",),
                "INDUSTRY": ("text",),
                "PE": ("text",),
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
            market = data.get("market", "cn")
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
        default_date_str = get_default_date("cn")
        default_date = (
            datetime.strptime(default_date_str, "%Y%m%d").date()
            if default_date_str
            else None
        )
        return dbc.Container(
            [
                html.H6("Backtest Analysis", className="subtitle padded"),
                html.P(
                    "Choose a market, date, and symbols to configure a backtest.",
                    className="text-secondary small page-sub-desc",
                ),
                html.Div(
                    [
                        html.Div(
                            [
                                html.Label(
                                    "Markets", className="backtest_fst_label label_text"
                                ),
                                dcc.RadioItems(
                                    id="backtest-market",
                                    options=[
                                        {"label": "A-Share", "value": "cn"},
                                        {"label": "US Stock", "value": "us"},
                                    ],
                                    value=None,
                                    inline=True,
                                    className="custom-date-picker backtest-label",
                                ),
                            ],
                            style={
                                "display": "inline-flex",
                                "alignItems": "baseline",
                                "marginRight": "5px",
                                "flexShrink": 0,
                            },
                        ),
                        html.Div(
                            [
                                html.Label("Date", className="label_text"),
                                dcc.DatePickerSingle(
                                    id="backtest-date",
                                    date=default_date,
                                    display_format="YYYY-MM-DD",
                                    placeholder="Select Date",
                                    className="custom-date-picker backtest-label",
                                    style={
                                        "width": "auto",
                                        "minWidth": "120px",
                                        "marginLeft": "5px",
                                        "zIndex": 1050,
                                    },
                                ),
                            ],
                            style={
                                "display": "inline-flex",
                                "alignItems": "center",
                                "flexShrink": 0,
                                "marginLeft": "10px",
                            },
                        ),
                    ],
                    style={"flexWrap": "nowrap"},
                ),
                # ---------- 新增：股票摘要栏 ----------
                dbc.Row(
                    dbc.Col(
                        dcc.Markdown(
                            id="backtest-stock-summary",
                            className="backtest-label symbol_summary_box",
                            dangerously_allow_html=True,
                            style={
                                "height": "auto",  # 随内容垂直自动扩展高度
                                "whiteSpace": "pre",
                                "width": "100%",
                                "overflow": "auto",
                            },
                            children="Loading stock info...",
                        ),
                        width=12,
                    ),
                    className="mb-1",
                ),
                # ------------------------------------
                dbc.Row(
                    [
                        dbc.Col(
                            [
                                # html.Label("Symbol"),
                                html.Label(" "),
                                html.Div(
                                    [
                                        dcc.Input(
                                            id="backtest-stocks",
                                            type="text",
                                            value="SZ002077,SZ002119",
                                            className="backtest-label custom-input",
                                            style={
                                                "flex": 1,
                                                "marginRight": "12px",
                                                "minWidth": "30%",
                                            },
                                        ),
                                        html.Div(
                                            [
                                                html.Button(
                                                    "\u27e8",
                                                    id="backtest-prev",
                                                    n_clicks=0,
                                                    className="btn btn-light backtest-label nav-btn left",
                                                ),
                                                html.Button(
                                                    "Refresh",
                                                    id="backtest-refresh",
                                                    n_clicks=0,
                                                    className="btn btn-secondary backtest-label nav-btn middle",
                                                ),
                                                html.Button(
                                                    "\u27e9",
                                                    id="backtest-next",
                                                    n_clicks=0,
                                                    className="btn btn-light backtest-label nav-btn right",
                                                ),
                                            ],
                                            style={
                                                "display": "flex",
                                                "flex": "0 0 auto",
                                            },
                                        ),
                                    ],
                                    style={
                                        "display": "flex",
                                        "alignItems": "flex-start",
                                        "width": "100%",
                                        "flexWrap": "nowrap",
                                    },
                                ),
                            ],
                            xs=12,
                            sm=8,
                            md=8,
                            lg=9,
                            style={"marginTop": "0px"},
                        ),
                        dbc.Col(
                            [
                                html.Label(" "),
                                html.Button(
                                    "Run Backtest",
                                    id="backtest-run",
                                    n_clicks=0,
                                    className="btn btn-primary backtest-label progress-btn btn-backtest",
                                    style={"width": "100%"},
                                ),
                            ],
                            xs=12,
                            sm=4,
                            md=4,
                            lg=3,
                        ),
                    ],
                    className="backtest-label",
                ),
                html.Div(
                    id="backtest-status",
                    style={
                        "marginTop": "5px",
                        "marginBottom": "-6px",
                        "marginLeft": "2px",
                        "color": "#666",
                    },
                    className="page-sub-desc",
                ),
                html.Div(
                    id="backtest-progress", style={"display": "none"}
                ),  # 隐藏进度条容器
                html.Div(
                    [
                        dcc.Store(
                            id="backtest-task-id", storage_type="local", data=None
                        ),
                        dcc.Interval(
                            id="backtest-poll-interval", interval=5000, disabled=True
                        ),
                        dcc.Interval(
                            id="backtest-recover-trigger",
                            interval=100,
                            n_intervals=0,
                            max_intervals=1,
                        ),
                    ],
                    style={"display": "none"},
                ),
            ],
            fluid=True,
        )

    def build_annual_return_card(self):
        return html.Div(
            [
                html.Button(
                    html.H6(["Returns & Drawdowns ‹"], className="subtitle padded"),
                    id={"type": "collapse-btn", "page": "backtest", "index": 0},
                    style={
                        "backgroundColor": "transparent",
                        "border": "none",
                        "padding": 0,
                        "cursor": "pointer",
                        "width": "100%",
                        "textAlign": "left",
                    },
                ),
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
                    id={"type": "collapsible", "page": "backtest", "index": 0},
                    className="annual-return-layout",
                    style={
                        "display": "grid",
                        "width": "100%",
                    },
                ),
            ],
            className="twelve columns annual-return-card",
        )

    def build_kline_card(self):
        return html.Div(
            [
                html.Button(
                    html.H6(
                        ["Candlestick with Buy/Sell Signals ‹"],
                        className="subtitle padded",
                    ),
                    id={"type": "collapse-btn", "page": "backtest", "index": 1},
                    style={
                        "backgroundColor": "transparent",
                        "border": "none",
                        "padding": 0,
                        "cursor": "pointer",
                        "width": "100%",
                        "textAlign": "left",
                    },
                ),
                html.P(
                    "Inspect price action with historical buy and sell signals.",
                    className="text-secondary small page-sub-desc",
                ),
                html.Div(
                    className="chart-container",
                    id={"type": "collapsible", "page": "backtest", "index": 1},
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
            className="twelve columns",
        )

    def build_trade_log_card(self):
        return html.Div(
            className="row",
            children=[
                html.Div(
                    className="twelve columns",
                    children=[
                        html.H6("Trade Log", className="subtitle padded"),
                        html.P(
                            "Review executed trades, entry prices, dates, and returns.",
                            className="text-secondary small page-sub-desc",
                        ),
                        html.Div(
                            [
                                dcc.Loading(
                                    id="loading-backtest-table",
                                    type="circle",
                                    delay_hide=1000,
                                    color="var(--blue-line-color)",
                                    children=html.Div(id="backtest-trade-table"),
                                )
                            ],
                            className="table_custom",
                            style={
                                "maxHeight": "400px",
                                "marginBottom": "20px",
                            },
                        ),
                    ],
                )
            ],
        )

    def get_layout(self):

        # 3. 构建 AI 分析文本框容器
        ai_summary_section = html.Div(
            id="ai_summary_wrapper",
            style={
                "position": "relative",
                "display": "none",
                "marginBottom": "20px",  # 与下方内容保持间距
            },
            children=[
                # ─── 1. 独立动画层：绝对定位拉满，用 Flex 让转圈绝对居中 ───
                html.Div(
                    style={
                        "position": "absolute",
                        "top": 0,
                        "left": 0,
                        "right": 0,
                        "bottom": 0,
                        "display": "flex",
                        "justifyContent": "center",
                        "alignItems": "center",
                        "zIndex": 20,
                        "pointerEvents": "none",
                    },
                    children=[
                        dcc.Loading(
                            id="loading_ai_summary_wrapper",
                            type="circle",
                            color="var(--blue-line-color)",
                            delay_hide=2000,
                            parent_style={"display": "contents"},
                            style={"position": "static", "transform": "none"},
                            children=html.Div(id="ai_summary_loading_trigger"),
                        ),
                    ],
                ),
                dcc.Store(id="store_selected_cell_info", data=None),
                dcc.Store(id="ai_is_loading", data=False),
                dcc.Store(id="ai_summary_done", data=False),
                dcc.Interval(
                    id="ai_polling_timer",
                    interval=2000,
                    n_intervals=0,
                    disabled=True,  # 默认静默
                ),
                # ─── 3. 富文本回复与独立的自定义 prompt 输入 ───
                html.Div(
                    id="ai_summary_container",
                    className="ai-analysis-panel",
                    style={
                        "height": "auto",  # 随内容垂直自动扩展高度
                        "whiteSpace": "pre-wrap",
                        "width": "100%",
                        "lineHeight": "1.6",
                    },
                    children=[
                        html.Div(
                            "Select a stock name to view its AI summary.",
                            id="ai_summary_display",
                            className="ai-summary-display ai-summary-placeholder",
                        ),
                        html.Div(
                            html.Button(
                                "AI Analysis",
                                id="global_btn_ai_summary",
                                className="ai-analysis-btn",
                                style={
                                    "display": "none",
                                    "cursor": "pointer",
                                },
                            ),
                            className="ai-summary-action-row",
                        ),
                        html.Details(
                            [
                                html.Summary("Custom prompt (optional)"),
                                dcc.Textarea(
                                    id="ai_summary_box",
                                    value="",
                                    placeholder="Type a custom prompt to override the default analysis.",
                                    rows=1,
                                    className="ai-summary-editor",
                                ),
                                html.Div(
                                    common_prompt_buttons(),
                                    className="ai-summary-prompt-presets",
                                ),
                            ],
                            className="ai-summary-prompt-editor",
                        ),
                    ],
                ),
            ],
        )
        return html.Div(
            [
                dcc.Store(id="backtest-data", data=None),
                dcc.Store(id="backtest-full-list", data=[]),
                dcc.Store(id="backtest-page", data=0),
                # Header(self.app),
                html.Div(
                    [
                        self.build_control_panel(),
                        self.build_annual_return_card(),
                        self.build_kline_card(),
                        self.build_trade_log_card(),
                        ai_summary_section,
                    ],
                    className="sub_page",
                ),
            ],
            className="page",
        )
