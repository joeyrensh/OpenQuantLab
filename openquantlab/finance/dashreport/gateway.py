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
from typing import Annotated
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
    Clarification, ConversationStore, InstrumentSet, MAX_HISTORY_TURNS, MAX_TIMELINE_ITEMS,
)
from finance.mcp_service.scheduled_runs import ScheduledTask
from finance.utility.app_config import get_feature_int, get_task_limits
from finance.utility.fileinfo import AmbiguousBacktestSymbol, FileInfo
from finance.utility.llm_client import (
    LLMConfigurationError,
    LLMOutputLimitError,
    LLMResponseError,
    classify_llm_failure,
    get_llm_settings,
)
from finance.utility.strategy_query import StrategyQuery, query_field_catalog, validate_query_fields
from finance.utility.task_stream import (
    ANALYSIS_PREVIEW_PREFIX, ANALYSIS_REASONING_PREFIX, ANALYSIS_THINKING_PREFIX,
    CRON_LOG_PREFIX, SCHEDULED_LOG_STATE_PREFIX,
)
from finance.dashreport.planner import (
    ACCOUNT_CONFIRM_PATH, ACCOUNT_WRITE, ACTIVE, ADMIN_READ, ADMIN_WRITE, ANALYSIS, ASSETS, BACKTEST, AccountConfirmation,
    AnalysisPreviewRequest, BacktestPreviewRequest, CHAT_ASSETS, ChatMessage, ClarificationNeeded,
    ChartRenderRequest, Confirmation, ConversationId, CronPreviewRequest, INDUSTRY_DISPLAY_PAGE, INSTRUMENT_LIMIT,
    InstrumentEvidence, JOB_ID, LOG, MATHJAX_ASSETS, MCPServiceError,
    OUTPUT_CONTRACTS, PAGINATED_OUTPUTS, PREFIX, Pending, READ, SCHEDULED_LOG_WATCH,
    TablePageRequest, WRITE, RestoreDataRequest, TABLE_PAGE_ADAPTER, _view_schedule_task, agent_iteration_limit,
    build_system_prompt, conversation_limit, instrument_group_label, planner_observation,
    history_turn_limit, run_tool_round, select_llm_tools, session_idle_limit, setting_paths,
    stock_list_limit, backtest_run_limit, validate_context_list_query,
)
from finance.dashreport import guardrails
from finance.dashreport import chat_status


SCHEDULED_LOG_TERMINAL = {"complete", "unavailable"}

# Chat lifecycle TTLs and ceilings that the gateway applies directly (not per planning round).
# Each reads features.mobile_chat with the former hardcoded value as the fallback, so nothing
# changes unless overridden in llm_config.yaml.
CONFIRMATION_TTL_SECONDS = get_feature_int("mobile_chat", "confirmation_ttl_seconds", 300)
MAX_PENDING_CONFIRMATIONS = get_feature_int("mobile_chat", "max_pending_confirmations", 256)
LOG_WATCH_TTL_SECONDS = get_feature_int("mobile_chat", "log_watch_ttl_seconds", 3600)
LOG_WATCH_BUFFER_EVENTS = get_feature_int("mobile_chat", "log_watch_buffer_events", 512)
LOG_WATCH_BUFFER_CHARACTERS = get_feature_int("mobile_chat", "log_watch_buffer_characters", 512 * 1024)
MAX_CLARIFICATION_ADDITIONS = get_feature_int("mobile_chat", "max_clarification_additions", 4)
TURN_SUMMARY_SNIPPET = get_feature_int("mobile_chat", "turn_summary_snippet", 300, maximum=1500)
STREAM_QUEUE_SIZE = get_feature_int("mobile_chat", "stream_queue_size", 32)
RESTORE_ITEM_CONCURRENCY = get_feature_int(
    "mobile_chat", "restore_item_concurrency", 4, maximum=24,
)
MCP_CONNECT_TIMEOUT_SECONDS = get_feature_int("mobile_chat", "mcp_connect_timeout_seconds", 5)
MCP_WRITE_TIMEOUT_SECONDS = get_feature_int("mobile_chat", "mcp_write_timeout_seconds", 10)
MCP_POOL_TIMEOUT_SECONDS = get_feature_int("mobile_chat", "mcp_pool_timeout_seconds", 5)
MCP_INITIALIZE_TIMEOUT_SECONDS = get_feature_int("mobile_chat", "mcp_initialize_timeout_seconds", 10)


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
        self.expiry = asyncio.get_running_loop().call_later(LOG_WATCH_TTL_SECONDS, expire)

    async def emit(self, event, data):
        if event not in {"state", "cron_log", *SCHEDULED_LOG_TERMINAL}:
            return
        self.cursor += 1
        size = len(data.get("text", ""))
        self.events.append((self.cursor, event, data, size))
        self.characters += size
        while len(self.events) > LOG_WATCH_BUFFER_EVENTS or self.characters > LOG_WATCH_BUFFER_CHARACTERS:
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
                self.expiry = asyncio.get_running_loop().call_later(LOG_WATCH_TTL_SECONDS, self.expire)


_TOOL_ERROR_PREFIX = re.compile(r"^(?:Error executing tool [A-Za-z0-9_]+:\s*)+")


def readable_tool_error(message):
    """Keep the reason an MCP refusal carried, drop the kernel's framing.

    The wrapper repeats "Error executing tool <name>:" once per nested call, which
    buries the sentence the reader needs — "This account already has 2 task(s)
    running (limit 2, shared with backtests); retry when one finishes".
    """
    text = str(message or "").strip()
    while True:
        stripped = _TOOL_ERROR_PREFIX.sub("", text).strip()
        if stripped == text:
            return text
        text = stripped


