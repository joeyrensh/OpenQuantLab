"""OpenQuantLab Streamable HTTP behind a local HTTPS proxy or SSH tunnel."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, aclosing
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime
import functools
import importlib
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import time
from threading import Lock
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import Tool
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import AwareDatetime, Field, TypeAdapter
from starlette.responses import FileResponse, HTMLResponse, Response

from finance import FINANCE_ROOT
from finance.mcp_service.chat_submissions import ChatSubmissions, RejectedSubmission, canonical_json
from finance.mcp_service.schemas.strategy_reads import (
    ComposedQueryOutput, IndustryCatalogOutput, IndustryCode, IndustryConstituentsOutput,
    IndustryFilter, IndustryKeyword, IndustrySource, InstrumentKind, InstrumentSearchOutput, Market, MarketScreenOutput,
    Offset, PageSize, QueryPipeline, RowNumber, ScreenInstrument, ScreenRet, ScreenSymbols, SearchTerm, ValueBound,
    StrategyTableOutput, SymbolFilter, TradeDateOffset, TradeDateOutput,
)
from finance.utility.fileinfo import FileInfo
from finance.utility.app_config import get_positive_config_int
from finance.utility.strategy_query import (
    ANALYSIS_SCOPE_PAGE_SIZE, StrategyQuery, StrategyTable, StrategyView, analysis_scope_symbols,
    execute_strategy_query, query_field_catalog, validate_analysis_scope_query,
)
from finance.utility.task_stream import (
    ANALYSIS_PREVIEW_PREFIX, ANALYSIS_REASONING_PREFIX, ANALYSIS_THINKING_PREFIX,
    CRON_LOG_PREFIX, SCHEDULED_LOG_STATE_PREFIX,
)
from charts import ChartArtifacts, render_in_worker
from jobs import Jobs
from scheduled_runs import LOG_NAMES, ScheduledRunStatus, ScheduledTask, follow_scheduled_log, scheduled_run_status
import operations as ops

STATE = Path(os.getenv("OPENQUANT_MCP_STATE", "/var/lib/openquantlab-mcp"))
TOKENS = Path(os.getenv("OPENQUANT_MCP_TOKENS", "/etc/openquantlab-mcp/tokens.json"))
CLIENT_URL = os.getenv("OPENQUANT_MCP_CLIENT_URL", "http://127.0.0.1:8765")
PUBLIC_HOST = os.getenv("OPENQUANT_MCP_PUBLIC_IP", "")
PUBLIC_IP = PUBLIC_HOST.encode("ascii")
ALLOWED_HOSTS = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*"]
ALLOWED_ORIGINS = ["http://127.0.0.1", "http://127.0.0.1:*", "http://localhost", "http://localhost:*"]
if PUBLIC_HOST:
    ALLOWED_HOSTS.extend([PUBLIC_HOST, f"{PUBLIC_HOST}:443"])
    ALLOWED_ORIGINS.append(f"https://{PUBLIC_HOST}")
UI = "ui://openquantlab/chart-v1.html"
CHART_TEMPLATE = Path(__file__).with_name("chart.html").read_text(encoding="utf-8")
LOCK = Lock()
OWNER_DIR = STATE / "backtest-owners"
OWNER_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
# Chart artifacts are short-lived views; both the pruning window and the advertised
# expires_in_seconds come from one retention setting so Dash and MCP can never drift apart.
CHART_ARTIFACT_SECONDS = get_positive_config_int("retention", "chart_artifact_seconds", 900)
CHART_ARTIFACT_MAX = get_positive_config_int("retention", "chart_artifact_max", 24)
ARTIFACTS = ChartArtifacts(STATE / "charts", CLIENT_URL,
                           ttl_seconds=CHART_ARTIFACT_SECONDS, max_files=CHART_ARTIFACT_MAX)
JOBS = Jobs(STATE / "jobs")
CHAT_SUBMISSIONS = ChatSubmissions(STATE / "chat-submissions.sqlite3")
READ = ToolAnnotations(readOnlyHint=True)
WRITE = ToolAnnotations(readOnlyHint=False)


def _warm_serial_imports() -> None:
    """Import the heavy, lazily-loaded modules once, serially, in the main thread.

    The read/backtest tool handlers import ``finance.dashreport.*`` (which imports
    pandas) lazily *inside* async functions, so the first import runs on the anyio
    worker threadpool. When two workers race the very first ``import pandas``,
    pandas' own self-import (``pandas/__init__.py`` -> ``from pandas import testing``)
    can leave ``sys.modules['pandas']`` half-initialized, and every later call then
    raises ``AttributeError: partially initialized module 'pandas'`` until the
    process is restarted. Warming these modules single-threaded here, before the
    app starts serving, removes that cold-start race. Each import is best-effort:
    a failure is swallowed and the handler simply falls back to its lazy import.
    """
    for module in (
        "pandas",
        "finance.dashreport.data_loader",
        "finance.dashreport.accounts",
        "finance.dashreport.chat_state",
        "finance.dashreport.backtest_tasks",
        "finance.dashreport.pages.common_prompt_presets",
        "finance.utility.toolkit",
        "finance.utility.industry_directory",
        "finance.utility.llm_client",
        "finance.utility.custom_query",
    ):
        try:
            importlib.import_module(module)
        except Exception:  # pragma: no cover - warm-up is best-effort only
            pass

View = Literal["cn", "us", "cn_dynamic", "us_dynamic", "backtest"]
Chart = Literal[
    "annual_return", "heatmap", "industry_strength", "strategy", "trade",
    "pnl_trend", "industry_position", "industry_profit", "kline",
]


@dataclass(frozen=True)
class Identity:
    name: str
    role: str
    account: str = ""

    @property
    def owner(self) -> str:
        """The key every task, run and receipt of this caller is grouped under.

        A token names a whole role, so many Dash users share it. When a trusted
        local gateway tells us which signed-in account the work belongs to, that
        account is the owner; otherwise we fall back to the token identity.
        """
        return self.account or self.name


IDENTITY: ContextVar[Identity] = ContextVar("openquantlab_identity")


def refusals_visible(function):
    """Carry a deliberate refusal to the reader who has to act on it.

    The MCP kernel keeps the text of a ``ToolError`` but reduces any other exception
    to "Error executing tool <name>", so an over-quota answer or a missing API key
    would otherwise reach the Dash card or the chat as a shrug while the real reason
    sat in the service journal. Raising it as ``ToolError`` is also what the kernel
    counts as anticipated, so the log stops carrying a traceback per refusal.
    """
    @functools.wraps(function)
    def visible(*args, **kwargs):
        from finance.utility.llm_client import LLMConfigurationError

        try:
            return function(*args, **kwargs)
        except (ValueError, LLMConfigurationError) as exc:
            raise ToolError(str(exc)) from exc

    return visible


def admin() -> Identity:
    identity = IDENTITY.get()
    if identity.role != "superadmin":
        raise ValueError("This operation requires the superadmin role")
    return identity


DashUsername = Annotated[str, Field(min_length=1, max_length=128)]
DashPassword = Annotated[
    str,
    Field(min_length=1, max_length=1024, repr=False, json_schema_extra={"format": "password", "writeOnly": True}),
]


def create_dash_user(username: DashUsername, password: DashPassword,
                     expires_at: AwareDatetime | None = None) -> dict[str, Any]:
    """SUPERADMIN. Create an ordinary Dash account. Supply the password through a secure input.

    expires_at optionally takes an ISO 8601 timestamp with an explicit timezone offset.
    Returns the account ID, username, expiry, and enabled status.
    """
    admin()
    from finance.dashreport.accounts import AccountStore

    try:
        return {"user": AccountStore().create_user(username, password, expires_at)}
    except ValueError as exc:
        raise ToolError(str(exc)) from None


def reset_dash_user_password(username: DashUsername, password: DashPassword) -> dict[str, Any]:
    """SUPERADMIN. Set a new password for an ordinary Dash account and revoke its active sessions.

    Supply the password through a secure input. Returns only account metadata.
    """
    admin()
    from finance.dashreport.accounts import AccountStore

    try:
        return {"user": AccountStore().reset_user_password(username, password)}
    except (LookupError, ValueError) as exc:
        raise ToolError(str(exc)) from None


def private_input_tool(function):
    tool = Tool.from_function(function, annotations=WRITE)
    # The SDK returns validation errors to callers, including failures on other fields.
    arguments = tool.fn_metadata.arg_model
    arguments.model_config = {**arguments.model_config, "hide_input_in_errors": True}
    arguments.model_rebuild(force=True)
    return tool


ChatSubmissionId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
ChatAction = Literal[
    "submit_backtest", "submit_analysis", "run_cron_task", "update_settings",
    "create_dash_user", "reset_dash_user_password",
]
_JSON_ARGUMENTS = TypeAdapter(dict[str, Any])
_CHAT_ARGUMENT_LIMIT = get_positive_config_int("chat_limits", "argument_limit_bytes", 65536)


def submit_chat_confirmation(submission_id: ChatSubmissionId, action: ChatAction,
                             arguments: dict[str, Any]) -> dict[str, Any]:
    """Submit one already-confirmed Chat operation and return its durable receipt.

    Reuse the same submission ID for the same confirmation. Each authenticated
    principal can execute only the operations exposed to its role.
    """
    principal = IDENTITY.get()
    tool = _CHAT_ACTIONS.get(action)
    if tool is None or (action != "submit_backtest" and principal.role != "superadmin"):
        raise ToolError("This action is not available to the current role.")
    try:
        if len(canonical_json(arguments).encode("utf-8")) > _CHAT_ARGUMENT_LIMIT:
            raise ToolError("The confirmation arguments exceed the size limit.")
        if set(arguments) - tool.fn_metadata.arg_model.model_fields.keys():
            raise ToolError("The confirmation contains unexpected argument fields.")
        validated = tool.fn_metadata.validate_arguments(arguments)
        normalized = _JSON_ARGUMENTS.dump_python(validated, mode="json")
    except (TypeError, ValueError, RecursionError):
        # Never echo nested argument values from validation, including passwords.
        raise ToolError("Invalid confirmation arguments.") from None
    if action == "run_cron_task" and validated.get("dry_run"):
        raise ToolError("Use the existing schedule preview before submitting a confirmation.")

    def execute():
        try:
            result = tool.fn(**validated)
        except (ValueError, ToolError) as exc:
            raise RejectedSubmission(str(exc)) from None
        if action == "submit_backtest" and result.get("status") == "busy":
            from finance.dashreport.backtest_tasks import backtest_capacity_detail
            identity = IDENTITY.get()
            capacity = backtest_capacity_detail(identity.owner)
            if capacity["pool_active"] >= capacity["global_backtest"]:
                raise RejectedSubmission(
                    f"The backtest pool is full ({capacity['global_backtest']} concurrent runs). "
                    "Wait for an active backtest to finish."
                )
            if capacity["account_active"] >= capacity["per_account"]:
                raise RejectedSubmission(
                    f"This account already has {capacity['account_active']} task(s) running "
                    f"(limit {capacity['per_account']}, shared with AI analysis and backtests). "
                    "Wait for one to finish."
                )
            raise RejectedSubmission(
                "This tab already has a backtest running or that backtest is still reserving resources. "
                "Wait for it to finish."
            )
        return result

    try:
        return CHAT_SUBMISSIONS.submit(f"{principal.role}:{principal.owner}", submission_id,
                                       action, normalized, execute)
    except RejectedSubmission as exc:
        raise ToolError(str(exc)) from None


def get_chat_submission(submission_id: ChatSubmissionId) -> dict[str, Any]:
    """Read the current authenticated principal's confirmation receipt without submitting anything."""
    principal = IDENTITY.get()
    return CHAT_SUBMISSIONS.get(f"{principal.role}:{principal.owner}", submission_id)


