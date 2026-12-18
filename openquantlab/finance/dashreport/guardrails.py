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
    ACCOUNT_WRITE, ADMIN_READ, ADMIN_WRITE, ANALYSIS, BACKTEST, ClarificationNeeded,
    SCHEDULE_JOBS, analysis_scope_summary, mentions, resolve_analysis_list, setting_changes,
)
from finance.utility.fileinfo import AmbiguousBacktestSymbol, CN_SYMBOL, FileInfo
from finance.utility.strategy_query import (
    ANALYSIS_SCOPE_PAGE_SIZE, StrategyQuery, analysis_scope_symbols, validate_analysis_scope_query,
)


def enforce_tool_access(actions, role, allowed, offered):
    if any(action.name in ADMIN_READ | ADMIN_WRITE and action.name not in allowed for action in actions):
        raise HTTPException(403, "Your role does not have access to this tool.")
    if any(action.name not in offered for action in actions):
        raise HTTPException(502, "The assistant selected a tool that MCP does not provide.")


def write_actions(actions, write_names):
    return [action for action in actions if action.name in write_names]


def confirmation_requires_single_action(actions):
    return len(actions) != 1


async def prepare_write_preview(call, action, arguments, role, owner, tracked_job, backtest_in_conversation, preview_cron, *, message, observed_lookup=None,
                  observed_instrument_ambiguous=False, observed_instruments=(), scope_result=None,
                  requested_list_count=None):
    if action in ACCOUNT_WRITE:
        return arguments, arguments

    if action == ANALYSIS:
        allowed = {"view", "kind", "symbol", "symbols", "prompt", "preset", "run_id", "local_query", "year_return"}
        arguments = {key: value for key, value in arguments.items() if value is not None}
        kind, view = arguments.get("kind"), arguments.get("view")
        term, prompt, preset = (arguments.get(key) for key in ("symbol", "prompt", "preset"))
        if set(arguments) - allowed or kind not in ("stock_analysis", "custom_query"):
            raise HTTPException(422, "Choose stock analysis or a custom query.")
        if view not in (None, "cn", "us", "cn_dynamic", "us_dynamic", "backtest"):
            raise HTTPException(422, "Choose a strategy view.")
        market = view.split("_", 1)[0] if view and view != "backtest" else None
        symbols = None
        if (terms := arguments.get("symbols")) is not None:
            if (kind != "custom_query" or view == "backtest" or term is not None
                    or scope_result is not None or "local_query" in arguments):
                raise HTTPException(422, "Use one explicit instrument list with Custom Query.")
            try:
                market, symbols = await asyncio.to_thread(resolve_analysis_list, terms, market)
            except ValueError as exc:
                raise ClarificationNeeded(str(exc)) from None
            if requested_list_count is not None and len(symbols) != requested_list_count:
                raise ClarificationNeeded("核验后的标的数量和引用的名单不一致，请确认完整名单。"
                                          if re.search(r"[\u3400-\u9fff]", message.text)
                                          else "The verified instrument count differs from the referenced list.")
            arguments["symbols"] = symbols
        if view == "backtest":
            run_id = arguments.get("run_id")
            if tracked_job(role, owner, run_id).kind != "backtest":
                raise HTTPException(422, "Choose a backtest from this session.")
            if term is not None:
                market = (await call("get_backtest", {"run_id": run_id})).get("market")
                if market not in {"cn", "us"}:
                    raise HTTPException(422, "Wait for the backtest to finish before analyzing its instruments.")
        elif arguments.get("run_id"):
            raise HTTPException(422, "Supply a run ID only for backtest analysis.")

        last = None if message.last_instrument_ambiguous else message.last_instrument
        if term == {"source": "last_backtest"}:
            chinese = bool(re.search(r"[\u3400-\u9fff]", message.text))

            def ask(zh, en):
                raise ClarificationNeeded(zh if chinese else en)

            run_id = message.last_backtest_id
            if not backtest_in_conversation(owner, run_id):
                ask("当前对话没有可引用的已完成回测。请指定公司名称或代码。",
                    "There is no completed backtest to reference in this conversation. Specify a company name or ticker.")
            result = await call("get_backtest", {"run_id": run_id})
            if result.get("status") != "done":
                ask("该回测尚无已完成的结果。请指定公司名称或代码。",
                    "That backtest has no completed result yet. Specify a company name or ticker.")
            result_market = result.get("market")
            symbols = list(dict.fromkeys(result.get("symbols") or []))
            if result_market not in {"cn", "us"} or not symbols:
                ask("这次回测没有可分析的标的。请指定公司名称或代码。",
                    "This backtest has no instrument to analyze. Specify a company name or ticker.")
            if market and market != result_market:
                ask("指定市场与回测标的的市场不同。请指定要分析的公司名称或代码。",
                    "The requested market differs from the backtest market. Specify a company name or ticker.")
            if len(symbols) != 1:
                choices = ", ".join(symbols)
                ask(f"这次回测包含多个标的（{choices}）。你要分析哪一只？",
                    f"This backtest contains several instruments ({choices}). Which should I analyze?")
            term, market = symbols[0], result_market
        elif term in ({"source": "last_lookup"}, {"source": "observed_lookup"}):
            ambiguous = message.last_instrument_ambiguous
            if term["source"] == "observed_lookup":
                last = observed_lookup
                ambiguous = observed_instrument_ambiguous
            if ambiguous:
                raise ClarificationNeeded("上一步有多个候选标的，请指定要分析的股票名称或代码。"
                                          if re.search(r"[\u3400-\u9fff]", message.text) else
                                          "The previous query has multiple candidates. Which company or ticker should I analyze?")
            if last is None:
                raise ClarificationNeeded("上一步没有查到唯一标的，请指定公司名称或代码。"
                                          if re.search(r"[\u3400-\u9fff]", message.text) else
                                          "The previous lookup has no unique match. Enter a company name or symbol.")
            if market and market != last.market:
                raise ClarificationNeeded("The previous instrument belongs to a different market. Specify a matching strategy view.")
            term, market = last.symbol, last.market
        elif isinstance(term, str):
            target = normalize("NFKC", term).strip()
            turns = (message.text, *message.history) if message.last_clarification else (message.text,)
            mentioned = any(mentions(turn, target, whole_symbol=True) for turn in turns)
            if not mentioned and CN_SYMBOL.fullmatch(target.upper()) and any(
                mentions(turn, target[-6:], whole_symbol=True) for turn in turns
            ):
                term, mentioned = target[-6:], True
            if not mentioned:
                resolved_from_last = False
                if last and not (market and market != last.market):
                    try:
                        _, previous_symbol = await asyncio.to_thread(
                            FileInfo.resolve_analysis_instrument, term, last.market,
                        )
                    except ValueError:
                        previous_symbol = None
                    if previous_symbol == last.symbol.upper():
                        term, market = previous_symbol, last.market
                        resolved_from_last = True
                if not resolved_from_last:
                    observed_matches = set()
                    candidate_markets = {
                        candidate_market for candidate_market, _ in observed_instruments
                        if not market or candidate_market == market
                    }
                    for candidate_market in candidate_markets:
                        candidate_symbols = {
                            candidate_symbol for observed_market, candidate_symbol in observed_instruments
                            if observed_market == candidate_market
                        }
                        if target.upper() in candidate_symbols:
                            observed_matches.add((candidate_market, target.upper()))
                            continue
                        try:
                            resolved_market, resolved_symbol = await asyncio.to_thread(
                                FileInfo.resolve_analysis_instrument, term, candidate_market,
                            )
                        except ValueError:
                            continue
                        if (resolved_market, resolved_symbol.upper()) in observed_instruments:
                            observed_matches.add((resolved_market, resolved_symbol.upper()))
                    if len(observed_matches) == 1:
                        market, term = next(iter(observed_matches))
                    else:
                        raise ClarificationNeeded(
                            "Specify one stock symbol or company name for this analysis."
                        )
        symbol = None
        if term is not None:
            try:
                market, symbol = await asyncio.to_thread(
                    FileInfo.resolve_analysis_instrument, term, market, allow_unlisted=view == "backtest",
                )
            except AmbiguousBacktestSymbol:
                raise
            except ValueError as exc:
                raise ClarificationNeeded(str(exc)) from None
            arguments["symbol"] = symbol
        if view is None:
            if not market:
                raise ClarificationNeeded("Specify the strategy page for this analysis.")
            view = arguments["view"] = market
        if kind == "stock_analysis" and arguments.get("year_return") is True and view != "backtest":
            kind, prompt = "custom_query", message.text
            arguments.update(kind=kind, prompt=prompt)
        if kind == "stock_analysis" and arguments.get("year_return") is False:
            arguments.pop("year_return")
        if kind == "stock_analysis" and not symbol:
            raise ClarificationNeeded("Enter a company name or symbol for stock analysis.")
        if kind == "stock_analysis" and (prompt or preset):
            raise HTTPException(422, "Choose Custom query to enter your own prompt.")
        if kind == "custom_query" and (
            bool(prompt) == bool(preset) or (prompt and (not isinstance(prompt, str) or len(prompt) > 8000))
        ):
            raise HTTPException(422, "Choose a preset or enter a custom question.")
        if preset:
            if not isinstance(preset, str):
                raise HTTPException(422, "Choose a valid analysis preset.")
            presets = (await call("list_analysis_presets"))["presets"]
            chosen = next((item for item in presets if item["value"] == preset), None)
            if not chosen:
                raise HTTPException(422, "That analysis preset is unavailable.")
            if chosen.get("requires_symbol", False) and not (symbol or (symbols and len(symbols) == 1)):
                raise ClarificationNeeded(
                    "这个分析预设需要一个标的。请输入股票名称或代码。"
                    if re.search(r"[\u3400-\u9fff]", message.text)
                    else "Enter a stock symbol for this analysis preset."
                )
        research = {}
        chinese = bool(re.search(r"[\u3400-\u9fff]", message.text))
        scope_query = scope_result.query if scope_result is not None else None
        query = None
        if scope_result is not None and (kind != "custom_query" or "local_query" in arguments
                                         or "year_return" in arguments):
            raise HTTPException(422, "Use only the observed holdings filter for this analysis.")
        if "local_query" in arguments or "year_return" in arguments:
            if (kind != "custom_query" or view == "backtest"
                    or (arguments.get("year_return") is True and not (symbol or symbols))):
                raise HTTPException(422, "Use a strategy Custom Query and choose a stock for a rolling-year return.")
            if "year_return" in arguments and type(arguments["year_return"]) is not bool:
                raise HTTPException(422, "Invalid rolling-year return option.")
            if "local_query" in arguments:
                try:
                    query = StrategyQuery.model_validate(arguments["local_query"])
                except ValidationError:
                    raise HTTPException(422, "Invalid local query for the AI summary.") from None
                if not arguments.get("year_return"):
                    with suppress(ValueError):
                        scope_query = validate_analysis_scope_query(query, view)
            research["year_return"] = arguments.get("year_return", False)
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
                symbols = analysis_scope_symbols(data)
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
            if symbol and symbols != [symbol]:
                raise ClarificationNeeded("所选分析需要单只股票，请将筛选范围缩小到该股票。" if chinese else
                                          "Select a filter that matches only the stock requested for this analysis.")
            arguments.update(local_query=scope_query.model_dump(mode="json"), scope_symbols=symbols)
            research.update(local_data_count=len(symbols), scope_summary=analysis_scope_summary(scope_query, data, chinese))
        elif query is not None:
            data = await call("query_strategy_data", {"query": query.model_dump(), "limit": 1})
            research["local_data_count"] = data["total"]
        data = {key: value for key, value in arguments.items() if key not in {"local_query", "year_return", "scope_symbols"}}
        return ({**data, **research, "preset": chosen["label"]} if preset else {**data, **research}), arguments
    if action == BACKTEST:
        allowed = {"market", "symbols", "trade_date", "parameter_overrides"}
        market, symbols = arguments.get("market"), arguments.get("symbols")
        if set(arguments) - allowed or market not in ("cn", "us") or not isinstance(symbols, list):
            raise HTTPException(422, "Specify a market and stock symbols for the backtest.")
        try:
            symbols = await asyncio.to_thread(FileInfo.resolve_backtest_symbols, market, symbols)
        except AmbiguousBacktestSymbol:
            raise
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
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
        resolved = {"market": market, "symbols": symbols, "trade_date": trade_date}
        overrides = arguments.get("parameter_overrides")
        if overrides is not None:
            if not isinstance(overrides, dict):
                raise HTTPException(422, "Invalid backtest overrides.")
            resolved["parameter_overrides"] = overrides
        return resolved, resolved

    if action == "run_cron_task":
        return await preview_cron(call, arguments)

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
    return {"changes": changes, "previous_schedules": previous_schedules}, {
        "patch": patch, "expected_revision": current["revision"],
    }

