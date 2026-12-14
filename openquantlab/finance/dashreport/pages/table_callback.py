# finance/dashreport/table_callback.py

import asyncio
import os
import re
import sys
import threading
from time import monotonic

import httpx
from dash import (
    callback,
    Output,
    Input,
    MATCH,
    html,
    State,
    no_update,
    ctx,
    ALL,
    callback_context,
    dcc,
)
from finance.dashreport.analysis_markdown import prepare_analysis_markdown, stock_analysis_markdown
from finance.dashreport.asgi import session_role
from finance import FINANCE_ROOT
from finance.dashreport.data_loader import ReportDataLoader
from finance.dashreport.utils import Header, make_dash_format_table
from finance.dashreport.pages.analysis_panel import ANALYSIS_PLACEHOLDER, analysis_id
from finance.dashreport.pages.common_prompt_presets import common_prompt_for_value
from finance.utility.llm_client import (
    get_llm_settings,
    load_llm_prompt,
    request_llm,
    show_full_dash_process,
)
from finance.utility.custom_query import run_custom_query

AI_SNAPSHOT_INTERVAL = 0.25
AI_TIMEOUT_SECONDS = 242


def _analysis_running(task):
    return task and task["status"] in ("starting", "loading")


def _selected_analysis_cell(task, selection):
    # None means the panel just mounted. False means an explicit non-Name click.
    return task["selection"] if selection is None and task else selection


def _analysis_for_selection(task, selection):
    if not task:
        return None
    original = task["selection"]
    fields = ("page", "table", "symbol", "query_context")
    return task if all(original.get(field) == selection.get(field) for field in fields) else None


def _markdown_component(text):
    return dcc.Markdown(
        prepare_analysis_markdown(text),
        className="ai-summary-response",
        link_target="_blank",
        mathjax=True,
        dangerously_allow_html=False,
    )


def _render_ai_summary(summary):
    """Render the analysis body as safe Markdown, bolding visible numeric values."""
    if not isinstance(summary, dict):
        return _markdown_component(str(summary or ""))

    children = []
    header = summary.get("header")
    body = summary.get("body")
    progress = summary.get("progress") or []
    thinking = summary.get("thinking") or ""

    if header:
        children.append(html.Div(header, className="ai-summary-stock-header"))
    if (progress or thinking) and summary.get("show_full_process"):
        full_text = []
        if progress:
            full_text.append("\n".join(f"- {message}" for message in progress))
        if thinking:
            full_text.append(f"**Model reasoning**\n\n{thinking}")
        children.append(
            html.Div(
                dcc.Markdown(
                    "\n\n".join(full_text),
                    link_target="_blank",
                    dangerously_allow_html=False,
                ),
                className="ai-summary-progress ai-summary-activity-log",
                role="region",
                tabIndex=0,
                **{"aria-label": "Full model activity"},
            )
        )
    elif progress or thinking:
        preview = []
        for message in progress[-3:]:
            text = re.split(r" (?:Sources|Opened): ", message, maxsplit=1)[0]
            preview.append(html.Span(text, className="ai-summary-event-preview"))
        if thinking:
            excerpt = " ".join(thinking.split())
            excerpt = f"…{excerpt[-300:]}" if len(excerpt) > 300 else excerpt
            preview.append(
                html.Span(f"Reasoning: {excerpt}", className="ai-summary-reasoning-preview")
            )

        children.append(html.Div(preview, className="ai-summary-progress"))
    if body:
        if summary.get("stock_analysis"):
            body = stock_analysis_markdown(body)
        children.append(_markdown_component(body))
    return children


