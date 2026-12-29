"""Shared analysis panel and tab-local task stores."""

from dash import dcc, html

from finance.dashreport.pages.common_prompt_presets import common_prompt_buttons

STRATEGY_ANALYSIS_SCOPES = (
    "overview", "a-share", "us-stock", "a-picks", "us-picks",
    "full-view:cn", "full-view:us",
)
BACKTEST_ANALYSIS_SCOPE = "backtest"
ANALYSIS_PLACEHOLDER = "Select a stock name to view its AI summary."


def analysis_id(kind, scope):
    return {"type": kind, "scope": scope}


def analysis_task_stores():
    # Mounted in the application shell. ``analysis-task`` persists to sessionStorage so a
    # running analysis (with its MCP job_id) survives a page reload and reconnect_analysis can
    # reattach to it; ``analysis-epoch`` stays in memory so it is minted fresh once per reload
    # and acts as the one-shot "the page just loaded" trigger for that reconnect.
    stores = []
    for scope in (*STRATEGY_ANALYSIS_SCOPES, BACKTEST_ANALYSIS_SCOPE):
        stores.append(dcc.Store(id=analysis_id("analysis-task", scope), storage_type="session"))
        stores.append(dcc.Store(id=analysis_id("analysis-epoch", scope)))
    return stores


def build_analysis_panel(scope, market):
    return html.Div(
        id=analysis_id("ai_summary_wrapper", scope),
        className="ai-summary-wrapper",
        style={"display": "none"},
        children=[
            html.Div(
                dcc.Loading(
                    display="hide",
                    id=analysis_id("loading_ai_summary_wrapper", scope),
                    type="circle",
                    color="var(--blue-line-color)",
                    parent_style={"display": "contents"},
                    style={"position": "static", "transform": "none"},
                    children=html.Div(),
                ),
                style={
                    "position": "absolute",
                    "inset": 0,
                    "display": "flex",
                    "justifyContent": "center",
                    "alignItems": "center",
                    "zIndex": 20,
                    "pointerEvents": "none",
                },
            ),
            dcc.Interval(id=analysis_id("analysis-refresh", scope), interval=300),
            dcc.Store(id=analysis_id("analysis-visible", scope)),
            dcc.Store(id=analysis_id("analysis-market", scope), data=market),
            dcc.Store(id=analysis_id("store_selected_cell_info", scope)),
            # Holds the full template of the selected preset; the visible textarea only
            # shows a short summary so the panel never dumps the entire prompt.
            dcc.Store(id=analysis_id("analysis-preset-template", scope)),
            html.Div(
                className="ai-analysis-panel",
                style={"height": "auto", "whiteSpace": "pre-wrap", "width": "100%", "lineHeight": "1.6"},
                children=[
                    html.Div(
                        ANALYSIS_PLACEHOLDER,
                        id=analysis_id("ai_summary_display", scope),
                        className="ai-summary-display ai-summary-placeholder",
                    ),
                    html.Div(
                        html.Button(
                            "AI Analysis",
                            id=analysis_id("global_btn_ai_summary", scope),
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
                                id=analysis_id("ai_summary_box", scope),
                                value="",
                                placeholder="Type a custom prompt to override the default analysis.",
                                rows=1,
                                className="ai-summary-editor",
                            ),
                            html.Div(
                                common_prompt_buttons(scope),
                                className="ai-summary-prompt-presets",
                            ),
                        ],
                        className="ai-summary-prompt-editor",
                    ),
                ],
            ),
        ],
    )