user_server = MCPServer("openquantlab", tools=[private_input_tool(submit_chat_confirmation)])
admin_server = MCPServer("openquantlab", tools=[
    private_input_tool(submit_chat_confirmation),
    private_input_tool(create_dash_user),
    private_input_tool(reset_dash_user_password),
])
for server in (user_server, admin_server):
    server.add_tool(get_chat_submission, annotations=READ)


def check_run(run_id: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("Invalid backtest run ID")
    principal = IDENTITY.get()
    if principal.role == "superadmin":
        # The server operator can also inspect a run ID obtained from the Dash browser.
        return
    try:
        owner = (OWNER_DIR / run_id).read_text(encoding="utf-8")
    except FileNotFoundError:
        owner = None
    if owner != principal.owner:
        raise ValueError("Backtest run not found for this account")


def public_tool(*, annotations=READ, meta=None):
    def decorate(function):
        for server in (user_server, admin_server):
            server.tool(annotations=annotations, meta=meta)(function)
        return function
    return decorate


def template(figure=None):
    from plotly.offline import get_plotlyjs_version

    safe = figure.replace("<", "\\u003c") if figure is not None else "null"
    version = get_plotlyjs_version()
    html = CHART_TEMPLATE.replace("__PLOTLY_VERSION__", version)
    if figure is not None:
        html = html.replace(f"https://cdn.plot.ly/plotly-{version}.min.js", "/assets/plotly.min.js")
    return html.replace("__STANDALONE_JSON__", safe)


def chart_widget() -> str:
    return template()


for mcp in (user_server, admin_server):
    mcp.resource(
        UI,
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"csp": {"resourceDomains": ["https://cdn.plot.ly"]}}},
    )(chart_widget)


@public_tool()
def list_views() -> dict[str, Any]:
    """List strategy pages, their available charts and tables, and their queryable fields."""
    return {**ops.chart_views(), "query_fields": query_field_catalog()}


@public_tool()
def get_dashboard(view: Literal["cn", "us", "cn_dynamic", "us_dynamic"]) -> dict[str, Any]:
    """Read portfolio data for the A-share or US main or dynamic strategy."""
    return ops.dashboard(view)


