# finance/dashreport/table_callback.py

import asyncio
import os
import re
import sys
import threading
from time import monotonic
from unicodedata import category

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
from finance.dashreport.asgi import session_role
from finance import FINANCE_ROOT
from finance.dashreport.data_loader import ReportDataLoader
from finance.dashreport.utils import Header, make_dash_format_table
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


_AI_AMOUNT = r"(?:[+-]\s*)?(?:(?:\\\$|[¥￥€£])\s*)?\d[\d,]*(?:\.\d+)?[%‰]?"
_AI_RANGE = rf"{_AI_AMOUNT}(?:[ \t]*[-–—~～][ \t]*{_AI_AMOUNT})?"
_AI_NUMBER_RE = re.compile(
    r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日"
    r"|\d{4}[./-]\d{1,2}[./-]\d{1,2}"
    rf"|{_AI_RANGE}"
)
_AI_STOCK_CODE_RE = re.compile(r"[A-Z]{1,5}\d{4,8}")
_AI_STOCK_SECTION_RE = re.compile(
    r"^\s*(?:\*\*)?[【\[](?P<label>[^】\]]+)[】\]](?:\*\*)?\s*(?P<content>.*)$"
)

_AI_MARKDOWN_LITERAL = (
    r"`+[^\n`]+`+"
    r"|!?\[[^\]]*\]\([^)]*\)"
    r"|https?://[^\s)]+"
    r"|\$\$[^\n]*?\$\$|\\\[.*?\\\]|\\\([^\n]*?\\\)"
)
# A dollar followed by another amount cannot close an inline formula. For
# math starting with a digit, avoid consuming prose between two dollar signs.
_AI_INLINE_MATH = (
    r"(?<![\\$])\$(?:"
    r"[^\d$\s](?:\\.|[^$\\\n])*?"
    r"|\d(?:\\.|(?!\*\*)[A-Za-z0-9_.,+*/=^{}()\[\]%|!&:±×÷≤≥− \t-])*?)"
    r"(?<!\s)\$(?![\d$])"
)
_AI_MARKDOWN_CURRENCY_RE = re.compile(
    rf"{_AI_MARKDOWN_LITERAL}|{_AI_INLINE_MATH}|(?P<currency>(?<![\\$])\$(?=[ \t]*\d))",
)
_AI_MARKDOWN_PROTECTED_RE = re.compile(
    rf"{_AI_MARKDOWN_LITERAL}|{_AI_INLINE_MATH}"
    r"|\*\*[^*\n]+\*\*|__[^_\n]+__"
    r"|(?<!\*)\*(?!\*)[^*\n]+\*(?!\*)"
    r"|(?<!_)_(?!_)[^_\n]+_(?!_)"
)
_AI_NUMERIC_BOLD_RE = re.compile(rf"\*\*({_AI_RANGE})\*\*")


def _numeric_bold(token, before, after):
    # Punctuation at an emphasis boundary can stop CommonMark from pairing
    # the delimiters, for example 日**+15%**收益.
    leading = " " if before.isalnum() and category(token[0])[0] in "PS" else ""
    trailing = " " if after.isalnum() and category(token[-1])[0] in "PS" else ""
    return f"{leading}**{token}**{trailing}"


