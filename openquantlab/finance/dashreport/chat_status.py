"""Single source of truth for Strategy Assistant progress/status copy.

The mobile chat streams "progress chrome" (stage lines, per-tool status, the Activity
panel labels and the completion line). Historically these strings were hardcoded in
English inside ``gateway``/``planner`` plus a second set hardcoded in ``chat.js``, while
only the model reply followed the language of the user's question -- producing a jarring
mix of English labels and Chinese detail. This module centralises every one of those
strings so both runtimes render in one language chosen by configuration:

``features.mobile_chat.status_language`` in ``llm_config.yaml`` selects ``en`` (default)
or ``zh``. This affects only the status chrome; the assistant's actual answer still
follows the conversation, which is the caller's responsibility.
"""

from finance.utility.app_config import get_feature_str

# Resolved once at import, matching how the other ``get_feature_int`` limits in the
# gateway are read. A change to the yaml takes effect on a Dash restart.
STATUS_LANGUAGE = get_feature_str(
    "mobile_chat", "status_language", "en", allowed=("en", "zh")
)

_LANGS = ("en", "zh")

# Backend stage lines and the per-round tool summary line (emitted by gateway/planner).
_STAGE = {
    "en": {
        "connecting": "Connecting to data service…",
        "planning_first": "Thinking it through…",
        "planning_next": "Checking results · step {n}…",
        "finalize": "Summarizing results…",
        "tools_line": "Calling tools: {names}.",
    },
    "zh": {
        "connecting": "正在连接数据服务…",
        "planning_first": "正在理清思路…",
        "planning_next": "正在核对结果 · 第 {n} 步…",
        "finalize": "正在整理结论…",
        "tools_line": "本轮调用：{names}。",
    },
}

# Short, human-friendly verb for each MCP tool. The actual call arguments are ALWAYS
# appended in parentheses by describe_tools, so no detail (params, symbols, dates…) is
# ever dropped -- only the wrapper text is localized by status_language. Unmapped tools
# fall back to the raw tool name (still with its arguments shown).
_TOOL = {
    "en": {
        "query_table": "Reading table data",
        "get_holdings": "Loading holdings",
        "get_chart": "Preparing chart",
        "get_performance": "Computing performance",
        "search_instruments": "Searching instruments",
        "get_stock_price": "Fetching quotes",
        "submit_backtest": "Running backtest",
        "run_strategy_backtest": "Running backtest",
        "get_scheduled_strategy_status": "Checking scheduled run",
        "get_cron_logs": "Reading scheduled logs",
        "list_cron_tasks": "Listing scheduled tasks",
        "run_cron_task": "Triggering scheduled task",
    },
    "zh": {
        "query_table": "读取表格数据",
        "get_holdings": "读取持仓",
        "get_chart": "准备图表",
        "get_performance": "计算绩效",
        "search_instruments": "检索标的",
        "get_stock_price": "获取报价",
        "submit_backtest": "运行回测",
        "run_strategy_backtest": "运行回测",
        "get_scheduled_strategy_status": "查看定时任务",
        "get_cron_logs": "查看定时日志",
        "list_cron_tasks": "列出定时任务",
        "run_cron_task": "触发定时任务",
    },
}


