"""Typed, read-only queries over strategy tables and the mapped equity universe."""

import re
from datetime import date
from decimal import Decimal
from functools import lru_cache
from html import unescape
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

StrategyView = Literal["cn", "us", "cn_dynamic", "us_dynamic"]
StrategyTable = Literal["category", "detail", "detail_short", "cn_etf"]
PRESENTATION_FIELDS = {"DAILY RETURN", "PROFIT TREND"}
MAX_TRADE_DATE_OFFSET = 365
DATE_FIELDS = {
    "OPEN DATE": "Position opening date (YYYY-MM-DD). Supports recent_trade_days, date_month, and date comparisons.",
    "CLOSE DATE": "Position closing date (YYYY-MM-DD). Supports recent_trade_days, date_month, and date comparisons.",
}
RATIO_FIELDS = {
    "MAX DD": "Maximum drawdown (最大回撤), stored as a signed ratio of zero or less; keep explicit negative thresholds and operators literal",
    "PNL RATIO": "Strategy profit or loss rate (策略盈亏比率)",
    "SORTINO RATIO": "Sortino ratio (索提诺比率), return relative to downside risk; a unitless ratio that may be positive or negative",
    "WIN RATE": "Winning trades divided by all trades (胜率), from 0 to 1",
    "TOTAL PNL RATIO": "Total strategy profit or loss rate (总盈亏比率)",
}
PERCENT_RATIO_FIELDS = frozenset(RATIO_FIELDS) - {"SORTINO RATIO"}


class QueryModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResultReference(QueryModel):
    step: int
    field: str


class TableStep(QueryModel):
    op: Literal["table"]
    table: StrategyTable
    view: StrategyView | None


class IndustryMembersStep(QueryModel):
    op: Literal["industry_members"]
    industry: str | ResultReference
    scope: Literal["market", "holdings"]


class RatioValue(QueryModel):
    amount: float = Field(strict=True, allow_inf_nan=False, description="Threshold as written in the specified unit.")
    unit: Literal["percent", "ratio"] = Field(
        description="Use percent for a percentage amount and ratio for a decimal fraction."
    )


class FilterStep(QueryModel):
    op: Literal["filter"]
    field: str
    operator: Literal["eq", "ne", "gt", "gte", "lt", "lte", "contains", "not_contains", "in"]
    value: str | int | float | bool | RatioValue | list[str | int | float | RatioValue] | ResultReference = Field(
        description="For contains/not_contains, a list matches any text value. Filters in separate steps are combined with AND. "
                    "Use a value with explicit amount and unit for a ratio field, or a reference to an earlier ratio."
    )


class DateMonthStep(QueryModel):
    op: Literal["date_month"]
    field: str = Field(description="Date column from the table, such as OPEN DATE or CLOSE DATE.")
    month: int = Field(ge=1, le=12, description="Calendar month number.")
    year: int | None = Field(ge=1, le=9999, description="Calendar year when specified. Null matches this month in all years.")


class RecentTradeDaysStep(QueryModel):
    op: Literal["recent_trade_days"]
    field: str = Field(description="Date column from the table, such as OPEN DATE or CLOSE DATE.")
    days: int = Field(ge=1, le=MAX_TRADE_DATE_OFFSET + 1,
                      description="Number of market trading sessions ending at the strategy snapshot.")


class SortStep(QueryModel):
    op: Literal["sort"]
    field: str
    direction: Literal["asc", "desc"]


class TopStep(QueryModel):
    op: Literal["top"]
    n: int


class CountStep(QueryModel):
    op: Literal["count"]


class GroupCountStep(QueryModel):
    op: Literal["group_count"]
    field: str
    distinct: str | None


QueryStep = (
    TableStep | IndustryMembersStep | FilterStep | DateMonthStep | RecentTradeDaysStep | SortStep
    | TopStep | CountStep | GroupCountStep
)


class StrategyQuery(QueryModel):
    view: StrategyView
    steps: list[QueryStep] = Field(min_length=1, max_length=8)


ANALYSIS_SCOPE_PAGE_SIZE = 200


