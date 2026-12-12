# -*- coding: utf-8 -*-
import dash
from dash import dcc
from dash import html
from dash.dependencies import Input, Output, State, MATCH
from dash import clientside_callback
from finance.dashreport.pages import settings
from finance.dashreport.pages.page import Page as page_creater
from finance.dashreport.pages.chart_callback import ChartCallback
from finance.dashreport.pages.table_callback import TableCallback
from finance.dashreport.pages.kpi_callback import KpiCallback
from finance.dashreport.pages.backtest_page import BacktestPage
from finance.dashreport.asgi import make_server, register_login, session_role
from finance.dashreport.utils import get_menu

server = make_server()
assistant_path = "/dash-financial-report/chat"
assistant_enabled = any(route.path == assistant_path for route in server.routes)

app = dash.Dash(
    __name__,
    suppress_callback_exceptions=True,
    meta_tags=[
        {
            "name": "viewport",
            "content": "width=device-width, initial-scale=1.0, user-scalable=no, maximum-scale=1.0",
        }
    ],
    server=server,
    websocket_callbacks=True,
    serve_locally=True,
)
app.title = "Financial Report"

# 自定义 HTML 模板，添加图标
app.index_string = """
<!DOCTYPE html>
<html>
    <head>
        {%metas%}
        <title>{%title%}</title>
        {%favicon%}
        {%css%}
        <link rel="icon" type="image/png" href="/assets/cartoon1.png">
        <link rel="apple-touch-icon" href="/assets/cartoon1.png">
    </head>
    <body>
        {%app_entry%}
        <footer>
            {%config%}
            {%scripts%}
            {%renderer%}
        </footer>
    </body>
</html>
"""

# Describe the layout/ UI of the app
app.layout = html.Div(
    children=[
        dcc.Location(id="url", refresh=False),
        dcc.Store(id="auth-checked", data=False),  # 标记是否已检查登录
        # 用于触发客户端事件
        html.Button(id="client-event", style={"display": "none"}),
        dcc.Store(id="current-theme", data="light"),
        dcc.Store(id="client-width", data=1440),
        dcc.Store(id="selected-symbols-store", storage_type="session"),
        html.Main(
            id="login-page",
            className="dash-login",
            style={"display": "none"},
            children=[
                html.Header(
                    [
                        html.P("OpenQuantLab", className="dash-login-brand"),
                        html.H1("Financial Report"),
                    ],
                    className="dash-login-header",
                ),
                html.Form(
                    className="dash-login-card",
                    children=[
                        html.H2("Sign in"),
                        html.P("Use your OpenQuantLab account to continue.", className="dash-login-intro"),
                        html.Div(
                            [
                                html.Label("Username", htmlFor="username"),
                                dcc.Input(
                                    id="username",
                                    type="text",
                                    value="",
                                    name="username",
                                    className="input-box",
                                    autoComplete="username",
                                ),
                            ],
                            className="dash-login-field",
                        ),
                        html.Div(
                            [
                                html.Label("Password", htmlFor="password"),
                                dcc.Input(
                                    id="password",
                                    type="password",
                                    value="",
                                    name="password",
                                    className="input-box",
                                    autoComplete="current-password",
                                ),
                            ],
                            className="dash-login-field",
                        ),
                        html.Button("Sign in", id="login-button", type="button"),
                        html.Div(id="output-state", role="status"),
                    ],
                ),
                html.Footer(
                    html.A(
                        "沪ICP备2024089333号",
                        href="https://beian.miit.gov.cn/",
                        target="_blank",
                        rel="noopener noreferrer",
                    ),
                    className="dash-login-footer",
                ),
            ],
        ),
        html.Div(
            id="main-page",
            style={"display": "none"},
            children=[
                html.Header(
                    html.Div(
                        [
                            dcc.Link(
                                "OpenQuantLab",
                                href="/dash-financial-report/a-share",
                                className="report-nav-brand",
                            ),
                            html.Nav(get_menu(), **{"aria-label": "Dashboard pages"}),
                            html.Div(
                                [
                                    html.A(
                                        [
                                            html.Span("Strategy Assistant", className="report-nav-assistant-full"),
                                            html.Span("Assistant", className="report-nav-assistant-short"),
                                        ],
                                        href=assistant_path,
                                        className="report-nav-assistant",
                                        **{"aria-label": "Strategy Assistant"},
                                    ) if assistant_enabled else None,
                                    html.A(
                                        html.Span(className="report-nav-source-icon", **{"aria-hidden": "true"}),
                                        href="https://github.com/joeyrensh/OpenQuantLab/tree/master/openquantlab/finance",
                                        target="_blank",
                                        rel="noopener noreferrer",
                                        title="Source code",
                                        className="report-nav-source",
                                        **{"aria-label": "Source code"},
                                    ),
                                ],
                                className="report-nav-actions",
                            ),
                        ],
                        className="report-nav-inner",
                    ),
                    className="report-nav-header",
                ),
                html.Div(id="page-content"),
            ],
        ),
        html.Div(id="chart-touch-cleaner-dummy", style={"display": "none"}),
        html.Div(id="scroll-top-trigger", style={"display": "none"}),
    ],
)
# ===== 1. 注册chart回调 =====
chart_callback = ChartCallback()
chart_callback.setup_callback(app)
app.chart_callback = chart_callback

