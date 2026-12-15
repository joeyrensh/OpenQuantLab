"""Same-origin mobile chat gateway for the existing Dash and MCP services."""

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import date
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
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from openai import OpenAIError
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

from finance import FINANCE_ROOT
from finance.dashreport.analysis_markdown import render_analysis_html
from finance.dashreport.pages.cron_manager import CronManager
from finance.mcp_service.schemas.strategy_reads import (
    ComposedQueryInput, ComposedQueryOutput, InstrumentKind, InstrumentSearchInput,
    InstrumentSearchOutput, Market, PageSize, StrategyTableInput, StrategyTableOutput,
    TradeDateOffset, TradeDateOutput,
)
from finance.mcp_service.scheduled_runs import ScheduledTask
from finance.utility.fileinfo import AmbiguousBacktestSymbol, CN_SYMBOL, FileInfo
from finance.utility.llm_client import (
    LLMOutputLimitError, LLMResponseError, configure_structured_output, get_llm_settings, request_llm,
)
from finance.utility.strategy_query import (
    ANALYSIS_SCOPE_PAGE_SIZE, analysis_scope_symbols, validate_analysis_scope_query,
    InvalidDateFilter, InvalidRatioFilter, QueryStep, StrategyQuery, StrategyTable, StrategyView, UnknownQueryField,
    query_field_catalog, validate_query_fields,
)
from finance.utility.task_stream import (
    ANALYSIS_PREVIEW_PREFIX, ANALYSIS_REASONING_PREFIX, CRON_LOG_PREFIX, SCHEDULED_LOG_STATE_PREFIX,
)

PREFIX = "/dash-financial-report/chat"
ACCOUNT_CONFIRM_PATH = PREFIX + "/accounts/confirm"
CHAT_ROUTER_PROMPT = FINANCE_ROOT / "conf/prompts/mobile_chat.md"
CHAT_EVIDENCE_PROMPT = CHAT_ROUTER_PROMPT.with_name("mobile_chat_evidence.md")
ASSETS = Path(__file__).with_name("mobile_chat")
CHAT_ASSETS = {name: ASSETS / name for name in ("chat.css", "chat.js")}
for shared_style in ("base.css", "ai_markdown.css"):
    CHAT_ASSETS[shared_style] = ASSETS.parent / "assets" / shared_style
MATHJAX_ASSETS = "https://cdn.jsdelivr.net/npm/mathjax@3.2.2/es5/"
READ = {
    "get_dashboard", "query_table", "get_chart", "get_settings", "list_views", "get_trade_date",
    "list_backtest_candidates", "get_backtest", "watch_backtest", "search_instruments", "query_strategy_data",
}
BACKTEST = "submit_backtest"
ANALYSIS = "submit_analysis"
ACCOUNT_WRITE = {"create_dash_user", "reset_dash_user_password"}
ADMIN_WRITE = {"update_settings", "run_cron_task", ANALYSIS} | ACCOUNT_WRITE
WRITE = ADMIN_WRITE | {BACKTEST}
SCHEDULED_LOG_WATCH = "watch_scheduled_strategy_log"
ADMIN_READ = {
    "list_cron_tasks", "get_scheduled_strategy_status", SCHEDULED_LOG_WATCH,
    "get_job", "watch_job", "list_analysis_presets",
}
SCHEDULE_JOBS = {"oversea_proxy_cron": "overseas_proxy"}
STRATEGY_TASK_BY_MARKET = {"cn": "cn_stock", "us": "us_stock"}
ACTIVE = {"queued", "running"}
JOB_ID = re.compile("[0-9a-f]{32}")
LOG = logging.getLogger(__name__)
PAGINATED_OUTPUTS = {
    "query_table": StrategyTableOutput,
    "query_strategy_data": ComposedQueryOutput,
    "search_instruments": InstrumentSearchOutput,
}
OUTPUT_CONTRACTS = {**PAGINATED_OUTPUTS, "get_trade_date": TradeDateOutput}
DEFAULT_AGENT_ITERATIONS = 4
MAX_AGENT_ITERATIONS = 8
PUBLIC_SUMMARY_LIMIT = 600
OBSERVATION_FIELDS = {
    "get_dashboard": ("view", "as_of", "currency", "latest", "previous"),
    "get_trade_date": ("market", "offset", "as_of", "trade_date"),
    "query_table": ("view", "table", "title", "as_of", "total", "offset", "next_offset", "rows"),
    "query_strategy_data": ("view", "table", "as_of", "market_as_of", "holdings_as_of", "scope",
                            "currency", "trade_date_windows", "total", "offset", "next_offset", "rows"),
    "search_instruments": ("market", "query", "kind", "as_of", "total", "offset", "next_offset", "rows"),
    "list_backtest_candidates": ("market", "source", "total", "symbols"),
    "get_settings": ("source", "parameters"),
    "list_cron_tasks": ("jobs",),
    "get_scheduled_strategy_status": ("task", "status", "log_updated_at", "report_date",
                                      "progress_percent", "elapsed", "evidence"),
    "get_backtest": ("run_id", "status", "section", "market", "date", "symbols", "cash",
                     "total_value", "return_pct", "total", "next_offset", "rows"),
    "get_job": ("job_id", "kind", "status"),
}


class InstrumentLookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    market: Market
    symbol: str = Field(min_length=1, max_length=16)


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=1500)
    history: list[str] = Field(default_factory=list, max_length=6)
    last_clarification: str | None = Field(default=None, max_length=600)
    theme: Literal["light", "dark"] = "light"
    strategy_view: StrategyView | None = None
    last_instrument: InstrumentLookup | None = None
    last_instrument_ambiguous: bool = False
    last_scheduled_task: ScheduledTask | None = None
    last_scheduled_market: Market | None = None
    last_backtest_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    arguments_json: str


class ScheduleReadIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["read_schedule"]
    market: Literal["cn", "us", "all"] | None
    job: str | None


class ScheduledStatusIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["scheduled_status", "watch_scheduled_strategy"]
    task: ScheduledTask | None
    task_reference: str | None


class ScheduleChangeIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["change_schedule"]
    market: Literal["cn", "us"] | None
    time: str | None
    cron: str | None
    job: str | None

    @model_validator(mode="before")
    @classmethod
    def normalize_schedule_fields(cls, data):
        if not isinstance(data, dict) or data.get("intent") != "change_schedule":
            return data
        fields = {"market": None, "time": None, "cron": None, "job": None, **data}
        time = fields["time"]
        if isinstance(time, str) or type(time) in (int, float):
            clock = normalize("NFKC", str(time)).replace(".", ":")
            fields["time"] = ":".join(part.strip() for part in clock.split(":"))
        return fields


class StrategyTableIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["strategy_table"]
    view: StrategyView | None
    table: StrategyTable | Literal["all", "catalog"] | None
    symbol: str | None
    industry: str | None
    limit: int | None
    row_number: int | None = Field(
        ge=1, description="Select one specific row by its 1-based position in the filtered table's existing order. Null for lists or pagination."
    )

    @model_validator(mode="before")
    @classmethod
    def fill_legacy_selection(cls, data):
        if isinstance(data, dict) and data.get("intent") == "strategy_table" and "row_number" not in data:
            return {**data, "row_number": None}
        return data


class StrategyPageIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: str
    view: StrategyView | None
    page_reference: str | None = Field(description="Verbatim market or full strategy-page reference from a user turn.")


class StrategyChartsIntent(StrategyPageIntent):
    intent: Literal["strategy_charts"]
    selection: Literal["selected", "all", "catalog"] | None
    chart_ids: list[str] = Field(description="Exact kind IDs from the selected page's chart catalog.")
    industries: list[str] | None
    days: int | None
    include_figure: bool | None


class IndustryRankIntent(StrategyPageIntent):
    intent: Literal["industry_rank"]
    basis: Literal["page_rank", "holding_count", "profit", "pnl_ratio", "win_rate"] | None
    basis_reference: str | None = Field(description="Verbatim words specifying how to rank the industries.")
    direction: Literal["asc", "desc"] | None
    top: int | None = Field(description="Number of ranked industries, separate from the number of member rows per page.")
    members: Literal["market", "holdings"] | None
    limit: int | None


class ComposedQueryIntent(StrategyPageIntent):
    intent: Literal["composed_query"]
    steps: list[QueryStep]
    limit: int | None


class InstrumentSearchIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["instrument_search"]
    market: Market | None
    query: str | None
    kind: InstrumentKind | None
    limit: int | None


class InstrumentReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["last_lookup", "last_backtest", "observed_lookup"]


class StrategyResearchIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["strategy_research"]
    view: StrategyView | None
    symbol: str | InstrumentReference | None
    year_return: bool
    steps: list[QueryStep] | None
    request_history_index: int | None = Field(
        ge=1, le=6, description="One-based index of the original analysis request in history when answering a clarification.",
    )

    @model_validator(mode="before")
    @classmethod
    def fill_legacy_history_index(cls, data):
        if isinstance(data, dict) and data.get("intent") == "strategy_research" and "request_history_index" not in data:
            return {**data, "request_history_index": None}
        return data


class AnalysisPresetIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["analysis_preset"]
    view: StrategyView | None
    symbol: str | InstrumentReference | None
    preset: str | None
    number: int | None
    scope: Literal["previous_query"] | None = Field(
        default=None, description="Use the validated filtered holdings from an earlier round of this request."
    )


class BacktestIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["backtest"]
    market: Market | None
    symbols: list[str]
    trade_date: str | None
    date_reference: str | None
    parameters_json: str | None


class BacktestCandidatesIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["backtest_candidates"]
    market: Market | None
    limit: int | None


class TradeDateIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["trade_date"]
    market: Market | None
    offset: TradeDateOffset
    as_of: date | None


class StrategySettingsIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["strategy_settings"]
    source: Literal["active", "default"] | None


class SessionIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["session_status", "confirmation_help"]


class AccountManagementIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["create_dash_user", "reset_dash_user_password"]
    username: str | None


class ModelPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_summary: str = Field(
        max_length=PUBLIC_SUMMARY_LIMIT,
        description="First JSON field. A short user-facing overview of the data and next steps for this round.",
    )
    outcome: Literal["respond", "observe", "clarify"]
    reply: str
    actions: list[
        StrategySettingsIntent | IndustryRankIntent | StrategyChartsIntent | StrategyTableIntent
        | ComposedQueryIntent | InstrumentSearchIntent | TradeDateIntent
        | StrategyResearchIntent | AnalysisPresetIntent | BacktestIntent | BacktestCandidatesIntent | SessionIntent
        | ScheduleReadIntent | ScheduledStatusIntent | ScheduleChangeIntent | AccountManagementIntent | Action
    ]

    @model_validator(mode="before")
    @classmethod
    def fill_legacy_fields(cls, data):
        if isinstance(data, dict):
            return {"public_summary": "", "outcome": "respond", **data}
        return data


class SchedulePlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reply: str
    actions: list[ScheduleReadIntent | ScheduledStatusIntent | ScheduleChangeIntent]


class IntentEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: int
    page_reference: str | None
    basis_reference: str | None
    task_reference: str | None


class PlanEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence: list[IntentEvidence]


@dataclass(frozen=True)
class PlannedCall:
    name: str
    arguments: dict
    result_tool: str | None = None
    result_target: str | None = None
    unavailable: str | None = None
    row_number: int | None = None
    use_previous_query: bool = False


@dataclass
class InstrumentEvidence:
    matches: set[tuple[Market, str]] = field(default_factory=set)
    multiple: bool = False

    @property
    def ambiguous(self):
        return self.multiple or len(self.matches) > 1

    def lookup(self):
        if not self.ambiguous and self.matches:
            market, symbol = next(iter(self.matches))
            return InstrumentLookup(market=market, symbol=symbol)
        return None

    def merge_round(self, evidence):
        # A later, narrower read can resolve a broad page. Distinct resolved
        # instruments still count separately across the request.
        if evidence.matches or evidence.multiple:
            self.matches.update(evidence.matches)
            self.multiple = evidence.multiple

    def add_result(self, action, data, lookup_turns):
        if action.name == "search_instruments":
            if not any(mentions(turn, data["query"], whole_symbol=True) for turn in lookup_turns):
                return
            market = data["market"]
        elif action.name in {"query_table", "query_strategy_data"}:
            view = data.get("source_view") or data["view"]
            market = view.split("_", 1)[0]
        else:
            return

        rows = data["rows"]
        symbols = {row["SYMBOL"].strip().upper() for row in rows if isinstance(row.get("SYMBOL"), str)}
        symbols = {symbol for symbol in symbols if 1 <= len(symbol) <= 16}
        if market not in {"cn", "us"} or not symbols:
            return
        selected = action.row_number is not None and data["offset"] == action.row_number - 1 and len(rows) == 1
        complete = data["offset"] == 0 and data["next_offset"] is None and data["total"] == len(rows)
        filtered_symbol = action.arguments.get("symbol")
        exact = action.name == "query_table" and isinstance(filtered_symbol, str) and symbols == {filtered_symbol.upper()}
        if len(symbols) == 1 and (selected or complete or exact):
            self.matches.add((market, next(iter(symbols))))
        else:
            self.multiple = True

    def response_fields(self):
        if self.ambiguous:
            return {"instrument_lookup": None, "instrument_lookup_ambiguous": True}
        if lookup := self.lookup():
            return {"instrument_lookup": lookup.model_dump(), "instrument_lookup_ambiguous": False}
        return {}


class ClarificationNeeded(ValueError):
    """The user must supply a value before the action can be prepared."""


class InvalidPlan(ValueError):
    """The model returned more actions than a planning round can accept."""


class MCPServiceError(RuntimeError):
    """MCP could not establish a session or complete a protocol request."""


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern="^[0-9a-f]{32}$")


class CronPreviewRequest(Confirmation):
    args: dict


class AccountConfirmation(Confirmation):
    username: str = Field(min_length=1, max_length=128)
    password: SecretStr = Field(min_length=1, max_length=1024)
    expires_at: AwareDatetime | None = None


class HoldingsPageRequest(StrategyTableInput):
    tool: Literal["query_table"]
    limit: PageSize = 10
    symbol: str | None = Field(default=None, max_length=16)
    industry: str | None = Field(default=None, max_length=160)


class InstrumentPageRequest(InstrumentSearchInput):
    tool: Literal["search_instruments"]
    limit: PageSize = 10


class ComposedPageRequest(ComposedQueryInput):
    tool: Literal["query_strategy_data"]


TablePageRequest = Annotated[
    HoldingsPageRequest | InstrumentPageRequest | ComposedPageRequest, Field(discriminator="tool"),
]


@dataclass(frozen=True)
class Pending:
    id: str
    name: str
    arguments: dict
    expires: float
    preview: dict
    theme: str


@dataclass(frozen=True)
class TrackedJob:
    owner: str
    expires: float
    kind: str
    theme: str
    analysis_kind: str = ""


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


def setting_paths(parameters, sections):
    def visit(mapping, prefix=""):
        for key, value in mapping.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                yield from visit(value, path)
            else:
                yield path

    return list(visit({key: parameters[key] for key in sections if key in parameters}))


class PublicSummaryStream:
    """Read only the first JSON field's text while the model generates the plan."""

    field_start = re.compile(r'\A\s*(?:```(?:json)?\s*)?\{\s*"public_summary"\s*:\s*"')
    string_content = re.compile(r'(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*')
    source_limit = 12 * PUBLIC_SUMMARY_LIMIT + 512

    def __init__(self, emit):
        self.emit = emit
        self.source = ""
        self.text = ""
        self.finished = False

    def publish(self, text):
        # Ignore an unmatched surrogate until its second half arrives.
        text = text.encode("utf-8", errors="ignore").decode("utf-8")[:PUBLIC_SUMMARY_LIMIT]
        if text and text != self.text:
            self.text = text
            self.emit(text)

    def feed(self, delta):
        if self.finished:
            return
        self.source += delta[:self.source_limit - len(self.source)]
        self.finished = len(self.source) == self.source_limit
        if prefix := self.field_start.match(self.source):
            fragment = self.string_content.match(self.source, prefix.end())
            # The matcher omits a partial escape at the end of a chunk.
            self.publish(json.loads('"' + fragment[0] + '"'))
            self.finished |= self.source[fragment.end():fragment.end() + 1] == '"'
        if self.finished:
            self.source = ""


def request_plan(settings, prompt, plan_type, *, schema=None, on_public_summary=None):
    configured, _ = configure_structured_output(settings, schema or plan_type.model_json_schema())
    summary = PublicSummaryStream(on_public_summary) if on_public_summary else None
    callbacks = {"on_text_delta": summary.feed} if summary else {}
    answer = request_llm(configured, prompt, **callbacks).strip()
    if answer.startswith("```"):
        answer = answer.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    plan = plan_type.model_validate_json(answer)
    if summary:
        summary.publish(plan.public_summary)
    return plan


def agent_iteration_limit(settings):
    limit = settings.get("max_iterations", DEFAULT_AGENT_ITERATIONS)
    if type(limit) is not int or not 1 <= limit <= MAX_AGENT_ITERATIONS:
        raise ValueError(f"features.mobile_chat.max_iterations must be an integer from 1 to {MAX_AGENT_ITERATIONS}")
    return limit


def compact_observation(value, depth=3):
    if isinstance(value, str):
        return value[:160]
    if value is None or type(value) in (bool, int, float):
        return value
    if depth and isinstance(value, dict):
        return {key[:72]: compact_observation(item, depth - 1) for key, item in list(value.items())[:24]}
    if depth and isinstance(value, list):
        return [compact_observation(item, depth - 1) for item in value[:8]]
    return None