def validate_analysis_scope_query(query: StrategyQuery, view: StrategyView) -> StrategyQuery:
    """Accept a holdings query over the analysis page."""
    source, *steps = query.steps
    if (
        query.view != view or not isinstance(source, TableStep) or source.table != "detail"
        or source.view not in (None, view)
        or not all(isinstance(step, (FilterStep, DateMonthStep, RecentTradeDaysStep, SortStep, TopStep))
                   for step in steps)
    ):
        raise ValueError("The analysis scope must be a holdings query from the same strategy page.")
    return validate_query_fields(query, query_field_catalog())


def analysis_scope_symbols(result: dict) -> list[str]:
    """Return distinct canonical symbols from the entire verified holdings result."""
    from finance.utility.fileinfo import CN_SYMBOL, US_SYMBOL

    rows = result.get("rows") or []
    total = result.get("total")
    if type(total) is int and total > ANALYSIS_SCOPE_PAGE_SIZE:
        raise ValueError(f"Refine the analysis filter to at most {ANALYSIS_SCOPE_PAGE_SIZE} holdings rows.")
    if total == 0:
        raise ValueError("No holdings match the analysis filter.")
    if result.get("offset") != 0 or result.get("next_offset") is not None or not rows or len(rows) != total:
        raise ValueError("The complete holdings result is required to prepare the analysis.")
    view = result.get("view")
    if view not in ("cn", "cn_dynamic", "us", "us_dynamic"):
        raise ValueError("A strategy page is required for a filtered holdings analysis.")
    pattern = CN_SYMBOL if view in ("cn", "cn_dynamic") else US_SYMBOL
    symbols = [row.get("SYMBOL") for row in rows]
    if any(not isinstance(symbol, str) or not pattern.fullmatch(symbol) for symbol in symbols):
        raise ValueError("The holdings result contains an invalid symbol.")
    return list(dict.fromkeys(symbols))


@lru_cache(maxsize=1)
def query_field_catalog():
    from finance.dashreport.data_loader import ReportDataLoader

    descriptions = {
        **DATE_FIELDS,
        **{
            name: (
                f"{description}. Use ratio units, not percent, for literal filters."
                if name == "SORTINO RATIO"
                else f"{description}. Values are decimal ratios; use percent or ratio units for literal filters."
            )
            for name, description in RATIO_FIELDS.items()
        },
        "IDX": "Existing zero-based display rank on this strategy table",
        "IND": "Industry name",
        "SYMBOL": "Canonical stock or ETF symbol",
        "NAME": "Security name",
        "OPEN": "Current number of open strategy positions in this industry (当前持仓数量)",
        "L5 OPEN": "Number of positions opened in the last five sessions",
        "L5 CLOSE": "Number of positions closed in the last five sessions",
        "STRATEGY CNT": "Number of strategy signals for this security",
        "TOTAL VALUE": "Market capitalization as reported in the strategy table",
        "STRATEGY VALUE": "Market capitalization as reported in the strategy holdings snapshot",
        "CLOSE": "Latest market closing price",
        "MARKET CAP": "Market capitalization from the latest market snapshot",
        "PE": "Price-to-earnings ratio",
        "DIVIDEND": "Trailing-12-month cash dividend yield as a percent number (4.41 means 4.41%); null when the stock has no trailing payout. Numeric, so filter it directly (e.g. DIVIDEND > 3)",
        "HELD": "Whether this security is held by the referenced strategy",
        "PNL": "Strategy profit or loss amount for the position",
        "PROFIT": "Industry strategy profit or loss amount",
        "COUNT": "Number of rows from a count step, after prior filters and limits",
    }
    fields = {name: [field for field in schema["columns"] if field not in PRESENTATION_FIELDS]
              for name, schema in ReportDataLoader.TABLE_SCHEMAS.items()}
    fields["industry_members"] = ["SYMBOL", "NAME", "IND", "CLOSE", "MARKET CAP", "PE", "HELD", "STRATEGY VALUE", *(
        field for field in fields["detail"] if field not in {"IDX", "SYMBOL", "NAME", "IND", "PE", "TOTAL VALUE"}
    )]
    fields["count"] = ["COUNT"]
    return {source: {field: descriptions.get(field, "") for field in columns} for source, columns in fields.items()}


