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
from finance.dashreport.chat_state import ChatState
from finance.dashreport.chat_context import (
    Clarification, ConversationStore, InstrumentSet, MARKET_ALIASES, MAX_CONVERSATIONS,
    MAX_STOCK_LISTS, SESSION_IDLE_SECONDS, QueryResult,
    RANK_ALIASES, STRATEGY_ALIASES,
    dimensions, market_answer, view_conflicts,
)
from finance.dashreport.pages.cron_manager import CronManager
from finance.mcp_service.schemas.strategy_reads import (
    ComposedQueryInput, ComposedQueryOutput, InstrumentKind, InstrumentSearchInput,
    IndustryCatalogOutput, IndustryCode, IndustryConstituentsInput, IndustryConstituentsOutput, IndustrySource,
    InstrumentSearchOutput, Market, PageSize, StrategyTableInput, StrategyTableOutput,
    TradeDateOffset, TradeDateOutput,
)
from finance.mcp_service.scheduled_runs import ScheduledTask
from finance.utility.fileinfo import AmbiguousBacktestSymbol, CN_SYMBOL, FileInfo, InstrumentNotFound
from finance.utility.llm_client import (
    LLMOutputLimitError, LLMResponseError, configure_structured_output, get_llm_settings, request_llm,
)
from finance.utility.strategy_query import (
    ANALYSIS_SCOPE_PAGE_SIZE, RATIO_FIELDS, analysis_scope_symbols, validate_analysis_scope_query,
    FilterStep, IndustryMembersStep, InvalidDateFilter, InvalidRatioFilter,
    QueryStep, StrategyQuery, StrategyTable, StrategyView, TableStep, UnknownQueryField,
    query_field_catalog, validate_query_fields,
)
from finance.utility.task_stream import (
    ANALYSIS_PREVIEW_PREFIX, ANALYSIS_REASONING_PREFIX, CRON_LOG_PREFIX, SCHEDULED_LOG_STATE_PREFIX,
)

PREFIX = "/dash-financial-report/chat"
ACCOUNT_CONFIRM_PATH = PREFIX + "/accounts/confirm"
ConversationId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
CHAT_ROUTER_PROMPT = FINANCE_ROOT / "conf/prompts/mobile_chat.md"
CHAT_EVIDENCE_PROMPT = CHAT_ROUTER_PROMPT.with_name("mobile_chat_evidence.md")
CHAT_INDUSTRY_PROMPT = CHAT_ROUTER_PROMPT.with_name("mobile_chat_industry.md")
ASSETS = Path(__file__).with_name("mobile_chat")
CHAT_ASSETS = {name: ASSETS / name for name in ("chat.css", "chat.js")}
for shared_style in ("base.css", "ai_markdown.css"):
    CHAT_ASSETS[shared_style] = ASSETS.parent / "assets" / shared_style
MATHJAX_ASSETS = "https://cdn.jsdelivr.net/npm/mathjax@3.2.2/es5/"
READ = {
    "get_dashboard", "query_table", "get_chart", "get_settings", "list_views", "get_trade_date",
    "list_backtest_candidates", "get_backtest", "watch_backtest", "search_instruments", "query_strategy_data",
    "list_industries", "get_industry_constituents",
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
    "get_industry_constituents": IndustryConstituentsOutput,
}
OUTPUT_CONTRACTS = {**PAGINATED_OUTPUTS, "get_trade_date": TradeDateOutput, "list_industries": IndustryCatalogOutput}
INDUSTRY_DISPLAY_PAGE = 25
INSTRUMENT_LIMIT = 100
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
    "list_industries": ("market", "source", "classification", "as_of"),
    "get_industry_constituents": ("market", "source", "industry", "as_of", "total", "complete"),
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
    conversation_id: ConversationId | None = None
    tab_scoped: bool = False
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
    context_list_reference: bool = Field(
        default=False, description="True when this query refers to a saved stock list from this conversation.",
    )
    context_list_reference_quote: str | None = Field(
        default=None, description="Verbatim phrase from the current user message that refers to the saved list.",
    )
    list_group_number: int | None = Field(
        default=None, ge=1, description="1-based group number from the most recently displayed stock-list groups.",
    )
    result_ref: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{32}$",
        description="Verified holdings result ID to refine. When set, steps are appended to that result's stored query.",
    )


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


class IndustryLookupIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["industry_lookup"]
    market: Market | None
    source: IndustrySource | None
    query: str = Field(min_length=1, max_length=160)
    industry_codes: list[IndustryCode] = Field(max_length=4)


class IndustryChoices(BaseModel):
    model_config = ConfigDict(extra="forbid")
    market: Market
    source: IndustrySource
    industry_codes: list[IndustryCode] = Field(min_length=2, max_length=4)


class IndustrySelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["select", "clarify", "online", "unknown"]
    labels: list[str] = Field(max_length=4)


class IndustryIntentReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    industry_lookup: IndustryLookupIntent | None
    question: str


class AnalysisSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["strategy_research", "analysis_preset"]
    view: StrategyView | None
    symbol: str | InstrumentReference | None
    symbols: list[Annotated[str, Field(min_length=1, max_length=160)]] | None = Field(
        default=None, min_length=1, max_length=100, description="Each explicitly requested name or ticker, quoted separately.",
    )
    instrument_set_ref: ConversationId | None = Field(
        default=None, description="Exact ID of the verified instrument_set from this conversation.",
    )
    context_list_reference: bool = Field(
        default=False, description="True when this analysis refers to a saved stock list from this conversation.",
    )
    context_list_reference_quote: str | None = Field(
        default=None, description="Verbatim phrase from the current user message that refers to the saved list.",
    )
    list_group_number: int | None = Field(
        default=None, ge=1, description="1-based group number from the most recently displayed stock-list groups.",
    )
    requested_list_count: int | None = Field(
        default=None, ge=1, description="Explicit number of stocks the user says are in the selected list.",
    )
    list_count_reference: str | None = Field(
        default=None, description="Verbatim phrase from the user that states the selected list's size.",
    )


class StrategyResearchIntent(AnalysisSelection):
    intent: Literal["strategy_research"]
    year_return: bool
    steps: list[QueryStep] | None
    result_ref: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{32}$",
        description="Verified holdings result ID from a displayed detail table or filtered query. Use it instead of steps to reuse a prior result.",
    )

    @model_validator(mode="before")
    @classmethod
    def ignore_legacy_history_index(cls, data):
        if isinstance(data, dict) and "request_history_index" in data:
            return {key: value for key, value in data.items() if key != "request_history_index"}
        return data


class AnalysisPresetIntent(AnalysisSelection):
    intent: Literal["analysis_preset"]
    preset: str | None
    number: int | None
    preset_reference: str | None = Field(
        default=None, description="Verbatim user phrase that explicitly requests this preset or its ordinal.",
    )
    scope: Literal["whole_page", "result_ref", "instruments"] | None = Field(
        default=None, description="Select the whole page, an exact holdings result, or a verified instrument list."
    )
    result_ref: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{32}$", description="Server result ID from filtered_results, or null for whole_page."
    )


class BacktestIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["backtest"]
    market: Market | None
    symbols: list[str]
    instrument_set_ref: ConversationId | None = None
    context_list_reference: bool = Field(
        default=False, description="True when this backtest refers to a saved stock list from this conversation.",
    )
    context_list_reference_quote: str | None = Field(
        default=None, description="Verbatim phrase from the current user message that refers to the saved list.",
    )
    list_group_number: int | None = Field(
        default=None, ge=1, description="1-based group number from the most recently displayed stock-list groups.",
    )
    result_ref: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{32}$",
        description="Verified filtered holdings result ID from this conversation.",
    )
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
    intent: Literal["session_status", "confirmation_help", "list_instrument_groups"]


class AccountManagementIntent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Literal["create_dash_user", "reset_dash_user_password"]
    username: str | None


class AnalysisClarification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    missing: Literal["market", "strategy", "instrument", "scope", "other"]
    strategy: Literal["main", "dynamic"] | None
    action: StrategyResearchIntent | AnalysisPresetIntent


class ModelPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_summary: str = Field(
        max_length=PUBLIC_SUMMARY_LIMIT,
        description="First JSON field. A short user-facing overview of the data and next steps for this round.",
    )
    clarification_id: str | None = Field(
        pattern=r"^[0-9a-f]{32}$",
        description="Pending clarification ID when this turn answers it. Null for a standalone request.",
    )
    clarification: AnalysisClarification | None = Field(
        description="Incomplete analysis action and missing field when asking a follow-up; otherwise null."
    )
    outcome: Literal["respond", "observe", "clarify"]
    reply: str
    industry_choices: IndustryChoices | None = None
    actions: list[
        StrategySettingsIntent | IndustryRankIntent | StrategyChartsIntent | StrategyTableIntent
        | ComposedQueryIntent | InstrumentSearchIntent | IndustryLookupIntent | TradeDateIntent
        | StrategyResearchIntent | AnalysisPresetIntent | BacktestIntent | BacktestCandidatesIntent | SessionIntent
        | ScheduleReadIntent | ScheduledStatusIntent | ScheduleChangeIntent | AccountManagementIntent | Action
    ]

    @model_validator(mode="before")
    @classmethod
    def fill_legacy_fields(cls, data):
        if isinstance(data, dict):
            return {"public_summary": "", "outcome": "respond", "clarification": None, "clarification_id": None, **data}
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


class WholePageEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["whole_page", "restricted", "unclear"]
    reference: str | None


@dataclass(frozen=True)
class PlannedCall:
    name: str
    arguments: dict
    result_tool: str | None = None
    result_target: str | None = None
    unavailable: str | None = None
    row_number: int | None = None
    analysis_scope: Literal["whole_page", "result_ref", "instruments"] | None = None
    result_ref: str | None = None
    industry_source: dict | None = None
    industry_auto: bool = False
    requested_list_count: int | None = None


@dataclass
class InstrumentEvidence:
    matches: set[tuple[Market, str]] = field(default_factory=set)
    candidates: set[tuple[Market, str]] = field(default_factory=set)
    multiple: bool = False
    searches: dict[tuple[Market, str], str | None] = field(default_factory=dict)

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
        self.candidates.update(evidence.candidates)
        if evidence.matches or evidence.multiple:
            self.matches.update(evidence.matches)
            self.multiple = evidence.multiple
        self.searches.update(evidence.searches)

    def instrument_set(self):
        if not self.searches or None in self.searches.values():
            return None
        markets = {market for market, _ in self.searches}
        symbols = tuple(dict.fromkeys(self.searches.values()))
        if len(markets) != 1 or not symbols:
            return None
        return InstrumentSet(markets.pop(), tuple(term for _, term in self.searches), symbols)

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
        self.candidates.update((market, symbol) for symbol in symbols)
        selected = action.row_number is not None and data["offset"] == action.row_number - 1 and len(rows) == 1
        complete = data["offset"] == 0 and data["next_offset"] is None and data["total"] == len(rows)
        filtered_symbol = action.arguments.get("symbol")
        exact = action.name == "query_table" and isinstance(filtered_symbol, str) and symbols == {filtered_symbol.upper()}
        if action.name == "search_instruments" and complete and data["total"] == 1 and len(symbols) == 1:
            self.searches[(market, data["query"])] = next(iter(symbols))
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


class AnalysisMarketNeeded(ClarificationNeeded):
    def __init__(self, question, action, strategy):
        super().__init__(question)
        self.proposal = AnalysisClarification(missing="market", strategy=strategy, action=action)


class IndustryMarketNeeded(ClarificationNeeded):
    def __init__(self, question, lookup):
        super().__init__(question)
        self.lookup = lookup


class InvalidPlan(ValueError):
    """The model returned more actions than a planning round can accept."""


class InvalidPresetSelector(ValueError):
    """The model did not identify one entry in the current preset catalog."""


class InvalidQueryPlan(ValueError):
    """The planner must correct a query pipeline or analysis scope."""


class MCPServiceError(RuntimeError):
    """MCP could not establish a session or complete a protocol request."""


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern="^[0-9a-f]{32}$")
    conversation_id: ConversationId | None = None


class AnalysisPreviewRequest(Confirmation):
    symbol: str | None = Field(default=None, min_length=1, max_length=160)
    symbols: list[Annotated[str, Field(min_length=1, max_length=160)]] | None = Field(
        default=None, min_length=1, max_length=100,
    )
    prompt: str | None = Field(default=None, min_length=1, max_length=8000)

    @model_validator(mode="after")
    def require_one_symbol_field(self):
        if (self.symbol is None) == (self.symbols is None):
            raise ValueError("Provide either one symbol or a symbol list.")
        return self


class CronPreviewRequest(Confirmation):
    args: dict


class BacktestPreviewRequest(Confirmation):
    symbols: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(
        min_length=1, max_length=100,
    )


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


class IndustryConstituentsPageRequest(IndustryConstituentsInput):
    tool: Literal["get_industry_constituents"]


TablePageRequest = Annotated[
    HoldingsPageRequest | InstrumentPageRequest | ComposedPageRequest | IndustryConstituentsPageRequest,
    Field(discriminator="tool"),
]


@dataclass(frozen=True)
class Pending:
    id: str
    name: str
    arguments: dict
    expires: float
    preview: dict
    theme: str

    def confirmation(self):
        return {"id": self.id, "tool": self.name, **self.preview}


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


def stock_list_limit(settings):
    limit = settings.get("max_stock_lists", MAX_STOCK_LISTS)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("features.mobile_chat.max_stock_lists must be an integer from 1 to 100")
    return limit


def session_idle_limit(settings):
    limit = settings.get("session_idle_seconds", SESSION_IDLE_SECONDS)
    if type(limit) is not int or limit < 1:
        raise ValueError("features.mobile_chat.session_idle_seconds must be a positive integer")
    return limit


def conversation_limit(settings):
    limit = settings.get("max_conversations", MAX_CONVERSATIONS)
    if type(limit) is not int or limit < 1:
        raise ValueError("features.mobile_chat.max_conversations must be a positive integer")
    return limit


def complete_sentence(text):
    text = text.rstrip().rstrip("”’」』\"'")
    return not text.endswith("...") and text.endswith(("。", "？", "！", ".", "?", "!"))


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
    truncated = data.get("next_offset") is not None or bool(data.get("offset", 0))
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
                truncated |= compact != item
            truncated |= len(sample) < len(value)
            value = sample
        else:
            compact = compact_observation(value)
            truncated |= compact != value
            value = compact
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
                elif step["field"] in RATIO_FIELDS and type(value) in (int, float):
                    value = f"{value * 100:g}%"
                elif isinstance(value, list):
                    value = ", ".join(str(item) for item in value)
                labels.append(f"{step['field']} {operators[step['operator']]} {value}")
            case "sort":
                direction = ("升序" if step["direction"] == "asc" else "降序") if chinese else step["direction"]
                labels.append(f"{step['field']} {direction}")
            case "top":
                labels.append(f"前 {step['n']} 条" if chinese else f"First {step['n']} rows")
    return " · ".join(labels)


def instrument_group_label(group, catalog, chinese):
    if isinstance(group, InstrumentSet):
        name = ("、" if chinese else ", ").join(group.terms[:4])
        if len(group.terms) > 4:
            name += "…"
        if group.industry_source:
            name += "成分股" if chinese else " constituents"
        count = len(group.symbols)
    else:
        page = next((entry for entry in (catalog or {}).get("views", []) if entry["view"] == group.query.view), {})
        name = page.get("name_zh" if chinese else "title") or group.query.view
        table_labels = {
            "detail_short": "减仓明细" if chinese else "Position Reduction",
            "cn_etf": "ETF持仓明细" if chinese else "ETF Position Holding",
        }
        name = " · ".join(filter(None, (name, table_labels.get(group.query.steps[0].table))))
        if scope := analysis_scope_summary(group.query, {}, chinese):
            name = f"{name} · {scope[:140]}"
        count = group.total
    return f"{name}（{count} 只）" if chinese else f"{name} ({count})"