# ===== 注册 table callback =====
table_callback = TableCallback()
table_callback.setup_callback(app)
app.table_callback = table_callback

# ===== 注册 KPI 回调 =====
kpi_callback = KpiCallback()
kpi_callback.setup_callback(app)
app.kpi_callback = kpi_callback

backtestpage = BacktestPage(app)

# ===== 注册配置页面回调 =====
settings.register_callbacks(app)
# ======================================================

app.clientside_callback(
    """
    function(n, currentTheme, currentWidth) {
        const isDark = window.matchMedia &&
            window.matchMedia('(prefers-color-scheme: dark)').matches;

        const newTheme = isDark ? 'dark' : 'light';
        const width = window.innerWidth || document.documentElement.clientWidth;

        let themeOut = window.dash_clientside.no_update;
        let widthOut = window.dash_clientside.no_update;

        if (newTheme !== currentTheme) {
            console.log('Theme changed:', currentTheme, '->', newTheme);
            themeOut = newTheme;
        }

        if (width !== currentWidth) {
            console.log('Width changed:', currentWidth, '->', width);
            widthOut = width;           
        }

        return [themeOut, widthOut];
    }
    """,
    [
        Output("current-theme", "data"),
        Output("client-width", "data"),
    ],
    Input("client-event", "n_clicks"),
    [
        State("current-theme", "data"),
        State("client-width", "data"),
    ],
)

# 重定位AI summary text box
app.clientside_callback(
    """
    function(wrapper_style) {
        if (wrapper_style && wrapper_style.display === "block") {
            requestAnimationFrame(function() {
                requestAnimationFrame(function() {
                    var element = document.getElementById("ai_summary_wrapper");
                    if (!element) return;

                    var rect = element.getBoundingClientRect();
                    var windowHeight = window.innerHeight || document.documentElement.clientHeight;

                    var isFullyVisible = (rect.top >= 0) && (rect.bottom <= windowHeight + 10);

                    if (isFullyVisible) {
                        return;
                    }

                    var scrollTop = window.pageYOffset || document.documentElement.scrollTop;
                    var elementAbsoluteBottom = rect.bottom + scrollTop;
                    
                    var targetScrollTop = elementAbsoluteBottom - windowHeight + 20;

                    window.scrollTo({
                        top: targetScrollTop,
                        behavior: "smooth"
                    });
                });
            });
        }
        return window.dash_clientside.no_update;
    }
    """,
    Output("ai_summary_wrapper", "id"),
    Input("ai_summary_wrapper", "style"),
    prevent_initial_call=True,
)