class UnknownQueryField(ValueError):
    def __init__(self, step, attribute, field, source, fields):
        self.step = step
        self.attribute = attribute
        self.field = field
        self.source = source
        self.fields = fields
        super().__init__(f"Query step {step}: field {field!r} is unavailable in {source}.")

    def substitute(self, query, field):
        steps = query.steps.copy()
        step = steps[self.step - 1]
        if self.attribute in {"field", "distinct"}:
            steps[self.step - 1] = step.model_copy(update={self.attribute: field})
        else:
            reference = getattr(step, self.attribute).model_copy(update={"field": field})
            steps[self.step - 1] = step.model_copy(update={self.attribute: reference})
        return query.model_copy(update={"steps": steps})


class QueryValidationError(ValueError):
    """Structured base error for query filter validation failures."""

    code: str = "invalid_query_filter"

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        code: str | None = None,
        hint: str | None = None,
    ):
        self.field = field
        self.code = code or self.code
        self.hint = hint
        super().__init__(message)

    def signature(self) -> tuple[str, str | None, str]:
        return (type(self).__name__, self.field, self.code)


class InvalidDateFilter(QueryValidationError):
    """The planned date predicate does not match the column or date format."""

    code = "invalid_date_filter"


class InvalidRatioFilter(QueryValidationError):
    """The planned filter uses a missing or incompatible ratio unit."""

    code = "invalid_ratio_filter"


def _parse_ratio_string_or_number(value):
    if isinstance(value, RatioValue):
        if value.unit == "percent":
            return float(Decimal(str(value.amount)).scaleb(-2)), "percent"
        return float(value.amount), "ratio"
    if isinstance(value, str):
        raw = value.strip()
        if raw.endswith("%"):
            num = raw[:-1].strip()
            try:
                return float(Decimal(num).scaleb(-2)), "percent"
            except Exception:
                return None, None
    return None, None


def _normalize_ratio_filter(step, *, require_ratio_units):
    ratio_field = step.field in RATIO_FIELDS
    if ratio_field and step.operator in {"contains", "not_contains"}:
        raise InvalidRatioFilter(
            f"Use a numeric comparison for {step.field}.",
            field=step.field,
            code="unsupported_operator",
            hint="Use gt/gte/lt/lte/eq/ne with a RatioValue.",
        )
    if isinstance(step.value, ResultReference):
        return step

    values = step.value if isinstance(step.value, list) else [step.value]
    normalized = []
    detected_scales = set()

    for value in values:
        if isinstance(value, RatioValue):
            if not ratio_field:
                raise InvalidRatioFilter(
                    f"{step.field} does not take percent or ratio filter units.",
                    field=step.field,
                    code="unexpected_ratio_unit",
                    hint="Use a plain numeric or string filter for non-ratio columns.",
                )
            if step.field == "SORTINO RATIO" and value.unit != "ratio":
                raise InvalidRatioFilter(
                    "Use ratio units, not percent, for SORTINO RATIO.",
                    field=step.field,
                    code="incompatible_unit",
                    hint="SORTINO RATIO only accepts unit='ratio'.",
                )
            amount, scale = _parse_ratio_string_or_number(value)
            detected_scales.add(scale)
            normalized.append(amount)
            continue

        parsed_amount, parsed_scale = _parse_ratio_string_or_number(value)
        if parsed_amount is not None:
            if not ratio_field:
                raise InvalidRatioFilter(
                    f"{step.field} does not take percent filter values.",
                    field=step.field,
                    code="unexpected_ratio_unit",
                )
            if step.field == "SORTINO RATIO":
                raise InvalidRatioFilter(
                    "Use ratio units, not percent, for SORTINO RATIO.",
                    field=step.field,
                    code="incompatible_unit",
                )
            detected_scales.add(parsed_scale)
            normalized.append(parsed_amount)
            continue

        if ratio_field and require_ratio_units:
            if step.field == "SORTINO RATIO" and not isinstance(value, bool) and isinstance(value, (int, float)):
                detected_scales.add("ratio")
                normalized.append(float(value))
                continue
            # 裸数字仅在无法唯一判断量纲时才拦截；若为布尔等非法类型仍报错
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise InvalidRatioFilter(
                    f"Provide an amount and a unit of percent or ratio for {step.field}.",
                    field=step.field,
                    code="invalid_ratio_type",
                    hint="Use RatioValue(amount=..., unit='percent'|'ratio').",
                )
            raise InvalidRatioFilter(
                f"Provide an amount and a unit of percent or ratio for {step.field}. Keep the user's original scale.",
                field=step.field,
                code="missing_unit",
                hint="Clarify whether the threshold is percent (e.g. 50% -> 0.5) or decimal ratio (e.g. 0.5).",
            )
        normalized.append(value)

    updated = step.model_copy(update={"value": normalized if isinstance(step.value, list) else normalized[0]})
    if ratio_field and detected_scales:
        # 挂载轻量属性供上层 metadata 读取，不影响 Pydantic 序列化
        object.__setattr__(updated, "__ratio_scale__", next(iter(detected_scales)) if len(detected_scales) == 1 else "mixed")
    return updated