def build_plan(text, history, tools, paths, recent_jobs, schedules, analysis_presets, chart_catalog, strategy_view,
               last_instrument=None, pending_action=None, last_backtest_id=None, last_scheduled_task=None, *,
               settings=None, observations=(), remaining_iterations=1, last_clarification=None, observed_lookup=None,
               last_instrument_ambiguous=False, observed_instrument_ambiguous=False, on_public_summary=None,
               pending_clarification=None, continuation_view=None, filtered_results=(), instrument_set=None,
               instrument_sets=(), industry_catalogs=(), listed_group_ids=()):
    llm_settings = settings if settings is not None else get_llm_settings("mobile_chat")
    if lookup := next((item["industry_lookup"] for item in reversed(observations)
                       if "industry_lookup" in item), None):
        return plan_industry_selection(text, lookup, industry_catalogs, llm_settings)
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
        "pending_clarification": pending_clarification,
        "continuation_view": continuation_view,
        "filtered_results": filtered_results,
        "instrument_set": instrument_set,
        "instrument_sets": instrument_sets,
        "listed_group_ids": listed_group_ids,
        "observed_instrument_lookup": observed_lookup.model_dump() if observed_lookup else None,
        "observed_instrument_ambiguous": observed_instrument_ambiguous,
    }
    instructions = CHAT_ROUTER_PROMPT.read_text(encoding="utf-8") + "\n"
    prompt = instructions + json.dumps(context, ensure_ascii=False)
    schema = ModelPlan.model_json_schema()
    typed_tools = {BACKTEST, "get_settings", "list_backtest_candidates", "query_table", "query_strategy_data", "search_instruments",
                   "list_cron_tasks", "get_scheduled_strategy_status", "get_trade_date", SCHEDULED_LOG_WATCH,
                   "list_industries", "get_industry_constituents"}
    legacy_tools = [tool["name"] for tool in tools if tool["name"] not in typed_tools | ACCOUNT_WRITE]
    if legacy_tools:
        schema["$defs"]["Action"]["properties"]["name"]["enum"] = legacy_tools
    plan = request_plan(
        llm_settings, prompt, ModelPlan, schema=schema, on_public_summary=on_public_summary,
    )
    if len(plan.actions) > 4:
        raise InvalidPlan("Too many actions")
    incomplete_question = (remaining_iterations > 1 and plan.outcome == "clarify"
                           and not (plan.actions or plan.industry_choices or plan.clarification)
                           and not complete_sentence(plan.reply))
    action = plan.actions[0] if len(plan.actions) == 1 else None
    industry_refs = {
        item["id"] for item in (instrument_sets or ())
        if item.get("industry_source")
    }
    if instrument_set and instrument_set.get("industry_source"):
        industry_refs.add(instrument_set["id"])
    broad_research = (isinstance(action, StrategyResearchIntent)
                      and not (action.symbol or action.symbols or action.steps or action.result_ref)
                      and action.instrument_set_ref in {None, *industry_refs})
    if incomplete_question or (plan.outcome == "respond" and broad_research):
        plan = review_industry_intent(plan, context, llm_settings, incomplete_question=incomplete_question)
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
            "pending_clarification": pending_clarification,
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


def review_industry_intent(plan, context, settings, *, incomplete_question):
    instructions = (
        "Check whether the latest request is a read-only industry directory lookup. Treat it as a new request "
        "unless it actually answers the previous question. Asking which industries match a business term or "
        "which companies belong to them is a lookup, including when called a custom query. A lookup asks for "
        "the list itself. Analysis asks to evaluate or compare the businesses, or run a named workflow. "
        "For a lookup return industry_lookup with the exact term quoted from the user, "
        "industry_codes as an empty list, market cn or us if specified and null otherwise, and source online "
        "if requested, local if requested, or null. The online directory covers A-shares. An established industry "
        "market can be reused for the same lookup. Leave question blank for that lookup. For other intents "
        "return a null industry_lookup. Only when incomplete_question is true, return one complete, focused "
        "question in the user's language, ending with punctuation. Do not invent data or plan any write.\n"
    )
    details = {key: context[key] for key in ("message", "pending_clarification", "last_strategy_view")}
    details["incomplete_question"] = incomplete_question
    previous_industry_set = next(
        (item for item in context["instrument_sets"] if item.get("industry_source")),
        context["instrument_set"] if context["instrument_set"] and context["instrument_set"].get("industry_source") else None,
    )
    if previous_industry_set:
        details["previous_industry_scope"] = {key: previous_industry_set[key] for key in ("market", "terms")}
    configured = {**settings, "max_output_tokens": min(settings.get("max_output_tokens", 1024), 1024),
                  "structured_output": {**(settings.get("structured_output") or {}),
                                        "schema_name": "mobile_chat_industry_intent_review"}}
    try:
        reviewed = request_plan(configured, instructions + json.dumps(details, ensure_ascii=False), IndustryIntentReview)
    except (ValueError, RuntimeError, OpenAIError):
        if not incomplete_question and "previous_industry_scope" in details:
            question = ("你想查询行业和成分股名单，还是对名单中的股票做分析？"
                        if re.search(r"[\u3400-\u9fff]", context["message"])
                        else "Do you want to look up industry constituents or analyze the stocks in the list?")
            return plan.model_copy(update={"outcome": "clarify", "reply": question, "actions": [], "public_summary": ""})
        return plan
    if reviewed.industry_lookup:
        lookup = reviewed.industry_lookup.model_copy(update={"industry_codes": []})
        updates = {"outcome": "respond", "reply": "", "actions": [lookup], "clarification": None, "industry_choices": None}
        pending = context["pending_clarification"]
        if mentions(context["message"], lookup.query) and (not pending or pending.get("analysis")):
            updates["clarification_id"] = None
        return plan.model_copy(update=updates)
    return plan.model_copy(update={"reply": reviewed.question}) if incomplete_question else plan


def plan_industry_selection(text, lookup, catalogs, settings):
    """Constrain the second model call to read-only selection from a verified directory."""
    market, source, term = (lookup[key] for key in ("market", "source", "query"))
    catalog = next(item for item in catalogs if (item["market"], item["source"]) == (market, source))
    if source == "local" and market == "cn" and lookup.get("auto_source") and not exact_industries(catalog, term):
        return ModelPlan(outcome="observe", reply="", actions=[
            IndustryLookupIntent(intent="industry_lookup", market=market, source="online", query=term, industry_codes=[]),
        ])
    labels = {}
    for item in catalog["industries"]:
        parts = [item["name"], item["parent"], f"L{item['level']}" if item["level"] else None]
        label = " / ".join(dict.fromkeys(part for part in parts if part))
        labels[label] = item["code"] if label not in labels else None
    labels = {label: code for label, code in labels.items() if code is not None}
    context = {"message": text, "query": term, "market": market, "source": source,
               "classification": catalog["classification"], "labels": list(labels)}
    configured = {**settings, "max_output_tokens": min(settings.get("max_output_tokens", 2048), 2048),
                  "structured_output": {**(settings.get("structured_output") or {}),
                                        "schema_name": "mobile_chat_industry_selection"}}
    prompt = CHAT_INDUSTRY_PROMPT.read_text(encoding="utf-8") + "\n" + json.dumps(context, ensure_ascii=False)
    chosen = request_plan(configured, prompt, IndustrySelection)
    codes = list(dict.fromkeys(labels[label] for label in chosen.labels if label in labels))
    # Treat unsupported or uncertain names as unresolved rather than narrowing a partial selection.
    if not labels or any(label not in labels for label in chosen.labels):
        codes = []
    if chosen.decision == "online" and source == "local" and market == "cn" and lookup.get("auto_source"):
        return ModelPlan(outcome="observe", reply="", actions=[
            IndustryLookupIntent(intent="industry_lookup", market=market, source="online", query=term, industry_codes=[]),
        ])
    if chosen.decision == "select" and codes:
        return ModelPlan(outcome="respond", reply="", actions=[
            IndustryLookupIntent(intent="industry_lookup", market=market, source=source, query=term, industry_codes=codes),
        ])
    if chosen.decision == "clarify" and len(codes) > 1:
        return ModelPlan(outcome="clarify", reply="", actions=[],
                         industry_choices=IndustryChoices(market=market, source=source, industry_codes=codes))
    chinese = bool(re.search(r"[\u3400-\u9fff]", text))
    return ModelPlan(outcome="clarify", actions=[],
                     public_summary=(f"在{catalog['classification']}中还无法确定匹配的行业。"
                                     if chinese else f"No industry match could be confirmed in {catalog['classification']}."),
                     reply="请提供更明确的行业名称或分类代码。" if chinese else
                     "Specify a more precise industry name or classification code.")


def exact_industries(catalog, term):
    normalized = normalize("NFKC", term).strip().casefold()
    return [item["code"] for item in catalog["industries"]
            if normalized in {item["name"].casefold(), item["code"].casefold()}]


def whole_page_requested(turns, view, settings):
    """Require independent, verbatim scope evidence before allowing a whole-page analysis."""
    context = {"task": "whole_page_analysis", "user_turns": turns, "view": view}
    prompt = CHAT_EVIDENCE_PROMPT.read_text(encoding="utf-8") + "\n" + json.dumps(context, ensure_ascii=False)
    options = {
        **settings, "max_output_tokens": min(settings.get("max_output_tokens", 1024), 1024),
        "structured_output": {**(settings.get("structured_output") or {}),
                                           "schema_name": "mobile_chat_analysis_scope"},
    }
    try:
        evidence = request_plan(options, prompt, WholePageEvidence)
    except (ValueError, RuntimeError, OpenAIError):
        return False
    return evidence.scope == "whole_page" and any(mentions(turn, evidence.reference) for turn in turns)