def planner_observation(output):
    """Forward a bounded projection of validated business data, never full logs or chart artifacts."""
    tool, data = output["tool"], output["data"]
    if tool == "get_settings":
        parameters = data.get("parameters", {})
        data = {**data, "parameters": {key: parameters[key] for key in data.get("writable_sections", [])
                                       if key in parameters}}
    snapshot = {}
    remaining = 4400
    truncated = False
    for key in OBSERVATION_FIELDS[tool]:
        if key not in data:
            continue
        value = data[key]
        if isinstance(value, list):
            snapshot[f"{key}_returned"] = len(value)
            sample = []
            for item in value[:8]:
                compact = compact_observation(item)
                if len(json.dumps([*sample, compact], ensure_ascii=False)) > min(2200, remaining):
                    break
                sample.append(compact)
            truncated |= len(sample) < len(value)
            value = sample
        else:
            value = compact_observation(value)
        size = len(key) + len(json.dumps(value, ensure_ascii=False)) + 5
        if size <= remaining:
            snapshot[key] = value
            remaining -= size
        else:
            truncated = True
    return {"tool": tool, "data": snapshot, "truncated": truncated}


def analysis_scope_summary(query, result, chinese):
    windows = iter(result.get("trade_date_windows") or [])
    labels = []
    operators = {"eq": "=", "ne": "≠", "gt": ">", "gte": "≥", "lt": "<", "lte": "≤",
                 "contains": "包含" if chinese else "contains", "in": "属于" if chinese else "in"}
    for step in query.model_dump(mode="json")["steps"][1:]:
        match step["op"]:
            case "recent_trade_days":
                dates = next(windows, {}).get("dates", [])
                interval = f" ({min(dates)} – {max(dates)})" if dates else ""
                window = f"最近 {step['days']} 个交易日" if chinese else f"Last {step['days']} trading sessions"
                labels.append(f"{step['field']} · {window}{interval}")
            case "date_month":
                month = f"{step['year']}-{step['month']:02d}" if step["year"] else (
                    f"{step['month']} 月" if chinese else f"Month {step['month']}"
                )
                labels.append(f"{step['field']} · {month}")
            case "filter":
                value = step["value"]
                if isinstance(value, dict) and "amount" in value:
                    value = f"{value['amount']:g}{'%' if value['unit'] == 'percent' else ''}"
                elif isinstance(value, list):
                    value = ", ".join(str(item) for item in value)
                labels.append(f"{step['field']} {operators[step['operator']]} {value}")
            case "sort":
                direction = ("升序" if step["direction"] == "asc" else "降序") if chinese else step["direction"]
                labels.append(f"{step['field']} {direction}")
            case "top":
                labels.append(f"前 {step['n']} 条" if chinese else f"First {step['n']} rows")
    return " · ".join(labels)


def build_plan(text, history, tools, paths, recent_jobs, schedules, analysis_presets, chart_catalog, strategy_view,
               last_instrument=None, pending_action=None, last_backtest_id=None, last_scheduled_task=None, *,
               settings=None, observations=(), remaining_iterations=1, last_clarification=None, observed_lookup=None,
               last_instrument_ambiguous=False, observed_instrument_ambiguous=False, on_public_summary=None):
    context = {
        "tools": [tool for tool in tools if tool["name"] not in ACCOUNT_WRITE],
        "account_tools": [tool["name"] for tool in tools if tool["name"] in ACCOUNT_WRITE],
        "writable_paths": paths, "recent_jobs": recent_jobs, "schedule_settings": schedules,
        "analysis_presets": analysis_presets, "chart_catalog": chart_catalog, "last_strategy_view": strategy_view,
        "last_instrument_lookup": last_instrument.model_dump() if last_instrument and not last_instrument_ambiguous else None,
        "last_instrument_ambiguous": last_instrument_ambiguous,
        "last_backtest_id": last_backtest_id,
        "last_scheduled_task": last_scheduled_task,
        "pending_action": pending_action, "history": history, "message": text,
        "observation_tools": [tool["name"] for tool in tools if tool["name"] in OBSERVATION_FIELDS],
        "observations": observations,
        "remaining_iterations": remaining_iterations,
        "last_clarification": last_clarification,
        "observed_instrument_lookup": observed_lookup.model_dump() if observed_lookup else None,
        "observed_instrument_ambiguous": observed_instrument_ambiguous,
    }
    instructions = CHAT_ROUTER_PROMPT.read_text(encoding="utf-8") + "\n"
    prompt = instructions + json.dumps(context, ensure_ascii=False)
    schema = ModelPlan.model_json_schema()
    typed_tools = {BACKTEST, "get_settings", "list_backtest_candidates", "query_table", "query_strategy_data", "search_instruments",
                   "list_cron_tasks", "get_scheduled_strategy_status", "get_trade_date", SCHEDULED_LOG_WATCH}
    legacy_tools = [tool["name"] for tool in tools if tool["name"] not in typed_tools | ACCOUNT_WRITE]
    if legacy_tools:
        schema["$defs"]["Action"]["properties"]["name"]["enum"] = legacy_tools
    llm_settings = settings if settings is not None else get_llm_settings("mobile_chat")
    plan = request_plan(
        llm_settings, prompt, ModelPlan, schema=schema, on_public_summary=on_public_summary,
    )
    if len(plan.actions) > 4:
        raise InvalidPlan("Too many actions")
    if plan.outcome == "clarify" or (plan.outcome == "observe" and remaining_iterations <= 1):
        return plan

    rejected = [
        index for index, action in enumerate(plan.actions)
        if isinstance(action, Action) and action.name in {"update_settings", "list_cron_tasks"}
        and uses_generic_schedule_tool(action.name, action_arguments(action))
    ]
    if rejected:
        repair_prompt = instructions + json.dumps({
            "schedule_replan": True,
            "message": text,
            "history": history,
            "schedule_settings": schedules,
            "last_scheduled_task": last_scheduled_task,
            "last_strategy_view": strategy_view,
        }, ensure_ascii=False)
        repair_settings = {
            **llm_settings,
            "structured_output": {**(llm_settings.get("structured_output") or {}), "schema_name": "mobile_chat_schedule"},
        }
        repaired = request_plan(repair_settings, repair_prompt, SchedulePlan)
        actions = [action for index, action in enumerate(plan.actions) if index not in rejected]
        actions[rejected[0]:rejected[0]] = repaired.actions
        if len(actions) > 4:
            raise InvalidPlan("Too many actions")
        plan.actions = actions
        plan.reply = repaired.reply

    supply_plan_evidence(plan, context, llm_settings)
    return plan


async def run_plan_round(emit, round_number, *args, **kwargs):
    if emit is None:
        return await asyncio.to_thread(build_plan, *args, **kwargs)

    loop = asyncio.get_running_loop()
    changed = asyncio.Event()
    summary = ""
    sent = ""
    closed = False

    def update(text):
        nonlocal summary
        if not closed and text != summary:
            summary = text
            changed.set()

    def publish(text):
        if not closed:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(update, text)

    async def flush():
        nonlocal sent
        if summary != sent:
            sent = summary
            await emit("planning_summary", {"round": round_number, "text": sent})

    planner = asyncio.create_task(asyncio.to_thread(
        build_plan, *args, **kwargs, on_public_summary=publish,
    ))
    planner.add_done_callback(lambda _: changed.set())
    try:
        while not planner.done():
            await changed.wait()
            changed.clear()
            await flush()
            if not planner.done():
                await asyncio.wait({planner}, timeout=0.15)
        await flush()
        return await planner
    finally:
        closed = True
        planner.cancel()


def supply_plan_evidence(plan, context, settings):
    """Ask the model to quote criteria it selected but did not ground in a user turn."""
    missing = {}
    current_view = context["last_strategy_view"]
    for index, action in enumerate(plan.actions):
        fields = []
        if isinstance(action, StrategyPageIntent) and action.view and action.view != current_view and not action.page_reference:
            fields.append("page_reference")
        if isinstance(action, IndustryRankIntent) and action.basis and not action.basis_reference:
            fields.append("basis_reference")
        if isinstance(action, ScheduledStatusIntent) and action.task and not action.task_reference:
            if action.task not in (context["last_scheduled_task"], _view_schedule_task(current_view)):
                fields.append("task_reference")
        if fields:
            missing[index] = fields
    if not missing:
        return

    evidence_context = {
        "message": context["message"], "history": context["history"],
        "pages": [
            {key: page[key] for key in ("view", "name_zh", "title")}
            for page in (context["chart_catalog"] or {}).get("views", [])
        ],
        "actions": [{"action": index, "fields": fields, "intent": plan.actions[index].model_dump()}
                    for index, fields in missing.items()],
    }
    prompt = CHAT_EVIDENCE_PROMPT.read_text(encoding="utf-8") + "\n" + json.dumps(evidence_context, ensure_ascii=False)
    evidence_settings = {
        **settings, "structured_output": {**(settings.get("structured_output") or {}), "schema_name": "mobile_chat_evidence"},
    }
    configured, _ = configure_structured_output(evidence_settings, PlanEvidence.model_json_schema())
    try:
        recovered = PlanEvidence.model_validate_json(request_llm(configured, prompt).strip())
    except (ValueError, RuntimeError):
        LOG.warning("Could not extract missing Strategy Assistant intent evidence.")
        return
    turns = (context["message"], *context["history"])
    for item in recovered.evidence:
        if fields := missing.pop(item.action, None):
            updates = {
                field: getattr(item, field)
                for field in fields
                if any(mentions(turn, getattr(item, field)) for turn in turns)
            }
            plan.actions[item.action] = plan.actions[item.action].model_copy(update=updates)


