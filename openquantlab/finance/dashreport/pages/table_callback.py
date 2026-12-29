# finance/dashreport/table_callback.py

import asyncio
from contextlib import suppress
import os
import re
import sys
from time import monotonic, time as time_time

from fastapi import HTTPException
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
from finance.dashreport.asgi import session_claims, session_role
from finance import FINANCE_ROOT
from finance.dashreport.data_loader import ReportDataLoader
from finance.dashreport.utils import Header, make_dash_format_table
from finance.dashreport.pages.analysis_panel import ANALYSIS_PLACEHOLDER, analysis_id
from finance.dashreport.pages.common_prompt_presets import (
    common_prompt_for_value,
    common_prompt_summary_for_value,
    is_preset_summary,
    preset_template_for_summary,
)
from finance.dashreport.gateway import MCPServiceError, call_tool, connect_mcp
from finance.utility.app_config import get_positive_config_int
from finance.utility.llm_client import show_full_dash_process

AI_SNAPSHOT_INTERVAL = 0.25
# Dash table AI callback timeout, in seconds; kept just under the reverse-proxy ceiling.
# Configurable so an operator behind a slower proxy can raise it without editing code.
AI_TIMEOUT_SECONDS = get_positive_config_int("dash", "ai_callback_timeout_seconds", 242)

# Disconnect/reconnect support. A browser that reloads (or a callback that times out) mid
# analysis does NOT lose the answer: the MCP job keeps running because its whole state lives
# in a file on the MCP host, so the reconnect path opens the same job again through the
# read-only ``watch_job`` tool and keeps streaming it to completion. Reconnecting is triggered
# once per page load by ``analysis-epoch`` (a fresh in-memory token), never by a timer, and
# ``watch_job`` claims no slot, so it never spends extra account or global concurrency quota.
RESUME_REFRESH_HINT = "⚠️ 分析仍在后台进行，请刷新页面以继续查看结果。"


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


def is_task_preset_summary(task, current_text):
    """True when ``current_text`` is the unedited summary of the preset that produced ``task``."""
    if not task:
        return False
    template = preset_template_for_summary(current_text)
    return template is not None and template == task.get("prompt")


def _build_mcp_analysis_call(cell_info: dict, edited_text: str) -> tuple[str, dict]:
    """Translate a Dash table cell selection and optional custom prompt into an MCP tool call."""
    is_custom_query = bool(edited_text)
    symbol = cell_info.get("symbol", "")
    query_context = cell_info.get("query_context")
    is_backtest = (
        cell_info.get("table") == "trade"
        or (isinstance(query_context, dict) and query_context.get("kind") == "backtest")
    )
    if is_backtest:
        view = "backtest"
        ctx_dict = query_context if isinstance(query_context, dict) else {}
        run_id = ctx_dict.get("run_id") or None
        backtest_context = None if run_id else {
            "market": ctx_dict.get("market") or cell_info.get("page", ""),
            "symbols": ctx_dict.get("symbols") or "",
            "date": ctx_dict.get("date") or "",
        }
    else:
        view = cell_info.get("page", "")
        run_id = None
        backtest_context = None

    if is_custom_query:
        args = {"prompt": edited_text, "view": view, "symbol": symbol}
        tool_name = "submit_custom_research"
    else:
        args = {"symbol": symbol, "view": view}
        tool_name = "submit_stock_analysis"

    if run_id:
        args["run_id"] = run_id
    if backtest_context is not None:
        args["backtest_context"] = backtest_context
    return tool_name, args


def _format_reasoning_fallback(reasoning: dict) -> str:
    parts = []
    if reasoning.get("planner"):
        parts.append(f"**Query planner**\n\n{reasoning['planner']}")
    if reasoning.get("answer"):
        parts.append(reasoning["answer"])
    return "\n\n".join(parts)