def _iso_day(value):
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value)
            if day.isoformat() == value:
                return day
        except ValueError:
            pass
    raise InvalidDateFilter(
        "Use a full calendar date in YYYY-MM-DD format for a date comparison.",
        field="DATE",
        code="invalid_date_format",
        hint="Expected YYYY-MM-DD.",
    )


def validate_query_fields(query, catalog, *, require_ratio_units=False):
    """Resolve field names and normalize ratio thresholds against the current dataset."""
    def key(value):
        return re.sub(r"[\s_]+", " ", value.strip().upper())

    def resolve(field, scope, attribute):
        source, fields = scope
        normalized = key(field)
        if source == "category" and normalized in {"CNT", "HOLDING COUNT", "OPEN POS", "OPEN POSITIONS", "持仓数量"}:
            normalized = "OPEN"
        for name in fields:
            if key(name) == normalized:
                return name
        raise UnknownQueryField(index, attribute, field, source, fields)

    steps = []
    sources = []
    source = None
    for index, step in enumerate(query.steps, 1):
        if isinstance(step, (FilterStep, DateMonthStep, RecentTradeDaysStep, SortStep, GroupCountStep)):
            if source is None:
                raise ValueError(f"Query step {index}: Start from a strategy table or industry membership.")
            step = step.model_copy(update={"field": resolve(step.field, source, "field")})
            if isinstance(step, (DateMonthStep, RecentTradeDaysStep)) and step.field not in DATE_FIELDS:
                raise InvalidDateFilter(
                    f"Query step {index}: {step.op} requires a date field such as OPEN DATE or CLOSE DATE.",
                    field=step.field,
                    code="non_date_field",
                )
            if isinstance(step, FilterStep):
                step = _normalize_ratio_filter(step, require_ratio_units=require_ratio_units)
            if isinstance(step, FilterStep) and step.field in DATE_FIELDS:
                if step.operator in {"contains", "not_contains"}:
                    raise InvalidDateFilter(
                        f"Query step {index}: use date_month, recent_trade_days, or a full-date comparison to filter {step.field}.",
                        field=step.field,
                        code="unsupported_date_operator",
                    )
                if step.operator == "in" and not isinstance(step.value, (list, ResultReference)):
                    raise InvalidDateFilter(
                        f"Query step {index}: 'in' operator requires a list of dates for {step.field}.",
                        field=step.field,
                        code="invalid_in_value",
                    )
                if not isinstance(step.value, ResultReference):
                    values = step.value if isinstance(step.value, list) else [step.value]
                    for value in values:
                        try:
                            _iso_day(value)
                        except InvalidDateFilter as exc:
                            raise InvalidDateFilter(
                                str(exc), field=step.field, code=exc.code, hint=exc.hint,
                            ) from exc
            if isinstance(step, GroupCountStep) and step.distinct is not None:
                step = step.model_copy(update={"distinct": resolve(step.distinct, source, "distinct")})
        attribute = "industry" if isinstance(step, IndustryMembersStep) else "value"
        reference = getattr(step, attribute, None)
        if isinstance(reference, ResultReference):
            if not 1 <= reference.step < index:
                raise ValueError(f"Query step {index}: A reference must point to an earlier step (starting at 1).")
            field = resolve(reference.field, sources[reference.step - 1], attribute)
            if (require_ratio_units and isinstance(step, FilterStep)
                    and step.field in RATIO_FIELDS and field not in RATIO_FIELDS):
                raise InvalidRatioFilter(
                    f"Use an earlier ratio field as a reference for {step.field}.",
                    field=step.field,
                    code="incompatible_reference_field",
                )
            step = step.model_copy(update={attribute: reference.model_copy(update={"field": field})})
        if isinstance(step, TableStep):
            source = (step.table, catalog[step.table])
        elif isinstance(step, IndustryMembersStep):
            source = ("industry_members", catalog["industry_members"])
        elif source is None:
            raise ValueError(f"Query step {index}: Start from a strategy table or industry membership.")
        elif isinstance(step, CountStep):
            source = ("count", catalog["count"])
        elif isinstance(step, GroupCountStep):
            if step.field == "COUNT":
                raise ValueError(f"Query step {index}: Group by a field other than COUNT.")
            source = ("group_count", {step.field: source[1][step.field],
                                      "COUNT": "Number of matching rows or distinct values in each group"})
        steps.append(step)
        sources.append(source)
    return query.model_copy(update={"steps": steps})


