"""Wire contracts shared by the MCP read tools and the Strategy Assistant."""

from datetime import date
from typing import Annotated, Literal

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
