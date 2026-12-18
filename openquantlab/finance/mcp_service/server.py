"""OpenQuantLab Streamable HTTP behind a local HTTPS proxy or SSH tunnel."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, aclosing
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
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
    IndustryFilter, IndustrySource, InstrumentKind, InstrumentSearchOutput, Market, Offset,
    PageSize, QueryPipeline, SearchTerm, StrategyTableOutput, SymbolFilter, TradeDateOffset,
    TradeDateOutput,
)
from finance.utility.fileinfo import FileInfo
from finance.utility.strategy_query import (
    ANALYSIS_SCOPE_PAGE_SIZE, StrategyQuery, StrategyTable, StrategyView, analysis_scope_symbols,
    execute_strategy_query, query_field_catalog, validate_analysis_scope_query,
)
from finance.utility.task_stream import (
    ANALYSIS_PREVIEW_PREFIX, ANALYSIS_REASONING_PREFIX, CRON_LOG_PREFIX, SCHEDULED_LOG_STATE_PREFIX,
)
from charts import ChartArtifacts, render_in_worker
from jobs import Jobs
from scheduled_runs import ScheduledRunStatus, ScheduledTask, follow_scheduled_log, scheduled_run_status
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
ARTIFACTS = ChartArtifacts(STATE / "charts", CLIENT_URL)
JOBS = Jobs(STATE / "jobs")
CHAT_SUBMISSIONS = ChatSubmissions(STATE / "chat-submissions.sqlite3")
READ = ToolAnnotations(readOnlyHint=True)
WRITE = ToolAnnotations(readOnlyHint=False)

View = Literal["cn", "us", "cn_dynamic", "us_dynamic", "backtest"]
Chart = Literal[
    "annual_return", "heatmap", "industry_strength", "strategy", "trade",
    "pnl_trend", "industry_position", "industry_profit", "kline",
]


@dataclass(frozen=True)
class Identity:
    name: str
    role: str


IDENTITY: ContextVar[Identity] = ContextVar("openquantlab_identity")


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
_CHAT_ARGUMENT_LIMIT = 65536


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
            raise RejectedSubmission("Backtest capacity is full. Wait for a running backtest to finish.")
        return result

    try:
        return CHAT_SUBMISSIONS.submit(f"{principal.role}:{principal.name}", submission_id,
                                       action, normalized, execute)
    except RejectedSubmission as exc:
        raise ToolError(str(exc)) from None


def get_chat_submission(submission_id: ChatSubmissionId) -> dict[str, Any]:
    """Read the current authenticated principal's confirmation receipt without submitting anything."""
    principal = IDENTITY.get()
    return CHAT_SUBMISSIONS.get(f"{principal.role}:{principal.name}", submission_id)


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
    if owner != principal.name:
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
                offset: Offset = 0, limit: PageSize = 50) -> StrategyTableOutput:
    """Return one strategy page's table in its existing order, optionally filtered.

    category = Industries List (行业明细); detail = Position Holding (持仓明细);
    detail_short = Position Reduction (减仓明细); cn_etf = ETF Position Holding (ETF持仓明细).
    The CN main view supports all four. The US main view has no ETF table.
    Dynamic views only support detail. Use list_views for the page and table IDs.
    Use query_strategy_data for aggregation or ranking, and search_instruments for market-wide name/code lookup.
    Use next_offset to fetch another page with the same filters.
    """
    return StrategyTableOutput.model_validate(ops.table_rows(view, table, symbol, industry, offset, limit))