# Frontend UI labels injected into the page and consumed by chat.js.
_UI = {
    "en": {
        "activity": "Activity",
        "working": "Working…",
        "round_summary": "Round {n} · Planning summary",
        "waiting_full_plan": "Waiting for the full plan",
        "waiting_suffix": " · Waiting…",
        "waiting_output": "Waiting for script output…",
        "connecting_task": "Connecting…",
        "task_progress": "Task progress",
        "live_execution_log": "Live execution log",
        "tool_start": "Calling MCP · {label}",
        "tool_done": "MCP completed · {label}",
        "tool_fail": "MCP failed · {label}",
        "query_complete": "Query complete.",
        "activity_done": "Done.",
        "connected": "Connected to task.",
        "following_log": "Following scheduled execution log.",
        "waiting_answer": "Waiting for your answer.",
        "waiting_review": "Waiting for parameter review.",
        "waiting_confirm": "Waiting for your confirmation.",
        "select_instrument": "Select an instrument to continue.",
        "review_params": "Review task parameters.",
        "ready_review": "Ready for review.",
        "enter_account": "Enter account details.",
        "response": "Response",
        "response_complete": "Response complete.",
        "no_results": "No results to display.",
        "request_closed": "Request closed. No action submitted.",
        "request_ended": "Request ended before completion.",
    },
    "zh": {
        "activity": "执行过程",
        "working": "处理中…",
        "round_summary": "第 {n} 轮 · 规划摘要",
        "waiting_full_plan": "等待完整规划",
        "waiting_suffix": " · 等待中…",
        "waiting_output": "正在等待脚本输出…",
        "connecting_task": "正在连接…",
        "task_progress": "任务进度",
        "live_execution_log": "实时执行日志",
        "tool_start": "调用 MCP · {label}",
        "tool_done": "MCP 完成 · {label}",
        "tool_fail": "MCP 失败 · {label}",
        "query_complete": "查询完成。",
        "activity_done": "已完成。",
        "connected": "已接入任务。",
        "following_log": "正在跟踪定时执行日志。",
        "waiting_answer": "等待你的回答。",
        "waiting_review": "等待参数核对。",
        "waiting_confirm": "等待你的确认。",
        "select_instrument": "请选择标的后继续。",
        "review_params": "请核对任务参数。",
        "ready_review": "待确认。",
        "enter_account": "请输入账户信息。",
        "response": "回复",
        "response_complete": "回复完成。",
        "no_results": "没有可展示的结果。",
        "request_closed": "请求已结束，未提交任何操作。",
        "request_ended": "请求在完成前结束。",
    },
}


def resolve(lang=None):
    return lang if lang in _LANGS else STATUS_LANGUAGE


def stage(key, lang=None, **fmt):
    """Localized backend stage/summary line for ``key``."""
    return _STAGE[resolve(lang)][key].format(**fmt)


def tool_label(name, lang=None):
    """Short friendly verb for a tool, falling back to the raw tool name."""
    return _TOOL[resolve(lang)].get(name, name)


def _format_arguments(arguments):
    """Render call arguments as ``k=v`` pairs without dropping detail.

    Scalars are shown in full (long strings clipped); sequences render as ``[a, b, c, +3]``
    so a symbol batch stays legible. Nested mappings are skipped to avoid dumping blobs.
    """
    parts = []
    for key, value in (arguments or {}).items():
        if value is None or value == "" or value is False:
            continue
        if isinstance(value, bool):
            parts.append(f"{key}={value}")
        elif isinstance(value, (int, float, str)):
            text = str(value)
            if len(text) > 40:
                text = text[:37] + "…"
            parts.append(f"{key}={text}")
        elif isinstance(value, (list, tuple, set)):
            items = list(value)
            shown = ", ".join(str(x) for x in items[:3])
            more = f", +{len(items) - 3}" if len(items) > 3 else ""
            parts.append(f"{key}=[{shown}{more}]")
    return ", ".join(parts)


def describe_tools(tool_calls, lang=None):
    """Build the per-round tool summary line, keeping every call's arguments visible."""
    lang = resolve(lang)
    parts = []
    for call in list(tool_calls)[:3]:
        name = getattr(call, "name", "") or ""
        args = getattr(call, "arguments", None) or {}
        label = tool_label(name, lang)
        details = _format_arguments(args)
        parts.append(f"{label} ({details})" if details else label)
    joined = "、".join(parts) if lang == "zh" else ", ".join(parts)
    return stage("tools_line", lang, names=joined)


def frontend_payload():
    """JSON-serializable bundle injected into index.html for chat.js."""
    return {"lang": STATUS_LANGUAGE, "ui": _UI[STATUS_LANGUAGE]}
