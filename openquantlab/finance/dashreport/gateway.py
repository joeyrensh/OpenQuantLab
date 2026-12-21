"""Same-origin mobile chat gateway for the existing Dash and MCP services."""

import asyncio
from collections import deque
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
from time import monotonic
from typing import Annotated, Literal
from unicodedata import normalize
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2
from fastapi import HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from openai import OpenAIError
from pydantic import ValidationError

from finance.dashreport.analysis_markdown import render_analysis_html
from finance.dashreport.chat_state import ChatState
from finance.dashreport.table_presentation import strategy_table_presentation
from finance.dashreport.chat_context import (
    Clarification, ConversationStore, InstrumentSet, market_answer,
)
from finance.mcp_service.scheduled_runs import ScheduledTask
from finance.utility.fileinfo import AmbiguousBacktestSymbol, FileInfo
from finance.utility.llm_client import LLMOutputLimitError, LLMResponseError, get_llm_settings
from finance.utility.strategy_query import InvalidDateFilter, InvalidRatioFilter, StrategyQuery
from finance.utility.task_stream import (
    ANALYSIS_PREVIEW_PREFIX, ANALYSIS_REASONING_PREFIX, CRON_LOG_PREFIX, SCHEDULED_LOG_STATE_PREFIX,
)
from finance.dashreport.planner import (
    ACCOUNT_CONFIRM_PATH, ACCOUNT_WRITE, ACTIVE, ADMIN_READ, ADMIN_WRITE, ANALYSIS, ASSETS, BACKTEST, AccountConfirmation,
    AnalysisClarification, AnalysisMarketNeeded, AnalysisPresetIntent, AnalysisPreviewRequest,
    BacktestIntent, BacktestPreviewRequest, CHAT_ASSETS, ChatMessage, ClarificationNeeded,
    Confirmation, ConversationId, CronPreviewRequest, INDUSTRY_DISPLAY_PAGE, INSTRUMENT_LIMIT,
    IndustryLookupIntent, IndustryMarketNeeded, InstrumentEvidence, InvalidPlan,
    InvalidPresetSelector, InvalidQueryPlan, JOB_ID, LOG, MATHJAX_ASSETS, MCPServiceError,
    Ambiguous, Conflict, Missing, ModelPlan, OBSERVATION_FIELDS, OUTPUT_CONTRACTS, PAGINATED_OUTPUTS, PREFIX,
    Pending, READ, SCHEDULED_LOG_WATCH, ScopeBindingNeeded, SessionIntent,
    StrategyResearchIntent, TablePageRequest, WRITE, agent_iteration_limit,
    complete_sentence, conversation_limit, industry_market, industry_read_summary,
    industry_scope_prompts, instrument_group_label, mentions, planner_observation,
    repair_query_field, resolve_plan, run_plan_round, session_idle_limit, setting_paths,
    stock_list_limit, validate_context_list_query, whole_page_requested, ValidationLoopExhausted, validation_error_signature,
)
from finance.dashreport.planner import _view_schedule_task
from finance.dashreport import guardrails


SCHEDULED_LOG_TERMINAL = {"complete", "unavailable"}


class ScheduledLogWatch:
    """Keep the original MCP watch alive while the browser is disconnected."""

    def __init__(self, watch, expire):
        self.events = deque()
        self.characters = 0
        self.cursor = 0
        self.changed = asyncio.Event()
        self.subscribers = 0
        self.expire = expire
        self.task = asyncio.create_task(watch(self.emit))
        self.expiry = asyncio.get_running_loop().call_later(3600, expire)

    async def emit(self, event, data):
        if event not in {"state", "cron_log", *SCHEDULED_LOG_TERMINAL}:
            return
        self.cursor += 1
        size = len(data.get("text", ""))
        self.events.append((self.cursor, event, data, size))
        self.characters += size
        while len(self.events) > 512 or self.characters > 512 * 1024:
            self.characters -= self.events.popleft()[3]
        self.changed.set()
        self.changed = asyncio.Event()

    async def replay(self, after, emit):
        self.expiry.cancel()
        self.subscribers += 1
        try:
            while True:
                changed = self.changed
                if after > self.cursor or (self.events and after < self.events[0][0] - 1):
                    await emit("unavailable", {"error": "The missing log range is no longer available."})
                    return
                for cursor, event, data, _ in tuple(self.events):
                    if cursor > after:
                        await emit(event, {**data, "cursor": cursor})
                        after = cursor
                        if event in SCHEDULED_LOG_TERMINAL:
                            return
                await changed.wait()
        finally:
            self.subscribers -= 1
            if not self.subscribers:
                self.expiry = asyncio.get_running_loop().call_later(3600, self.expire)


@asynccontextmanager
async def connect_mcp(role):
    name = "SUPERADMIN" if role == "admin" else "USER"
    directory = Path(os.environ.get("OPENQUANT_MOBILE_CHAT_TOKEN_DIR", "/etc/openquantlab-mcp"))
    default = directory / f"local-{name.lower()}.token"
    endpoint = os.environ.get("OPENQUANT_MOBILE_CHAT_MCP_URL", "http://127.0.0.1:8765/mcp")
    rejection = None
    try:
        token = await asyncio.to_thread(
            Path(os.environ.get(f"OPENQUANT_MOBILE_CHAT_{name}_TOKEN_FILE", default)).read_text,
            encoding="utf-8",
        )
        target = urlsplit(endpoint)
        if target.scheme != "http" or target.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("The mobile chat MCP endpoint must use private loopback HTTP.")
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {token.strip()}"},
            timeout=httpx2.Timeout(None, connect=5, write=10, pool=5),
            trust_env=False,
        ) as http_client:
            async with streamable_http_client(endpoint, http_client=http_client) as (incoming, outgoing):
                async with ClientSession(incoming, outgoing) as session:
                    async with asyncio.timeout(10):
                        await session.initialize()
                    try:
                        yield session
                    except Exception as exc:
                        # Keep application errors outside the MCP task group's ExceptionGroup.
                        rejection = exc
    except Exception as exc:
        raise MCPServiceError("Could not connect to MCP or complete the session.") from exc
    if rejection is not None:
        raise rejection


async def call_tool(session, name, arguments=None, *, emit=None, watch=False):
    event = {"name": name}
    if name == "get_chart" and arguments:
        event["chart"] = " ".join(str(arguments[key]) for key in ("symbol", "kind") if arguments.get(key))

    async def progress(current, total, message):
        if isinstance(message, str):
            if name == SCHEDULED_LOG_WATCH and message.startswith(SCHEDULED_LOG_STATE_PREFIX):
                await emit("state", json.loads(message.removeprefix(SCHEDULED_LOG_STATE_PREFIX)))
                return
            streams_log = name == SCHEDULED_LOG_WATCH or (
                name == "watch_job" and (arguments or {}).get("stream_cron_log")
            )
            if streams_log and message.startswith(CRON_LOG_PREFIX):
                await emit("cron_log", json.loads(message.removeprefix(CRON_LOG_PREFIX)))
                return
        if name == "watch_job" and (arguments or {}).get("stream_analysis") and isinstance(message, str):
            if message.startswith(ANALYSIS_PREVIEW_PREFIX):
                await emit("analysis_preview", {"text": message.removeprefix(ANALYSIS_PREVIEW_PREFIX)})
                return
            if message.startswith(ANALYSIS_REASONING_PREFIX):
                await emit("analysis_reasoning", json.loads(message.removeprefix(ANALYSIS_REASONING_PREFIX)))
                return
        await emit("tool", {
            **event, "phase": "progress", "current": current,
            "total": total, "message": message,
        })

    if emit:
        await emit("tool", {**event, "phase": "start"})
    try:
        read_timeout = None if name == SCHEDULED_LOG_WATCH else (3600 if watch else 100)
        try:
            result = await session.call_tool(
                name, arguments or {}, read_timeout_seconds=read_timeout,
                progress_callback=progress if emit else None,
            )
        except Exception as exc:
            raise MCPServiceError(f"MCP tool call failed for {name}.") from exc
        if result.is_error or not isinstance(result.structured_content, dict):
            message = next((item.text for item in result.content if item.type == "text"), "")
            raise HTTPException(422, message[:350] or "The MCP tool could not complete this request.")
        if contract := OUTPUT_CONTRACTS.get(name):
            try:
                contract.model_validate(result.structured_content)
            except ValidationError:
                LOG.warning("MCP tool returned an invalid result for %s", name)
                raise HTTPException(502, "MCP returned an invalid query response.") from None
    except Exception:
        if emit:
            await emit("tool", {**event, "phase": "failed"})
        raise
    if emit:
        await emit("tool", {**event, "phase": "done"})
    return result.structured_content


def stream_events(produce, terminal, session_claims):
    async def stream():
        queue = asyncio.Queue(maxsize=32)

        async def emit(event, data):
            await queue.put((event, data))

        worker = asyncio.create_task(produce(emit))
        try:
            while True:
                try:
                    event, data = await asyncio.wait_for(queue.get(), 15)
                except TimeoutError:
                    event = None
                if not await asyncio.to_thread(session_claims):
                    break
                if event is None:
                    yield ": keepalive\n\n"
                    continue
                yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                if event in terminal:
                    break
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-store, no-transform",
        "X-Accel-Buffering": "no",
    })


def conversation_owner(login_owner, conversation_id):
    if conversation_id is None:
        return login_owner
    return sha256(f"{login_owner}\0{conversation_id}".encode()).hexdigest()