@asynccontextmanager
async def connect_mcp(role, account=None):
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
        headers = {"Authorization": f"Bearer {token.strip()}"}
        if account:
            # A token names a whole role, so without this MCP groups every user of
            # that role under one owner and they can read each other's tasks. The
            # claim is safe to make here because the endpoint is checked above to be
            # private loopback, and MCP only honors the header for such requests.
            headers["X-OpenQuant-Account"] = str(account)[:64]
        async with httpx2.AsyncClient(
            headers=headers,
            timeout=httpx2.Timeout(None, connect=MCP_CONNECT_TIMEOUT_SECONDS, write=MCP_WRITE_TIMEOUT_SECONDS,
                                   pool=MCP_POOL_TIMEOUT_SECONDS),
            trust_env=False,
        ) as http_client:
            async with streamable_http_client(endpoint, http_client=http_client) as (incoming, outgoing):
                async with ClientSession(incoming, outgoing) as session:
                    async with asyncio.timeout(MCP_INITIALIZE_TIMEOUT_SECONDS):
                        await session.initialize()
                    try:
                        yield session
                    except Exception as exc:
                        # Keep application errors outside the MCP task group's ExceptionGroup.
                        rejection = exc
    except MCPServiceError:
        raise
    except ValueError as exc:
        # The loopback guard above: a deployment mistake, never worth retrying.
        LOG.error("MCP endpoint rejected: %s", exc)
        raise MCPServiceError(str(exc)) from exc
    except FileNotFoundError as exc:
        LOG.error("MCP token is not installed: %s", getattr(exc, "filename", None) or exc)
        raise MCPServiceError(
            "The MCP access token is not installed on this server (check /etc/openquantlab-mcp)."
        ) from exc
    except (httpx2.TransportError, OSError) as exc:
        LOG.warning("MCP is unreachable: %s", type(exc).__name__)
        raise MCPServiceError("The MCP service is not answering on its private loopback port.") from exc
    except Exception as exc:
        LOG.warning("MCP session failed: %s: %s", type(exc).__name__, str(exc)[:200])
        raise MCPServiceError("Could not complete the MCP session.") from exc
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
            if message.startswith(ANALYSIS_THINKING_PREFIX):
                await emit("analysis_thinking", {"text": message.removeprefix(ANALYSIS_THINKING_PREFIX)})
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
            LOG.warning("MCP tool call exception name=%s args=%r", name, arguments, exc_info=exc)
            raise MCPServiceError(f"MCP tool call failed for {name}.") from exc
        if result.is_error or not isinstance(result.structured_content, dict):
            message = next((item.text for item in result.content if item.type == "text"), "")
            raise HTTPException(
                422, readable_tool_error(message)[:350] or "The MCP tool could not complete this request.",
            )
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
        queue = asyncio.Queue(maxsize=STREAM_QUEUE_SIZE)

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


# Arguments that only choose which slice of the same result to show. A model paging by hand
# varies these and nothing else, so cards differing only here are the very same table.
_PAGINATION_ARGS = ("offset", "limit")


def _table_signature(tool, args: dict) -> str:
    """Identity of a paginated table, ignoring the slice being displayed."""
    return json.dumps(
        {"tool": tool,
         "args": {key: value for key, value in args.items() if key not in _PAGINATION_ARGS}},
        sort_keys=True, default=str)


def _page_coverage(args: dict) -> tuple[int, int]:
    """Rank pages so the widest wins, then the earliest, as the card to keep."""
    def whole(key: str) -> int:
        try:
            return int(args.get(key, INDUSTRY_DISPLAY_PAGE))
        except (TypeError, ValueError):
            return INDUSTRY_DISPLAY_PAGE
    return (max(whole("limit"), 1), -max(whole("offset"), 0))


def merge_table_card(timeline_items: list, table_cards: dict, card: dict) -> None:
    """Append ``card`` unless an equivalent table card is already shown.

    Cards are equivalent when the tool and every non-pagination argument match. Stacking one
    table per page makes the answer unreadable, and the client pages a card itself, so the
    widest page is kept. Rows still reach the model as data; only presentation is deduped.
    """
    page_args = card.get("args") or {}
    signature = _table_signature(card.get("tool"), page_args)
    if signature in table_cards:
        slot = table_cards[signature]
        shown = timeline_items[slot].get("args") or {}
        if _page_coverage(page_args) >= _page_coverage(shown):
            timeline_items[slot] = card
        return
    table_cards[signature] = len(timeline_items)
    timeline_items.append(card)


def collapse_repeated_tables(outputs: list) -> list:
    """Return ``outputs`` with extra pages of an already-shown table dropped.

    ``merge_table_card`` only dedupes the persisted timeline, so a hand-paged model still
    rendered one card per page in the live response. This applies the same rule to what the
    client draws. Nothing is hidden from the model: each call's rows were already sent back
    as that round's tool observation, before this filtering.
    """
    kept: list = []
    slots: dict[str, int] = {}
    for out in outputs:
        page_args = out.get("pagination")
        if not page_args:
            kept.append(out)
            continue
        signature = _table_signature(out.get("tool"), page_args)
        slot = slots.get(signature)
        if slot is None:
            slots[signature] = len(kept)
            kept.append(out)

        elif _page_coverage(page_args) >= _page_coverage(kept[slot].get("pagination") or {}):
            kept[slot] = out
    return kept