def repair_query_field(text, query, error, *, llm_settings=None):
    schema = {
        "type": "object",
        "properties": {"field": {"anyOf": [{"type": "string", "enum": list(error.fields)}, {"type": "null"}]}},
        "required": ["field"],
        "additionalProperties": False,
    }
    prompt = (
        "Correct one invalid field in this strategy query. Use the original request and the field meanings. "
        "Select an exact available field only when it matches the requested metric. "
        "Return JSON with field set to null if no field matches or the request is ambiguous.\n"
        + json.dumps({"message": text, "query": query.model_dump(), "step": error.step,
                      "attribute": error.attribute, "source": error.source,
                      "available_fields": error.fields}, ensure_ascii=False)
    )
    settings, _ = configure_structured_output(
        llm_settings if llm_settings is not None else get_llm_settings("mobile_chat"), schema,
    )
    answer = request_llm(settings, prompt).strip()
    if answer.startswith("```"):
        answer = answer.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    result = json.loads(answer)
    return result.get("field") if isinstance(result, dict) else None


def setting_changes(parameters, patch, prefix=""):
    for key, new in patch.items():
        path = f"{prefix}.{key}" if prefix else key
        if key not in parameters:
            raise HTTPException(422, f"Unknown setting: {path}")
        old = parameters[key]
        if isinstance(new, dict) and isinstance(old, dict):
            yield from setting_changes(old, new, path)
        elif not isinstance(old, dict) and type(new) in (str, int, float, bool):
            if old != new or type(old) is not type(new):
                yield {"path": path, "old": old, "new": new}
        else:
            raise HTTPException(422, f"Invalid value type for {path}.")


def action_arguments(action):
    try:
        arguments = json.loads(action.arguments_json, parse_constant=lambda _: None)
        if isinstance(arguments, dict):
            return arguments
    except ValueError:
        pass
    raise HTTPException(422, "The assistant generated invalid tool arguments.")


def uses_generic_schedule_tool(name, arguments):
    if name == "list_cron_tasks":
        return True
    patch = arguments.get("patch")
    if name != "update_settings" or not isinstance(patch, dict) or "schedule_settings" not in patch:
        return False
    if set(patch) != {"schedule_settings"}:
        raise HTTPException(422, "Confirm one change at a time.")
    return True


def industry_rank_query(intent: IndustryRankIntent, view: StrategyView) -> StrategyQuery:
    rank_fields = {"page_rank": "IDX", "holding_count": "COUNT", "profit": "PROFIT",
                   "pnl_ratio": "PNL RATIO", "win_rate": "WIN RATE"}
    count_holdings = intent.basis == "holding_count"
    steps = [{"op": "table", "view": None, "table": "detail" if count_holdings else "category"}]
    if count_holdings:
        steps.append({"op": "group_count", "field": "IND", "distinct": "SYMBOL"})
    direction = intent.direction or ("asc" if intent.basis == "page_rank" else "desc")
    steps.append({"op": "sort", "field": rank_fields[intent.basis], "direction": direction})
    if intent.top is not None:
        steps.append({"op": "top", "n": intent.top})
    if intent.members:
        steps.append({"op": "industry_members", "industry": {"step": len(steps), "field": "IND"},
                      "scope": intent.members})
    return StrategyQuery.model_validate({"view": view, "steps": steps})


def mentions(text, value, *, whole_symbol=False):
    needle = normalize("NFKC", value or "").strip().casefold()
    if not needle:
        return False
    text = normalize("NFKC", text).casefold()
    if whole_symbol and needle.isascii():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", text))
    return needle in text


def _view_schedule_task(view):
    return STRATEGY_TASK_BY_MARKET.get(view.split("_", 1)[0]) if view else None