def register_mobile_chat(server, session_claims):
    # Each conversation owns its previews and recoverable submissions.
    pending: dict[str, Pending] = {}
    scheduled_logs = {}
    state = ChatState()
    planner_slots = asyncio.Semaphore(2)
    conversations = ConversationStore(state)

    def require_https(request):
        if request.url.scheme == "https":
            return
        loopback = {"127.0.0.1", "::1", "localhost"}
        if request.url.hostname not in loopback or request.client is None or request.client.host not in loopback:
            raise HTTPException(403, "Open the Strategy Assistant over HTTPS.")

    def authorize(request, *, post=False, conversation_id=None):
        require_https(request)
        claims = session_claims()
        role, session = claims.get("role"), claims.get("sid")
        if not session or role not in {"user", "admin"}:
            raise HTTPException(401, "Sign in to continue.")
        if post:
            origin = urlsplit(request.headers.get("origin", ""))
            if origin.scheme != request.url.scheme or origin.netloc != request.headers.get("host"):
                raise HTTPException(403, "Invalid request origin.")
        owner = sha256(f"{claims.get('user_id', '')}\0{session}".encode()).hexdigest()
        return role, conversation_owner(owner, conversation_id)

    def tracked_job(role, owner, job_id):
        job = state.job(owner, job_id) if isinstance(job_id, str) and JOB_ID.fullmatch(job_id) else None
        if not job:
            raise HTTPException(404, "This task was not found in the current session.")
        if job.kind != "backtest" and role != "admin":
            raise HTTPException(403, "Only super admins can view this task.")
        return job

    def backtest_in_conversation(owner, run_id):
        job = state.job(owner, run_id) if run_id else None
        return bool(job and job.kind == "backtest")

    def owned_job(request, job_id, conversation_id):
        role, owner = authorize(request, conversation_id=conversation_id)
        return role, tracked_job(role, owner, job_id)

    async def preview_cron(call, arguments, *, reviewed=False):
        name = arguments.get("name")
        args = arguments.get("args")
        if args is None:
            args = {}
        if set(arguments) - {"name", "args"} or not isinstance(name, str) or not isinstance(args, dict):
            raise HTTPException(422, "Choose a scheduled task and supply its parameters.")
        tasks = await call("list_cron_tasks")
        task = next((job for job in tasks["jobs"] if job["name"] == name), None)
        if task is None:
            raise HTTPException(422, "This task has no active crontab entry.")
        if set(args) - set(task["allowed_args"]):
            raise HTTPException(422, "Use the parameters listed for this scheduled task.")
        raw = {"name": name, "args": args}
        data = await call("run_cron_task", {**raw, "dry_run": True})
        return {
            "task": data["task"],
            "args": data["args"],
            "fields": task.get("argument_fields", []),
            "defaults": task["defaults"],
            "schedule": task["schedule"],
            "needs_review": not (reviewed or args),
        }, raw

    async def preview(call, action, arguments, role, owner, *, message, observed_lookup=None,
                      observed_instrument_ambiguous=False, observed_instruments=(), scope_result=None,
                      requested_list_count=None):
        return await guardrails.prepare_write_preview(
            call, action, arguments, role, owner, tracked_job, backtest_in_conversation,
            preview_cron, message=message, observed_lookup=observed_lookup,
            observed_instrument_ambiguous=observed_instrument_ambiguous,
            observed_instruments=observed_instruments, scope_result=scope_result,
            requested_list_count=requested_list_count,
        )

    @server.get(PREFIX)
    async def page(request: Request):
        require_https(request)
        document = (ASSETS / "index.html").read_text(encoding="utf-8")
        for filename, asset in CHAT_ASSETS.items():
            url = f"{PREFIX}/static/{filename}"
            version = sha256(asset.read_bytes()).hexdigest()[:16]
            document = document.replace(f'"{url}"', f'"{url}?v={version}"')
        return HTMLResponse(document, headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                f"default-src 'self'; script-src 'self' {MATHJAX_ASSETS}; "
                f"style-src 'self' 'unsafe-inline'; font-src 'self' {MATHJAX_ASSETS}; "
                "img-src 'self' data:; "
                "frame-src 'self' https: http://127.0.0.1:*; frame-ancestors 'none'"
            ),
        })

    @server.get(PREFIX + "/static/{filename}")
    async def assets(request: Request, filename: str):
        require_https(request)
        if filename not in CHAT_ASSETS:
            raise HTTPException(404)
        return FileResponse(CHAT_ASSETS[filename], headers={"Cache-Control": "no-cache"})

    @server.get(PREFIX + "/session")
    async def whoami(request: Request):
        role, owner = authorize(request)
        return JSONResponse({
            "role": role, "identity": owner, "table_presentation": strategy_table_presentation(),
        }, headers={"Cache-Control": "no-store"})

    def pending_for(owner):
        item = pending.get(owner)
        return item if item and item.expires > monotonic() else None

    @server.get(PREFIX + "/conversation")
    async def restore_conversation(request: Request, conversation_id: ConversationId):
        role, owner = authorize(request, conversation_id=conversation_id)
        item = pending_for(owner)
        preview = {"confirmation": item.confirmation()} if item and (
            role == "admin" or item.name not in ADMIN_WRITE
        ) else {}
        return JSONResponse(preview, headers={"Cache-Control": "no-store"})

    async def session_status(role, owner):
        item = pending_for(owner)
        restored = await recover_jobs(role, owner)
        current = [{"id": job["job_id"], "kind": job["kind"], "status": job["status"]}
                   for job in restored["jobs"]]
        return {"results": [{"tool": "session_status", "data": {
            "pending": item.name if item else None, "jobs": current,
        }}]}

    @server.post(PREFIX + "/table-page")
    async def table_page(request: Request, page: TablePageRequest):
        role, _ = authorize(request, post=True)
        arguments = page.model_dump(exclude={"tool"})
        try:
            async with connect_mcp(role) as session:
                return await call_tool(session, page.tool, arguments)
        except HTTPException:
            raise
        except Exception as exc:
            LOG.warning("Mobile chat table page failed: %s", type(exc).__name__)
            raise HTTPException(502, "Could not load this page. Try again.") from None

    @server.post(PREFIX + "/messages")
    async def messages(request: Request, message: ChatMessage):
        role, owner = authorize(request, post=True,
                                conversation_id=message.conversation_id if message.tab_scoped else None)
        if not message.text.strip():
            raise HTTPException(422, "Enter a message.")
        if "text/event-stream" not in request.headers.get("accept", ""):
            try:
                return await execute_message(role, owner, message)
            finally:
                conversations.flush_current()

        async def produce(emit):
            try:
                response = await execute_message(role, owner, message, emit)
            except HTTPException as exc:
                await emit("error", {"detail": exc.detail, "status": exc.status_code})
            else:
                await emit("result", response)
            finally:
                conversations.flush_current()

        return stream_events(produce, {"result", "error"}, session_claims)

    async def execute_message(role, owner, message, emit=None):
        allowed = READ | {BACKTEST} | (ADMIN_WRITE | ADMIN_READ if role == "admin" else set())
        try:
            text = message.text.strip().strip("。！!?？")
            chinese = bool(re.search(r"[㐀-鿿]", text))
            llm_settings = await asyncio.to_thread(get_llm_settings, "mobile_chat")
            try:
                iterations = agent_iteration_limit(llm_settings)
            except ValueError as exc:
                LOG.error("%s", exc)
                raise HTTPException(503, "The Strategy Assistant planning limit is misconfigured.") from None
            try:
                max_stock_lists = stock_list_limit(llm_settings)
            except ValueError as exc:
                LOG.error("%s", exc)
                raise HTTPException(503, "The Strategy Assistant stock list cache limit is misconfigured.") from None
            try:
                session_idle_seconds = session_idle_limit(llm_settings)
                max_conversations = conversation_limit(llm_settings)
            except ValueError as exc:
                LOG.error("%s", exc)
                raise HTTPException(503, "The Strategy Assistant conversation retention settings are misconfigured.") from None
            if emit:
                await emit("stage", {"message": "Connecting to MCP…"})
            async with connect_mcp(role) as session:
                shared_reads = {}

                async def call(name, arguments=None):
                    shared_read = name in {"list_views", "list_cron_tasks", "list_analysis_presets"} and not arguments
                    active_settings = name == "get_settings" and (not arguments or arguments == {"source": "active"})
                    if not (shared_read or active_settings or name in PAGINATED_OUTPUTS):
                        return await call_tool(session, name, arguments, emit=emit)
                    key = (name, json.dumps(arguments, sort_keys=True) if name in PAGINATED_OUTPUTS else None)
                    if key not in shared_reads:
                        shared_reads[key] = await call_tool(session, name, arguments, emit=emit)
                    return shared_reads[key]

                try:
                    listed = await session.list_tools()
                except Exception as exc:
                    raise MCPServiceError("Could not list MCP tools.") from exc
                tools = [
                    {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
                    for tool in listed.tools if tool.name in allowed
                ]
                offered = {tool["name"] for tool in tools}
                catalog = await call("list_views") if "list_views" in offered else None
                analysis_presets = []
                if "list_analysis_presets" in offered:
                    analysis_presets = [
                        {"value": item["value"], "label": item["label"], "requires_symbol": item.get("requires_symbol", False)}
                        for item in (await call("list_analysis_presets"))["presets"]
                    ]
                paths = []
                schedules = {}
                if "update_settings" in offered:
                    dash_settings = await call("get_settings")
                    paths = setting_paths(
                        dash_settings["parameters"],
                        [section for section in dash_settings["writable_sections"] if section != "schedule_settings"],
                    )
                    schedules = dash_settings["parameters"].get("schedule_settings", {})
                recent = [
                    {"kind": job.kind, "id": job.id}
                    for job in state.jobs(owner, allow_admin=role == "admin")
                ]
                history = [item[:1500] for item in message.history]
                conversation = conversations.get(
                    owner, message.conversation_id, max_stock_lists=max_stock_lists,
                    session_idle_seconds=session_idle_seconds, max_conversations=max_conversations,
                )
                pending_clarification = conversation.clarification
                instrument_evidence = InstrumentEvidence()
                industry_groups = []

                def industry_source_unavailable(actions):
                    online = any(action.arguments.get("source") == "online" for action in actions)
                    if online:
                        return ("在线来源暂时无法核验成分股。要稍后重试，还是改用本地行业分类？" if chinese else
                                "The online source could not verify the constituents. Try again later or use the local industry catalog?")
                    return ("本地行业数据暂时无法读取。请确认市场和行业名称后重试。" if chinese else
                            "The local industry data is unavailable. Check the market and industry name and try again.")

                async def execute_reads(actions, evidence):
                    outputs = []
                    watches = []
                    scheduled_watches = []
                    streamed_charts = False
                    for action in actions:
                        arguments = action.arguments.copy()
                        if action.name == SCHEDULED_LOG_WATCH:
                            if arguments not in scheduled_watches:
                                scheduled_watches.append(arguments)
                            continue
                        if action.name in {"get_backtest", "watch_backtest", "get_job", "watch_job"}:
                            backtest = action.name in {"get_backtest", "watch_backtest"}
                            job_id = arguments.get("run_id" if backtest else "job_id")
                            job = tracked_job(role, owner, job_id)
                            if backtest != (job.kind == "backtest"):
                                raise HTTPException(422, "This tool does not support the selected task type.")
                            if action.name.startswith("watch_"):
                                watches.append(job_id)
                                continue
                        if action.name == "get_chart":
                            if catalog and arguments.get("view") != "backtest":
                                chosen = next((entry for entry in catalog["views"] if entry["view"] == arguments.get("view")), None)
                                if not chosen or arguments.get("kind", "annual_return") not in chosen["charts"]:
                                    raise HTTPException(422, "That chart is unavailable on this page. Ask for the available charts.")
                            if arguments.get("view") == "backtest":
                                if not arguments.get("run_id"):
                                    raise HTTPException(422, "Submit and confirm a backtest in this chat. Charts will appear when it finishes.")
                                if tracked_job(role, owner, arguments["run_id"]).kind != "backtest":
                                    raise HTTPException(422, "Choose a backtest from this session.")
                            arguments["theme"] = message.theme
                        paginated = action.name in PAGINATED_OUTPUTS
                        if paginated:
                            arguments.setdefault("limit", 10)
                        if action.result_tool == "chart_group":
                            try:
                                data = await call(action.name, arguments)
                            except HTTPException:
                                failed = {"tool": "chart_error", "data": {"view": arguments["view"], "kind": arguments["kind"]}}
                                outputs.append(failed)
                            else:
                                chart = {"tool": "get_chart", "data": data}
                                if emit:
                                    await emit("chart", chart)
                                    streamed_charts = True
                                else:
                                    outputs.append(chart)
                            continue
                        if action.name == "search_instruments":
                            evidence.searches[(arguments["market"], arguments["query"])] = None
                        data = await call(action.name, arguments)
                        if action.name == "get_backtest":
                            conversation.remember_backtest_run(data)
                        if action.name == "list_industries":
                            key = (arguments["market"], arguments["source"])
                            if (data["market"], data["source"]) != key:
                                raise HTTPException(502, "The industry catalog did not match the requested market and source.")
                            conversation.industry_catalogs[key] = data
                        elif action.name == "get_industry_constituents":
                            if (data["market"], data["source"], data["industry"]["code"]) != (
                                arguments["market"], arguments["source"], arguments["code"]
                            ):
                                raise HTTPException(502, "The constituent result did not match the requested industry.")
                            industry_groups.append(data)
                            arguments["limit"] = INDUSTRY_DISPLAY_PAGE
                            if len(data["rows"]) > INDUSTRY_DISPLAY_PAGE:
                                data = {**data, "rows": data["rows"][:INDUSTRY_DISPLAY_PAGE],
                                        "next_offset": INDUSTRY_DISPLAY_PAGE}
                        evidence.add_result(action, data, continuation.turns(text) if continuation else (text,))
                        if action.result_tool == "chart_catalog":
                            views = [view for view in data["views"] if view["view"] == action.result_target]
                            output = {"tool": "list_views", "data": {**data, "views": views}}
                        elif action.result_tool == "table_catalog":
                            views = data["views"]
                            if action.result_target:
                                views = [view for view in views if view["view"] == action.result_target]
                            output = {"tool": "table_catalog", "data": {"views": views, "unavailable": action.unavailable}}
                        else:
                            if action.name == "list_cron_tasks" and action.result_target:
                                data = {**data, "jobs": [job for job in data["jobs"] if job["name"] == action.result_target]}
                            output = {"tool": action.name, "data": data}
                        if paginated and action.row_number is None:
                            output["pagination"] = arguments
                        query = None
                        scope_data = data
                        if action.name == "query_strategy_data":
                            query = StrategyQuery.model_validate(arguments["query"])
                        elif action.name == "query_table" and arguments.get("table") in {
                            "detail", "detail_short", "cn_etf",
                        }:
                            table = arguments["table"]
                            filters = [
                                {"op": "filter", "field": field, "operator": operator, "value": arguments[key]}
                                for key, field, operator in (("symbol", "SYMBOL", "eq"), ("industry", "IND", "contains"))
                                if arguments.get(key)
                            ]
                            if action.row_number is not None:
                                rows = data["rows"]
                                if data["offset"] == action.row_number - 1 and len(rows) == 1 and rows[0].get("SYMBOL"):
                                    filters = [{"op": "filter", "field": "SYMBOL", "operator": "eq",
                                                "value": rows[0]["SYMBOL"]}]
                                    scope_data = {**data, "total": 1, "offset": 0, "next_offset": None}
                                else:
                                    filters = []
                            if filters:
                                query = StrategyQuery(view=arguments["view"], steps=[
                                    {"op": "table", "table": table, "view": None}, *filters,
                                ])
                            elif action.row_number is None:
                                query = StrategyQuery(view=arguments["view"], steps=[
                                    {"op": "table", "table": table, "view": None},
                                ])
                        if query:
                            try:
                                query = validate_context_list_query(query, query.view)
                            except ValueError:
                                pass
                            else:
                                if reference := conversation.remember(query, scope_data):
                                    output["result_ref"] = reference.id
                        outputs.append(output)
                    return {"results": outputs, "watches": watches, "scheduled_watches": scheduled_watches,
                            "streamed_charts": streamed_charts}

                def clarify(reply, analysis=None, *, industry_lookup=None):
                    fallback = ("请补充你要查询的内容、页面或执行目标。" if chinese else
                                "Specify the information, page, or action you want.")
                    question = reply.strip()[:600] or fallback
                    request_turns = continuation.turns(text) if continuation else (text,)
                    if (analysis and isinstance(analysis.action, AnalysisPresetIntent)
                            and (not analysis.action.preset_reference or not any(
                                mentions(turn, analysis.action.preset_reference) for turn in request_turns
                            ))):
                        analysis = None
                    proposal = analysis.model_dump(mode="json") if analysis else None
                    industry = industry_lookup.model_dump(mode="json") if industry_lookup else None
                    if continuation and len(continuation.additions) < 4:
                        conversation.clarification = Clarification(
                            continuation.request, question, additions=(*continuation.additions, text),
                            analysis=proposal or continuation.analysis, industry_lookup=industry,
                        )
                    else:
                        conversation.clarification = Clarification(text, question, analysis=proposal, industry_lookup=industry)
                    return {"reply": question, "clarification": True,
                            **instrument_evidence.response_fields()}

                async def repair_field(text, query, error):
                    if emit:
                        await emit("stage", {"message": "Checking the available query fields…"})
                    async with planner_slots:
                        return await asyncio.to_thread(repair_query_field, text, query, error, llm_settings=llm_settings)

                pending_action = pending_for(owner)
                last_backtest_id = message.last_backtest_id
                if not backtest_in_conversation(owner, last_backtest_id):
                    last_backtest_id = None
                last_scheduled_task = message.last_scheduled_task or _view_schedule_task(message.last_scheduled_market)
                observations = []
                observed_calls = []
                whole_page_checks = {}
                validation_feedback = None
                last_error_sig = None
                repeat_error_count = 0
                continuation_view = pending_clarification.view_after_market(text) if pending_clarification else None
                pending_analysis = (AnalysisClarification.model_validate(pending_clarification.analysis)
                                    if pending_clarification and pending_clarification.analysis else None)
                pending_industry = (IndustryLookupIntent.model_validate(pending_clarification.industry_lookup)
                                    if pending_clarification and pending_clarification.industry_lookup else None)
                market_choice = market_answer(text) if pending_industry else None
                completed_industry = pending_industry.model_copy(update={"market": market_choice}) if market_choice else None
                completed_analysis = None
                if pending_analysis and pending_analysis.missing == "market" and continuation_view:
                    candidate = pending_analysis.action
                    if isinstance(candidate, (StrategyResearchIntent, AnalysisPresetIntent)):
                        completed_analysis = candidate.model_copy(update={"view": continuation_view})

                def record_retry_error(sig, *, feedback=None, threshold=2):
                    nonlocal last_error_sig, repeat_error_count, validation_feedback
                    if feedback is not None:
                        validation_feedback = feedback
                    if sig == last_error_sig:
                        repeat_error_count += 1
                    else:
                        last_error_sig = sig
                        repeat_error_count = 1
                    return repeat_error_count >= threshold

                for remaining in range(iterations, 0, -1):
                    observed_lookup = instrument_evidence.lookup()
                    round_number = iterations - remaining + 1
                    if emit:
                        stage = ("Planning the request…" if round_number == 1 else
                                 f"Reviewing data · round {round_number} of {iterations}…")
                        await emit("stage", {"message": stage})
                    try:
                        if completed_industry is not None:
                            plan = ModelPlan(outcome="observe", reply="", clarification_id=pending_clarification.id,
                                             actions=[completed_industry])
                            completed_industry = None
                        elif completed_analysis is not None:
                            plan = ModelPlan(
                                public_summary="", outcome="respond", reply="",
                                clarification_id=pending_clarification.id, actions=[completed_analysis],
                            )
                            completed_analysis = None
                        else:
                            async with planner_slots:
                                plan = await run_plan_round(
                                    emit, round_number, message.text, history, tools, paths, recent, schedules, analysis_presets,
                                    catalog, message.strategy_view, message.last_instrument,
                                    pending_action.name if pending_action else None, last_backtest_id, last_scheduled_task,
                                    settings=llm_settings, observations=observations[-8:], remaining_iterations=remaining,
                                    last_clarification=pending_clarification.question if pending_clarification else None,
                                    pending_clarification=pending_clarification.prompt_fields() if pending_clarification else None,
                                    continuation_view=continuation_view,
                                    filtered_results=[reference.prompt_fields() for reference in reversed(conversation.results.values())],
                                    instrument_set=conversation.instrument_set.prompt_fields() if conversation.instrument_set else None,
                                    instrument_sets=[item.prompt_fields() for item in conversation.instrument_groups()
                                                     if isinstance(item, InstrumentSet)],
                                    artifacts=[item.prompt_fields() for item in conversation.artifacts()],
                                    industry_catalogs=list(conversation.industry_catalogs.values()),
                                    listed_group_ids=conversation.listed_group_ids,
                                    observed_lookup=observed_lookup,
                                    last_instrument_ambiguous=message.last_instrument_ambiguous,
                                    observed_instrument_ambiguous=instrument_evidence.ambiguous,
                                    validation_feedback=validation_feedback,
                                )
                    except (ValidationError, InvalidPlan) as exc:
                        LOG.warning("Strategy Assistant generated an invalid plan: %s", type(exc).__name__)
                        sig = (type(exc).__name__, str(exc)[:120])
                        observations.append({"error": "The plan did not match the declared schema. Return a valid plan."})
                        if record_retry_error(sig) and remaining > 1:
                            return clarify("请明确你要查询的指标、筛选条件或目标页面。" if chinese else
                                           "Please clarify the target metric, filter condition, or page.")
                        continue

                    explicit_goal_switch = bool(
                        pending_analysis
                        and any(isinstance(action, BacktestIntent) for action in plan.actions)
                    )
                    if explicit_goal_switch:
                        pending_clarification = None
                        continuation_view = None
                        conversation.clarification = None
                        plan = plan.model_copy(update={"clarification_id": None, "clarification": None})
                    continuation = None
                    if plan.clarification_id or (pending_clarification and market_answer(text)):
                        if pending_clarification and plan.clarification_id in (None, pending_clarification.id):
                            continuation = pending_clarification
                        else:
                            return clarify("上一次追问已过期。请重新提供完整请求。" if chinese else
                                           "The clarification has expired. Please restate the complete request.")
                    if (plan.outcome == "clarify" and not plan.industry_choices and len(plan.actions) == 1
                            and isinstance(plan.actions[0], IndustryLookupIntent)):
                        plan.outcome = "respond"
                    if plan.outcome == "clarify":
                        if plan.industry_choices:
                            choices = plan.industry_choices
                            market = industry_market(text, continuation, message.strategy_view, choices.market)
                            if market == choices.market:
                                prompts = industry_scope_prompts(choices, conversation.industry_catalogs, chinese)
                                if prompts:
                                    summary, question = prompts
                                    if emit:
                                        await emit("planning_summary", {"round": round_number, "text": summary})
                                    return clarify(question)
                            if remaining > 1:
                                observations.append({"error": "Use exact codes from the observed catalog for the requested market."})
                                continue
                            return clarify("请确认要查询的市场和行业分类。" if chinese else
                                           "Which market and industry classification should I use?")
                        if not plan.reply.strip() and any(item.get("tool") == "list_industries" for item in observations):
                            if remaining > 1:
                                observations.append({
                                    "error": "Use industry_choices with catalog codes when several industries fit, "
                                             "or use industry_lookup to select a confirmed exact industry.",
                                })
                                continue
                            return clarify("请指定成分股所用的行业名称或分类代码。" if chinese else
                                           "Which industry name or classification code should I use for the constituents?")
                        if continuation and continuation_view and remaining > 1 and (
                            plan.clarification is None or plan.clarification.missing in {"market", "strategy"}
                        ):
                            observations.append({"error": f"The page is resolved as {continuation_view}. "
                                                 "Complete the pending analysis goal using that page."})
                            continue
                        reply = plan.reply.strip()
                        missing = plan.clarification.missing if plan.clarification else None
                        if not complete_sentence(reply):
                            if missing in {"scope", "instrument"}:
                                reply = ("请提供要使用的股票名称、代码或行业名称。" if chinese else
                                         "Specify the stock names, tickers, or industry to use.")
                            elif missing == "market":
                                reply = ("要查看 A 股还是美股？" if chinese else "A-shares or US equities?")
                            else:
                                reply = ""
                        return clarify(reply, plan.clarification)
                    if plan.outcome == "respond" and not plan.actions:
                        return {"reply": plan.reply[:600]}
                    if continuation and plan.outcome == "respond":
                        has_preset = any(isinstance(action, AnalysisPresetIntent) for action in plan.actions)
                        explicit_preset = has_preset and any(
                            isinstance(action, AnalysisPresetIntent)
                            and action.preset_reference
                            and mentions(text, action.preset_reference)
                            for action in plan.actions
                        )
                        pending_preset = bool(
                            pending_analysis and isinstance(pending_analysis.action, AnalysisPresetIntent)
                        )

                        def preset_value(action):
                            selected = []
                            if action.preset:
                                normalized = normalize("NFKC", action.preset).strip().casefold()
                                selected.extend(
                                    item["value"] for item in analysis_presets
                                    if normalized in (
                                        item["value"].casefold(),
                                        normalize("NFKC", item["label"]).casefold(),
                                    )
                                )
                            if action.number is not None and 1 <= action.number <= len(analysis_presets):
                                selected.append(analysis_presets[action.number - 1]["value"])
                            return selected[0] if selected and len(set(selected)) == 1 else None

                        pending_preset_value = (
                            preset_value(pending_analysis.action)
                            if pending_preset else None
                        )
                        same_pending_preset = pending_preset_value is not None and any(
                            isinstance(action, AnalysisPresetIntent)
                            and preset_value(action) == pending_preset_value
                            for action in plan.actions
                        )
                        unsafe_preset = has_preset and not explicit_preset and not same_pending_preset
                        switched_goal = pending_analysis and plan.actions and not any(
                            isinstance(action, type(pending_analysis.action)) for action in plan.actions
                        ) and not explicit_preset
                        if unsafe_preset or switched_goal:
                            if remaining > 1:
                                goal = pending_analysis.action.intent if pending_analysis else "strategy_research"
                                observations.append({"error": f"The follow-up completes the original {goal} goal. "
                                                     "Keep that intent and use the resolved page."})
                                continue
                            return clarify("请确认原分析目标，或明确指定要使用的预设。" if chinese else
                                           "Confirm the original research goal or name the analysis preset.")
                    if plan.outcome == "observe" and remaining == 1:
                        break

                    session_actions = [action for action in plan.actions if isinstance(action, SessionIntent)]
                    if session_actions:
                        if len(plan.actions) != 1:
                            raise HTTPException(422, "Request one session operation at a time.")
                        if session_actions[0].intent == "list_instrument_groups":
                            groups = conversation.instrument_groups()
                            conversation.listed_group_ids = tuple(group.id for group in groups)
                            conversation.clarification = None
                            if not groups:
                                return {"reply": "当前标签页没有可引用的股票名单。" if chinese else
                                        "This tab has no stock lists to reference."}
                            labels = [instrument_group_label(group, catalog, chinese) for group in groups]
                            listing = "；".join(f"第 {i} 组 {label}" for i, label in enumerate(labels, 1)) if chinese else (
                                "; ".join(f"Group {i} {label}" for i, label in enumerate(labels, 1))
                            )
                            return {"reply": f"当前标签页有 {len(groups)} 组股票名单。{listing}。" if chinese else
                                    f"This tab has {len(groups)} stock lists. {listing}."}
                        if session_actions[0].intent == "session_status":
                            return await session_status(role, owner)
                        reply = "Select Confirm in the preview to submit the task." if pending_for(owner) else (
                            "No action is awaiting confirmation. Ask to start a task first."
                        )
                        return {"reply": reply}
                    numbered_actions = [
                        action for action in plan.actions
                        if getattr(action, "list_group_number", None) is not None
                    ]
                    if numbered_actions:
                        if len(numbered_actions) != 1 or len(plan.actions) != 1:
                            return clarify("请指定本次要单独使用的一个股票组。" if chinese else
                                           "Specify one stock group for this request.")
                        number = numbered_actions[0].list_group_number
                        group = conversation.listed_group(number)
                        if group is None:
                            return clarify(
                                f"第 {number} 组当前不可用。请重新列出股票列表组并选择有效组号。"
                                if chinese else
                                f"Group {number} is unavailable. List the current stock groups and choose a valid number."
                            )
                        if emit:
                            label = instrument_group_label(group, catalog, chinese)
                            summary = f"将使用第 {number} 组 {label}。" if chinese else f"Use group {number}, {label}."
                            await emit("planning_summary", {"round": round_number, "text": summary})
                    try:
                        observed_result_refs = tuple(dict.fromkeys(
                            item["result_ref"] for item in observations
                            if item.get("tool") in {"query_strategy_data", "query_table"} and item.get("result_ref")
                        ))
                        actions = await resolve_plan(
                            plan, call, catalog, role=role, text=text, repair_field=repair_field,
                            strategy_view=message.strategy_view, history=history,
                            last_scheduled_task=last_scheduled_task, observed_lookup=observed_lookup,
                            continuation=continuation, filtered_results=conversation.results,
                            observed_result_refs=observed_result_refs,
                            instrument_set=conversation.instrument_set,
                            instrument_sets=conversation.instrument_sets,
                            artifacts=conversation.artifacts(),
                            observed_instruments=instrument_evidence.candidates,
                            industry_catalogs=conversation.industry_catalogs,
                            max_stock_lists=conversation.max_stock_lists,
                            listed_group_ids=conversation.listed_group_ids,
                            validation_feedback=validation_feedback,
                        )
                    except ScopeBindingNeeded as exc:
                        result = exc.result
                        if isinstance(result, Ambiguous):
                            conversation.listed_group_ids = tuple(item.id for item in result.choices)
                            labels = [
                                f"第 {index} 组：{item.summary}（{item.market or 'unknown'}，{item.id[:8]}）"
                                for index, item in enumerate(result.choices, 1)
                            ] if chinese else [
                                f"Group {index}: {item.summary} ({item.market or 'unknown'}, {item.id[:8]})"
                                for index, item in enumerate(result.choices, 1)
                            ]
                            listing = "；".join(labels) if chinese else "; ".join(labels)
                            question = (
                                f"有多份可用范围：{listing}。请指定第 N 组，或说明要使用的具体范围。"
                                if chinese else
                                f"Several scopes match: {listing}. Specify a group number or identify the intended scope."
                            )
                            summary = "存在多个匹配范围，需要选择一个。" if chinese else (
                                "Several scopes match; one must be selected."
                            )
                            if emit:
                                await emit("planning_summary", {"round": round_number, "text": summary})
                            return clarify(question)
                        if isinstance(result, (Conflict, Missing)):
                            if emit:
                                summary = "所选范围无法安全绑定，需要确认。" if chinese else (
                                    "The selected scope cannot be safely bound and needs clarification."
                                )
                                await emit("planning_summary", {"round": round_number, "text": summary})
                            return clarify(result.zh if chinese else result.en)
                    except ValidationLoopExhausted as exc:
                        return clarify("筛选条件多次校验未通过，请明确指标阈值及其单位（百分比或小数比例）。" if chinese else
                                       f"Filter validation repeated: {exc}. Specify the threshold and unit.")
                    except InvalidPresetSelector as exc:
                        sig = ("InvalidPresetSelector", str(exc)[:120])
                        observations.append({
                            "error_code": "invalid_preset_selector",
                            "error": str(exc) + " Keep the requested analysis scope and verified result_ref.",
                        })
                        if remaining > 1 and not record_retry_error(sig):
                            continue
                        return clarify("请确认要执行的分析预设名称或编号。" if chinese else
                                       "Confirm the name or number of the analysis preset.")
                    except InvalidQueryPlan as exc:
                        sig = ("InvalidQueryPlan", str(exc)[:120])
                        observations.append({"error": str(exc)})
                        if remaining > 1 and not record_retry_error(sig):
                            continue
                        return clarify("请确认要分析的数据来源和筛选范围。" if chinese else
                                       "Which dataset and filters should I use for this analysis?")
                    except (InvalidDateFilter, InvalidRatioFilter) as exc:
                        sig = validation_error_signature(exc)
                        field = getattr(exc, "field", None)
                        code = getattr(exc, "code", None)
                        hint = getattr(exc, "hint", None)
                        feedback = {
                            "error_type": type(exc).__name__,
                            "field": field,
                            "code": code,
                            "message": str(exc),
                            "hint": hint,
                            "signature": list(sig),
                        }
                        observations.append({
                            "error": str(exc),
                            "field": field,
                            "code": code,
                            "hint": hint or "Use RatioValue(amount=..., unit='percent'|'ratio') when matching explicit user units.",
                        })
                        threshold = 3 if isinstance(exc, InvalidRatioFilter) else 2
                        if remaining > 1 and not record_retry_error(sig, feedback=feedback, threshold=threshold):
                            continue
                        if isinstance(exc, InvalidRatioFilter):
                            return clarify("请明确筛选阈值及其单位（百分比或小数比例）。" if chinese else
                                           "Specify the filter threshold and its unit, percent or decimal ratio.")
                        return clarify("请确认要筛选的日期范围或月份。" if chinese else
                                       "Which date range or calendar month should I use?")
                    except ClarificationNeeded as exc:
                        proposal = exc.proposal if isinstance(exc, AnalysisMarketNeeded) else None
                        industry = exc.lookup if isinstance(exc, IndustryMarketNeeded) else None
                        if emit and industry:
                            summary = (f"查询「{industry.query}」相关行业及成分股前，需要确认市场。" if chinese else
                                       f"The industry lookup for {industry.query} needs a market.")
                            await emit("planning_summary", {"round": round_number, "text": summary})
                        return clarify(str(exc), proposal, industry_lookup=industry)

                    validation_feedback = None
                    last_error_sig = None
                    repeat_error_count = 0
                    guardrails.enforce_tool_access(actions, role, allowed, offered)

                    industry_actions = {action.name for action in actions}
                    if "list_industries" in industry_actions:
                        if remaining == 1:
                            return clarify("请指定要查询的行业分类或名称。" if chinese else
                                           "Specify the industry classification or name to look up.")
                        if industry_actions != {"list_industries"}:
                            observations.append({"error": "Load the industry catalog first, then select the industry codes."})
                            continue
                        plan.outcome = "observe"
                    elif industry_actions == {"get_industry_constituents"}:
                        plan.outcome = "respond"
                    if emit and industry_actions in ({"list_industries"}, {"get_industry_constituents"}):
                        summary = industry_read_summary(actions, conversation.industry_catalogs, chinese)
                        await emit("planning_summary", {"round": round_number, "text": summary})

                    confirmed_actions = guardrails.write_actions(actions, WRITE)
                    if confirmed_actions:
                        if guardrails.confirmation_requires_single_action(actions):
                            if remaining > 1:
                                observations.append({
                                    "error": "A confirmation must be the only action. Keep one confirmation for the "
                                             "requested analysis or execution. Ask which result to prepare first if "
                                             "the user explicitly requested independent results."
                                })
                                continue
                            return clarify("请确认你希望先查询数据，还是先准备需要确认的操作。"
                                           if chinese else
                                           "Should I show the data first or prepare the action for confirmation?")
                        action = confirmed_actions[0]
                        arguments = action.arguments.copy()
                        scope_result = None
                        if action.name == ANALYSIS:
                            if action.analysis_scope == "result_ref":
                                scope_result = conversation.results.get(action.result_ref)
                                if not scope_result or scope_result.query.view != arguments.get("view"):
                                    if conversation.results and remaining > 1:
                                        observations.append({
                                            "error": "Bind result_ref to an exact ID in filtered_results and use that "
                                                     "result's view. Keep the filtered analysis scope.",
                                        })
                                        continue
                                    return clarify("请指定当前策略页面的一组有效持仓筛选结果。" if chinese else
                                                   "Choose a valid filtered holdings result for this strategy page.")
                            elif action.analysis_scope == "instruments":
                                if not arguments.get("symbols"):
                                    return clarify("请提供要分析的标的名称或代码。" if chinese else
                                                   "Which instruments should I analyze? Enter their names or tickers.")
                            elif arguments.get("preset") and (action.analysis_scope != "whole_page" or action.result_ref is not None):
                                return clarify("要分析整页持仓，还是某次查询筛选出的标的？" if chinese else
                                               "Analyze the full page or the instruments from a specific filtered query?")
                            elif (arguments.get("prompt") and not arguments.get("symbol") and not arguments.get("local_query")
                                  and any(observation.get("result_ref") for observation in observations)):
                                if remaining > 1:
                                    observations.append({
                                        "error": "Keep the observed holdings filter. Set strategy_research.result_ref "
                                                 "to its exact ID or supply the complete local steps.",
                                    })
                                    continue
                                return clarify("请选择要分析的持仓筛选结果。" if chinese else
                                               "Which filtered holdings should I analyze?")
                            if (not scope_result and not arguments.get("symbol") and not arguments.get("symbols")
                                    and not arguments.get("local_query") and arguments.get("kind") == "custom_query"):
                                turns = continuation.turns(text) if continuation else (text,)
                                key = (turns, arguments.get("view"))
                                if key not in whole_page_checks:
                                    async with planner_slots:
                                        whole_page_checks[key] = await asyncio.to_thread(
                                            whole_page_requested, *key, llm_settings,
                                        )
                                if not whole_page_checks[key]:
                                    if remaining > 1:
                                        observations.append({
                                            "error": "The user did not specify a whole-page analysis. Use the exact "
                                                     "instrument list or filtered result they requested, or ask for the missing scope.",
                                        })
                                        continue
                                    return clarify("要分析哪些股票？请提供名称、代码或指出要使用的筛选结果。" if chinese else
                                                   "Which stocks should I analyze? Specify the names, tickers, or filtered result.")
                        if action.name == "run_cron_task" and arguments.pop("dry_run", False) is True:
                            data, _ = await preview(call, action.name, arguments, role, owner, message=message)
                            return {"results": [{"tool": "cron_preview", "data": data}]}
                        try:
                            preview_message = message.model_copy(update={
                                "history": list(continuation.turns(text)[:-1]) if continuation else [],
                                "last_clarification": continuation.question if continuation else None,
                            })
                            data, arguments = await preview(
                                call, action.name, arguments, role, owner, message=preview_message,
                                observed_lookup=observed_lookup, observed_instrument_ambiguous=instrument_evidence.ambiguous,
                                observed_instruments=instrument_evidence.candidates,
                                scope_result=scope_result,
                                requested_list_count=action.requested_list_count,
                            )
                        except ClarificationNeeded as exc:
                            return clarify(str(exc))
                        except AmbiguousBacktestSymbol as exc:
                            return {"selection": {"term": exc.term, "request": message.text, "matches": exc.matches,
                                                  "analysis": action.name == ANALYSIS}}
                        intent = plan.actions[0]
                        if action.name == ANALYSIS and isinstance(intent, (StrategyResearchIntent, AnalysisPresetIntent)):
                            terms = ([intent.symbol] if isinstance(intent.symbol, str) else list(intent.symbols or []))
                            symbols = arguments.get("symbols") or (
                                [arguments["symbol"]] if isinstance(arguments.get("symbol"), str) else []
                            )
                            market = (arguments.get("view") or "").split("_", 1)[0]
                            if terms and symbols and market in {"cn", "us"} and not intent.instrument_set_ref:
                                conversation.remember_instrument_set(InstrumentSet(
                                    market, tuple(terms), tuple(symbols), industry_source=action.industry_source,
                                ))
                        elif action.name == BACKTEST and isinstance(intent, BacktestIntent):
                            if arguments.get("market") in {"cn", "us"} and arguments.get("symbols"):
                                symbols = tuple(arguments["symbols"])
                                conversation.remember_instrument_set(InstrumentSet(
                                    arguments["market"], symbols, symbols,
                                    industry_source=action.industry_source,
                                ))
                        now = monotonic()
                        for key in list(pending):
                            if pending[key].expires <= now:
                                pending.pop(key)
                        if len(pending) >= 256 and owner not in pending:
                            raise HTTPException(429, "Too many actions are awaiting confirmation. Try again in a moment.")
                        if action.industry_source:
                            data = {**data, "industry_source": action.industry_source}
                        item = pending[owner] = Pending(uuid4().hex, action.name, arguments, now + 300, data, message.theme)
                        conversation.clarification = None
                        return {"reply": plan.reply[:600], "confirmation": item.confirmation(),
                                **instrument_evidence.response_fields()}

                    if plan.outcome == "observe":
                        if not actions or any(action.name not in OBSERVATION_FIELDS for action in actions):
                            observations.append({"error": "Use only observation_tools for intermediate reads. "
                                                          "Choose respond for a chart, catalog, or live watch."})
                            continue
                        made_read = False
                        round_evidence = InstrumentEvidence()
                        for action in actions:
                            if action in observed_calls:
                                continue
                            made_read = True
                            observed_calls.append(action)
                            try:
                                result = await execute_reads([action], round_evidence)
                            except HTTPException as exc:
                                if exc.status_code != 422:
                                    raise
                                if action.name == "list_industries":
                                    return clarify(industry_source_unavailable([action]))
                                observations.append({"tool": action.name, "error": str(exc.detail)[:220]})
                                continue
                            for output in result["results"]:
                                observed = planner_observation(output)
                                if action.name == "list_industries":
                                    observed["industry_lookup"] = {**action.arguments, "query": action.result_target,
                                                                   "auto_source": action.industry_auto}
                                if "result_ref" in output:
                                    observed["result_ref"] = output["result_ref"]
                                observations.append(observed)
                        instrument_evidence.merge_round(round_evidence)
                        if not made_read:
                            observations.append({"error": "These reads were already attempted. Use their observations, "
                                                          "choose a different read, or ask the user what is missing."})
                        continue

                    round_evidence = InstrumentEvidence()
                    try:
                        result = await execute_reads(actions, round_evidence)
                    except HTTPException as exc:
                        if exc.status_code == 422 and industry_actions == {"get_industry_constituents"}:
                            return clarify(industry_source_unavailable(actions))
                        raise
                    conversation.clarification = None
                    instrument_evidence.merge_round(round_evidence)
                    if instrument_evidence.searches:
                        if instrument_set := instrument_evidence.instrument_set():
                            conversation.remember_instrument_set(instrument_set)
                    reply = plan.reply[:600]
                    outputs = result["results"]
                    if industry_groups:
                        queries = {action.result_target for action in actions if action.name == "get_industry_constituents"}
                        selected = conversation.remember_industry_constituents(
                            industry_groups, INSTRUMENT_LIMIT, queries.pop() if len(queries) == 1 else None,
                        )
                        if selected:
                            for output in outputs:
                                if output["tool"] == "get_industry_constituents":
                                    output["instrument_set_ref"] = selected.id
                            count = len(selected.symbols)
                            reply = (f"已查到 {count} 只成分股。你可以引用这份名单进行回测或分析。" if chinese else
                                     f"Found {count} constituents. You can use this list for a backtest or analysis.")
                        elif chinese:
                            reply = "成分股结果尚不能直接用于回测或分析。请确认完整名单，或选择不超过 100 只的范围。"
                        else:
                            reply = "Select a complete list of up to 100 instruments before starting a backtest or analysis."
                    summarized = any("data" in item for item in observations)
                    if not summarized and len(outputs) == 1 and outputs[0]["tool"] == "get_scheduled_strategy_status":
                        scheduled_state = outputs[0]["data"]
                        if chinese:
                            labels = {"completed": "日志记录显示已完成。", "error_in_log": "日志有异常记录，未见完成标记。",
                                      "unconfirmed": "日志尚不能确认这次执行是否完成。", "unavailable": "暂时无法读取对应的执行日志。"}
                        else:
                            labels = {"completed": "The log records a completed run.",
                                      "error_in_log": "The log records an error and no completion marker.",
                                      "unconfirmed": "The log does not confirm completion.",
                                      "unavailable": "The execution log is unavailable."}
                        reply = labels[scheduled_state["status"]]
                    return {"reply": reply, **result, "has_observations": summarized,
                            **instrument_evidence.response_fields()}

                return {"reply": ("本次查询已达到规划轮数上限。请缩小范围或指定最需要的结果。" if chinese else
                                  "This request reached the planning limit. Narrow the scope or specify the result you need.")}
        except HTTPException:
            raise
        except LLMOutputLimitError:
            limit = llm_settings["max_output_tokens"]
            LOG.warning("Mobile chat planning reached the output limit of %s tokens.", limit)
            raise HTTPException(
                502,
                f"模型达到单轮规划的输出上限（{limit} token），未能生成完整计划。请缩小请求范围后重试。"
                if chinese else f"The model hit the {limit}-token output limit before completing the plan. Narrow the request and try again.",
            ) from None
        except (LLMResponseError, OpenAIError) as exc:
            LOG.warning("Mobile chat model request failed: %s", type(exc).__name__)
            raise HTTPException(
                502, "模型服务未返回完整的规划结果。请稍后重试。" if chinese else
                "The model service did not return a complete plan. Try again shortly.",
            ) from None
        except MCPServiceError as exc:
            LOG.warning("Mobile chat MCP request failed: %s (%s)", exc, type(exc.__cause__).__name__)
            raise HTTPException(
                502, "MCP 服务暂时无法完成这次请求。请稍后重试。" if chinese else
                "The MCP service could not complete this request. Try again shortly.",
            ) from None
        except Exception as exc:
            LOG.warning("Mobile chat request failed: %s", type(exc).__name__)
            raise HTTPException(502, "The assistant could not process this message.Try again shortly.") from None

    @server.post(PREFIX + "/cancel")
    async def cancel(request: Request, confirmation: Confirmation):
        _, owner = authorize(request, post=True, conversation_id=confirmation.conversation_id)
        item = pending_for(owner)
        if not item or item.id != confirmation.id:
            raise HTTPException(409, "This preview has expired.")
        pending.pop(owner)
        return {"cancelled": True}

    @server.post(PREFIX + "/analysis-preview")
    async def review_analysis(request: Request, change: AnalysisPreviewRequest):
        role, owner = authorize(request, post=True, conversation_id=change.conversation_id)
        if role != "admin":
            raise HTTPException(403, "Only super admins can prepare AI analysis.")
        item = pending_for(owner)
        if not item or item.id != change.id or item.name != ANALYSIS:
            raise HTTPException(409, "This analysis preview expired. Start a new request.")
        arguments = item.arguments.copy()
        view = arguments.get("view")
        if (
            view not in {"cn", "us", "cn_dynamic", "us_dynamic"}
            or arguments.get("local_query") is not None
            or arguments.get("scope_symbols") is not None
        ):
            raise HTTPException(422, "This analysis scope does not support editing its symbols.")
        market = view.split("_", 1)[0]
        preview = item.preview.copy()
        if "symbols" in arguments:
            if change.symbols is None or change.symbol is not None:
                raise HTTPException(422, "Edit the instrument list for this analysis.")
            try:
                symbols = await asyncio.to_thread(FileInfo.resolve_analysis_symbols, market, change.symbols)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            if len(symbols) != len(change.symbols):
                raise HTTPException(422, "Enter distinct stock symbols or company names.")
            arguments["symbols"] = symbols
            preview.update(symbols=symbols, symbol_count=len(symbols))
        elif isinstance(arguments.get("symbol"), str):
            if change.symbol is None or change.symbols is not None:
                raise HTTPException(422, "Edit the single instrument for this analysis.")
            try:
                resolved_market, symbol = await asyncio.to_thread(
                    FileInfo.resolve_analysis_instrument, change.symbol, market,
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            if resolved_market != market:
                raise HTTPException(422, "Use an instrument from the analysis market.")
            arguments["symbol"] = symbol
            preview.update(symbol=symbol, symbol_count=1)
        else:
            raise HTTPException(422, "This analysis does not have an editable instrument.")
        if change.prompt is not None:
            if arguments.get("kind") != "custom_query":
                raise HTTPException(422, "Only a custom query has an editable question.")
            arguments["prompt"] = change.prompt
            preview.update(prompt=change.prompt)
        if isinstance(symbols := arguments.get("symbols"), list):
            conversation = conversations.get(owner, change.conversation_id)
            conversation.remember_instrument_set(InstrumentSet(
                market, tuple(symbols), tuple(symbols), industry_source=preview.get("industry_source"),
            ))
        elif isinstance(symbol := arguments.get("symbol"), str):
            conversation = conversations.get(owner, change.conversation_id)
            conversation.remember_instrument_set(InstrumentSet(
                market, (symbol,), (symbol,), industry_source=preview.get("industry_source"),
            ))
        if change.conversation_id:
            conversation = conversations.get(owner, change.conversation_id)
            if conversation.clarification and conversation.clarification.analysis is not None:
                clarification_analysis = dict(conversation.clarification.analysis)
                if isinstance(symbols := arguments.get("symbols"), list):
                    clarification_analysis["symbols"] = symbols
                elif isinstance(symbol := arguments.get("symbol"), str):
                    clarification_analysis["symbol"] = symbol
                if change.prompt is not None:
                    clarification_analysis["prompt"] = change.prompt
                conversation.clarification = Clarification(
                    **{**conversation.clarification.prompt_fields(), "analysis": clarification_analysis}
                )
        if pending_for(owner) is not item:
            raise HTTPException(409, "This analysis preview has changed. Review the latest preview.")
        updated = Pending(uuid4().hex, item.name, arguments, monotonic() + 300, preview, item.theme)
        pending[owner] = updated
        return {"confirmation": updated.confirmation()}

    @server.post(PREFIX + "/backtest-preview")
    async def review_backtest(request: Request, change: BacktestPreviewRequest):
        role, owner = authorize(request, post=True, conversation_id=change.conversation_id)
        item = pending_for(owner)
        if not item or item.id != change.id or item.name != BACKTEST:
            raise HTTPException(409, "This backtest preview has expired. Start a new request.")
        market = item.arguments.get("market")
        if market not in {"cn", "us"}:
            raise HTTPException(422, "This backtest does not have an editable instrument list.")
        try:
            symbols = await asyncio.to_thread(FileInfo.resolve_backtest_symbols, market, change.symbols)
        except AmbiguousBacktestSymbol as exc:
            raise HTTPException(422, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if len(symbols) != len(change.symbols):
            raise HTTPException(422, "Enter distinct stock symbols or company names.")
        arguments = item.arguments.copy()
        arguments["symbols"] = symbols
        preview = item.preview.copy()
        preview.update(symbols=symbols)
        conversation = conversations.get(owner, change.conversation_id)
        conversation.remember_instrument_set(InstrumentSet(
            market, tuple(symbols), tuple(symbols), industry_source=preview.get("industry_source"),
        ))
        if pending_for(owner) is not item:
            raise HTTPException(409, "This backtest preview has changed. Review the latest preview.")
        updated = Pending(uuid4().hex, item.name, arguments, monotonic() + 300, preview, item.theme)
        pending[owner] = updated
        return {"confirmation": updated.confirmation()}

    @server.post(PREFIX + "/cron-preview")
    async def review_cron(request: Request, change: CronPreviewRequest):
        role, owner = authorize(request, post=True, conversation_id=change.conversation_id)
        if role != "admin":
            raise HTTPException(403, "Only super admins can prepare scheduled tasks.")
        item = pending_for(owner)
        if not item or item.id != change.id or item.name != "run_cron_task":
            raise HTTPException(409, "This task preview has expired. Start a new request.")
        try:
            async with connect_mcp(role) as session:
                async def call(name, arguments=None):
                    return await call_tool(session, name, arguments)

                data, arguments = await preview_cron(
                    call, {"name": item.arguments["name"], "args": change.args}, reviewed=True,
                )
        except HTTPException:
            raise
        except Exception as exc:
            LOG.warning("Scheduled task preview failed: %s", type(exc).__name__)
            raise HTTPException(502, "Could not validate the task parameters through MCP.") from None
        if pending_for(owner) is not item:
            raise HTTPException(409, "This task preview has changed. Review the latest preview.")
        updated = Pending(uuid4().hex, item.name, arguments, monotonic() + 300, data, item.theme)
        pending[owner] = updated
        return {"confirmation": updated.confirmation()}

    def read_submission(role, owner, submission_id):
        entry = state.get(owner, submission_id) if JOB_ID.fullmatch(submission_id) else None
        if not entry or (entry.action in ADMIN_WRITE and role != "admin"):
            raise HTTPException(404, "This submission was not found in the current session.")
        return entry

    def record_submission(owner, entry, status, *, job=None, saved=None, detail=None):
        response = {"submission_id": entry.id, "status": status}
        if job is not None:
            response["job"] = job
        if saved is not None:
            response["saved"] = saved
        if detail:
            response["detail"] = detail
        updated = state.finish(owner, entry.id, response,
                               job_id=job["job_id"] if job else None, job_kind=job["kind"] if job else None)
        return updated.public()

    async def apply_receipt(session, owner, entry, receipt):
        if receipt.get("submission_id") != entry.id or receipt.get("action", entry.action) != entry.action:
            raise ValueError("Unexpected submission receipt")
        status = receipt.get("status")
        if status in {"not_found", "unknown"}:
            return record_submission(owner, entry, "unknown")
        if status == "submitting":
            return record_submission(owner, entry, "submitting")
        if status == "rejected":
            detail = receipt.get("error")
            return record_submission(owner, entry, status, detail=detail if isinstance(detail, str) else None)
        result = receipt.get("result")
        if status != "accepted" or not isinstance(result, dict):
            raise ValueError("Invalid submission receipt")
        kind = {BACKTEST: "backtest", ANALYSIS: "analysis", "run_cron_task": "cron"}.get(entry.action)
        if kind:
            job_id = result.get("run_id" if kind == "backtest" else "job_id")
            if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
                raise ValueError("MCP receipt did not contain a task ID")
            job = {**result, "job_id": job_id, "kind": kind}
            return record_submission(owner, entry, "accepted", job=job)
        if entry.action in ACCOUNT_WRITE:
            if not isinstance(result.get("user"), dict):
                raise ValueError("MCP receipt did not contain the account result")
            return record_submission(owner, entry, "accepted", saved=True)
        try:
            current = await call_tool(session, "get_settings")
            verified = current["revision"] == result["revision"]
        except Exception:
            verified = False
        return record_submission(owner, entry, "accepted", saved={**result, "verified": verified})

    async def lookup_receipt(session, owner, entry):
        receipt = await call_tool(session, "get_chat_submission", {"submission_id": entry.id})
        return await apply_receipt(session, owner, entry, receipt)

    async def reconcile_submission(role, owner, entry):
        if entry.status in {"accepted", "rejected"}:
            return entry.public()
        try:
            async with asyncio.timeout(10), connect_mcp(role) as session:
                return await lookup_receipt(session, owner, entry)
        except Exception as exc:
            LOG.warning("Mobile chat submission lookup failed: %s", type(exc).__name__)
            return record_submission(owner, entry, "unknown")

    async def dispatch_submission(role, owner, item, arguments):
        analysis_kind = arguments.get("kind", "") if item.name == ANALYSIS else ""
        claimed = state.start(owner, item.id, item.name, item.theme, analysis_kind)
        entry = read_submission(role, owner, item.id)
        if not claimed:
            return await reconcile_submission(role, owner, entry)
        if pending_for(owner) is item:
            pending.pop(owner)
        try:
            async with connect_mcp(role) as session:
                if item.name == "run_cron_task":
                    check = await call_tool(session, item.name, {**arguments, "dry_run": True})
                    resolved = {key: check[key] for key in ("task", "args")}
                    if any(resolved[key] != item.preview[key] for key in ("task", "args")):
                        return record_submission(owner, entry, "rejected",
                                                 detail="The task configuration changed. Request a new preview.")
                    arguments = {"name": resolved["task"], "args": resolved["args"]}
                previous_schedules = item.preview.get("previous_schedules", {})
                if previous_schedules:
                    tasks = await call_tool(session, "list_cron_tasks")
                    live = {task["name"]: task["schedule"] for task in tasks["jobs"]}
                    if any(live.get(name) != value for name, value in previous_schedules.items()):
                        return record_submission(owner, entry, "rejected",
                                                 detail="The crontab changed. Request a new preview.")
                receipt = await call_tool(session, "submit_chat_confirmation", {
                    "submission_id": item.id, "action": item.name, "arguments": arguments,
                })
                return await apply_receipt(session, owner, entry, receipt)
        except Exception as exc:
            LOG.warning("Mobile chat confirmation receipt unavailable: %s", type(exc).__name__)
            return record_submission(owner, entry, "unknown")

    @server.post(PREFIX + "/confirm")
    async def confirm(request: Request, confirmation: Confirmation):
        role, owner = authorize(request, post=True, conversation_id=confirmation.conversation_id)
        existing = state.get(owner, confirmation.id)
        if existing:
            if existing.action in ACCOUNT_WRITE:
                raise HTTPException(422, "Use the account confirmation form.")
            return await reconcile_submission(role, owner, read_submission(role, owner, confirmation.id))
        item = pending_for(owner)
        if not item or item.id != confirmation.id:
            raise HTTPException(409, "This preview expired. Start a new request.")
        if item.name in ADMIN_WRITE and role != "admin":
            raise HTTPException(403, "Your role cannot confirm this action.")
        if item.name in ACCOUNT_WRITE:
            raise HTTPException(422, "Submit the account fields from the account form.")
        if item.name == "run_cron_task" and item.preview["needs_review"]:
            raise HTTPException(422, "Review the scheduled task parameters before confirming.")
        return await dispatch_submission(role, owner, item, item.arguments)

    @server.post(ACCOUNT_CONFIRM_PATH)
    async def confirm_account(request: Request, confirmation: AccountConfirmation):
        role, owner = authorize(request, post=True, conversation_id=confirmation.conversation_id)
        if role != "admin":
            raise HTTPException(403, "Only super admins can manage users.")
        existing = state.get(owner, confirmation.id)
        if existing:
            if existing.action not in ACCOUNT_WRITE:
                raise HTTPException(422, "Use the corresponding confirmation card.")
            return await reconcile_submission(role, owner, existing)
        item = pending_for(owner)
        if not item or item.id != confirmation.id or item.name not in ACCOUNT_WRITE:
            raise HTTPException(409, "This account preview expired. Start a new request.")
        if item.name == "reset_dash_user_password" and confirmation.expires_at is not None:
            raise HTTPException(422, "Expiry can be set when creating a user.")
        arguments = {"username": confirmation.username, "password": confirmation.password.get_secret_value()}
        if item.name == "create_dash_user" and confirmation.expires_at is not None:
            arguments["expires_at"] = confirmation.expires_at.isoformat()
        receipt = await dispatch_submission(role, owner, item, arguments)
        return JSONResponse(receipt, headers={"Cache-Control": "no-store"})

    @server.get(PREFIX + "/submissions/{submission_id}")
    async def submission_status(request: Request, submission_id: str, conversation_id: ConversationId | None = None):
        role, owner = authorize(request, conversation_id=conversation_id)
        entry = read_submission(role, owner, submission_id)
        return JSONResponse(await reconcile_submission(role, owner, entry), headers={"Cache-Control": "no-store"})

    def task_call(job, job_id, *, watch=False):
        if job.kind == "backtest":
            return ("watch_backtest" if watch else "get_backtest"), {"run_id": job_id}
        if watch and job.kind == "analysis":
            return "watch_job", {"job_id": job_id, "stream_analysis": True}
        if job.kind == "cron":
            if watch:
                return "watch_job", {"job_id": job_id, "stream_cron_log": True}
            return "get_job", {"job_id": job_id, "include_cron_log": True}
        return ("watch_job" if watch else "get_job"), {"job_id": job_id}

    async def recover_jobs(role, owner):
        unresolved = [entry for entry in state.unresolved(owner)
                      if role == "admin" or entry.action not in ADMIN_WRITE]
        jobs = state.jobs(owner, allow_admin=role == "admin")
        if not unresolved and not jobs:
            return {"jobs": [], "submissions": []}
        recovered = []
        try:
            async with asyncio.timeout(15), connect_mcp(role) as session:
                for entry in unresolved:
                    try:
                        await lookup_receipt(session, owner, entry)
                    except Exception as exc:
                        LOG.warning("Could not reconcile chat submission: %s", type(exc).__name__)
                jobs = state.jobs(owner, allow_admin=role == "admin")
                for job in jobs:
                    try:
                        snapshot = await call_tool(session, *task_call(job, job.id))
                        status = snapshot.get("status", "unavailable")
                    except Exception as exc:
                        LOG.warning("Could not load chat task status: %s", type(exc).__name__)
                        status = "unavailable"
                    recovered.append({"job_id": job.id, "kind": job.kind, "status": status})
        except Exception as exc:
            LOG.warning("Could not restore chat tasks: %s", type(exc).__name__)
            restored_ids = {entry["job_id"] for entry in recovered}
            recovered.extend({"job_id": job.id, "kind": job.kind, "status": "unavailable"}
                             for job in jobs if job.id not in restored_ids)
        submissions = [{"submission_id": entry.id, "status": entry.status}
                       for entry in state.unresolved(owner) if role == "admin" or entry.action not in ADMIN_WRITE]
        return {"jobs": recovered, "submissions": submissions}

    @server.get(PREFIX + "/jobs")
    async def list_jobs(request: Request, conversation_id: ConversationId | None = None):
        role, owner = authorize(request, conversation_id=conversation_id)
        return JSONResponse(await recover_jobs(role, owner), headers={"Cache-Control": "no-store"})

    async def analysis_html(job, text):
        return await asyncio.to_thread(render_analysis_html, text, stock_analysis=job.analysis_kind == "stock_analysis")

    async def format_job_state(job, state):
        if job.kind == "analysis":
            if preview := state.get("analysis_preview"):
                state = {**state, "analysis_preview_html": await analysis_html(job, preview)}
            result = state.get("result") or {}
            if text := result.get("analysis"):
                state = {**state, "result": {**result, "analysis_html": await analysis_html(job, text)}}
        return state

    @server.get(PREFIX + "/jobs/{job_id}")
    async def status(request: Request, job_id: str, conversation_id: ConversationId | None = None):
        role, job = owned_job(request, job_id, conversation_id)
        try:
            async with connect_mcp(role) as session:
                state = await call_tool(session, *task_call(job, job_id))
                if job.kind == "backtest":
                    state["kind"] = "backtest"
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(502, "Task status is temporarily unavailable.") from None
        return JSONResponse(await format_job_state(job, state), headers={"Cache-Control": "no-store"})

    async def follow_log(role, task, emit, *, replayable=False):
        arguments = {"task": task}
        if replayable:
            arguments["stream_deltas"] = True
        try:
            async with connect_mcp(role) as session:
                state = await call_tool(session, SCHEDULED_LOG_WATCH, arguments, emit=emit, watch=True)
                if replayable:
                    state = {key: value for key, value in state.items() if key != "cron_log"}
                await emit("complete", state)
        except Exception as exc:
            LOG.warning("Scheduled log watch failed: %s", type(exc).__name__)
            await emit("unavailable", {})

    @server.post(PREFIX + "/scheduled-logs/{task}/watch")
    async def create_scheduled_log_watch(request: Request, task: ScheduledTask):
        role, owner = authorize(request, post=True)
        if role != "admin":
            raise HTTPException(403, "Only super admins can watch scheduled execution logs.")
        if len(scheduled_logs) >= 32:
            raise HTTPException(503, "Too many scheduled logs are being watched.")
        watch_id = uuid4().hex
        key = owner, task, watch_id

        def expire():
            expired = scheduled_logs.pop(key, None)
            if expired:
                expired.task.cancel()

        scheduled_logs[key] = ScheduledLogWatch(lambda emit: follow_log(role, task, emit, replayable=True), expire)
        return JSONResponse({"watch_id": watch_id}, headers={"Cache-Control": "no-store"})

    @server.get(PREFIX + "/scheduled-logs/{task}/events")
    async def scheduled_log_events(request: Request, task: ScheduledTask, watch_id: ConversationId | None = None,
                                   after: Annotated[int, Query(ge=0)] = 0):
        role, owner = authorize(request)
        if role != "admin":
            raise HTTPException(403, "Only super admins can watch scheduled execution logs.")
        subscription = scheduled_logs.get((owner, task, watch_id))

        async def watch(emit):
            if watch_id is None:
                await follow_log(role, task, emit)
                return
            if subscription is None:
                await emit("unavailable", {"error": "The original log watch is no longer available."})
                return
            await subscription.replay(after, emit)

        return stream_events(watch, SCHEDULED_LOG_TERMINAL, session_claims)

    @server.get(PREFIX + "/jobs/{job_id}/events")
    async def events(request: Request, job_id: str, conversation_id: ConversationId | None = None):
        role, job = owned_job(request, job_id, conversation_id)

        async def watch(emit):
            async def forward(event, data):
                if event == "analysis_preview":
                    data = {**data, "html": await analysis_html(job, data["text"])}
                await emit(event, data)

            try:
                async with connect_mcp(role) as session:
                    state = await call_tool(session, *task_call(job, job_id), emit=emit)
                    if state["status"] in ACTIVE:
                        await emit("state", await format_job_state(job, state))
                        state = await call_tool(session, *task_call(job, job_id, watch=True), emit=forward, watch=True)
                    if job.kind == "backtest":
                        state["kind"] = "backtest"
                    if job.kind == "backtest" and state["status"] == "done":
                        await emit("state", {**state, "status": "charting"})
                        charts = [("annual_return", None), *(("kline", symbol) for symbol in state["symbols"])]
                        # MCP's chart worker renders one figure at a time.
                        for kind, symbol in charts:
                            label = f"{symbol} · Candlestick & trades" if symbol else "Backtest · Returns & drawdown"
                            try:
                                args = {"view": "backtest", "run_id": job_id, "kind": kind, "theme": job.theme}
                                if symbol:
                                    args["symbol"] = symbol
                                chart = await call_tool(session, "get_chart", args, emit=emit)
                            except HTTPException:
                                await emit("progress", {"message": f"Could not generate the chart: {label}."})
                            else:
                                await emit("chart", {"tool": "get_chart", "data": chart, "title": label})
                    await emit("complete", await format_job_state(job, state))
            except Exception as exc:
                LOG.warning("Mobile chat watch failed: %s", type(exc).__name__)
                await emit("unavailable", {})

        return stream_events(watch, {"complete", "unavailable"}, session_claims)