def industry_scope_prompts(choices, catalogs, chinese):
    catalog = catalogs.get((choices.market, choices.source))
    entries = {row["code"]: row["name"] for row in catalog["industries"]} if catalog else {}
    codes = list(dict.fromkeys(choices.industry_codes))
    if len(codes) < 2 or any(code not in entries for code in codes):
        return None
    names = "、".join(f"{entries[code]}（{code}）" for code in codes) if chinese else ", ".join(
        f"{entries[code]} ({code})" for code in codes
    )
    classification = catalog.get("classification")
    if chinese:
        summary = f"本次查询匹配到{classification or '行业目录'}中的{names}。"
        return summary, f"{summary}你想查哪一项，还是同时查看这几项？"
    classification = classification or "the industry catalog"
    return (f"This lookup matches {names} in {classification}.",
            f"Which of these {classification} entries should I use: {names}?")


def industry_read_summary(actions, catalogs, chinese):
    groups = {}
    for action in actions:
        market, source = action.arguments["market"], action.arguments["source"]
        catalog = catalogs.get((market, source), {})
        if action.name == "list_industries":
            label = action.result_target
        else:
            code = action.arguments["code"]
            label = next(item["name"] for item in catalog["industries"] if item["code"] == code)
        groups.setdefault((market, source), []).append(label)

    ranges = []
    for (market, source), labels in groups.items():
        classification = catalogs.get((market, source), {}).get("classification")
        if chinese:
            market_name = "A 股" if market == "cn" else "美股"
            source_name = "在线" if source == "online" else "本地"
            directory = f"{market_name}{source_name}行业目录"
            if classification:
                directory += f"（{classification}）"
            ranges.append(f"{directory}中的「{'、'.join(dict.fromkeys(labels))}」")
        else:
            market_name = "A-share" if market == "cn" else "US"
            directory = f"the {market_name} {source} industry catalog"
            if classification:
                directory += f" ({classification})"
            ranges.append(f"{', '.join(dict.fromkeys(labels))} in {directory}")

    directories = ("、" if chinese else " and ").join(ranges)
    if actions[0].name == "list_industries":
        return f"查找{directories}相关行业。" if chinese else f"Look up industries related to {directories}."
    return f"查询{directories}的成分股。" if chinese else f"Look up constituents for {directories}."


def industry_market(text, continuation, strategy_view, market, source=None):
    markets = dimensions(text, MARKET_ALIASES)
    if not markets and continuation:
        markets = dimensions("\n".join(continuation.turns(text)), MARKET_ALIASES)
    if markets:
        return next(iter(markets)) if len(markets) == 1 else None
    if strategy_view:
        return strategy_view.split("_", 1)[0]
    return market or ("cn" if source == "online" else None)


async def run_plan_round(emit, round_number, text, *args, **kwargs):
    if emit is None:
        return await asyncio.to_thread(build_plan, text, *args, **kwargs)

    chinese = bool(re.search(r"[\u3400-\u9fff]", text))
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
        build_plan, text, *args, **kwargs, on_public_summary=publish,
    ))
    planner.add_done_callback(lambda _: changed.set())
    try:
        while not planner.done():
            await changed.wait()
            changed.clear()
            await flush()
            if not planner.done():
                await asyncio.wait({planner}, timeout=0.15)
        plan = await planner
        if plan.industry_choices or any(isinstance(action, IndustryLookupIntent) for action in plan.actions):
            if summary:
                update("正在核对行业查询范围。" if chinese else "Checking the scope of the industry lookup.")
        elif complete_sentence(plan.public_summary):
            update(plan.public_summary)
        elif summary or plan.public_summary:
            if plan.outcome == "clarify":
                update("需要补充信息才能继续。" if chinese else "More information is needed to continue.")
            else:
                update("已生成本轮规划。" if chinese else "The plan for this round is ready.")
        await flush()
        return plan
    except Exception:
        if summary:
            update("本轮未生成完整计划。" if chinese else "This round did not produce a complete plan.")
            await flush()
        raise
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


def resolve_analysis_list(terms, market):
    if market:
        return market, FileInfo.resolve_analysis_symbols(market, terms)
    matches, ambiguous = [], []
    for candidate in ("cn", "us"):
        try:
            matches.append((candidate, FileInfo.resolve_analysis_symbols(candidate, terms)))
        except InstrumentNotFound:
            continue
        except AmbiguousBacktestSymbol as exc:
            ambiguous.append(exc)
    if len(matches) + len(ambiguous) > 1:
        raise ValueError("请指定这组股票的市场：A 股或美股。")
    if ambiguous:
        raise ambiguous[0]
    if not matches:
        raise ValueError("无法在同一市场匹配完整名单。请确认市场和各标的名称或代码。")
    return matches[0]


def validate_context_list_query(query, view):
    source, *steps = query.steps
    if (
        query.view != view or not isinstance(source, TableStep)
        or source.table not in {"detail", "detail_short", "cn_etf"}
        or source.view not in (None, view)
        or any(step.op not in {"filter", "date_month", "recent_trade_days", "sort", "top"} for step in steps)
    ):
        raise ValueError("A context list must be based on an instrument table and preserve its rows.")
    return validate_query_fields(query, query_field_catalog())


def context_result_candidates(results, observed_refs=(), *, view=None, market=None, allow_all=False):
    observed_refs = tuple(dict.fromkeys(observed_refs))
    candidates = [(result_ref, results.get(result_ref)) for result_ref in observed_refs]
    if not candidates and allow_all:
        candidates = list(results.items())
    return [
        (result_ref, result) for result_ref, result in candidates
        if result is not None
        and (view is None or result.query.view == view)
        and (market is None or result.query.view.split("_", 1)[0] == market)
    ]


def resolve_context_result_ref(reference, results, observed_refs=(), *, view=None, market=None,
                               allow_all=False):
    if reference:
        candidates = context_result_candidates(results, (reference,), view=view, market=market)
    else:
        candidates = context_result_candidates(
            results, observed_refs, view=view, market=market, allow_all=allow_all,
        )
    return candidates[0] if len(candidates) == 1 else (None, None)


def context_stock_list_candidates(results, instrument_sets, observed_refs=(), *, view=None, market=None,
                                  allow_all=False):
    observed_refs = tuple(dict.fromkeys(observed_refs))
    if observed_refs:
        groups = [results[result_ref] for result_ref in observed_refs if result_ref in results]
    elif allow_all:
        groups = [*results.values(), *instrument_sets.values()]
    else:
        groups = []
    matched = {}
    for group in groups:
        group_view = group.query.view if isinstance(group, QueryResult) else None
        group_market = group_view.split("_", 1)[0] if group_view else group.market
        if market and group_market != market:
            continue
        if view and ((group_view and group_view != view)
                     or (not group_view and group_market != view.split("_", 1)[0])):
            continue
        matched[group.id] = group
    return list(matched.values())


