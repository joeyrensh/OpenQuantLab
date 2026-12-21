"""Typed intents, planning rounds, and scope resolution for mobile chat."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date
import json
import logging
from pathlib import Path
import re
from typing import Annotated, Literal
from unicodedata import normalize

from fastapi import HTTPException
from openai import OpenAIError
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

from finance import FINANCE_ROOT
from finance.dashreport.chat_context import (
    Artifact, InstrumentSet, MARKET_ALIASES, MAX_CONVERSATIONS,
    MAX_STOCK_LISTS, SESSION_IDLE_SECONDS, QueryResult,
    RANK_ALIASES, STRATEGY_ALIASES,
    dimensions, market_answer, view_conflicts,
)
from finance.mcp_service.schemas.strategy_reads import (
    ComposedQueryInput, ComposedQueryOutput, InstrumentKind, InstrumentSearchInput,
    IndustryCatalogOutput, IndustryCode, IndustryConstituentsInput, IndustryConstituentsOutput, IndustrySource,
    InstrumentSearchOutput, Market, PageSize, StrategyTableInput, StrategyTableOutput,
    TradeDateOffset, TradeDateOutput,
)
from finance.mcp_service.scheduled_runs import ScheduledTask
from finance.utility.fileinfo import AmbiguousBacktestSymbol, FileInfo, InstrumentNotFound
from finance.utility.llm_client import (
    LLMOutputLimitError, LLMResponseError, configure_structured_output, get_llm_settings, request_llm,
)
from finance.utility.strategy_query import (
    ANALYSIS_SCOPE_PAGE_SIZE, PERCENT_RATIO_FIELDS, RATIO_FIELDS,
    FilterStep, IndustryMembersStep, InvalidDateFilter, InvalidRatioFilter,
    QueryStep, StrategyQuery, StrategyTable, StrategyView, TableStep, UnknownQueryField,
    query_field_catalog, validate_query_fields,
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
    "query_table": ("view", "table", "title", "as_of", "total", "offset", "next_offset", "rows", "filters", "sort", "columns"),
    "query_strategy_data": ("view", "table", "as_of", "market_as_of", "holdings_as_of", "scope",
                            "currency", "trade_date_windows", "total", "offset", "next_offset", "rows", "filters", "sort", "columns"),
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


def _strip_legacy_scope_evidence(value):
    if isinstance(value, dict):
        return {
            key: item for key, item in value.items()
            if key not in {"context_list_reference_quote", "list_count_reference"}
        }
    return value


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
    artifact_ref: ConversationId | None = Field(
        default=None, description="Exact ID from the conversation's artifacts when refining a prior result.",
    )
    context_list_reference: bool = Field(
        default=False, description="True when this query refers to a saved stock list from this conversation.",
    )
    list_group_number: int | None = Field(
        default=None, ge=1, description="1-based group number from the most recently displayed stock-list groups.",
    )
    result_ref: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{32}$",
        description="Verified holdings result ID to refine. When set, steps are appended to that result's stored query.",
    )

    @model_validator(mode="before")
    @classmethod
    def remove_legacy_scope_quotes(cls, value):
        return _strip_legacy_scope_evidence(value)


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
    artifact_ref: ConversationId | None = Field(
        default=None, description="Exact ID of the selected query result, instrument list, or backtest run.",
    )
    context_list_reference: bool = Field(
        default=False, description="True when this analysis refers to a saved stock list from this conversation.",
    )
    list_group_number: int | None = Field(
        default=None, ge=1, description="1-based group number from the most recently displayed stock-list groups.",
    )
    requested_list_count: int | None = Field(
        default=None, ge=1, description="Explicit number of stocks the user says are in the selected list.",
    )

    @model_validator(mode="before")
    @classmethod
    def remove_legacy_scope_quotes(cls, value):
        return _strip_legacy_scope_evidence(value)
       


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
    artifact_ref: ConversationId | None = Field(
        default=None, description="Exact ID from artifacts to use as this backtest's instrument scope.",
    )
    context_list_reference: bool = Field(
        default=False, description="True when this backtest refers to a saved stock list from this conversation.",
    )
    list_group_number: int | None = Field(
        default=None, ge=1, description="1-based group number from the most recently displayed stock-list groups.",
    )
    list_prefix_count: int | None = Field(
        default=None, ge=1, le=INSTRUMENT_LIMIT,
        description="Take this many instruments from the start of the selected saved list, in its existing order.",
    )
    result_ref: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{32}$",
        description="Verified filtered holdings result ID from this conversation.",
    )
    trade_date: str | None
    date_reference: str | None
    parameters_json: str | None

    @model_validator(mode="before")
    @classmethod
    def remove_legacy_scope_quotes(cls, value):
        return _strip_legacy_scope_evidence(value)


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

class ValidationLoopExhausted(ClarificationNeeded):
    """Raised when the same query validation error repeats across retries."""


def validation_error_signature(error: Exception, query: StrategyQuery | None = None) -> tuple:
    view = query.view if query else None
    step_op = getattr(error, "step", None)
    field = getattr(error, "field", None) or getattr(error, "attribute", None)
    code = getattr(error, "code", None)
    value = getattr(error, "value", None)
    if code:
        return (type(error).__name__, view, step_op, field, code, repr(value))
    return (type(error).__name__, view, step_op, field, repr(value))


def build_validation_feedback(
    error: Exception,
    query: StrategyQuery | None,
    *,
    prior_feedback: dict | None = None,
    chinese: bool = True,
) -> dict:
    sig = validation_error_signature(error, query)
    prev_sig = tuple(prior_feedback.get("signature", ())) if prior_feedback else ()
    repeat_count = (prior_feedback.get("repeat_count", 0) + 1) if prev_sig == sig else 1
    field = getattr(error, "field", None) or getattr(error, "attribute", None)
    code = getattr(error, "code", None)
    allowed_fields = sorted(set(PERCENT_RATIO_FIELDS) | set(RATIO_FIELDS))
    hint = (
        "若用户已给出明确百分数（如 30%、50%），请使用 RatioValue(amount=..., unit='percent') 或对齐底层量纲，"
        "不要退化成裸数字触发 missing_unit；仅在确实无法判断单位或存在歧义时才返回 outcome='clarify'。"
        if chinese else
        "If the user stated an explicit percentage (e.g. 30%, 50%), keep RatioValue(..., unit='percent') "
        "instead of falling back to a bare number; return outcome='clarify' only when truly ambiguous."
    )
    return {
        "error_type": type(error).__name__,
        "code": code,
        "message": str(error),
        "field": field,
        "signature": list(sig),
        "repeat_count": repeat_count,
        "ratio_fields": allowed_fields,
        "hint": hint,
    }


def _infer_ratio_scale_fix(query: StrategyQuery, text: str) -> StrategyQuery | None:
    """Bounded, deterministic fix for explicit percent vs decimal ratio values."""
    normalized_text = normalize("NFKC", text)
    percent_matches = re.findall(r"([+-]?\d+(?:\.\d+)?)\s*(?:%|个百分点|百分点)", normalized_text)
    has_percent = bool(percent_matches) or ("百分" in normalized_text)

    changed = False
    new_steps = []
    for step in query.steps:
        step_dict = step.model_dump(mode="json")
        if step_dict.get("op") == "filter":
            field = step_dict.get("field")
            value = step_dict.get("value")
            if field in PERCENT_RATIO_FIELDS and field != "SORTINO RATIO":
                if isinstance(value, dict) and "amount" in value:
                    amount = value.get("amount")
                    unit = value.get("unit")
                    if isinstance(amount, (int, float)) and not isinstance(amount, bool):
                        if not has_percent and unit == "percent" and abs(amount) <= 1.0:
                            step_dict["value"] = {"amount": amount, "unit": "ratio"}
                            changed = True
                        elif has_percent and unit == "ratio" and f"{amount * 100:g}" in normalized_text:
                            step_dict["value"] = {"amount": amount * 100, "unit": "percent"}
                            changed = True
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    if has_percent and f"{value:g}" in normalized_text:
                        step_dict["value"] = {"amount": float(value), "unit": "percent"}
                        changed = True
                elif isinstance(value, str) and value.strip().endswith("%"):
                    raw_num = value.strip()[:-1].strip()
                    try:
                        step_dict["value"] = {"amount": float(raw_num), "unit": "percent"}
                        changed = True
                    except ValueError:
                        pass
        new_steps.append(step_dict)

    if not changed:
        return None
    return StrategyQuery.model_validate({**query.model_dump(mode="json"), "steps": new_steps}) 


@dataclass(frozen=True)
class Bound:
    intent: BaseModel
    artifact: Artifact | None


@dataclass(frozen=True)
class Conflict:
    zh: str
    en: str


@dataclass(frozen=True)
class Ambiguous:
    choices: tuple[Artifact, ...]


@dataclass(frozen=True)
class Missing:
    zh: str
    en: str


class ScopeBindingNeeded(Exception):
    def __init__(self, result):
        self.result = result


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
                elif step["field"] in PERCENT_RATIO_FIELDS and type(value) in (int, float):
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
               instrument_sets=(), artifacts=(), industry_catalogs=(), listed_group_ids=()):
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
        "artifacts": artifacts,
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


async def run_plan_round(emit, round_number, text, *args, validation_feedback=None, **kwargs):
    if emit is None:
        return await asyncio.to_thread(build_plan, text, *args, **kwargs)

    chinese = bool(re.search(r"[\u3400-\u9fff]", text))
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()
    summary = ""
    sent = ""
    closed = False

    def update(value):
        nonlocal summary
        if not closed and value != summary:
            summary = value
            changed.set()

    def publish(value):
        if not closed:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(update, value)

    async def flush():
        nonlocal sent
        if summary != sent:
            sent = summary
            await emit("planning_summary", {"round": round_number, "text": sent})

    def describe_actions(actions):
        parts = []
        for action in actions[:3]:
            name = getattr(action, "name", None) or getattr(action, "intent", "action")
            details = []
            for attr in ("view", "table", "symbol", "market", "query"):
                val = getattr(action, attr, None)
                if val:
                    details.append(f"{attr}={val}")
            parts.append(f"{name}({', '.join(details)})" if details else str(name))
        joined = "、".join(parts) if chinese else ", ".join(parts)
        return (f"本轮执行：{joined}。" if chinese else f"Planned actions: {joined}.")

    if validation_feedback:
        err_msg = validation_feedback.get("message") or "校验未通过"
        update(
            f"上一轮查询未通过校验（{err_msg}），正在调整查询条件。"
            if chinese else
            f"Previous query failed validation ({err_msg}); adjusting the plan."
        )
        await flush()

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
        elif plan.actions:
            update(describe_actions(plan.actions))
        elif plan.outcome == "clarify":
            update("需要补充信息才能继续。" if chinese else "More information is needed to continue.")
        elif plan.reply:
            update("已整理本轮说明，无需提交新动作。" if chinese else "Prepared response with no additional action.")
        elif summary or plan.public_summary:
            update("未生成可执行动作。" if chinese else "No executable action was produced.")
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


def context_stock_list_candidates(artifacts, observed_refs=(), *, view=None, market=None, allow_all=False):
    observed_refs = tuple(dict.fromkeys(observed_refs))
    if observed_refs:
        groups = [item for item in artifacts if item.id in observed_refs and item.kind == "query_result"]
    elif allow_all:
        groups = list(artifacts)
    else:
        groups = []
    matched = []
    for artifact in groups:
        group_view, group_market = artifact.view, artifact.market
        if market and group_market != market:
            continue
        if view and ((group_view and group_view != view)
                     or (not group_view and group_market != view.split("_", 1)[0])):
            continue
        matched.append(artifact)
    return matched

async def resolve_plan(plan, call, catalog, *, role, text, repair_field, strategy_view=None,
                       history=(), last_scheduled_task=None, observed_lookup=None, continuation=None,
                       filtered_results=None, observed_result_refs=(), instrument_set=None,
                       instrument_sets=None, observed_instruments=(), industry_catalogs=None,
                       artifacts=(), max_stock_lists=MAX_STOCK_LISTS,
                       listed_group_ids=(), validation_feedback=None):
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
        raise ScopeBindingNeeded(Missing(*unavailable_context_list_message()))

    def quoted_in_conversation(phrase, *, whole_symbol=False):
        grounded_turns = continuation.turns(text) if continuation else (text, *history)
        return any(mentions(turn, phrase, whole_symbol=whole_symbol) for turn in grounded_turns)

    def verified_list_count(intent):
        return intent.requested_list_count

    views = {page["view"]: page for page in (catalog or {}).get("views", [])}
    available_artifacts = {item.id: item for item in artifacts}
    available_instrument_sets = {
        item.id: item.reference for item in available_artifacts.values()
        if item.kind == "instrument_set"
    }
    if not available_instrument_sets:
        available_instrument_sets = {
            item.id: item for item in (instrument_sets or {}).values()
        } if isinstance(instrument_sets, dict) else {
            item.id: item for item in (instrument_sets or ())
        }
    if instrument_set:
        available_instrument_sets.setdefault(instrument_set.id, instrument_set)
    if not available_artifacts:
        fallback_items = [
            *(filtered_results or {}).values(), *available_instrument_sets.values(),
        ]
        available_artifacts = {
            item.id: Artifact(
                item.id,
                "query_result" if isinstance(item, QueryResult) else "instrument_set",
                item.query.view.split("_", 1)[0] if isinstance(item, QueryResult) else item.market,
                item.query.view if isinstance(item, QueryResult) else None,
                f"{item.total} matching holdings" if isinstance(item, QueryResult)
                else f"{len(item.symbols)} instruments",
                item.observed_at, {}, item,
            )
            for item in fallback_items
        }

    def bind_stock_list(intent, artifact):
        group, reference = artifact.reference, artifact.id
        existing_refs = {
            value for value in (getattr(intent, "result_ref", None),
                                getattr(intent, "instrument_set_ref", None),
                                getattr(intent, "artifact_ref", None)) if value
        }
        if getattr(intent, "context_list_reference", False):
            existing_refs = {value for value in existing_refs if value in available_artifacts}
        if existing_refs - {reference}:
            return Conflict(
                "指定的列表与其他范围引用不一致，请确认要使用哪份列表。",
                "The selected list conflicts with another scope reference. Confirm which list to use.",
            )
        if isinstance(intent, BacktestIntent):
            if intent.symbols:
                return Conflict("不能同时指定列表和单独的回测标的。", "Choose either a list or explicit backtest symbols.")
            if artifact.kind == "query_result":
                fields = {
                    "market": group.query.view.split("_", 1)[0],
                    "result_ref": reference,
                    "instrument_set_ref": None,
                }
            elif artifact.kind == "backtest_run":
                fields = {
                    "market": group.market, "symbols": list(group.symbols),
                    "result_ref": None, "instrument_set_ref": None,
                    "artifact_ref": reference,
                }
            else:
                fields = {"market": group.market, "result_ref": None, "instrument_set_ref": reference}
        elif isinstance(intent, StrategyResearchIntent):
            if intent.symbol or intent.symbols or intent.steps is not None:
                return Conflict("不能同时指定列表和另一分析范围。", "Choose either a list or another analysis scope.")
            if artifact.kind == "query_result":
                fields = {"view": group.query.view, "result_ref": reference, "instrument_set_ref": None}
            elif artifact.kind == "backtest_run":
                if len(group.symbols) > 100:
                    return Conflict(
                        "该回测包含超过 100 个标的，无法直接用于研究分析；请先缩小列表。",
                        "This backtest has more than 100 instruments and cannot be used directly for research. Narrow it first.",
                    )
                fields = {"view": intent.view or group.market, "symbols": list(group.symbols),
                          "result_ref": None, "instrument_set_ref": None, "artifact_ref": reference}
            else:
                fields = {"view": intent.view or group.market, "result_ref": None,
                          "instrument_set_ref": reference}
        elif isinstance(intent, AnalysisPresetIntent):
            if intent.symbol or intent.symbols:
                return Conflict("不能同时指定列表和另一预设分析范围。", "Choose either a list or another preset scope.")
            if artifact.kind == "backtest_run" and len(group.symbols) > 100:
                return Conflict(
                    "该回测包含超过 100 个标的，无法直接用于预设分析；请先缩小列表。",
                    "This backtest has more than 100 instruments and cannot be used directly for preset analysis. Narrow it first.",
                )
            scope = "result_ref" if artifact.kind == "query_result" else "instruments"
            if intent.scope not in (None, scope):
                return Conflict(
                    "列表与预设分析范围不一致，请确认要分析整页还是该列表。",
                    "The list conflicts with the preset scope. Choose the whole page or the selected list.",
                )
            if artifact.kind == "query_result":
                fields = {"view": group.query.view, "scope": scope, "result_ref": reference,
                          "instrument_set_ref": None}
            elif artifact.kind == "backtest_run":
                fields = {"view": intent.view or group.market, "scope": scope,
                          "symbols": list(group.symbols), "result_ref": None, "instrument_set_ref": None,
                          "artifact_ref": reference}
            else:
                fields = {"view": intent.view or group.market, "scope": scope, "result_ref": None,
                          "instrument_set_ref": reference}
        elif isinstance(intent, ComposedQueryIntent):
            if artifact.kind != "query_result":
                return Conflict("该范围不是可继续筛选的查询结果。", "That artifact is not a filterable query result.")
            fields = {"view": group.query.view, "result_ref": reference}
        else:
            return Bound(intent, None)
        fields["list_group_number"] = None
        if hasattr(intent, "context_list_reference"):
            fields["context_list_reference"] = False
        if hasattr(intent, "artifact_ref") and artifact.kind != "backtest_run":
            fields["artifact_ref"] = None
        return Bound(intent.model_copy(update=fields), artifact)

    def bind_list_group_number(intent):
        number = getattr(intent, "list_group_number", None)
        if number is None:
            return Bound(intent, None)
        if not 1 <= number <= len(listed_group_ids):
            return Missing(
                "请先显示当前列表，再指定有效的组号。",
                "Display the current artifact choices first, then choose a valid group number.",
            )
        reference = listed_group_ids[number - 1]
        artifact = available_artifacts.get(reference)
        if not artifact:
            return Missing(*unavailable_context_list_message())
        return bind_stock_list(intent, artifact)

    def bind_artifact_reference(intent):
        reference = getattr(intent, "artifact_ref", None)
        if not reference:
            return Bound(intent, None)
        artifact = available_artifacts.get(reference)
        if not artifact:
            if getattr(intent, "context_list_reference", False):
                candidates = context_stock_list_candidates(
                    list(available_artifacts.values()),
                    view=getattr(intent, "view", None),
                    market=getattr(intent, "market", None),
                    allow_all=True,
                )
                if len(candidates) == 1:
                    return bind_stock_list(intent, candidates[0])
                if len(candidates) > 1:
                    return Ambiguous(tuple(candidates))
            return Missing(*unavailable_context_list_message())
        return bind_stock_list(intent, artifact)

    def check_view(view_id, reference=None):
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
        count = verified_list_count(intent)
        artifact = available_artifacts.get(intent.artifact_ref) if intent.artifact_ref else None
        if artifact and artifact.kind == "backtest_run":
            run = artifact.reference
            if intent.view and intent.view.split("_", 1)[0] != run.market:
                raise InvalidQueryPlan("Keep the market of the selected backtest run.")
            if count is not None and len(run.symbols) != count:
                raise InvalidQueryPlan("The verified backtest run has a different number of instruments than requested.")
            return intent.view or run.market, list(run.symbols), None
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
            raise InvalidQueryPlan("Use an exact artifact_ref or instrument_set_ref for a previously observed list.")
        markets = dimensions(text, MARKET_ALIASES)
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
        if getattr(intent, "artifact_ref", None) or getattr(intent, "list_group_number", None) is not None:
            return Bound(intent, None)
        if getattr(intent, "context_list_reference", False):
            reference = (getattr(intent, "result_ref", None)
                        or getattr(intent, "instrument_set_ref", None))
            if reference and reference not in available_artifacts:
                candidates = context_stock_list_candidates(
                    list(available_artifacts.values()),
                    view=getattr(intent, "view", None),
                    market=getattr(intent, "market", None),
                    allow_all=True,
                )
                if len(candidates) == 1:
                    return bind_stock_list(intent, candidates[0])
                if len(candidates) > 1:
                    return Ambiguous(tuple(candidates))
                return Missing(*unavailable_context_list_message())
        if not (getattr(intent, "context_list_reference", False) or observed_result_refs):
            return Bound(intent, None)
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
            return Bound(intent, None)
        if getattr(intent, "context_list_reference", False) and not (
            getattr(intent, "result_ref", None) or getattr(intent, "instrument_set_ref", None)
        ):
            conflicts_with_list = (
                isinstance(intent, BacktestIntent) and bool(intent.symbols)
                or isinstance(intent, StrategyResearchIntent)
                and (intent.steps is not None or bool(intent.symbols))
                or isinstance(intent, AnalysisPresetIntent)
                and (intent.scope == "whole_page" or bool(intent.symbols))
            )
            if conflicts_with_list:
                return Conflict(
                    "请选择已保存的列表，或明确指定新的分析范围。",
                    "Choose the saved list or explicitly specify a new analysis scope.",
                )
        if explicit_scope:
            return Bound(intent, None)

        candidates = context_stock_list_candidates(
            list(available_artifacts.values()), observed_result_refs,
            view=view, market=market, allow_all=bool(getattr(intent, "context_list_reference", False)),
        )
        if len(candidates) > 1:
            return Ambiguous(tuple(candidates))
        if not candidates:
            return Missing(
                f"当前会话中没有可引用的匹配股票列表；最多保存{max_stock_lists}组，旧列表可能已被新列表替换。"
                "请重新查询或筛选，再指定要使用的列表。",
                f"No matching stock list is available in this conversation. Up to {max_stock_lists} lists are retained; "
                "an older list may have been replaced. Query or filter the list again and select it.",
            )

        return bind_stock_list(intent, candidates[0])

    for action_index, intent in enumerate(plan.actions):
        if continuation and isinstance(intent, (StrategyResearchIntent, AnalysisPresetIntent)):
            resolved_view = continuation.view_after_market(text)
            if resolved_view and intent.view is None:
                intent = intent.model_copy(update={"view": resolved_view})
        binding = bind_list_group_number(intent)
        if not isinstance(binding, Bound):
            raise ScopeBindingNeeded(binding)
        intent = binding.intent
        binding = bind_artifact_reference(intent)
        if not isinstance(binding, Bound):
            raise ScopeBindingNeeded(binding)
        intent = binding.intent
        binding = bind_context_list_scope(intent)
        if not isinstance(binding, Bound):
            raise ScopeBindingNeeded(binding)
        intent = binding.intent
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
            selected_artifact = available_artifacts.get(intent.artifact_ref) if intent.artifact_ref else None
            chosen_run = (
                selected_artifact.reference
                if selected_artifact and selected_artifact.kind == "backtest_run" else None
            )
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
            prefix_count = intent.list_prefix_count
            if prefix_count is not None and not (chosen_result or chosen_set or chosen_run):
                ask("要取哪份已保存股票名单的前几只？请指定列表或组号。",
                    "Which saved stock list should I take the first instruments from? Specify a list or group number.")
            result_market = chosen_result.query.view.split("_", 1)[0] if chosen_result else None
            market = intent.market or (
                chosen_set.market if chosen_set else chosen_run.market if chosen_run else result_market
            )
            if not market:
                ask("要在哪个市场回测？", "Which market should I backtest?")
            check_market(market)
            if (
                (chosen_set and chosen_set.market != market)
                or (chosen_run and chosen_run.market != market)
                or (result_market and result_market != market)
            ):
                ask("所选市场与名单市场不同。请确认要用哪份名单。",
                    "The market differs from the instrument list. Which list should I use?")
            if chosen_result:
                if chosen_result.total <= 0:
                    ask("筛选列表没有匹配的股票，无法回测。请先调整筛选条件。",
                        "The filtered list has no matching instruments. Adjust the filter before backtesting.")
                if prefix_count is None and chosen_result.total > ANALYSIS_SCOPE_PAGE_SIZE:
                    ask("筛选列表超过单次回测可核验的 200 只上限，请先缩小筛选范围。",
                        "The filtered list exceeds the 200-instrument backtest limit. Narrow the filter first.")
                limit = ANALYSIS_SCOPE_PAGE_SIZE if prefix_count is None else max(
                    prefix_count, len(chosen_result.sample_symbols),
                )
                expected_rows = min(chosen_result.total, limit)
                next_offset = limit if limit < chosen_result.total else None
                data = await call("query_strategy_data", {
                    "query": chosen_result.query.model_dump(mode="json"),
                    "offset": 0, "limit": limit,
                })
                rows = data.get("rows") or []
                symbols = [row.get("SYMBOL") for row in rows]
                as_of = data.get("holdings_as_of") or data.get("as_of")
                source_table = chosen_result.query.steps[0].table
                if (
                    data.get("view") != chosen_result.query.view or data.get("offset") != 0
                    or data.get("table") != source_table
                    or data.get("next_offset") != next_offset or data.get("total") != chosen_result.total
                    or as_of != chosen_result.as_of or len(symbols) != expected_rows
                    or any(not isinstance(symbol, str) or not symbol.strip() for symbol in symbols)
                    or len(set(symbols)) != len(symbols)
                    or tuple(symbols[:len(chosen_result.sample_symbols)]) != chosen_result.sample_symbols
                ):
                    ask("这组筛选结果已变化或无法完整核验。请重新筛选后再回测。",
                        "The filtered result changed or could not be verified completely. Re-run the filter before backtesting.")
            elif not chosen_set and not chosen_run and (not intent.symbols or not all(
                quoted_in_conversation(symbol, whole_symbol=True) or (
                    observed_lookup and observed_lookup.market == market
                    and symbol.upper() == observed_lookup.symbol
                )
                for symbol in intent.symbols
            )):
                ask("请输入要回测的股票或 ETF 名称或代码。", "Provide the stock or ETF name or ticker to backtest.")
            if chosen_set:
                symbols = list(chosen_set.symbols)
            elif chosen_run:
                symbols = list(chosen_run.symbols)
            elif not chosen_result:
                symbols = intent.symbols
            if prefix_count is not None:
                if len(symbols) < prefix_count:
                    ask(f"所选名单只有 {len(symbols)} 只，少于要求的 {prefix_count} 只。请指定更小的数量。",
                        f"The saved list contains only {len(symbols)} instruments. Request fewer than {prefix_count}.")
                symbols = symbols[:prefix_count]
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
            if intent.context_list_reference and not intent.result_ref and not intent.artifact_ref:
                candidates = context_stock_list_candidates(
                    list(available_artifacts.values()),
                    observed_result_refs,
                    view=intent.view,
                    allow_all=True,
                )
                if len(candidates) > 1:
                    raise ScopeBindingNeeded(Ambiguous(tuple(candidates)))
                if not candidates:
                    raise ScopeBindingNeeded(Missing(*unavailable_context_list_message()))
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
            query = None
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
                except InvalidRatioFilter as exc:
                    fixed = _infer_ratio_scale_fix(query, text)
                    if fixed is not None:
                        try:
                            query = validate_query_fields(fixed, fields, require_ratio_units=True)
                        except InvalidRatioFilter as fixed_exc:
                            feedback = build_validation_feedback(fixed_exc, fixed, prior_feedback=validation_feedback, chinese=chinese)
                            if feedback["repeat_count"] >= 2:
                                raise ValidationLoopExhausted(str(fixed_exc)) from fixed_exc
                            raise fixed_exc
                    else:
                        feedback = build_validation_feedback(exc, query, prior_feedback=validation_feedback, chinese=chinese)
                        if feedback["repeat_count"] >= 2:
                            raise ValidationLoopExhausted(str(exc)) from exc
                        raise
                except InvalidDateFilter:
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


