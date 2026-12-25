"""Deterministic access, write-preview, and confirmation-card guardrails."""

import asyncio
from contextlib import suppress
from datetime import date
import re
from unicodedata import normalize

from fastapi import HTTPException
from pydantic import ValidationError

from finance.dashreport.pages.cron_manager import CronManager
from finance.dashreport.planner import (
    ACCOUNT_WRITE, ADMIN_READ, ADMIN_WRITE, ANALYSIS, ANALYSIS_TOOLS, BACKTEST,
    ClarificationNeeded, SCHEDULE_JOBS, SESSION_READ, analysis_scope_summary,
    query_field_catalog, resolve_analysis_list, setting_changes, validate_context_list_query,
)
from finance.utility.fileinfo import AmbiguousBacktestSymbol, FileInfo
from finance.utility.toolkit import ToolKit
from finance.utility.strategy_query import (
    ANALYSIS_SCOPE_PAGE_SIZE, StrategyQuery, analysis_scope_symbols, validate_analysis_scope_query,
    validate_query_fields,
)


def enforce_tool_access(tool_calls, role, allowed, offered):
    available = offered | SESSION_READ
    for call in tool_calls:
        if call.name in ADMIN_READ | ADMIN_WRITE and call.name not in allowed:
            raise HTTPException(403, "Your role does not have access to this tool.")
        if call.name not in available:
            raise ClarificationNeeded(f"Unknown or unavailable tool: {call.name}")


def write_actions(actions, write_names):
    return [action for action in actions if action.name in write_names]


def confirmation_requires_single_action(actions):
    return len(actions) != 1


def resolve_conversation_artifact(conversation, artifact_id: str, *, chinese: bool):
    """Look up a saved conversation artifact by exact ID or 1-based listed group number."""
    ref = str(artifact_id).strip()
    if ref.isdigit():
        idx = int(ref)
        if 1 <= idx <= len(conversation.listed_group_ids):
            ref = conversation.listed_group_ids[idx - 1]
    artifact = conversation.artifact(ref)
    if artifact is None:
        limit = conversation.max_stock_lists
        raise ClarificationNeeded(
            f"这份股票列表引用（{artifact_id}）当前不可用。会话最多保存 {limit} 组列表，请重新查询或筛选后再试。"
            if chinese else
            f"Artifact {artifact_id!r} is unavailable (up to {limit} stock lists are retained). Query or filter the list again."
        )
    return artifact


def _normalize_preset_selector(raw_preset, presets):
    if raw_preset is None:
        return None
    text = normalize("NFKC", str(raw_preset)).strip()
    if text.isdigit():
        idx = int(text)
        if 1 <= idx <= len(presets):
            return presets[idx - 1]
    folded = text.casefold()
    for item in presets:
        if folded in {item["value"].casefold(), normalize("NFKC", item["label"]).casefold()}:
            return item
    return None