# IOS端 Hover自动清除机制
# app.clientside_callback(
#     """
#     function(appInit) {
#         if (window._plotlyTouchCleanerBound) return window.dash_clientside.no_update;
#         window._plotlyTouchCleanerBound = true;

#         document.addEventListener('pointerdown', function(e) {
#             // 1. 判断是否点击在 .chart-container 内部
#             var container = e.target.closest('.chart-container');
#             if (!container) return;

#             // 2. 获取触发点击的特定图表
#             var graphDiv = e.target.closest('.js-plotly-plot');
#             if (!graphDiv || !window.Plotly) return;

#             // 3. 清除该特定图表上已有的定时器
#             if (graphDiv._autoClearTimer) {
#                 clearTimeout(graphDiv._autoClearTimer);
#                 graphDiv._autoClearTimer = null;
#             }

#             // 4. 为该特定图表设定 5 秒后清空 hover 浮窗
#             graphDiv._autoClearTimer = setTimeout(function() {
#                 // 检查 graphDiv 是否依然挂载在当前 DOM 树中
#                 if (!document.body.contains(graphDiv)) {
#                     graphDiv._autoClearTimer = null;
#                     return;
#                 }

#                 requestAnimationFrame(function() {
#                     // 确保节点仍存在且 Plotly 数据完好
#                     if (document.body.contains(graphDiv) && graphDiv.data) {
#                         Plotly.Fx.hover(graphDiv, []);
#                     }
#                 });
#                 graphDiv._autoClearTimer = null;
#             }, 5000);
#         }, { passive: true });

#         return window.dash_clientside.no_update;
#     }
#     """,
#     Output("chart-touch-cleaner-dummy", "children"),
#     Input("chart-touch-cleaner-dummy", "id"),
# )

# 跳转backtest page需要重置到页面最上方
app.clientside_callback(
    """
    function(pathname) {
        if(pathname !== '/dash-financial-report/backtest') return window.dash_clientside.no_update;
        setTimeout(() => {
            const main = document.getElementById("main-page");
            if(main && main.scrollHeight > main.clientHeight) {
                main.scrollTop = 0;
            } else {
                window.scrollTo({top:0, left:0, behavior:'auto'});
            }
        }, 80);
        return window.dash_clientside.no_update;
    }
    """,
    Output("scroll-top-trigger", "children"),
    Input("url", "pathname"),
    prevent_initial_call=True,
)


register_login(app)


