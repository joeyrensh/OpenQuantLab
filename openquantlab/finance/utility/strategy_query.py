"""Typed, read-only queries over strategy tables and the mapped equity universe."""

import re
from functools import lru_cache
from html import unescape
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

StrategyView = Literal["cn", "us", "cn_dynamic", "us_dynamic"]
StrategyTable = Literal["category", "detail", "detail_short", "cn_etf"]
PRESENTATION_FIELDS = {"DAILY RETURN", "PROFIT TREND"}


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


class FilterStep(QueryModel):
    op: Literal["filter"]
    field: str
    operator: Literal["eq", "ne", "gt", "gte", "lt", "lte", "contains", "in"]
    value: str | int | float | bool | list[str | int | float] | ResultReference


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


QueryStep = TableStep | IndustryMembersStep | FilterStep | SortStep | TopStep | CountStep | GroupCountStep


class StrategyQuery(QueryModel):
    view: StrategyView
    steps: list[QueryStep] = Field(min_length=1, max_length=8)


@lru_cache(maxsize=1)
def query_field_catalog():
    from finance.dashreport.data_loader import ReportDataLoader

    descriptions = {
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
        "HELD": "Whether this security is held by the referenced strategy",
        "PNL": "Strategy profit or loss amount for the position",
        "PNL RATIO": "Strategy profit or loss ratio",
        "PROFIT": "Industry strategy profit or loss amount",
        "COUNT": "Number of rows from a count step, after prior filters and limits",
    }
    schemas = {"category": ReportDataLoader.CATEGORY_SCHEMA, "detail": ReportDataLoader.DETAIL_SCHEMA,
               "detail_short": ReportDataLoader.DETAIL_SHORT_SCHEMA, "cn_etf": ReportDataLoader.CNETF_SCHEMA}
    fields = {name: [field for field in schema["columns"] if field not in PRESENTATION_FIELDS]
              for name, schema in schemas.items()}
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


def validate_query_fields(query, catalog):
    """Resolve field names against the schema in scope at each pipeline step."""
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
        if isinstance(step, (FilterStep, SortStep, GroupCountStep)):
            if source is None:
                raise ValueError(f"Query step {index}: Start from a strategy table or industry membership.")
            step = step.model_copy(update={"field": resolve(step.field, source, "field")})
            if isinstance(step, GroupCountStep) and step.distinct is not None:
                step = step.model_copy(update={"distinct": resolve(step.distinct, source, "distinct")})
        attribute = "industry" if isinstance(step, IndustryMembersStep) else "value"
        reference = getattr(step, attribute, None)
        if isinstance(reference, ResultReference):
            if not 1 <= reference.step < index:
                raise ValueError(f"Query step {index}: A reference must point to an earlier step (starting at 1).")
            field = resolve(reference.field, sources[reference.step - 1], attribute)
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


def _filter(frame, step, value):
    import pandas as pd

    column = frame[step.field]
    op = step.operator
    if op == "contains":
        if not isinstance(value, str):
            raise ValueError("Contains needs one text value.")
        mask = column.astype("string").str.contains(value, case=False, regex=False, na=False)
    elif op == "in" or isinstance(value, list) and op in ("eq", "ne"):
        mask = column.isin(value if isinstance(value, list) else [value])
        if op == "ne":
            mask = ~mask & column.notna()
    else:
        if isinstance(value, list):
            if len(value) != 1:
                raise ValueError("A comparison needs one value. Select one row first, or use in.")
            value = value[0]
        if op in ("gt", "gte", "lt", "lte") or type(value) in (int, float):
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

    def load_table(view, table):
        if table not in tables[view]:
            raise ValueError(f"Table {table!r} is unavailable on {view}.")
        data = ReportDataLoader.load(view, (table,), copy_data=False)[table]
        frame = data["df"]
        if frame.empty:
            frame = frame.reindex(columns=data["columns"])
        cleaned = frame.drop(columns=list(PRESENTATION_FIELDS), errors="ignore").copy()
        if "IND" in cleaned:
            cleaned["IND"] = cleaned["IND"].map(_industry_name, na_action="ignore")
        if "SYMBOL" in cleaned:
            cleaned["SYMBOL"] = cleaned["SYMBOL"].astype("string").str.strip().str.upper()
        return cleaned

    frames = []
    origins = []
    origin = None
    metadata = {}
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
                if isinstance(step, (FilterStep, SortStep)) and step.field not in frame:
                    raise ValueError(f"Column {step.field!r} is unavailable. Choose from {', '.join(frame.columns)}.")
                if isinstance(step, FilterStep):
                    frame = _filter(frame, step, _result_value(step.value, frames))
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

    total = len(frame)
    if metadata.get("holdings_available") and "HELD" in frame:
        metadata["held_count"] = int(frame["HELD"].sum())
    strategy_date = get_dashboard(metadata.get("source_view", query.view))["as_of"]
    holdings_view = metadata.get("holdings_view")
    holdings_date = get_dashboard(holdings_view)["as_of"] if holdings_view and holdings_view != query.view else strategy_date
    if metadata.get("ranking_view"):
        ranking_view = metadata["ranking_view"]
        metadata["ranking_as_of"] = strategy_date if ranking_view == query.view else get_dashboard(ranking_view)["as_of"]
    return {
        "view": query.view, "as_of": strategy_date, "holdings_as_of": holdings_date,
        "total": total, "offset": offset, "next_offset": offset + limit if offset + limit < total else None,
        "rows": json.loads(frame.iloc[offset:offset + limit].to_json(orient="records", date_format="iso", force_ascii=False)),
        **metadata,
    }
