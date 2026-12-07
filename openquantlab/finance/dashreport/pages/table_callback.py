# finance/dashreport/table_callback.py

import re
import threading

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
from flask import session
from finance.dashreport.data_loader import ReportDataLoader
from finance.dashreport.utils import Header, make_dash_format_table
from finance.dashreport.pages.common_prompt_presets import common_prompt_for_value
from finance.utility.llm_client import (
    get_llm_settings,
    load_llm_prompt,
    request_llm,
)
from finance.utility.custom_query import run_custom_query

AI_TASK_CACHE = {}
cache_lock = threading.Lock()


def summarize_prompt(prompt, max_length=180):
    """Return a compact first-sentence preview of the prompt shown to the user."""
    prompt = (prompt or "").strip()
    if not prompt:
        return ""

    sentence_end = re.search(r"[。.!?！？]", prompt)
    if sentence_end:
        prompt = prompt[: sentence_end.end()]
    else:
        prompt = prompt.splitlines()[0]

    prompt = re.sub(r"\s+", " ", prompt).strip()
    if len(prompt) > max_length:
        prompt = prompt[: max_length - 1].rstrip() + "…"
    return prompt


_AI_NUMBER_RE = re.compile(
    r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日"
    r"|\d{4}[./-]\d{1,2}[./-]\d{1,2}"
    r"|(?:[+-]\s*)?(?:[$¥￥€£]\s*)?\d[\d,]*(?:\.\d+)?(?:%|‰)?"
)
_AI_STOCK_CODE_RE = re.compile(r"[A-Z]{1,5}\d{4,8}")
_AI_STOCK_SECTION_RE = re.compile(
    r"^\s*(?:\*\*)?[【\[](?P<label>[^】\]]+)[】\]](?:\*\*)?\s*(?P<content>.*)$"
)


_AI_MARKDOWN_PROTECTED_RE = re.compile(
    r"`{1,3}[^`]*?`{1,3}"
    r"|\$\$.*?\$\$|\\\[.*?\\\]|\\\([^\n]*?\\\)"
    r"|!?\[[^\]]*\]\([^)]*\)"
    r"|https?://[^\s)]+"
    r"|\*\*[^*\n]+\*\*|__[^_\n]+__"
    r"|(?<!\*)\*(?!\*)[^*\n]+\*(?!\*)"
    r"|(?<!_)_(?!_)[^_\n]+_(?!_)"
)