@app.callback(
    Output("page-content", "children"),
    Input("url", "pathname"),
    Input("auth-checked", "data"),
)
def update_page_content(pathname, authenticated):
    if not authenticated or session_role() is None:
        return None
    if pathname == "/dash-financial-report/overview":
        return page_creater(
            app,
            "cn",
            show_charts=[
                "annual_return",
                # "heatmap",
                "industry_strength",
                "strategy",
                "trade",
                "pnl_trend",
                "industry_position",
                "industry_profit",
            ],
            show_tables=["category", "detail", "cn_etf", "detail_short"],
        ).get_layout()
    elif pathname == "/dash-financial-report/a-share":
        return page_creater(
            app,
            "cn",
            show_charts=[
                "annual_return",
                # "heatmap",
                "industry_strength",
                "strategy",
                "trade",
                "pnl_trend",
                "industry_position",
                "industry_profit",
            ],
            show_tables=["category", "detail", "cn_etf", "detail_short"],
        ).get_layout()
    elif pathname == "/dash-financial-report/us-stock":
        return page_creater(
            app,
            "us",
            show_charts=[
                "annual_return",
                # "heatmap",
                "industry_strength",
                "strategy",
                "trade",
                "pnl_trend",
                "industry_position",
                "industry_profit",
            ],
            show_tables=["category", "detail", "detail_short"],
        ).get_layout()
    elif pathname == "/dash-financial-report/backtest":
        return backtestpage.get_layout()
    elif pathname == "/dash-financial-report/a-picks":
        return page_creater(
            app,
            "cn_dynamic",
            show_charts=[
                "annual_return",
                # "heatmap",
                # "strategy",
                # "trade",
                # "pnl_trend",
                # "industry_position",
                # "industry_profit",
            ],
            # show_tables=["category", "detail"],
            show_tables=["detail"],
        ).get_layout()
    elif pathname == "/dash-financial-report/us-picks":
        return page_creater(
            app,
            "us_dynamic",
            show_charts=[
                "annual_return",
                # "heatmap",
                # "strategy",
                # "trade",
                # "pnl_trend",
                # "industry_position",
                # "industry_profit",
            ],
            # show_tables=["category", "detail"],
            show_tables=["detail"],
        ).get_layout()
    elif pathname == "/dash-financial-report/settings":
        return settings.create_layout(app)
    elif pathname == "/dash-financial-report/full-view":
        return [
            page_creater(
                app,
                "cn",
                show_charts=[
                    "annual_return",
                    # "heatmap",
                    "industry_strength",
                    "strategy",
                    "trade",
                    "pnl_trend",
                    "industry_position",
                    "industry_profit",
                ],
                show_tables=["category", "detail", "cn_etf", "detail_short"],
            ).get_layout(),
            page_creater(
                app,
                "us",
                show_charts=[
                    "annual_return",
                    # "heatmap",
                    "industry_strength",
                    "strategy",
                    "trade",
                    "pnl_trend",
                    "industry_position",
                    "industry_profit",
                ],
                show_tables=["category", "detail", "detail_short"],
            ).get_layout(),
            settings.create_layout(app),
        ]
    else:
        return (
            page_creater(
                app,
                "cn",
                show_charts=[
                    "annual_return",
                    # "heatmap",
                    "industry_strength",
                    "strategy",
                    "trade",
                    "pnl_trend",
                    "industry_position",
                    "industry_profit",
                ],
                show_tables=["category", "detail", "cn_etf", "detail_short"],
            ).get_layout(),
        )


@app.callback(
    Output({"type": "collapsible", "page": MATCH, "index": MATCH}, "style"),
    Output({"type": "collapse-btn", "page": MATCH, "index": MATCH}, "aria-expanded"),
    Input({"type": "collapse-btn", "page": MATCH, "index": MATCH}, "n_clicks"),
    State({"type": "collapsible", "page": MATCH, "index": MATCH}, "style"),
    prevent_initial_call=True,
)
def toggle_collapse(n_clicks, current_style):

    current_style = current_style or {}

    is_open = current_style.get("maxHeight") != "0px"

    new_style = dict(current_style)

    if is_open:
        new_style.update(
            {
                "maxHeight": "0px",
                "overflow": "hidden",
                "transition": "max-height 0.25s ease",
            }
        )
    else:
        # 展开：移除高度限制，恢复由 aspectRatio 控制
        new_style.pop("maxHeight", None)
        new_style.pop("overflow", None)
        new_style["transition"] = "max-height 0.25s ease"

    return new_style, not is_open


@app.callback(
    [
        Output("tab-a-share", "className"),
        Output("tab-us-stock", "className"),
        Output("tab-a-picks", "className"),
        Output("tab-us-picks", "className"),
        Output("tab-backtest", "className"),
        Output("tab-settings", "className"),
    ],
    Input("url", "pathname"),
)
def update_active_tab(pathname):
    routes = [
        "/dash-financial-report/a-share",
        "/dash-financial-report/us-stock",
        "/dash-financial-report/a-picks",
        "/dash-financial-report/us-picks",
        "/dash-financial-report/backtest",
        "/dash-financial-report/settings",
    ]
    # 如果当前的 URL 匹配到某一个路由，赋予 "tab active" 类名，否则赋予 "tab"
    return ["tab active" if pathname == route else "tab" for route in routes]


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(server, host="0.0.0.0", port=80, ws_max_size=10 * 1024 * 1024)