@public_tool()
def query_strategy_data(query: QueryPipeline, offset: Offset = 0,
                        limit: PageSize = 10) -> Annotated[CallToolResult, ComposedQueryOutput]:
    """Run a read-only table or industry-members pipeline with filtering, sorting, top N and COUNT.

    References take a field from an earlier 1-based step. For the leading industry use
    category (view=null for the query's page), sort IDX ascending, top 1, then industry_members with that step's IND.
    Industry scope market returns all mapped equities; holdings restricts to the selected strategy.
    For industries with the most dynamic holdings, start with detail, group_count by IND with distinct SYMBOL,
    then sort the generated COUNT descending. Use the field catalog in list_views for field IDs.
    Use recent_trade_days on a date field to match the latest N sessions through the source strategy snapshot.
    Top N and counts run on unpaginated data. Use next_offset for the next page of the final result.
    """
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
def list_industries(market: Market, source: IndustrySource) -> IndustryCatalogOutput:
    """List the exact classification codes and names for one market and data source.

    Use local for the existing market mapping. Use online for the current A-share
    index provider catalog when the user requests a live constituent lookup.
    Use the returned code and source together in get_industry_constituents.
    """
    from finance.utility.industry_directory import IndustrySourceError, industry_catalog

    try:
        catalog = industry_catalog(market, source)
    except IndustrySourceError as exc:
        raise ToolError(str(exc)) from None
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
def submit_backtest(market: Literal["cn", "us"], symbols: list[str], trade_date: str | None = None,
                    parameter_overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Start a stock backtest and return a run_id.

    Omit trade_date to use the latest locally available price date for that market.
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

    if trade_date is None:
        _, available_date = FileInfo.latest_stock_snapshot(market)
        if available_date is None:
            raise ValueError(f"No local price history is available for the {market.upper()} market.")
        trade_date = available_date.isoformat()
    date_string = date.fromisoformat(trade_date).strftime("%Y%m%d")
    normalized = FileInfo.resolve_backtest_symbols(market, symbols)
    with LOCK:
        if not JOBS.slots["cron"].acquire(blocking=False):
            raise ValueError("An MCP cron job is running; retry after it finishes")
        JOBS.slots["cron"].release()
        configuration = ops.backtest_configuration(parameter_overrides)
        run_id = start_backtest_task(normalized, date_string, market, configuration=configuration)
        if run_id is None:
            return {"status": "busy"}
        (OWNER_DIR / run_id).write_text(IDENTITY.get().name, encoding="utf-8")
    result = {"status": "running", "run_id": run_id, "market": market, "symbols": normalized,
              "trade_date": trade_date}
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


@public_tool(meta={"ui": {"resourceUri": UI}})
async def get_chart(view: View, kind: Chart = "annual_return", run_id: str | None = None,
                    symbol: str | None = None, industries: list[str] | None = None,
                    theme: Literal["light", "dark"] = "light", days: int | None = None,
                    include_figure: bool = False) -> CallToolResult:
    """Render one Dash chart. Use list_views for the exact charts on each page.
    Main pages are cn/us. Dynamic pages are cn_dynamic/us_dynamic. For all charts,
    call get_chart for each listed kind in the selected view, sequentially.
    trade is Position Trend (Trade Info / 交易趋势图 / Trend Info).
    pnl_trend is Earnings Trend (industry PnL / 行业收益趋势图).
    Supply industries to override its default three. Set include_figure for Plotly data.
    """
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
              "view_url": fallback, "expires_in_seconds": 900,
              "traces": [{"name": trace.get("name"), "type": trace.get("type")} for trace in data["data"]]}
    if include_figure:
        result["figure"] = data
    return CallToolResult(
        content=[TextContent(type="text", text=f"{view} / {kind}: {fallback}")],
        structuredContent=result,
        _meta={"figure": data},
    )


@public_tool()
def get_settings(source: Literal["active", "default"] = "active") -> dict[str, Any]:
    """Read the current or default strategy parameters and the settings revision."""
    return ops.settings(source)


@admin_server.tool(annotations=WRITE)
def update_settings(patch: dict[str, Any], expected_revision: str) -> dict[str, Any]:
    """SUPERADMIN. Save a partial update to active settings.
    Get expected_revision from get_settings first. Changes under schedule_settings
    take five-field cron expressions and update both the active JSON and the
    corresponding existing crontab entries.
    """
    admin()
    with LOCK:
        return ops.save_settings(patch, expected_revision)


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
    import psutil

    known = {str(FINANCE_ROOT / relative) for relative, _ in ops.CRON.values()}
    for process in psutil.process_iter(("cmdline",)):
        try:
            if known.intersection(process.info["cmdline"] or ()):
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def backtest_is_running() -> bool:
    from finance.dashreport.backtest_tasks import any_backtest_running

    return any_backtest_running()