def _bold_markdown_numeric_tokens(text):
    """Escape prose currency and emphasize numbers outside Markdown and math."""

    def emphasize(line, start, end):
        parts = []
        cursor = start
        for match in _AI_NUMBER_RE.finditer(line, start, end):
            left, right = match.span()
            before = line[left - 1:left] if left else ""
            after = line[right:right + 1]
            if before == "*" or after == "*":
                # A new delimiter next to existing emphasis can create ****.
                continue
            if not line[start:left].strip() and re.match(r"\d{1,9}[.)]\s", line[left:]):
                continue
            prefix = re.search(r"[A-Za-z]+$", line[:left])
            digits = re.match(r"\d+", match.group())
            if prefix and digits and _AI_STOCK_CODE_RE.fullmatch(prefix.group() + digits.group()):
                continue
            parts.extend((line[cursor:left], _numeric_bold(match.group(), before, after)))
            cursor = right
        parts.append(line[cursor:end])
        return "".join(parts)

    parts = []
    block_end = None
    for line in str(text or "").splitlines(keepends=True):
        stripped = line.strip()
        if block_end:
            parts.append(line)
            if block_end.fullmatch(stripped):
                block_end = None
            continue
        fence = re.match(r"(`{3,}|~{3,})", stripped)
        if fence or stripped in {"$$", r"\["}:
            if fence:
                marker = fence.group()
                block_end = re.compile(re.escape(marker) + re.escape(marker[0]) + "*")
            else:
                block_end = re.compile(re.escape(r"\]" if stripped == r"\[" else "$$"))
            parts.append(line)
            continue

        line = _AI_MARKDOWN_CURRENCY_RE.sub(
            lambda match: r"\$" if match.group("currency") else match.group(), line
        )
        cursor = 0
        for protected in _AI_MARKDOWN_PROTECTED_RE.finditer(line):
            parts.append(emphasize(line, cursor, protected.start()))
            token = protected.group()
            numeric = _AI_NUMERIC_BOLD_RE.fullmatch(token)
            before = line[protected.start() - 1:protected.start()] if protected.start() else ""
            after = line[protected.end():protected.end() + 1]
            parts.append(_numeric_bold(numeric[1], before, after) if numeric else token)
            cursor = protected.end()
        parts.append(emphasize(line, cursor, len(line)))
    return "".join(parts)


def _is_markdown_table_separator(line):
    cells = line.strip().strip("|").split("|")
    return len(cells) >= 2 and all(
        re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in cells
    )


def _normalize_markdown_table_spacing(text):
    """Add the blank lines GFM tables need, without changing fenced code."""
    lines = str(text or "").splitlines()
    rendered = []
    index = 0
    in_fenced_code = False

    while index < len(lines):
        line = lines[index]
        fence = re.match(r"^\s*(`{3,}|~{3,})", line)
        if in_fenced_code or fence:
            rendered.append(line)
            if fence:
                in_fenced_code = not in_fenced_code
            index += 1
            continue

        if (
            index + 1 < len(lines)
            and "|" in line
            and _is_markdown_table_separator(lines[index + 1])
        ):
            if rendered and rendered[-1].strip():
                rendered.append("")
            rendered.extend((line.lstrip(), lines[index + 1].lstrip()))
            index += 2
            while index < len(lines) and lines[index].strip() and "|" in lines[index]:
                rendered.append(lines[index].lstrip())
                index += 1
            if index < len(lines) and lines[index].strip():
                rendered.append("")
            continue

        rendered.append(line)
        index += 1

    return "\n".join(rendered)


def _markdown_component(text):
    return dcc.Markdown(
        _bold_markdown_numeric_tokens(_normalize_markdown_table_spacing(text)),
        className="ai-summary-response",
        link_target="_blank",
        mathjax=True,
        dangerously_allow_html=False,
    )


