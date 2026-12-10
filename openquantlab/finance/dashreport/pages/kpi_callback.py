from datetime import datetime, time, timedelta

import pandas as pd
from dash import html, Input, Output, callback, MATCH
from dash.exceptions import PreventUpdate
from finance.dashreport.data_loader import ReportDataLoader
from finance.utility.toolkit import ToolKit
import numpy as np


_MARKET_CLOCKS = {
    "cn": ("CST", 8),
    "cn_dynamic": ("CST", 8),
    "us": ("EST", -5),
    "us_dynamic": ("EST", -5),
}


def _market_data_status(page, data_end_date, now=None):
    """Return the freshness/session label for the market's latest daily data."""
    parsed_date = pd.to_datetime(data_end_date, errors="coerce")
    if pd.isna(parsed_date):
        return "Pending update"
    data_date = parsed_date.date()

    now = now or datetime.now()
    is_us_market = str(page).startswith("us")
    market_now = now - timedelta(hours=12) if is_us_market else now
    is_trade_date = (
        ToolKit.is_us_trade_date if is_us_market else ToolKit.is_cn_trade_date
    )
    today = market_now.date()
    today_key = today.strftime("%Y%m%d")

    def previous_trade_date(before_date):
        candidate = before_date - timedelta(days=1)
        for _ in range(370):
            if is_trade_date(candidate.strftime("%Y%m%d")):
                return candidate
            candidate -= timedelta(days=1)
        return None

    previous_session = previous_trade_date(today)
    if previous_session is None:
        return "Pending update"

    if not is_trade_date(today_key):
        return "Market closed" if data_date >= previous_session else "Pending update"

    if data_date >= today:
        return "Up to date"
    if data_date < previous_session:
        return "Pending update"

    market_time = market_now.time()
    market_open = time(9, 30)
    market_close = time(16, 0) if is_us_market else time(15, 0)

    if market_time < market_open:
        return "Up to date"
    if market_time < market_close:
        return "Trading"
    return "Pending update"