def _industry_name(value):
    value = unescape(re.sub(r"<[^>]*>", "", str(value)))
    return re.sub(r"(?:[↑↓]\s*\d+|/\s*\d+)+\s*$", "", value).strip()


def _result_value(value, frames):
    if not isinstance(value, ResultReference):
        return value
    if not 1 <= value.step <= len(frames):
        raise ValueError("A reference must point to an earlier query step (starting at 1).")
    frame = frames[value.step - 1]
    if value.field not in frame:
        raise ValueError(f"Column {value.field!r} is unavailable in step {value.step}.")
    return frame[value.field].dropna().unique().tolist()


def _calendar_dates(column):
    import pandas as pd

    return pd.to_datetime(column, format="%Y-%m-%d", errors="coerce")


def _filter(frame, step, value):
    import pandas as pd

    column = frame[step.field]
    op = step.operator
    is_date = step.field in DATE_FIELDS
    if is_date:
        column = _calendar_dates(column)
        if isinstance(value, list):
            value = [pd.Timestamp(_iso_day(item)) for item in value]
        else:
            value = pd.Timestamp(_iso_day(value))
    if op in {"contains", "not_contains"}:
        values = value if isinstance(value, list) else [value]
        if not values or any(not isinstance(item, str) for item in values):
            raise ValueError("Contains/not_contains needs one or more text values.")
        text = column.astype("string")
        mask = text.str.contains(values[0], case=False, regex=False, na=False)
        for item in values[1:]:
            mask |= text.str.contains(item, case=False, regex=False, na=False)
        if op == "not_contains":
            mask = ~mask
    elif op == "in" or isinstance(value, list) and op in ("eq", "ne"):
        mask = column.isin(value if isinstance(value, list) else [value])
        if op == "ne":
            mask = ~mask & column.notna()
    else:
        if isinstance(value, list):
            if len(value) != 1:
                raise ValueError("A comparison needs one value. Select one row first, or use in.")
            value = value[0]
        if not is_date and (op in ("gt", "gte", "lt", "lte") or type(value) in (int, float)):
            column = pd.to_numeric(column, errors="coerce")
            value = pd.to_numeric(value, errors="coerce")
            if pd.isna(value):
                raise ValueError("A numeric comparison needs a numeric value.")
        comparison = {"eq": "eq", "ne": "ne", "gt": "gt", "gte": "ge", "lt": "lt", "lte": "le"}[op]
        mask = column.notna() & getattr(column, comparison)(value)
    return frame.loc[mask.fillna(False)]