def _stock_analysis_markdown(text):
    """Turn the default analysis' bracketed section labels into compact headings."""
    rendered_lines = []
    for line in str(text or "").splitlines():
        match = _AI_STOCK_SECTION_RE.match(line)
        if not match:
            rendered_lines.append(line)
            continue

        label = match.group("label").strip()
        content = match.group("content").strip()
        rendered_lines.extend((f"### {label}", ""))
        if content:
            rendered_lines.append(content)
    return "\n".join(rendered_lines)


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
            body = _stock_analysis_markdown(body)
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

        @callback(
            Output("ai_summary_box", "value", allow_duplicate=True),
            Input({"type": "ai-summary-prompt-preset", "index": ALL}, "n_clicks"),
            prevent_initial_call=True,
        )
        def apply_common_prompt_preset(_clicks):
            triggered_id = ctx.triggered_id
            if not isinstance(triggered_id, dict):
                return no_update
            prompt = common_prompt_for_value(triggered_id.get("index"))
            return prompt if prompt else no_update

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
                Output("store_selected_cell_info", "data", allow_duplicate=True),
                Input(
                    {"type": "auto-table", "page": ALL, "table": table_type},
                    "selected_cells",
                ),
                State({"type": "auto-table", "page": ALL, "table": table_type}, "id"),
                State(
                    {"type": "auto-table", "page": ALL, "table": table_type},
                    "derived_viewport_data",
                ),
                State("ai_is_loading", "data"),
                *backtest_states,
                prevent_initial_call=True,
                compress_payload=True,
                compress_threshold=5_000,
            )
            def _capture_cell(
                all_selected_list,
                all_table_id_list,
                all_virtual_data,
                is_loading,
                *backtest_state,
            ):
                if is_loading or not ctx.triggered_id:
                    return no_update

                # 物理下标单点切片，绝不全量循环
                triggered_id = ctx.triggered_id
                try:
                    idx = all_table_id_list.index(triggered_id)
                    selected_cells = all_selected_list[idx]
                    virtual_data = all_virtual_data[idx]
                except (ValueError, IndexError):
                    return no_update

                if not selected_cells or not virtual_data:
                    return None

                cell = selected_cells[0]
                if cell.get("column_id") != "NAME":
                    return None

                row_idx = cell.get("row")
                if row_idx is None or row_idx >= len(virtual_data):
                    return None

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
            function(value) {
                function scheduleResize() {
                    window.requestAnimationFrame(function() {
                        window.requestAnimationFrame(window._resizeAiSummaryEditor);
                    });
                }

                if (!window._resizeAiSummaryEditor) {
                    window._resizeAiSummaryEditor = function() {
                        const editor = document.getElementById("ai_summary_box");
                        if (!editor) return;

                        editor.style.height = "auto";
                        editor.style.height = Math.max(editor.scrollHeight, 28) + "px";
                    };
                }

                const editor = document.getElementById("ai_summary_box");
                if (!editor) return window.dash_clientside.no_update;

                if (window.ResizeObserver) {
                    if (!window._aiSummaryResizeObserver) {
                        window._aiSummaryResizeObserver = new ResizeObserver(function(entries) {
                            const width = entries[0].contentRect.width;
                            const lastWidth = window._aiSummaryEditorWidth;
                            window._aiSummaryEditorWidth = width;

                            // Ignore height-only changes caused by this resize operation.
                            if (lastWidth === undefined || Math.abs(width - lastWidth) > 0.5) {
                                scheduleResize();
                            }
                        });
                    }

                    if (window._aiSummaryObservedEditor !== editor) {
                        window._aiSummaryResizeObserver.disconnect();
                        window._aiSummaryResizeObserver.observe(editor);
                        window._aiSummaryObservedEditor = editor;
                        window._aiSummaryEditorWidth = editor.getBoundingClientRect().width;
                    }
                }

                if (!window._aiSummaryResizeBound) {
                    window._aiSummaryResizeBound = true;
                    window.addEventListener("resize", scheduleResize);
                    if (window.visualViewport) {
                        window.visualViewport.addEventListener("resize", scheduleResize);
                    }
                }

                scheduleResize();
                return window.dash_clientside.no_update;
            }
            """,
            Output("ai_summary_box", "style"),
            Input("ai_summary_box", "value"),
            prevent_initial_call=True,
        )

        @callback(
            Output("ai_summary_wrapper", "style"),
            Output("global_btn_ai_summary", "style"),  # 控制 AI 按钮显隐
            Output("ai_summary_done", "data"),
            Input("store_selected_cell_info", "data"),
            Input("ai_is_loading", "data"),
            State("ai_summary_done", "data"),
            prevent_initial_call=True,
        )
        def toggle_ai_summary_section(cell_info, is_loading, ai_summary_done):
            page = (
                cell_info.get("page", "").lower() if isinstance(cell_info, dict) else ""
            )
            table = (
                cell_info.get("table", "").lower()
                if isinstance(cell_info, dict)
                else ""
            )

            is_main_page = page in ["cn", "us"]
            is_trade_table = table == "trade"
            is_secondary_page = page in ["cn_dynamic", "us_dynamic"]

            margin_bottom = (
                "-20px"
                if is_secondary_page
                else "0px"
                if is_main_page and not is_trade_table
                else "20px"
            )
            margin_top = "-20px" if (is_secondary_page or is_trade_table) else "0px"
            hide_wrapper = {
                "display": "none",
                "marginBottom": margin_bottom,
                "top": margin_top,
            }
            show_wrapper = {
                "position": "relative",
                "display": "block",
                "marginBottom": margin_bottom,
                "top": margin_top,
            }

            hide_btn = {"display": "none"}
            show_btn = {"display": "inline-block", "cursor": "pointer"}

            if ctx.triggered and ctx.triggered_id == "store_selected_cell_info":
                ai_summary_done = False

            # 权限和加载状态
            if session_role() != "admin":
                return hide_wrapper, hide_btn, ai_summary_done
            if is_loading:
                return show_wrapper, hide_btn, ai_summary_done

            # 若摘要已完成（done=True），则隐藏按钮；否则正常显示
            if ai_summary_done:
                return show_wrapper, hide_btn, ai_summary_done

            if cell_info is None:
                return hide_wrapper, hide_btn, ai_summary_done

            return show_wrapper, show_btn, ai_summary_done

        @callback(
            Output("global_btn_ai_summary", "style", allow_duplicate=True),
            Input("ai_summary_box", "value"),
            Input("ai_summary_done", "data"),
            Input("ai_is_loading", "data"),
            State("store_selected_cell_info", "data"),
            prevent_initial_call=True,
        )
        def show_ai_button_for_edited_prompt(
            current_text, ai_summary_done, is_loading, cell_info
        ):
            hide_btn = {"display": "none"}
            show_btn = {"display": "inline-block", "cursor": "pointer"}

            if session_role() != "admin" or not cell_info or is_loading:
                return hide_btn

            # The textarea now holds only a user-entered prompt, never the AI response.
            return (
                show_btn
                if not ai_summary_done or (current_text or "").strip()
                else hide_btn
            )

        @callback(
            Output("ai_summary_display", "children", allow_duplicate=True),
            Output("ai_summary_box", "value", allow_duplicate=True),
            Output("ai_summary_loading_trigger", "children", allow_duplicate=True),
            Output("ai_is_loading", "data", allow_duplicate=True),
            Output("ai_summary_done", "data", allow_duplicate=True),
            Input("global_btn_ai_summary", "n_clicks"),
            State("store_selected_cell_info", "data"),
            State("ai_summary_box", "value"),
            State("ai_is_loading", "data"),
            prevent_initial_call=True,
            compress_payload=True,
            compress_threshold=5_000,
        )
        async def start_ai(auto_clicks, cell_info, current_text, is_loading):
            if session_role() != "admin" or is_loading or not auto_clicks:
                return
            if not cell_info:
                yield html.Div("No valid cell selected"), "", None, False, False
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

            yield None, "", None, True, False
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
                        if snapshot["status"] == "success":
                            yield _render_ai_summary(snapshot), no_update, None, False, True
                            return
                        yield _render_ai_summary(snapshot), no_update, no_update, no_update, no_update
            except TimeoutError:
                timeout = {"body": "⚠️ Analysis timed out; please check and try again."}
                yield _render_ai_summary(timeout), no_update, None, False, False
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