class KpiCallback:
    def setup_callback(self, app):
        """
        注册 KPI 更新回调，直接加载数据并生成卡片。
        """

        @callback(
            Output({"type": "kpi-container", "page": MATCH}, "children"),
            Input("current-theme", "data"),
            Input({"type": "kpi-container", "page": MATCH}, "id"),
            prevent_initial_call=False,  # 允许首次渲染
            compress_payload=True,
            compress_threshold=5_000,
        )
        def update_kpi_cards(theme, container_id):
            """
            当页面加载或主题变化时，从数据源加载 overall 数据并生成 KPI 卡片。
            """
            # 从容器 ID 中提取 page 参数
            page = container_id.get("page")
            if not page:
                raise PreventUpdate

            # 使用 ReportDataLoader 加载数据
            datasets = ["overall"]
            data = ReportDataLoader.load(prefix=page, datasets=datasets)
            df_overall = data.get("overall")
            # ========== 新增：无数据时返回占位文本 ==========
            if df_overall is None or df_overall.empty:
                return html.Div(
                    "Run Backtest",
                    style={"color": "#999", "padding": "20px", "textAlign": "center"},
                )

            # 2. 提取最新一日数据（第一行，索引 0）
            row_today = df_overall.iloc[0]
            val_today = row_today.get("final_value", 0.0)
            cash_today = row_today.get("cash", 0.0)
            stock_cnt_today = row_today.get("stock_cnt", 1)

            if pd.isna(stock_cnt_today) or stock_cnt_today in [None, 0, ""]:
                stock_cnt_today = 1

            # 计算最新一日的 SWDI
            swdi_today = int(
                round(
                    ((val_today - cash_today) / 10000)
                    * (
                        2.0 - (cash_today / val_today if val_today > 0 else 1.0)
                    )  # 资金利用率因子
                    * (1.0 + np.log(stock_cnt_today)),  # 股票数量平滑因子
                    0,
                )
            )

            # 3. 初始化环比计算的上一日默认变量
            val_prev = None
            cash_prev = None
            stock_cnt_prev = None
            swdi_prev = None

            # 判断是否有第二行数据（即上一日，索引 1）
            has_prev = len(df_overall) > 1

            if has_prev:
                row_prev = df_overall.iloc[1]
                val_prev = row_prev.get("final_value", 0.0)
                cash_prev = row_prev.get("cash", 0.0)
                stock_cnt_prev = row_prev.get("stock_cnt", 1)

                if pd.isna(stock_cnt_prev) or stock_cnt_prev in [None, 0, ""]:
                    stock_cnt_prev = 1

                # 计算上一日的 SWDI
                swdi_prev = int(
                    round(
                        ((val_prev - cash_prev) / 10000)
                        * (
                            2.0 - (cash_prev / val_prev if val_prev > 0 else 1.0)
                        )  # 资金利用率因子
                        * (1.0 + np.log(stock_cnt_prev)),  # 股票数量平滑因子
                        0,
                    )
                )

            # 4. 统一定义环比百分比计算闭包函数（防零、防空安全计算）
            def calc_pct(today_val, prev_val):
                if (
                    not has_prev
                    or prev_val is None
                    or pd.isna(prev_val)
                    or prev_val == 0
                ):
                    return "-"
                pct = ((today_val - prev_val) / abs(prev_val)) * 100
                # 格式化为带有正负号的2位小数百分比
                return f"{pct:+.2f}%" if pct != 0 else "0.00%"

            # 5. 计算各个指标的环比百分比
            swdi_pct = calc_pct(swdi_today, swdi_prev)
            assets_pct = calc_pct(val_today, val_prev)
            cash_pct = calc_pct(cash_today, cash_prev)
            shares_pct = calc_pct(stock_cnt_today, stock_cnt_prev)

            # 6. 构建升级版的 KPI 结构 (格式: (指标名, 最新值, 环比值/补充说明))
            # 1. 确定货币符号 ($ 或 ￥)
            currency_symbol = "$" if page.startswith("us") else "￥"

            # 2. 根据 page 模式格式化 ASSETS 和 CASH 的数值
            if page in ("us", "cn"):
                # 方案 1: 百万级别 (M)
                fmt_val = f"{currency_symbol}{val_today / 1e6:,.2f}M"
                fmt_cash = f"{currency_symbol}{cash_today / 1e6:,.2f}M"
            else:
                # 方案 2: 千级别 (k) — 覆盖 "us_dynamic", "cn_dynamic" 等
                fmt_val = f"{currency_symbol}{val_today / 1e3:,.1f}k"
                fmt_cash = f"{currency_symbol}{cash_today / 1e3:,.1f}k"

            # 3. 构建 KPI 列表
            kpis = [
                ("S&W500", swdi_today, swdi_pct),
                ("Assets", fmt_val, assets_pct),
                ("Cash", fmt_cash, cash_pct),
                ("Shares", f"{stock_cnt_today}", shares_pct),
                (
                    "Date",
                    row_today.get("end_date", "")[-5:],
                    _market_data_status(page, row_today.get("end_date", "")),
                ),
            ]

            # 6. 构建卡片列表
            cards = []
            total = len(kpis)

            for idx, (label, value, pct) in enumerate(kpis):
                extra_class = "kpi-date" if label == "Date" else ""

                if pct.startswith("+"):
                    pct_class = "kpi-pct-up"
                elif pct.startswith("-"):
                    pct_class = "kpi-pct-down"
                else:
                    pct_class = "kpi-pct-neutral"

                # 最后一个卡片不需要竖线分割
                has_divider_class = "has-divider" if idx < total - 1 else ""

                children = [
                    html.Div(label, className="kpi-label"),
                    html.Div(value, className=f"kpi-value {extra_class}"),
                    html.Div(pct, className=f"kpi-pct {pct_class}"),
                ]
                if label == "Date" and page in _MARKET_CLOCKS:
                    zone, offset = _MARKET_CLOCKS[page]
                    children.append(
                        html.Div(
                            [
                                html.Span("LIVE", className="kpi-clock-label"),
                                html.Span(
                                    f"--:--:-- {zone}",
                                    **{
                                        "data-clock-offset": str(offset),
                                        "data-clock-zone": zone,
                                    },
                                ),
                            ],
                            className="kpi-clock",
                            title=f"Current market clock (UTC{offset:+d})",
                        )
                    )

                cards.append(
                    html.Div(
                        children,
                        # 保持原有 kpi-card 类名，追加 has-divider 类名
                        className=f"kpi-card {has_divider_class}".strip(),
                    )
                )
            return cards

    @staticmethod
    def get_container_id(page):
        """返回 KPI 卡片容器的 ID 字典（用于布局）"""
        return {"type": "kpi-container", "page": page}
