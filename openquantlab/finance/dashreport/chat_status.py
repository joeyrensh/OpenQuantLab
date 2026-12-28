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
from finance.utility.strategy_query import PERCENT_RATIO_FIELDS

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

# Tool-call summaries are rendered from the model's REAL arguments -- no friendly-name
# table (nothing hidden, minimal hardcoding). The only lookup is the comparison-operator
# symbols, which are language-neutral; percent/ratio fields reuse PERCENT_RATIO_FIELDS so
# a threshold prints the way the model wrote it (e.g. "MAX DD≤-8%").
_OPERATORS = {
    "eq": "=", "ne": "≠", "gt": ">", "gte": "≥", "lt": "<", "lte": "≤",
    "contains": "~", "not_contains": "!~", "in": "∈",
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


def _fmt_value(field, value):
    """Render one argument value faithfully but compactly."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, dict):
        if "amount" in value:  # RatioValue: {amount, unit}
            amount, unit = value.get("amount"), value.get("unit")
            return f"{amount:g}%" if unit == "percent" else f"{amount:g}"
        if "field" in value and "step" in value:  # ResultReference to an earlier row value
            return f"@{value['field']}"
        return "{…}"
    if isinstance(value, (int, float)) and field in PERCENT_RATIO_FIELDS:
        return f"{value * 100:g}%"
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        shown = "|".join(str(x) for x in items[:3])
        return shown + (f"|+{len(items) - 3}" if len(items) > 3 else "")
    text = str(value)
    return text if len(text) <= 40 else text[:37] + "…"


def _render_query(query):
    """Flatten a QueryPipeline dict into a concise, truthful step list."""
    steps = query.get("steps") or []
    view = query.get("view")
    bits = []
    for step in steps:
        op = step.get("op")
        if op == "table":
            table = step.get("table")
            scope = step.get("view") or view
            bits.append(f"{scope}/{table}" if scope else table)
        elif op == "filter":
            field = step.get("field", "")
            symbol = _OPERATORS.get(step.get("operator"), step.get("operator", "?"))
            bits.append(f"{field}{symbol}{_fmt_value(field, step.get('value'))}")
        elif op == "recent_trade_days":
            bits.append(f"{step.get('field')}~{step.get('days')}d")
        elif op == "date_month":
            year, month = step.get("year"), step.get("month")
            stamp = f"{year}-" if year else ""
            bits.append(f"{step.get('field')}={stamp}{month:02d}" if isinstance(month, int)
                        else f"{step.get('field')}=month{month}")
        elif op == "sort":
            bits.append(f"sort {step.get('field')}:{step.get('direction')}")
        elif op == "top":
            bits.append(f"top {step.get('n')}")
        elif op == "count":
            bits.append("count")
        elif op == "group_count":
            bits.append(f"group {step.get('field')}")
        elif op == "industry_members":
            industry = step.get("industry")
            industry = industry.get("field") if isinstance(industry, dict) else industry
            bits.append(f"industry:{industry}")
    return ", ".join(bits)


def _summarize_call(call):
    """Render a single tool call as ``name(real args)`` from the model's own arguments."""
    name = getattr(call, "name", "") or ""
    args = getattr(call, "arguments", None) or {}
    bits = []
    query = args.get("query")
    if isinstance(query, dict):
        rendered = _render_query(query)
        if rendered:
            bits.append(rendered)
    for key, value in args.items():
        if key == "query" or value is None or value == "" or value is False:
            continue
        if key == "artifact_id" and isinstance(value, str):
            bits.append(f"refine#{value[:8]}")
            continue
        bits.append(f"{key}={_fmt_value(key, value)}")
    joined = ", ".join(bits)
    if len(joined) > 160:
        joined = joined[:157] + "…"
    return f"{name}({joined})" if joined else name


def describe_tools(tool_calls, lang=None):
    """Build the per-round tool summary line from the model's real tool-call arguments."""
    lang = resolve(lang)
    parts = [_summarize_call(call) for call in list(tool_calls)[:3]]
    joined = "、".join(parts) if lang == "zh" else ", ".join(parts)
    return stage("tools_line", lang, names=joined)


def frontend_payload():
    """JSON-serializable bundle injected into index.html for chat.js."""
    return {"lang": STATUS_LANGUAGE, "ui": _UI[STATUS_LANGUAGE]}
