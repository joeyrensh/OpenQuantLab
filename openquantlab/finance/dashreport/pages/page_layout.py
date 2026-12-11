from dash import html
from dash import dcc
from dash._utils import stringify_id
import dash_bootstrap_components as dbc
import pandas as pd
from finance import FINANCE_ROOT
from finance.dashreport.chart_builder import ChartBuilder
from finance.dashreport.data_loader import ReportDataLoader
from finance.dashreport.pages.common_prompt_presets import common_prompt_buttons


STRATEGY_PAGE_HEADINGS = {
    "cn": (
        "A-share main strategy",
        "Review A-share portfolio performance, industry trends, and trading activity.",
    ),
    "us": (
        "US main strategy",
        "Review US portfolio performance, industry trends, and trading activity.",
    ),
    "cn_dynamic": (
        "A-share dynamic strategy",
        "Review A-share dynamic portfolio performance and current positions.",
    ),
    "us_dynamic": (
        "US dynamic strategy",
        "Review US dynamic portfolio performance and current positions.",
    ),
}


class PageLayout:
    def __init__(self, app, prefix="cn", show_charts=None, show_tables=None):
        self.app = app
        self.prefix = prefix
        self.show_charts = show_charts or []
        self.show_tables = show_tables or []

        # 表格 id -> 显示标题映射
        self.table_display_map = {
            "category": "Industries List",
            "detail": "Position Holding",
            "cn_etf": "ETF Position Holding",
            "detail_short": "Position Reduction",
        }
        self.section_descriptions = {
            "kpi": "Portfolio value, benchmark performance, and market data status.",
            "annual_return": "Cumulative performance, drawdown, and yearly return statistics.",
            "industry_strength": "See which industries lead recent portfolio PnL.",
            "heatmap": "Compare industry performance across recent trading dates.",
            "strategy": "Track strategy success rates and daily PnL over time.",
            "trade": "Follow daily buy and sell activity alongside total positions.",
            "pnl_trend": "Review industry PnL history and short-term forecasts.",
            "industry_position": "See how portfolio value is allocated across industries.",
            "industry_profit": "Compare each industry's contribution to portfolio PnL.",
        }
        self.table_descriptions = {
            "category": "Rank industries by returns, activity, and trading metrics.",
            "detail": "Review open positions, valuation, risk, and return metrics.",
            "cn_etf": "Review ETF positions and their performance statistics.",
            "detail_short": "Review closed positions and their realized results.",
        }

        # 数据加载
        pnl_trend = (
            ReportDataLoader.load(
                prefix=prefix, datasets=("pnl_trend",), copy_data=False
            ).get("pnl_trend")
            if "pnl_trend" in self.show_charts
            else None
        )

        self.cb = ChartBuilder()
        self.earnings_industry_options = []
        self.earnings_industry_color_maps = {"light": {}, "dark": {}}
        if pnl_trend is not None and not pnl_trend.empty:
            industry_pnl = pnl_trend[["buy_date", "industry", "pnl"]].copy()
            industry_pnl["buy_date"] = pd.to_datetime(
                industry_pnl["buy_date"], errors="coerce"
            )
            industry_pnl["pnl"] = pd.to_numeric(industry_pnl["pnl"], errors="coerce")
            industry_pnl = industry_pnl.dropna(
                subset=["buy_date", "industry", "pnl"]
            ).groupby(["buy_date", "industry"], as_index=False, sort=False)[
                "pnl"
            ].sum()
            latest_industries = self.cb.get_current_industry_pnl_options(industry_pnl)
            self.earnings_industry_options = [
                {"label": str(industry), "value": str(industry)}
                for industry in latest_industries
            ]
            self.earnings_industry_color_maps = (
                self.cb.get_industry_pnl_color_maps(industry_pnl)
            )
        self.earnings_default_industries = [
            item["value"] for item in self.earnings_industry_options[:3]
        ]

        # 注册 charts
        self.register_charts()

    @staticmethod
    def _build_description(text):
        return html.P(text, className="text-secondary small page-sub-desc")

    def register_charts(self):
        chart_map = [
            ("annual_return", 0),
            ("heatmap", 1),
            ("strategy", 2),
            ("industry_position", 3),
            ("industry_profit", 4),
            ("trade", 5),
            ("pnl_trend", 6),
            ("industry_strength", 7),
        ]
        for chart_type, index in chart_map:
            if chart_type in self.show_charts:
                self.app.chart_callback.register_chart(
                    chart_type=chart_type,
                    page_prefix=self.prefix,
                    chart_builder=self.cb,
                    datasets=(chart_type,),
                    index=index,
                    industry_color_maps=(
                        self.earnings_industry_color_maps
                        if chart_type == "pnl_trend"
                        else None
                    ),
                )

    def build_page_header(self):
        heading = STRATEGY_PAGE_HEADINGS.get(self.prefix)
        if heading is None:
            return None

        title, description = heading
        return html.Header(
            [
                html.H1(title),
                html.P(description, className="strategy-page-description"),
            ],
            className="strategy-page-heading",
        )

    def build_kpi_section(self):
        title = (
            "Portfolio overview"
            if self.prefix in STRATEGY_PAGE_HEADINGS
            else "Backtest Data & Metrics"
        )
        return html.Div(
            [
                html.H6([title], className="subtitle padded"),
                self._build_description(self.section_descriptions["kpi"]),
                html.Div(
                    [
                        dcc.Loading(
                            id=f"loading-kpi-{self.prefix}",
                            type="circle",
                            delay_hide=1000,
                            style={"width": "100%", "height": "100%"},
                            color="var(--blue-line-color)",
                            fullscreen=False,
                            children=html.Div(
                                id=self.app.kpi_callback.get_container_id(self.prefix),
                                className="kpi-container",
                            ),
                        )
                    ],
                    className="product",
                ),
            ]
        )

    def build_chart_card(self, chart_type, index, title):
        if chart_type not in self.show_charts:
            return html.Div()

        is_earnings_trend = chart_type == "pnl_trend"
        industry_options = (
            self.earnings_industry_options if is_earnings_trend else []
        )
        selected_industries = (
            self.earnings_default_industries if is_earnings_trend else []
        )
        industry_selector = html.Div(
            [
                dcc.Dropdown(
                    id={
                        "type": "industry-trend-selector",
                        "page": self.prefix,
                        "chart": chart_type,
                        "index": index,
                    },
                    options=industry_options,
                    value=selected_industries,
                    multi=True,
                    searchable=False,
                    clearable=False,
                    closeOnSelect=False,
                    placeholder="Select industries",
                    optionHeight=22,
                ),
                html.Span(
                    self.app.chart_callback.build_industry_selection_summary(
                        selected_industries,
                        self.prefix,
                        chart_type,
                        index,
                        industry_colors=self.earnings_industry_color_maps["light"],
                    ),
                    id={
                        "type": "industry-trend-summary",
                        "page": self.prefix,
                        "chart": chart_type,
                        "index": index,
                    },
                ),
            ],
            className="earnings-trend-select-overlay",
            id={
                "type": "industry-trend-selector-container",
                "page": self.prefix,
                "chart": chart_type,
                "index": index,
            },
            style={"display": "none"},
        )

        return html.Div(
            [
                html.Button(
                    html.H6(
                        [title],
                        className="subtitle padded",
                        id=f"{self.prefix}-{chart_type}-title",
                    ),
                    id={"type": "collapse-btn", "page": self.prefix, "index": index},
                    type="button",
                    className="report-chart-toggle",
                    **{"aria-expanded": True},
                    style={
                        "backgroundColor": "transparent",
                        "border": "none",
                        "padding": 0,
                        "cursor": "pointer",
                        "width": "100%",
                        "textAlign": "left",
                    },
                ),
                self._build_description(self.section_descriptions[chart_type]),
                html.Div(
                    [
                        html.Div(
                            className="chart-container",
                            children=[
                                dcc.Loading(
                                    id={
                                        "type": "initial-chart-loading",
                                        "page": self.prefix,
                                        "chart": chart_type,
                                        "index": index,
                                    },
                                    type="circle",
                                    delay_hide=1000,
                                    display="show" if is_earnings_trend else "hide",
                                    style={
                                        "width": "100%",
                                        "height": "100%",
                                        "position": "relative",
                                        "zIndex": 1,
                                        "display": "flex",
                                        "justifyContent": "center",
                                        "alignItems": "center",
                                    },
                                    parent_style={
                                        "width": "100%",
                                        "height": "100%",
                                        "display": "flex",
                                        "justifyContent": "center",
                                        "alignItems": "center",
                                    },
                                    color="var(--blue-line-color)",
                                    fullscreen=False,
                                    children=[
                                        industry_selector,
                                        dcc.Loading(
                                            id=f"loading-{chart_type}-{self.prefix}",
                                            type="circle",
                                            delay_hide=1000,
                                            style={
                                                "width": "100%",
                                                "height": "100%",
                                                "position": "relative",
                                                "display": "flex",
                                                "justifyContent": "center",
                                                "alignItems": "center",
                                            },
                                            parent_style={
                                                "width": "100%",
                                                "height": "100%",
                                                "display": "flex",
                                                "justifyContent": "center",
                                                "alignItems": "center",
                                            },
                                            color="var(--blue-line-color)",
                                            fullscreen=False,
                                            children=dcc.Graph(
                                                id=self.app.chart_callback.get_chart_id(
                                                    chart_type, self.prefix, index
                                                ),
                                                # figure=None,
                                                config={
                                                    "displayModeBar": False,
                                                    "doubleClick": False,  # 禁用双击缩放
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
                                        ),
                                    ],
                                )
                            ],
                        ),
                        html.Div(
                            id={
                                "type": "annual-return-metrics",
                                "page": self.prefix,
                                "chart": chart_type,
                                "index": index,
                            },
                            className="annual-return-metrics",
                            style={
                                "display": "grid" if chart_type == "annual_return" else "none"
                            },
                        ),
                    ],
                    id={"type": "collapsible", "page": self.prefix, "index": index},
                    className=(
                        "annual-return-layout" if chart_type == "annual_return" else None
                    ),
                    style={
                        "display": "grid" if chart_type == "annual_return" else "block",
                        "width": "100%",
                    },
                ),
            ],
            className=(
                "six columns"
                if chart_type
                in [
                    "heatmap",
                    "strategy",
                    "trade",
                    "pnl_trend",
                    "industry_position",
                    "industry_profit",
                    "industry_strength",
                ]
                else (
                    "twelve columns annual-return-card"
                    if chart_type == "annual_return"
                    else "twelve columns"
                )
            ),
        )

    def build_table_card(self, table_id, is_last=False):
        # if table_id not in self.show_tables:
        #     return html.Div()

        display_name = self.table_display_map.get(table_id, table_id)
        table_class = "cn_table" if "cn" in self.prefix else ""

        # 特殊 max_height
        max_height = "300px" if table_id in ["cn_etf", "detail_short"] else "400px"

        style = {
            "maxHeight": max_height,
        }
        if is_last:
            style["marginBottom"] = "20px"

        # 判定是否支持checkbox选择（仅在 cn/us 且 detail/cn_etf 表格中启用）
        is_checkbox_enabled = self.prefix in [
            "cn",
            "us",
            "cn_dynamic",
            "us_dynamic",
        ] and table_id in [
            "detail",
            "cn_etf",
        ]

        div_children = [
            html.H6(
                display_name,
                id={
                    "type": "subtitle-click",
                    "page": self.prefix,
                    "table": table_id,
                },
                className="subtitle padded",
                style={"cursor": ("pointer" if is_checkbox_enabled else "auto")},
            ),
            self._build_description(self.table_descriptions.get(table_id, "")),
        ]

        if is_checkbox_enabled:
            div_children.append(
                dcc.Store(
                    id={
                        "type": "selected-store",
                        "page": self.prefix,
                        "table": table_id,
                    },
                    data=[],
                )
            )

        table_content_id = {
            "type": "dynamic-table",
            "page": self.prefix,
            "table": table_id,
        }
        # Only show loading while the table content itself is being rendered.
        div_children.append(
            html.Div(
                [
                    dcc.Loading(
                        type="circle",
                        delay_hide=1000,
                        color="var(--blue-line-color)",
                        target_components={stringify_id(table_content_id): "children"},
                        children=html.Div(id=table_content_id, className=table_class),
                    )
                ],
                className="table_custom",
                style=style,
            )
        )

        return html.Div(
            className="row",
            children=[
                html.Div(
                    className="twelve columns",
                    children=div_children,
                )
            ],
        )

    def build_dynamic_report_panel(self):
        if self.prefix not in ("cn_dynamic", "us_dynamic"):
            return None

        report_path = FINANCE_ROOT / "data" / f"{self.prefix}_market_report.html"
        try:
            report_html = report_path.read_text(encoding="utf-8")
        except OSError:
            report_html = ""
        report_available = bool(report_html.strip())
        if not report_available:
            report_html = (
                "<!doctype html><html><head>"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                "<style>html{font-size:62.5%;}"
                "body{margin:0;padding:12px;"
                "font-family:'Inter',-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;"
                "font-size:1.2rem;font-weight:300;line-height:1;color:#6c757d;}"
                "@media(max-width:550px){body{font-size:.95rem;}}"
                "</style></head><body class=\"report-empty-state\">"
                "No research summary is available yet. It will appear here "
                "once the daily report has been generated.</body></html>"
            )

        dark_theme_styles = """<style>
@media (prefers-color-scheme: dark) {
  html, body { background: #12151a !important; color: #d1d5db !important; }
  body.report-empty-state { color: #b8b8b8 !important; }
  body > div { background: #1b2028 !important; color: #d1d5db !important; }
  body > div > table[role="presentation"] {
    background: #1b2028 !important;
    border-color: #394352 !important;
  }
  body > div td {
    border-color: #394352 !important;
    color: #d1d5db !important;
  }
  body > div p, body > div h1, body > div h2, body > div h3,
  body > div div, body > div b, body > div strong, body > div span {
    color: #d1d5db !important;
  }
  body > div div[style*="border:1px solid #d9822b"] {
    background: #332818 !important;
    border-color: #c58b3b !important;
    color: #ffe1a6 !important;
  }
  body > div > div:first-child,
  body > div > table[role="presentation"] > tbody > tr:first-child > td {
    background-color: #20375d !important;
  }
  body > div > div:first-child *,
  body > div > table[role="presentation"] > tbody > tr:first-child > td * {
    color: #fff !important;
  }
  body > div div[style*="border-left"] {
    background: #242c38 !important;
    border-color: #5f769e !important;
  }
  body > div span[style*="border-radius"] {
    background: #2a3442 !important;
    border-color: #465365 !important;
  }
  body > div a { color: #8bb8ff !important; }
  body > div > div:last-child {
    border-color: #394352 !important;
    color: #a8b3c2 !important;
  }
}
</style>"""
        mathjax_script = (
            '<script defer src="https://cdn.jsdelivr.net/npm/mathjax@3.2.2/es5/tex-mml-chtml.js"></script>'
            if report_available
            else ""
        )
        head_end = report_html.lower().find("</head>")
        if head_end >= 0:
            report_html = (
                report_html[:head_end]
                + mathjax_script
                + dark_theme_styles
                + report_html[head_end:]
            )
        else:
            body_start = report_html.lower().find("<body")
            insert_at = body_start if body_start >= 0 else 0
            report_html = (
                report_html[:insert_at]
                + mathjax_script
                + dark_theme_styles
                + report_html[insert_at:]
            )

        return html.Div(
            className="row",
            children=[
                html.Div(
                    html.Details(
                        [
                            html.Summary(
                                [
                                    html.H6(
                                        "Summary Report",
                                        className="subtitle padded summary-report-title",
                                    ),
                                    html.Span(
                                        "Review daily picks through portfolio signals, industry trends, fundamentals, and key risks.",
                                        className="page-sub-desc",
                                        style={
                                            "display": "block",
                                            "color": "var(--text-color)",
                                        },
                                    ),
                                ],
                                className="summary-report-toggle",
                                style={"cursor": "pointer"},
                            ),
                            html.Div(
                                html.Iframe(
                                    srcDoc=report_html,
                                    title="Summary Report",
                                    style={
                                        "display": "block",
                                        "width": "100%",
                                        "height": (
                                            "75vh" if report_available else "10vh"
                                        ),
                                        "minHeight": (
                                            "360px" if report_available else "60px"
                                        ),
                                        "maxHeight": (
                                            "900px" if report_available else "450px"
                                        ),
                                        "border": 0,
                                        "background": "var(--background-color)",
                                    },
                                ),
                                style={
                                    "marginTop": "8px",
                                    "border": "1px solid var(--gridcolor)",
                                    "borderRadius": "8px",
                                    "overflow": "hidden",
                                },
                            ),
                        ],
                        className="summary-report-details",
                        style={"width": "100%"},
                    ),
                    className="twelve columns",
                    style={"marginBottom": "20px"},
                )
            ],
        )

    def get_layout(self):
        kpi_section = self.build_kpi_section()

        # 1. 固定独占一行的图表
        annual_return_card = self.build_chart_card("annual_return", 0, "Annual Return")

        # 2. 所有半宽图表 + 固定 index 映射
        half_chart_config = [
            ("industry_strength", 7, "Industry Strength"),
            ("heatmap", 1, "Industries Tracking"),
            ("strategy", 2, "Strategy Tracking"),
            ("trade", 5, "Position Trend"),
            ("pnl_trend", 6, "Earnings Trend"),
            ("industry_position", 3, "Position Weight"),
            ("industry_profit", 4, "Earnings Weight"),
        ]

        # 3. 只收集【已启用】的图表卡片
        enabled_half_cards = []
        for chart_type, index, title in half_chart_config:
            if chart_type in self.show_charts:
                card = self.build_chart_card(chart_type, index, title)
                enabled_half_cards.append(card)

        # 4. 核心：动态两两分组（不修改任何card，保证折叠正常）
        dynamic_half_rows = []
        for i in range(0, len(enabled_half_cards), 2):
            pair = enabled_half_cards[i : i + 2]
            dynamic_half_rows.append(html.Div(pair, className="row"))

        # 1. 区分生成表格卡片，并保留其 key 映射
        table_cards_dict = {}
        for i, t in enumerate(self.show_tables):
            # t 通常是 "detail", "category" 等字符串（若 t 是对象，请改用 t.key 或对应属性）
            card = self.build_table_card(t, is_last=(i == len(self.show_tables) - 1))
            table_cards_dict[t] = card

        # 3. 构建 AI 分析文本框容器
        ai_summary_section = html.Div(
            id="ai_summary_wrapper",
            style={
                "position": "relative",
                "display": "none",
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
                # ─── 2. 富文本回复与独立的自定义 prompt 输入 ───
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
                                type="button",
                                className="ai-analysis-btn",
                                style={"display": "none", "cursor": "pointer"},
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

        # 4. 核心：动态组装 sub_page 内部的组件流
        # 基础卡片流（KPI + 收益率）
        sub_page_children = [kpi_section, annual_return_card] + dynamic_half_rows

        # 遍历原始 show_tables 列表，保证 category, detail 等完全按照你原定的顺序插入
        last_table_type = self.show_tables[-1] if self.show_tables else None
        if last_table_type == "detail" and self.prefix not in (
            "cn_dynamic",
            "us_dynamic",
        ):
            ai_summary_section.style.update({"marginBottom": "20px"})
        for t in self.show_tables:
            if t in table_cards_dict:
                # 放入当前表格卡片
                sub_page_children.append(table_cards_dict[t])

                # 【核心逻辑】只要当前渲染的是 detail 表格，紧接着就把 AI 文本框插在它后面
                if t == "detail":
                    sub_page_children.append(ai_summary_section)

        report_panel = self.build_dynamic_report_panel()
        if report_panel is not None:
            sub_page_children.append(report_panel)

        # 5. 最终页面整体布局输出
        return html.Div(
            [
                self.build_page_header(),
                html.Div(
                    sub_page_children,
                    className="sub_page",
                ),
            ],
            className="page strategy-report-page" if self.prefix in STRATEGY_PAGE_HEADINGS else "page",
        )