async def prepare_write_preview(
    call,
    action,
    arguments,
    role,
    owner,
    tracked_job,
    backtest_in_conversation,
    preview_cron,
    *,
    message,
    conversation=None,
):
    """Validate a write tool call and return (canonical_action, preview_card, mcp_arguments)."""
    chinese = bool(re.search(r"[\u3400-\u9fff]", message.text))
    arguments = {key: value for key, value in (arguments or {}).items() if value is not None}

    if action in ACCOUNT_WRITE:
        username = str(arguments.get("username") or "").strip()
        clean = {"username": username} if 1 <= len(username) <= 128 and username.isprintable() else {}
        return action, clean, clean

    if action == "update_cron_schedule":
        task = arguments.get("task")
        time_str = arguments.get("time")
        cron_str = arguments.get("cron")
        if not task:
            raise ClarificationNeeded("请指定要修改调度的任务名称。" if chinese else "Specify which scheduled task to update.")
        if bool(time_str) == bool(cron_str):
            raise ClarificationNeeded(
                "请提供每日执行时间（如 15:30）或完整的 5 段 cron 表达式（二选一）。"
                if chinese else "Supply either a 24-hour time (HH:MM) or a 5-field cron expression."
            )
        jobs = {job["name"]: job["schedule"] for job in (await call("list_cron_tasks"))["jobs"]}
        if task not in jobs:
            raise HTTPException(422, f"No active crontab entry was found for {task}.")
        if time_str:
            cleaned = normalize("NFKC", str(time_str)).strip().replace("：", ":").replace(".", ":")
            cleaned = ":".join(part.strip() for part in cleaned.split(":"))
            match = re.fullmatch(r"([01]?[0-9]|2[0-3]):([0-5][0-9])", cleaned)
            if not match:
                raise ClarificationNeeded("请提供有效的 24 小时时间（00:00–23:59）。" if chinese else "Enter a valid 24-hour time (00:00–23:59).")
            hour, minute = int(match.group(1)), int(match.group(2))
            cron_str = " ".join([str(minute), str(hour), *jobs[task].split()[2:]])
        schedule_key = next((key for key, name in SCHEDULE_JOBS.items() if name == task), f"{task}_cron")
        action = "update_settings"
        arguments = {"patch": {"schedule_settings": {schedule_key: cron_str}}}

    if action in ANALYSIS_TOOLS:
        scope_result = None
        industry_source = None
        artifact_id = arguments.pop("artifact_id", None)

        if action == "submit_stock_analysis":
            kind = "stock_analysis"
        else:
            kind = arguments.get("kind", "custom_query")

        view = arguments.get("view")
        term = arguments.get("symbol")
        terms = arguments.get("symbols")
        prompt = arguments.get("prompt")
        preset = arguments.get("preset")
        run_id = arguments.get("run_id")

        if artifact_id:
            if conversation is None:
                raise ClarificationNeeded("当前会话没有可用的已保存列表。" if chinese else "No saved artifacts are available in this session.")
            if term or terms or "local_query" in arguments:
                raise ClarificationNeeded(
                    "不能同时指定已保存列表（artifact_id）和其他标的筛选参数。"
                    if chinese else "Choose either artifact_id or explicit symbols/local_query, not both."
                )
            artifact = resolve_conversation_artifact(conversation, artifact_id, chinese=chinese)
            if artifact.kind == "query_result":
                scope_result = artifact.reference
                if view and view != scope_result.query.view:
                    raise ClarificationNeeded(
                        "所选策略页面与已保存筛选结果的页面不一致。"
                        if chinese else "The specified view conflicts with the saved query result's view."
                    )
                view = scope_result.query.view
            elif artifact.kind == "instrument_set":
                inst_set = artifact.reference
                if view and view.split("_", 1)[0] != inst_set.market:
                    raise ClarificationNeeded(
                        "所选策略页面与已保存股票列表的市场不一致。"
                        if chinese else "The specified view conflicts with the saved instrument list's market."
                    )
                view = view or inst_set.market
                terms = list(inst_set.symbols)
                industry_source = inst_set.industry_source
            elif artifact.kind == "backtest_run":
                bt_run = artifact.reference
                if len(bt_run.symbols) > 100:
                    raise ClarificationNeeded(
                        "该回测包含超过 100 个标的，请先缩小范围。"
                        if chinese else "This backtest has more than 100 instruments; narrow the list first."
                    )
                if view and view != "backtest" and view.split("_", 1)[0] != bt_run.market:
                    raise ClarificationNeeded(
                        "所选策略页面与回测标的的市场不一致。"
                        if chinese else "The specified view conflicts with the backtest run's market."
                    )
                view = view if view and view != "backtest" else bt_run.market
                terms = list(bt_run.symbols)

        if view not in (None, "cn", "us", "cn_dynamic", "us_dynamic", "backtest"):
            raise HTTPException(422, "Choose a valid strategy view.")
        market = view.split("_", 1)[0] if view and view != "backtest" else None

        symbols = None
        if terms is not None:
            if kind != "custom_query" or view == "backtest" or term is not None or scope_result is not None or "local_query" in arguments:
                raise HTTPException(422, "Use one explicit instrument list with Custom Query.")
            try:
                market, symbols = await asyncio.to_thread(resolve_analysis_list, terms, market)
            except ValueError as exc:
                raise ClarificationNeeded(str(exc)) from None

        if view == "backtest":
            if tracked_job(role, owner, run_id).kind != "backtest":
                raise HTTPException(422, "Choose a backtest from this session.")
            if term is not None:
                market = (await call("get_backtest", {"run_id": run_id})).get("market")
                if market not in {"cn", "us"}:
                    raise HTTPException(422, "Wait for the backtest to finish before analyzing its instruments.")
        elif run_id:
            raise HTTPException(422, "Supply a run ID only for backtest analysis.")

        symbol = None
        if term is not None:
            try:
                market, symbol = await asyncio.to_thread(
                    FileInfo.resolve_analysis_instrument, str(term), market, allow_unlisted=view == "backtest",
                )
            except AmbiguousBacktestSymbol:
                raise
            except ValueError as exc:
                raise ClarificationNeeded(str(exc)) from None

        if view is None:
            if not market:
                raise ClarificationNeeded(
                    "请指定要分析的市场或策略页面（A 股或美股）。" if chinese else "Specify the market or strategy page for this analysis."
                )
            view = market

        chosen = None
        if action == "submit_preset_analysis" or preset is not None:
            presets = (await call("list_analysis_presets"))["presets"]
            chosen = _normalize_preset_selector(preset, presets)
            if not chosen:
                raise ClarificationNeeded(
                    "请确认要执行的分析预设名称或编号。" if chinese else "Choose a valid analysis preset name or number."
                )
            preset = chosen["value"]
            prompt = None
            if chosen.get("requires_symbol", False) and not (symbol or (symbols and len(symbols) == 1)):
                raise ClarificationNeeded(
                    "这个分析预设需要指定单只股票。请输入股票名称或代码。"
                    if chinese else "Enter a single stock symbol for this analysis preset."
                )

        if kind == "stock_analysis" and not symbol:
            raise ClarificationNeeded("请输入要分析的股票名称或代码。" if chinese else "Enter a company name or symbol for stock analysis.")
        if kind == "custom_query" and (
            bool(prompt) == bool(preset) or (prompt and (not isinstance(prompt, str) or len(prompt) > 8000))
        ):
            raise HTTPException(422, "Choose a preset or enter a custom question.")

        mcp_args = {"view": view, "kind": kind}
        if symbol:
            mcp_args["symbol"] = symbol
        if symbols:
            mcp_args["symbols"] = symbols
        if prompt:
            mcp_args["prompt"] = prompt
        if preset:
            mcp_args["preset"] = preset
        if run_id:
            mcp_args["run_id"] = run_id

        research = {}
        scope_query = scope_result.query if scope_result is not None else None
        query = None
        year_return = bool(arguments.get("year_return", False))
        if "local_query" in arguments or year_return:
            if kind != "custom_query" or view == "backtest":
                raise HTTPException(422, "Use a strategy Custom Query and choose a stock for a rolling-year return.")
            if year_return and not (symbol or symbols):
                year_return = False
            if "local_query" in arguments:
                try:
                    raw_q = arguments["local_query"]
                    if isinstance(raw_q, dict) and not raw_q.get("view"):
                        raw_q = {**raw_q, "view": view}
                    query = StrategyQuery.model_validate(raw_q)
                    query = validate_query_fields(query, query_field_catalog(), require_ratio_units=True)
                except (ValidationError, ValueError) as exc:
                    raise ClarificationNeeded(str(exc)) from exc
                mcp_args["local_query"] = query.model_dump(mode="json")
                if not year_return:
                    with suppress(ValueError):
                        scope_query = validate_analysis_scope_query(query, view)
            if year_return:
                mcp_args["year_return"] = True
                research["year_return"] = True

        if symbols:
            research.update(symbol_count=len(symbols),
                            scope_summary="指定标的名单" if chinese else "Selected instruments")
        elif preset and scope_query is None:
            research["scope_summary"] = ("预设默认范围" if chinese else "Default preset scope")

        if scope_query is not None:
            data = await call("query_strategy_data", {
                "query": scope_query.model_dump(mode="json"), "limit": ANALYSIS_SCOPE_PAGE_SIZE,
            })
            if not data["total"]:
                raise ClarificationNeeded("没有持仓符合筛选条件，未生成分析确认卡。" if chinese else
                                          "No holdings match the filter. No analysis preview was prepared.")
            try:
                verified_symbols = analysis_scope_symbols(data)
            except ValueError as exc:
                raise ClarificationNeeded("无法确定完整的分析标的，请缩小持仓筛选范围。" if chinese else
                                          "Unable to verify all matching instruments. Narrow the holdings filter.") from exc
            if scope_result is not None:
                as_of = data.get("holdings_as_of") or data.get("as_of")
                current_sample = tuple(row["SYMBOL"] for row in data["rows"][:len(scope_result.sample_symbols)])
                if (as_of != scope_result.as_of or data["total"] != scope_result.total
                        or current_sample != scope_result.sample_symbols):
                    raise ClarificationNeeded("这组持仓筛选结果已更新。请重新查询后再分析。" if chinese else
                                              "The filtered holdings have changed. Query them again before analyzing.")
            if symbol and verified_symbols != [symbol]:
                raise ClarificationNeeded("所选分析需要单只股票，请将筛选范围缩小到该股票。" if chinese else
                                          "Select a filter that matches only the stock requested for this analysis.")
            mcp_args.update(local_query=scope_query.model_dump(mode="json"), scope_symbols=verified_symbols)
            research.update(
                local_data_count=len(verified_symbols),
                scope_summary=analysis_scope_summary(scope_query, data, chinese),
            )
        elif query is not None:
            data = await call("query_strategy_data", {"query": query.model_dump(mode="json"), "limit": 1})
            research["local_data_count"] = data["total"]

        if industry_source:
            research["industry_source"] = industry_source
        preview_data = {key: value for key, value in mcp_args.items() if key not in {"local_query", "year_return", "scope_symbols"}}
        card = {**preview_data, **research, **({"preset": chosen["label"]} if chosen else {})}
        return ANALYSIS, card, mcp_args

    if action == BACKTEST:
        artifact_id = arguments.pop("artifact_id", None)
        prefix_count = arguments.pop("prefix_count", None)
        market, symbols = arguments.get("market"), arguments.get("symbols")
        industry_source = None

        if artifact_id:
            if conversation is None:
                raise ClarificationNeeded("当前会话没有可用的已保存列表。" if chinese else "No saved artifacts are available in this session.")
            if symbols:
                raise ClarificationNeeded("不能同时指定列表（artifact_id）和单独的回测标的。" if chinese else "Choose either artifact_id or explicit symbols.")
            artifact = resolve_conversation_artifact(conversation, artifact_id, chinese=chinese)
            if artifact.kind == "query_result":
                chosen_result = artifact.reference
                result_market = chosen_result.query.view.split("_", 1)[0]
                if market and market != result_market:
                    raise ClarificationNeeded("所选市场与筛选列表的市场不一致。" if chinese else "The market differs from the saved query result.")
                market = result_market
                if prefix_count is None and chosen_result.total > ANALYSIS_SCOPE_PAGE_SIZE:
                    raise ClarificationNeeded("筛选列表超过单次回测 200 只上限，请先缩小筛选范围。" if chinese else "The filtered list exceeds the 200-instrument backtest limit.")
                limit = ANALYSIS_SCOPE_PAGE_SIZE if prefix_count is None else max(prefix_count, len(chosen_result.sample_symbols))
                expected_rows = min(chosen_result.total, limit)
                next_offset = limit if limit < chosen_result.total else None
                data = await call("query_strategy_data", {
                    "query": chosen_result.query.model_dump(mode="json"), "offset": 0, "limit": limit,
                })
                rows = data.get("rows") or []
                symbols = [row.get("SYMBOL") for row in rows]
                as_of = data.get("holdings_as_of") or data.get("as_of")
                if (
                    data.get("view") != chosen_result.query.view or data.get("offset") != 0
                    or data.get("next_offset") != next_offset or data.get("total") != chosen_result.total
                    or as_of != chosen_result.as_of or len(symbols) != expected_rows
                    or any(not isinstance(s, str) or not s.strip() for s in symbols)
                    or tuple(symbols[:len(chosen_result.sample_symbols)]) != chosen_result.sample_symbols
                ):
                    raise ClarificationNeeded("这组筛选结果已变化，请重新筛选后再回测。" if chinese else "The filtered result changed; re-run the filter before backtesting.")
            elif artifact.kind == "instrument_set":
                chosen_set = artifact.reference
                if market and market != chosen_set.market:
                    raise ClarificationNeeded("所选市场与已保存股票列表的市场不一致。" if chinese else "The market differs from the saved instrument list.")
                market = chosen_set.market
                symbols = list(chosen_set.symbols)
                industry_source = chosen_set.industry_source
            elif artifact.kind == "backtest_run":
                chosen_run = artifact.reference
                if market and market != chosen_run.market:
                    raise ClarificationNeeded("所选市场与历史回测的市场不一致。" if chinese else "The market differs from the saved backtest run.")
                market = chosen_run.market
                symbols = list(chosen_run.symbols)

        if prefix_count is not None:
            if not symbols:
                raise ClarificationNeeded("请指定要截取前几只的已保存股票列表。" if chinese else "Specify a saved stock list for prefix_count.")
            if len(symbols) < prefix_count:
                raise ClarificationNeeded(
                    f"所选名单只有 {len(symbols)} 只，少于要求的 {prefix_count} 只。"
                    if chinese else f"The saved list contains only {len(symbols)} instruments, fewer than {prefix_count}."
                )
            symbols = symbols[:prefix_count]

        if market not in ("cn", "us") or not isinstance(symbols, list) or not symbols:
            raise ClarificationNeeded(
                "请指定回测市场（A 股或美股）以及股票代码或名称。"
                if chinese else "Specify a market ('cn' or 'us') and stock symbols for the backtest."
            )
        try:
            symbols = await asyncio.to_thread(FileInfo.resolve_backtest_symbols, market, symbols)
        except AmbiguousBacktestSymbol:
            raise
        except ValueError as exc:
            raise ClarificationNeeded(str(exc)) from None
        trade_date = arguments.get("trade_date")
        if not trade_date:
            _, available_date = await asyncio.to_thread(FileInfo.latest_stock_snapshot, market)
            if available_date is None:
                raise HTTPException(422, f"No local price history is available for the {market.upper()} market.")
            trade_date = available_date.isoformat()
        try:
            trade_date = date.fromisoformat(trade_date).isoformat()
        except (TypeError, ValueError):
            raise HTTPException(422, "Use YYYY-MM-DD for the backtest date.") from None
        # Snap a weekend/holiday end date to the latest real trading session so the
        # confirmation card and the run agree on a date that actually has a bar.
        floored = ToolKit.floor_trade_date(market, date.fromisoformat(trade_date))
        if floored != date.fromisoformat(trade_date):
            trade_date = floored.isoformat()
        start_date = arguments.get("start_date")
        if start_date:
            try:
                start_date = date.fromisoformat(start_date).isoformat()
            except (TypeError, ValueError):
                raise HTTPException(422, "Use YYYY-MM-DD for the backtest start date.") from None
            if start_date > trade_date:
                raise HTTPException(422, "start_date must not be after the backtest end date.")
        resolved = {"market": market, "symbols": symbols, "trade_date": trade_date}
        if start_date:
            resolved["start_date"] = start_date
        overrides = arguments.get("parameter_overrides")
        if overrides is not None:
            if not isinstance(overrides, dict):
                raise HTTPException(422, "Invalid backtest overrides.")
            resolved["parameter_overrides"] = overrides
        preview_card = {**resolved, **({"industry_source": industry_source} if industry_source else {})}
        return BACKTEST, preview_card, resolved

    if action == "run_cron_task":
        card, raw = await preview_cron(call, arguments)
        return "run_cron_task", card, raw

    patch = arguments.get("patch")
    if set(arguments) != {"patch"} or not isinstance(patch, dict) or not patch:
        raise HTTPException(422, "Specify which setting to change.")
    current = await call("get_settings")
    if set(patch) - set(current["writable_sections"]):
        raise HTTPException(422, "This setting cannot be changed through MCP.")
    previous_schedules = {}
    schedule_patch = patch.get("schedule_settings", {})
    if "schedule_settings" in patch:
        if not isinstance(schedule_patch, dict) or not schedule_patch:
            raise HTTPException(422, "Specify a schedule to change.")
        try:
            schedule_patch = {key: CronManager.normalize_schedule(value) for key, value in schedule_patch.items()}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        patch = {**patch, "schedule_settings": schedule_patch}
    changes = list(setting_changes(current["parameters"], patch))
    if schedule_patch:
        jobs = {job["name"]: job["schedule"] for job in (await call("list_cron_tasks"))["jobs"]}
        for key, value in schedule_patch.items():
            name = SCHEDULE_JOBS.get(key, key.removesuffix("_cron"))
            if name not in jobs:
                raise HTTPException(422, f"No active crontab entry was found for {key}.")
            previous_schedules[name] = jobs[name]
            if jobs[name] != value:
                changes.append({"path": f"crontab · {name}", "old": jobs[name], "new": value})
    if not changes:
        raise HTTPException(422, "This setting already has the requested value.")
    return "update_settings", {"changes": changes, "previous_schedules": previous_schedules}, {
        "patch": patch, "expected_revision": current["revision"],
    }