def _industry_members(view, identities, step, load_table):
    import pandas as pd

    from finance.dashreport.data_loader import ReportDataLoader
    from finance.utility.fileinfo import FileInfo

    if not isinstance(identities, list):
        identities = [identities]
    names = list(dict.fromkeys(_industry_name(name) for name in identities if name))
    market = view.split("_", 1)[0]
    holdings_view = market if step.scope == "market" else view
    holdings_available = (ReportDataLoader.DATA_PATH / f"{holdings_view}_stockdetail.csv").is_file()
    if step.scope == "holdings" and not holdings_available:
        raise ValueError("The selected strategy holdings snapshot is unavailable.")
    holdings = load_table(holdings_view, "detail").drop_duplicates("SYMBOL")
    mapping_path = FileInfo(market=market).get_file_path_industry
    if not mapping_path.is_file():
        raise ValueError(f"No industry mapping is available for the {market.upper()} market.")
    mapping = pd.read_csv(mapping_path, usecols=["symbol", "industry"], dtype=str).dropna()
    mapping["symbol"] = mapping["symbol"].str.strip().str.upper()
    mapping["industry"] = mapping["industry"].str.strip()
    mapping = mapping.drop_duplicates("symbol", keep="last")
    if market == "cn":
        mapping = mapping[mapping["symbol"].str.fullmatch(r"(?:SH|SZ|BJ)\d{6}")]
    members = mapping[mapping["industry"].isin(names)].rename(columns={"symbol": "SYMBOL", "industry": "IND"})
    if step.scope == "holdings":
        members = members[members["SYMBOL"].isin(holdings["SYMBOL"])]

    snapshot, market_date = FileInfo.latest_stock_snapshot(market)
    if snapshot is None:
        raise ValueError(f"No daily price snapshot is available for the {market.upper()} market.")
    quotes = pd.read_csv(snapshot, usecols=["symbol", "name", "close", "total_value", "pe"], dtype={"symbol": str})
    quotes["symbol"] = quotes["symbol"].str.strip().str.upper()
    quotes = quotes.drop_duplicates("symbol", keep="last").rename(columns={
        "symbol": "SYMBOL", "name": "NAME", "close": "CLOSE", "total_value": "MARKET CAP", "pe": "PE",
    })
    for field in ("CLOSE", "MARKET CAP", "PE"):
        quotes[field] = pd.to_numeric(quotes[field], errors="coerce")
    members = members.merge(quotes, on="SYMBOL", how="left")
    members["HELD"] = members["SYMBOL"].isin(holdings["SYMBOL"]) if holdings_available else pd.NA
    members = members.merge(holdings.drop(columns=["IDX", "IND", "PE"], errors="ignore").rename(columns={
        "NAME": "HOLDING NAME", "TOTAL VALUE": "STRATEGY VALUE",
    }), on="SYMBOL", how="left")
    members["NAME"] = members["NAME"].fillna(members["HOLDING NAME"])
    return members.drop(columns=["HOLDING NAME"]), {
        "industries": names, "scope": step.scope, "holdings_view": holdings_view,
        "market_as_of": market_date.isoformat(), "holdings_available": holdings_available,
        "currency": "CNY" if market == "cn" else "USD",
    }