async def resolve_plan(plan, call, catalog, *, role, text, repair_field, strategy_view=None,
                       history=(), last_scheduled_task=None, observed_lookup=None, last_clarification=None):
    """Map semantic intents to validated calls before any operation is prepared."""
    calls = []
    chinese = bool(re.search(r"[\u3400-\u9fff]", text))

    def ask(zh, en):
        raise ClarificationNeeded(zh if chinese else en)

    def quoted_in_conversation(phrase, *, whole_symbol=False):
        return any(mentions(turn, phrase, whole_symbol=whole_symbol) for turn in (text, *history))

    views = {page["view"]: page for page in (catalog or {}).get("views", [])}

    def selected_page(intent):
        view_id = None
        if intent.page_reference and quoted_in_conversation(intent.page_reference):
            view_id = intent.view
        elif not intent.page_reference and intent.view in (None, strategy_view):
            view_id = strategy_view
        if view_id not in views:
            ask("要查看哪个页面？请指定 A 股或美股，以及主策略或动态策略。",
                "Which page should I use: A-share or US, main or dynamic strategy?")
        return views[view_id]

    for intent in plan.actions:
        if isinstance(intent, AccountManagementIntent):
            if role != "admin":
                raise HTTPException(403, "Only super admins can manage users.")
            username = (intent.username or "").strip()
            arguments = {"username": username} if (
                1 <= len(username) <= 128 and username.isprintable() and mentions(text, username, whole_symbol=True)
            ) else {}
            calls.append(PlannedCall(intent.intent, arguments))
            continue

        if isinstance(intent, Action):
            if intent.name in ACCOUNT_WRITE:
                raise HTTPException(422, "Open the account form to enter the account fields.")
            arguments = action_arguments(intent)
            if uses_generic_schedule_tool(intent.name, arguments):
                raise HTTPException(422, "The assistant did not provide a structured schedule request.")
            if intent.name in {"query_strategy_data", BACKTEST, "get_scheduled_strategy_status", SCHEDULED_LOG_WATCH}:
                ask("请补充这项操作的市场、策略或标的。",
                    "Specify the market, strategy, or instrument for this request.")
            if intent.name == "list_backtest_candidates":
                try:
                    intent = BacktestCandidatesIntent.model_validate({
                        "market": None, "limit": None, **arguments, "intent": "backtest_candidates",
                    })
                except ValidationError:
                    ask("请指定 A 股或美股，以及有效的候选标的数量。",
                        "Specify A-shares or US equities and a valid candidate limit.")
            elif intent.name == "query_table":
                if "table" not in arguments:
                    ask("要查哪张策略表？", "Which strategy table should I use?")
                try:
                    parameters = HoldingsPageRequest.model_validate({"tool": "query_table", **arguments})
                except ValidationError:
                    ask("请指定有效的策略页面、表格和筛选条件。",
                        "Specify a valid strategy page, table and filters.")
                intent = StrategyTableIntent(
                    intent="strategy_table", view=parameters.view, table=parameters.table,
                    symbol=parameters.symbol, industry=parameters.industry, limit=parameters.limit,
                )
            else:
                if intent.name == "search_instruments":
                    try:
                        arguments = InstrumentSearchInput.model_validate({"limit": 10, **arguments}).model_dump()
                    except ValidationError:
                        ask("请检查市场、标的名称或代码，以及每页行数。",
                            "Check the market, instrument name or code, and page size.")
                if intent.name == "get_chart" and arguments.get("view") != "backtest":
                    ask("请指定策略页面和要查看的图表。", "Specify the strategy page and charts to display.")
                calls.append(PlannedCall(intent.name, arguments))
                continue

        if isinstance(intent, ScheduledStatusIntent):
            if role != "admin":
                raise HTTPException(403, "Only super admins can read scheduled execution logs.")
            if not intent.task or not (
                quoted_in_conversation(intent.task_reference)
                or (not intent.task_reference and intent.task in (last_scheduled_task, _view_schedule_task(strategy_view)))
            ):
                ask("要查看哪个调度任务的日志？可指定 A 股或美股策略、国内或海外代理、A 股或美股除权。",
                    "Which scheduled log should I check? Specify the market strategy, proxy refresh, or corporate-actions task.")
            name = SCHEDULED_LOG_WATCH if intent.intent == "watch_scheduled_strategy" else "get_scheduled_strategy_status"
            calls.append(PlannedCall(name, {"task": intent.task}))
            continue

        if isinstance(intent, BacktestIntent):
            if not intent.market:
                ask("要在哪个市场回测？", "Which market should I backtest?")
            if not intent.symbols or not all(
                quoted_in_conversation(symbol, whole_symbol=True) or (
                    observed_lookup and observed_lookup.market == intent.market
                    and symbol.upper() == observed_lookup.symbol
                )
                for symbol in intent.symbols
            ):
                ask("请输入要回测的股票或 ETF 名称或代码。", "Provide the stock or ETF name or ticker to backtest.")
            arguments = {"market": intent.market, "symbols": intent.symbols}
            if intent.trade_date and quoted_in_conversation(intent.date_reference):
                arguments["trade_date"] = intent.trade_date
            if intent.parameters_json:
                try:
                    overrides = json.loads(intent.parameters_json)
                except ValueError:
                    overrides = None
                if not isinstance(overrides, dict):
                    ask("请输入有效的回测参数。", "Provide valid backtest parameters.")
                arguments["parameter_overrides"] = overrides
            calls.append(PlannedCall(BACKTEST, arguments))
            continue

        if isinstance(intent, BacktestCandidatesIntent):
            if not intent.market:
                ask("要查看 A 股还是美股的回测候选标的？", "Show backtest candidates for A-shares or US equities?")
            limit = 100 if intent.limit is None else intent.limit
            if not 1 <= limit <= 200:
                ask("回测候选标的数量须在 1 到 200 之间。", "Choose a backtest candidate limit between 1 and 200.")
            calls.append(PlannedCall("list_backtest_candidates", {"market": intent.market, "limit": limit}))
            continue

        if isinstance(intent, TradeDateIntent):
            if not intent.market:
                ask("要查询 A 股还是美股的交易日？", "Which market's trading date should I use, A-shares or US equities?")
            arguments = intent.model_dump(mode="json", exclude={"intent"}, exclude_none=True)
            calls.append(PlannedCall("get_trade_date", arguments))
            continue

        if isinstance(intent, StrategySettingsIntent):
            calls.append(PlannedCall("get_settings", {"source": intent.source or "active"}))
            continue

        if isinstance(intent, AnalysisPresetIntent):
            if role != "admin":
                raise HTTPException(403, "Only super admins can run AI research.")
            if bool(intent.preset) == (intent.number is not None):
                ask("请指定一个分析预设的名称或编号。", "Choose one analysis preset by name or number.")
            preset = intent.preset
            if intent.number is not None:
                presets = (await call("list_analysis_presets"))["presets"]
                if not 1 <= intent.number <= len(presets):
                    ask(f"请选择第 1 到第 {len(presets)} 项分析预设。", f"Choose a preset from 1 to {len(presets)}.")
                preset = presets[intent.number - 1]["value"]
            if not intent.view and not intent.symbol:
                ask("要在哪个策略页面执行该分析？", "Which strategy page should I analyze?")
            arguments = {"view": intent.view, "kind": "custom_query", "preset": preset}
            if intent.symbol:
                arguments["symbol"] = intent.symbol.model_dump() if isinstance(intent.symbol, InstrumentReference) else intent.symbol
            calls.append(PlannedCall(ANALYSIS, arguments, use_previous_query=intent.scope == "previous_query"))
            continue

        if isinstance(intent, InstrumentSearchIntent):
            if not intent.query or not intent.query.strip():
                ask("要查询哪个标的？请输入名称或代码。", "Which instrument should I look up? Provide a name or code.")
            if intent.market is None:
                ask("要在哪个市场查询？请指定 A 股或美股。", "Which market should I search, A-shares or US equities?")
            try:
                parameters = InstrumentPageRequest(
                    tool="search_instruments", market=intent.market, query=intent.query,
                    kind="any" if intent.kind is None else intent.kind,
                    limit=10 if intent.limit is None else intent.limit,
                )
            except ValidationError:
                ask("请检查查询关键词，每页行数须在 1 到 200 之间。",
                    "Check the search term. The page size must be between 1 and 200.")
            calls.append(PlannedCall("search_instruments", parameters.model_dump(exclude={"tool", "offset"})))
            continue

        if isinstance(intent, (ScheduleReadIntent, ScheduleChangeIntent)):
            if role != "admin":
                verb = "view" if isinstance(intent, ScheduleReadIntent) else "change"
                raise HTTPException(403, f"Only super admins can {verb} schedules.")
            if intent.market is None and intent.job is None:
                ask("要操作 A 股还是美股的策略调度？", "Which schedule do you mean, A-shares or US?")
            if intent.market and intent.job:
                ask("要修改策略调度还是指定的后台任务？", "Which scheduler job should I use?")
            job = intent.job or f"{intent.market}_stock"
            if isinstance(intent, ScheduleReadIntent):
                if intent.job and not any(task["name"] == job for task in (await call("list_cron_tasks"))["jobs"]):
                    ask("没有找到这个定时任务。你要查询哪一个任务？", "That scheduler job was not found. Which job should I show?")
                calls.append(PlannedCall("list_cron_tasks", {}, result_target=None if intent.market == "all" else job))
                continue

            if not intent.time and not intent.cron:
                ask("要把调度改到几点？请给出具体时间，例如 15:30。", "What time should the schedule run, for example 15:30?")
            if intent.time and intent.cron:
                ask("这次只改时间，还是也要修改执行日期规则？", "Change only the time, or also the calendar?")
            if intent.time:
                when = re.fullmatch(r"([01]?[0-9]|2[0-3]):([0-5][0-9])", intent.time)
                if not when:
                    ask("请提供 00:00 到 23:59 之间的时间。", "Enter a time between 00:00 and 23:59.")
            schedules = (await call("list_cron_tasks"))["jobs"]
            current = next((task["schedule"] for task in schedules if task["name"] == job), None)
            if current is None:
                raise HTTPException(422, f"No active crontab entry was found for {job}.")
            cron = intent.cron
            if intent.time:
                hour, minute = (int(value) for value in when.groups())
                cron = " ".join([str(minute), str(hour), *current.split()[2:]])
            schedule_key = next((key for key, name in SCHEDULE_JOBS.items() if name == job), f"{job}_cron")
            calls.append(PlannedCall("update_settings", {"patch": {"schedule_settings": {schedule_key: cron}}}))
            continue

        if isinstance(intent, (IndustryRankIntent, StrategyChartsIntent)):
            page = selected_page(intent)
            view_id = page["view"]

            if isinstance(intent, IndustryRankIntent):
                if not intent.basis or not quoted_in_conversation(intent.basis_reference):
                    ask("行业要按什么口径排名？例如页面原排名、持仓股票数、策略盈亏、收益率或胜率。",
                        "Rank industries by existing page rank, number of held stocks, profit, return ratio, or win rate?")
                required_table = "detail" if intent.basis == "holding_count" else "category"
                if required_table not in page["tables"]:
                    ask(f"{page['name_zh']}没有这个排名所需的行业表。要改查主策略，还是按持仓股票数排名？",
                        f"{page['title']} has no industry table for this metric. Use the main strategy or rank by held-stock count?")
                if (intent.top is not None and not 1 <= intent.top <= 10_000) or (
                    intent.limit is not None and not 1 <= intent.limit <= 200
                ):
                    ask("请指定有效的行业数量和每页行数。", "Specify a valid number of industries and rows per page.")
                query = industry_rank_query(intent, view_id)
                parameters = ComposedQueryInput(query=query, limit=10 if intent.limit is None else intent.limit)
                calls.append(PlannedCall("query_strategy_data", parameters.model_dump(exclude={"offset"})))
                continue

            if intent.selection == "catalog":
                calls.append(PlannedCall("list_views", {}, result_tool="chart_catalog", result_target=view_id))
                continue
            available = {item["kind"]: item["title"] for item in page["chart_catalog"]}
            kinds = list(available) if intent.selection == "all" else list(dict.fromkeys(intent.chart_ids))
            if not intent.selection or not kinds or any(kind not in available for kind in kinds):
                names = "、".join(available.values())
                ask(f"要查看哪张图？{page['name_zh']}可用图表包括 {names}。",
                    f"Which chart should I display? {page['title']} offers {', '.join(available.values())}.")
            if (intent.days is not None and not 1 <= intent.days <= 2000) or (
                intent.industries is not None and len(intent.industries) > 20
            ):
                ask("请检查图表范围：天数须在 1 到 2000 之间，最多可选 20 个行业。",
                    "Use a chart range of 1–2,000 days and select at most 20 industries.")
            for kind in kinds:
                arguments = {"view": view_id, "kind": kind}
                if intent.days is not None:
                    arguments["days"] = intent.days
                if intent.industries and kind == "pnl_trend":
                    arguments["industries"] = intent.industries
                if intent.include_figure:
                    arguments["include_figure"] = True
                chart = PlannedCall("get_chart", arguments, result_tool="chart_group")
                if chart not in calls:
                    calls.append(chart)
            continue

        view = selected_page(intent) if isinstance(intent, ComposedQueryIntent) else views.get(intent.view)
        if isinstance(intent, StrategyTableIntent) and intent.table == "catalog":
            if intent.row_number is not None:
                ask("要从哪张表选择这一行？", "Which table should I select this row from?")
            calls.append(PlannedCall("list_views", {}, result_tool="table_catalog", result_target=intent.view))
            continue
        if not view and not (isinstance(intent, StrategyResearchIntent) and intent.symbol and intent.steps is None):
            ask("要查看哪个页面？请指定 A 股或美股，以及主策略或动态策略。",
                "Which page should I use: A-share or US, main or dynamic strategy?")
        if isinstance(intent, (ComposedQueryIntent, StrategyResearchIntent)):
            if isinstance(intent, StrategyResearchIntent) and role != "admin":
                raise HTTPException(403, "Only super admins can run AI research.")
            try:
                query = StrategyQuery(view=view["view"] if view else None, steps=intent.steps) if intent.steps is not None else None
            except ValidationError:
                ask("需要一组有效的查询步骤，最多 8 步。", "Provide valid query steps, up to eight.")
            if query:
                fields = catalog.get("query_fields") or query_field_catalog()
                try:
                    try:
                        query = validate_query_fields(query, fields, require_ratio_units=True)
                    except UnknownQueryField as exc:
                        field = await repair_field(text, query, exc)
                        if not isinstance(field, str) or field not in exc.fields:
                            raise
                        query = validate_query_fields(exc.substitute(query, field), fields, require_ratio_units=True)
                except UnknownQueryField:
                    ask("这张表没有可用的对应字段。你想按哪个指标筛选或排序？",
                        "This table has no matching field. Which metric should I use to filter or sort?")
                except (InvalidDateFilter, InvalidRatioFilter):
                    raise
                except ValueError:
                    ask("目前无法连接这些查询步骤。你要先查询哪张表或哪类数据？",
                        "I couldn't connect these query steps. Which table or dataset should I start with?")
            if isinstance(intent, ComposedQueryIntent):
                try:
                    parameters = ComposedPageRequest(
                        tool="query_strategy_data", query=query, limit=10 if intent.limit is None else intent.limit,
                    )
                except ValidationError:
                    ask("每页行数须在 1 到 200 之间。", "The page size must be between 1 and 200.")
                calls.append(PlannedCall("query_strategy_data", parameters.model_dump(exclude={"tool", "offset"})))
                continue
            if intent.year_return and not intent.symbol:
                ask("要计算哪只股票的近一年涨幅？", "Which stock should I use for the rolling-year return?")
            research_prompt = text
            if (index := intent.request_history_index) is not None:
                if not last_clarification or index > len(history) or not history[index - 1].strip():
                    ask("请把原始分析目标和补充条件一起发给我。",
                        "Send the original analysis request with the additional details.")
                turns = (*history[index - 1:], text)
                research_prompt = "\n".join(turn.strip() for turn in turns if turn.strip())
                if len(research_prompt) > 8000:
                    ask("请把分析目标和补充条件简要合并到一条消息里。",
                        "Summarize the analysis request and additional details in one message.")
            arguments = {"view": intent.view, "kind": "custom_query", "prompt": research_prompt}
            if intent.symbol:
                arguments["symbol"] = intent.symbol.model_dump() if isinstance(intent.symbol, InstrumentReference) else intent.symbol
            if query:
                arguments["local_query"] = query.model_dump()
            if intent.year_return:
                arguments["year_return"] = True
            calls.append(PlannedCall(ANALYSIS, arguments))
            continue
        if intent.table is None:
            ask("要看哪张表？例如持仓明细、减仓明细或行业明细。",
                "Which table should I open, such as holdings, reductions, or industries?")
        if intent.table != "all" and intent.table not in view["tables"]:
            calls.append(PlannedCall("list_views", {}, result_tool="table_catalog",
                                     result_target=intent.view, unavailable=intent.table))
            continue
        row_number = intent.row_number if intent.limit in (None, 1) else None
        if row_number is not None and intent.table == "all":
            ask("要从哪张表选择这一行？", "Which table should I select this row from?")
        for table in view["tables"] if intent.table == "all" else [intent.table]:
            try:
                parameters = HoldingsPageRequest(
                    tool="query_table", view=intent.view, table=table, symbol=intent.symbol,
                    industry=intent.industry,
                    offset=row_number - 1 if row_number is not None else 0,
                    limit=1 if row_number is not None else (10 if intent.limit is None else intent.limit),
                )
            except ValidationError:
                ask("请检查表格筛选参数，每页行数须在 1 到 200 之间。",
                    "Check the table filters. The page size must be between 1 and 200.")
            exclude = {"tool", "offset"} if row_number is None else {"tool"}
            arguments = parameters.model_dump(exclude=exclude, exclude_none=True)
            calls.append(PlannedCall("query_table", arguments, row_number=row_number))
    return calls


