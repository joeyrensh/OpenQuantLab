"""MCP tool catalog, observation projection, and LLM tool-calling rounds for mobile chat."""

import asyncio
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import re
from time import monotonic, time
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, TypeAdapter, ValidationError, model_validator

from finance import FINANCE_ROOT
from finance.utility.app_config import get_feature_int
from finance.dashreport.chat_context import (
    InstrumentSet, MAX_BACKTEST_RUNS, MAX_CONVERSATIONS, MAX_HISTORY_TURNS, MAX_STOCK_LISTS, SESSION_IDLE_SECONDS,
)
from finance.mcp_service.schemas.strategy_reads import (
    ComposedQueryInput, ComposedQueryOutput, InstrumentKind, InstrumentSearchInput,
    IndustryCatalogOutput, IndustryConstituentsInput, IndustryConstituentsOutput,
    InstrumentSearchOutput, Market, MarketScreenInput, MarketScreenOutput, PageSize, StrategyTableInput,
    StrategyTableOutput, TradeDateOutput,
)
from finance.mcp_service.scheduled_runs import ScheduledTask
from finance.utility.fileinfo import AmbiguousBacktestSymbol, FileInfo, InstrumentNotFound
from finance.utility.llm_client import ToolCall, ToolTurnResult, get_llm_settings, request_tool_turn
from finance.dashreport import chat_status
from finance.utility.strategy_query import (
    PERCENT_RATIO_FIELDS, StrategyQuery, StrategyView, TableStep, query_field_catalog, validate_query_fields,
)

PREFIX = "/dash-financial-report/chat"
ACCOUNT_CONFIRM_PATH = PREFIX + "/accounts/confirm"
ConversationId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
CHAT_ROUTER_PROMPT = FINANCE_ROOT / "conf/prompts/mobile_chat.md"
ASSETS = Path(__file__).with_name("mobile_chat")
CHAT_ASSETS = {name: ASSETS / name for name in ("chat.css", "chat.js")}
for shared_style in ("base.css", "ai_markdown.css"):
    CHAT_ASSETS[shared_style] = ASSETS.parent / "assets" / shared_style
MATHJAX_ASSETS = "https://cdn.jsdelivr.net/npm/mathjax@3.2.2/es5/"

READ = {
    "get_dashboard", "query_table", "get_chart", "get_backtest_chart", "get_settings", "list_views",
    "get_trade_date", "list_backtest_candidates", "get_backtest", "watch_backtest",
    "search_instruments", "query_strategy_data", "list_industries", "get_industry_constituents",
    "market_screen",
}
BACKTEST = "submit_backtest"
ANALYSIS = "submit_analysis"
ANALYSIS_TOOLS = {"submit_stock_analysis", "submit_preset_analysis", "submit_custom_research", ANALYSIS}
ACCOUNT_WRITE = {"create_dash_user", "reset_dash_user_password"}
ADMIN_WRITE = {"update_settings", "update_cron_schedule", "run_cron_task"} | ANALYSIS_TOOLS | ACCOUNT_WRITE
WRITE = ADMIN_WRITE | {BACKTEST}
SCHEDULED_LOG_WATCH = "watch_scheduled_strategy_log"
ADMIN_READ = {
    "list_cron_tasks", "get_scheduled_strategy_status", SCHEDULED_LOG_WATCH,
    "get_job", "watch_job", "list_analysis_presets",
}
SESSION_READ = {"get_session_status", "list_saved_stock_lists"}
INTERNAL_MCP_ONLY = {"submit_chat_confirmation", "get_chat_submission", ANALYSIS}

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
    "market_screen": MarketScreenOutput,
}
OUTPUT_CONTRACTS = {**PAGINATED_OUTPUTS, "get_trade_date": TradeDateOutput, "list_industries": IndustryCatalogOutput}
INDUSTRY_DISPLAY_PAGE = 25
INSTRUMENT_LIMIT = 100
MAX_AGENT_ITERATIONS = 8
# Fallback when features.mobile_chat.max_iterations is unset; defaults to the shipped value so
# a config-less environment behaves like production. Still validated against the ceiling above.
DEFAULT_AGENT_ITERATIONS = get_feature_int("mobile_chat", "max_iterations", 4, maximum=MAX_AGENT_ITERATIONS)
PUBLIC_SUMMARY_LIMIT = 600