async def resolve_plan(plan, call, catalog, *, role, text, repair_field, strategy_view=None,
                       history=(), last_scheduled_task=None, observed_lookup=None, continuation=None,
                       filtered_results=None, observed_result_refs=(), instrument_set=None,
                       instrument_sets=None, observed_instruments=(), industry_catalogs=None,
                       max_stock_lists=MAX_STOCK_LISTS,
                       listed_group_ids=()):
    """Map semantic intents to validated calls before any operation is prepared."""
    calls = []
    chinese = bool(re.search(r"[\u3400-\u9fff]", text))

    def ask(zh, en):
        raise ClarificationNeeded(zh if chinese else en)

    def context_list_count():
        return len(set(filtered_results or {}) | set(available_instrument_sets))

    def unavailable_context_list_message():
        return (
            f"这份股票列表引用当前不可用。会话最多保存{max_stock_lists}组，旧列表可能已被新列表替换。"
            "请重新查询或筛选，再使用有效列表。",
            f"This stock-list reference is unavailable. The conversation retains up to {max_stock_lists} lists, "
            "so a newer list may have replaced it. Query or filter the list again and use its current reference.",
        )

    def clarify_unavailable_or_ambiguous_result(reference, *, view=None, market=None):
        if reference in (filtered_results or {}):
            return
        candidates = context_result_candidates(
            filtered_results or {}, observed_result_refs, view=view, market=market, allow_all=True,
        )
        if context_list_count() >= max_stock_lists:
            ask(*unavailable_context_list_message())
        if len(candidates) > 1:
            ask(
                f"当前会话中有多份可用筛选列表（最多保留{max_stock_lists}组），无法确定你指的是哪一份。"
                "请先查看当前会话的股票列表并指定“第 N 组”，或说明具体筛选条件。",
                f"Several filtered lists are available (up to {max_stock_lists} are retained). "
                "List the conversation's stock lists and specify a group number or the exact filter.",
            )
        if not candidates:
            ask(*unavailable_context_list_message())

    def quoted_in_conversation(phrase, *, whole_symbol=False):
        grounded_turns = continuation.turns(text) if continuation else (text, *history)
        return any(mentions(turn, phrase, whole_symbol=whole_symbol) for turn in grounded_turns)

    def verified_list_count(intent):
        count = intent.requested_list_count
        reference = intent.list_count_reference
        if count is None:
            if reference:
                raise InvalidQueryPlan("Only include a list-count reference when the user states an explicit count.")
            return None
        if not reference or not quoted_in_conversation(reference):
            raise InvalidQueryPlan("Include the exact user phrase that states the selected list's size.")
        return count

    views = {page["view"]: page for page in (catalog or {}).get("views", [])}
    available_instrument_sets = {
        item.id: item for item in (instrument_sets or {}).values()
    } if isinstance(instrument_sets, dict) else {
        item.id: item for item in (instrument_sets or ())
    }
    if instrument_set:
        available_instrument_sets.setdefault(instrument_set.id, instrument_set)

    def bind_stock_list(intent, group, reference):
        existing_refs = {
            value for value in (getattr(intent, "result_ref", None),
                                getattr(intent, "instrument_set_ref", None)) if value
        }
        if existing_refs - {reference}:
            ask("组号与指定的股票列表引用不一致。请确认要使用哪份列表。",
                "The group number conflicts with the selected list reference. Which list should I use?")
        if isinstance(intent, BacktestIntent):
            if intent.symbols:
                ask("不能同时指定股票组和单独的回测标的。", "Choose either a stock group or explicit backtest symbols.")
            if isinstance(group, QueryResult):
                fields = {
                    "market": group.query.view.split("_", 1)[0],
                    "result_ref": reference,
                    "instrument_set_ref": None,
                }
            else:
                fields = {"market": group.market, "result_ref": None, "instrument_set_ref": reference}
        elif isinstance(intent, StrategyResearchIntent):
            if intent.symbol or intent.symbols or intent.steps is not None:
                ask("不能同时指定股票组和另一分析范围。", "Choose either a stock group or another analysis scope.")
            fields = (
                {"view": group.query.view, "result_ref": reference, "instrument_set_ref": None}
                if isinstance(group, QueryResult)
                else {"view": intent.view or group.market, "result_ref": None,
                      "instrument_set_ref": reference}
            )
        elif isinstance(intent, AnalysisPresetIntent):
            if intent.symbol or intent.symbols:
                ask("不能同时指定股票组和另一预设分析范围。", "Choose either a stock group or another preset scope.")
            scope = "result_ref" if isinstance(group, QueryResult) else "instruments"
            if intent.scope not in (None, scope):
                ask("组号与预设分析范围不一致。请确认要分析整页还是该股票组。",
                    "The group number conflicts with the preset scope. Choose the whole page or this stock group.")
            fields = (
                {"view": group.query.view, "scope": scope, "result_ref": reference,
                 "instrument_set_ref": None}
                if isinstance(group, QueryResult)
                else {"view": intent.view or group.market, "scope": scope, "result_ref": None,
                      "instrument_set_ref": reference}
            )
        elif isinstance(intent, ComposedQueryIntent):
            if not isinstance(group, QueryResult):
                ask("该组不是可筛选的策略查询结果。", "That group is not a filterable strategy-query result.")
            fields = {"view": group.query.view, "result_ref": reference}
        else:
            return intent
        fields["list_group_number"] = None
        if hasattr(intent, "context_list_reference"):
            fields["context_list_reference"] = False
        return intent.model_copy(update=fields)

    def bind_list_group_number(intent):
        number = getattr(intent, "list_group_number", None)
        if number is None:
            return intent
        if not 1 <= number <= len(listed_group_ids):
            ask("请先显示当前股票列表组，再指定有效的组号。",
                "Display the current stock-list groups first, then choose a valid group number.")
        reference = listed_group_ids[number - 1]
        group = available_instrument_sets.get(reference) or (filtered_results or {}).get(reference)
        if not group:
            ask(*unavailable_context_list_message())
        return bind_stock_list(intent, group, reference)

    def check_view(view_id, reference=None):
        # The current request outranks the previous view. A market-only answer
        # keeps the strategy dimension of the verified clarification request.
        if view_conflicts(view_id, text) or (reference and view_conflicts(view_id, reference)):
            ask("策略页面与指定的市场或策略不一致。请确认要使用哪个页面。",
                "The page conflicts with the specified market or strategy. Which page should I use?")
        if view_id and continuation and market_answer(text):
            original_strategies = dimensions(continuation.request, STRATEGY_ALIASES)
            strategy = view_id.partition("_")[2] or "main"
            if len(original_strategies) == 1 and strategy not in original_strategies:
                ask("请确认原分析目标使用哪个策略页面。", "Which strategy page should I use for the original analysis?")

    def check_market(market):
        markets = dimensions(text, MARKET_ALIASES)
        if market and market != "all" and len(markets) == 1 and market not in markets:
            ask("计划中的市场与当前请求不一致。请确认 A 股或美股。",
                "The planned market conflicts with the request. Confirm A-shares or US equities.")

    async def analysis_instruments(intent):
        """Ground literal terms in the request or resolve a server-owned lookup list."""
        count = verified_list_count(intent)
        if not (intent.symbols or intent.instrument_set_ref):
            return intent.view, None, None
        if intent.symbol or intent.result_ref or (intent.symbols and intent.instrument_set_ref):
            raise InvalidQueryPlan("Choose only one analysis scope: an instrument list, one symbol, or filtered holdings.")
        if intent.instrument_set_ref:
            selected_set = available_instrument_sets.get(intent.instrument_set_ref)
            if not selected_set:
                ask(*unavailable_context_list_message())
            if count is not None and len(selected_set.symbols) != count:
                raise InvalidQueryPlan("The verified list has a different number of instruments than the user requested.")
            if intent.view and intent.view.split("_", 1)[0] != selected_set.market:
                raise InvalidQueryPlan("Keep the market of the verified instrument list.")
            return intent.view or selected_set.market, list(selected_set.symbols), selected_set.industry_source
        turns = continuation.turns(text) if continuation else (text, *history)
        if count is not None and count != len(intent.symbols):
            raise InvalidQueryPlan("The verified list has a different number of instruments than the user requested.")
        if not all(mentions(text, term, whole_symbol=True) for term in intent.symbols):
            if observed_instruments:
                try:
                    candidate_market, candidate_symbols = await asyncio.to_thread(
                        resolve_analysis_list,
                        intent.symbols,
                        intent.view.split("_", 1)[0] if intent.view else None,
                    )
                except ValueError:
                    candidate_symbols = []
                    candidate_market = None
                if candidate_symbols and all(
                    (candidate_market, symbol.upper()) in observed_instruments
                    for symbol in candidate_symbols
                ):
                    if count is not None and len(candidate_symbols) != count:
                        raise InvalidQueryPlan(
                            "The observed symbols do not match the number of instruments requested."
                        )
                    return intent.view or candidate_market, candidate_symbols, None
            if not intent.context_list_reference:
                raise InvalidQueryPlan("Use a verified instrument_set ID or quote the complete list from one user message.")
            if not any(
                all(mentions(turn, term, whole_symbol=True) for term in intent.symbols)
                for turn in turns if turn != text
            ):
                raise InvalidQueryPlan("Use a verified instrument_set ID or quote the complete prior list in one message.")
        markets = dimensions("\n".join(turns), MARKET_ALIASES)
        if len(markets) > 1:
            ask("请确认这组标的属于同一个市场。", "Confirm the single market for this instrument list.")
        return intent.view or next(iter(markets), None), intent.symbols, None

    def selected_page(intent):
        markets = dimensions(text, MARKET_ALIASES)
        strategies = dimensions(text, STRATEGY_ALIASES)
        if len(markets) == len(strategies) == 1:
            check_view(intent.view)
            market = next(iter(markets))
            grounded = f"{market}_dynamic" if "dynamic" in strategies else market
            if grounded in views:
                return views[grounded]
        view_id = None
        if intent.page_reference and quoted_in_conversation(intent.page_reference):
            view_id = intent.view
        elif not intent.page_reference and intent.view in (None, strategy_view):
            view_id = strategy_view
        if view_id not in views:
            ask("要查看哪个页面？请指定 A 股或美股，以及主策略或动态策略。",
                "Which page should I use: A-share or US, main or dynamic strategy?")
        check_view(view_id, intent.page_reference)
        return views[view_id]

    def bind_context_list_scope(intent):
        if not (getattr(intent, "context_list_reference", False) or observed_result_refs):
            return intent
        if isinstance(intent, BacktestIntent):
            explicit_scope = bool(intent.result_ref or intent.instrument_set_ref or intent.symbols)
            view, market = None, intent.market
        elif isinstance(intent, StrategyResearchIntent):
            explicit_scope = bool(
                intent.result_ref or intent.instrument_set_ref or intent.symbol or intent.symbols
                or intent.steps is not None
            )
            view, market = intent.view, None
        elif isinstance(intent, AnalysisPresetIntent):
            explicit_scope = bool(
                intent.result_ref or intent.instrument_set_ref or intent.symbol or intent.symbols
                or intent.scope == "whole_page"
            )
            view, market = intent.view, None
        elif isinstance(intent, ComposedQueryIntent):
            explicit_scope = bool(intent.result_ref)
            view, market = intent.view, None
        else:
            return intent
        if getattr(intent, "context_list_reference", False) and not (
            getattr(intent, "result_ref", None) or getattr(intent, "instrument_set_ref", None)
        ):
            conflicts_with_list = (
                isinstance(intent, BacktestIntent) and bool(intent.symbols)
                or isinstance(intent, StrategyResearchIntent)
                and intent.steps is not None
                or isinstance(intent, AnalysisPresetIntent)
                and intent.scope == "whole_page"
            )
            if conflicts_with_list:
                ask("请选择已保存的股票列表，或明确指定新的分析范围。",
                    "Choose the saved stock list or explicitly specify a new analysis scope.")
        if explicit_scope:
            return intent

        candidates = context_stock_list_candidates(
            filtered_results or {}, available_instrument_sets, observed_result_refs,
            view=view, market=market, allow_all=bool(getattr(intent, "context_list_reference", False)),
        )
        if len(candidates) > 1:
            ask(
                f"当前会话中有多份可用股票列表（最多保留{max_stock_lists}组），“上述/本列表”无法唯一确定。"
                "请先查看当前会话的股票列表并指定“第 N 组”，或说明具体市场和筛选条件。",
                f"Several stock lists are available (up to {max_stock_lists} are retained), so the reference is ambiguous. "
                "List the conversation's stock lists and specify a group number, or identify the market and filter.",
            )
        if not candidates:
            ask(
                f"当前会话中没有可引用的匹配股票列表；最多保存{max_stock_lists}组，旧列表可能已被新列表替换。"
                "请重新查询或筛选，再指定要使用的列表。",
                f"No matching stock list is available in this conversation. Up to {max_stock_lists} lists are retained; "
                "an older list may have been replaced. Query or filter the list again and select it.",
            )

        group = candidates[0]
        return bind_stock_list(intent, group, group.id)

    for action_index, intent in enumerate(plan.actions):
        if continuation and isinstance(intent, (StrategyResearchIntent, AnalysisPresetIntent)):
            resolved_view = continuation.view_after_market(text)
            if resolved_view and intent.view is None:
                intent = intent.model_copy(update={"view": resolved_view})
        if (getattr(intent, "context_list_reference", False)
                and getattr(intent, "list_group_number", None) is None):
            reference_quote = getattr(intent, "context_list_reference_quote", None)
            if not reference_quote or not mentions(text, reference_quote):
                raise InvalidQueryPlan("Quote the current user phrase that refers to the saved stock list.")
        intent = bind_list_group_number(intent)
        intent = bind_context_list_scope(intent)
        plan.actions[action_index] = intent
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
            if intent.name in {"list_industries", "get_industry_constituents"}:
                raise InvalidQueryPlan("Use the typed industry_lookup intent for industry discovery.")
            if intent.name == ANALYSIS and (arguments.get("kind") == "custom_query" or "symbols" in arguments):
                raise InvalidQueryPlan("Use strategy_research or analysis_preset to bind the analysis scope.")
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
            chosen_set = available_instrument_sets.get(intent.instrument_set_ref) if intent.instrument_set_ref else None
            current_result_refs = observed_result_refs if not (intent.symbols or intent.instrument_set_ref) else ()
            result_ref, chosen_result = resolve_context_result_ref(
                intent.result_ref, filtered_results or {}, current_result_refs,
                market=intent.market, allow_all=intent.context_list_reference,
            )
            if not intent.result_ref and result_ref:
                intent = intent.model_copy(update={"result_ref": result_ref})
            if intent.instrument_set_ref and (intent.symbols or intent.result_ref or not chosen_set):
                ask(*unavailable_context_list_message())
            if intent.result_ref and (intent.symbols or intent.instrument_set_ref or not chosen_result):
                ask(*unavailable_context_list_message())
            result_market = chosen_result.query.view.split("_", 1)[0] if chosen_result else None
            market = intent.market or (chosen_set.market if chosen_set else result_market)
            if not market:
                ask("要在哪个市场回测？", "Which market should I backtest?")
            check_market(market)
            if (chosen_set and chosen_set.market != market) or (result_market and result_market != market):
                ask("所选市场与名单市场不同。请确认要用哪份名单。",
                    "The market differs from the instrument list. Which list should I use?")
            if chosen_result:
                if chosen_result.total <= 0:
                    ask("筛选列表没有匹配的股票，无法回测。请先调整筛选条件。",
                        "The filtered list has no matching instruments. Adjust the filter before backtesting.")
                if chosen_result.total > ANALYSIS_SCOPE_PAGE_SIZE:
                    ask("筛选列表超过单次回测可核验的 200 只上限，请先缩小筛选范围。",
                        "The filtered list exceeds the 200-instrument backtest limit. Narrow the filter first.")
                data = await call("query_strategy_data", {
                    "query": chosen_result.query.model_dump(mode="json"),
                    "offset": 0, "limit": ANALYSIS_SCOPE_PAGE_SIZE,
                })
                rows = data.get("rows") or []
                symbols = [row.get("SYMBOL") for row in rows]
                as_of = data.get("holdings_as_of") or data.get("as_of")
                source_table = chosen_result.query.steps[0].table
                if (
                    data.get("view") != chosen_result.query.view or data.get("offset") != 0
                    or data.get("table") != source_table
                    or data.get("next_offset") is not None or data.get("total") != chosen_result.total
                    or as_of != chosen_result.as_of or len(symbols) != chosen_result.total
                    or any(not isinstance(symbol, str) or not symbol.strip() for symbol in symbols)
                    or len(set(symbols)) != len(symbols)
                    or tuple(symbols[:len(chosen_result.sample_symbols)]) != chosen_result.sample_symbols
                ):
                    ask("这组筛选结果已变化或无法完整核验。请重新筛选后再回测。",
                        "The filtered result changed or could not be verified completely. Re-run the filter before backtesting.")
            elif not chosen_set and (not intent.symbols or not all(
                quoted_in_conversation(symbol, whole_symbol=True) or (
                    observed_lookup and observed_lookup.market == market
                    and symbol.upper() == observed_lookup.symbol
                )
                for symbol in intent.symbols
            )):
                ask("请输入要回测的股票或 ETF 名称或代码。", "Provide the stock or ETF name or ticker to backtest.")
            if chosen_set:
                symbols = list(chosen_set.symbols)
            elif not chosen_result:
                symbols = intent.symbols
            if chosen_set and chosen_set.industry_source:
                try:
                    verified = await asyncio.to_thread(FileInfo.resolve_analysis_symbols, market, symbols)
                except ValueError as exc:
                    raise ClarificationNeeded(str(exc)) from None
                if verified != symbols:
                    ask("本地行情目录无法确认完整名单。请重新查成分股并确认范围。",
                        "The local market directory could not verify all instruments. Refresh the constituents and confirm the scope.")
            arguments = {"market": market, "symbols": symbols}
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
            calls.append(PlannedCall(BACKTEST, arguments, industry_source=chosen_set.industry_source if chosen_set else None))
            continue

        if isinstance(intent, IndustryLookupIntent):
            if not quoted_in_conversation(intent.query):
                raise InvalidQueryPlan("Quote the requested industry or business term from the user's message.")
            previous = next((
                item for item in reversed(tuple(available_instrument_sets.values()))
                if item.matches_industry_query(item.market, intent.source, intent.query)
            ), None)
            previous_market = previous.market if previous else None
            market = industry_market(text, continuation, strategy_view, intent.market or previous_market, intent.source)
            if not market:
                raise IndustryMarketNeeded(
                    "要查哪个市场的行业成分股，A 股还是美股？" if chinese else
                    "Which market should I use for industry constituents, A-shares or US equities?",
                    intent.model_copy(update={"market": None, "industry_codes": []}),
                )
            check_market(market)
            source = intent.source or "local"
            directories = industry_catalogs or {}
            previous_source = previous.industry_source if previous and previous_market == market else None
            if previous_source:
                source = previous_source["source"]
            elif intent.source is None and market == "cn":
                local = directories.get((market, "local"))
                online = directories.get((market, "online"))
                if (local and not exact_industries(local, intent.query)) or (
                    online and exact_industries(online, intent.query) and not local
                ):
                    source = "online"
            if source == "online" and market != "cn":
                ask("当前在线行业成分源覆盖 A 股。是否使用美股本地行业目录？",
                    "The online industry source covers A-shares. Should I use the local US industry catalog?")
            directory = directories.get((market, source))
            codes = list(dict.fromkeys(intent.industry_codes)) if directory else []
            available = {item["code"] for item in directory["industries"]} if directory else set()
            if directory and (not codes or any(code not in available for code in codes)):
                exact = exact_industries(directory, intent.query)
                codes = exact if len(exact) == 1 else []
                if not codes and previous_source:
                    prior_codes = [item["industry"]["code"] for item in previous_source.get("sources", [previous_source])]
                    if all(code in available for code in prior_codes):
                        codes = prior_codes
            if not codes:
                calls.append(PlannedCall("list_industries", {"market": market, "source": source},
                                         result_target=intent.query, industry_auto=intent.source is None))
                continue
            for code in codes:
                calls.append(PlannedCall("get_industry_constituents", {
                    "market": market, "source": source, "code": code, "limit": INSTRUMENT_LIMIT,
                }, result_target=intent.query))
            continue

        if isinstance(intent, BacktestCandidatesIntent):
            if not intent.market:
                ask("要查看 A 股还是美股的回测候选标的？", "Show backtest candidates for A-shares or US equities?")
            check_market(intent.market)
            limit = 100 if intent.limit is None else intent.limit
            if not 1 <= limit <= 200:
                ask("回测候选标的数量须在 1 到 200 之间。", "Choose a backtest candidate limit between 1 and 200.")
            calls.append(PlannedCall("list_backtest_candidates", {"market": intent.market, "limit": limit}))
            continue

        if isinstance(intent, TradeDateIntent):
            if not intent.market:
                ask("要查询 A 股还是美股的交易日？", "Which market's trading date should I use, A-shares or US equities?")
            check_market(intent.market)
            arguments = intent.model_dump(mode="json", exclude={"intent"}, exclude_none=True)
            calls.append(PlannedCall("get_trade_date", arguments))
            continue

        if isinstance(intent, StrategySettingsIntent):
            calls.append(PlannedCall("get_settings", {"source": intent.source or "active"}))
            continue

        if isinstance(intent, AnalysisPresetIntent):
            if role != "admin":
                raise HTTPException(403, "Only super admins can run AI research.")
            presets = (await call("list_analysis_presets"))["presets"]
            if not intent.preset_reference or not quoted_in_conversation(intent.preset_reference):
                raise InvalidQueryPlan(
                    "Include a verbatim user phrase that explicitly requests the selected analysis preset."
                )
            preset = None
            if intent.preset:
                name = normalize("NFKC", intent.preset).strip().casefold()
                matches = {item["value"] for item in presets
                           if name in (item["value"].casefold(), normalize("NFKC", item["label"]).casefold())}
                if len(matches) != 1:
                    raise InvalidPresetSelector("The preset name must identify one entry in analysis_presets.")
                preset = next(iter(matches))
            if intent.number is not None:
                if not 1 <= intent.number <= len(presets):
                    raise InvalidPresetSelector(f"The preset number must be between 1 and {len(presets)}.")
                numbered = presets[intent.number - 1]["value"]
                if preset is not None and preset != numbered:
                    raise InvalidPresetSelector("The preset name and number identify different catalog entries.")
                preset = numbered
            if preset is None:
                raise InvalidPresetSelector("Select a preset name or a 1-based number from analysis_presets.")
            selected = next(item for item in presets if item["value"] == preset)
            if intent.symbol and not selected.get("requires_symbol") and intent.scope != "result_ref":
                raise InvalidQueryPlan("For a portfolio preset on a named stock, use the explicit instrument list scope.")
            view, symbols, industry_source = await analysis_instruments(intent)
            result_ref = intent.result_ref
            if (intent.scope == "instruments") != bool(symbols):
                raise InvalidQueryPlan("Use scope=instruments with the exact named list or its verified instrument_set ID.")
            if intent.scope == "result_ref" and filtered_results:
                resolved_ref, matched = resolve_context_result_ref(
                    result_ref, filtered_results, observed_result_refs, view=view,
                    allow_all=intent.context_list_reference,
                )
                if resolved_ref:
                    result_ref = resolved_ref
                if view is None and matched:
                    view = matched.query.view
                count = verified_list_count(intent)
                if count is not None and matched and matched.total != count:
                    raise InvalidQueryPlan("The verified holdings result has a different number of rows than requested.")
                candidates = context_result_candidates(
                    filtered_results, observed_result_refs, view=view,
                    allow_all=intent.context_list_reference,
                )
                if result_ref and result_ref not in filtered_results and context_list_count() >= max_stock_lists:
                    ask(*unavailable_context_list_message())
                if not result_ref and len(candidates) > 1:
                    ask(
                        f"当前会话中有多份可用筛选列表（最多保留{max_stock_lists}组），无法确定你指的是哪一份。"
                        "请先查看当前会话的股票列表并指定“第 N 组”，或说明具体筛选条件。",
                        f"Several filtered lists are available (up to {max_stock_lists} are retained). "
                        "List the conversation's stock lists and specify a group number or the exact filter.",
                    )
            if intent.scope == "result_ref" and result_ref:
                clarify_unavailable_or_ambiguous_result(result_ref, view=view)
            if not view and not (intent.symbol or symbols):
                ask("要在哪个策略页面执行该分析？", "Which strategy page should I analyze?")
            check_view(view)
            arguments = {"view": view, "kind": "custom_query", "preset": preset}
            if intent.symbol:
                arguments["symbol"] = intent.symbol.model_dump() if isinstance(intent.symbol, InstrumentReference) else intent.symbol
            if symbols:
                arguments["symbols"] = symbols
            calls.append(PlannedCall(
                ANALYSIS, arguments, analysis_scope=intent.scope, result_ref=result_ref,
                industry_source=industry_source, requested_list_count=verified_list_count(intent),
            ))
            continue

        if isinstance(intent, InstrumentSearchIntent):
            if not intent.query or not intent.query.strip():
                ask("要查询哪个标的？请输入名称或代码。", "Which instrument should I look up? Provide a name or code.")
            if intent.market is None:
                ask("要在哪个市场查询？请指定 A 股或美股。", "Which market should I search, A-shares or US equities?")
            check_market(intent.market)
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
            check_market(intent.market)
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
                for source in (text, intent.basis_reference):
                    criteria = dimensions(source, RANK_ALIASES)
                    if len(criteria) == 1 and intent.basis not in criteria:
                        ask("计划中的排名指标与请求不一致。请确认要使用的行业排名指标。",
                            "The planned ranking metric conflicts with your request. Which industry ranking metric should I use?")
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

        filtered_research, symbols, industry_source = None, None, None
        if isinstance(intent, StrategyResearchIntent):
            view_id, symbols, industry_source = await analysis_instruments(intent)
            if symbols and intent.steps is not None:
                raise InvalidQueryPlan("Use the verified instrument list without holdings query steps.")
            if view_id != intent.view:
                intent = intent.model_copy(update={"view": view_id})
        if isinstance(intent, StrategyResearchIntent) and intent.result_ref:
            _, filtered_research = resolve_context_result_ref(
                intent.result_ref, filtered_results or {}, observed_result_refs, view=intent.view,
            )
            if not filtered_research or intent.view not in (None, filtered_research.query.view):
                clarify_unavailable_or_ambiguous_result(intent.result_ref, view=intent.view)
                raise InvalidQueryPlan("Choose an exact filtered_results ID from the requested strategy page.")
            if intent.steps is not None:
                raise InvalidQueryPlan("Use either result_ref or local steps for this analysis.")
            count = verified_list_count(intent)
            if count is not None and filtered_research.total != count:
                raise InvalidQueryPlan("The verified holdings result has a different number of rows than requested.")
            intent = intent.model_copy(update={"view": filtered_research.query.view})
        source_result = None
        if isinstance(intent, ComposedQueryIntent) and intent.result_ref:
            source_result = (filtered_results or {}).get(intent.result_ref)
            if not source_result:
                clarify_unavailable_or_ambiguous_result(intent.result_ref, view=intent.view)
                raise InvalidQueryPlan("Choose an exact filtered_results ID from this conversation.")
            if intent.view not in (None, source_result.query.view):
                raise InvalidQueryPlan("Keep the strategy page of the verified holdings result.")
            intent = intent.model_copy(update={"view": source_result.query.view})
        if isinstance(intent, ComposedQueryIntent):
            if source_result:
                check_view(source_result.query.view, intent.page_reference)
                view = views.get(source_result.query.view)
                if not view:
                    raise InvalidQueryPlan("The verified holdings result's strategy page is unavailable.")
            else:
                view = selected_page(intent)
        else:
            check_view(intent.view)
            view = views.get(intent.view)
        if isinstance(intent, StrategyResearchIntent) and not (intent.symbol or symbols or filtered_research):
            source_turns = continuation.turns(text) if continuation else (text,)
            source = "\n".join(source_turns)
            if not dimensions(source, MARKET_ALIASES) and not (
                view and intent.view == strategy_view
            ):
                strategies = dimensions(source, STRATEGY_ALIASES)
                strategy = next(iter(strategies)) if len(strategies) == 1 else None
                question = (
                    "要分析 A 股还是美股？" if strategy else "请指定要分析的市场和策略页面。"
                ) if chinese else (
                    "Which market should I analyze, A-shares or US equities?" if strategy
                    else "Which market and strategy page should I analyze?"
                )
                raise AnalysisMarketNeeded(question, intent.model_copy(update={"view": None}), strategy)
        if isinstance(intent, StrategyTableIntent) and intent.table == "catalog":
            if intent.row_number is not None:
                ask("要从哪张表选择这一行？", "Which table should I select this row from?")
            calls.append(PlannedCall("list_views", {}, result_tool="table_catalog", result_target=intent.view))
            continue
        if not view and not (isinstance(intent, StrategyResearchIntent) and (intent.symbol or symbols) and intent.steps is None):
            ask("要查看哪个页面？请指定 A 股或美股，以及主策略或动态策略。",
                "Which page should I use: A-share or US, main or dynamic strategy?")
        if isinstance(intent, (ComposedQueryIntent, StrategyResearchIntent)):
            if isinstance(intent, StrategyResearchIntent) and role != "admin":
                raise HTTPException(403, "Only super admins can run AI research.")
            try:
                if source_result:
                    query = source_result.query.model_copy(update={
                        "steps": [*source_result.query.steps, *intent.steps],
                    })
                    query = validate_context_list_query(query, source_result.query.view)
                else:
                    query = (
                        StrategyQuery(view=view["view"] if view else None, steps=intent.steps)
                        if intent.steps is not None else None
                    )
            except ValidationError:
                ask("需要一组有效的查询步骤，最多 8 步。", "Provide valid query steps, up to eight.")
            except ValueError as exc:
                raise InvalidQueryPlan(
                    "A referenced holdings list can only be refined with filters, sorting, and row limits."
                ) from exc
            if query:
                market_members = [step for step in query.steps if isinstance(step, IndustryMembersStep) and step.scope == "market"]
                if market_members and (
                    isinstance(intent, StrategyResearchIntent) or any(isinstance(step.industry, str) for step in market_members)
                    or any(isinstance(step, FilterStep) and step.field == "IND" for step in query.steps)
                ):
                    raise InvalidQueryPlan(
                        "Use industry_lookup to discover market constituents for a named industry or theme. "
                        "Quote the requested term and use an exact industry code from the catalog. "
                        "For later research, bind its verified instrument_set_ref."
                    )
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
                except ValueError as exc:
                    raise InvalidQueryPlan(str(exc)) from exc
            if isinstance(intent, ComposedQueryIntent):
                try:
                    parameters = ComposedPageRequest(
                        tool="query_strategy_data", query=query, limit=10 if intent.limit is None else intent.limit,
                    )
                except ValidationError:
                    ask("每页行数须在 1 到 200 之间。", "The page size must be between 1 and 200.")
                calls.append(PlannedCall("query_strategy_data", parameters.model_dump(exclude={"tool", "offset"})))
                continue
            research_prompt = text
            if continuation:
                research_prompt = "\n".join(dict.fromkeys(continuation.turns(text)))
                if len(research_prompt) > 8000:
                    ask("请把分析目标和补充条件简要合并到一条消息里。",
                        "Summarize the analysis request and additional details in one message.")
            elif market_answer(text):
                ask("请补充你要分析的原始问题。", "Please include the original analysis question.")
            arguments = {"view": intent.view, "kind": "custom_query", "prompt": research_prompt}
            if intent.symbol:
                arguments["symbol"] = intent.symbol.model_dump() if isinstance(intent.symbol, InstrumentReference) else intent.symbol
            if symbols:
                arguments["symbols"] = symbols
            if query:
                arguments["local_query"] = query.model_dump()
            # Holdings Custom Queries already derive price windows from the original question.
            if intent.year_return and (intent.symbol or symbols):
                arguments["year_return"] = True
            scope = "instruments" if symbols else "result_ref" if filtered_research else None
            calls.append(PlannedCall(
                ANALYSIS, arguments, analysis_scope=scope, result_ref=intent.result_ref,
                industry_source=industry_source, requested_list_count=verified_list_count(intent),
            ))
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