def register_mobile_chat(server, session_claims):
    # The Dash entry point runs one process. Confirmations and job access are
    # bounded to the signed login session and expire across process restarts.
    pending: dict[str, Pending] = {}
    jobs: dict[str, TrackedJob] = {}
    planner_slots = asyncio.Semaphore(2)

    def require_https(request):
        if request.url.scheme == "https":
            return
        loopback = {"127.0.0.1", "::1", "localhost"}
        if request.url.hostname not in loopback or request.client is None or request.client.host not in loopback:
            raise HTTPException(403, "Open the Strategy Assistant over HTTPS.")

    def authorize(request, *, post=False):
        require_https(request)
        claims = session_claims()
        role, session = claims.get("role"), claims.get("sid")
        if not session or role not in {"user", "admin"}:
            raise HTTPException(401, "Sign in to continue.")
        if post:
            origin = urlsplit(request.headers.get("origin", ""))
            if origin.scheme != request.url.scheme or origin.netloc != request.headers.get("host"):
                raise HTTPException(403, "Invalid request origin.")
        return role, session

    def tracked_job(role, owner, job_id):
        job = jobs.get(job_id) if isinstance(job_id, str) and JOB_ID.fullmatch(job_id) else None
        if not job or job.owner != owner or job.expires <= monotonic():
            raise HTTPException(404, "This task was not found in the current session.")
        if job.kind != "backtest" and role != "admin":
            raise HTTPException(403, "Only super admins can view this task.")
        return job

    def backtest_in_conversation(owner, run_id):
        job = jobs.get(run_id)
        return bool(job and job.owner == owner and job.kind == "backtest" and job.expires > monotonic())

    def owned_job(request, job_id):
        role, owner = authorize(request)
        return role, tracked_job(role, owner, job_id)

    def remember_job(job_id, owner, *, kind, theme, analysis_kind=""):
        if not isinstance(job_id, str) or not JOB_ID.fullmatch(job_id):
            raise HTTPException(502, "MCP did not return a task ID.")
        now = monotonic()
        for key in list(jobs):
            if jobs[key].expires <= now:
                jobs.pop(key)
        jobs[job_id] = TrackedJob(owner, now + 86400, kind, theme, analysis_kind)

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
                      observed_instrument_ambiguous=False, scope_query=None):
        if action in ACCOUNT_WRITE:
            return arguments, arguments

        if action == ANALYSIS:
            allowed = {"view", "kind", "symbol", "prompt", "preset", "run_id", "local_query", "year_return"}
            arguments = {key: value for key, value in arguments.items() if value is not None}
            kind, view = arguments.get("kind"), arguments.get("view")
            term, prompt, preset = (arguments.get(key) for key in ("symbol", "prompt", "preset"))
            if set(arguments) - allowed or kind not in ("stock_analysis", "custom_query"):
                raise HTTPException(422, "Choose stock analysis or a custom query.")
            if view not in (None, "cn", "us", "cn_dynamic", "us_dynamic", "backtest"):
                raise HTTPException(422, "Choose a strategy view.")
            market = view.split("_", 1)[0] if view and view != "backtest" else None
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
                    if not last or (market and market != last.market):
                        raise ClarificationNeeded("Specify one stock symbol or company name for this analysis.")
                    try:
                        _, previous_symbol = await asyncio.to_thread(FileInfo.resolve_analysis_instrument, term, last.market)
                    except ValueError:
                        raise ClarificationNeeded("Specify one stock symbol or company name for this analysis.") from None
                    if previous_symbol != last.symbol.upper():
                        raise ClarificationNeeded("Specify one stock symbol or company name for this analysis.")
                    term, market = previous_symbol, last.market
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
                if chosen.get("requires_symbol", False) and not symbol:
                    raise ClarificationNeeded(
                        "这个分析预设需要一个标的。请输入股票名称或代码。"
                        if re.search(r"[\u3400-\u9fff]", message.text)
                        else "Enter a stock symbol for this analysis preset."
                    )
            research = {}
            if scope_query is not None:
                if not preset or "local_query" in arguments or "year_return" in arguments:
                    raise HTTPException(422, "Use one preset and the observed holdings filter.")
                data = await call("query_strategy_data", {
                    "query": scope_query.model_dump(mode="json"), "limit": ANALYSIS_SCOPE_PAGE_SIZE,
                })
                chinese = bool(re.search(r"[\u3400-\u9fff]", message.text))
                if not data["total"]:
                    raise ClarificationNeeded("没有持仓符合筛选条件，未生成分析确认卡。" if chinese else
                                              "No holdings match the filter. No analysis preview was prepared.")
                try:
                    symbols = analysis_scope_symbols(data)
                except ValueError as exc:
                    raise ClarificationNeeded("无法确定完整的分析标的，请缩小持仓筛选范围。" if chinese else
                                              "Unable to verify all matching instruments. Narrow the holdings filter.") from exc
                if symbol and symbols != [symbol]:
                    raise ClarificationNeeded("所选预设需要单只股票，请将筛选范围缩小到该股票。" if chinese else
                                              "Select a filter that matches only the stock required by this preset.")
                arguments.update(local_query=scope_query.model_dump(mode="json"), scope_symbols=symbols)
                research.update(local_data_count=len(symbols), scope_summary=analysis_scope_summary(scope_query, data, chinese))
            elif "local_query" in arguments or "year_return" in arguments:
                if kind != "custom_query" or view == "backtest" or (arguments.get("year_return") is True and not symbol):
                    raise HTTPException(422, "Use a strategy Custom Query and choose a stock for a rolling-year return.")
                if "year_return" in arguments and type(arguments["year_return"]) is not bool:
                    raise HTTPException(422, "Invalid rolling-year return option.")
                if "local_query" in arguments:
                    try:
                        query = StrategyQuery.model_validate(arguments["local_query"])
                    except ValidationError:
                        raise HTTPException(422, "Invalid local query for the AI summary.") from None
                    data = await call("query_strategy_data", {"query": query.model_dump(), "limit": 1})
                    research["local_data_count"] = data["total"]
                research["year_return"] = arguments.get("year_return", False)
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

    @server.get(PREFIX)
    async def page(request: Request):
        require_https(request)
        # A fresh document always references assets from this deployment.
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
        role, _ = authorize(request)
        return JSONResponse({"role": role}, headers={"Cache-Control": "no-store"})

    def pending_for(owner):
        item = pending.get(owner)
        return item if item and item.expires > monotonic() else None

    async def session_status(role, owner):
        item = pending_for(owner)
        tracked = [
            (job_id, job) for job_id, job in jobs.items()
            if job.owner == owner and job.expires > monotonic()
        ][-8:]
        current = []
        if tracked:
            async with connect_mcp(role) as session:
                for job_id, job in tracked:
                    state = await call_tool(session, *task_call(job, job_id))
                    current.append({"id": job_id, "kind": job.kind, "status": state["status"]})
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
        role, owner = authorize(request, post=True)
        if not message.text.strip():
            raise HTTPException(422, "Enter a message.")
        if "text/event-stream" not in request.headers.get("accept", ""):
            return await execute_message(role, owner, message)

        async def produce(emit):
            try:
                response = await execute_message(role, owner, message, emit)
            except HTTPException as exc:
                await emit("error", {"detail": exc.detail, "status": exc.status_code})
            else:
                await emit("result", response)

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
                    {"kind": job.kind, "id": job_id}
                    for job_id, job in jobs.items() if job.owner == owner and job.expires > monotonic()
                ][-8:]
                history = [item[:1500] for item in message.history]
                lookup_turns = (text, *history) if message.last_clarification else (text,)
                instrument_evidence = InstrumentEvidence()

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
                        data = await call(action.name, arguments)
                        evidence.add_result(action, data, lookup_turns)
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
                        outputs.append(output)
                    return {"results": outputs, "watches": watches, "scheduled_watches": scheduled_watches,
                            "streamed_charts": streamed_charts}

                def clarify(reply):
                    fallback = ("请补充你要查询的内容、页面或执行目标。" if chinese else
                                "Specify the information, page, or action you want.")
                    return {"reply": reply.strip()[:600] or fallback, "clarification": True,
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
                observed_scopes = []

                for remaining in range(iterations, 0, -1):
                    observed_lookup = instrument_evidence.lookup()
                    round_number = iterations - remaining + 1
                    if emit:
                        stage = ("Planning the request…" if round_number == 1 else
                                 f"Reviewing data · round {round_number} of {iterations}…")
                        await emit("stage", {"message": stage})
                    try:
                        async with planner_slots:
                            plan = await run_plan_round(
                                emit, round_number, message.text, history, tools, paths, recent, schedules, analysis_presets,
                                catalog, message.strategy_view, message.last_instrument,
                                pending_action.name if pending_action else None, last_backtest_id, last_scheduled_task,
                                settings=llm_settings, observations=observations[-8:], remaining_iterations=remaining,
                                last_clarification=message.last_clarification, observed_lookup=observed_lookup,
                                last_instrument_ambiguous=message.last_instrument_ambiguous,
                                observed_instrument_ambiguous=instrument_evidence.ambiguous,
                            )
                    except (ValidationError, InvalidPlan):
                        LOG.warning("Strategy Assistant generated an invalid plan.")
                        observations.append({"error": "The plan did not match the declared schema. Return a valid plan."})
                        continue

                    if plan.outcome == "clarify":
                        return clarify(plan.reply)
                    if plan.outcome == "observe" and remaining == 1:
                        break

                    session_actions = [action for action in plan.actions if isinstance(action, SessionIntent)]
                    if session_actions:
                        if len(plan.actions) != 1:
                            raise HTTPException(422, "Request session status or confirmation help on its own.")
                        if session_actions[0].intent == "session_status":
                            return await session_status(role, owner)
                        reply = "Select Confirm in the preview to submit the task." if pending_for(owner) else (
                            "No action is awaiting confirmation. Ask to start a task first."
                        )
                        return {"reply": reply}
                    try:
                        actions = await resolve_plan(
                            plan, call, catalog, role=role, text=text, repair_field=repair_field,
                            strategy_view=message.strategy_view, history=history,
                            last_scheduled_task=last_scheduled_task, observed_lookup=observed_lookup,
                            last_clarification=message.last_clarification,
                        )
                    except (InvalidDateFilter, InvalidRatioFilter) as exc:
                        if remaining > 1:
                            observations.append({"error": str(exc)})
                            continue
                        if isinstance(exc, InvalidRatioFilter):
                            return clarify("请明确筛选阈值及其单位（百分比或小数比例）。" if chinese else
                                           "Specify the filter threshold and its unit, percent or decimal ratio.")
                        return clarify("请确认要筛选的日期范围或月份。" if chinese else
                                       "Which date range or calendar month should I use?")
                    except ClarificationNeeded as exc:
                        return clarify(str(exc))
                    if any(action.name in ADMIN_READ | ADMIN_WRITE and action.name not in allowed for action in actions):
                        raise HTTPException(403, "Your role does not have access to this tool.")
                    if any(action.name not in offered for action in actions):
                        raise HTTPException(502, "The assistant selected a tool that MCP does not provide.")

                    confirmed_actions = [action for action in actions if action.name in WRITE]
                    if confirmed_actions:
                        if len(actions) != 1:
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
                        scope_query = None
                        if action.name == ANALYSIS and arguments.get("preset"):
                            matching_scopes = [query for query in observed_scopes if query.view == arguments.get("view")]
                            if len(matching_scopes) == 1:
                                scope_query = matching_scopes[0]
                            elif action.use_previous_query or matching_scopes:
                                if remaining > 1 and not matching_scopes:
                                    observations.append({"error": "Run one filtered holdings query for this view before preparing a scoped preset."})
                                    continue
                                return clarify("请明确要用于内置分析的一组持仓筛选条件。" if chinese else
                                               "Specify one holdings filter to use for this preset.")
                        if action.name == "run_cron_task" and arguments.pop("dry_run", False) is True:
                            data, _ = await preview(call, action.name, arguments, role, owner, message=message)
                            return {"results": [{"tool": "cron_preview", "data": data}]}
                        try:
                            data, arguments = await preview(
                                call, action.name, arguments, role, owner, message=message,
                                observed_lookup=observed_lookup, observed_instrument_ambiguous=instrument_evidence.ambiguous,
                                scope_query=scope_query,
                            )
                        except ClarificationNeeded as exc:
                            return clarify(str(exc))
                        except AmbiguousBacktestSymbol as exc:
                            return {"selection": {"term": exc.term, "request": message.text, "matches": exc.matches,
                                                  "analysis": action.name == ANALYSIS}}
                        now = monotonic()
                        for key in list(pending):
                            if pending[key].expires <= now:
                                pending.pop(key)
                        if len(pending) >= 256 and owner not in pending:
                            raise HTTPException(429, "Too many actions are awaiting confirmation. Try again in a moment.")
                        item = pending[owner] = Pending(uuid4().hex, action.name, arguments, now + 300, data, message.theme)
                        return {"reply": plan.reply[:600], "confirmation": {"id": item.id, "tool": action.name, **data},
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
                                observations.append({"tool": action.name, "error": str(exc.detail)[:220]})
                                continue
                            for output in result["results"]:
                                observations.append(planner_observation(output))
                                if action.name == "query_strategy_data":
                                    query = StrategyQuery.model_validate(action.arguments["query"])
                                    try:
                                        scope = validate_analysis_scope_query(query, query.view)
                                    except ValueError:
                                        pass
                                    else:
                                        if scope not in observed_scopes:
                                            observed_scopes.append(scope)
                        instrument_evidence.merge_round(round_evidence)
                        if not made_read:
                            observations.append({"error": "These reads were already attempted. Use their observations, "
                                                          "choose a different read, or ask the user what is missing."})
                        continue

                    round_evidence = InstrumentEvidence()
                    result = await execute_reads(actions, round_evidence)
                    instrument_evidence.merge_round(round_evidence)
                    reply = plan.reply[:600]
                    outputs = result["results"]
                    summarized = any("data" in item for item in observations)
                    if not summarized and len(outputs) == 1 and outputs[0]["tool"] == "get_scheduled_strategy_status":
                        state = outputs[0]["data"]
                        if chinese:
                            labels = {"completed": "日志记录显示已完成。", "error_in_log": "日志有异常记录，未见完成标记。",
                                      "unconfirmed": "日志尚不能确认这次执行是否完成。", "unavailable": "暂时无法读取对应的执行日志。"}
                        else:
                            labels = {"completed": "The log records a completed run.",
                                      "error_in_log": "The log records an error and no completion marker.",
                                      "unconfirmed": "The log does not confirm completion.",
                                      "unavailable": "The execution log is unavailable."}
                        reply = labels[state["status"]]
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
            raise HTTPException(502, "The assistant could not process this message. Try again shortly.") from None

    @server.post(PREFIX + "/cancel")
    async def cancel(request: Request, confirmation: Confirmation):
        _, owner = authorize(request, post=True)
        item = pending_for(owner)
        if not item or item.id != confirmation.id:
            raise HTTPException(409, "This preview has expired.")
        pending.pop(owner)
        return {"cancelled": True}

    @server.post(PREFIX + "/cron-preview")
    async def review_cron(request: Request, change: CronPreviewRequest):
        role, owner = authorize(request, post=True)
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
        return {"confirmation": {"id": updated.id, "tool": updated.name, **data}}

    @server.post(PREFIX + "/confirm")
    async def confirm(request: Request, confirmation: Confirmation):
        role, owner = authorize(request, post=True)
        item = pending_for(owner)
        if role != "admin" and (not item or item.name in ADMIN_WRITE):
            raise HTTPException(403, "Your role cannot confirm this action.")
        if not item or item.id != confirmation.id:
            raise HTTPException(409, "This preview expired or was already submitted. Start a new request.")
        if item.name in ACCOUNT_WRITE:
            raise HTTPException(422, "Submit the account fields from the account form.")
        if item.name == "run_cron_task" and item.preview["needs_review"]:
            raise HTTPException(422, "Review the scheduled task parameters before confirming.")
        pending.pop(owner)
        try:
            async with connect_mcp(role) as session:
                if item.name == BACKTEST:
                    result = await call_tool(session, BACKTEST, item.arguments)
                    if result.get("status") == "busy":
                        raise HTTPException(409, "Backtest capacity is full. Wait for a running backtest to finish.")
                    job_id = result.get("run_id")
                    remember_job(job_id, owner, kind="backtest", theme=item.theme)
                    return {"job": {**result, "job_id": job_id, "kind": "backtest"}}
                if item.name == ANALYSIS:
                    result = await call_tool(session, ANALYSIS, item.arguments)
                    remember_job(result.get("job_id"), owner, kind="analysis", theme=item.theme,
                                 analysis_kind=item.arguments["kind"])
                    return {"job": result}
                if item.name == "run_cron_task":
                    check = await call_tool(session, item.name, {**item.arguments, "dry_run": True})
                    resolved = {key: check[key] for key in ("task", "args")}
                    if any(resolved[key] != item.preview[key] for key in ("task", "args")):
                        raise HTTPException(409, "The task configuration changed. Request a new preview.")
                    result = await call_tool(session, item.name, {"name": resolved["task"], "args": resolved["args"]})
                    remember_job(result.get("job_id"), owner, kind="cron", theme=item.theme)
                    return {"job": result}
                previous_schedules = item.preview.get("previous_schedules", {})
                if previous_schedules:
                    tasks = await call_tool(session, "list_cron_tasks")
                    live = {task["name"]: task["schedule"] for task in tasks["jobs"]}
                    if any(live.get(name) != value for name, value in previous_schedules.items()):
                        raise HTTPException(409, "The crontab changed. Request a new preview.")
                try:
                    saved = await call_tool(session, item.name, item.arguments)
                except HTTPException as exc:
                    if not previous_schedules or exc.detail != "Error executing tool update_settings":
                        raise
                    raise HTTPException(
                        exc.status_code, "MCP could not save the schedule. Check the current schedule before retrying.",
                    ) from exc
                try:
                    current = await call_tool(session, "get_settings")
                    saved["verified"] = current["revision"] == saved["revision"]
                except Exception:
                    saved["verified"] = False
                return {"saved": saved}
        except HTTPException:
            raise
        except Exception as exc:
            LOG.warning("Mobile chat confirmation failed: %s", type(exc).__name__)
            raise HTTPException(502, "The result could not be confirmed. Check the task status before retrying.") from None

    @server.post(ACCOUNT_CONFIRM_PATH)
    async def confirm_account(request: Request, confirmation: AccountConfirmation):
        role, owner = authorize(request, post=True)
        if role != "admin":
            raise HTTPException(403, "Only super admins can manage users.")
        item = pending_for(owner)
        if not item or item.id != confirmation.id or item.name not in ACCOUNT_WRITE:
            raise HTTPException(409, "This account preview expired or was already submitted. Start a new request.")
        if item.name == "reset_dash_user_password" and confirmation.expires_at is not None:
            raise HTTPException(422, "Expiry can be set when creating a user.")
        arguments = {"username": confirmation.username, "password": confirmation.password.get_secret_value()}
        if item.name == "create_dash_user" and confirmation.expires_at is not None:
            arguments["expires_at"] = confirmation.expires_at.isoformat()
        pending.pop(owner)
        try:
            async with connect_mcp(role) as session:
                result = await call_tool(session, item.name, arguments)
        except HTTPException as exc:
            if exc.status_code == 422:
                if owner not in pending and item.expires > monotonic():
                    pending[owner] = item
                rejection = str(exc.detail).removeprefix(f"Error executing tool {item.name}: ")
                if rejection == "User account not found.":
                    raise HTTPException(404, "User account not found.") from None
                if rejection == "That username is already in use.":
                    raise HTTPException(409, "That username is already in use.") from None
                raise HTTPException(422, "The account operation was rejected. Check the fields and username.") from None
            raise HTTPException(502, "Could not verify the account operation. Check the Users page before retrying.") from None
        except Exception as exc:
            LOG.warning("Account confirmation failed: %s", type(exc).__name__)
            raise HTTPException(502, "Could not verify the account operation. Check the Users page before retrying.") from None
        if not isinstance(result.get("user"), dict):
            raise HTTPException(502, "Could not verify the account operation. Check the Users page before retrying.")
        return JSONResponse({"saved": True}, headers={"Cache-Control": "no-store"})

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
    async def status(request: Request, job_id: str):
        role, job = owned_job(request, job_id)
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

    @server.get(PREFIX + "/scheduled-logs/{task}/events")
    async def scheduled_log_events(request: Request, task: ScheduledTask):
        role, _ = authorize(request)
        if role != "admin":
            raise HTTPException(403, "Only super admins can watch scheduled execution logs.")

        async def watch(emit):
            try:
                async with connect_mcp(role) as session:
                    state = await call_tool(session, SCHEDULED_LOG_WATCH, {"task": task}, emit=emit, watch=True)
                    await emit("complete", state)
            except Exception as exc:
                LOG.warning("Scheduled log watch failed: %s", type(exc).__name__)
                await emit("unavailable", {})

        return stream_events(watch, {"complete", "unavailable"}, session_claims)

    @server.get(PREFIX + "/jobs/{job_id}/events")
    async def events(request: Request, job_id: str):
        role, job = owned_job(request, job_id)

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