@admin_server.tool(annotations=WRITE)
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
        progress(f"Started {name}")
        environment = os.environ.copy()
        pybin = str(Path(command[0]).parent)
        environment["PATH"] = pybin + os.pathsep + environment.get("PATH", "")
        with (JOBS.directory / f"{job_id}.log").open("wb") as log:
            result = subprocess.run(
                command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                cwd=Path(command[2]).parent, env=environment, check=False,
            )
        if result.returncode:
            raise ValueError(f"{name} exited with status {result.returncode}; see the server job log")
        return {"exit_code": result.returncode, **preview}

    with LOCK:
        if cron_is_running() or backtest_is_running():
            raise ValueError("A stock batch or backtest is already running; retry when it finishes")
        return {**JOBS.start("cron", identity.name, execute), **preview}


@admin_server.tool(annotations=READ)
def list_analysis_presets() -> dict[str, Any]:
    """SUPERADMIN. List the same AI analysis presets shown on Dash."""
    from finance.dashreport.pages.common_prompt_presets import load_common_prompt_presets

    admin()
    return {"presets": load_common_prompt_presets()}


@admin_server.tool(annotations=WRITE)
def submit_analysis(view: View, kind: Literal["stock_analysis", "custom_query"],
                    symbol: str | None = None, prompt: str | None = None,
                    preset: str | None = None, run_id: str | None = None,
                    local_query: StrategyQuery | None = None, year_return: bool = False,
                    scope_symbols: list[str] | None = None,
                    symbols: Annotated[list[str], Field(min_length=1, max_length=100)] | None = None) -> dict[str, Any]:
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
        if not run_id:
            raise ValueError("run_id is required for backtest analysis")
        check_run(run_id)
        result = ops.backtest_result(run_id)
        context = {"kind": "backtest", "market": result["market"],
                   "date": result["date"], "symbols": result["s"], "run_id": run_id}
        market = result["market"]
    else:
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

    def execute(job_id, progress, text_delta, reasoning_delta):
        from finance.utility.llm_client import get_llm_settings, load_llm_prompt, request_llm

        def omit_reasoning(_):
            return None

        analysis_context = context
        if kind == "stock_analysis":
            answer = request_llm(
                get_llm_settings("stock_analysis"), load_llm_prompt("stock_analysis", symbol=selected),
                on_text_delta=text_delta, on_progress=progress, on_thinking_delta=omit_reasoning,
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
                on_text_delta=text_delta, on_progress=progress, on_thinking_delta=omit_reasoning,
                on_reasoning_summary_delta=reasoning_delta,
            )
        result = {"analysis": answer, "view": view, "symbol": selected or None, "run_id": run_id}
        if symbols is not None:
            result["symbols"] = symbols
        if local_query:
            result["local_data"] = analysis_context["strategy_query"]
            result["local_query"] = local_query.model_dump()
        return result

    return JOBS.start("analysis", identity.name, execute, stream_output=True)


@admin_server.tool(annotations=READ)
def get_job(job_id: str, include_cron_log: bool = False) -> dict[str, Any]:
    """SUPERADMIN. Read current job status, optionally including recent output from a cron job."""
    return JOBS.get(job_id, admin().name, include_cron_log=include_cron_log)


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
    previous_log = None
    async with aclosing(JOBS.watch(job_id, admin().name, include_cron_log=stream_cron_log)) as states:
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


def identity_from(scope) -> Identity | None:
    header = dict(scope.get("headers", []))
    raw = header.get(b"authorization", b"")
    if not raw.startswith(b"Bearer ") or len(raw) > 256:
        return None
    digest = hashlib.sha256(raw[7:]).hexdigest()
    entries = json.loads(TOKENS.read_text(encoding="utf-8"))
    for entry in entries:
        if hmac.compare_digest(entry["sha256"], digest) and entry["role"] in APPS:
            return Identity(entry["name"], entry["role"])
    return None


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        message = await receive()
        if message["type"] != "lifespan.startup":
            raise RuntimeError("Expected ASGI startup")
        async with AsyncExitStack() as stack:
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
    identity = identity_from(scope)
    if identity is None:
        await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
        return
    handle = IDENTITY.set(identity)
    try:
        await APPS[identity.role](scope, receive, send)
    finally:
        IDENTITY.reset(handle)