def register_mobile_chat(server, session_claims):
    # The signed-in account owns its previews, tasks, context and caches, so a
    # second browser, device or tab of the same account continues the same work.
    pending: dict[str, Pending] = {}
    scheduled_logs = {}
    state = ChatState()
    # Planning is the memory-heavy stage: each slot holds a model conversation plus
    # the tool payloads it collects. The ceiling comes from the same shared ``tasks``
    # section as the account and job limits, so one file governs every entry point.
    planner_slots = asyncio.Semaphore(get_task_limits()["planner_slots"])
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
        # Tasks, quota, context and caches belong to the account rather than to a
        # browser, device or tab. ``conversation_id`` stays in the signature because
        # clients still send it, but it no longer partitions ownership.
        account = claims.get("user_id")
        if not account:
            raise HTTPException(401, "Sign in to continue.")
        return role, str(account)

    def tracked_job(role, owner, job_id):
        job = state.job(owner, job_id) if isinstance(job_id, str) and JOB_ID.fullmatch(job_id) else None
        if not job:
            raise HTTPException(404, "This task was not found for this account.")
        if job.kind != "backtest" and role != "admin":
            raise HTTPException(403, "Only super admins can view this task.")
        return job

    def backtest_in_conversation(owner, run_id):
        job = state.job(owner, run_id) if run_id else None
        return bool(job and job.kind == "backtest")

    def owned_job(request, job_id, conversation_id):
        role, owner = authorize(request, conversation_id=conversation_id)
        return role, owner, tracked_job(role, owner, job_id)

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

    async def preview(call, action, arguments, role, owner, *, message, conversation=None):
        return await guardrails.prepare_write_preview(
            call, action, arguments, role, owner, tracked_job, backtest_in_conversation,
            preview_cron, message=message, conversation=conversation,
        )

    @server.get(PREFIX)
    async def page(request: Request):
        require_https(request)
        document = (ASSETS / "index.html").read_text(encoding="utf-8")
        for filename, asset in CHAT_ASSETS.items():
            url = f"{PREFIX}/static/{filename}"
            version = sha256(asset.read_bytes()).hexdigest()[:16]
            document = document.replace(f'"{url}"', f'"{url}?v={version}"')
        # Inject the configured status language + progress copy so chat.js renders the
        # whole progress chrome in one language (default en) without an extra request.
        document = document.replace(
            '"__CHAT_STATUS__"',
            json.dumps(chat_status.frontend_payload(), ensure_ascii=False),
        )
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

    def pending_for(owner, stored=None):
        item = pending.get(owner)
        if item:
            if item.expires > monotonic():
                return item
            pending.pop(owner, None)
        # A card belongs to the account rather than to this process, so it is also read
        # back from the account state: after a Dash restart, or from another device, the
        # same preview is still awaiting confirmation. from_state drops an expired or
        # malformed copy, which then simply ages out with the row.
        if stored is None:
            stored = state.load_conversation(owner, None) or {}
        restored = Pending.from_state(stored.get("confirmation"))
        if restored is not None:
            pending[owner] = restored
        return restored

    def remember_pending(owner, item, conversation):
        """Publish a preview card in this process and in the account's stored state."""
        pending[owner] = item
        conversation.confirmation = item.as_state()
        return item

    def clear_pending(owner, conversation=None):
        """Forget a card here and in the stored account state."""
        pending.pop(owner, None)
        target = conversation if conversation is not None else conversations.get(owner, None)
        target.confirmation = None
        conversations.flush_current()

    @server.get(PREFIX + "/conversation")
    async def restore_conversation(request: Request, conversation_id: ConversationId):
        role, owner = authorize(request, conversation_id=conversation_id)
        stored = state.load_conversation(owner, None) or {}
        item = pending_for(owner, stored)
        preview = {}
        if item and (role == "admin" or item.name not in ADMIN_WRITE):
            preview["confirmation"] = item.confirmation()
        # A second device has its own browser storage, so also hand back the rounds this
        # account left with the server. They are the kept summaries (6 rounds, reply
        # truncated), which is enough to read the conversation again on another machine.
        preview["turns"] = [
            {"user": str(turn.get("user", ""))[:1500], "assistant": str(turn.get("assistant", ""))[:600]}
            for turn in (stored.get("turns") or [])[-6:]
            if isinstance(turn, dict) and isinstance(turn.get("user"), str)
            and isinstance(turn.get("assistant"), str)
        ]
        preview["entries"] = await restore_entries(role, owner, stored)
        return JSONResponse(preview, headers={"Cache-Control": "no-store"})

    async def restore_entries(role, owner, stored):
        """One wall-clock-ordered display history for the account.

        Round entries (question, reply summary and chart/table re-request references) come
        from the stored conversation; task and receipt entries come from live state so the
        other device sees their real submission order and current status. Sorting on the
        shared wall-clock ``at`` is what makes a second machine reproduce the exact sequence
        the first one showed, without shipping any expiring chart payload or table body.
        """
        history_limit = MAX_HISTORY_TURNS
        try:
            history_limit = history_turn_limit(await asyncio.to_thread(get_llm_settings, "mobile_chat"))
        except Exception as exc:  # misconfigured or offline LLM settings must not hide history
            LOG.warning("Chat history limit unavailable: %s", type(exc).__name__)
        entries = []
        for event in (stored.get("timeline") or [])[-history_limit:]:
            if not isinstance(event, dict) or event.get("kind") != "qa":
                continue
            items = [dict(item) for item in (event.get("items") or []) if isinstance(item, dict)]
            entries.append({
                "at": event.get("at", 0.0), "seq": event.get("seq", 0), "kind": "qa",
                "user": str(event.get("user", ""))[:1500],
                "assistant": str(event.get("assistant", ""))[:600],
                "items": items[:MAX_TIMELINE_ITEMS],
            })
        restored = await recover_jobs(role, owner)
        for job in restored["jobs"]:
            entries.append({**job, "at": job.get("created_at") or 0.0, "seq": 0,
                            "kind": "task", "task_kind": job.get("kind")})
        for submission in restored["submissions"]:
            entries.append({**submission, "at": submission.get("created_at") or 0.0,
                            "seq": 0, "kind": "submission"})
        entries.sort(key=lambda entry: (entry["at"], entry["seq"]))
        return entries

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
        role, owner = authorize(request, post=True)
        arguments = page.model_dump(exclude={"tool"})
        try:
            async with connect_mcp(role, owner) as session:
                return await call_tool(session, page.tool, arguments)
        except HTTPException:
            raise
        except Exception as exc:
            LOG.warning("Mobile chat table page failed: %s", type(exc).__name__)
            raise HTTPException(502, "Could not load this page. Try again.") from None

    @server.post(PREFIX + "/charts")
    async def render_chart(request: Request, chart: ChartRenderRequest):
        # Re-render a previously shown chart from its stable arguments, so a second device
        # rebuilds its own short-lived view instead of replaying an expired artifact link.
        role, owner = authorize(request, post=True)
        arguments = chart.model_dump(exclude_none=True)
        if chart.view == "backtest":
            if not chart.run_id or tracked_job(role, owner, chart.run_id).kind != "backtest":
                raise HTTPException(422, "Choose a backtest from this session.")
        try:
            async with connect_mcp(role, owner) as session:
                return await call_tool(session, "get_chart", arguments)
        except HTTPException:
            raise
        except Exception as exc:
            LOG.warning("Mobile chat chart re-render failed: %s", type(exc).__name__)
            raise HTTPException(502, "Could not load this chart. Try again.") from None

    @server.post(PREFIX + "/conversation/data")
    async def restore_data(request: Request, body: RestoreDataRequest):
        # Rebuild one restored round's tables/charts inside a SINGLE MCP session, so a page
        # refresh costs one request + one connection per requested round instead of one per
        # item. Each item is validated exactly like the standalone /table-page and /charts
        # routes; a stale or invalid reference fails only that item, never the whole round.
        role, owner = authorize(request, post=True)

        async def restore_item(session, semaphore, index, item):
            async with semaphore:
                kind = item.get("type")
                try:
                    if kind == "chart":
                        chart = ChartRenderRequest(**{key: item[key] for key in
                            ("view", "kind", "run_id", "symbol", "days", "theme") if key in item})
                        if chart.view == "backtest" and (
                            not chart.run_id or tracked_job(role, owner, chart.run_id).kind != "backtest"):
                            raise HTTPException(422, "Choose a backtest from this session.")
                        data = await call_tool(session, "get_chart", chart.model_dump(exclude_none=True))
                        return {"index": index, "ok": True, "tool": "get_chart", "data": data}
                    if kind == "table":
                        page = TABLE_PAGE_ADAPTER.validate_python(
                            {**(item.get("args") or {}), "tool": item.get("tool")})
                        data = await call_tool(session, page.tool, page.model_dump(exclude={"tool"}))
                        return {"index": index, "ok": True, "tool": page.tool, "data": data}
                    return {"index": index, "ok": False, "error": "unknown item type"}
                except HTTPException as exc:
                    return {"index": index, "ok": False, "error": str(exc.detail)}
                except Exception as exc:
                    LOG.warning("Chat restore item failed: %s", type(exc).__name__)
                    return {"index": index, "ok": False, "error": type(exc).__name__}

        async with connect_mcp(role, owner) as session:
            semaphore = asyncio.Semaphore(RESTORE_ITEM_CONCURRENCY)
            results = await asyncio.gather(*(
                restore_item(session, semaphore, index, item)
                for index, item in enumerate(body.items)
            ))
        return JSONResponse({"results": results}, headers={"Cache-Control": "no-store"})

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
            text = message.text.strip()
            chinese = bool(re.search(r"[㐀-鿿]", text))
            try:
                llm_settings = await asyncio.to_thread(get_llm_settings, "mobile_chat")
            except LLMConfigurationError as exc:
                # Opening the chat or signing in never depends on the model; only this
                # reply fails, and it names the setting the operator has to fix.
                LOG.error("Mobile chat LLM settings are unusable: %s", exc)
                raise HTTPException(
                    503, f"模型服务在本机尚未配置可用：{exc}" if chinese else
                    f"The model service is not configured on this server: {exc}",
                ) from None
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
                max_history_turns = history_turn_limit(llm_settings)
                max_backtest_runs = backtest_run_limit(llm_settings)
            except ValueError as exc:
                LOG.error("%s", exc)
                raise HTTPException(503, "The Strategy Assistant conversation retention settings are misconfigured.") from None
            if emit:
                await emit("stage", {"message": chat_status.stage("connecting")})
            async with connect_mcp(role, owner) as session:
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
                mcp_tools = [
                    {"name": tool.name, "description": tool.description, "schema": tool.input_schema}
                    for tool in listed.tools if tool.name in allowed
                ]
                offered = {tool["name"] for tool in mcp_tools}
                llm_tools = select_llm_tools(mcp_tools)
                catalog = await call("list_views") if "list_views" in offered else None
                analysis_presets = []
                if "list_analysis_presets" in offered:
                    analysis_presets = [
                        {
                            "number": idx,
                            "value": item["value"],
                            "label": item["label"],
                            "requires_symbol": item.get("requires_symbol", False),
                        }
                        for idx, item in enumerate((await call("list_analysis_presets"))["presets"], 1)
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
                conversation = conversations.get(
                    owner, None, max_stock_lists=max_stock_lists,
                    session_idle_seconds=session_idle_seconds, max_conversations=max_conversations,
                    max_history_turns=max_history_turns, max_backtest_runs=max_backtest_runs,
                )
                pending_clarification = conversation.clarification
                pending_action = pending_for(owner)
                last_backtest_id = message.last_backtest_id if backtest_in_conversation(owner, message.last_backtest_id) else None
                last_scheduled_task = message.last_scheduled_task or _view_schedule_task(message.last_scheduled_market)

                instrument_evidence = InstrumentEvidence()
                industry_groups = []
                collected_outputs = []
                collected_watches = []
                collected_scheduled_watches = []
                streamed_charts = False
                seen_read_keys = set()
                # Compact, wall-clock display references for this user turn: charts and
                # tables the other device must re-request by argument, never by payload.
                timeline_items = []
                # tool+args (ignoring offset) -> index in timeline_items, so a model that
                # pages by hand still yields exactly one table card for the user.
                table_cards: dict[str, int] = {}

                def clarify(reply):
                    fallback = ("请补充你要查询的内容、页面或执行目标。" if chinese else
                                "Specify the information, page, or action you want.")
                    question = reply.strip()[:600] or fallback
                    if pending_clarification and len(pending_clarification.additions) < MAX_CLARIFICATION_ADDITIONS:
                        conversation.clarification = Clarification(
                            pending_clarification.request, question,
                            additions=(*pending_clarification.additions, text),
                        )
                    else:
                        conversation.clarification = Clarification(text, question)
                    conversation.record_turn(text, f"[Asked clarification] {question}")
                    return {"reply": question, "clarification": True,
                            **instrument_evidence.response_fields()}

                async def execute_read_call(tool_call, round_evidence):
                    nonlocal streamed_charts
                    name = tool_call.name
                    arguments = {k: v for k, v in (tool_call.arguments or {}).items() if v is not None}

                    if name == "get_session_status":
                        status_res = await session_status(role, owner)
                        collected_outputs.extend(status_res["results"])
                        return status_res["results"][0]["data"]

                    if name == "list_saved_stock_lists":
                        groups = conversation.instrument_groups()
                        conversation.listed_group_ids = tuple(group.id for group in groups)
                        items = [
                            {
                                "group_number": idx,
                                "artifact_id": group.id,
                                "label": instrument_group_label(group, catalog, chinese),
                            }
                            for idx, group in enumerate(groups, 1)
                        ]
                        return {"count": len(items), "groups": items}

                    if name == SCHEDULED_LOG_WATCH:
                        task = arguments.get("task")
                        if not task:
                            raise ClarificationNeeded(
                                "要查看哪个调度任务的日志？" if chinese else "Which scheduled task log should I watch?"
                            )
                        watch_arg = {"task": task}
                        if watch_arg not in collected_scheduled_watches:
                            collected_scheduled_watches.append(watch_arg)
                        return {"status": "subscribed", "task": task}

                    if name in {"get_backtest", "watch_backtest", "get_job", "watch_job"}:
                        is_bt = name in {"get_backtest", "watch_backtest"}
                        job_id = arguments.get("run_id" if is_bt else "job_id")
                        job = tracked_job(role, owner, job_id)
                        if is_bt != (job.kind == "backtest"):
                            raise HTTPException(422, "This tool does not support the selected task type.")
                        if name.startswith("watch_"):
                            if job_id not in collected_watches:
                                collected_watches.append(job_id)
                            return {"status": "watching", "job_id": job_id}

                    if name in {"get_chart", "get_backtest_chart"}:
                        if name == "get_backtest_chart":
                            arguments = {**arguments, "view": "backtest"}
                        view_arg = arguments.get("view")
                        if view_arg == "backtest":
                            run_id = arguments.get("run_id")
                            if not run_id:
                                raise ClarificationNeeded(
                                    "请先在对话中运行回测并提供回测 ID。" if chinese else "Submit a backtest in this chat first."
                                )
                            if tracked_job(role, owner, run_id).kind != "backtest":
                                raise HTTPException(422, "Choose a backtest from this session.")
                        elif catalog:
                            chosen_view = next((entry for entry in catalog["views"] if entry["view"] == view_arg), None)
                            if not chosen_view or arguments.get("kind", "annual_return") not in chosen_view["charts"]:
                                raise ClarificationNeeded(
                                    "该页面不支持此图表类型，请使用 list_views 查看可用图表。"
                                    if chinese else "That chart is unavailable on this page; check list_views for available charts."
                                )
                        arguments["theme"] = message.theme
                        try:
                            data = await call("get_chart", arguments)
                        except HTTPException:
                            failed = {"tool": "chart_error", "data": {"view": arguments.get("view"), "kind": arguments.get("kind")}}
                            collected_outputs.append(failed)
                            return failed["data"]
                        chart_item = {"tool": "get_chart", "data": data}
                        timeline_items.append({
                            "tool": "get_chart", "type": "chart",
                            "title": chart_item["data"].get("title", "") if isinstance(data, dict) else "",
                            "view": arguments.get("view"), "kind": arguments.get("kind"),
                            "run_id": arguments.get("run_id"), "symbol": arguments.get("symbol"),
                            "days": arguments.get("days"),
                        })
                        if emit:
                            await emit("chart", chart_item)
                            streamed_charts = True
                        else:
                            collected_outputs.append(chart_item)
                        return {"view": data.get("view"), "kind": data.get("kind"), "rendered": True}

                    if name == "query_strategy_data":
                        artifact_id = arguments.pop("artifact_id", None)
                        raw_query = arguments.get("query")
                        if not isinstance(raw_query, dict):
                            raise ValueError("query must be a StrategyQuery object with view and steps.")
                        if artifact_id:
                            artifact = guardrails.resolve_conversation_artifact(conversation, artifact_id, chinese=chinese)
                            LOG.debug(
                                "query_strategy_data artifact_id=%s kind=%s ref_type=%s has_query=%s raw_steps=%r",
                                artifact_id,
                                getattr(artifact, "kind", None),
                                type(getattr(artifact, "reference", None)).__name__,
                                hasattr(getattr(artifact, "reference", None), "query"),
                                raw_query.get("steps"),
                            )
                            if artifact.kind != "query_result":
                                raise ValueError(f"Artifact {artifact_id} is not a filterable table query_result.")
                            base_query = artifact.reference.query
                            extra_steps = raw_query.get("steps") or []
                            if not isinstance(extra_steps, list):
                                raise ValueError("query.steps must be a list.")
                            LOG.info(
                                "query_strategy_data merge artifact_id=%s view=%s base_steps=%d extra_steps=%r",
                                artifact_id,
                                base_query.view,
                                len(base_query.steps),
                                extra_steps,
                            )
                            try:
                                parsed_extra = list(StrategyQuery.model_validate({
                                    "view": base_query.view,
                                    "steps": extra_steps,
                                }).steps)
                            except ValidationError as exc:
                                LOG.warning(
                                    "query_strategy_data extra_steps invalid artifact_id=%s extra_steps=%r err=%s",
                                    artifact_id,
                                    extra_steps,
                                    exc,
                                )
                                raise ValueError(f"Invalid extra query steps: {exc}") from exc

                            base_source = base_query.steps[0] if base_query.steps else None
                            if parsed_extra and getattr(parsed_extra[0], "op", None) == "table":
                                extra_source = parsed_extra[0]
                                same_source = (
                                    base_source is not None
                                    and getattr(base_source, "op", None) == "table"
                                    and getattr(extra_source, "table", None) == getattr(base_source, "table", None)
                                    and getattr(extra_source, "view", None) in (None, base_query.view)
                                )
                                if not same_source:
                                    raise ValueError(
                                        "When referencing artifact_id, omit table steps or keep the same source table."
                                    )
                                LOG.info(
                                    "query_strategy_data stripped duplicate TableStep artifact_id=%s table=%s",
                                    artifact_id,
                                    getattr(extra_source, "table", None),
                                )
                                parsed_extra = parsed_extra[1:]

                            merged = base_query.model_copy(update={"steps": [*base_query.steps, *parsed_extra]})
                            try:
                                validated_query = validate_context_list_query(merged, base_query.view)
                            except Exception as exc:
                                LOG.warning(
                                    "validate_context_list_query failed artifact_id=%s merged_types=%r",
                                    artifact_id,
                                    [type(s).__name__ for s in merged.steps],
                                    exc_info=exc,
                                )
                                raise
                        else:
                            validated_query = StrategyQuery.model_validate(raw_query)
                            fields = (catalog or {}).get("query_fields") or query_field_catalog()
                            validated_query = validate_query_fields(validated_query, fields, require_ratio_units=True)
                        arguments["query"] = validated_query.model_dump(mode="json")

                    row_number = arguments.get("row_number") if name == "query_table" else None
                    paginated = name in PAGINATED_OUTPUTS
                    if paginated and row_number is None:
                        arguments.setdefault("limit", 10)

                    if name == "search_instruments":
                        round_evidence.searches[(arguments.get("market"), arguments.get("query"))] = None

                    data = await call(name, arguments)

                    if name == "get_backtest":
                        conversation.remember_backtest_run(data)
                    elif name == "list_industries":
                        key = (arguments["market"], arguments.get("source", "local"))
                        conversation.industry_catalogs[key] = data
                    elif name == "get_industry_constituents":
                        industry_groups.append(data)
                        if len(data.get("rows") or ()) > INDUSTRY_DISPLAY_PAGE:
                            data = {
                                **data,
                                "rows": data["rows"][:INDUSTRY_DISPLAY_PAGE],
                                "next_offset": INDUSTRY_DISPLAY_PAGE,
                            }

                    round_evidence.add_result(name, arguments, data)
                    output = {"tool": name, "data": data}
                    if paginated and row_number is None:
                        page_args = {**arguments}
                        if name == "get_industry_constituents":
                            page_args["limit"] = INDUSTRY_DISPLAY_PAGE
                        output["pagination"] = page_args
                        # The same arguments the client later posts to /table-page, so the
                        # round's table can be re-requested verbatim on another device.
                        card = {
                            "tool": name, "type": "table",
                            "title": data.get("title", "") if isinstance(data, dict) else "",
                            "args": page_args,
                        }
                        merge_table_card(timeline_items, table_cards, card)

                    remember_query = None
                    scope_data = data
                    if name == "query_strategy_data":
                        remember_query = StrategyQuery.model_validate(arguments["query"])
                    elif name == "query_table" and arguments.get("table", "detail") in {"detail", "detail_short", "cn_etf"}:
                        tbl = arguments.get("table", "detail")
                        filters = [
                            {"op": "filter", "field": field, "operator": operator, "value": arguments[key]}
                            for key, field, operator in (("symbol", "SYMBOL", "eq"), ("industry", "IND", "contains"))
                            if arguments.get(key)
                        ]
                        if row_number is not None:
                            rows = data.get("rows") or []
                            if data.get("offset") == row_number - 1 and len(rows) == 1 and rows[0].get("SYMBOL"):
                                filters = [{"op": "filter", "field": "SYMBOL", "operator": "eq", "value": rows[0]["SYMBOL"]}]
                                scope_data = {**data, "total": 1, "offset": 0, "next_offset": None}
                            else:
                                filters = []
                        if filters:
                            remember_query = StrategyQuery(view=arguments["view"], steps=[
                                {"op": "table", "table": tbl, "view": None}, *filters,
                            ])
                        elif row_number is None:
                            remember_query = StrategyQuery(view=arguments["view"], steps=[
                                {"op": "table", "table": tbl, "view": None},
                            ])
                    if remember_query:
                        with suppress(ValueError):
                            remember_query = validate_context_list_query(remember_query, remember_query.view)
                            if reference := conversation.remember(remember_query, scope_data):
                                output["result_ref"] = reference.id

                    if name != "list_industries":
                        collected_outputs.append(output)
                    return planner_observation(output)["data"]

                def build_runtime_context():
                    return {
                        "active_strategy_view": message.strategy_view,
                        "last_instrument": (
                            message.last_instrument.model_dump()
                            if message.last_instrument and not message.last_instrument_ambiguous else None
                        ),
                        "last_backtest_id": last_backtest_id,
                        "last_scheduled_task": last_scheduled_task,
                        "pending_confirmation": pending_action.name if pending_action else None,
                        "pending_clarification": pending_clarification.prompt_fields() if pending_clarification else None,
                        "recent_jobs": recent,
                        "analysis_presets": analysis_presets,
                        "writable_setting_paths": paths,
                        "schedule_settings": schedules,
                        "views": (catalog or {}).get("views"),
                        "query_fields": (catalog or {}).get("query_fields"),
                        "artifacts": [item.prompt_fields() for item in conversation.artifacts()],
                    }

                chat_messages = [{"role": "system", "content": build_system_prompt(build_runtime_context())}]
                if conversation.turns:
                    for past in conversation.turns[-6:]:
                        chat_messages.append({"role": "user", "content": past["user"]})
                        chat_messages.append({"role": "assistant", "content": past["assistant"]})
                elif message.history:
                    # Pair legacy client-only history entries with explicit completion markers
                    # so the model never mistakes earlier turns for unexecuted requests.
                    priors = [p[:1500] for p in message.history[-6:] if p and p.strip()]
                    for idx, prior in enumerate(priors):
                        chat_messages.append({"role": "user", "content": prior})
                        is_last = idx == len(priors) - 1
                        assistant_note = (
                            message.last_clarification[:600]
                            if is_last and message.last_clarification
                            else "[Completed in an earlier turn; do not re-run.]"
                        )
                        chat_messages.append({"role": "assistant", "content": assistant_note})
                chat_messages.append({"role": "user", "content": text})
                executed_tool_names = []

                for remaining in range(iterations, 0, -1):
                    round_number = iterations - remaining + 1
                    if emit:
                        # Progress chrome uses the configured status language, and drops the
                        # misleading "of {iterations}" ceiling (runs often finish sooner).
                        stage = (chat_status.stage("planning_first") if round_number == 1
                                 else chat_status.stage("planning_next", n=round_number))
                        await emit("stage", {"message": stage})
                    chat_messages[0]["content"] = build_system_prompt(build_runtime_context())

                    async with planner_slots:
                        turn = await run_tool_round(
                            emit, round_number, chinese, chat_messages, llm_tools,
                            settings=llm_settings, status_lang=chat_status.STATUS_LANGUAGE,
                        )

                    if not turn.tool_calls:
                        reply = (turn.text or "").strip()[:600]
                        has_results = bool(
                            collected_outputs or collected_watches or collected_scheduled_watches or streamed_charts
                        )
                        if not has_results and reply.endswith(("?", "？")):
                            return clarify(reply)

                        # 1. 拦截无真实 confirmation 载荷时的“假确认卡”话术
                        fake_confirm_markers = (
                            "确认下方卡片",
                            "点击 **Confirm**",
                            "点击 Confirm",
                            "Prepared confirmation card",
                        )
                        if any(marker in reply for marker in fake_confirm_markers):
                            LOG.warning(
                                "Blocked fake confirmation text without confirmation payload: %r",
                                reply[:200],
                            )
                            reply = (
                                "当前尚未生成可确认的回测卡片，请明确指定要回测的标的或范围后再试。"
                                if chinese
                                else "No confirmation card was generated yet; specify the target symbols or range to retry."
                            )

                        # 2. Collapse extra pages of the same table into the one card shown.
                        deduped_outputs = collapse_repeated_tables(collected_outputs)


                        conversation.clarification = None
                        if industry_groups and not reply:
                            count = sum(len(g.get("rows") or ()) for g in industry_groups)
                            reply = f"已查到 {count} 只成分股。" if chinese else f"Found {count} constituents."
                        tools_tag = f"[Completed tools: {', '.join(executed_tool_names)}] " if executed_tool_names else ""
                        conversation.record_turn(text, f"{tools_tag}{reply or 'Displayed requested results.'}",
                                                 items=timeline_items)
                        return {
                            "reply": reply,
                            "results": deduped_outputs,
                            "watches": collected_watches,
                            "scheduled_watches": collected_scheduled_watches,
                            "streamed_charts": streamed_charts,
                            "has_observations": round_number > 1,
                            **instrument_evidence.response_fields(),
                        }

                    try:
                        guardrails.enforce_tool_access(turn.tool_calls, role, allowed, offered)
                    except ClarificationNeeded as exc:
                        if remaining > 1:
                            chat_messages.append({"role": "assistant", "content": turn.text, "tool_calls": turn.tool_calls})
                            for tc in turn.tool_calls:
                                chat_messages.append({"role": "tool", "tool_call_id": tc.id, "content": {"error": str(exc)}})
                            continue
                        return clarify(str(exc))

                    writes = guardrails.write_actions(turn.tool_calls, WRITE)
                    reads = [tc for tc in turn.tool_calls if tc.name not in WRITE]

                    if writes and not reads:
                        if guardrails.confirmation_requires_single_action(writes):
                            if remaining > 1:
                                chat_messages.append({"role": "assistant", "content": turn.text, "tool_calls": turn.tool_calls})
                                for tc in turn.tool_calls:
                                    chat_messages.append({
                                        "role": "tool",
                                        "tool_call_id": tc.id,
                                        "content": {"error": "Emit only one write/confirmation tool per turn, or ask the user which action to prepare first."},
                                    })
                                continue
                            return clarify(
                                "一次只能准备一项需要确认的操作，请说明希望先执行哪一项？"
                                if chinese else "Only one confirmation can be prepared at a time. Which action should I prepare first?"
                            )

                        write_call = writes[0]
                        raw_args = dict(write_call.arguments or {})
                        if write_call.name == "run_cron_task" and raw_args.pop("dry_run", False) is True:
                            data, _ = await preview_cron(call, raw_args)
                            conversation.clarification = None
                            conversation.record_turn(text, f"[Previewed cron task {raw_args.get('name')}] {turn.text[:TURN_SUMMARY_SNIPPET]}")
                            return {"reply": turn.text[:600], "results": [*collected_outputs, {"tool": "cron_preview", "data": data}]}

                        try:
                            canonical_action, card_data, normalized_args = await preview(
                                call, write_call.name, raw_args, role, owner,
                                message=message, conversation=conversation,
                            )
                        except ClarificationNeeded as exc:
                            if remaining > 1:
                                chat_messages.append({"role": "assistant", "content": turn.text, "tool_calls": turn.tool_calls})
                                chat_messages.append({
                                    "role": "tool",
                                    "tool_call_id": write_call.id,
                                    "content": {"error": str(exc), "hint": "Fix the arguments using conversation context or ask the user a concise clarification question."},
                                })
                                continue
                            return clarify(str(exc))
                        except AmbiguousBacktestSymbol as exc:
                            return {
                                "selection": {
                                    "term": exc.term,
                                    "request": message.text,
                                    "matches": exc.matches,
                                    "analysis": canonical_action == ANALYSIS,
                                }
                            }

                        if canonical_action == ANALYSIS and not raw_args.get("artifact_id"):
                            saved_symbols = normalized_args.get("symbols") or (
                                [normalized_args["symbol"]] if isinstance(normalized_args.get("symbol"), str) else []
                            )
                            raw_terms = (
                                [raw_args["symbol"]] if isinstance(raw_args.get("symbol"), str)
                                else list(raw_args.get("symbols") or saved_symbols)
                            )
                            mkt = (normalized_args.get("view") or "").split("_", 1)[0]
                            if raw_terms and saved_symbols and mkt in {"cn", "us"}:
                                conversation.remember_instrument_set(InstrumentSet(
                                    mkt, tuple(raw_terms), tuple(saved_symbols),
                                    industry_source=card_data.get("industry_source"),
                                ))
                        elif canonical_action == BACKTEST and normalized_args.get("market") in {"cn", "us"} and normalized_args.get("symbols"):
                            saved_symbols = tuple(normalized_args["symbols"])
                            conversation.remember_instrument_set(InstrumentSet(
                                normalized_args["market"], saved_symbols, saved_symbols,
                                industry_source=card_data.get("industry_source"),
                            ))

                        now = monotonic()
                        for key in list(pending):
                            if pending[key].expires <= now:
                                pending.pop(key)
                        if len(pending) >= MAX_PENDING_CONFIRMATIONS and owner not in pending:
                            raise HTTPException(429, "Too many actions are awaiting confirmation. Try again in a moment.")
                        item = remember_pending(owner, Pending(
                            uuid4().hex, canonical_action, normalized_args, now + CONFIRMATION_TTL_SECONDS, card_data, message.theme,
                        ), conversation)
                        conversation.clarification = None
                        conversation.record_turn(
                            text, f"[Prepared confirmation card for {write_call.name}] {turn.text[:TURN_SUMMARY_SNIPPET]}",
                        )
                        return {
                            "reply": turn.text[:600],
                            "confirmation": item.confirmation(),
                            **instrument_evidence.response_fields(),
                        }

                    chat_messages.append({"role": "assistant", "content": turn.text, "tool_calls": turn.tool_calls})
                    round_evidence = InstrumentEvidence()
                    for tc in turn.tool_calls:
                        if tc.name in WRITE:
                            chat_messages.append({
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": {"deferred": "Deferred until read tools finish; emit this confirmation tool alone in the next round using the verified artifact_id/data."},
                            })
                            continue
                        call_key = (tc.name, json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False))
                        if call_key in seen_read_keys:
                            chat_messages.append({
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": {"note": "Already executed in this turn; reuse the earlier result."},
                            })
                            continue
                        seen_read_keys.add(call_key)
                        try:
                            obs_payload = await execute_read_call(tc, round_evidence)
                        except (ClarificationNeeded, ValidationError, ValueError) as exc:
                            chat_messages.append({
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": {"error": str(exc)[:320]},
                            })
                        except AttributeError as exc:
                            LOG.warning(
                                "execute_read_call AttributeError tool=%s args=%r",
                                tc.name,
                                tc.arguments,
                                exc_info=exc,
                            )
                            raise                            
                        except HTTPException as exc:
                            if exc.status_code != 422:
                                raise
                            chat_messages.append({
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": {"error": str(exc.detail)[:320]},
                            })
                        else:
                            executed_tool_names.append(tc.name)
                            chat_messages.append({
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": obs_payload,
                            })

                    instrument_evidence.merge_round(round_evidence)
                    if instrument_evidence.searches:
                        if instrument_set := instrument_evidence.instrument_set():
                            conversation.remember_instrument_set(instrument_set)
                    if industry_groups:
                        selected = conversation.remember_industry_constituents(industry_groups, INSTRUMENT_LIMIT)
                        if selected:
                            for output in collected_outputs:
                                if output["tool"] == "get_industry_constituents":
                                    output["instrument_set_ref"] = selected.id

                    only_watches = not writes and all(
                        tc.name in {"watch_job", "watch_backtest", SCHEDULED_LOG_WATCH, "get_session_status"}
                        for tc in turn.tool_calls
                    )
                    if only_watches:
                        conversation.clarification = None
                        conversation.record_turn(
                            text, f"[Started live watch: {', '.join(executed_tool_names)}] {turn.text[:TURN_SUMMARY_SNIPPET]}",
                            items=timeline_items,
                        )
                        return {
                            "reply": turn.text[:600],
                            "results": collapse_repeated_tables(collected_outputs),
                            "watches": collected_watches,
                            "scheduled_watches": collected_scheduled_watches,
                            "streamed_charts": streamed_charts,
                            **instrument_evidence.response_fields()}

                if collected_outputs or collected_watches or collected_scheduled_watches or streamed_charts:
                    conversation.clarification = None
                    conversation.record_turn(text, f"[Completed tools: {', '.join(executed_tool_names)}]",
                                             items=timeline_items)
                    return {
                        "reply": "",
                        "results": collapse_repeated_tables(collected_outputs),
                        "watches": collected_watches,
                        "scheduled_watches": collected_scheduled_watches,
                        "streamed_charts": streamed_charts,
                        "has_observations": True,
                        **instrument_evidence.response_fields(),
                    }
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
            reason = classify_llm_failure(exc)
            LOG.warning("Mobile chat model request failed: %s (%s)", type(exc).__name__, reason or "model")
            if reason == "credentials":
                raise HTTPException(
                    503, "模型服务拒绝了当前密钥，请管理员检查 LLM 配置后重试。" if chinese else
                    "The model service rejected the configured key. Ask an administrator to review the LLM settings.",
                ) from None
            if reason == "quota":
                raise HTTPException(
                    503, "模型额度已用尽或触发限流，请稍后重试或联系管理员调整额度。" if chinese else
                    "The model account is out of quota or rate limited. Try again later or ask for a larger budget.",
                ) from None
            if reason == "unreachable":
                raise HTTPException(
                    503, "无法连接模型服务，请检查网络或 base_url 配置。" if chinese else
                    "The model service cannot be reached. Check the network or the configured base_url.",
                ) from None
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
            LOG.warning(
                "Mobile chat request failed: %s (conv=%s, text=%r)",
                type(exc).__name__,
                getattr(message, "conversation_id", None),
                (message.text or "")[:120],
                exc_info=exc,
            )
            raise HTTPException(502, "The assistant could not process this message.Try again shortly.") from None

    @server.post(PREFIX + "/cancel")
    async def cancel(request: Request, confirmation: Confirmation):
        _, owner = authorize(request, post=True, conversation_id=confirmation.conversation_id)
        item = pending_for(owner)
        if not item or item.id != confirmation.id:
            raise HTTPException(409, "This preview has expired.")
        clear_pending(owner)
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
        if pending_for(owner) is not item:
            raise HTTPException(409, "This analysis preview has changed. Review the latest preview.")
        conversation = conversations.get(owner, None)
        if isinstance(symbols := arguments.get("symbols"), list):
            conversation.remember_instrument_set(InstrumentSet(
                market, tuple(symbols), tuple(symbols), industry_source=preview.get("industry_source"),
            ))
        elif isinstance(symbol := arguments.get("symbol"), str):
            conversation.remember_instrument_set(InstrumentSet(
                market, (symbol,), (symbol,), industry_source=preview.get("industry_source"),
            ))
        updated = remember_pending(owner, Pending(
            uuid4().hex, item.name, arguments, monotonic() + CONFIRMATION_TTL_SECONDS, preview, item.theme,
        ), conversation)
        conversations.flush_current()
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
        if pending_for(owner) is not item:
            raise HTTPException(409, "This backtest preview has changed. Review the latest preview.")
        conversation = conversations.get(owner, None)
        conversation.remember_instrument_set(InstrumentSet(
            market, tuple(symbols), tuple(symbols), industry_source=preview.get("industry_source"),
        ))
        updated = remember_pending(owner, Pending(
            uuid4().hex, item.name, arguments, monotonic() + CONFIRMATION_TTL_SECONDS, preview, item.theme,
        ), conversation)
        conversations.flush_current()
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
            async with connect_mcp(role, owner) as session:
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
        conversation = conversations.get(owner, None)
        updated = remember_pending(owner, Pending(
            uuid4().hex, item.name, arguments, monotonic() + CONFIRMATION_TTL_SECONDS, data, item.theme,
        ), conversation)
        conversations.flush_current()
        return {"confirmation": updated.confirmation()}

    def read_submission(role, owner, submission_id):
        entry = state.get(owner, submission_id) if JOB_ID.fullmatch(submission_id) else None
        if not entry or (entry.action in ADMIN_WRITE and role != "admin"):
            raise HTTPException(404, "This submission was not found for this account.")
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
            async with asyncio.timeout(10), connect_mcp(role, owner) as session:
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
            clear_pending(owner)
        try:
            async with connect_mcp(role, owner) as session:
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
            async with asyncio.timeout(15), connect_mcp(role, owner) as session:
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
                    recovered.append({"job_id": job.id, "kind": job.kind, "status": status,
                                      "created_at": job.created_at})
        except Exception as exc:
            LOG.warning("Could not restore chat tasks: %s", type(exc).__name__)
            restored_ids = {entry["job_id"] for entry in recovered}
            recovered.extend({"job_id": job.id, "kind": job.kind, "status": "unavailable",
                              "created_at": job.created_at}
                             for job in jobs if job.id not in restored_ids)
        submissions = [{"submission_id": entry.id, "status": entry.status, "created_at": entry.created_at}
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
        role, owner, job = owned_job(request, job_id, conversation_id)
        try:
            async with connect_mcp(role, owner) as session:
                state = await call_tool(session, *task_call(job, job_id))
                if job.kind == "backtest":
                    state["kind"] = "backtest"
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(502, "Task status is temporarily unavailable.") from None
        return JSONResponse(await format_job_state(job, state), headers={"Cache-Control": "no-store"})

    async def follow_log(role, owner, task, emit, *, replayable=False):
        arguments = {"task": task}
        if replayable:
            arguments["stream_deltas"] = True
        try:
            async with connect_mcp(role, owner) as session:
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

        scheduled_logs[key] = ScheduledLogWatch(
            lambda emit: follow_log(role, owner, task, emit, replayable=True), expire,
        )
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
                await follow_log(role, owner, task, emit)
                return
            if subscription is None:
                await emit("unavailable", {"error": "The original log watch is no longer available."})
                return
            await subscription.replay(after, emit)

        return stream_events(watch, SCHEDULED_LOG_TERMINAL, session_claims)

    @server.get(PREFIX + "/jobs/{job_id}/events")
    async def events(request: Request, job_id: str, conversation_id: ConversationId | None = None):
        role, owner, job = owned_job(request, job_id, conversation_id)

        async def watch(emit):
            async def forward(event, data):
                if event == "analysis_preview":
                    data = {**data, "html": await analysis_html(job, data["text"])}
                await emit(event, data)

            try:
                async with connect_mcp(role, owner) as session:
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