def conversation_owner(login_owner, conversation_id):
    if conversation_id is None:
        return login_owner
    return sha256(f"{login_owner}\0{conversation_id}".encode()).hexdigest()


def register_mobile_chat(server, session_claims):
    # Each conversation owns its previews and recoverable submissions.
    pending: dict[str, Pending] = {}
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
        role, owner = authorize(request)
        return JSONResponse({"role": role, "identity": owner}, headers={"Cache-Control": "no-store"})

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
        # Older Chat pages already send a conversation ID but use login-scoped task endpoints.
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
                                    industry_catalogs=list(conversation.industry_catalogs.values()),
                                    listed_group_ids=conversation.listed_group_ids,
                                    observed_lookup=observed_lookup,
                                    last_instrument_ambiguous=message.last_instrument_ambiguous,
                                    observed_instrument_ambiguous=instrument_evidence.ambiguous,
                                )
                    except (ValidationError, InvalidPlan):
                        LOG.warning("Strategy Assistant generated an invalid plan.")
                        observations.append({"error": "The plan did not match the declared schema. Return a valid plan."})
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
                            observed_instruments=instrument_evidence.candidates,
                            industry_catalogs=conversation.industry_catalogs,
                            max_stock_lists=conversation.max_stock_lists,
                            listed_group_ids=conversation.listed_group_ids,
                        )
                    except InvalidPresetSelector as exc:
                        if remaining > 1:
                            observations.append({
                                "error_code": "invalid_preset_selector",
                                "error": str(exc) + " Keep the requested analysis scope and verified result_ref.",
                            })
                            continue
                        return clarify("请确认要执行的分析预设名称或编号。" if chinese else
                                       "Confirm the name or number of the analysis preset.")
                    except InvalidQueryPlan as exc:
                        if remaining > 1:
                            observations.append({"error": str(exc)})
                            continue
                        return clarify("请确认要分析的数据来源和筛选范围。" if chinese else
                                       "Which dataset and filters should I use for this analysis?")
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
                        proposal = exc.proposal if isinstance(exc, AnalysisMarketNeeded) else None
                        industry = exc.lookup if isinstance(exc, IndustryMarketNeeded) else None
                        if remaining > 1 and proposal is None and industry is None:
                            observations.append({
                                "error_code": "planning_clarification",
                                "error": str(exc),
                                "instruction": "Replan using the available structured context. "
                                               "If the request is self-contained, proceed; otherwise ask one terminal question.",
                            })
                            continue
                        if emit and industry:
                            summary = (f"查询「{industry.query}」相关行业及成分股前，需要确认市场。" if chinese else
                                       f"The industry lookup for {industry.query} needs a market.")
                            await emit("planning_summary", {"round": round_number, "text": summary})
                        return clarify(str(exc), proposal, industry_lookup=industry)
                    if any(action.name in ADMIN_READ | ADMIN_WRITE and action.name not in allowed for action in actions):
                        raise HTTPException(403, "Your role does not have access to this tool.")
                    if any(action.name not in offered for action in actions):
                        raise HTTPException(502, "The assistant selected a tool that MCP does not provide.")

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
            raise HTTPException(502, "The assistant could not process this message. Try again shortly.") from None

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