SESSION_TOOL_DEFINITIONS = (
    {
        "name": "get_session_status",
        "description": "Read the status of tasks started in this chat tab and any pending confirmation preview.",
        "schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "list_saved_stock_lists",
        "description": "List and number the stock lists saved in this conversation tab so the user or assistant can reference them.",
        "schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
)

_ACCOUNT_TOOL_SCHEMAS = {
    "create_dash_user": {
        "type": "object",
        "properties": {
            "username": {"type": "string", "description": "Optional username pre-filled in the secure account creation form."},
        },
        "additionalProperties": False,
    },
    "reset_dash_user_password": {
        "type": "object",
        "properties": {
            "username": {"type": "string", "description": "Optional username pre-filled in the secure password reset form."},
        },
        "additionalProperties": False,
    },
}


class ClarificationNeeded(ValueError):
    """The user must supply or disambiguate a value before the action can be prepared."""


class MCPServiceError(RuntimeError):
    """MCP could not establish a session or complete a protocol request."""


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

    def add_result(self, tool_name, arguments, data):
        if tool_name == "search_instruments":
            market = data["market"]
        elif tool_name in {"query_table", "query_strategy_data"}:
            view = data.get("source_view") or data["view"]
            market = view.split("_", 1)[0]
        else:
            return

        rows = data.get("rows") or []
        symbols = {row["SYMBOL"].strip().upper() for row in rows if isinstance(row.get("SYMBOL"), str)}
        symbols = {symbol for symbol in symbols if 1 <= len(symbol) <= 16}
        if market not in {"cn", "us"} or not symbols:
            return
        self.candidates.update((market, symbol) for symbol in symbols)
        row_number = arguments.get("row_number")
        selected = row_number is not None and data.get("offset") == row_number - 1 and len(rows) == 1
        complete = data.get("offset") == 0 and data.get("next_offset") is None and data.get("total") == len(rows)
        filtered_symbol = arguments.get("symbol")
        exact = tool_name == "query_table" and isinstance(filtered_symbol, str) and symbols == {filtered_symbol.upper()}
        if tool_name == "search_instruments" and complete and data.get("total") == 1 and len(symbols) == 1:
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


class MarketScreenPageRequest(MarketScreenInput):
    tool: Literal["market_screen"]


TablePageRequest = Annotated[
    HoldingsPageRequest | InstrumentPageRequest | ComposedPageRequest
    | IndustryConstituentsPageRequest | MarketScreenPageRequest,
    Field(discriminator="tool"),
]
# Runtime validator for the discriminated union, so the batched restore endpoint can check
# each re-request item exactly like the single /table-page route does.
TABLE_PAGE_ADAPTER = TypeAdapter(TablePageRequest)


class ChartRenderRequest(BaseModel):
    """Re-request one previously shown chart by its stable arguments.

    A chart is delivered as a short-lived MCP artifact link, so restoring it on another
    device means asking for the same chart again, not replaying the old link. The literal
    view/kind sets mirror the MCP ``get_chart`` contract, which is the real validation
    boundary; a backtest ``run_id`` is additionally checked against the caller's account.
    """
    model_config = ConfigDict(extra="forbid")

    view: Literal["cn", "us", "cn_dynamic", "us_dynamic", "backtest"]
    kind: Literal[
        "annual_return", "heatmap", "industry_strength", "strategy", "trade",
        "pnl_trend", "industry_position", "industry_profit", "kline",
    ] = "annual_return"
    run_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    symbol: str | None = Field(default=None, max_length=16)
    days: int | None = Field(default=None, ge=1, le=3650)
    theme: Literal["light", "dark"] = "light"


class RestoreDataRequest(BaseModel):
    """Batched re-requests for one restored round's tables/charts.

    Each item is ``{"type": "chart", ...ChartRenderRequest fields}`` or
    ``{"type": "table", "tool": ..., "args": {...}}``. The gateway rebuilds them inside a
    single MCP session so a page refresh costs one request + one connection per requested
    round instead of one per item. Capped to keep a single request bounded.
    """
    model_config = ConfigDict(extra="forbid")

    items: list[dict] = Field(default_factory=list, max_length=24)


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

    def as_state(self) -> dict:
        """The account-state form of this card, safe to persist across restarts.

        The live expiry is monotonic, which restarts with the process, so the stored
        copy carries a wall-clock deadline instead. Credential fields are replaced even
        though the card is rebuilt from server-side data: this row is readable by
        whoever holds the account, and a password never belongs in it.
        """
        return {
            "id": self.id,
            "tool": self.name,
            "arguments": state_safe(self.arguments),
            "preview": state_safe(self.preview),
            "theme": self.theme,
            "expires_at": round(self.expires + _WALL_OFFSET, 3),
        }

    @classmethod
    def from_state(cls, stored):
        """Rebuild a persisted card, or return None if it is junk or out of time."""
        if not isinstance(stored, dict):
            return None
        identifier, tool, deadline = stored.get("id"), stored.get("tool"), stored.get("expires_at")
        if not (isinstance(identifier, str) and re.fullmatch(r"[0-9a-f]{32}", identifier)):
            return None
        if not (isinstance(tool, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,48}", tool)):
            return None
        if not isinstance(deadline, (int, float)):
            return None
        remaining = float(deadline) - time()
        if remaining <= 0:
            return None
        arguments, preview = stored.get("arguments"), stored.get("preview")
        return cls(
            identifier, tool,
            arguments if isinstance(arguments, dict) else {},
            monotonic() + remaining,
            preview if isinstance(preview, dict) else {},
            stored.get("theme") if stored.get("theme") in ("light", "dark") else "light",
        )


# A preview card lives on the monotonic clock, which restarts with the process. The
# state database needs a wall-clock deadline so the same account can still confirm the
# card after a Dash restart, or from another device.
_WALL_OFFSET = time() - monotonic()
_CREDENTIAL_FIELD = re.compile(r"password|passwd|secret|token|api[_-]?key|cookie|authorization", re.I)


def state_safe(value, depth=0):
    """Copy a preview into the account state without credentials or runaway size.

    The row is readable by whoever holds the account and is rewritten on every message,
    so it carries the card's shape, not arbitrary objects or long blobs.
    """
    if depth > 6:
        return "[truncated]"
    if isinstance(value, dict):
        return {
            str(key): ("[redacted]" if isinstance(key, str) and _CREDENTIAL_FIELD.search(key)
                       else state_safe(item, depth + 1))
            for key, item in list(value.items())[:64]
        }
    if isinstance(value, (list, tuple, set)):
        return [state_safe(item, depth + 1) for item in list(value)[:400]]
    if isinstance(value, str):
        return value[:4000]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:4000]


def setting_paths(parameters, sections):
    def visit(mapping, prefix=""):
        for key, value in mapping.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                yield from visit(value, path)
            else:
                yield path

    return list(visit({key: parameters[key] for key in sections if key in parameters}))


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


def backtest_run_limit(settings):
    limit = settings.get("max_backtest_runs", MAX_BACKTEST_RUNS)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("features.mobile_chat.max_backtest_runs must be an integer from 1 to 100")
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


def history_turn_limit(settings):
    """Rounds kept for cross-device restore; independent of the planner's prompt window."""
    limit = settings.get("max_history_turns", MAX_HISTORY_TURNS)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("features.mobile_chat.max_history_turns must be an integer from 1 to 100")
    return limit


def compact_observation(value, depth=3):
    if isinstance(value, str):
        return value[:160]
    if value is None or type(value) in (bool, int, float):
        return value
    if depth and isinstance(value, dict):
        return {key[:72]: compact_observation(item, depth - 1) for key, item in list(value.items())[:24]}
    if depth and isinstance(value, list):
        return [compact_observation(item, depth - 1) for item in value[:20]]
    return None


def planner_observation(output):
    """Forward a bounded projection of validated business data, never full logs or chart artifacts."""
    tool, data = output["tool"], output["data"]
    if tool == "get_settings":
        parameters = data.get("parameters", {})
        data = {
            "source": data.get("source"),
            "writable_sections": data.get("writable_sections", []),
            "parameters": {
                key: parameters[key] for key in data.get("writable_sections", []) if key in parameters
            },
        }
    snapshot = {}
    remaining = 6000
    truncated = data.get("next_offset") is not None or bool(data.get("offset", 0))
    row_cap = 30 if tool == "list_industries" else 12
    for key, value in data.items():
        if key in {"figure", "cron_log"}:
            continue
        if isinstance(value, list):
            snapshot[f"{key}_returned"] = len(value)
            sample = []
            for item in value[:row_cap]:
                compact = compact_observation(item)
                if len(json.dumps([*sample, compact], ensure_ascii=False)) > min(3600, remaining):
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
    if "result_ref" in output:
        snapshot["artifact_id"] = output["result_ref"]
    if "instrument_set_ref" in output:
        snapshot["artifact_id"] = output["instrument_set_ref"]
    return {"tool": tool, "data": snapshot, "truncated": truncated}


def analysis_scope_summary(query, result, chinese):
    windows = iter(result.get("trade_date_windows") or [])
    labels = []
    operators = {
        "eq": "=",
        "ne": "≠",
        "not_eq": "≠",
        "gt": ">",
        "gte": "≥",
        "lt": "<",
        "lte": "≤",
        "contains": "包含" if chinese else "contains",
        "not_contains": "不包含" if chinese else "not_contains",
        "exclude": "排除" if chinese else "exclude",
        "excludes": "排除" if chinese else "excludes",
        "in": "属于" if chinese else "in",
        "not_in": "排除" if chinese else "not_in",
    }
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
                op_label = operators.get(step["operator"], step["operator"])
                labels.append(f"{step['field']} {op_label} {value}")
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


def select_llm_tools(mcp_tools):
    """Expose clean MCP tools plus session helpers, sanitizing password inputs from model schemas."""
    tools = []
    for tool in mcp_tools:
        name = tool["name"]
        if name in INTERNAL_MCP_ONLY:
            continue
        if name in _ACCOUNT_TOOL_SCHEMAS:
            # Password is entered by the user in the browser confirmation form, never generated by the LLM.
            tools.append({
                "name": name,
                "description": tool.get("description") or "",
                "schema": _ACCOUNT_TOOL_SCHEMAS[name],
            })
            continue
        schema = dict(tool.get("schema") or {"type": "object", "properties": {}})
        if name in {"submit_stock_analysis", "submit_custom_research"} and isinstance(schema.get("properties"), dict):
            props = {k: v for k, v in schema["properties"].items() if k != "backtest_context"}
            schema = {**schema, "properties": props}
        if name == "update_settings" and isinstance(schema.get("properties"), dict):
            # expected_revision is fetched automatically during write preview.
            props = {k: v for k, v in schema["properties"].items() if k != "expected_revision"}
            req = [r for r in (schema.get("required") or ()) if r != "expected_revision"]
            schema = {**schema, "properties": props, **({"required": req} if req else {})}
            if not req:
                schema.pop("required", None)
        tools.append({
            "name": name,
            "description": tool.get("description") or "",
            "schema": schema,
        })
    tools.extend(SESSION_TOOL_DEFINITIONS)
    return tools


def build_system_prompt(runtime_context):
    instructions = CHAT_ROUTER_PROMPT.read_text(encoding="utf-8").strip()
    compact_context = {key: value for key, value in runtime_context.items() if value not in (None, [], {}, ())}
    return f"{instructions}\n\n## Runtime Context\n{json.dumps(compact_context, ensure_ascii=False)}"


def _describe_tool_calls(tool_calls: tuple[ToolCall, ...], lang=None) -> str:
    # Progress chrome follows the configured status language, not the language of the
    # user's message, so the Activity panel stays in one consistent language. Copy and
    # friendly tool names live in chat_status (single source of truth).
    return chat_status.describe_tools(tool_calls, lang)


async def run_tool_round(emit, round_number, chinese, messages, tools, *, settings=None,
                        status_lang=None) -> ToolTurnResult:
    llm_settings = settings if settings is not None else get_llm_settings("mobile_chat")
    turn = await asyncio.to_thread(request_tool_turn, llm_settings, messages, tools)
    if emit:
        lang = chat_status.resolve(status_lang)
        if turn.tool_calls:
            summary = _describe_tool_calls(turn.tool_calls, lang)
        elif turn.text:
            summary = chat_status.stage("finalize", lang)
        else:
            summary = ""
        if summary:
            await emit("planning_summary", {"round": round_number, "text": summary})
    return turn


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
    raw_steps = list(query.steps or ())
    if not raw_steps:
        raise ValueError("A context list must be based on an instrument table and preserve its rows.")

    normalized_steps = []
    changed = False
    for idx, step in enumerate(raw_steps):
        if isinstance(step, dict):
            LOG.warning(
                "validate_context_list_query received raw dict step idx=%d view=%s step=%r",
                idx,
                view,
                step,
            )
            step = StrategyQuery.model_validate({"view": view, "steps": [step]}).steps[0]
            changed = True
        normalized_steps.append(step)

    source, *steps = normalized_steps
    if (
        query.view != view or not isinstance(source, TableStep)
        or source.table not in {"detail", "detail_short", "cn_etf"}
        or source.view not in (None, view)
        or any(getattr(step, "op", None) not in {"filter", "date_month", "recent_trade_days", "sort", "top"} for step in steps)
    ):
        raise ValueError("A context list must be based on an instrument table and preserve its rows.")

    target_query = query.model_copy(update={"steps": normalized_steps}) if changed else query
    return validate_query_fields(target_query, query_field_catalog())