class TableCallback:
    """
    通用 Table 回调管理器
    """

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if not self._initialized:
            self._callback_registered = False
            self._initialized = True

    def setup_callback(self, app):
        """
        注册 table 回调（整个 app 只调用一次）
        """
        if self._callback_registered:
            return

        # Dash applies intermediate WebSocket outputs without scheduling dependent
        # callbacks. Read the current snapshot locally while this panel is mounted.
        app.clientside_callback(
            """
            function(tick, task, visible) {
                return task && task !== visible ? task : window.dash_clientside.no_update;
            }
            """,
            Output(analysis_id("analysis-visible", MATCH), "data"),
            Input(analysis_id("analysis-refresh", MATCH), "n_intervals"),
            State(analysis_id("analysis-task", MATCH), "data"),
            State(analysis_id("analysis-visible", MATCH), "data"),
        )

        @callback(
            Output(analysis_id("ai_summary_box", MATCH), "value"),
            Input({"type": "ai-summary-prompt-preset", "index": ALL, "scope": MATCH}, "n_clicks"),
            Input(analysis_id("analysis-visible", MATCH), "data"),
            State(analysis_id("ai_summary_box", MATCH), "value"),
            prevent_initial_call=True,
        )
        def update_analysis_prompt(clicks, task, current_text):
            triggered = ctx.triggered_id
            if triggered is None:
                return no_update
            if triggered["type"] == "analysis-visible":
                return "" if task and current_text and current_text.strip() == task["prompt"] else no_update
            if not any(clicks or []):
                return no_update
            return common_prompt_for_value(triggered["index"]) or no_update

        @callback(
            Output(
                {
                    "type": "dynamic-table",
                    "page": MATCH,
                    "table": MATCH,
                },
                "children",
            ),
            Input("current-theme", "data"),
            Input(
                {
                    "type": "dynamic-table",
                    "page": MATCH,
                    "table": MATCH,
                },
                "id",
            ),
            prevent_initial_call=False,  # ⚠️ 允许首屏加载
            compress_payload=True,
            compress_threshold=5_000,
        )
        def render_table(theme, table_id):
            prefix = table_id["page"]
            table_name = table_id["table"]

            try:
                # ===== 根据 table 类型选择 datasets =====
                if table_name == "category":
                    datasets = ("overall", "category")
                elif table_name == "detail":
                    datasets = ("overall", "detail")
                elif table_name == "detail_short":
                    datasets = ("overall", "detail_short")
                elif table_name == "cn_etf":
                    datasets = ("overall", "cn_etf")
                else:
                    return no_update

                data = ReportDataLoader.load(
                    prefix=prefix,
                    datasets=datasets,
                )

                df_overall = data.get("overall")

                # ===== 构造具体 table =====
                if table_name == "category":
                    if data["category"]["df"].empty:
                        return html.Div(
                            "Run Backtest",
                            style={
                                "color": "#999",
                                "padding": "20px",
                                "textAlign": "center",
                            },
                        )
                    return make_dash_format_table(
                        data["category"]["df"],
                        data["category"]["formats"],
                        prefix,
                        df_overall.at[0, "end_date"],
                        table_name,
                    )

                if table_name == "detail":
                    if data["detail"]["df"].empty:
                        return html.Div(
                            "Run Backtest",
                            style={
                                "color": "#999",
                                "padding": "20px",
                                "textAlign": "center",
                            },
                        )
                    return make_dash_format_table(
                        data["detail"]["df"],
                        data["detail"]["formats"],
                        prefix,
                        df_overall.at[0, "end_date"],
                        table_name,
                    )

                if table_name == "detail_short":
                    if data["detail_short"]["df"].empty:
                        return html.Div(
                            "Run Backtest",
                            style={
                                "color": "#999",
                                "padding": "20px",
                                "textAlign": "center",
                            },
                        )
                    return make_dash_format_table(
                        data["detail_short"]["df"],
                        data["detail_short"]["formats"],
                        prefix,
                        df_overall.at[0, "end_date"],
                        table_name,
                    )

                if table_name == "cn_etf":
                    if data["cn_etf"]["df"].empty:
                        return html.Div(
                            "Run Backtest",
                            style={
                                "color": "#999",
                                "padding": "20px",
                                "textAlign": "center",
                            },
                        )
                    return make_dash_format_table(
                        data["cn_etf"]["df"],
                        data["cn_etf"]["formats"],
                        prefix,
                        df_overall.at[0, "end_date"],
                        table_name,
                    )

            except Exception as e:
                print(f"⚠️ Table render error [{table_name}]: {e}")
                return no_update

            return no_update

        def register_table_ai_callback(app, table_type):
            """为指定类型的表格创建并注册专用的 AI 摘要抓取回调"""

            backtest_states = (
                [
                    State("backtest-data", "data"),
                    State("backtest-stocks", "value"),
                    State("backtest-date", "date"),
                ]
                if table_type == "trade"
                else []
            )

            @callback(
                Output(analysis_id("store_selected_cell_info", MATCH), "data", allow_duplicate=True),
                Input(
                    {"type": "auto-table", "page": ALL, "table": table_type},
                    "selected_cells",
                ),
                State({"type": "auto-table", "page": ALL, "table": table_type}, "id"),
                State(
                    {"type": "auto-table", "page": ALL, "table": table_type},
                    "derived_viewport_data",
                ),
                State(analysis_id("analysis-market", MATCH), "data"),
                State(analysis_id("analysis-task", MATCH), "data"),
                *backtest_states,
                prevent_initial_call=True,
                compress_payload=True,
                compress_threshold=5_000,
            )
            def _capture_cell(
                all_selected_list,
                all_table_id_list,
                all_virtual_data,
                market,
                task,
                *backtest_state,
            ):
                triggered_id = ctx.triggered_id
                if (
                    not isinstance(triggered_id, dict)
                    or (market is not None and triggered_id["page"] != market)
                    or _analysis_running(task)
                ):
                    return no_update

                # 物理下标单点切片，绝不全量循环
                try:
                    idx = all_table_id_list.index(triggered_id)
                    selected_cells = all_selected_list[idx]
                    virtual_data = all_virtual_data[idx]
                except (ValueError, IndexError):
                    return no_update

                if not selected_cells:
                    return no_update

                cell = selected_cells[0]
                if cell.get("column_id") != "NAME":
                    return False

                row_idx = cell.get("row")
                if not virtual_data or row_idx is None or not 0 <= row_idx < len(virtual_data):
                    return no_update

                row = virtual_data[row_idx]
                cell_info = {
                    "row": row_idx,
                    "page": triggered_id["page"],
                    "table": triggered_id["table"],
                    "symbol": row.get("SYMBOL_o", row.get("SYMBOL", "")),
                    "name": row.get("NAME_o", row.get("NAME", "")),
                }
                if table_type == "trade" and len(backtest_state) == 3:
                    run_data, input_symbols, selected_date = backtest_state
                    run_data = run_data if isinstance(run_data, dict) else {}
                    cell_info["query_context"] = {
                        "kind": "backtest",
                        "run_id": run_data.get("run_id"),
                        "market": run_data.get("market") or triggered_id["page"],
                        # Prefer the exact universe from the completed run. The input field
                        # may have changed since the table was generated.
                        "symbols": run_data.get("s") or input_symbols or "",
                        "date": run_data.get("date") or selected_date or "",
                    }
                return cell_info

        [register_table_ai_callback(app, t) for t in ["detail", "trade"]]

        app.clientside_callback(
            """
            function(value, id) {
                const editor = document.getElementById(JSON.stringify({scope: id.scope, type: id.type}));
                if (!editor) return window.dash_clientside.no_update;

                const resize = node => {
                    if (!node.offsetWidth) return;
                    node.style.height = "auto";
                    node.style.height = Math.max(node.scrollHeight, 28) + "px";
                };
                if (window.ResizeObserver && !window._analysisEditorObserver) {
                    const widths = new WeakMap();
                    window._analysisEditorObserver = new ResizeObserver(entries => {
                        for (const {target, contentRect} of entries) {
                            if (widths.get(target) === contentRect.width) continue;
                            widths.set(target, contentRect.width);
                            requestAnimationFrame(() => resize(target));
                        }
                    });
                    window._analysisEditors = new Set();
                }
                if (window._analysisEditorObserver) {
                    const observer = window._analysisEditorObserver;
                    const editors = window._analysisEditors;
                    for (const node of editors) {
                        if (node.isConnected) continue;
                        observer.unobserve(node);
                        editors.delete(node);
                    }
                    observer.observe(editor);
                    editors.add(editor);
                }
                requestAnimationFrame(() => resize(editor));
                return window.dash_clientside.no_update;
            }
            """,
            Output(analysis_id("ai_summary_box", MATCH), "style"),
            Input(analysis_id("ai_summary_box", MATCH), "value"),
            State(analysis_id("ai_summary_box", MATCH), "id"),
        )

        app.clientside_callback(
            """
            function(style, selection, id) {
                const node = document.getElementById(JSON.stringify({scope: id.scope, type: id.type}));
                if (!node) return window.dash_clientside.no_update;
                window._analysisScrollState ??= new WeakMap();
                const key = style?.display === "block" ? (selection?.symbol ?? "") : null;
                if (window._analysisScrollState.get(node) !== key) {
                    window._analysisScrollState.set(node, key);
                    if (key !== null) {
                        requestAnimationFrame(() => {
                            if (node.isConnected) {
                                node.scrollIntoView({block: "nearest", behavior: "smooth"});
                            }
                        });
                    }
                }
                return window.dash_clientside.no_update;
            }
            """,
            Output(analysis_id("ai_summary_wrapper", MATCH), "id"),
            Input(analysis_id("ai_summary_wrapper", MATCH), "style"),
            Input(analysis_id("store_selected_cell_info", MATCH), "data"),
            State(analysis_id("ai_summary_wrapper", MATCH), "id"),
            prevent_initial_call=True,
        )

        @callback(
            Output(analysis_id("ai_summary_wrapper", MATCH), "style"),
            Output(analysis_id("ai_summary_display", MATCH), "children"),
            Output(analysis_id("loading_ai_summary_wrapper", MATCH), "display"),
            Input(analysis_id("analysis-visible", MATCH), "data"),
            Input(analysis_id("store_selected_cell_info", MATCH), "data"),
        )
        def render_analysis(task, selection):
            cell = _selected_analysis_cell(task, selection)
            if session_role() != "admin":
                return {"display": "none"}, ANALYSIS_PLACEHOLDER, "hide"
            if not cell:
                return {"display": "none"}, no_update, "hide"

            is_trade_table = cell.get("table") == "trade"
            is_secondary_page = cell.get("page") in ("cn_dynamic", "us_dynamic")
            style = {
                "position": "relative",
                "display": "block",
                "marginBottom": "-20px" if is_secondary_page else "20px" if is_trade_table else "0px",
                "top": "-20px" if (is_secondary_page or is_trade_table) else "0px",
            }
            content = ANALYSIS_PLACEHOLDER
            if task:
                content = _render_ai_summary(task)
                original_symbol = task["selection"].get("symbol")
                if original_symbol and not _analysis_for_selection(task, cell):
                    content.insert(0, html.Div(
                        f"Previous analysis · {original_symbol}",
                        className="ai-summary-stock-header",
                    ))
            return style, content, "show" if _analysis_running(task) else "hide"

        @callback(
            Output(analysis_id("global_btn_ai_summary", MATCH), "style"),
            Input(analysis_id("analysis-visible", MATCH), "data"),
            Input(analysis_id("store_selected_cell_info", MATCH), "data"),
            Input(analysis_id("ai_summary_box", MATCH), "value"),
        )
        def show_analysis_button(task, selection, current_text):
            hide = {"display": "none"}
            cell = _selected_analysis_cell(task, selection)
            if session_role() != "admin" or not cell or _analysis_running(task):
                return hide
            active_task = _analysis_for_selection(task, cell)
            if active_task and active_task["status"] == "success" and not (current_text or "").strip():
                return hide
            return {"display": "inline-block", "cursor": "pointer"}

        @callback(
            Output(analysis_id("analysis-task", MATCH), "data"),
            Input(analysis_id("global_btn_ai_summary", MATCH), "n_clicks"),
            State(analysis_id("store_selected_cell_info", MATCH), "data"),
            State(analysis_id("ai_summary_box", MATCH), "value"),
            State(analysis_id("analysis-task", MATCH), "data"),
            prevent_initial_call=True,
            compress_payload=True,
            compress_threshold=5_000,
        )
        async def start_ai(auto_clicks, cell_info, current_text, task):
            if session_role() != "admin" or _analysis_running(task) or not auto_clicks:
                return
            cell_info = _selected_analysis_cell(task, cell_info)
            if not cell_info:
                return

            edited_text = (current_text or "").strip()
            is_custom_query = bool(edited_text)
            symbol = cell_info.get("symbol", "")
            name = cell_info.get("name", "")
            prompt = edited_text or load_llm_prompt("stock_analysis", symbol=symbol)
            loop = asyncio.get_running_loop()
            snapshots = asyncio.Queue(maxsize=1)
            stopped = threading.Event()

            def replace_snapshot(snapshot):
                if snapshots.full():
                    snapshots.get_nowait()
                snapshots.put_nowait(snapshot)

            def send(snapshot):
                # A slow browser only needs the latest rendered state. The
                # LLM worker remains independent of WebSocket disconnects.
                if not stopped.is_set():
                    try:
                        loop.call_soon_threadsafe(replace_snapshot, snapshot)
                    except RuntimeError:
                        pass

            def llm_worker():
                streamed_parts = []
                progress_messages = []
                thinking_parts = []
                next_snapshot_at = 0.0
                stock_header = (
                    f"Symbol: {symbol} Name: {name.strip('88+')}:"
                    if not is_custom_query
                    else ""
                )

                def publish_snapshot(*, force=False):
                    nonlocal next_snapshot_at
                    now = monotonic()
                    if force or now >= next_snapshot_at:
                        send({
                            "status": "loading",
                            "header": stock_header,
                            "progress": progress_messages.copy(),
                            "thinking": "".join(thinking_parts),
                            "show_full_process": show_full_process,
                        })
                        next_snapshot_at = now + AI_SNAPSHOT_INTERVAL

                def publish_progress(message):
                    if message and (not progress_messages or progress_messages[-1] != message):
                        progress_messages.append(message)
                        publish_snapshot(force=True)

                def publish_thinking_delta(delta):
                    if delta:
                        thinking_parts.append(str(delta))
                        publish_snapshot(force=len(thinking_parts) == 1)

                try:
                    show_full_process = show_full_dash_process()
                    if is_custom_query:
                        answer = run_custom_query(
                            prompt,
                            page=cell_info.get("page", ""),
                            selected_symbol=symbol,
                            query_context=cell_info.get("query_context"),
                            on_text_delta=streamed_parts.append,
                            on_progress=publish_progress,
                            on_thinking_delta=publish_thinking_delta,
                        )
                    else:
                        answer = request_llm(
                            get_llm_settings("stock_analysis"),
                            prompt,
                            on_text_delta=streamed_parts.append,
                            on_progress=publish_progress,
                            on_thinking_delta=publish_thinking_delta,
                        )
                except Exception as exc:
                    answer = (
                        "web search timed out; please try again later."
                        if isinstance(exc, httpx.TimeoutException)
                        else f"AI analysis call exception：{exc}"
                    )
                    if streamed_parts:
                        answer = "".join(streamed_parts) + "\n\n" + answer

                send({"status": "success", "body": answer, "stock_analysis": not is_custom_query})

            task_context = {"selection": cell_info, "prompt": edited_text}
            yield {**task_context, "status": "starting"}
            threading.Thread(target=llm_worker, name="dash-ai-stream", daemon=True).start()
            try:
                async with asyncio.timeout(AI_TIMEOUT_SECONDS):
                    while True:
                        snapshot = await snapshots.get()
                        if os.getenv("FINANCE_LLM_STREAM_DEBUG") == "1":
                            print(
                                f"[Dash AI] status={snapshot['status']} "
                                f"events={len(snapshot.get('progress', []))} "
                                f"reasoning_chars={len(snapshot.get('thinking', ''))}",
                                file=sys.stderr,
                                flush=True,
                            )
                        yield {**task_context, **snapshot}
                        if snapshot["status"] == "success":
                            return
            except TimeoutError:
                yield {
                    **task_context,
                    "status": "timeout",
                    "body": "⚠️ Analysis timed out; please check and try again.",
                }
            finally:
                stopped.set()

        # Count the filtered rows before paging, entirely in this table's browser callback.
        app.clientside_callback(
            "indices => `Total ${Array.isArray(indices) ? indices.length : 0} Rows`",
            Output({"type": "auto-table-count", "page": MATCH, "table": MATCH}, "children"),
            Input(
                {"type": "auto-table", "page": MATCH, "table": MATCH},
                "derived_virtual_indices",
            ),
        )

        target_tables = [
            ("cn", "detail"),
            ("cn", "cn_etf"),
            ("us", "detail"),
            ("cn_dynamic", "detail"),
            ("us_dynamic", "detail"),
        ]

        # 监听表格勾选/点击变动，更新对应的 selected-store
        for page, table in target_tables:

            @callback(
                Output(
                    {"type": "selected-store", "page": page, "table": table}, "data"
                ),
                Input(
                    {"type": "auto-table", "page": page, "table": table},
                    "selected_row_ids",
                ),
                State({"type": "auto-table", "page": page, "table": table}, "data"),
                compress_payload=True,
                compress_threshold=5_000,
            )
            def sync_selected(selected_row_ids, data):
                if not selected_row_ids or not data:
                    return []
                # 构建 id -> symbol 映射
                id_to_symbol = {
                    str(row.get("id", "")): (
                        row.get("SYMBOL_o") or row.get("SYMBOL") or row.get("IDX")
                    )
                    for row in data
                }
                symbols = []
                for row_id in selected_row_ids:
                    sym = id_to_symbol.get(str(row_id))
                    if sym and sym not in symbols:
                        symbols.append(str(sym).strip())
                return symbols

            # 2. 点击 Subtitle 携带 symbols 跳转至回测页（保持原逻辑不变）
            @callback(
                [
                    Output("url", "pathname", allow_duplicate=True),
                    Output("selected-symbols-store", "data", allow_duplicate=True),
                ],
                Input(
                    {"type": "subtitle-click", "page": page, "table": table}, "n_clicks"
                ),
                State({"type": "selected-store", "page": page, "table": table}, "data"),
                prevent_initial_call=True,
            )
            def jump_to_backtest(n_clicks, symbols, page=page, table=table):
                if not n_clicks or not symbols:
                    return no_update, no_update
                target_market = "us" if page in ("us", "us_dynamic") else "cn"
                return "/dash-financial-report/backtest", {
                    "market": target_market,
                    "symbols": symbols,
                }

            app.clientside_callback(
                """
                function(activeCell, currentSelectedIds, currentConditionalStyles) {
                    if (!activeCell || activeCell.column_id !== 'NAME' || !activeCell.row_id) {
                        return [
                            window.dash_clientside.no_update, 
                            window.dash_clientside.no_update, 
                            window.dash_clientside.no_update
                        ];
                    }
                    
                    var rowId = activeCell.row_id;                    
                    var selectedSet = new Set(currentSelectedIds || []);
                    if (selectedSet.has(rowId)) {
                        selectedSet.delete(rowId);
                    } else {
                        selectedSet.add(rowId);
                    }
                    var selectedIds = Array.from(selectedSet);
                    
                    
                    var baseStyles = (currentConditionalStyles || []).filter(function(rule) {
                        return !rule || !rule._is_idx_selected;
                    });
                    
                    if (selectedIds.length > 0) {
                        var query = selectedIds.map(function(id) {
                            return '{id} = "' + id + '"';
                        }).join(" || ");

                        baseStyles.push({
                            "if": {
                                "filter_query": query,
                                "column_id": "IDX"
                            },
                            "backgroundColor": "var(--positive-databar-color)",                         
                            "_is_idx_selected": true
                        });
                    }
                    
                    return [selectedIds, baseStyles, null];
                }
                """,
                [
                    Output(
                        {"type": "auto-table", "page": page, "table": table},
                        "selected_row_ids",
                    ),
                    Output(
                        {"type": "auto-table", "page": page, "table": table},
                        "style_data_conditional",
                    ),
                    Output(
                        {"type": "auto-table", "page": page, "table": table},
                        "active_cell",
                    ),
                ],
                Input(
                    {"type": "auto-table", "page": page, "table": table}, "active_cell"
                ),
                [
                    State(
                        {"type": "auto-table", "page": page, "table": table},
                        "selected_row_ids",
                    ),
                    State(
                        {"type": "auto-table", "page": page, "table": table},
                        "style_data_conditional",
                    ),
                ],
                prevent_initial_call=True,
            )

        # ---------- 同步跳转的市场类型 ----------
        @callback(
            Output("backtest-market", "value"),
            Input("url", "pathname"),  # 监听页面路径加载
            State("selected-symbols-store", "data"),
            prevent_initial_call=False,
        )
        def sync_backtest_market(pathname, stored_data):
            if stored_data and isinstance(stored_data, dict):
                target_market = stored_data.get("market")
                if target_market:
                    return target_market

            return "cn"

        self._callback_registered = True

