# finance/dashreport/table_callback.py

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
)
from finance.dashreport.data_loader import ReportDataLoader
from finance.dashreport.utils import Header, make_dash_format_table
import threading
import os
from openai import OpenAI
from dotenv import load_dotenv
import httpx
from flask import session
import re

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
                prevent_initial_call=True,
            )
            def _capture_cell(
                all_selected_list, all_table_id_list, all_virtual_data, is_loading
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
                return {
                    "row": row_idx,
                    "page": triggered_id["page"],
                    "table": triggered_id["table"],
                    "symbol": row.get("SYMBOL_o", row.get("SYMBOL", "")),
                    "name": row.get("NAME_o", row.get("NAME", "")),
                }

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
                        editor.style.height = Math.max(editor.scrollHeight, 34) + "px";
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
                "0px"
                if (is_main_page and not is_trade_table) or is_secondary_page
                else "20px"
            )
            margin_top = "-20px" if (is_secondary_page or is_trade_table) else "0px"
            position_offset = (
                {"marginTop": margin_top}
                if is_secondary_page
                else {"top": margin_top}
            )

            hide_wrapper = {
                "display": "none",
                "marginBottom": margin_bottom,
                **position_offset,
            }
            show_wrapper = {
                "position": "relative",
                "display": "block",
                "marginBottom": margin_bottom,
                **position_offset,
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
            Input("ai_summary_generated_value", "data"),
            Input("ai_summary_done", "data"),
            Input("ai_is_loading", "data"),
            State("store_selected_cell_info", "data"),
            prevent_initial_call=True,
        )
        def show_ai_button_for_edited_prompt(
            current_text, generated_text, ai_summary_done, is_loading, cell_info
        ):
            hide_btn = {"display": "none"}
            show_btn = {"display": "inline-block", "cursor": "pointer"}

            if session.get("role") != "admin" or not cell_info or is_loading:
                return hide_btn

            # The stored value is the last server-written text, so the AI response itself
            # does not count as a user edit.
            has_edited_content = (current_text or "").strip() != (
                generated_text or ""
            ).strip()
            if ai_summary_done and has_edited_content:
                return show_btn
            if ai_summary_done:
                return hide_btn

            return no_update

        @callback(
            Output("ai_summary_box", "value", allow_duplicate=True),
            Output("ai_summary_loading_trigger", "children", allow_duplicate=True),
            Output("ai_is_loading", "data", allow_duplicate=True),
            Output("ai_polling_timer", "n_intervals"),
            Output("ai_polling_timer", "disabled", allow_duplicate=True),
            Output("ai_summary_generated_value", "data", allow_duplicate=True),
            Input("global_btn_ai_summary", "n_clicks"),
            State("store_selected_cell_info", "data"),
            State("ai_summary_box", "value"),
            State("ai_summary_generated_value", "data"),
            State("ai_is_loading", "data"),
            prevent_initial_call=True,
        )
        def start_ai(auto_clicks, cell_info, current_text, generated_text, is_loading):
            triggered_id = ctx.triggered_id

            if is_loading:
                return no_update, no_update, no_update, no_update, no_update, no_update
            if not cell_info:
                message = "No valid cell selected"
                return message, None, False, 0, True, message

            if triggered_id != "global_btn_ai_summary" or not auto_clicks:
                return no_update, no_update, no_update, no_update, no_update, no_update

            edited_text = (current_text or "").strip()
            last_generated_text = (generated_text or "").strip()
            is_manual_request = bool(edited_text and edited_text != last_generated_text)

            symbol = cell_info.get("symbol", "")
            name = cell_info.get("name", "")
            task_key = f"{symbol}"

            if is_manual_request:
                prompt = edited_text
            else:
                prompt = (
                    f"总结【{symbol}】最新资讯，300字内单段纯文本，禁标题/序号/前缀/综上所述/市场名称(如A股/美股)。\n"
                    f"包含字段：\n"
                    f"1.最新财报：先联网检索公司IR或交易所公告，按公告发布日期选择最近发布的一份，不要仅按报告期判断；"
                    f"必须以“YYYY.MM.DD财报：”标明发布日期，并注明报告期、营收/利润增幅、自由现金流；"
                    f"若无法核实财报发布日期，明确写“发布日期未核实”，不得把旧财报说成刚发布；\n"
                    f"2.估值与分位：执行两次独立检索PE/PB 百分位 A股检索亿牛网（eniu.com） 和 乌龟量化（wglh.com），美股检索GuruFocus或者Macrotrends；\n"
                    f"  严格采用PE(TTM)与PB(MRQ)，严禁混用预期PE；排除同业排名百分位，是自身历史PE/PB百分位；"
                    f"日期格式：YYYY.MM.DD，并且标记数据来源”；\n"
                    f"3.业务与行业竞争；\n"
                    f"4.最新利好利空；\n"
                    f"5.大行评级：检索最近30天的投行/券商评级，最多列2家，按日期新到旧，格式为“日期 机构 评级/动作 目标价(币种)”；"
                    f"无近期报告时列最近可查日期，无法核实则写“评级/目标价未核实”。单家评级不得表述为市场共识；"
                    f"共识需单独标明并注明统计日期；\n"
                    f"6.指数成分：仅列出所属主流指数名称(若无则填“无”)。\n"
                    f"格式：数字用阿拉伯，日期统一用YYYY.MM.DD，价格留2位小数并注明币种，比例用%。"
                )

            # 使用线程锁安全地写入初始化状态
            with cache_lock:
                AI_TASK_CACHE[task_key] = {
                    "status": "loading",
                    "result": None,
                    "prompt_summary": summarize_prompt(prompt),
                }

            def async_openai_worker(sym, nm, key, request_prompt, include_stock_header):
                load_dotenv()
                try:
                    # 设定 20 秒超时
                    http_client = httpx.Client(timeout=120)
                    client = OpenAI(
                        api_key=os.getenv("API_KEY"),
                        # base_url="https://ws-uaeaan6mql1ieioa.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
                        base_url="https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1",
                        http_client=http_client,
                    )
                    response = client.responses.create(
                        model="qwen3.7-max",
                        # model="qwen3.7-plus",
                        input=request_prompt,
                        tools=[{"type": "web_search"}, {"type": "web_extractor"}],
                        max_output_tokens=300,
                        extra_body={"enable_thinking": True},
                    )
                    ai_result = response.output_text.strip()
                except httpx.TimeoutException:
                    ai_result = "web search timed out; please try again later."
                except Exception as e:
                    ai_result = f"AI analysis call exception：{str(e)}"
                finally:
                    if "http_client" in locals():
                        http_client.close()

                # 计算完毕，使用线程锁安全地更新结果
                response_text = (
                    f"Symbol: {sym} Name: {nm.strip('88+')} : {ai_result}"
                    if include_stock_header
                    else ai_result
                )
                with cache_lock:
                    AI_TASK_CACHE[key] = {
                        "status": "success",
                        "result": (
                            f"{response_text}\n\n"
                            f"Submitted Prompt (summary):\n{summarize_prompt(request_prompt)}"
                        ),
                        "prompt_summary": summarize_prompt(request_prompt),
                    }

            # 异步启动
            thread = threading.Thread(
                target=async_openai_worker,
                args=(symbol, name, task_key, prompt, not is_manual_request),
            )
            thread.daemon = True
            thread.start()

            message = "Performing analysis, please wait..."
            return message, None, True, 0, False, message

        @callback(
            Output("ai_summary_box", "value", allow_duplicate=True),
            Output("ai_summary_loading_trigger", "children", allow_duplicate=True),
            Output("ai_is_loading", "data", allow_duplicate=True),
            Output("ai_polling_timer", "disabled", allow_duplicate=True),
            Output("ai_summary_done", "data", allow_duplicate=True),
            Output("ai_summary_generated_value", "data", allow_duplicate=True),
            Input("ai_polling_timer", "n_intervals"),
            State("store_selected_cell_info", "data"),
            prevent_initial_call=True,
        )
        def poll_ai_status(n_intervals, cell_info):
            if not cell_info or not ctx.triggered_id:
                return no_update, no_update, no_update, no_update, no_update, no_update

            task_key = f"{cell_info.get('symbol', '')}"

            with cache_lock:
                task_data = AI_TASK_CACHE.get(task_key)

            if not task_data or task_data.get("status") == "loading":
                if n_intervals > 120:  # 超时控制
                    timeout_text = (
                        "⚠️ Analysis timed out; please check and try again.\n\n"
                        f"Submitted Prompt (summary):\n"
                        f"{(task_data or {}).get('prompt_summary', '')}"
                    )
                    return (
                        timeout_text,
                        None,
                        False,
                        True,
                        False,
                        timeout_text,
                    )

                return no_update, no_update, no_update, no_update, no_update, no_update

            if task_data.get("status") == "success":
                final_text = task_data.get("result", "No valid content obtained")

                with cache_lock:
                    AI_TASK_CACHE.pop(task_key, None)

                return final_text, None, False, True, True, final_text

            return no_update, no_update, no_update, no_update, no_update, no_update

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