def execute_strategy_query(query, *, tables, get_dashboard, offset=0, limit=10):
    """Execute a bounded pipeline. TOP and COUNT apply to unpaginated data."""
    import json
    import pandas as pd

    from finance.dashreport.data_loader import ReportDataLoader

    if offset < 0 or not 1 <= limit <= 200:
        raise ValueError("The page size must be between 1 and 200.")
    query = validate_query_fields(query, query_field_catalog())

    @lru_cache(maxsize=None)
    def snapshot_date(view):
        return get_dashboard(view)["as_of"]

    def load_table(view, table):
        if table not in tables[view]:
            raise ValueError(f"Table {table!r} is unavailable on {view}.")
        data = ReportDataLoader.load(view, (table,), copy_data=False)[table]
        frame = data["df"]
        if frame.empty:
            frame = frame.reindex(columns=data["columns"])
        cleaned = frame.drop(columns=["DAILY RETURN"], errors="ignore").copy()
        if "IND" in cleaned:
            cleaned["IND"] = cleaned["IND"].map(_industry_name, na_action="ignore")
        if "SYMBOL" in cleaned:
            cleaned["SYMBOL"] = cleaned["SYMBOL"].astype("string").str.strip().str.upper()
        return cleaned

    frames = []
    origins = []
    origin = None
    metadata = {}
    ratio_scales = {}
    for index, step in enumerate(query.steps, 1):
        try:
            if isinstance(step, TableStep):
                source_view = step.view or query.view
                frame = load_table(source_view, step.table)
                origin = (source_view, step.table)
                metadata = {"table": step.table, "source_view": source_view}
            elif isinstance(step, IndustryMembersStep):
                frame, metadata = _industry_members(query.view, _result_value(step.industry, frames), step, load_table)
                origin = None
                ref = step.industry
                if isinstance(ref, ResultReference) and ref.field == "IND":
                    rank_origin = origins[ref.step - 1]
                    if rank_origin and rank_origin[1] == "category":
                        ranks = frames[ref.step - 1][["IND", "IDX"]].dropna()
                        metadata["industry_ranks"] = {row.IND: int(row.IDX) + 1 for row in ranks.itertuples()}
                        metadata["ranking_view"] = rank_origin[0]
            else:
                if not frames:
                    raise ValueError("Start from a strategy table or an industry membership dataset.")
                frame = frames[-1]
                if isinstance(step, (FilterStep, DateMonthStep, RecentTradeDaysStep, SortStep)) and step.field not in frame:
                    raise ValueError(f"Column {step.field!r} is unavailable. Choose from {', '.join(frame.columns)}.")
                if isinstance(step, FilterStep):
                    scale = getattr(step, "__ratio_scale__", None)
                    if scale and step.field in RATIO_FIELDS:
                        ratio_scales[step.field] = scale
                    frame = _filter(frame, step, _result_value(step.value, frames))
                elif isinstance(step, DateMonthStep):
                    dates = _calendar_dates(frame[step.field]).dt
                    mask = dates.month.eq(step.month)
                    if step.year is not None:
                        mask &= dates.year.eq(step.year)
                    frame = frame.loc[mask.fillna(False)]
                elif isinstance(step, RecentTradeDaysStep):
                    from finance.utility.toolkit import ToolKit

                    source = metadata.get("holdings_view") or metadata.get("source_view", query.view)
                    as_of = snapshot_date(source)
                    if not as_of:
                        raise ValueError("No dated strategy snapshot is available for this trading-session filter.")
                    market = source.split("_", 1)[0]
                    dates = ToolKit.get_recent_trade_dates(market, _iso_day(as_of), step.days)
                    frame = frame.loc[_calendar_dates(frame[step.field]).isin(pd.to_datetime(dates))]
                    metadata.setdefault("trade_date_windows", []).append({
                        "field": step.field, "market": market, "as_of": as_of,
                        "dates": [day.isoformat() for day in dates],
                    })
                elif isinstance(step, SortStep):
                    values = frame[step.field]
                    numeric = pd.to_numeric(values, errors="coerce")
                    keys = numeric if numeric.notna().any() else values.astype("string").str.casefold()
                    frame = frame.iloc[keys.reset_index(drop=True).sort_values(
                        ascending=step.direction == "asc", kind="stable", na_position="last",
                    ).index]
                elif isinstance(step, TopStep):
                    if not 1 <= step.n <= 10_000:
                        raise ValueError("Top N must be between 1 and 10,000.")
                    frame = frame.head(step.n)
                elif isinstance(step, CountStep):
                    frame = pd.DataFrame({"COUNT": [len(frame)]})
                    origin = None
                elif isinstance(step, GroupCountStep):
                    groups = frame.loc[frame[step.field].ne("")].groupby(step.field, sort=False)
                    counts = groups[step.distinct].nunique() if step.distinct else groups.size()
                    frame = counts.rename("COUNT").reset_index()
                    origin = None
            frames.append(frame)
            origins.append(origin)
        except ValueError as exc:
            raise ValueError(f"Query step {index}: {exc}") from exc

    if ratio_scales:
        metadata["ratio_unit_scales"] = ratio_scales
    total = len(frame)
    if metadata.get("holdings_available") and "HELD" in frame:
        metadata["held_count"] = int(frame["HELD"].sum())
    strategy_date = snapshot_date(metadata.get("source_view", query.view))
    holdings_view = metadata.get("holdings_view")
    holdings_date = snapshot_date(holdings_view) if holdings_view and holdings_view != query.view else strategy_date
    if metadata.get("ranking_view"):
        ranking_view = metadata["ranking_view"]
        metadata["ranking_as_of"] = strategy_date if ranking_view == query.view else snapshot_date(ranking_view)
    return {
        "view": query.view, "as_of": strategy_date, "holdings_as_of": holdings_date,
        "total": total, "offset": offset, "next_offset": offset + limit if offset + limit < total else None,
        "rows": json.loads(frame.iloc[offset:offset + limit].to_json(orient="records", date_format="iso", force_ascii=False)),
        **metadata,
    }
