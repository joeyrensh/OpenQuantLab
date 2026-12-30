"""Wire contracts shared by the MCP read tools and the Strategy Assistant."""

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints

from finance.utility.strategy_query import MAX_TRADE_DATE_OFFSET, StrategyQuery, StrategyTable, StrategyView


Market = Literal["cn", "us"]
InstrumentKind = Literal["any", "etf"]
IndustrySource = Literal["local", "online"]
TradeDateOffset = Annotated[int, Field(
    ge=0, le=MAX_TRADE_DATE_OFFSET, description="Trading sessions before T. Zero selects T.",
)]
Offset = Annotated[int, Field(ge=0, description="Zero-based row offset. Use next_offset from the preceding page.")]
PageSize = Annotated[int, Field(ge=1, le=200, description="Maximum rows in this response. Does not limit the calculation.")]
RowNumber = Annotated[int, Field(ge=1, description="1-based row position to select a single row from the filtered table.")]
SymbolFilter = Annotated[str, Field(description="Exact canonical Dash symbol, such as SZ000858 or ETF513130.")]
IndustryFilter = Annotated[str, Field(description="Literal substring of a strategy table's industry name.")]
IndustryCode = Annotated[str, StringConstraints(min_length=1, max_length=160, pattern=r"\S"),
                         Field(description="Exact code from list_industries for the same market and source.")]
IndustryKeyword = Annotated[
    str,
    StringConstraints(min_length=1, max_length=120),
    Field(description="Optional keyword to filter industry names, codes, or parent categories."),
]
SearchTerm = Annotated[
    str,
    StringConstraints(min_length=1, max_length=160, pattern=r"\S"),
    Field(description="Company or ETF name, ticker, or bare code. Keep codes as strings to preserve leading zeros."),
]
QueryPipeline = Annotated[
    StrategyQuery,
    Field(description="Ordered steps over the selected strategy view or market industry map. Earlier results use 1-based references."),
]


class PageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offset: Offset = 0


class StrategyTableInput(PageInput):
    view: StrategyView
    table: StrategyTable = "detail"
    symbol: SymbolFilter | None = None
    industry: IndustryFilter | None = None
    row_number: RowNumber | None = None
    limit: PageSize = 50


class ComposedQueryInput(PageInput):
    query: QueryPipeline
    limit: PageSize = 10


# Screen aliases must precede MarketScreenInput: this module has no postponed-annotation
# import, so pydantic resolves these names while the class body is still executing.
ScreenInstrument = Literal["stock", "etf", "any"]
DEFAULT_SCREEN_CANDIDATES = 1200   # keep in sync with market_screen.DEFAULT_CANDIDATES
ScreenRet = Annotated[list[int], Field(
    description="Trading-session return windows to compute in percent, e.g. [1, 20, 250] for 某日涨幅/近一月/近一年. "
                "1-4 unique values, each 1..252. Omit for a snapshot-only screen, which skips every historical read.",
)]
ScreenSymbols = Annotated[list[str], Field(
    description="Canonical SYMBOL values from search_instruments to restrict the screen. At most 300.",
)]
ValueBound = Annotated[
    float | None,
    Field(description="Threshold applied to a computed column before ranking. A row whose value is "
                      "null fails the bound and is excluded, since an unknown PE cannot satisfy PE<30. "
                      "Applied before max_symbols truncation, so filtered_total is the true match count."),
]


class MarketScreenInput(PageInput):
    """Mirror of the market_screen tool arguments, used to re-request one page verbatim."""

    market: Market
    industry: str | None = Field(default=None, max_length=160)
    sector: str | None = Field(default=None, max_length=160)
    industry_kw: str | None = Field(default=None, max_length=120)
    name_kw: str | None = Field(default=None, max_length=120)
    symbols: ScreenSymbols | None = None
    instrument: ScreenInstrument = "stock"
    ret: ScreenRet | None = None
    with_dividend: bool = True
    pe_min: ValueBound = None
    pe_max: ValueBound = None
    close_min: ValueBound = None
    close_max: ValueBound = None
    total_value_min: ValueBound = None
    total_value_max: ValueBound = None
    dividend_yield_min: ValueBound = None
    dividend_yield_max: ValueBound = None
    ret_min: ValueBound = None
    ret_max: ValueBound = None
    sort_by: str = Field(default="total_value", max_length=32)
    sort_dir: Literal["asc", "desc"] = "desc"
    max_symbols: int = Field(default=DEFAULT_SCREEN_CANDIDATES, ge=1, le=3000)
    sessions: int = Field(default=253, ge=2, le=260)
    as_of: date | None = None
    limit: PageSize = 25


class InstrumentSearchInput(PageInput):
    market: Market
    query: SearchTerm
    kind: InstrumentKind = "any"
    limit: PageSize = 100


class IndustryConstituentsInput(PageInput):
    market: Market
    source: IndustrySource
    code: IndustryCode
    limit: PageSize = 25