async def stream_mcp_analysis(cell_info: dict, edited_text: str, account=None, resume=None):
    """Submit an AI analysis via MCP and yield throttled Dash UI snapshots including live Markdown preview.

    ``account`` is the signed-in Dash user. The MCP token behind this path names the
    superadmin role as a whole, so without it every visitor of the page would share
    one owner: their tasks, their quota and their results would be visible to each
    other. Analysis stays on the MCP path; only the backtest submission is local.

    ``resume`` reattaches to an analysis the page already started but stopped streaming
    (a reload or a callback timeout): it is the persisted task dict carrying at least a
    ``job_id`` plus the last ``body``/``thinking``/``progress``. When present this path
    does NOT submit a new job -- it opens the still-running job again through ``watch_job``
    and continues the stream to the final answer. ``watch_job`` is read-only and claims no
    slot, so reconnecting never consumes extra account or global concurrency quota.
    """
    is_custom_query = bool(edited_text)
    symbol = cell_info.get("symbol", "")
    name = cell_info.get("name", "")
    stock_header = f"Symbol: {symbol} Name: {name.strip('88+')}:" if not is_custom_query else ""
    resume = resume if isinstance(resume, dict) else {}
    job_id_ref = resume.get("job_id") or None
    task_context = {"selection": cell_info, "prompt": edited_text}
    if job_id_ref:
        task_context["job_id"] = job_id_ref

    show_full_process = await asyncio.to_thread(show_full_dash_process)
    tool_name, submit_args = _build_mcp_analysis_call(cell_info, edited_text)
    snapshots: asyncio.Queue[dict] = asyncio.Queue()
    progress_messages: list[str] = list(resume.get("progress") or [])
    preview_body = resume.get("body") or ""
    thinking_text = resume.get("thinking") or ""
    reasoning_summary: dict[str, str] = {}
    next_snapshot_at = 0.0

    if job_id_ref:
        # Reconnect: first repaint what the dead page had already shown, so the panel keeps
        # its content and spinner instead of flashing back to a blank "starting" state.
        yield {
            **task_context,
            "status": "loading",
            "header": stock_header,
            "body": preview_body,
            "progress": progress_messages.copy(),
            "thinking": thinking_text,
            "show_full_process": show_full_process,
            "stock_analysis": not is_custom_query,
            "updated_ts": time_time(),
        }
    else:
        yield {**task_context, "status": "starting", "updated_ts": time_time()}

    def put_latest(snapshot: dict):
        if snapshot.get("status") == "loading" and not snapshots.empty():
            with suppress(asyncio.QueueEmpty):
                snapshots.get_nowait()
        snapshots.put_nowait(snapshot)

    def build_loading_snapshot() -> dict:
        effective_thinking = thinking_text or _format_reasoning_fallback(reasoning_summary)
        snap = {
            "status": "loading",
            "header": stock_header,
            "progress": progress_messages.copy(),
            "thinking": effective_thinking,
            "show_full_process": show_full_process,
            "stock_analysis": not is_custom_query,
            "updated_ts": time_time(),
        }
        if job_id_ref:
            snap["job_id"] = job_id_ref
        if preview_body:
            snap["body"] = preview_body
        return snap

    def publish_loading(*, force: bool = False):
        nonlocal next_snapshot_at
        now = monotonic()
        if force or now >= next_snapshot_at:
            put_latest(build_loading_snapshot())
            next_snapshot_at = now + AI_SNAPSHOT_INTERVAL

    async def on_mcp_event(event: str, data: dict):
        nonlocal preview_body, thinking_text, reasoning_summary
        if event == "tool" and data.get("phase") == "progress":
            msg = data.get("message")
            if msg and (not progress_messages or progress_messages[-1] != msg):
                progress_messages.append(str(msg))
                publish_loading(force=True)
        elif event == "analysis_preview":
            text = data.get("text") or ""
            if text != preview_body:
                first_chunk = not preview_body and bool(text)
                preview_body = text
                publish_loading(force=first_chunk)
        elif event == "analysis_thinking":
            text = data.get("text") or ""
            if text != thinking_text:
                first_thought = not thinking_text and bool(text)
                thinking_text = text
                publish_loading(force=first_thought)
        elif event == "analysis_reasoning" and isinstance(data, dict):
            reasoning_summary = data
            if not thinking_text:
                publish_loading(force=False)

    def analysis_failure(detail) -> str:
        """Keep the reason MCP actually reported: the reader fixes that, not a guess."""
        detail = str(detail).strip() or "Analysis job failed."
        if preview_body:
            return f"{preview_body}\n\nAI analysis call exception：{detail}"
        return f"AI analysis call exception：{detail}"

    async def run_mcp_flow():
        nonlocal job_id_ref
        try:
            async with connect_mcp("admin", account) as session:
                if not job_id_ref:
                    submitted = await call_tool(session, tool_name, submit_args)
                    job_id_ref = submitted.get("job_id")
                    if not job_id_ref:
                        raise MCPServiceError("MCP did not return an analysis job ID.")
                # The job's live progress is a file on the MCP host, so this watch attaches
                # whether we just submitted it or are reconnecting after a reload/timeout.
                final_state = await call_tool(
                    session,
                    "watch_job",
                    {"job_id": job_id_ref, "stream_analysis": True},
                    emit=on_mcp_event,
                    watch=True,
                )
                if final_state.get("status") == "done":
                    answer = (final_state.get("result") or {}).get("analysis") or preview_body
                else:
                    answer = analysis_failure(final_state.get("error"))
        except HTTPException as exc:
            answer = analysis_failure(exc.detail if isinstance(exc.detail, str) else str(exc.detail))
        except Exception as exc:
            answer = analysis_failure(exc)
        final_snapshot = {
            "status": "success",
            "header": stock_header,
            "body": answer,
            "stock_analysis": not is_custom_query,
            "updated_ts": time_time(),
        }
        if job_id_ref:
            final_snapshot["job_id"] = job_id_ref
        put_latest(final_snapshot)

    worker = asyncio.create_task(run_mcp_flow())
    try:
        async with asyncio.timeout(AI_TIMEOUT_SECONDS):
            while True:
                snapshot = await snapshots.get()
                if os.getenv("FINANCE_LLM_STREAM_DEBUG") == "1":
                    print(
                        f"[Dash AI] status={snapshot['status']} "
                        f"events={len(snapshot.get('progress', []))} "
                        f"preview_chars={len(snapshot.get('body', ''))} "
                        f"reasoning_chars={len(snapshot.get('thinking', ''))}",
                        file=sys.stderr,
                        flush=True,
                    )
                yield {**task_context, **snapshot}
                if snapshot["status"] == "success":
                    return
    except TimeoutError:
        if job_id_ref:
            # The Dash callback is ending but the MCP job is still alive on the server. Leave
            # the panel loading (so the persisted task keeps its job_id) and tell the reader a
            # refresh will resume the live stream -- the reconnect callback reattaches via
            # watch_job instead of surfacing a dead "timed out" message.
            body = f"{preview_body}\n\n{RESUME_REFRESH_HINT}" if preview_body else RESUME_REFRESH_HINT
            yield {
                **task_context,
                "status": "loading",
                "header": stock_header,
                "body": body,
                "progress": progress_messages.copy(),
                "thinking": thinking_text or _format_reasoning_fallback(reasoning_summary),
                "show_full_process": show_full_process,
                "stock_analysis": not is_custom_query,
                "job_id": job_id_ref,
                "updated_ts": time_time(),
            }
        else:
            timeout_msg = "⚠️ Analysis timed out; please check and try again."
            body = f"{preview_body}\n\n{timeout_msg}" if preview_body else timeout_msg
            yield {
                **task_context,
                "status": "timeout",
                "header": stock_header,
                "body": body,
                "stock_analysis": not is_custom_query,
            }
    finally:
        if not worker.done():
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker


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

        # Per-page boot token held in a memory store: it is minted once when the document
        # loads and never changes again on that page, so it transitions None -> token exactly
        # one time per reload. The reconnect callback below triggers on it, giving us a "the
        # page just loaded" signal without any timer or polling.
        app.clientside_callback(
            """function(tick, current) {
                if (current) { return window.dash_clientside.no_update; }
                return Math.random().toString(36).slice(2);
            }""",
            Output(analysis_id("analysis-epoch", MATCH), "data"),
            Input(analysis_id("analysis-refresh", MATCH), "n_intervals"),
            State(analysis_id("analysis-epoch", MATCH), "data"),
        )

        @callback(
            Output(analysis_id("analysis-task", MATCH), "data", allow_duplicate=True),
            Input(analysis_id("analysis-epoch", MATCH), "data"),
            State(analysis_id("analysis-task", MATCH), "data"),
            prevent_initial_call=True,
            compress_payload=True,
            compress_threshold=5_000,
        )
        async def reconnect_analysis(epoch, task):
            """Reattach to an analysis that outlived the page that started it.

            ``analysis-epoch`` is minted once per reload, so this runs a single time when the
            page comes back -- never on a timer. It only acts on a persisted task that is still
            running and carries a ``job_id``, and it resumes through the read-only ``watch_job``
            stream, so a reload (or a timed-out callback) finishes on its own instead of freezing
            on a stale spinner. Because the trigger never changes while the stream runs, this
            cannot race itself or the freshly-started stream from ``start_ai``.
            """
            if not epoch or not _analysis_running(task) or not task.get("job_id"):
                return  # generator yields nothing -> analysis-task is left untouched
            claims = session_claims()
            if claims.get("role") != "admin":
                return
            cell_info = task.get("selection")
            if not cell_info:
                return
            async for snapshot in stream_mcp_analysis(
                cell_info, task.get("prompt") or "", account=claims.get("user_id"), resume=task,
            ):
                yield snapshot

        @callback(
            Output(analysis_id("ai_summary_box", MATCH), "value"),
            Output(analysis_id("analysis-preset-template", MATCH), "data"),
            Input({"type": "ai-summary-prompt-preset", "index": ALL, "scope": MATCH}, "n_clicks"),
            Input(analysis_id("analysis-visible", MATCH), "data"),
            State(analysis_id("ai_summary_box", MATCH), "value"),
            State(analysis_id("analysis-preset-template", MATCH), "data"),
            prevent_initial_call=True,
        )
        def update_analysis_prompt(clicks, task, current_text, stored_template):
            triggered = ctx.triggered_id
            if triggered is None:
                return no_update, no_update
            if triggered["type"] == "analysis-visible":
                # A finished analysis restores the box to empty once it still shows only the
                # preset summary (the full template lives in the store, not the visible editor).
                if task and current_text and is_task_preset_summary(task, current_text):
                    return "", None
                return no_update, no_update
            if not any(clicks or []):
                return no_update, no_update
            template = common_prompt_for_value(triggered["index"])
            if template is None:
                return no_update, no_update
            summary = common_prompt_summary_for_value(triggered["index"]) or ""
            # Clicking the active preset again clears the selection.
            if (current_text or "").strip() == summary.strip() and stored_template == template:
                return "", None
            return summary, template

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
            show_spinner = _analysis_running(task) and not (task or {}).get("body")
            return style, content, "show" if show_spinner else "hide"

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
            State(analysis_id("analysis-preset-template", MATCH), "data"),
            prevent_initial_call=True,
            compress_payload=True,
            compress_threshold=5_000,
        )
        async def start_ai(auto_clicks, cell_info, current_text, task, preset_template):
            claims = session_claims()
            if claims.get("role") != "admin" or _analysis_running(task) or not auto_clicks:
                return
            cell_info = _selected_analysis_cell(task, cell_info)
            if not cell_info:
                return

            edited_text = (current_text or "").strip()
            # The editor shows only a preset's short summary; send the stored full template
            # unless the user actually typed their own text over it.
            if preset_template and is_preset_summary(edited_text):
                edited_text = preset_template
            async for snapshot in stream_mcp_analysis(
                cell_info, edited_text, account=claims.get("user_id"),
            ):
                yield snapshot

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