@public_tool()
def get_trade_date(market: Market, offset: TradeDateOffset = 0, as_of: date | None = None) -> TradeDateOutput:
    """Read the A-share (cn) or US (us) market trading date T−offset.

    T is the latest trading session on or before as_of (YYYY-MM-DD).
    When omitted, as_of is the calendar date in the market's local time zone.
    Weekends and configured exchange holidays are skipped. Offset 0 returns T; offset 1 returns T−1.
    """
    from finance.utility.toolkit import ToolKit

    timezone, lookup = {
        "cn": ("Asia/Shanghai", ToolKit.get_cn_latest_trade_date),
        "us": ("America/New_York", ToolKit.get_us_latest_trade_date),
    }[market]
    cutoff = as_of or datetime.now(ZoneInfo(timezone)).date()
    try:
        compact_date = lookup(offset, as_of=cutoff)
    except (OSError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else f"The {market.upper()} holiday calendar is unavailable."
        raise ToolError(message) from None
    return TradeDateOutput(market=market, offset=offset, as_of=cutoff,
                           trade_date=datetime.strptime(compact_date, "%Y%m%d").date())


@public_tool()
def query_table(view: StrategyView, table: StrategyTable = "detail",
                symbol: SymbolFilter | None = None, industry: IndustryFilter | None = None,
                row_number: RowNumber | None = None,
                offset: Offset = 0, limit: PageSize = 50) -> StrategyTableOutput:
    """Return one strategy page's table in its existing order, optionally filtered.

    category = Industries List (行业明细); detail = Position Holding (持仓明细);
    detail_short = Position Reduction (减仓明细); cn_etf = ETF Position Holding (ETF持仓明细).
    The CN main view supports all four. The US main view has no ETF table.
    Dynamic views only support detail. Use list_views for the page and table IDs.
    Set row_number (1-based) to fetch one specific position row in existing order.
    Use query_strategy_data for aggregation or ranking, and search_instruments for market-wide name/code lookup.
    Call this tool ONCE per question. The client renders the result as one paginated table and fetches
    later pages itself, so do not loop over offset to collect the whole list - repeated calls each render a
    separate table of the same rows. Filter with symbol/industry, or use row_number, when you need a subset.
    The client already shows the rows, so summarise findings in prose instead of re-emitting a markdown
    table of the same data.
    """
    if row_number is not None:
        offset = row_number - 1
        limit = 1
    return StrategyTableOutput.model_validate(ops.table_rows(view, table, symbol, industry, offset, limit))


@public_tool()
def query_strategy_data(query: QueryPipeline, offset: Offset = 0,
                        limit: PageSize = 10,
                        artifact_id: str | None = None) -> Annotated[CallToolResult, ComposedQueryOutput]:
    """Run a read-only table or industry-members pipeline with filtering, sorting, top N and COUNT.

    References take a field from an earlier 1-based step. For the leading industry use
    category (view=null for the query's page), sort IDX ascending, top 1, then industry_members with that step's IND.
    Industry scope market returns all mapped equities; holdings restricts to the selected strategy.
    For industries with the most dynamic holdings, start with detail, group_count by IND with distinct SYMBOL,
    then sort the generated COUNT descending. Use the field catalog in list_views for field IDs.
    Use recent_trade_days on a date field to match the latest N sessions through the source strategy snapshot.
    Pass artifact_id of a prior query_result to refine that saved list with additional filter/sort/top steps.
    Top N and counts run on unpaginated data. Call this tool ONCE per question: the client renders one
    paginated table and fetches later pages itself, so do not loop over offset to collect rows yourself.
    """
    if artifact_id:
        return CallToolResult(
            content=[TextContent(type="text", text="artifact_id must be expanded before calling query_strategy_data.")],
            isError=True,
        )
    try:
        data = execute_strategy_query(query, tables=ops.TABLES, get_dashboard=ops.dashboard, offset=offset, limit=limit)
    except ValueError as exc:
        return CallToolResult(content=[TextContent(type="text", text=str(exc))], isError=True)
    result = ComposedQueryOutput.model_validate(data)
    return CallToolResult(
        content=[TextContent(type="text", text=f"{result.total} rows")],
        structuredContent=result.model_dump(mode="json", exclude_unset=True),
    )


@public_tool()
def search_instruments(market: Market, query: SearchTerm, kind: InstrumentKind = "any",
                       offset: Offset = 0, limit: PageSize = 100) -> InstrumentSearchOutput:
    """Find market-wide symbol/name matches in the specified market's latest daily file.

    Accepts names, tickers, and bare codes. A search may return multiple candidates; use the selected row's
    canonical SYMBOL with subsequent analysis or backtest tools.
    For ETF code lists, pass kind="etf" and a name keyword, such as query="消费".
    CN ETF symbols use the ETF prefix. US ETF results use ETF labels in the market data.
    This searches the market file independently of strategy holdings. Use next_offset for more matches.
    """
    matches, trade_date = FileInfo.search_instruments(market, query, etf_only=kind == "etf")
    return InstrumentSearchOutput.model_validate({
        "market": market, "kind": kind, "query": query,
        "as_of": trade_date.isoformat() if trade_date else None,
        "rows": [{"SYMBOL": symbol, "NAME": name} for symbol, name in matches[offset:offset + limit]],
        "total": len(matches), "offset": offset,
        "next_offset": offset + limit if offset + limit < len(matches) else None,
    })


@public_tool()
def market_screen(market: Market,
                  industry: Annotated[str | None, Field(description="Exact industry name from list_industries. Prefer this: it bounds the scan to one industry instead of the whole market.")] = None,
                  sector: Annotated[str | None, Field(description="Exact sector name from list_industries.")] = None,
                  industry_kw: Annotated[str | None, Field(description="Case-insensitive substring across industry and sector names, for a loose match.")] = None,
                  name_kw: Annotated[str | None, Field(description="Case-insensitive substring of the security name, e.g. 银行 or Bank.")] = None,
                  symbols: ScreenSymbols | None = None,
                  instrument: Annotated[ScreenInstrument, Field(description="stock (default) screens only industry-mapped equities, which drops the index and fund symbols the market file also carries; etf screens fund symbols; any screens the whole market file.")] = "stock",
                  ret: ScreenRet | None = None,
                  with_dividend: Annotated[bool, Field(description="Attach the trailing-12-month dividend yield percent. Cheap: it reuses the cached market-wide map.")] = True,
                  pe_min: ValueBound = None,
                  pe_max: ValueBound = None,
                  close_min: ValueBound = None,
                  close_max: ValueBound = None,
                  total_value_min: ValueBound = None,
                  total_value_max: ValueBound = None,
                  dividend_yield_min: ValueBound = None,
                  dividend_yield_max: ValueBound = None,
                  ret_min: ValueBound = None,
                  ret_max: ValueBound = None,
                  sort_by: Annotated[str, Field(description="Row field to rank by: close, pe, total_value, name, symbol, dividend_yield, or a requested window such as ret_20d.")] = "total_value",
                  sort_dir: Literal["asc", "desc"] = "desc",
                  max_symbols: Annotated[int, Field(ge=1, le=3000, description="Hard cap on symbols whose history is read. Results are cut to the first N in sort order and truncated=true is returned.")] = 1200,
                  sessions: Annotated[int, Field(ge=2, le=260, description="Maximum daily files to consider. Only the deepest ret+1 files are actually read.")] = 253,
                  as_of: Annotated[date | None, Field(description="Screen at this calendar date instead of the newest stored session. Returns null values for windows beyond the stored history.")] = None,
                  offset: Offset = 0, limit: PageSize = 50) -> MarketScreenOutput:
    """Screen the whole market on industry, name, latest close, price change, latest PE and dividend yield.

    Combines free-form filters with optional trading-session returns and paginates the result.
    ret is what costs I/O: [1] is 某日涨幅, [20] about a month, [250] about a year. Omit ret for a
    snapshot-only screen (industry, name, close, pe, total_value, dividend_yield), which reads no
    history at all and is the cheapest call. When ret is set the scan reads only the newest
    max(ret)+1 daily files, and only for at most max_symbols candidates, so narrow first with
    industry, sector, symbols, name_kw or instrument, then widen.
    The market file also carries indices and fund symbols; instrument="stock" (the default) keeps
    industry-mapped equities, so a capitalisation-ranked screen does not fill up with index rows.
    sort_by accepts any row field including a requested ret value such as "ret_20d"; sorting by a
    ret window requires asking for it in ret. ret is forward-adjusted (前复权), matching the backtest
    chain and TickerInfo.get_history_data_fqt, so a dividend or split no longer reads as a price drop;
    close/pe/total_value are the newest snapshot's raw values, identical to adjusted on that day.
    pe and total_value come from the newest daily snapshot only and may be null for older dates.
    Numeric thresholds belong here, not in your own reasoning: pass pe_min/pe_max, close_min/close_max,
    total_value_min/total_value_max, dividend_yield_min/dividend_yield_max and ret_min/ret_max to get
    exactly the matching rows. A row whose screened value is null is excluded, since an unknown PE cannot
    satisfy PE<30; the note says how many rows were dropped that way. Bounds are applied before max_symbols
    truncation, so filtered_total is the true number of matches. ret_min/ret_max compare against the deepest
    window in ret and the response echoes which column that was.
    Call this tool ONCE per question. The client renders the result as one paginated table and fetches later
    pages itself, so do not loop over offset to collect rows yourself - repeated calls each render a separate
    table and the answer becomes unreadable. If a screen returns more rows than you need, tighten a bound or
    sort rather than paging. Read notes and truncated before concluding a screen found nothing.
    The client renders rows as a table, so summarise the finding in prose instead of re-emitting a
    markdown table of the same rows.
    """
    from finance.utility.market_screen import ScreenError, market_screen as run_screen

    try:
        data = run_screen(
            market, industry=industry, sector=sector, industry_kw=industry_kw, name_kw=name_kw,
            symbols=symbols, instrument=instrument, ret=ret, with_dividend=with_dividend,
            pe_min=pe_min, pe_max=pe_max, close_min=close_min, close_max=close_max,
            total_value_min=total_value_min, total_value_max=total_value_max,
            dividend_yield_min=dividend_yield_min, dividend_yield_max=dividend_yield_max,
            ret_min=ret_min, ret_max=ret_max,
            sessions=sessions, max_symbols=max_symbols, sort_by=sort_by, sort_dir=sort_dir,
            offset=offset, limit=limit, as_of=as_of,
        )
    except ScreenError as exc:
        raise ToolError(str(exc)) from None
    return MarketScreenOutput.model_validate(data)


@public_tool()
def list_industries(market: Market, source: IndustrySource = "local",
                    keyword: IndustryKeyword | None = None) -> IndustryCatalogOutput:
    """List the exact classification codes and names for one market and data source.

    Use local for the existing market mapping. Use online for the current A-share
    index provider catalog when the user requests a live constituent lookup.
    Pass keyword to filter industries by name, parent category, or code.
    Use the returned code and source together in get_industry_constituents.
    """
    from finance.utility.industry_directory import IndustrySourceError, industry_catalog

    try:
        catalog = industry_catalog(market, source)
    except IndustrySourceError as exc:
        raise ToolError(str(exc)) from None
    if keyword:
        needle = keyword.strip().casefold()
        matched = [
            entry for entry in catalog["industries"]
            if needle in entry["name"].casefold()
            or needle in entry["code"].casefold()
            or (entry.get("parent") and needle in entry["parent"].casefold())
        ]
        catalog = {**catalog, "industries": matched}
    return IndustryCatalogOutput.model_validate(catalog)


@public_tool()
def get_industry_constituents(market: Market, source: IndustrySource, code: IndustryCode,
                              offset: Offset = 0, limit: PageSize = 25) -> IndustryConstituentsOutput:
    """Read the member securities for an exact code from list_industries in the same market and source.

    Returns classification, source, constituent date where available, and paginated
    canonical symbols. A complete result with more pages must be read through its
    final page before the full set can be reused for analysis or backtesting.
    A result flagged incomplete is not an executable instrument list.
    """
    from finance.utility.industry_directory import IndustrySourceError, industry_constituents

    try:
        result = industry_constituents(market, source, code, offset, limit)
    except IndustrySourceError as exc:
        raise ToolError(str(exc)) from None
    return IndustryConstituentsOutput.model_validate(result)


@public_tool()
def list_backtest_candidates(market: Literal["cn", "us"], limit: int = 100) -> dict[str, Any]:
    """List the dynamic-list candidates that the Dash backtest page uses."""
    import pandas as pd

    if not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200")
    path = FINANCE_ROOT / f"{market}stockinfo" / "dynamic_list.csv"
    if path.exists():
        symbols = pd.read_csv(path, usecols=["symbol"], dtype=str)["symbol"].dropna().tolist()
    else:
        symbols = []
    if symbols:
        return {"market": market, "symbols": symbols[:limit], "total": len(symbols), "source": "dynamic_list"}
    fallback = ["SZ002077", "SZ002119"] if market == "cn" else ["AAPL", "MSFT", "GOOGL"]
    return {"market": market, "symbols": fallback[:limit], "total": len(fallback), "source": "dash_fallback"}


@public_tool(annotations=WRITE)
@refusals_visible
def submit_backtest(market: Literal["cn", "us"] | None = None,
                    symbols: list[str] | None = None,
                    artifact_id: str | None = None,
                    prefix_count: Annotated[int, Field(ge=1, le=100)] | None = None,
                    trade_date: str | None = None,
                    start_date: str | None = None,
                    parameter_overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Start a stock backtest and return a run_id.

    Either supply explicit market + symbols=[...], or supply artifact_id from conversation artifacts
    (optional prefix_count takes the first N instruments from that saved list in order).
    Date range: trade_date is the END date (omit to use the latest locally available
    price date); start_date is the optional FIRST date of the window (ISO YYYY-MM-DD).
    To backtest "from 2026-01-01" pass start_date='2026-01-01' and leave trade_date as
    the latest date; to end earlier pass trade_date. Omit start_date for all history.
    start_date must not be after trade_date. Do NOT put start_date in parameter_overrides
    or update_settings — it is a submit_backtest argument, not a config field.
    Supply full symbols, company or ETF names as written by the user, or bare
    six-digit CN codes. Names and bare codes are matched against the latest
    market data. If several instruments match, ask the user to choose a full symbol.
    By default use online Dash settings. To override parameters only for this
    run, supply a nested patch such as
    {"backtest_settings": {"window_metrics": {"risk_window": 30}}}.
    Read get_settings for the available backtest_settings keys. Do not call
    update_settings for a temporary run. Chart ranges are supplied to get_chart.
    """
    from finance.dashreport.backtest_tasks import start_backtest_task

    if artifact_id or prefix_count is not None:
        raise ValueError("artifact_id and prefix_count are resolved before backtest submission.")
    if market not in ("cn", "us") or not symbols:
        raise ValueError("market ('cn' or 'us') and non-empty symbols are required.")
    if trade_date is None:
        _, available_date = FileInfo.latest_stock_snapshot(market)
        if available_date is None:
            raise ValueError(f"No local price history is available for the {market.upper()} market.")
        trade_date = available_date.isoformat()
    date_string = date.fromisoformat(trade_date).strftime("%Y%m%d")
    if start_date is not None:
        try:
            start_string = date.fromisoformat(start_date).strftime("%Y%m%d")
        except ValueError:
            raise ValueError("start_date must be a valid ISO date (YYYY-MM-DD)") from None
        if start_string > date_string:
            raise ValueError("start_date must not be after trade_date")
    normalized = FileInfo.resolve_backtest_symbols(market, symbols)
    with LOCK:
        cron_running = running_cron_process_count()
        cron_slot_available = JOBS.slots["cron"].acquire(blocking=False)
        if cron_slot_available:
            JOBS.slots["cron"].release()
        if cron_running or not cron_slot_available:
            cron_limit = JOBS.capacities["cron"]
            active_scheduled = max(cron_running, 1 if not cron_slot_available else 0)
            raise ValueError(
                f"Scheduled-job concurrency is limiting this backtest: "
                f"{active_scheduled}/{cron_limit} scheduled job(s) are active "
                "(scheduled jobs and backtests are mutually exclusive). "
                "Wait for the scheduled job(s) to finish."
            )
        configuration = ops.backtest_configuration(parameter_overrides)
        identity = IDENTITY.get()
        # A backtest submitted over MCP counts against the same account quota the
        # Dash page uses, so the ceiling cannot be widened by choosing an entry point.
        run_id = start_backtest_task(
            normalized, date_string, market, configuration=configuration, account=identity.owner,
            start_date=start_date,
        )
        if run_id is None:
            return {"status": "busy"}
        (OWNER_DIR / run_id).write_text(identity.owner, encoding="utf-8")
    result = {"status": "running", "run_id": run_id, "market": market, "symbols": normalized,
              "trade_date": trade_date}
    if start_date is not None:
        result["start_date"] = start_date
    if configuration:
        result.update(
            parameter_overrides=configuration["parameter_overrides"],
            base_config_revision=configuration["base_config_revision"],
        )
    return result


@public_tool()
def get_backtest(run_id: str, section: Literal["summary", "trades", "positions", "returns", "actions"] = "summary",
                 offset: int = 0, limit: int = 100) -> dict[str, Any]:
    """Track a backtest or return its summary and selected, paginated chart data."""
    from finance.dashreport.backtest_tasks import get_backtest_task

    check_run(run_id)
    if offset < 0 or not 1 <= limit <= 500:
        raise ValueError("Invalid pagination")
    task = get_backtest_task(run_id)
    status = task.get("status", "not_found")
    if status != "done":
        current = {"run_id": run_id, "status": status, "error": task.get("error")}
        if task.get("progress"):
            current["progress"] = task["progress"]
        return current
    result = task["result"]
    if section == "summary":
        summary = {"run_id": run_id, "status": status, "symbols": result["s"],
                   "market": result["market"], "date": result["date"],
                   "cash": ops.scalar(result["c"]), "total_value": ops.scalar(result["tv"]),
                   "return_pct": ops.scalar(result["returns"]), "charts": ["annual_return", "kline"]}
        if result.get("start_date"):
            summary["start_date"] = result["start_date"]
        if "parameter_overrides" in result:
            summary.update(
                parameter_overrides=result["parameter_overrides"],
                base_config_revision=result["base_config_revision"],
            )
        return summary
    if section == "returns":
        rows = [{"date": timestamp, "return": value} for timestamp, value in zip(
            result["pnl"]["index"], result["pnl"]["values"], strict=True)]
    else:
        rows = result[{"trades": "tr", "positions": "pos_detail", "actions": "actions"}[section]]
    return {"run_id": run_id, "status": status, "section": section, "total": len(rows),
            "rows": [{key: ops.scalar(value) for key, value in row.items()} for row in rows[offset:offset + limit]],
            "next_offset": offset + limit if offset + limit < len(rows) else None}


@public_tool()
async def watch_backtest(run_id: str, ctx: Context) -> dict[str, Any]:
    """Wait for an existing backtest and stream stage notifications to MCP clients.

    Call submit_backtest first. Clients that prefer immediate status can
    continue to use get_backtest. The final result is the standard summary.
    """
    from finance.dashreport.backtest_tasks import stream_backtest

    check_run(run_id)
    async with aclosing(stream_backtest(run_id)) as states:
        step = 0
        async for state in states:
            if state.get("status") == "running":
                step += 1
                await ctx.report_progress(step, message=state.get("progress") or "Backtest running")
    return await asyncio.to_thread(get_backtest, run_id)


async def _render_chart_result(
    view: View,
    kind: Chart = "annual_return",
    run_id: str | None = None,
    symbol: str | None = None,
    industries: list[str] | None = None,
    theme: Literal["light", "dark"] = "light",
    days: int | None = None,
    include_figure: bool = False,
) -> CallToolResult:
    if view == "backtest" and run_id:
        check_run(run_id)
    if days is not None and not 1 <= days <= 2000:
        raise ValueError("days must be between 1 and 2000")
    if industries and len(industries) > 20:
        raise ValueError("Supply at most 20 industry names")
    figure, as_of = await asyncio.to_thread(
        render_in_worker, view, kind, run_id, symbol, industries, theme, days,
    )
    with LOCK:
        fallback, data = ARTIFACTS.put(figure)
    result = {"view": view, "kind": kind, "as_of": as_of, "run_id": run_id,
              "view_url": fallback, "expires_in_seconds": CHART_ARTIFACT_SECONDS,
              "traces": [{"name": trace.get("name"), "type": trace.get("type")} for trace in data["data"]]}
    if include_figure:
        result["figure"] = data
    return CallToolResult(
        content=[TextContent(type="text", text=f"{view} / {kind}: {fallback}")],
        structuredContent=result,
        _meta={"figure": data},
    )


@public_tool(meta={"ui": {"resourceUri": UI}})
async def get_chart(view: View, kind: Chart = "annual_return", run_id: str | None = None,
                    symbol: str | None = None, industries: list[str] | None = None,
                    theme: Literal["light", "dark"] = "light", days: int | None = None,
                    include_figure: bool = False) -> CallToolResult:
    """Render one strategy-page or backtest chart.

    Strategy views are cn, us, cn_dynamic, and us_dynamic (check list_views for available kinds).
    Main-view charts: annual_return, industry_strength, strategy, trade (Position Trend / 交易趋势图),
    pnl_trend (Earnings Trend / 行业收益趋势图), industry_position, industry_profit.
    Dynamic views support annual_return. Backtest charts use view='backtest' with a session run_id
    and kind in ('annual_return', 'kline').
    """
    return await _render_chart_result(view, kind, run_id, symbol, industries, theme, days, include_figure)


@public_tool(meta={"ui": {"resourceUri": UI}})
async def get_backtest_chart(run_id: str, kind: Literal["annual_return", "kline"] = "annual_return",
                             symbol: str | None = None, theme: Literal["light", "dark"] = "light",
                             days: int | None = None, include_figure: bool = False) -> CallToolResult:
    """Render a chart (`annual_return` or `kline`) for a tracked backtest run_id."""
    return await _render_chart_result("backtest", kind, run_id, symbol, None, theme, days, include_figure)


@public_tool()
def get_settings(source: Literal["active", "default"] = "active") -> dict[str, Any]:
    """Read the current or default strategy parameters and the settings revision."""
    return ops.settings(source)


@admin_server.tool(annotations=WRITE)
def update_settings(patch: dict[str, Any], expected_revision: str = "") -> dict[str, Any]:
    """SUPERADMIN. Save a partial update to active settings.
    The newest save wins, so no prior revision is required; expected_revision is
    accepted only for compatibility and is not enforced. The patch is partial and
    merges over the values currently on disk, so unrelated keys are preserved.
    Changes under schedule_settings take five-field cron expressions and update both
    the active JSON and the corresponding existing crontab entries.

    The runtime section (session and concurrency limits) is accepted too and is written to both
    the active JSON and llm_config.yaml, which is the file the app actually reads. Its keys are
    per_account_concurrency, global_concurrency, global_backtest_concurrency, cron_concurrency,
    planner_slots, login_session_seconds, submission_record_seconds, session_idle_seconds,
    max_conversations and max_history_turns; each must be an integer within its documented bounds
    and per_account_concurrency must not exceed global_concurrency. The response reports
    runtime_effective: values under "live" apply to new chat messages immediately, while values
    under "requires_restart" are read once at startup and only take effect after the owning service
    restarts (the MCP service for concurrency and retention, Dash for planner slots and login
    sessions). Tell the user which restart is needed instead of implying the change is instant.
    """
    admin()
    with LOCK:
        return ops.save_settings(patch, expected_revision)


@admin_server.tool(annotations=WRITE)
def update_cron_schedule(task: ScheduledTask, time: str | None = None,
                         cron: str | None = None) -> dict[str, Any]:
    """SUPERADMIN. Update the execution time (24h HH:MM) or 5-field cron schedule of a scheduled task.

    Tasks: cn_stock, us_stock, cn_proxy, overseas_proxy, cn_actions, us_actions.
    Pass time='HH:MM' to change only the daily clock time while preserving the task's existing calendar days,
    or pass cron='M H dom mon dow' to replace the full cron schedule.
    """
    admin()
    if bool(time) == bool(cron):
        raise ValueError("Supply either time ('HH:MM') or a 5-field cron expression, not both.")
    jobs = ops.configured_cron()
    if task not in jobs:
        raise ValueError(f"No active crontab entry was found for {task}.")
    if time:
        cleaned = time.strip().replace("：", ":").replace(".", ":")
        match = re.fullmatch(r"([01]?[0-9]|2[0-3]):([0-5][0-9])", cleaned)
        if not match:
            raise ValueError("time must be in 24-hour HH:MM format between 00:00 and 23:59.")
        hour, minute = int(match.group(1)), int(match.group(2))
        cron_expr = " ".join([str(minute), str(hour), *jobs[task]["schedule"].split()[2:]])
    else:
        cron_expr = cron.strip()
    schedule_key = "oversea_proxy_cron" if task == "overseas_proxy" else f"{task}_cron"
    with LOCK:
        current = ops.settings("active")
        return ops.save_settings({"schedule_settings": {schedule_key: cron_expr}}, current["revision"])


@admin_server.tool(annotations=READ)
def list_cron_tasks() -> dict[str, Any]:
    """SUPERADMIN. List the active scheduled scripts, schedules and typed allowed arguments."""
    admin()
    return {"jobs": [{"name": name, "schedule": job["schedule"], "defaults": job["defaults"],
                      "allowed_args": sorted(ops.CRON_FIELDS[name]), "argument_fields": ops.cron_argument_fields(name)}
                     for name, job in ops.configured_cron().items()]}



@admin_server.tool(annotations=READ)
def get_scheduled_strategy_status(task: ScheduledTask) -> ScheduledRunStatus:
    """SUPERADMIN. Summarize the latest run of an allowlisted scheduled task from its execution log.

    Tasks include A-share and US strategies, mainland and overseas proxy refreshes, and A-share and US
    corporate actions. Use list_cron_tasks for the schedule itself, and get_job for a saved Chat job ID.
    Includes log freshness, observable progress, and safe evidence for the conclusion. Never launches a task.
    """
    admin()
    return scheduled_run_status(FINANCE_ROOT, task)


@admin_server.tool(annotations=READ)
async def watch_scheduled_strategy_log(task: ScheduledTask, ctx: Context, stream_deltas: bool = False) -> dict[str, Any]:
    """SUPERADMIN. Follow new output from the current run of an allowlisted scheduled task.

    Select the strategy, proxy refresh, or corporate-actions job by its task ID. The watch ends when the current
    writer stops. With stream_deltas, progress contains only newly read lines instead of overlapping recent tails.
    Use get_scheduled_strategy_status for a summary of an existing log. Never launches a task.
    """
    admin()
    step = 0
    async with aclosing(follow_scheduled_log(FINANCE_ROOT, task, stream_deltas=stream_deltas)) as states:
        async for state in states:
            if state["status"] == "running" and step == 0:
                step += 1
                await ctx.report_progress(step, message=SCHEDULED_LOG_STATE_PREFIX + json.dumps({
                    "task": state["task"], "source": state["source"], "status": state["status"],
                }))
            if log := state.get("cron_log"):
                step += 1
                await ctx.report_progress(step, message=CRON_LOG_PREFIX + json.dumps(log, ensure_ascii=False))
            if state["status"] != "running":
                return state
    raise RuntimeError("The scheduled log stream ended without a final status.")


def cron_is_running() -> bool:
    return running_cron_process_count() > 0


def running_cron_process_count() -> int:
    """Count OS cron processes that match an existing Finance cron entry."""
    import psutil

    known = {str(FINANCE_ROOT / relative) for relative, _ in ops.CRON.values()}
    count = 0
    for process in psutil.process_iter(("cmdline",)):
        try:
            cmdline = process.info["cmdline"] or ()
            if known.intersection(cmdline):
                count += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return count


def backtest_is_running() -> bool:
    from finance.dashreport.backtest_tasks import any_backtest_running

    return any_backtest_running()


def execute_cron_process(job_id: str, name: str, command: list[str], progress) -> dict[str, Any]:
    """Run a cron rerun while mirroring output into its fixed scheduled log."""
    progress(f"Started {name}")
    environment = os.environ.copy()
    pybin = str(Path(command[0]).parent)
    environment["PATH"] = pybin + os.pathsep + environment.get("PATH", "")
    job_log = JOBS.directory / f"{job_id}.log"
    fixed_log = FINANCE_ROOT / LOG_NAMES[name]
    fixed_log.parent.mkdir(parents=True, exist_ok=True)
    offset = 0
    with fixed_log.open("wb", buffering=0) as scheduled_output, \
         job_log.open("wb", buffering=0) as job_output:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=scheduled_output,
            stderr=subprocess.STDOUT,
            cwd=Path(command[2]).parent,
            env=environment,
        )
        with fixed_log.open("rb", buffering=0) as scheduled_reader:
            while process.poll() is None:
                scheduled_reader.seek(offset)
                chunk = scheduled_reader.read()
                if chunk:
                    job_output.write(chunk)
                    job_output.flush()
                    offset += len(chunk)
                time.sleep(0.1)
            scheduled_reader.seek(offset)
            chunk = scheduled_reader.read()
            if chunk:
                job_output.write(chunk)
                job_output.flush()
    if process.returncode:
        raise ValueError(f"{name} exited with status {process.returncode}; see the server job log")
    return {"exit_code": process.returncode}


@admin_server.tool(annotations=WRITE)
@refusals_visible
def run_cron_task(name: str, args: dict[str, Any] | None = None, dry_run: bool = False) -> dict[str, Any]:
    """SUPERADMIN. Run a named existing stock, proxy, or corporate-actions cron job once.
    Only typed arguments from list_cron_tasks are accepted. Use dry_run to preview.
    """
    identity = admin()
    command, resolved = ops.cron_arguments(name, args or {})
    preview = {"task": name, "args": resolved}
    if dry_run:
        return {"status": "preview", **preview}

    def execute(job_id, progress):
        result = execute_cron_process(job_id, name, command, progress)
        return {**result, **preview}

    with LOCK:
        if backtest_is_running():
            raise ValueError(
                "Scheduled-job concurrency is limiting this request: "
                "1 or more backtests are already running "
                "(scheduled jobs and backtests are mutually exclusive). "
                "Wait for the backtest(s) to finish."
            )
        running = running_cron_process_count()
        limit = JOBS.capacities["cron"]
        if running >= limit:
            raise ValueError(
                f"Scheduled-job pool is full ({running}/{limit} concurrent jobs). "
                "Wait for one scheduled job to finish."
            )
        return {**JOBS.start("cron", identity.owner, execute), **preview}


@admin_server.tool(annotations=READ)
def list_analysis_presets() -> dict[str, Any]:
    """SUPERADMIN. List the same AI analysis presets shown on Dash."""
    from finance.dashreport.pages.common_prompt_presets import load_common_prompt_presets

    admin()
    return {"presets": load_common_prompt_presets()}


@admin_server.tool(annotations=WRITE)
@refusals_visible
def submit_stock_analysis(symbol: str, view: View | None = None,
                          run_id: str | None = None,
                          backtest_context: dict[str, Any] | None = None) -> dict[str, Any]:
    """SUPERADMIN. Prepare standard single-stock AI analysis (`stock_analysis`) for one company or ETF.

    Pass symbol as ticker, bare 6-digit CN code, or company name. Optionally specify view
    (cn, us, cn_dynamic, us_dynamic, or backtest with run_id).
    """
    resolved_view: View = view or "cn"
    return submit_analysis(
        view=resolved_view, kind="stock_analysis", symbol=symbol,
        run_id=run_id, backtest_context=backtest_context,
    )


@admin_server.tool(annotations=WRITE)
@refusals_visible
def submit_preset_analysis(preset: str, view: StrategyView | None = None,
                           symbol: str | None = None,
                           symbols: Annotated[list[str], Field(min_length=1, max_length=100)] | None = None,
                           artifact_id: str | None = None) -> dict[str, Any]:
    """SUPERADMIN. Prepare a saved Dash AI analysis preset (`preset` ID from list_analysis_presets).

    Scope options (choose one):
    - Whole strategy page: set view (cn, us, cn_dynamic, us_dynamic) and omit symbol/symbols/artifact_id.
    - Single stock (required when preset.requires_symbol is true): set symbol (and optional view).
    - Explicit stock list: set symbols=[...] (and optional view).
    - Saved conversation list/filter result: set artifact_id from conversation artifacts.
    """
    if artifact_id:
        raise ValueError("artifact_id is resolved by the chat gateway before confirmation.")
    if not view:
        raise ValueError("view is required to execute an analysis preset.")
    return submit_analysis(view=view, kind="custom_query", preset=preset, symbol=symbol, symbols=symbols)


@admin_server.tool(annotations=WRITE)
@refusals_visible
def submit_custom_research(prompt: str, view: View | None = None,
                           symbol: str | None = None,
                           symbols: Annotated[list[str], Field(min_length=1, max_length=100)] | None = None,
                           artifact_id: str | None = None,
                           local_query: StrategyQuery | None = None,
                           year_return: bool = False,
                           run_id: str | None = None,
                           backtest_context: dict[str, Any] | None = None) -> dict[str, Any]:
    """SUPERADMIN. Prepare free-form AI research / Custom Query combining local portfolio/price data and web research.

    Scope options:
    - Named stock or group: pass symbol or symbols=[...] (set year_return=True when 1-year return is requested).
    - Saved conversation list / filtered table / backtest run: pass its exact artifact_id.
    - Filtered strategy holdings in one step: pass view and local_query (pipeline starting from detail table).
    - Whole strategy page holdings: pass view (cn, us, cn_dynamic, us_dynamic) when the user explicitly asks to analyze the page's holdings.
    - Completed backtest run context: pass view='backtest' and run_id.
    """
    if artifact_id:
        raise ValueError("artifact_id is resolved by the chat gateway before confirmation.")
    if not view:
        raise ValueError("view is required to execute custom research.")
    return submit_analysis(
        view=view, kind="custom_query", symbol=symbol, symbols=symbols,
        prompt=prompt, run_id=run_id, local_query=local_query, year_return=year_return,
        backtest_context=backtest_context,
    )


def preflight_llm_settings(kind, *, needs_planner):
    """Resolve the model credentials before a task exists.

    A job that can never reach the model is worse than a refused click: the reader
    watches a card that ends as "failed" minutes later, and it held an account slot
    the whole time. Reading the settings only loads the config and the key file, so
    the real reason answers the request that caused it while the Dash page and the
    chat itself stay usable.
    """
    from finance.utility.llm_client import LLMConfigurationError, get_llm_settings

    features = ["stock_analysis"] if kind == "stock_analysis" else ["custom_query"]
    if kind != "stock_analysis" and needs_planner:
        # A list or a confirmed scope skips the planner and answers directly.
        features.insert(0, "custom_query_plan")
    for feature in features:
        try:
            get_llm_settings(feature)
        except KeyError as exc:
            raise LLMConfigurationError(exc.args[0] if exc.args else str(exc)) from exc


@admin_server.tool(annotations=WRITE)
@refusals_visible
def submit_analysis(view: View, kind: Literal["stock_analysis", "custom_query"],
                    symbol: str | None = None, prompt: str | None = None,
                    preset: str | None = None, run_id: str | None = None,
                    local_query: StrategyQuery | None = None, year_return: bool = False,
                    scope_symbols: list[str] | None = None,
                    symbols: Annotated[list[str], Field(min_length=1, max_length=100)] | None = None,
                    backtest_context: dict[str, Any] | None = None) -> dict[str, Any]:
    """SUPERADMIN. Run the exact Dash AI Analysis or Custom Query backend asynchronously.
    A supplied symbol may be a company name or bare code. It is resolved using the market's latest daily data.
    For page holdings questions, name the holdings in your prompt. For backtest context, pass run_id.
    Custom Query can include a validated local_query or a selected stock's adjusted rolling-year return.
    To restrict a Custom Query or preset to confirmed holdings, supply the filtered local_query and
    its complete, distinct canonical scope_symbols. The server rejects changed membership.
    For a Custom Query or preset over an explicit list, supply distinct canonical symbols from the
    view's market. The list determines the entire analysis scope and includes adjusted rolling-year
    price evidence. Omit symbol, local_query, scope_symbols and run_id in this case.
    """
    identity = admin()
    if symbols is not None and (
        kind != "custom_query" or view == "backtest"
        or any(value is not None for value in (symbol, run_id, local_query, scope_symbols))
    ):
        raise ValueError("An explicit analysis list requires a strategy-page Custom Query without another scope.")
    context = None
    if view == "backtest":
        if run_id:
            check_run(run_id)
            result = ops.backtest_result(run_id)
            context = {"kind": "backtest", "market": result["market"],
                       "date": result["date"], "symbols": result["s"], "run_id": run_id}
            market = result["market"]
        elif isinstance(backtest_context, dict):
            bt_market = str(backtest_context.get("market") or "").lower()
            bt_symbols = backtest_context.get("symbols")
            if bt_market not in ("cn", "us") or not bt_symbols:
                raise ValueError("backtest_context requires a valid market ('cn' or 'us') and symbols.")
            context = {
                "kind": "backtest",
                "market": bt_market,
                "date": str(backtest_context.get("date") or ""),
                "symbols": bt_symbols,
                "run_id": None,
            }
            market = bt_market
        else:
            raise ValueError("run_id is required for backtest analysis")
    else:
        if backtest_context is not None:
            raise ValueError("backtest_context is only supported when view='backtest'.")
        ops.validate_view(view)
        market = view.split("_", 1)[0]
    if symbols is not None and FileInfo.resolve_analysis_symbols(market, symbols) != symbols:
        raise ValueError("Use the complete list of distinct confirmed stock symbols.")
    selected = FileInfo.resolve_analysis_instrument(symbol, market, allow_unlisted=view == "backtest")[1] if symbol else ""
    if kind == "stock_analysis" and not selected:
        raise ValueError("A symbol is required for stock_analysis")
    if preset:
        from finance.dashreport.pages.common_prompt_presets import load_common_prompt_presets

        if kind != "custom_query" or prompt:
            raise ValueError("A preset applies to custom_query without a separate prompt")
        chosen = next((item for item in load_common_prompt_presets() if item["value"] == preset), None)
        if chosen and chosen.get("requires_symbol") and symbols is not None:
            if len(symbols) != 1:
                raise ValueError("Choose one stock for this analysis preset.")
            selected = symbols[0]
        prompt = chosen["prompt"] if chosen else None
    if kind == "custom_query" and (not prompt or len(prompt) > 8000):
        raise ValueError("Custom Query needs a prompt between 1 and 8,000 characters")
    if (local_query or year_return) and (kind != "custom_query" or view == "backtest"):
        raise ValueError("Local research inputs require a strategy-page Custom Query.")
    if year_return and not (selected or symbols):
        raise ValueError("Choose one stock for the rolling-year price return.")

    scoped_result = None
    if scope_symbols is not None:
        if kind != "custom_query" or view == "backtest" or local_query is None:
            raise ValueError("A filtered scope requires a strategy-page Custom Query and a holdings query.")
        if not scope_symbols or len(scope_symbols) != len(set(scope_symbols)):
            raise ValueError("Specify the complete list of distinct confirmed symbols.")
        local_query = validate_analysis_scope_query(local_query, view)
        scoped_result = execute_strategy_query(
            local_query, tables=ops.TABLES, get_dashboard=ops.dashboard, limit=ANALYSIS_SCOPE_PAGE_SIZE,
        )
        verified_symbols = analysis_scope_symbols(scoped_result)
        if set(scope_symbols) != set(verified_symbols):
            raise ValueError("The filtered holdings changed. Prepare a new confirmation.")
        if selected and [selected] != verified_symbols:
            raise ValueError("A selected-symbol analysis requires one matching symbol in the confirmed holdings.")
        scope_symbols = verified_symbols

    # A model that cannot be reached must not buy a job id first: this answers the
    # click with the setting an operator has to fix, and frees the account slot.
    preflight_llm_settings(kind, needs_planner=symbols is None and scope_symbols is None)

    def execute(job_id, progress, text_delta, reasoning_delta, thinking_delta=None):
        from finance.utility.llm_client import get_llm_settings, load_llm_prompt, request_llm

        def omit_reasoning(_):
            return None

        thinking_cb = thinking_delta or omit_reasoning
        analysis_context = context
        if kind == "stock_analysis":
            answer = request_llm(
                get_llm_settings("stock_analysis"), load_llm_prompt("stock_analysis", symbol=selected),
                on_text_delta=text_delta, on_progress=progress, on_thinking_delta=thinking_cb,
                on_reasoning_summary_delta=lambda delta: reasoning_delta("answer", delta),
            )
        else:
            from finance.utility.custom_query import run_custom_query

            if symbols is not None:
                analysis_context = {"confirmed_symbols": symbols}
            elif local_query or year_return:
                analysis_context = {"year_return": year_return}
                if scoped_result is not None:
                    analysis_context.update(strategy_query=scoped_result, scope_symbols=scope_symbols)
                elif local_query:
                    progress("Loading verified strategy query results…")
                    analysis_context["strategy_query"] = execute_strategy_query(
                        local_query, tables=ops.TABLES, get_dashboard=ops.dashboard, limit=25,
                    )
            answer = run_custom_query(
                prompt, page=view, selected_symbol=selected, query_context=analysis_context,
                on_text_delta=text_delta, on_progress=progress, on_thinking_delta=thinking_cb,
                on_reasoning_summary_delta=reasoning_delta,
            )
        result = {"analysis": answer, "view": view, "symbol": selected or None, "run_id": run_id}
        if symbols is not None:
            result["symbols"] = symbols
        if local_query:
            result["local_data"] = analysis_context["strategy_query"]
            result["local_query"] = local_query.model_dump()
        return result

    return JOBS.start("analysis", identity.owner, execute, stream_output=True)


@admin_server.tool(annotations=READ)
def get_job(job_id: str, include_cron_log: bool = False) -> dict[str, Any]:
    """SUPERADMIN. Read current job status, optionally including recent output from a cron job."""
    return JOBS.get(job_id, admin().owner, include_cron_log=include_cron_log)


@admin_server.tool(annotations=READ)
async def watch_job(job_id: str, ctx: Context, stream_analysis: bool = False,
                    stream_cron_log: bool = False) -> dict[str, Any]:
    """SUPERADMIN. Stream analysis or cron progress and return the final job.

    Call submit_analysis or run_cron_task first. Use get_job to read a
    snapshot without waiting. Only the submitting account can watch a job.
    Clients can opt in to analysis previews or recent cron output.
    """
    step = 0
    previous = []
    previous_preview = ""
    previous_reasoning = {}
    previous_thinking = ""
    previous_log = None
    async with aclosing(JOBS.watch(job_id, admin().owner, include_cron_log=stream_cron_log)) as states:
        async for state in states:
            messages = state.get("progress", [])
            # The on-disk history is bounded. Match the overlapping tail so
            # each new message has a monotonically increasing progress ID.
            overlap = min(len(previous), len(messages))
            while overlap and previous[-overlap:] != messages[:overlap]:
                overlap -= 1
            for message in messages[overlap:]:
                step += 1
                await ctx.report_progress(step, message=message)
            previous = messages
            preview = state.get("analysis_preview", "")
            if stream_analysis and preview and preview != previous_preview:
                step += 1
                await ctx.report_progress(step, message=ANALYSIS_PREVIEW_PREFIX + preview)
                previous_preview = preview
            reasoning = state.get("analysis_reasoning", {})
            if stream_analysis and reasoning and reasoning != previous_reasoning:
                step += 1
                await ctx.report_progress(step, message=ANALYSIS_REASONING_PREFIX + json.dumps(reasoning, ensure_ascii=False))
                previous_reasoning = reasoning
            thinking = state.get("analysis_thinking", "")
            if stream_analysis and thinking and thinking != previous_thinking:
                step += 1
                await ctx.report_progress(step, message=ANALYSIS_THINKING_PREFIX + thinking)
                previous_thinking = thinking
            log = state.get("cron_log")
            if stream_cron_log and log and log != previous_log:
                step += 1
                await ctx.report_progress(step, message=CRON_LOG_PREFIX + json.dumps(log, ensure_ascii=False))
                previous_log = log
            if state.get("status") not in ("queued", "running"):
                return state
    raise RuntimeError("Job ended without a terminal state")


_CHAT_ACTIONS = {
    function.__name__: Tool.from_function(function, annotations=WRITE)
    for function in (submit_backtest, submit_analysis, run_cron_task, update_settings,
                     create_dash_user, reset_dash_user_password)
}


transport_security = TransportSecuritySettings(
    enable_dns_rebinding_protection=True, allowed_hosts=ALLOWED_HOSTS, allowed_origins=ALLOWED_ORIGINS,
)
APPS = {
    role: server.streamable_http_app(
        stateless_http=True, json_response=False, transport_security=transport_security,
    )
    for role, server in (("user", user_server), ("superadmin", admin_server))
}


def identity_from(scope, local_access=False) -> Identity | None:
    header = dict(scope.get("headers", []))
    raw = header.get(b"authorization", b"")
    if not raw.startswith(b"Bearer ") or len(raw) > 256:
        return None
    digest = hashlib.sha256(raw[7:]).hexdigest()
    entries = json.loads(TOKENS.read_text(encoding="utf-8"))
    for entry in entries:
        if hmac.compare_digest(entry["sha256"], digest) and entry["role"] in APPS:
            # The Dash page and the Strategy Assistant both authenticate the end user
            # against the account database before dialing MCP over the private
            # loopback, so on that path they may name the account whose tasks these
            # are. Anything arriving over the public address cannot claim an account,
            # and stays grouped by its token exactly as before.
            account = ""
            if local_access:
                claimed = header.get(b"x-openquant-account", b"").decode("utf-8", "replace").strip()
                if len(claimed) <= 64 and re.fullmatch(r"[A-Za-z0-9_-]+", claimed):
                    account = claimed
            return Identity(entry["name"], entry["role"], account)
    return None


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        message = await receive()
        if message["type"] != "lifespan.startup":
            raise RuntimeError("Expected ASGI startup")
        async with AsyncExitStack() as stack:
            # Warm the lazily-imported heavy modules (pandas et al.) once, serially, in
            # the main thread before the app accepts concurrent tool calls. Doing this in
            # the lifespan startup rather than at module import keeps importing server.py
            # (e.g. from tests) side-effect free, while still eliminating the cold-start
            # `partially initialized module 'pandas'` race that otherwise surfaces as MCP
            # tool errors and, through the gateway, HTTP 422s on /chat/jobs/<id>.
            _warm_serial_imports()
            for subapp in APPS.values():
                await stack.enter_async_context(subapp.router.lifespan_context(subapp))
            await send({"type": "lifespan.startup.complete"})
            await receive()
        await send({"type": "lifespan.shutdown.complete"})
        return
    if scope["type"] != "http":
        return
    path = scope.get("path", "")
    headers = dict(scope.get("headers", []))
    host = headers.get(b"host", b"").split(b":", 1)[0]
    origin = headers.get(b"origin")
    local_access = host in {b"127.0.0.1", b"localhost"}
    public_access = bool(PUBLIC_IP) and host == PUBLIC_IP
    if local_access:
        allowed = origin is None or bool(re.fullmatch(rb"http://(?:127\.0\.0\.1|localhost)(?::[0-9]+)?", origin))
    else:
        allowed = public_access and origin in {None, b"https://" + PUBLIC_IP}
    if not allowed:
        await Response(status_code=403)(scope, receive, send)
        return
    if path == "/assets/plotly.min.js" and scope.get("method") == "GET":
        import plotly

        asset = Path(plotly.__file__).with_name("package_data") / "plotly.min.js"
        await FileResponse(asset, media_type="application/javascript")(scope, receive, send)
        return
    if path.startswith("/charts/") and scope.get("method") == "GET":
        data = ARTIFACTS.get(path.removeprefix("/charts/"))
        response = Response(status_code=404) if data is None else HTMLResponse(
            template(data), headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                     "X-Content-Type-Options": "nosniff"},
        )
        await response(scope, receive, send)
        return
    if path != "/mcp":
        await Response(status_code=404)(scope, receive, send)
        return
    identity = identity_from(scope, local_access)
    if identity is None:
        await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
        return
    handle = IDENTITY.set(identity)
    try:
        await APPS[identity.role](scope, receive, send)
    finally:
        IDENTITY.reset(handle)