class PageOutput(BaseModel):
    total: int = Field(ge=0, description="Number of matching result rows before pagination.")
    offset: Offset
    next_offset: Offset | None = Field(description="Offset for the next page, or null after the last page.")


class StrategyTableOutput(PageOutput):
    view: StrategyView
    view_title: str
    table: StrategyTable
    title: str
    as_of: str | None = Field(description="Date of the strategy snapshot, if available.")
    rows: list[dict[str, JsonValue]] = Field(
        description="Original table columns keyed by their Dash field IDs. See list_views for supported query fields."
    )


class TradeDateOutput(BaseModel):
    market: Market
    offset: TradeDateOffset
    as_of: date = Field(description="Calendar date used as the lookup cutoff.")
    trade_date: date = Field(description="Market trading date in YYYY-MM-DD format.")


class MarketScreenOutput(PageOutput):
    market: Market
    instrument: ScreenInstrument = Field(description="Instrument universe that was screened.")
    as_of: date = Field(description="Trading session the screen is measured at; ret windows end here.")
    snapshot_date: date = Field(description="Date of the newest daily file actually read.")
    universe_total: int = Field(ge=0, description="Symbols in the latest market snapshot before filtering.")
    filtered_total: int = Field(ge=0, description="Symbols matching the filters, before max_symbols is applied.")
    truncated: bool = Field(description="True when filtered_total exceeded max_symbols and rows were cut.")
    sessions_scanned: int = Field(ge=0, description="Daily files read for the deepest requested window. Zero means snapshot-only.")
    window: list[str] | None = Field(default=None, description="Oldest and newest session dates read, as YYYYMMDD.")
    filters: dict[str, Any] = Field(default_factory=dict, description="Filters applied, echoed back for reproducibility.")
    sort: dict[str, str] = Field(description="Applied sort field and direction.")
    price_basis: str = Field(description="Price basis of the figures: ret columns are forward-adjusted (前复权); snapshot columns are the newest day's raw values.")
    columns: dict[str, str] = Field(description="Meaning and unit of every field present in rows.")
    formats: dict[str, str] = Field(default_factory=dict,
                                    description="Display hint per field: compact (currency units) or percent_signed (already a percent number).")
    notes: list[str] = Field(default_factory=list, description="Limits hit or data missing, e.g. the market file has no pe column.")
    rows: list[dict[str, JsonValue]] = Field(description="Screening results in applied sort order.")


class TradeDateWindow(BaseModel):
    field: str
    market: Market
    as_of: date
    dates: list[date] = Field(description="The selected trading sessions, newest first.")


class ComposedQueryOutput(PageOutput):
    view: StrategyView
    as_of: str | None = Field(description="Date of the strategy snapshot.")
    holdings_as_of: str | None = Field(description="Date of the holdings snapshot used for enrichment.")
    rows: list[dict[str, JsonValue]] = Field(
        description="Columns depend on the final step. Count returns COUNT; group_count returns the grouping field and COUNT."
    )
    table: StrategyTable | None = None
    source_view: StrategyView | None = None
    industries: list[str] | None = None
    scope: Literal["market", "holdings"] | None = None
    holdings_view: StrategyView | None = None
    market_as_of: str | None = None
    holdings_available: bool | None = None
    held_count: int | None = Field(default=None, ge=0, description="Number of held instruments in the unpaginated result.")
    currency: Literal["CNY", "USD"] | None = None
    industry_ranks: dict[str, int] | None = Field(default=None, description="One-based original page rank by industry.")
    ranking_view: StrategyView | None = None
    ranking_as_of: str | None = None
    trade_date_windows: list[TradeDateWindow] | None = None


class InstrumentMatch(BaseModel):
    SYMBOL: str = Field(description="Canonical symbol to pass to subsequent tools.")
    NAME: str = Field(description="Name from the market snapshot.")


class InstrumentSearchOutput(PageOutput):
    market: Market
    kind: InstrumentKind
    query: str
    as_of: str | None = Field(description="Trading date of this market's source file (ISO date), if available.")
    rows: list[InstrumentMatch]


class IndustryEntry(BaseModel):
    code: IndustryCode
    name: str
    parent: str | None = None
    level: int | None = None


class IndustryCatalogOutput(BaseModel):
    market: Market
    source: IndustrySource
    classification: str | None = None
    as_of: str | None = Field(description="Date stated by the data source, if available.")
    source_url: str | None
    industries: list[IndustryEntry]


class IndustryConstituentsOutput(PageOutput):
    market: Market
    source: IndustrySource
    classification: str | None = None
    industry: IndustryEntry
    as_of: str | None = Field(description="Constituent list date stated by the data source, if available.")
    source_url: str | None
    complete: bool = Field(description="Whether the upstream constituent list was verified as complete. Independent of this page size.")
    rows: list[InstrumentMatch]