def _bold_markdown_numeric_tokens(text):
    """Emphasize visible numeric text without changing Markdown syntax or URLs."""
    text = str(text or "")

    def emphasize(segment):
        parts = []
        cursor = 0
        for match in _AI_NUMBER_RE.finditer(segment):
            start, end = match.span()
            token = match.group()
            if (
                not segment[:start].strip()
                and re.match(r"\d{1,9}[.)]\s", segment[start:])
            ):
                # Preserve Markdown ordered-list markers such as `1.` and `2)`.
                continue
            word_start = start
            while (
                word_start > 0
                and segment[word_start - 1].isascii()
                and segment[word_start - 1].isalnum()
            ):
                word_start -= 1
            word_end = end
            while (
                word_end < len(segment)
                and segment[word_end].isascii()
                and segment[word_end].isalnum()
            ):
                word_end += 1
            if _AI_STOCK_CODE_RE.fullmatch(segment[word_start:word_end]):
                continue
            parts.extend((segment[cursor:start], f"**{token}**"))
            cursor = end
        parts.append(segment[cursor:])
        return "".join(parts)

    parts = []
    cursor = 0
    in_fenced_code = False
    for line in text.splitlines(keepends=True):
        fence = re.match(r"^\s*(`{3,}|~{3,})", line)
        if in_fenced_code or fence:
            parts.append(line)
            if fence:
                in_fenced_code = not in_fenced_code
            cursor += len(line)
            continue

        line_end = cursor + len(line)
        line_text = text[cursor:line_end]
        line_parts = []
        line_cursor = 0
        for protected in _AI_MARKDOWN_PROTECTED_RE.finditer(line_text):
            line_parts.append(emphasize(line_text[line_cursor:protected.start()]))
            line_parts.append(protected.group())
            line_cursor = protected.end()
        line_parts.append(emphasize(line_text[line_cursor:]))
        parts.append("".join(line_parts))
        cursor = line_end
    if not text:
        return text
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
    prompt = summary.get("prompt")
    progress = summary.get("progress") or []

    if header:
        children.append(html.Div(header, className="ai-summary-stock-header"))
    if progress:
        progress_text = "\n".join(f"- {message}" for message in progress)
        children.append(
            dcc.Markdown(
                _bold_markdown_numeric_tokens(progress_text),
                className="ai-summary-response ai-summary-progress",
                link_target="_blank",
                dangerously_allow_html=False,
            )
        )
    if body:
        if header:
            body = _stock_analysis_markdown(body)
        children.append(_markdown_component(body))
    if prompt:
        children.append(
            html.Div(
                [
                    html.Div(
                        "Submitted Prompt (summary):",
                        className="ai-summary-prompt-label",
                    ),
                    html.Div(
                        f"{prompt}",
                        className="ai-summary-prompt-text",
                    ),
                ],
                className="ai-summary-prompt",
            )
        )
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
            if session.get("role") != "admin":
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

            if session.get("role") != "admin" or not cell_info or is_loading:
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
            Output("ai_polling_timer", "n_intervals"),
            Output("ai_polling_timer", "disabled", allow_duplicate=True),
            Input("global_btn_ai_summary", "n_clicks"),
            State("store_selected_cell_info", "data"),
            State("ai_summary_box", "value"),
            State("ai_is_loading", "data"),
            prevent_initial_call=True,
        )
        def start_ai(auto_clicks, cell_info, current_text, is_loading):
            triggered_id = ctx.triggered_id

            if is_loading:
                return (no_update,) * 6
            if not cell_info:
                message = "No valid cell selected"
                return html.Div(message), "", None, False, 0, True

            if triggered_id != "global_btn_ai_summary" or not auto_clicks:
                return (no_update,) * 6

            edited_text = (current_text or "").strip()
            is_manual_request = bool(edited_text)

            symbol = cell_info.get("symbol", "")
            name = cell_info.get("name", "")
            task_key = f"{symbol}"

            if is_manual_request:
                prompt = edited_text
            else:
                prompt = load_llm_prompt("stock_analysis", symbol=symbol)

            # 使用线程锁安全地写入初始化状态
            with cache_lock:
                AI_TASK_CACHE[task_key] = {
                    "status": "loading",
                    "result": None,
                    "partial_result": None,
                    "prompt_summary": summarize_prompt(prompt),
                    "progress_version": 0,
                    "progress_version_seen": 0,
                }

            def async_llm_worker(
                sym,
                nm,
                key,
                request_prompt,
                include_stock_header,
                page,
                is_custom_query,
                query_context,
            ):
                streamed_parts = []
                progress_messages = []
                stock_header = (
                    f"Symbol: {sym} Name: {nm.strip('88+')}:"
                    if include_stock_header
                    else ""
                )

                def publish_progress(message):
                    if not message:
                        return
                    is_new_message = (
                        not progress_messages or progress_messages[-1] != message
                    )
                    if is_new_message:
                        progress_messages.append(message)
                    with cache_lock:
                        task = AI_TASK_CACHE.get(key)
                        if task and task.get("status") == "loading":
                            if is_new_message:
                                task["progress_version"] = (
                                    task.get("progress_version", 0) + 1
                                )
                            task["partial_result"] = {
                                "header": stock_header,
                                "progress": progress_messages[-30:],
                                "body": "".join(streamed_parts),
                            }

                def publish_delta(delta):
                    streamed_parts.append(delta)
                    with cache_lock:
                        task = AI_TASK_CACHE.get(key)
                        if task and task.get("status") == "loading":
                            task["partial_result"] = {
                                "header": stock_header,
                                "progress": progress_messages[-30:],
                                "body": "".join(streamed_parts),
                            }

                try:
                    if is_custom_query:
                        ai_result = run_custom_query(
                            request_prompt,
                            page=page,
                            selected_symbol=sym,
                            query_context=query_context,
                            on_text_delta=publish_delta,
                            on_progress=publish_progress,
                        )
                    else:
                        publish_progress("Preparing selected-stock analysis…")
                        llm_settings = get_llm_settings("stock_analysis")
                        if any(
                            str(tool.get("type", "")).startswith("web_search")
                            for tool in llm_settings.get("tools", [])
                            if isinstance(tool, dict)
                        ):
                            publish_progress(
                                "Submitting the analysis request with web search enabled…"
                            )
                        else:
                            publish_progress("Submitting the analysis request…")
                        ai_result = request_llm(
                            llm_settings,
                            request_prompt,
                            on_text_delta=publish_delta,
                            on_progress=publish_progress,
                        )
                except httpx.TimeoutException:
                    ai_result = "web search timed out; please try again later."
                    if streamed_parts:
                        ai_result = "".join(streamed_parts) + "\n\n" + ai_result
                except Exception as e:
                    ai_result = f"AI analysis call exception：{str(e)}"
                    if streamed_parts:
                        ai_result = "".join(streamed_parts) + "\n\n" + ai_result

                # Keep header, analysis and submitted prompt separate for rich rendering.
                with cache_lock:
                    previous_task = AI_TASK_CACHE.get(key) or {}
                    unseen_progress = previous_task.get(
                        "progress_version", 0
                    ) > previous_task.get("progress_version_seen", 0)
                    has_search_progress = any(
                        any(
                            marker in message.lower()
                            for marker in (
                                "searching the web",
                                "search complete",
                                "reading source pages",
                                "source review complete",
                                "web search step",
                            )
                        )
                        for message in progress_messages
                    )
                    progress_was_missed = unseen_progress and has_search_progress
                    AI_TASK_CACHE[key] = {
                        "status": (
                            "success_pending_progress"
                            if progress_was_missed
                            else "success"
                        ),
                        "result": {
                            "header": stock_header,
                            "body": ai_result,
                            "prompt": summarize_prompt(request_prompt),
                        },
                        "pending_progress": (
                            {
                                "header": stock_header,
                                "progress": progress_messages[-30:],
                                "body": "",
                            }
                            if progress_was_missed
                            else None
                        ),
                        "prompt_summary": summarize_prompt(request_prompt),
                    }

            # 异步启动
            thread = threading.Thread(
                target=async_llm_worker,
                args=(
                    symbol,
                    name,
                    task_key,
                    prompt,
                    not is_manual_request,
                    cell_info.get("page", ""),
                    is_manual_request,
                    cell_info.get("query_context"),
                ),
            )
            thread.daemon = True
            thread.start()

            message = "Performing analysis, please wait..."
            return html.Div(message), "", None, True, 0, False

        @callback(
            Output("ai_summary_display", "children", allow_duplicate=True),
            Output("ai_summary_loading_trigger", "children", allow_duplicate=True),
            Output("ai_is_loading", "data", allow_duplicate=True),
            Output("ai_polling_timer", "disabled", allow_duplicate=True),
            Output("ai_summary_done", "data", allow_duplicate=True),
            Input("ai_polling_timer", "n_intervals"),
            State("store_selected_cell_info", "data"),
            prevent_initial_call=True,
        )
        def poll_ai_status(n_intervals, cell_info):
            if not cell_info or not ctx.triggered_id:
                return (no_update,) * 5

            task_key = f"{cell_info.get('symbol', '')}"

            with cache_lock:
                task_data = AI_TASK_CACHE.get(task_key)
                if (
                    task_data
                    and task_data.get("status") == "loading"
                    and task_data.get("partial_result")
                ):
                    task_data["progress_version_seen"] = task_data.get(
                        "progress_version", 0
                    )

            if task_data and task_data.get("status") == "success_pending_progress":
                with cache_lock:
                    current_task = AI_TASK_CACHE.get(task_key)
                    pending_progress = (current_task or {}).get("pending_progress")
                    if current_task:
                        current_task["status"] = "success"
                        current_task["pending_progress"] = None

                if pending_progress:
                    return (
                        _render_ai_summary(pending_progress),
                        no_update,
                        no_update,
                        no_update,
                        no_update,
                    )

            if not task_data or task_data.get("status") == "loading":
                if n_intervals > 120:  # 超时控制
                    timeout_text = (
                        "⚠️ Analysis timed out; please check and try again.\n\n"
                        f"Submitted Prompt (summary):\n"
                        f"{(task_data or {}).get('prompt_summary', '')}"
                    )
                    return (
                        _render_ai_summary({"body": timeout_text}),
                        None,
                        False,
                        True,
                        False,
                    )

                partial_result = (task_data or {}).get("partial_result", "")
                if partial_result:
                    return (
                        _render_ai_summary(partial_result),
                        no_update,
                        no_update,
                        no_update,
                        no_update,
                    )

                return (no_update,) * 5

            if task_data.get("status") == "success":
                final_summary = task_data.get("result") or {
                    "body": "No valid content obtained"
                }

                with cache_lock:
                    AI_TASK_CACHE.pop(task_key, None)

                return _render_ai_summary(final_summary), None, False, True, True

            return (no_update,) * 5

        @callback(
            Output({"type": "auto-table-count", "page": ALL, "table": ALL}, "children"),
            Input(
                {"type": "auto-table", "page": ALL, "table": ALL},
                "derived_virtual_indices",
            ),
        )
        def update_row_count(indices_list):
            return [
                f"Total {len(idx) if idx is not None else 0} Rows"
                for idx in indices_list
            ]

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

