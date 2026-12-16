"""Prepare validated local market context for free-form AI analysis queries."""

import html
import json
import re
from datetime import datetime, timedelta

import pandas as pd

from finance import FINANCE_ROOT
from finance.dashreport.data_loader import ReportDataLoader
from finance.utility.fileinfo import FileInfo
from finance.utility.llm_client import (
    get_llm_feature_settings,
    get_llm_settings,
    load_llm_prompt,
    request_llm,
)
from finance.utility.market_report import DynamicMarketReport
from finance.utility.portfolio_metrics import (
    format_metric_definitions,
    load_metric_analysis,
    load_strategy_history,
    summarize_lifetime_position_pnl,
    trading_days_per_year,
)
from finance.utility.strategy_query import analysis_scope_symbols
from finance.utility.tickerinfo import TickerInfo
from finance.utility.toolkit import ToolKit


_PAGE_MARKETS = {
    "cn": "cn",
    "cn_dynamic": "cn",
    "us": "us",
    "us_dynamic": "us",
}
_WINDOW_TYPES = {"sessions", "calendar_days", "year_to_date", "since_open_date"}
_STRATEGY_SOURCES = {"active_page", "main", "dynamic", "backtest"}
_DATA_SOURCES = {
    "holdings_snapshot",
    "strategy_history",
    "industry_map",
    "market_history",
    "corporate_actions",
    "industry_rank",
    "industry_performance",
}
_QUERY_OPERATIONS = {
    "standard",
    "position_pnl",
    "dividend_yield",
    "industry_membership_difference",
}
_TOP_N_WORDS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_DIVIDEND_YIELD_QUERY_RE = re.compile(
    r"股息率|股利率|股息收益率|dividend\s+yield", re.I
)


def _infer_top_n(query):
    query = str(query or "")
    match = re.search(r"(?:top\s*|前\s*)(\d{1,2})", query, re.I)
    if match:
        return max(1, min(10, int(match.group(1))))
    match = re.search(r"前\s*([一二三四五六七八九十])", query)
    if match:
        return _TOP_N_WORDS[match.group(1)]
    match = re.search(r"top\s+(one|two|three|four|five|six|seven|eight|nine|ten)\b", query, re.I)
    if match:
        return {
            "one": 1,
            "two": 2,
            "three": 3,
            "four": 4,
            "five": 5,
            "six": 6,
            "seven": 7,
            "eight": 8,
            "nine": 9,
            "ten": 10,
        }[match.group(1).lower()]
    return None


def _infer_window(query):
    query = str(query or "")
    rolling_year_sessions = trading_days_per_year()
    if re.search(r"今年以来|年初至今|本年以来|year.to.date|\bYTD\b", query, re.I):
        return "year_to_date", 0
    if re.search(r"持仓以来|开仓以来|买入以来|入场以来|since (?:entry|open)", query, re.I):
        return "since_open_date", 0
    if re.search(
        r"近[一1]年|过去[一1]年|过去12个月|近12个月|last year|past year|12 months|1 year|one year",
        query,
        re.I,
    ):
        return "sessions", rolling_year_sessions
    year_match = re.search(r"(?:近|最近|过去)?\s*(\d+)\s*年", query)
    if year_match:
        return "sessions", int(year_match.group(1)) * rolling_year_sessions
    english_year_match = re.search(r"(?:last|past)?\s*(\d+)\s+years?", query, re.I)
    if english_year_match:
        return "sessions", int(english_year_match.group(1)) * rolling_year_sessions
    if re.search(r"近半年|最近半年|过去半年|last six months|past six months", query, re.I):
        return "sessions", max(1, rolling_year_sessions // 2)
    if re.search(r"近一个月|最近一个月|过去一个月|last month|past month", query, re.I):
        return "calendar_days", 30
    month_match = re.search(r"(?:近|最近|过去)?\s*(\d+)\s*个?月", query)
    if month_match:
        return "calendar_days", int(month_match.group(1)) * 30
    english_month_match = re.search(r"(?:last|past)?\s*(\d+)\s+months?", query, re.I)
    if english_month_match:
        return "calendar_days", int(english_month_match.group(1)) * 30
    if re.search(r"昨天|昨日|上一交易日|yesterday", query, re.I):
        return "sessions", 1

    match = re.search(
        r"(?:近|最近|过去|last|past)?\s*(\d+)\s*(?:个)?\s*(交易日|交易天|sessions?|calendar days?)",
        query,
        re.I,
    )
    if match:
        unit = match.group(2).lower()
        kind = "calendar_days" if unit.startswith("calendar") else "sessions"
        return kind, int(match.group(1))

    match = re.search(r"(?:近|最近|过去|last|past)?\s*(\d+)\s*(?:天|日|days?)", query, re.I)
    if match:
        return "calendar_days", int(match.group(1))
    return "sessions", 10


def _infer_operation(query):
    query = str(query or "")
    if _DIVIDEND_YIELD_QUERY_RE.search(query):
        return "dividend_yield"
    asks_industry_difference = bool(
        re.search(r"行业|板块|industry|sector", query, re.I)
        and re.search(r"未|没有|从未|未曾|不曾|never|no\s+", query, re.I)
        and re.search(r"买入|开仓|成交|buy|opening", query, re.I)
    )
    if asks_industry_difference:
        return "industry_membership_difference"
    if re.search(
        r"持仓.{0,10}(?:收益|盈亏|PNL|P&L)|(?:收益|盈亏).{0,10}持仓|"
        r"realized|unrealized|holding.{0,12}(?:pnl|profit|return)|"
        r"(?:pnl|profit|return).{0,12}holding",
        query,
        re.I,
    ):
        return "position_pnl"
    return "standard"


def _infer_strategy_sources(query, active_page=""):
    query = str(query or "")
    sources = []
    if re.search(r"主策略|主页面|main\s+strategy|main\s+page", query, re.I):
        sources.append("main")
    if re.search(r"动态策略|动态页面|dynamic\s+strategy|dynamic\s+page", query, re.I):
        sources.append("dynamic")
    if re.search(r"回测|backtest", query, re.I):
        sources.append("backtest")
    if sources:
        return list(dict.fromkeys(sources))
    return ["active_page"]


def _infer_symbol_scope(query, operation, selected_symbol="", model_scope=None):
    """Keep explicit query scope ahead of the clicked-row context."""
    query = str(query or "")
    if operation == "industry_membership_difference":
        return "industry_members"
    if re.search(
        r"选中(?:的)?(?:股票|个股|标的)|当前选中|选定(?:的)?(?:股票|个股|标的)|"
        r"selected\s+(?:symbol|stock)|clicked\s+(?:symbol|stock)|this\s+stock",
        query,
        re.I,
    ):
        return "selected_symbol"
    if re.search(
        r"动态持仓(?:列表)?|持仓列表|持仓中的股票|持仓股票|全部持仓|所有持仓|"
        r"portfolio\s+holdings|current\s+holdings|all\s+holdings|holdings\s+list|positions\s+list",
        query,
        re.I,
    ):
        return "active_universe"
    if model_scope in {
        "selected_symbol",
        "active_universe",
        "strategy_universe",
        "industry_members",
    }:
        return model_scope
    return "selected_symbol" if selected_symbol else "strategy_universe"


def _default_data_sources(scope, operation):
    if operation == "industry_membership_difference":
        return ["industry_map", "strategy_history"]
    if operation == "position_pnl":
        return ["holdings_snapshot", "strategy_history"]
    if operation == "dividend_yield":
        return ["corporate_actions", "market_history"]
    if scope == "industries":
        return [
            "holdings_snapshot",
            "industry_map",
            "industry_rank",
            "industry_performance",
            "market_history",
        ]
    if scope == "holdings":
        return ["holdings_snapshot", "market_history"]
    return []


def _parse_plan(text, query, active_page="", selected_symbol=""):
    """Parse and constrain the model's query plan; never accept file paths or code."""
    text = str(text or "").strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    try:
        raw = json.loads(match.group(0)) if match else {}
    except (TypeError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    required_plan_fields = {
        "scope",
        "operation",
        "strategy_sources",
        "data_sources",
        "symbol_scope",
        "window_type",
        "window_value",
    }
    if not required_plan_fields.issubset(raw):
        raise ValueError("The local-data query plan is missing required fields")
    if not isinstance(raw.get("data_sources"), list):
        raise ValueError("The local-data query plan data_sources field must be a list")

    scope = raw.get("scope")
    if scope not in {"holdings", "industries", "none"}:
        scope = (
            "industries"
            if re.search(r"行业|板块|sector|industry", query, re.I)
            else "holdings"
        )
    peer_comparison_requested = _requests_selected_industry_peers(
        query, selected_symbol
    )
    if peer_comparison_requested:
        scope = "industries"

    inferred_type, inferred_value = _infer_window(query)
    window_type = raw.get("window_type", inferred_type)
    if window_type not in _WINDOW_TYPES:
        window_type = inferred_type
    raw_value = raw.get("window_value", raw.get("window_sessions", inferred_value))
    try:
        window_value = int(raw_value)
    except (TypeError, ValueError):
        window_value = inferred_value
    max_window = 3650 if window_type == "calendar_days" else 5000
    if window_type in {"sessions", "calendar_days"}:
        window_value = max(1, min(max_window, window_value))
    else:
        window_value = 0
    if scope == "industries" and window_type == "since_open_date":
        window_type, window_value = "sessions", 10
    operation = raw.get("operation")
    inferred_operation = _infer_operation(query)
    if operation not in _QUERY_OPERATIONS or (
        inferred_operation != "standard" and operation == "standard"
    ):
        operation = inferred_operation

    symbol_scope = _infer_symbol_scope(
        query,
        operation,
        selected_symbol=selected_symbol,
        model_scope=raw.get("symbol_scope"),
    )

    explicit_sources = _infer_strategy_sources(query, active_page)
    raw_sources = raw.get("strategy_sources")
    if explicit_sources != ["active_page"]:
        strategy_sources = explicit_sources
    elif isinstance(raw_sources, list):
        strategy_sources = list(
            dict.fromkeys(
                source for source in raw_sources if source in _STRATEGY_SOURCES
            )
        ) or ["active_page"]
    else:
        strategy_sources = ["active_page"]

    raw_data_sources = raw["data_sources"]
    data_sources = list(
        dict.fromkeys(source for source in raw_data_sources if source in _DATA_SOURCES)
    )
    if peer_comparison_requested:
        for source in (
            "industry_map",
            "market_history",
            "industry_rank",
            "holdings_snapshot",
        ):
            if source not in data_sources:
                data_sources.append(source)
    if symbol_scope == "active_universe" and "holdings_snapshot" not in data_sources:
        data_sources.append("holdings_snapshot")
    # Only an explicit count in the user's question may limit the context.
    top_n = _infer_top_n(query)
    include_closed_positions = raw.get("include_closed_positions", False)
    if not isinstance(include_closed_positions, bool):
        include_closed_positions = False
    if operation == "position_pnl" and re.search(
        r"已平仓|平仓|历史持仓|已卖出|closed|exited|realized",
        str(query or ""),
        re.I,
    ):
        include_closed_positions = True

    return {
        "scope": scope,
        "window_type": window_type,
        "window_value": window_value,
        "top_n": top_n,
        "operation": operation,
        "strategy_sources": strategy_sources,
        "data_sources": data_sources,
        "symbol_scope": symbol_scope,
        "include_closed_positions": include_closed_positions,
    }


def _fallback_plan(query, active_page="", selected_symbol=""):
    """Keep custom queries usable if the small planning request fails."""
    query = str(query or "")
    if re.search(r"行业|板块|sector|industry", query, re.I):
        scope = "industries"
    elif re.search(
        r"持仓|回测|股票|symbol|stock|holding|涨幅|获利|收益|排名|PnL",
        query,
        re.I,
    ):
        scope = "holdings"
    else:
        scope = "none"

    window_type, window_value = _infer_window(query)
    if scope == "industries" and window_type == "since_open_date":
        window_type, window_value = "sessions", 10
    operation = _infer_operation(query)
    return {
        "scope": scope,
        "window_type": window_type,
        "window_value": window_value,
        "top_n": _infer_top_n(query),
        "operation": operation,
        "strategy_sources": _infer_strategy_sources(query, active_page),
        "data_sources": _default_data_sources(scope, operation),
        "symbol_scope": _infer_symbol_scope(
            query, operation, selected_symbol=selected_symbol
        ),
        "include_closed_positions": operation == "position_pnl",
    }


def _latest_trade_date(market, requested_date=None):
    stock_dir = FINANCE_ROOT / f"{market}stockinfo"
    dates = [
        match.group(1)
        for path in stock_dir.glob("stock_*.csv")
        if (match := re.fullmatch(r"stock_(\d{8})\.csv", path.name))
    ]
    if not dates:
        raise FileNotFoundError(f"No daily stock files found for market {market}")
    requested_key = _date_key(requested_date)
    if requested_key:
        eligible = [date for date in dates if date <= requested_key]
        if not eligible:
            raise FileNotFoundError(
                f"No {market} daily stock snapshot exists on or before {requested_key}"
            )
        return max(eligible)
    return max(dates)


def _dividend_yield_context(market, trade_date, selected_symbol, query=""):
    """Build selected-symbol dividend-yield context with Market Report's calculator."""
    symbol = str(selected_symbol or "").strip().upper()
    if not symbol and market == "cn":
        match = re.search(r"\b(?:SH|SZ|BJ)\d{6}\b", str(query or ""), re.I)
        symbol = match.group(0).upper() if match else ""
    if not symbol:
        return (
            "A dividend-yield calculation was requested, but no selected symbol was "
            "provided. Ask the user to select the stock's Name cell first."
        )

    report = DynamicMarketReport(market, trade_date)
    metrics = report.dividend_yield_context([symbol]).get(symbol, {})
    as_of = pd.Timestamp(trade_date)
    rolling_start = as_of - pd.DateOffset(years=1)
    previous_year_start = pd.Timestamp(year=as_of.year - 1, month=1, day=1)
    previous_year_end = pd.Timestamp(year=as_of.year - 1, month=12, day=31)

    def number(value):
        return "unverified" if value is None or pd.isna(value) else f"{value:,.4f}"

    def percent(value):
        return "unverified" if value is None or pd.isna(value) else f"{value:.2%}"

    actions_path = (
        f"{market}stockinfo/{market}_stock_actions_history.csv"
    )
    lines = [
        f"Local dividend-yield calculation for {symbol}, as of {as_of:%Y-%m-%d}.",
        f"Corporate-action source: {actions_path} (loaded source: {metrics.get('actions_source') or 'unavailable'}).",
        "Dividend amounts in the actions CSV are already per share; do not divide by 10.",
        "Market Report's exact formula: dividend yield = per-share cash dividends in the period / arithmetic mean of adjusted daily closes in the same period.",
        f"Trailing one-year window (inclusive): {rolling_start:%Y-%m-%d} through {as_of:%Y-%m-%d}; "
        f"cash dividends/share={number(metrics.get('dividend_amount_1y'))}; "
        f"adjusted average close={number(metrics.get('average_close_1y'))}; "
        f"dividend yield={percent(metrics.get('dividend_yield_1y'))}; "
        f"action coverage={'complete' if metrics.get('one_year_coverage') else 'incomplete'}, "
        f"price sessions={metrics.get('average_close_sessions_1y', 0)}.",
        f"Previous calendar-year window (inclusive): {previous_year_start:%Y-%m-%d} through {previous_year_end:%Y-%m-%d}; "
        f"cash dividends/share={number(metrics.get('dividend_amount_previous_year'))}; "
        f"adjusted average close={number(metrics.get('average_close_previous_year'))}; "
        f"dividend yield={percent(metrics.get('dividend_yield_previous_year'))}; "
        f"action coverage={'complete' if metrics.get('previous_year_coverage') else 'incomplete'}, "
        f"price sessions={metrics.get('average_close_sessions_previous_year', 0)}.",
        "The supplied local yield values are authoritative. If either is unverified, explain which input coverage is incomplete; do not replace it with a public/web estimate.",
    ]
    return "\n".join(lines)


def _parse_backtest_symbols(value):
    """Normalize the symbol universe entered in the backtest page."""
    raw_symbols = value if isinstance(value, (list, tuple)) else re.split(r"[,;\s]+", str(value or ""))
    symbols = []
    for value in raw_symbols:
        symbol = str(value or "").strip().upper()
        if symbol and re.fullmatch(r"[A-Z0-9][A-Z0-9.^=_-]{0,19}", symbol):
            symbols.append(symbol)
    return list(dict.fromkeys(symbols))


def _load_backtest_universe(market, symbols, trade_date):
    """Attach display metadata to the exact symbol universe selected for backtest."""
    universe = pd.DataFrame({"SYMBOL": symbols})
    if universe.empty:
        return universe

    latest_path = FINANCE_ROOT / f"{market}stockinfo" / f"stock_{trade_date}.csv"
    if latest_path.exists():
        latest = pd.read_csv(
            latest_path,
            usecols=lambda column: column in {"symbol", "name"},
            dtype=str,
        )
        if "symbol" in latest:
            latest["SYMBOL"] = latest["symbol"].astype(str).str.strip().str.upper()
            if "name" in latest:
                latest = latest.rename(columns={"name": "NAME"})
            universe = universe.merge(
                latest[[column for column in ("SYMBOL", "NAME") if column in latest]],
                on="SYMBOL",
                how="left",
            )

    industry_path = FINANCE_ROOT / f"{market}stockinfo" / "industry.csv"
    if industry_path.exists():
        industries = pd.read_csv(
            industry_path,
            usecols=["symbol", "industry"],
            dtype={"symbol": str, "industry": str},
        )
        industries["SYMBOL"] = industries["symbol"].str.strip().str.upper()
        industries = industries.rename(columns={"industry": "IND"})
        universe = universe.merge(
            industries[["SYMBOL", "IND"]].drop_duplicates("SYMBOL", keep="last"),
            on="SYMBOL",
            how="left",
        )
    return universe


def _load_backtest_logs(market, symbols, cutoff_date=None, include_details=False, *, log_dir=None):
    """Load the completed run's open positions, trade events, and optional detail rows."""
    stock_dir = log_dir if log_dir is not None else FINANCE_ROOT / f"{market}stockinfo"
    symbol_set = set(symbols) if symbols is not None else None

    position_path = stock_dir / f"{market}_backtest_position_logs.csv"
    if position_path.exists():
        try:
            positions = pd.read_csv(position_path, dtype={"symbol": str})
        except pd.errors.EmptyDataError:
            positions = pd.DataFrame()
    else:
        positions = pd.DataFrame()
    if not positions.empty and "symbol" in positions:
        positions["SYMBOL"] = positions["symbol"].astype(str).str.strip().str.upper()
        if symbol_set is not None:
            positions = positions[positions["SYMBOL"].isin(symbol_set)].copy()
        positions = positions.rename(
            columns={
                "buy_date": "OPEN DATE",
                "p&l": "PNL",
                "p&l_ratio": "PNL RATIO",
                "industry": "IND",
            }
        )
        for column in ("PNL", "PNL RATIO"):
            if column in positions:
                positions[column] = pd.to_numeric(positions[column], errors="coerce")
    else:
        positions = pd.DataFrame(
            columns=["SYMBOL", "OPEN DATE", "PNL", "PNL RATIO", "IND"]
        )

    trades_path = stock_dir / f"{market}_backtest_trade_logs.csv"
    if trades_path.exists():
        try:
            trades = pd.read_csv(
                trades_path,
                header=None,
                names=["row_id", "symbol", "date", "type", "price", "volume", "strategy"],
                dtype={"symbol": str},
            )
            trades["SYMBOL"] = trades["symbol"].astype(str).str.strip().str.upper()
            if symbol_set is not None:
                trades = trades[trades["SYMBOL"].isin(symbol_set)].copy()
        except (pd.errors.EmptyDataError, pd.errors.ParserError):
            trades = pd.DataFrame()
    else:
        trades = pd.DataFrame()

    details = pd.DataFrame()
    detail_path = stock_dir / f"{market}_backtest_position_detail.csv"
    if include_details and detail_path.exists():
        detail_columns = [
            "idx",
            "symbol",
            "date",
            "price",
            "adjbase",
            "shares",
            "pnl",
            "volume",
            "daily_return",
            "sharpe_ratio",
            "sortino_ratio",
            "max_drawdown",
            "strategy",
            "is_valid",
        ]
        try:
            details = pd.read_csv(
                detail_path,
                header=None,
                names=detail_columns,
                usecols=[
                    "symbol",
                    "date",
                    "price",
                    "shares",
                    "pnl",
                    "daily_return",
                    "sortino_ratio",
                    "max_drawdown",
                    "strategy",
                    "is_valid",
                ],
                dtype={"symbol": str},
            )
            details["SYMBOL"] = details["symbol"].astype(str).str.strip().str.upper()
            details = details[details["SYMBOL"].isin(symbol_set)].copy()
            details["date_key"] = details["date"].map(_date_key)
            cutoff_key = _date_key(cutoff_date)
            if cutoff_key:
                details = details[details["date_key"].le(cutoff_key)]
            for column in (
                "price",
                "shares",
                "pnl",
                "daily_return",
                "sortino_ratio",
                "max_drawdown",
            ):
                details[column] = pd.to_numeric(details[column], errors="coerce")
        except (pd.errors.EmptyDataError, pd.errors.ParserError):
            details = pd.DataFrame()
    return positions, trades, details


def _load_holdings(prefix):
    loaded = ReportDataLoader.load(prefix, datasets=("detail",))
    frame = loaded.get("detail", {}).get("df", pd.DataFrame()).copy()
    if frame.empty or "SYMBOL" not in frame:
        return frame
    frame["SYMBOL"] = frame["SYMBOL"].astype(str).str.strip()
    return frame[frame["SYMBOL"].ne("") & frame["SYMBOL"].ne("nan")].drop_duplicates(
        "SYMBOL", keep="first"
    )


def _short_term_window_sessions():
    """Read the same short-term window used to generate the stockdetail IND field."""
    try:
        return max(
            1,
            int(
                ToolKit.get_config(
                    "backtest_settings.window_metrics.short_term_window", default=5
                )
            ),
        )
    except (TypeError, ValueError):
        return 5


def _parse_industry_indicator(value):
    """Parse stockdetail IND, e.g. Industry<span>↑3</span>/12."""
    raw = "" if value is None or pd.isna(value) else str(value)
    plain = html.unescape(re.sub(r"<[^>]*>", "", raw)).strip()
    arrow = re.search(r"([↑↓])\s*(\d+)", plain)
    rank = re.search(r"/\s*(\d+)\s*$", plain)
    industry = re.sub(r"[↑↓]\s*\d+", "", plain)
    industry = re.sub(r"/\s*\d+\s*$", "", industry).strip()
    rank_index = int(rank.group(1)) if rank else None
    rank_change = None
    if arrow:
        magnitude = int(arrow.group(2))
        rank_change = magnitude if arrow.group(1) == "↑" else -magnitude
    return {
        "industry": industry or None,
        "rank_index": rank_index,
        "rank": rank_index + 1 if rank_index is not None else None,
        "rank_change": rank_change,
        "arrow": arrow.group(1) if arrow else None,
    }


def _page_industry_rank_context(prefix, holdings, market=None, symbols=None):
    """Use the market's main-strategy industry rank for every page context."""
    short_window = _short_term_window_sessions()
    fixed_window = short_window * 2
    base_market = str(market or prefix).split("_")[0]
    category_path = FINANCE_ROOT / "data" / f"{base_market}_category.csv"
    main_path = FINANCE_ROOT / "data" / f"{base_market}_stockdetail.csv"
    try:
        category = pd.read_csv(category_path, usecols=lambda col: col in {"industry_new", "index_diff"})
    except (FileNotFoundError, pd.errors.EmptyDataError, pd.errors.ParserError):
        category = pd.DataFrame()
    try:
        main = pd.read_csv(main_path, usecols=lambda col: col in {"SYMBOL", "IND"}, dtype=str)
    except (FileNotFoundError, pd.errors.EmptyDataError, pd.errors.ParserError):
        main = pd.DataFrame()

    rank_by_industry = {}
    if not category.empty and "industry_new" in category:
        for rank_index, (_, row) in enumerate(category.iterrows()):
            industry = str(row.get("industry_new") or "").strip()
            if industry and industry.lower() != "nan":
                change = pd.to_numeric(pd.Series([row.get("index_diff")]), errors="coerce").iloc[0]
                rank_by_industry[industry] = {
                    "rank_index": rank_index,
                    "rank_change": int(change) if pd.notna(change) else None,
                }

    main_by_symbol = {}
    if not main.empty and {"SYMBOL", "IND"}.issubset(main.columns):
        for _, row in main.dropna(subset=["SYMBOL"]).iterrows():
            main_by_symbol[str(row["SYMBOL"]).strip().upper()] = _parse_industry_indicator(row["IND"])

    held_industry_by_symbol = {}
    if not holdings.empty and "SYMBOL" in holdings:
        for _, row in holdings.iterrows():
            symbol = str(row.get("SYMBOL", "")).strip().upper()
            parsed = _parse_industry_indicator(row.get("IND")) if "IND" in holdings else {}
            held_industry_by_symbol[symbol] = parsed.get("industry") or None

    target_symbols = [str(item).strip().upper() for item in (symbols or []) if str(item).strip()]
    if not target_symbols:
        target_symbols = list(held_industry_by_symbol)
    if not target_symbols and not holdings.empty and "IND" in holdings:
        target_symbols = [f"__industry_{i}" for i in range(len(holdings))]
        for synthetic, (_, row) in zip(target_symbols, holdings.iterrows()):
            held_industry_by_symbol[synthetic] = _parse_industry_indicator(row.get("IND")).get("industry")

    # Backtest universe rows may not carry industry names; use the canonical symbol mapping.
    missing_industries = [symbol for symbol in target_symbols if not held_industry_by_symbol.get(symbol)]
    if missing_industries:
        industry_path = FINANCE_ROOT / f"{base_market}stockinfo" / "industry.csv"
        try:
            industries = pd.read_csv(industry_path, usecols=["symbol", "industry"], dtype=str)
            industry_by_symbol = dict(
                zip(industries["symbol"].str.strip().str.upper(), industries["industry"].str.strip())
            )
            for symbol in missing_industries:
                held_industry_by_symbol[symbol] = industry_by_symbol.get(symbol)
        except (FileNotFoundError, pd.errors.EmptyDataError, pd.errors.ParserError, ValueError):
            pass

    grouped = {}
    for symbol in target_symbols:
        industry = held_industry_by_symbol.get(symbol)
        if not industry:
            industry = main_by_symbol.get(symbol, {}).get("industry")
        if not industry:
            continue
        rank = rank_by_industry.get(industry) or main_by_symbol.get(symbol, {})
        grouped.setdefault(industry, []).append((symbol, rank))

    if not grouped:
        return (
            f"No industry ranking could be mapped for this {prefix} page context. "
            f"Expected sources: data/{base_market}_category.csv, data/{base_market}_stockdetail.csv, "
            f"or {base_market}stockinfo/industry.csv."
        )

    lines = [
        f"Stored industry rank source: data/{base_market}_category.csv row order and "
        f"data/{base_market}_stockdetail.csv IND field; page={prefix}. "
        f"short_term_window={short_window} trading sessions, built-in rank window="
        f"{fixed_window} sessions (2 x short_term_window).",
        f"The category row index is zero-based for the configured {fixed_window}-session ranking; "
        "report ordinal rank as index + 1, with #1 best. The arrow/index_diff value reports the "
        f"5-session rank movement relative to that fixed-window rank: positive/↑ is an improvement, "
        "negative/↓ is deterioration; it is not a return percentage.",
        "Fixed-window ranks for industries represented by this page's holdings or selected backtest universe:",
    ]
    summarized = []
    for industry, records in grouped.items():
        rank_indexes = [
            item[1].get("rank_index")
            for item in records
            if item[1].get("rank_index") is not None
        ]
        changes = [
            item[1].get("rank_change")
            for item in records
            if item[1].get("rank_change") is not None
        ]
        rank_index = rank_indexes[0] if rank_indexes else None
        rank_conflict = len(set(rank_indexes)) > 1
        change = changes[0] if changes else None
        change_conflict = len(set(changes)) > 1
        summarized.append(
            (rank_index, industry, change, rank_conflict, change_conflict, len(records))
        )

    summarized.sort(
        key=lambda item: (
            item[0] is None,
            item[0] if item[0] is not None else 0,
            item[1],
        )
    )
    for (
        rank_index,
        industry,
        change,
        rank_conflict,
        change_conflict,
        symbol_count,
    ) in summarized:
        ordinal = f"#{rank_index + 1}" if rank_index is not None else "unranked"
        rank_note = " [conflicting IND ranks in snapshot]" if rank_conflict else ""
        if change is None:
            change_text = "short_vs_2x_rank_gap=n/a"
        else:
            arrow = "↑" if change > 0 else "↓"
            change_text = f"short_vs_2x_rank_gap={change:+d} ({arrow}{abs(change)})"
        if change_conflict:
            change_text += " [conflicting IND arrows in snapshot]"
        lines.append(
            f"- {ordinal} {industry}{rank_note} | {change_text} | "
            f"held_symbols={symbol_count}"
        )
    return "\n".join(lines)


def _date_key(value):
    if value is None or pd.isna(value):
        return ""
    digits = "".join(re.findall(r"\d", str(value)))
    return digits[:8] if len(digits) >= 8 else ""


def _load_strategy_history(market, strategy_prefix, symbols=None, cutoff_date=None, *, log_dir=None):
    """Load historical position PNL and matching buy/sell events for one strategy."""
    return load_strategy_history(
        market, strategy_prefix, symbols=symbols, cutoff_date=cutoff_date, log_dir=log_dir
    )


def _strategy_prefixes(plan, market, page, is_backtest=False):
    prefixes = []
    for source in plan.get("strategy_sources", ["active_page"]):
        if source == "main":
            prefix = market
        elif source == "dynamic":
            prefix = f"{market}_dynamic"
        elif source == "backtest":
            prefix = f"{market}_backtest"
        elif is_backtest:
            prefix = f"{market}_backtest"
        else:
            prefix = str(page or market).lower()
            if prefix not in {market, f"{market}_dynamic"}:
                prefix = market
        if prefix not in prefixes:
            prefixes.append(prefix)
    return prefixes or [f"{market}_backtest" if is_backtest else market]


def _industry_membership_difference_context(
    market, selected_symbol, trade_date, plan, strategy_prefixes, *, backtest_logs=None
):
    """Subtract strategy BUY-event symbols from the selected symbol's mapped industry."""
    selected_symbol = str(selected_symbol or "").strip().upper()
    if not selected_symbol:
        return (
            "Industry-membership comparison is unavailable: select a stock first so its "
            "market industry can be resolved."
        )

    industry_path = FINANCE_ROOT / f"{market}stockinfo" / "industry.csv"
    if not industry_path.exists():
        return f"Industry-membership comparison is unavailable: {industry_path.name} is missing."
    try:
        industry_map = pd.read_csv(
            industry_path,
            usecols=["symbol", "industry"],
            dtype={"symbol": str, "industry": str},
        ).dropna(subset=["symbol", "industry"])
    except (pd.errors.EmptyDataError, pd.errors.ParserError, ValueError) as exc:
        return (
            f"Industry-membership comparison is unavailable: could not read "
            f"{industry_path.name} ({type(exc).__name__})."
        )

    industry_map["symbol"] = industry_map["symbol"].str.strip().str.upper()
    industry_map["industry"] = industry_map["industry"].str.strip()
    industry_map = industry_map.drop_duplicates("symbol", keep="last")
    selected_rows = industry_map[industry_map["symbol"].eq(selected_symbol)]
    if selected_rows.empty:
        return (
            f"Industry-membership comparison is unavailable: {selected_symbol} has no "
            f"industry mapping in {industry_path.name}."
        )

    selected_industry = selected_rows.iloc[-1]["industry"]
    members = set(
        industry_map.loc[industry_map["industry"].eq(selected_industry), "symbol"]
        .dropna()
        .astype(str)
        .str.strip()
        .str.upper()
    )
    if not members:
        return f"No mapped members were found for industry {selected_industry}."

    cutoff_key = _date_key(trade_date)
    window_type = plan.get("window_type", "sessions")
    window_value = int(plan.get("window_value", trading_days_per_year()))
    if window_type == "sessions":
        sessions = _market_session_keys(market, cutoff_key, window_value)
        sessions = [session for session in sessions if session <= cutoff_key]
        window_sessions = sessions[-window_value:]
        if len(window_sessions) < window_value:
            return (
                f"Industry-membership comparison is incomplete: the local {market.upper()} "
                f"session calendar provides only {len(window_sessions)} of {window_value} "
                "requested sessions."
            )
        start_key = window_sessions[0]
    else:
        start_key = _window_start(plan, trade_date)
        window_sessions = []
    start_label = f"{start_key[:4]}-{start_key[4:6]}-{start_key[6:8]}"
    cutoff_label = f"{cutoff_key[:4]}-{cutoff_key[4:6]}-{cutoff_key[6:8]}"

    lines = [
        f"Operation: industry members with no strategy BUY event in the requested window.",
        f"Industry mapping source: {market}stockinfo/industry.csv (the single configured symbol-to-industry map; current mapping, no historical industry snapshot).",
        f"Selected symbol: {selected_symbol} | industry: {selected_industry} | mapped members: {len(members)}.",
        f"Window: {start_label} through {cutoff_label} (inclusive); requested window={_window_label(plan)}; market sessions counted={len(window_sessions) if window_sessions else 'calendar/date window'}.",
        "Event definition: a symbol counts as opened only when its selected strategy trade log has at least one `type=buy` event inside the window. Current holdings and OPEN DATE are not used to infer past buy events.",
    ]
    for strategy_prefix in strategy_prefixes:
        log_dir = backtest_logs if strategy_prefix == f"{market}_backtest" else None
        trades, _ = _load_strategy_history(
            market,
            strategy_prefix,
            symbols=sorted(members),
            cutoff_date=trade_date,
            log_dir=log_dir,
        )
        if not trades.attrs.get("source_available", False):
            lines.append(
                f"Strategy source {strategy_prefix}_trade_logs.csv is unavailable; "
                "the member difference cannot be computed for this strategy."
            )
            continue
        if trades.empty or not {"SYMBOL", "type", "date_key"}.issubset(trades.columns):
            buy_symbols = set()
            buy_rows = trades.iloc[0:0]
        else:
            buy_rows = trades[
                trades["type"].astype(str).str.lower().eq("buy")
                & trades["date_key"].ge(start_key)
                & trades["date_key"].le(cutoff_key)
            ].copy()
            buy_symbols = set(
                buy_rows["SYMBOL"].dropna().astype(str).str.strip().str.upper()
            )
        not_opened = sorted(members - buy_symbols)
        opened = sorted(members & buy_symbols)
        lines.extend(
            [
                f"Strategy source: {strategy_prefix}_trade_logs.csv; "
                f"matching BUY rows={len(buy_rows)}, distinct industry members bought={len(opened)}.",
                "Industry members with a BUY event in the window: "
                + (", ".join(opened) if opened else "none"),
                f"Industry members with no BUY event in the window ({len(not_opened)}): "
                + (", ".join(not_opened) if not_opened else "none"),
            ]
        )
    return "\n".join(lines)


def _planned_industry_performance_context(
    market, trade_date, selected_symbol="", top_n=None
):
    """Read the main-strategy industry contribution snapshots used by Market Report."""
    try:
        report = DynamicMarketReport(market, trade_date)
        by_industry, summary = report._load_industry_context()
    except Exception as exc:
        return (
            f"Main-strategy industry contribution data could not be loaded "
            f"({type(exc).__name__}: {exc})."
        )
    if not by_industry:
        return (
            f"Main-strategy industry contribution data is unavailable for {market.upper()}; "
            f"expected data/{market}_pd_calendar_heatmap.csv and "
            f"data/{market}_pd_topn_industry_profit_trend.csv."
        )

    selected_industry = ""
    if selected_symbol:
        industry_path = FINANCE_ROOT / f"{market}stockinfo" / "industry.csv"
        if industry_path.exists():
            try:
                industry_map = pd.read_csv(
                    industry_path,
                    usecols=["symbol", "industry"],
                    dtype={"symbol": str, "industry": str},
                )
                matches = industry_map[
                    industry_map["symbol"].astype(str).str.strip().str.upper()
                    .eq(selected_symbol.strip().upper())
                ]
                if not matches.empty:
                    selected_industry = str(matches.iloc[-1]["industry"]).strip()
            except (pd.errors.EmptyDataError, pd.errors.ParserError, ValueError):
                pass

    records = [
        (industry, values)
        for industry, values in by_industry.items()
        if not selected_industry or industry == selected_industry
    ]
    records.sort(
        key=lambda item: item[1].get("industry_pnl_total")
        if item[1].get("industry_pnl_total") is not None
        else float("-inf"),
        reverse=True,
    )
    if top_n is not None:
        records = records[:top_n]

    lines = [
        f"Main-strategy industry contribution sources: data/{market}_pd_calendar_heatmap.csv "
        f"and data/{market}_pd_topn_industry_profit_trend.csv; as of {trade_date}.",
        "These are main-strategy held-position contribution snapshots, not whole-market industry price returns. "
        "They do not provide historical symbol-to-industry membership; use industry.csv for membership.",
        f"Heatmap coverage={summary.get('heatmap_days', 0)} days; "
        f"top-industry PnL snapshot coverage={max((values.get('industry_snapshot_days', 0) for values in by_industry.values()), default=0)} days.",
    ]
    if selected_symbol:
        lines.append(
            f"Selected symbol industry mapping: {selected_symbol} → "
            f"{selected_industry or 'unavailable in industry.csv'}."
        )
    if not records:
        lines.append("No matching industry contribution record was found in the available snapshots.")
        return "\n".join(lines)
    lines.append("Industry contribution metrics:")
    for industry, values in records:
        lines.append(
            f"- {industry} | heatmap_top3_rate="
            f"{_fmt_pct(values.get('industry_heatmap_top3_rate'))} "
            f"| heatmap_top1_days={values.get('industry_heatmap_top1_count', 0)} "
            f"| latest_snapshot_date={values.get('industry_snapshot_date', 'unavailable')} "
            f"| current_snapshot={values.get('industry_snapshot_is_current', False)} "
            f"| positions={values.get('industry_position_count', 'unavailable')} "
            f"| summed_position_PNL={_fmt_number(values.get('industry_pnl_total'))} "
            f"| mean_position_PNL={_fmt_number(values.get('industry_pnl_per_symbol'))} "
            f"| positive_PNL_breadth={_fmt_pct(values.get('industry_pnl_breadth'))} "
            f"| recent_daily_PNL_change={_fmt_number(values.get('industry_pnl_change_5d'))}"
        )
    return "\n".join(lines)


def _planned_corporate_actions_context(
    market, trade_date, selected_symbol, plan
):
    """Read the requested symbol's corporate-action rows for the plan window."""
    symbol = str(selected_symbol or "").strip().upper()
    if not symbol:
        return "Corporate-action rows were requested, but no selected symbol was supplied."
    path = (
        FINANCE_ROOT
        / f"{market}stockinfo"
        / f"{market}_stock_actions_history.csv"
    )
    if not path.exists():
        return f"Requested corporate-action source is unavailable: {path.name}."
    try:
        actions = pd.read_csv(
            path,
            usecols=["symbol", "date", "dividend", "split_ratio"],
            dtype={"symbol": str, "date": str},
        )
    except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError, ValueError) as exc:
        return f"Requested corporate-action source could not be read ({type(exc).__name__})."

    actions["symbol"] = actions["symbol"].astype(str).str.strip().str.upper()
    actions["date_key"] = actions["date"].map(_date_key)
    actions["dividend"] = pd.to_numeric(actions["dividend"], errors="coerce").fillna(0)
    actions["split_ratio"] = pd.to_numeric(
        actions["split_ratio"], errors="coerce"
    ).fillna(1)
    cutoff_key = _date_key(trade_date)
    if plan.get("window_type") == "sessions":
        sessions = _market_session_keys(
            market, cutoff_key, int(plan.get("window_value", 1))
        )
        start_key = sessions[-int(plan.get("window_value", 1))] if sessions else "00000000"
    elif plan.get("window_type") == "year_to_date":
        start_key = f"{cutoff_key[:4]}0101"
    elif plan.get("window_type") == "calendar_days":
        start_key = _window_start(plan, trade_date)
    else:
        start_key = "00000000"
    rows = actions[
        actions["symbol"].eq(symbol)
        & actions["date_key"].ge(start_key)
        & actions["date_key"].le(cutoff_key)
        & (actions["dividend"].gt(0) | actions["split_ratio"].ne(1))
    ].sort_values("date_key")
    lines = [
        f"Corporate-action source: {market}stockinfo/{path.name}; symbol={symbol}; "
        f"window={start_key} through {cutoff_key}; dividend values are already per share."
    ]
    if rows.empty:
        lines.append("No dividend or split event was found in this window.")
    else:
        lines.append("Corporate-action events:")
        for _, row in rows.iterrows():
            lines.append(
                f"- {row['date_key']} | dividend_per_share={_fmt_number(row['dividend'])} "
                f"| split_ratio={_fmt_number(row['split_ratio'])}"
            )
    return "\n".join(lines)


def _market_session_keys(market, cutoff_key, count):
    """Build the market-session calendar independently of when symbols were held."""
    try:
        cutoff = datetime.strptime(cutoff_key, "%Y%m%d")
    except (TypeError, ValueError):
        return []
    closed_path = FINANCE_ROOT / f"{market}stockinfo" / "marketclosed.config"
    closed_dates = set()
    try:
        with closed_path.open(encoding="utf-8") as source:
            closed_dates = {
                _date_key(line.split(",", 1)[0].strip())
                for line in source
                if line.strip()
            }
    except OSError:
        pass
    calendar_days = max(60, int(count) * 3 + 20)
    weekdays = pd.bdate_range(end=cutoff, periods=calendar_days)
    sessions = [
        day.strftime("%Y%m%d")
        for day in weekdays
        if day.strftime("%Y%m%d") not in closed_dates
    ]
    return sessions


def _pnl_window_start(plan, cutoff_date, details, market=None):
    cutoff_key = _date_key(cutoff_date)
    kind = plan.get("window_type")
    if kind == "year_to_date":
        return f"{cutoff_key[:4]}0101" if cutoff_key else ""
    if kind == "calendar_days":
        return _window_start(plan, cutoff_date)
    if kind == "since_open_date":
        return None
    if kind == "sessions":
        if market:
            sessions = _market_session_keys(
                market, cutoff_key, max(1, int(plan["window_value"]))
            )
            if sessions:
                return sessions[-max(1, int(plan["window_value"]))]
        observed = sorted(
            key for key in details.get("date_key", pd.Series(dtype=str)).dropna().unique()
            if key and key <= cutoff_key
        )
        if observed:
            return observed[max(0, len(observed) - max(1, int(plan["window_value"]))) ]
    return cutoff_key


def _pnl_at_or_before(details, symbol, date_key, lower_bound=""):
    if details.empty or not {"SYMBOL", "date_key", "pnl"}.issubset(details.columns):
        return None
    selected = details[details["SYMBOL"].eq(symbol)]
    selected = selected[selected["date_key"].le(date_key)]
    if lower_bound:
        selected = selected[selected["date_key"].ge(lower_bound)]
    if selected.empty:
        return None
    latest_date = selected["date_key"].max()
    latest = selected[selected["date_key"].eq(latest_date)]
    values = latest["pnl"].dropna()
    return float(values.iloc[-1]) if not values.empty else None


def _pnl_on_date(details, symbol, date_key):
    if details.empty or not {"SYMBOL", "date_key", "pnl"}.issubset(details.columns):
        return None
    selected = details[
        details["SYMBOL"].eq(symbol) & details["date_key"].eq(date_key)
    ]
    values = selected["pnl"].dropna()
    return float(values.iloc[-1]) if not values.empty else None


def _position_return_on_date(details, symbol, date_key, pnl):
    selected = details[
        details["SYMBOL"].eq(symbol) & details["date_key"].eq(date_key)
    ] if not details.empty else pd.DataFrame()
    if selected.empty or not {"price", "shares"}.issubset(selected.columns):
        return None
    row = selected.iloc[-1]
    basis = pd.to_numeric(pd.Series([row.get("price")]), errors="coerce").iloc[0]
    shares = pd.to_numeric(pd.Series([row.get("shares")]), errors="coerce").iloc[0]
    if pd.isna(basis) or pd.isna(shares) or basis <= 0 or shares <= 0:
        return None
    return float(pnl) / (float(basis) * float(shares))


def _position_pnl_history_context(
    market,
    strategy_prefix,
    current_positions,
    trade_date,
    plan,
    selected_symbol="",
    top_n=None,
    query="",
    history=None,
    universe_symbols=None,
    *,
    log_dir=None,
):
    """Separate open-snapshot PNL from closed-trade PNL and requested-window PNL movement."""
    current_positions = current_positions.copy()
    if "SYMBOL" not in current_positions:
        current_positions["SYMBOL"] = pd.Series(dtype=str)
    current_positions["SYMBOL"] = current_positions["SYMBOL"].astype(str).str.strip().str.upper()

    include_all_closed = not selected_symbol and bool(
        plan.get("include_closed_positions", False)
    )
    if selected_symbol:
        symbols = [selected_symbol.upper()]
    elif include_all_closed:
        symbols = None
    else:
        symbols = universe_symbols or current_positions["SYMBOL"].dropna().tolist()
    if history is None:
        trades, details = _load_strategy_history(
            market, strategy_prefix, symbols=symbols, cutoff_date=trade_date, log_dir=log_dir
        )
    else:
        trades, details = history
        if not details.empty:
            details = details[details["date_key"].le(_date_key(trade_date))].copy()
        if not trades.empty:
            trades = trades[trades["date_key"].le(_date_key(trade_date))].copy()

    if details.empty and trades.empty:
        return (
            f"Historical position PNL is unavailable: {strategy_prefix}_position_detail.csv "
            f"and {strategy_prefix}_trade_logs.csv contain no matching records."
        )

    cutoff_key = _date_key(trade_date)
    start_key = _pnl_window_start(plan, trade_date, details, market=market)
    if plan.get("window_type") == "since_open_date" and selected_symbol:
        current = current_positions[current_positions["SYMBOL"].eq(selected_symbol.upper())]
        if not current.empty:
            start_key = _date_key(current.iloc[0].get("OPEN DATE"))
    start_label = (
        f"{start_key[:4]}-{start_key[4:6]}-{start_key[6:8]}"
        if start_key and len(start_key) == 8
        else "unavailable"
    )
    cutoff_label = f"{cutoff_key[:4]}-{cutoff_key[4:6]}-{cutoff_key[6:8]}"

    current_by_symbol = {
        row["SYMBOL"]: row
        for _, row in current_positions.iterrows()
        if row["SYMBOL"] and row["SYMBOL"] != "NAN"
    }
    target_symbols = {selected_symbol.upper()} if selected_symbol else set(current_by_symbol)
    if include_all_closed and not trades.empty and start_key:
        closed_symbols = trades[
            trades["type"].eq("sell")
            & trades["date_key"].ge(start_key)
            & trades["date_key"].le(cutoff_key)
        ]["SYMBOL"].dropna().astype(str).str.upper()
        target_symbols.update(closed_symbols)
    if not target_symbols:
        return "No current or historical position records match this query."

    lines = [
        f"Position PNL source: {strategy_prefix}_position_detail.csv + {strategy_prefix}_trade_logs.csv; "
        f"window={_window_label(plan)}, {start_label} through {cutoff_label}.",
        "Metric definitions: current holding return is current snapshot PNL RATIO and current holding PNL since OPEN DATE; lifetime realized PNL sums final position-detail PNL on every sell date, and lifetime combined PNL adds current unrealized PNL when all exit rows are present. "
        "Requested-window realized PNL includes only positions closed inside that window; trade return is exit PNL divided by entry cost basis when available. "
        "Window PNL movement subtracts the last position PNL before the window (or uses zero for a position opened within it).",
        "Current holding PNL, lifetime realized PNL, lifetime realized-plus-unrealized PNL, requested-window realized PNL, and requested-window PNL movement are distinct metrics; never substitute or add them across time bases.",
    ]
    summary = []
    for symbol in target_symbols:
        symbol_details = details[details["SYMBOL"].eq(symbol)].copy()
        symbol_trades = (
            trades[trades["SYMBOL"].eq(symbol)].copy()
            if "SYMBOL" in trades
            else trades.copy()
        )
        current = current_by_symbol.get(symbol)
        current_pnl = (
            pd.to_numeric(pd.Series([current.get("PNL")]), errors="coerce").iloc[0]
            if current is not None and "PNL" in current
            else None
        )
        current_ratio = (
            pd.to_numeric(pd.Series([current.get("PNL RATIO")]), errors="coerce").iloc[0]
            if current is not None and "PNL RATIO" in current
            else None
        )
        lifetime_pnl = summarize_lifetime_position_pnl(
            symbol_trades, symbol_details, symbol, current_pnl
        )
        open_key = _date_key(current.get("OPEN DATE")) if current is not None else ""
        current_window_change = None
        missing_current_window_baseline = False
        if current is not None and pd.notna(current_pnl):
            if start_key and open_key and open_key >= start_key:
                baseline = 0.0
            elif start_key:
                baseline = _pnl_at_or_before(
                    symbol_details, symbol, _previous_date_key(start_key), lower_bound=open_key
                )
            else:
                baseline = None
            if baseline is not None:
                current_window_change = float(current_pnl) - baseline
            else:
                missing_current_window_baseline = True

        close_events = []
        if not symbol_trades.empty:
            close_events = (
                symbol_trades[
                    symbol_trades["type"].eq("sell")
                    & symbol_trades["date_key"].ge(start_key or "00000000")
                    & symbol_trades["date_key"].le(cutoff_key)
                ]
                .sort_values(["date_key", "row_id"])
                .drop_duplicates(["date_key", "type"], keep="last")
                .to_dict("records")
            )
        realized_values = []
        closed_window_changes = []
        closed_descriptions = []
        missing_exit_pnl_count = 0
        missing_closed_window_baseline_count = 0
        events = (
            symbol_trades.sort_values(["date_key", "row_id"]).to_dict("records")
            if not symbol_trades.empty
            else []
        )
        open_buy_date = ""
        buy_date_by_sell = {}
        for event in events:
            if event.get("type") == "buy" and not open_buy_date:
                open_buy_date = event.get("date_key", "")
            elif event.get("type") == "sell":
                buy_date_by_sell[event.get("date_key", "")] = open_buy_date
                open_buy_date = ""

        for event in close_events:
            exit_key = event.get("date_key", "")
            exit_pnl = _pnl_on_date(symbol_details, symbol, exit_key)
            if exit_pnl is None:
                closed_descriptions.append(f"exit {exit_key}: final position PNL unavailable")
                missing_exit_pnl_count += 1
                continue
            realized_values.append(exit_pnl)
            buy_key = buy_date_by_sell.get(exit_key, "")
            if start_key and buy_key and buy_key >= start_key:
                baseline = 0.0
            elif start_key:
                baseline = _pnl_at_or_before(
                    symbol_details, symbol, _previous_date_key(start_key), lower_bound=buy_key
                )
            else:
                baseline = None
            if baseline is not None:
                closed_window_changes.append(exit_pnl - baseline)
            else:
                missing_closed_window_baseline_count += 1
            exit_return = _position_return_on_date(
                symbol_details, symbol, exit_key, exit_pnl
            )
            closed_descriptions.append(
                f"exit={exit_key[:4]}-{exit_key[4:6]}-{exit_key[6:8]}, "
                f"final_PNL={_fmt_number(exit_pnl)}, "
                f"trade_return={_fmt_pct(exit_return)}"
            )

        trade_log_available = bool(symbol_trades.attrs.get("source_available", True))
        symbol_history_available = bool(not symbol_trades.empty or not symbol_details.empty)
        full_realized_pnl = (
            sum(realized_values)
            if realized_values
            else (
                None
                if close_events or not symbol_history_available or not trade_log_available
                else 0.0
            )
        )
        closed_window_change = (
            sum(closed_window_changes)
            if closed_window_changes
            else (
                None
                if close_events or not symbol_history_available or not trade_log_available
                else 0.0
            )
        )
        window_parts = [
            value
            for value in (current_window_change, closed_window_change)
            if value is not None
        ]
        window_change = sum(window_parts) if window_parts else None
        summary.append(
            {
                "symbol": symbol,
                "current": current is not None,
                "current_pnl": current_pnl,
                "current_ratio": current_ratio,
                "open_date": current.get("OPEN DATE", "unknown") if current is not None else "n/a",
                "current_window_change": current_window_change,
                "closed_count": len(close_events),
                "realized_pnl": full_realized_pnl,
                "closed_window_change": closed_window_change,
                "window_change": window_change,
                "closed_details": closed_descriptions,
                "missing_exit_pnl_count": missing_exit_pnl_count,
                "missing_closed_window_baseline_count": missing_closed_window_baseline_count,
                "missing_current_window_baseline": missing_current_window_baseline,
                "lifetime_realized_pnl": lifetime_pnl.get("realized_pnl"),
                "lifetime_pnl": lifetime_pnl.get("lifetime_pnl"),
                "lifetime_missing_exit_pnl_count": lifetime_pnl.get(
                    "missing_exit_pnl_count", 0
                ),
            }
        )

    summary.sort(
        key=lambda item: (
            item["window_change"] is None,
            -(item["window_change"] or 0),
            item["symbol"],
        )
    )
    items_to_show = (
        summary[:1]
        if selected_symbol
        else summary[: _context_limit(top_n, len(summary))]
    )
    for item in items_to_show:
        current_text = (
            f"current_holding=yes, OPEN_DATE={item['open_date']}, "
            f"current_holding_PNL={_fmt_number(item['current_pnl'])}, "
            f"current_holding_return_since_OPEN_DATE={_fmt_pct(item['current_ratio'])}, "
            f"current_holding_window_PNL_movement={_fmt_number(item['current_window_change'])}"
            if item["current"]
            else "current_holding=none"
        )
        closed_text = (
            f"historical_closed_holdings_exited_in_window={item['closed_count']}, "
            f"historical_holding_realized_PNL={_fmt_number(item['realized_pnl'])}, "
            f"historical_closed_holding_window_PNL_movement={_fmt_number(item['closed_window_change'])}"
        )
        lifetime_text = (
            f"lifetime_realized_PNL_all_history={_fmt_number(item['lifetime_realized_pnl'])}, "
            f"lifetime_realized_plus_current_unrealized_PNL={_fmt_number(item['lifetime_pnl'])}"
        )
        lines.append(
            f"- {item['symbol']} | {current_text} | {closed_text} | {lifetime_text} | "
            f"combined_current_and_historical_window_PNL_movement={_fmt_number(item['window_change'])}"
        )
        if item["lifetime_missing_exit_pnl_count"]:
            lines.append(
                f"  - Lifetime PNL is incomplete: {item['lifetime_missing_exit_pnl_count']} sell event(s) "
                "have no matching final position-detail PNL. The realized figure is only the verified partial sum."
            )
        if item["missing_exit_pnl_count"]:
            lines.append(
                f"  - Incomplete: {item['missing_exit_pnl_count']} sell event(s) in the window "
                "had no position-detail PNL record on the exit date."
            )
        if item["missing_current_window_baseline"] or item["missing_closed_window_baseline_count"]:
            lines.append(
                "  - Window PNL movement is incomplete because a pre-window PNL baseline "
                "was unavailable for one or more open/closed positions."
            )
        if item["closed_details"]:
            lines.extend(f"  - {detail}" for detail in item["closed_details"])
    return "\n".join(lines)


def _planned_strategy_context(
    market,
    page,
    active_holdings,
    trade_date,
    plan,
    selected_symbol="",
    is_backtest=False,
    backtest_symbols=None,
    base_snapshot_loaded=False,
    *,
    backtest_logs=None,
):
    """Load requested strategy snapshots/ledgers based on the validated plan."""
    requested = set(plan.get("data_sources", []))
    wants_snapshot = "holdings_snapshot" in requested
    wants_history = "strategy_history" in requested
    if not wants_snapshot and not wants_history:
        return ""

    contexts = []
    prefixes = _strategy_prefixes(plan, market, page, is_backtest)
    active_prefix = _strategy_prefixes(
        {"strategy_sources": ["active_page"]}, market, page, is_backtest
    )[0]
    active_symbols = (
        set(backtest_symbols or [])
        if is_backtest
        else set(
            active_holdings.get("SYMBOL", pd.Series(dtype=str))
            .astype(str)
            .str.strip()
            .str.upper()
        )
    )
    for prefix in prefixes:
        is_backtest_source = prefix == f"{market}_backtest"
        log_dir = backtest_logs if is_backtest_source else None
        needs_current_snapshot = wants_snapshot or (
            plan.get("operation") == "position_pnl"
            and "holdings_snapshot" in requested
        )
        if is_backtest_source and needs_current_snapshot:
            current_positions, _, _ = _load_backtest_logs(
                market,
                backtest_symbols if is_backtest and backtest_symbols else None,
                cutoff_date=trade_date,
                log_dir=log_dir,
            )
        elif not needs_current_snapshot:
            current_positions = pd.DataFrame()
        elif prefix == active_prefix and not is_backtest:
            current_positions = (
                active_holdings.copy()
                if not active_holdings.empty
                else _load_holdings(prefix)
            )
        else:
            current_positions = _load_holdings(prefix)

        if wants_snapshot and not (
            prefix == active_prefix
            and base_snapshot_loaded
        ):
            if current_positions.empty:
                contexts.append(
                    f"Requested current snapshot: data/{prefix}_stockdetail.csv has no rows."
                    if not is_backtest_source
                    else f"Requested current snapshot: {prefix}_position_logs.csv has no open positions."
                )
            else:
                frame = current_positions.copy()
                if (
                    plan.get("symbol_scope") == "selected_symbol"
                    and selected_symbol
                    and "SYMBOL" in frame
                ):
                    frame = frame[
                        frame["SYMBOL"].astype(str).str.strip().str.upper()
                        .eq(selected_symbol.upper())
                    ]
                elif plan.get("symbol_scope") == "active_universe" and "SYMBOL" in frame:
                    frame = frame[
                        frame["SYMBOL"].astype(str).str.strip().str.upper().isin(active_symbols)
                    ]
                source_name = (
                    f"{prefix}_position_logs.csv"
                    if is_backtest_source
                    else f"data/{prefix}_stockdetail.csv"
                )
                contexts.append(f"Requested current snapshot source: {source_name}.")
                if frame.empty:
                    contexts.append(
                        f"{selected_symbol} is not present in the {prefix} current snapshot."
                    )
                else:
                    contexts.append("Requested snapshot rows:")
                    for _, row in frame.iterrows():
                        contexts.append(
                            f"- {row.get('SYMBOL', '')} | name={row.get('NAME', '')} "
                            f"| industry={row.get('IND', '')} "
                            f"| OPEN_DATE={row.get('OPEN DATE', 'unknown')} "
                            f"| PNL={_fmt_number(row.get('PNL'))} "
                            f"| PNL_RATIO={_fmt_pct(row.get('PNL RATIO'))} "
                            f"| STRATEGY={row.get('STRATEGY', '')}"
                        )

        if not wants_history:
            continue
        if plan.get("operation") == "position_pnl":
            pnl_symbol = (
                selected_symbol
                if plan.get("symbol_scope") == "selected_symbol"
                else ""
            )
            contexts.append(
                _position_pnl_history_context(
                    market,
                    prefix,
                    current_positions,
                    trade_date,
                    plan,
                    selected_symbol=pnl_symbol,
                    top_n=plan.get("top_n"),
                    query="",
                    universe_symbols=(
                        sorted(active_symbols)
                        if plan.get("symbol_scope") == "active_universe"
                        else None
                    ),
                    log_dir=log_dir,
                )
            )
            continue

        if plan.get("symbol_scope") == "selected_symbol" and selected_symbol:
            symbols = [selected_symbol.upper()]
        elif plan.get("symbol_scope") == "active_universe":
            symbols = sorted(active_symbols)
        else:
            symbols = None
        trades, details = _load_strategy_history(
            market, prefix, symbols=symbols, cutoff_date=trade_date, log_dir=log_dir
        )
        source = "the selected backtest run" if log_dir is not None else f"{market}stockinfo"
        source_label = f"{source}: {prefix}_trade_logs.csv + {prefix}_position_detail.csv"
        if not trades.attrs.get("source_available", False) and details.empty:
            contexts.append(f"Requested strategy history source is unavailable: {source_label}.")
            continue

        start_key = _pnl_window_start(plan, trade_date, details, market=market)
        if start_key is None:
            start_key = "00000000"
        cutoff_key = _date_key(trade_date)
        if not trades.empty:
            trades = trades[
                trades["date_key"].ge(start_key)
                & trades["date_key"].le(cutoff_key)
            ].copy()
        if not details.empty:
            details = details[
                details["date_key"].ge(start_key)
                & details["date_key"].le(cutoff_key)
            ].copy()

        contexts.extend(
            [
                f"Requested strategy history source: {source_label}.",
                f"Window: {start_key} through {cutoff_key}; events and daily position rows below are filtered by this plan window.",
                f"Loaded event rows={len(trades)}, daily position-detail rows={len(details)}.",
            ]
        )
        if trades.empty:
            contexts.append("No trade events were recorded for the requested symbols/window.")
        else:
            grouped = trades.groupby("SYMBOL", dropna=True)
            contexts.append("Trade-event summary by symbol (BUY/SELL rows, first/last dates):")
            for symbol, rows in grouped:
                event_types = rows["type"].astype(str).str.lower()
                buys = int(event_types.eq("buy").sum())
                sells = int(event_types.eq("sell").sum())
                contexts.append(
                    f"- {symbol} | BUY={buys} | SELL={sells} "
                    f"| first={rows['date_key'].min()} | last={rows['date_key'].max()}"
                )
        if not details.empty:
            contexts.append("Position-detail PNL range by symbol:")
            for symbol, rows in details.groupby("SYMBOL", dropna=True):
                pnls = pd.to_numeric(rows["pnl"], errors="coerce").dropna()
                contexts.append(
                    f"- {symbol} | rows={len(rows)} | first={rows['date_key'].min()} "
                    f"| last={rows['date_key'].max()} | first_PNL="
                    f"{_fmt_number(pnls.iloc[0]) if not pnls.empty else 'unavailable'} "
                    f"| last_PNL={_fmt_number(pnls.iloc[-1]) if not pnls.empty else 'unavailable'}"
                )
    return "\n".join(contexts)


def _previous_date_key(date_key):
    if not date_key or len(date_key) != 8:
        return ""
    try:
        return (datetime.strptime(date_key, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    except ValueError:
        return ""


def _window_label(plan):
    kind = plan["window_type"]
    if kind == "year_to_date":
        return "year to date"
    if kind == "since_open_date":
        return "since OPEN DATE"
    if kind == "calendar_days":
        return f"{plan['window_value']} calendar days"
    return f"{plan['window_value']} trading sessions"


def _industry_return_scope(query, is_backtest):
    """Detect whether an industry-return ranking is explicitly portfolio-scoped."""
    query = str(query or "")
    if is_backtest and re.search(
        r"回测.{0,8}(?:列表|股票池|symbol\s*list|symbols)|(?:列表|股票池).{0,8}回测",
        query,
        re.I,
    ):
        return "backtest_universe"
    if re.search(
        r"(?:当前|本页|组合)?\s*持仓.{0,8}(?:行业|板块)"
        r"|industr(?:y|ies).{0,12}(?:in|within)\s+(?:my\s+)?(?:current\s+)?holdings",
        query,
        re.I,
    ):
        return "holdings"
    return "market"


def _requests_selected_industry_peers(query, selected_symbol):
    return bool(
        selected_symbol
        and re.search(
            r"所属行业|同一行业|同行业|同业|行业成分股|行业内",
            str(query or ""),
            re.I,
        )
        and re.search(
            r"股票|个股|成分股|走势|表现|强于|对比|比较|peer",
            str(query or ""),
            re.I,
        )
    )


def _configured_peer_research_limit():
    configured = get_llm_feature_settings("custom_query").get(
        "peer_research_limit", 10
    )
    try:
        value = int(configured)
    except (TypeError, ValueError):
        value = 10
    return max(1, min(value, 50))


def _selected_industry_peer_context(
    selected_symbol,
    industry_map,
    returns,
    latest,
    plan,
    market,
    trade_date,
    top_n=None,
    research_limit=10,
):
    """Provide local peer returns and a bounded list for web-based fundamental research."""
    if not selected_symbol:
        return []
    selected_key = str(selected_symbol).strip().upper()
    selected_mapping = industry_map[industry_map["symbol"].eq(selected_key)]
    if selected_mapping.empty:
        return [
            f"Selected symbol {selected_key} has no industry mapping in industry.csv; "
            "peer comparison cannot be scoped reliably."
        ]

    industry = str(selected_mapping.iloc[0]["industry"]).strip()
    members = industry_map[industry_map["industry"].eq(industry)].copy()
    peer_rows = members.merge(returns, on="symbol", how="left").merge(
        latest, on="symbol", how="left"
    )
    complete_mask = peer_rows["window_complete"].eq(True).fillna(False)
    peer_rows["_complete_window"] = complete_mask
    peer_rows["_comparison_return"] = peer_rows["return_pct"].where(
        complete_mask, peer_rows["partial_return_pct"]
    )
    peer_rows.sort_values(
        ["_complete_window", "_comparison_return"],
        ascending=[False, False],
        na_position="last",
        inplace=True,
    )
    complete_rows = peer_rows[complete_mask].copy()
    selected_rows = complete_rows[complete_rows["symbol"].eq(selected_key)]
    selected_return = (
        float(selected_rows.iloc[0]["return_pct"])
        if not selected_rows.empty and pd.notna(selected_rows.iloc[0]["return_pct"])
        else None
    )
    selected_snapshot = peer_rows[peer_rows["symbol"].eq(selected_key)]
    selected_snapshot = selected_snapshot.iloc[0] if not selected_snapshot.empty else None
    peer_candidates = complete_rows[~complete_rows["symbol"].eq(selected_key)].copy()
    peer_candidates.sort_values("return_pct", ascending=False, inplace=True)
    eligible_count = len(peer_candidates)
    candidate_limit = top_n if top_n is not None else research_limit
    candidates = peer_candidates.head(candidate_limit)
    complete_count = len(complete_rows)
    incomplete_count = len(peer_rows) - complete_count
    label = _window_label(plan)
    lines = [
        f"Selected-symbol industry peer comparison: {selected_key} → {industry}; "
        f"current industry.csv membership={len(members)} symbols; "
        f"complete adjusted-K-line windows={complete_count}/{len(members)}; "
        f"partial or unavailable windows={incomplete_count}; "
        f"complete-window peers excluding selected stock={eligible_count}.",
        f"Peer data files: {market}stockinfo/industry.csv for current membership; "
        f"{market}stockinfo/stock_*.csv for daily bars; "
        f"{market}stockinfo/{market}_stock_actions_history.csv for corporate-action adjustment; "
        f"{market}stockinfo/stock_{trade_date}.csv for latest close, PE, and total_value.",
        f"Peer price-return basis: front-adjusted daily close return over {label}, ending at the report date. "
        "For a session window, return = latest adjusted close / adjusted close at the baseline − 1; "
        "the baseline is the close immediately before the requested window. Rows marked partial do not cover "
        "the full requested window and must not be ranked as complete returns.",
        "Available local fundamental/valuation fields from the latest stock snapshot are PE and market capitalization. "
        "PE is a valuation measure, not a complete assessment of earnings growth or business quality; "
        "verify those with dated financial disclosures or other cited sources.",
        f"Selected stock complete-window adjusted return: "
        f"{_fmt_pct(selected_return) if selected_return is not None else 'unavailable'}.",
        (
            f"Selected stock latest snapshot: {selected_snapshot.get('name', '')} "
            f"| close={_fmt_number(selected_snapshot.get('close'))} "
            f"| PE={_fmt_number(selected_snapshot.get('pe'))} "
            f"| market_cap={_fmt_number(selected_snapshot.get('total_value'))}."
            if selected_snapshot is not None
            else "Selected stock latest snapshot fields are unavailable."
        ),
    ]
    lines.append(
        "Local screen: all mapped members were calculated; complete-window peers are ranked by adjusted return, "
        "and the selected symbol is excluded. Do not prefilter peers based on whether they beat the selected stock; "
        "compare that condition in the answer."
    )
    limit_label = "explicit user-requested TOP_N" if top_n is not None else "configured default"
    lines.append(
        f"Fundamental web-research candidates: {len(candidates)}/{eligible_count}; "
        f"limit={candidate_limit} ({limit_label}). All mapped members were included in local K-line calculations, "
        "but only the listed candidates are supplied for web-based fundamental verification."
    )
    if selected_return is None:
        lines.append(
            "The selected stock has no complete requested-window return, so peer returns cannot be compared "
            "against it reliably; the listed peer candidates are still ranked against each other."
        )
    if eligible_count > len(candidates):
        lines.append(
            f"{eligible_count - len(candidates)} additional eligible peers were not sent for web research; "
            "do not draw fundamental conclusions about them."
        )
    lines.append("Bounded peer candidates for fundamental verification:")
    for rank, (_, row) in enumerate(candidates.iterrows(), start=1):
        lines.append(
            f"- #{rank} {row['symbol']} {row.get('name', '')} "
            f"| adjusted_return={_fmt_pct(row.get('return_pct'))} "
            f"| coverage=complete | window_start={row.get('window_start_date', 'n/a')} "
            f"| sessions={row.get('observed_sessions', 'n/a')} "
            f"| latest_close={_fmt_number(row.get('close'))} "
            f"| PE={_fmt_number(row.get('pe'))} "
            f"| latest_market_cap={_fmt_number(row.get('total_value'))}"
        )
    return lines


def _window_start(plan, trade_date, open_dates=None):
    kind = plan["window_type"]
    if kind == "year_to_date":
        return f"{trade_date[:4]}0101"
    if kind == "calendar_days":
        end = datetime.strptime(_date_key(trade_date), "%Y%m%d")
        return (end - timedelta(days=plan["window_value"])).strftime("%Y%m%d")
    if kind == "since_open_date":
        dates = [_date_key(value) for value in (open_dates or {}).values()]
        dates = [value for value in dates if len(value) == 8]
        return min(dates) if dates else _date_key(trade_date)
    return None


def _load_returns(market, symbols, trade_date, plan, open_dates=None):
    columns = [
        "symbol",
        "return_pct",
        "partial_return_pct",
        "daily_return_pct",
        "window_complete",
        "window_start_date",
        "requested_start_date",
        "observed_sessions",
    ]
    if not symbols:
        return pd.DataFrame(columns=columns)

    window_type = plan["window_type"]
    window_value = plan["window_value"]
    current_date_key = _date_key(trade_date)
    ticker = TickerInfo(trade_date, market)
    if window_type == "sessions":
        bars = ticker.get_history_data_fqt(
            target_symbols=list(dict.fromkeys(symbols)),
            lookback_sessions=window_value + 2,
        )
        requested_start = None
    else:
        requested_start = _window_start(plan, trade_date, open_dates)
        bars = ticker.get_history_data_fqt(
            target_symbols=list(dict.fromkeys(symbols)),
            start_date=requested_start,
        )
    if bars.empty:
        return pd.DataFrame(columns=columns)

    bars["symbol"] = bars["symbol"].astype(str).str.strip()
    bars["close"] = pd.to_numeric(bars["close"], errors="coerce")
    bars["_date_key"] = bars["date"].map(_date_key)
    bars = bars.dropna(subset=["close"]).sort_values(["symbol", "_date_key"])
    rows = []
    for symbol, group in bars.groupby("symbol", sort=False):
        closes = group["close"].tolist()
        date_keys = group["_date_key"].tolist()
        if not closes or closes[-1] <= 0:
            continue
        latest_close = closes[-1]
        daily_return = (
            latest_close / closes[-2] - 1
            if len(closes) > 1 and closes[-2] > 0
            else None
        )
        requested_start_key = requested_start
        baseline_index = None

        if window_type == "sessions":
            complete = (
                len(closes) >= window_value + 1
                and date_keys[-1] == current_date_key
            )
            baseline_index = -window_value - 1 if complete else 0
            if len(closes) >= window_value + 1 and date_keys[-1] != current_date_key:
                baseline_index = -window_value - 1
            requested_start_key = date_keys[baseline_index]
            observed_sessions = max(0, len(closes) - 1)
        elif window_type == "since_open_date":
            requested_start_key = _date_key((open_dates or {}).get(symbol))
            eligible = [i for i, date in enumerate(date_keys) if date >= requested_start_key]
            if not requested_start_key or not eligible:
                continue
            baseline_index = eligible[0]
            complete = date_keys[-1] == current_date_key
            observed_sessions = len(closes) - baseline_index - 1
        else:
            before_start = [i for i, date in enumerate(date_keys) if date < requested_start]
            after_start = [i for i, date in enumerate(date_keys) if date >= requested_start]
            if not after_start:
                continue
            # The previous close is the baseline for non-trading calendar boundaries.
            complete = bool(before_start) and date_keys[-1] == current_date_key
            baseline_index = before_start[-1] if before_start else after_start[0]
            observed_sessions = max(0, len(closes) - baseline_index - 1)

        base_close = closes[baseline_index]
        if base_close <= 0:
            continue
        available_return = latest_close / base_close - 1
        rows.append(
            {
                "symbol": symbol,
                "return_pct": available_return if complete else None,
                "partial_return_pct": available_return,
                "daily_return_pct": daily_return,
                "window_complete": complete,
                "window_start_date": date_keys[baseline_index],
                "requested_start_date": requested_start_key,
                "observed_sessions": observed_sessions,
            }
        )
    return pd.DataFrame(rows, columns=columns)


def _fmt_pct(value):
    number = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
    return "n/a" if pd.isna(number) else f"{number:+.2%}"


def _fmt_number(value):
    number = pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
    return "n/a" if pd.isna(number) else f"{number:,.2f}"


def _context_limit(top_n, total):
    """Use every available row unless the user explicitly requested a count."""
    return total if top_n is None else min(top_n, total)


def _metric_windows():
    """Read the live windows used to build portfolio snapshots."""
    try:
        chart_window = max(
            180,
            int(ToolKit.get_config("chart_display.chart_time_range", default=120)),
        )
    except (TypeError, ValueError):
        chart_window = 180
    try:
        risk_window = max(
            1,
            int(ToolKit.get_config("backtest_settings.window_metrics.risk_window", default=20)),
        )
    except (TypeError, ValueError):
        risk_window = 20
    return chart_window, risk_window, _short_term_window_sessions()


def _canonical_metric_context(market, page, trade_date):
    """Add YAML-defined metric semantics to every custom-query request."""
    config_path = FINANCE_ROOT / "conf" / "market_report" / "analysis.yaml"
    try:
        analysis = load_metric_analysis()
    except (OSError, ValueError):
        analysis = {}
    definitions = format_metric_definitions(analysis)
    chart_window, risk_window, short_window = _metric_windows()
    prefix = page if page != "backtest" else f"{market}_backtest"
    rolling_year = trading_days_per_year(analysis)
    return "\n".join(
        part
        for part in (
            f"Canonical metric definitions from {config_path.name} (also used by Market Report):\n{definitions}" if definitions else "",
            f"Resolved settings as of {trade_date}: stockdetail statistics={chart_window} trading sessions (max(180, chart_time_range)); risk indicators={risk_window} trading sessions; main-strategy fixed industry rank={short_window * 2} sessions; rolling year={rolling_year} trading sessions.",
            f"Active page data prefix: {prefix}. Keep current snapshot PNL, historical realized/unrealized PNL, period PNL movement, and adjusted-K-line price return separate.",
        )
        if part
    )


def _snapshot_metrics_text(row, chart_window, risk_window):
    return (
        f"snapshot_statistics_window={chart_window} sessions"
        f" | win_rate={_fmt_pct(row.get('WIN RATE'))}"
        f" | window_total_pnl_ratio={_fmt_pct(row.get('TOTAL PNL RATIO'))}"
        f" | transaction_records={_fmt_number(row.get('AVG TRANS'))}"
        f" | average_holding_days={_fmt_number(row.get('AVG DAYS'))}"
        f" | sortino_risk_window_{risk_window}={_fmt_number(row.get('SORTINO RATIO'))}"
        f" | max_drawdown_risk_window_{risk_window}={_fmt_pct(row.get('MAX DD'))}"
        f" | strategy_switches_since_open={_fmt_number(row.get('STRATEGY CNT'))}"
    )


def _holdings_context(
    prefix, market, holdings, trade_date, plan, top_n, selected_symbol, query=""
):
    if holdings.empty:
        return f"No current holdings snapshot is available for {prefix}_stockdetail.csv."

    open_dates = (
        dict(zip(holdings["SYMBOL"], holdings["OPEN DATE"]))
        if "OPEN DATE" in holdings
        else {}
    )
    returns = _load_returns(
        market, holdings["SYMBOL"].tolist(), trade_date, plan, open_dates
    )
    merged = holdings.merge(returns, left_on="SYMBOL", right_on="symbol", how="left")
    merged = merged.sort_values("return_pct", ascending=False, na_position="last")
    label = _window_label(plan)
    chart_window, risk_window, _ = _metric_windows()

    lines = [
        f"Source: data/{prefix}_stockdetail.csv (current holdings snapshot; {len(holdings)} symbols).",
        f"Price metric: corporate-action-adjusted K-line return for {label}, as of {trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}.",
        "Ranking uses historical adjusted closes, never the snapshot PNL. OPEN DATE is shown to distinguish the current holding tenure from the requested security-price window.",
        f"Snapshot statistics use {chart_window} sessions; SORTINO RATIO and MAX DD use the {risk_window}-session Risk Window. STRATEGY CNT is strategy-switch count since OPEN DATE, not current active-strategy count.",
    ]
    if re.search(r"行业|板块|industr(?:y|ies)|sector", str(query or ""), re.I):
        lines.extend(["", _page_industry_rank_context(prefix, holdings, market=market)])
    complete = merged[merged["window_complete"].eq(True)]
    complete_limit = _context_limit(top_n, len(complete))
    lines.append(
        f"Top {complete_limit} holdings with complete history:"
        if top_n is not None
        else f"All {len(complete)} holdings with complete history:"
    )
    for _, row in complete.head(complete_limit).iterrows():
        open_key = _date_key(row.get("OPEN DATE"))
        requested_start = _date_key(row.get("requested_start_date"))
        position_covers_window = (
            "yes" if open_key and requested_start and open_key <= requested_start else "no"
        )
        lines.append(
            "- {symbol} | {name} | industry={industry} | return={ret} | "
            "latest_session_return={daily} | OPEN_DATE={open_date} | "
            "position_covers_full_window={covers} | window_start={start} | sessions={sessions} | {metrics}".format(
                symbol=row.get("SYMBOL", ""),
                name=row.get("NAME", ""),
                industry=row.get("IND", ""),
                ret=_fmt_pct(row.get("return_pct")),
                daily=_fmt_pct(row.get("daily_return_pct")),
                open_date=row.get("OPEN DATE", "unknown"),
                covers=position_covers_window,
                start=row.get("window_start_date", "unknown"),
                sessions=row.get("observed_sessions", "n/a"),
                metrics=_snapshot_metrics_text(row, chart_window, risk_window),
            )
        )
    incomplete_rows = merged[~merged["window_complete"].eq(True)]
    incomplete = incomplete_rows.head(_context_limit(top_n, len(incomplete_rows)))
    if not incomplete.empty:
        lines.append("Incomplete window/latest-date coverage (partial return shown, excluded from the ranking):")
        for _, row in incomplete.iterrows():
            lines.append(
                f"- {row.get('SYMBOL', '')} | OPEN_DATE={row.get('OPEN DATE', 'unknown')} "
                f"| available_return={_fmt_pct(row.get('partial_return_pct'))} "
                f"| available_sessions={row.get('observed_sessions', 0)} "
                f"| {_snapshot_metrics_text(row, chart_window, risk_window)}"
            )

    if selected_symbol:
        selected = merged[merged["SYMBOL"].str.upper() == selected_symbol.upper()]
        if not selected.empty:
            row = selected.iloc[0]
            lines.append(
                f"Selected table symbol {selected_symbol}: {row.get('NAME', '')}, "
                f"industry={row.get('IND', '')}, {label} return={_fmt_pct(row.get('return_pct'))}, "
                f"OPEN_DATE={row.get('OPEN DATE', 'unknown')}; "
                f"{_snapshot_metrics_text(row, chart_window, risk_window)}."
            )
    return "\n".join(lines)


def _backtest_context(
    market, universe, trade_date, plan, top_n, selected_symbol, query, requested_date, *, log_dir=None
):
    """Calculate price performance only within the selected backtest symbol list."""
    if universe.empty:
        return "The backtest page has no valid symbols in its selected symbol list."

    symbols = universe["SYMBOL"].tolist()
    positions, trades, details = _load_backtest_logs(
        market,
        symbols,
        cutoff_date=trade_date,
        include_details=bool(selected_symbol),
        log_dir=log_dir,
    )
    open_dates = (
        dict(zip(positions["SYMBOL"], positions["OPEN DATE"]))
        if "OPEN DATE" in positions
        else {}
    )
    label = _window_label(plan)
    requested_key = _date_key(requested_date)
    requested_label = (
        f"{requested_key[:4]}-{requested_key[4:6]}-{requested_key[6:]}"
        if requested_key
        else f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}"
    )
    lines = [
        f"Source: the Backtest page's selected symbol list ({len(symbols)} symbols; market={market.upper()}).",
        f"Requested backtest date: {requested_label}; local daily snapshot cutoff used: {trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}. Requested return window: {label}.",
        "The backtest log files provide open-position PNL/OPEN DATE, daily position metrics, and buy/sell events.",
        "The selected input list, current open positions, and historical trade events are separate datasets. Do not infer that every input symbol is currently held.",
    ]
    position_query = bool(
        re.search(r"持仓|当前持有|在仓|open position|currently held|current holdings", query, re.I)
    )
    rank_positions = plan["window_type"] == "since_open_date" or position_query
    ranking_symbols = positions["SYMBOL"].tolist() if rank_positions else symbols
    ranking_universe = universe[universe["SYMBOL"].isin(ranking_symbols)].copy()
    returns = _load_returns(market, ranking_symbols, trade_date, plan, open_dates)
    merged = ranking_universe.merge(
        returns, left_on="SYMBOL", right_on="symbol", how="left"
    )
    merged = merged.sort_values("return_pct", ascending=False, na_position="last")
    complete = merged[merged["window_complete"].eq(True)]
    scope_description = (
        "open backtest positions"
        if rank_positions
        else "selected backtest symbol universe"
    )
    complete_limit = _context_limit(top_n, len(complete))
    lines.append(
        f"Top {complete_limit} {scope_description} with complete price history:"
        if top_n is not None
        else f"All {len(complete)} {scope_description} with complete price history:"
    )
    for _, row in complete.head(complete_limit).iterrows():
        position = positions[positions["SYMBOL"] == row["SYMBOL"]]
        position = position.iloc[0] if not position.empty else None
        position_text = (
            f" | current_position_PNL={_fmt_number(position.get('PNL'))} "
            f"| current_position_PNL_RATIO={_fmt_pct(position.get('PNL RATIO'))} "
            f"| OPEN_DATE={position.get('OPEN DATE', 'unknown')}"
            if position is not None
            else " | not currently an open backtest position"
        )
        lines.append(
            f"- {row['SYMBOL']} | {row.get('NAME', '')} | industry={row.get('IND', '')} "
            f"| return={_fmt_pct(row.get('return_pct'))} "
            f"| latest_session_return={_fmt_pct(row.get('daily_return_pct'))} "
            f"| window_start={row.get('window_start_date', 'unknown')} "
            f"| sessions={row.get('observed_sessions', 'n/a')}{position_text}"
        )

    incomplete_rows = merged[~merged["window_complete"].eq(True)]
    incomplete = incomplete_rows.head(_context_limit(top_n, len(incomplete_rows)))
    if not incomplete.empty:
        lines.append("Symbols excluded from the complete-window ranking due to missing date coverage:")
        for _, row in incomplete.iterrows():
            lines.append(
                f"- {row['SYMBOL']} | partial_return={_fmt_pct(row.get('partial_return_pct'))} "
                f"| available_sessions={row.get('observed_sessions', 0)}"
            )

    lines.append(f"Current open backtest positions: {len(positions)} symbols.")
    position_limit = len(positions) if top_n is None else max(top_n, 10)
    for _, row in positions.head(position_limit).iterrows():
        lines.append(
            f"- {row.get('SYMBOL', '')} | OPEN_DATE={row.get('OPEN DATE', 'unknown')} "
            f"| PNL={_fmt_number(row.get('PNL'))} | PNL_RATIO={_fmt_pct(row.get('PNL RATIO'))} "
            f"| industry={row.get('IND', '')}"
        )

    if not trades.empty:
        trades = trades.sort_values("date", ascending=False)
        lines.append("Most recent backtest trade events within the selected universe:")
        for _, row in trades.head(10).iterrows():
            lines.append(
                f"- {row.get('date', '')} | {row.get('SYMBOL', '')} | {row.get('type', '')} "
                f"| price={_fmt_number(pd.to_numeric(row.get('price'), errors='coerce'))} "
                f"| volume={_fmt_number(pd.to_numeric(row.get('volume'), errors='coerce'))} "
                f"| strategy={row.get('strategy', '')}"
            )

    if selected_symbol:
        selected = universe[
            universe["SYMBOL"].str.upper() == selected_symbol.upper()
        ].copy()
        if not selected.empty:
            selected_returns = _load_returns(
                market, [selected_symbol.upper()], trade_date, plan, open_dates
            )
            selected = selected.merge(
                selected_returns,
                left_on="SYMBOL",
                right_on="symbol",
                how="left",
            )
            row = selected.iloc[0]
            lines.append(
                f"Selected table symbol {selected_symbol}: {row.get('NAME', '')}, "
                f"industry={row.get('IND', '')}, {label} return={_fmt_pct(row.get('return_pct'))}; "
                f"input-universe member=yes."
            )
            position = positions[positions["SYMBOL"] == selected_symbol.upper()]
            if not position.empty:
                position = position.iloc[0]
                lines.append(
                    f"Selected symbol open-position data: OPEN_DATE={position.get('OPEN DATE', 'unknown')}, "
                    f"PNL={_fmt_number(position.get('PNL'))}, "
                    f"PNL_RATIO={_fmt_pct(position.get('PNL RATIO'))}."
                )
            if not details.empty:
                selected_details = details[
                    details["SYMBOL"].eq(selected_symbol.upper())
                ].sort_values("date_key")
                if not selected_details.empty:
                    lines.append(
                        f"Selected symbol backtest position-detail history: {len(selected_details)} daily records, "
                        f"{selected_details.iloc[0]['date_key']} through {selected_details.iloc[-1]['date_key']}."
                    )
                    lines.append("Latest position-detail records:")
                    for _, detail in selected_details.tail(5).iterrows():
                        lines.append(
                            f"- {detail.get('date', '')} | recorded_daily_PNL={_fmt_number(detail.get('pnl'))} "
                            f"| daily_return={_fmt_pct(detail.get('daily_return'))} "
                            f"| Sortino={_fmt_number(detail.get('sortino_ratio'))} "
                            f"| max_drawdown={_fmt_pct(detail.get('max_drawdown'))} "
                            f"| strategy={detail.get('strategy', '')} "
                            f"| valid={detail.get('is_valid', '')}"
                        )
    return "\n".join(lines)


def _industry_context(
    market,
    prefix,
    holdings,
    trade_date,
    plan,
    top_n,
    is_backtest=False,
    backtest_symbols=None,
    query="",
    selected_symbol="",
):
    industry_path = FINANCE_ROOT / f"{market}stockinfo" / "industry.csv"
    if not industry_path.exists():
        return f"Industry mapping is unavailable: {industry_path.name}."
    industry_map = pd.read_csv(
        industry_path,
        usecols=["symbol", "industry"],
        dtype={"symbol": str, "industry": str},
    ).dropna(subset=["symbol", "industry"])
    industry_map["symbol"] = industry_map["symbol"].str.strip().str.upper()
    industry_map["industry"] = industry_map["industry"].str.strip()
    industry_map = industry_map.drop_duplicates("symbol", keep="last")

    peer_comparison_requested = _requests_selected_industry_peers(
        query, selected_symbol
    )
    if peer_comparison_requested:
        selected_key = str(selected_symbol).strip().upper()
        selected_mapping = industry_map[industry_map["symbol"].eq(selected_key)]
        if selected_mapping.empty:
            return (
                f"Selected symbol {selected_key} has no industry mapping in industry.csv; "
                "peer comparison cannot be scoped reliably."
            )
        selected_industry = str(selected_mapping.iloc[0]["industry"]).strip()
        ranked_industries = industry_map[
            industry_map["industry"].eq(selected_industry)
        ].copy()
        scope_label = f"the selected stock's mapped industry ({selected_industry})"
    else:
        return_scope = _industry_return_scope(query, is_backtest)
        if return_scope == "holdings":
            scope_symbols = set(
                holdings.get("SYMBOL", pd.Series(dtype=str)).astype(str).str.upper()
            )
            scope_label = "the current page's open holdings"
        elif return_scope == "backtest_universe":
            scope_symbols = set(backtest_symbols or [])
            scope_label = "the selected backtest input symbol list"
        else:
            scope_symbols = None
            scope_label = f"the full mapped {market.upper()} market universe"

        ranked_industries = industry_map
        if scope_symbols is not None:
            ranked_industries = industry_map[
                industry_map["symbol"].isin(scope_symbols)
            ].copy()
        if ranked_industries.empty:
            return f"No symbols in {scope_label} have an industry mapping."

    all_returns = _load_returns(
        market, ranked_industries["symbol"].tolist(), trade_date, plan
    )
    if all_returns.empty:
        return f"No adjusted price history is available for {scope_label}."
    returns = all_returns[all_returns["window_complete"].eq(True)].copy()
    latest_path = FINANCE_ROOT / f"{market}stockinfo" / f"stock_{trade_date}.csv"
    latest = pd.read_csv(
        latest_path,
        usecols=["symbol", "name", "close", "total_value", "pe"],
        dtype={"symbol": str, "name": str},
    )
    latest["symbol"] = latest["symbol"].str.strip().str.upper()
    for column in ("close", "total_value", "pe"):
        latest[column] = pd.to_numeric(latest[column], errors="coerce")
    latest = latest.drop_duplicates("symbol", keep="last")
    latest = latest[latest["symbol"].isin(set(ranked_industries["symbol"]))].copy()
    peer_context = _selected_industry_peer_context(
        selected_symbol,
        industry_map,
        all_returns,
        latest,
        plan,
        market,
        trade_date,
        top_n=top_n,
        research_limit=_configured_peer_research_limit(),
    ) if peer_comparison_requested else []
    if peer_comparison_requested:
        return "\n".join(peer_context)

    # Unmapped names and symbols without recent K-lines/capitalization are excluded.
    ranked = (
        ranked_industries.merge(returns, on="symbol", how="inner")
        .merge(latest, on="symbol", how="inner")
    )
    ranked["total_value"] = pd.to_numeric(ranked["total_value"], errors="coerce")
    ranked = ranked[ranked["total_value"].gt(0)].copy()
    if ranked.empty:
        if peer_context:
            peer_context.append(
                f"Industry aggregate ranking is unavailable: no symbols in {scope_label} "
                "have both a complete return window and positive latest market capitalization."
            )
            return "\n".join(peer_context)
        return f"No symbols in {scope_label} have a complete return window and positive latest market capitalization."
    ranked["weighted_return"] = ranked["return_pct"] * ranked["total_value"]
    summary = (
        ranked.groupby("industry", as_index=False)
        .agg(
            weighted_return=("weighted_return", "sum"),
            industry_market_cap=("total_value", "sum"),
            symbols_with_data=("symbol", "nunique"),
        )
    )
    summary["industry_return_pct"] = (
        summary["weighted_return"] / summary["industry_market_cap"]
    )
    summary = (
        summary.sort_values("industry_return_pct", ascending=False)
        .reset_index(drop=True)
    )
    summary["rank"] = summary.index + 1

    held_rows = holdings.copy()
    for column in ("PNL", "PNL RATIO"):
        if column not in held_rows:
            held_rows[column] = pd.NA
        held_rows[column] = pd.to_numeric(held_rows[column], errors="coerce")
    held_industries = held_rows.merge(
        industry_map, left_on="SYMBOL", right_on="symbol", how="inner"
    )
    has_backtest_positions = is_backtest and held_industries["PNL"].notna().any()
    if is_backtest and not has_backtest_positions:
        held_rank = (
            held_industries.groupby("industry", as_index=False)
            .agg(held_symbols=("SYMBOL", "nunique"))
            .sort_values("held_symbols", ascending=False)
            .reset_index(drop=True)
        )
    else:
        held_rank = (
            held_industries.groupby("industry", as_index=False)
            .agg(
                holding_pnl=("PNL", "sum"),
                avg_holding_pnl_ratio=("PNL RATIO", "mean"),
                held_symbols=("SYMBOL", "nunique"),
            )
            .sort_values("holding_pnl", ascending=False)
            .reset_index(drop=True)
        )
    held_rank["holding_rank"] = held_rank.index + 1

    backtest_universe_rank = pd.DataFrame()
    backtest_universe_set = set(backtest_symbols or [])
    if is_backtest and backtest_universe_set:
        backtest_universe_rank = (
            industry_map[industry_map["symbol"].isin(backtest_universe_set)]
            .groupby("industry", as_index=False)
            .agg(selected_symbols=("symbol", "nunique"))
            .sort_values("selected_symbols", ascending=False)
            .reset_index(drop=True)
        )
        backtest_universe_rank["universe_rank"] = backtest_universe_rank.index + 1

    label = _window_label(plan)
    holdings_source = (
        "the Backtest page's selected symbol list"
        if is_backtest
        else f"data/{prefix}_stockdetail.csv"
    )
    industry_rank_description = (
        "Separate metric: backtest open-position industry rank here uses summed position PNL only; "
        "selected input-universe membership is ranked by symbol count. Neither is a price-return rank."
        if is_backtest
        else "Separate metric: current holdings industry rank here uses summed snapshot PNL only; "
        "it is neither the stored IND fixed-window rank nor the K-line price-return rank above."
    )
    lines = [
        f"Sources: {market}stockinfo/industry.csv, adjusted daily K-lines, latest stock_{trade_date}.csv, and {holdings_source}.",
        f"Industry return window: {label}, ending {trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}. Unmapped symbols, incomplete windows, and missing/non-positive market caps are excluded.",
        f"Industry return ranking scope: {scope_label}.",
        "Cap-weighted industry return = sum(symbol adjusted-close return x latest total_value market cap) / sum(latest total_value market cap), within the stated ranking scope. `total_value` is the latest daily file's market-cap field.",
        industry_rank_description,
        (
            f"Top {_context_limit(top_n, len(summary))} industries by cap-weighted return within {scope_label}:"
            if top_n is not None
            else f"All {len(summary)} industries by cap-weighted return within {scope_label}:"
        ),
    ]
    for _, row in summary.head(_context_limit(top_n, len(summary))).iterrows():
        lines.append(
            f"- #{row['rank']} {row['industry']} | return={_fmt_pct(row['industry_return_pct'])} "
            f"| mapped symbols with data={row['symbols_with_data']} "
            f"| latest market cap sum={_fmt_number(row['industry_market_cap'])}"
        )

    lines.extend(peer_context)

    if not summary.empty:
        leader = summary.iloc[0]
        leader_industry = leader["industry"]
        held_leader = held_rank[held_rank["industry"] == leader_industry]
        if held_leader.empty:
            lines.append(
                f"Leading industry {leader_industry} has no mapped symbols in the current {'backtest open-position snapshot' if is_backtest else 'holdings snapshot'}."
            )
        else:
            row = held_leader.iloc[0]
            if is_backtest and not has_backtest_positions:
                lines.append(
                    f"Selected backtest input-universe rank for {leader_industry}: #{row['holding_rank']} "
                    f"by selected symbol count; {row['held_symbols']} symbols in the list."
                )
            else:
                lines.append(
                    f"Separate {'backtest open-position' if is_backtest else 'current holdings'} PNL rank for {leader_industry}: #{row['holding_rank']} "
                    f"by summed snapshot PNL {_fmt_number(row['holding_pnl'])}; "
                    f"{row['held_symbols']} held symbols; mean PNL ratio={_fmt_pct(row['avg_holding_pnl_ratio'])}."
                )
            leader_held = held_industries[held_industries["industry"] == leader_industry]
            if is_backtest and not has_backtest_positions:
                lines.append(
                    "Selected backtest input symbols in the leading industry: "
                    + ", ".join(leader_held["SYMBOL"].astype(str))
                )
            elif is_backtest:
                lines.append(
                    "Open backtest positions in the leading industry: "
                    + ", ".join(
                        f"{row['SYMBOL']} (PNL={_fmt_number(row['PNL'])}, "
                        f"PNL_RATIO={_fmt_pct(row['PNL RATIO'])}, OPEN_DATE={row.get('OPEN DATE', 'unknown')})"
                        for _, row in leader_held.iterrows()
                    )
                )
            else:
                lines.append(
                    "Held symbols in the leading industry: "
                    + ", ".join(
                        f"{row['SYMBOL']} (PNL={_fmt_number(row['PNL'])}, "
                        f"PNL_RATIO={_fmt_pct(row['PNL RATIO'])})"
                        for _, row in leader_held.iterrows()
                    )
                )

        contributors = ranked[ranked["industry"] == leader_industry].copy()
        cap_sum = float(leader["industry_market_cap"])
        contributors["weighted_contribution_pct"] = (
            contributors["weighted_return"] / cap_sum
        )
        contributors.sort_values(
            "weighted_contribution_pct", ascending=False, inplace=True
        )
        lines.append(f"Top 3 stock contributors to {leader_industry}:")
        held_lookup = held_industries.set_index("SYMBOL", drop=False)
        for _, row in contributors.head(3).iterrows():
            symbol = row["symbol"]
            holding = held_lookup.loc[symbol] if symbol in held_lookup.index else None
            if isinstance(holding, pd.DataFrame):
                holding = holding.iloc[0]
            if is_backtest:
                in_universe = symbol in backtest_universe_set
                if holding is not None:
                    holding_text = (
                        f"IN selected backtest input list; open-position PNL={_fmt_number(holding.get('PNL'))}, "
                        f"PNL_RATIO={_fmt_pct(holding.get('PNL RATIO'))}, OPEN_DATE={holding.get('OPEN DATE', 'unknown')}"
                    )
                elif in_universe:
                    holding_text = "IN selected backtest input list, but NOT currently an open position"
                else:
                    holding_text = "NOT in selected backtest input list"
            else:
                holding_text = (
                    f"IN current holdings, PNL={_fmt_number(holding['PNL'])}, "
                    f"PNL_RATIO={_fmt_pct(holding['PNL RATIO'])}, OPEN_DATE={holding.get('OPEN DATE', 'unknown')}"
                    if holding is not None
                    else "NOT in current holdings snapshot"
                )
            lines.append(
                f"- {symbol} {row.get('name', '')} | return={_fmt_pct(row['return_pct'])} "
                f"| weighted contribution={_fmt_pct(row['weighted_contribution_pct'])} "
                f"| latest close={_fmt_number(row.get('close'))} "
                f"| PE={_fmt_number(row.get('pe'))} "
                f"| latest market cap={_fmt_number(row.get('total_value'))} | {holding_text}"
            )

        if not held_rank.empty:
            if is_backtest:
                if has_backtest_positions:
                    lines.append("Separate backtest open-position snapshot-PNL ranking, not a price-return rank (top 10):")
                    for _, row in held_rank.head(10).iterrows():
                        lines.append(
                            f"- #{row['holding_rank']} {row['industry']} | summed PNL={_fmt_number(row['holding_pnl'])} "
                            f"| symbols={row['held_symbols']} | mean PNL ratio={_fmt_pct(row['avg_holding_pnl_ratio'])}"
                        )
                else:
                    lines.append("Separate selected backtest input-universe membership by symbol count (top 10):")
                    for _, row in held_rank.head(10).iterrows():
                        lines.append(
                            f"- #{row['holding_rank']} {row['industry']} | selected symbols={row['held_symbols']}"
                        )
            else:
                lines.append("Separate current holdings snapshot-PNL ranking, not a price-return rank (top 10):")
                for _, row in held_rank.head(10).iterrows():
                    lines.append(
                        f"- #{row['holding_rank']} {row['industry']} | summed PNL={_fmt_number(row['holding_pnl'])} "
                        f"| symbols={row['held_symbols']} | mean PNL ratio={_fmt_pct(row['avg_holding_pnl_ratio'])}"
                    )
    if is_backtest and not backtest_universe_rank.empty:
        lines.append("Backtest input-universe industry membership (top 10):")
        for _, row in backtest_universe_rank.head(10).iterrows():
            lines.append(
                f"- #{row['universe_rank']} {row['industry']} | selected symbols={row['selected_symbols']}"
            )
    return "\n".join(lines)


def _requested_window_plans(query, base_plan):
    """Return one plan per explicitly requested time window, preserving TOP N."""
    query = str(query or "")
    rolling_year_sessions = trading_days_per_year()
    windows = []
    pattern = re.compile(
        r"(?P<count>\d+)\s*(?:个)?\s*"
        r"(?P<unit>交易日|交易天|sessions?|calendar\s+days?|天|日|days?|个月|月|年|months?|years?)",
        re.I,
    )
    for match in pattern.finditer(query):
        count = int(match.group("count"))
        unit = match.group("unit").lower().strip()
        if unit.startswith(("交易", "session")):
            window_type, window_value = "sessions", count
        elif unit.startswith(("年", "year")):
            window_type, window_value = "sessions", count * rolling_year_sessions
        elif unit.startswith("month") or unit in {"月", "个月"}:
            if count == 12:
                window_type, window_value = "sessions", rolling_year_sessions
            else:
                window_type, window_value = "calendar_days", count * 30
        else:
            window_type, window_value = "calendar_days", count
        max_value = 3650 if window_type == "calendar_days" else 5000
        windows.append((window_type, min(max_value, max(1, window_value))))

    special_windows = (
        (r"今年以来|年初至今|本年以来|year.to.date|\bYTD\b", "year_to_date", 0),
        (r"近半年|最近半年|过去半年|last six months|past six months", "sessions", max(1, rolling_year_sessions // 2)),
        (r"近[一1]年|过去[一1]年|last year|past year|one year", "sessions", rolling_year_sessions),
        (r"近一个月|最近一个月|过去一个月|last month|past month", "calendar_days", 30),
    )
    for expression, window_type, window_value in special_windows:
        if re.search(expression, query, re.I):
            windows.append((window_type, window_value))

    # The dashboard's industry IND field uses the configured 2x short-term window.
    # Interpret a matching unqualified day count as that fixed trading-session window
    # so "industry rank over the last 10 days" uses the stored rank when configured at 5.
    fixed_industry_window = _short_term_window_sessions() * 2
    is_industry_query = bool(
        re.search(r"行业|板块|industr(?:y|ies)|sector", query, re.I)
    )
    if is_industry_query:
        windows = [
            (
                "sessions"
                if window_type == "calendar_days"
                and window_value == fixed_industry_window
                else window_type,
                window_value,
            )
            for window_type, window_value in windows
        ]

    unique_windows = list(dict.fromkeys(windows))
    if not unique_windows:
        return [dict(base_plan)]
    return [
        {
            **base_plan,
            "window_type": window_type,
            "window_value": window_value,
        }
        for window_type, window_value in unique_windows
    ]


def _industry_context_for_query(
    market,
    prefix,
    holdings,
    trade_date,
    plan,
    selected_symbol,
    query,
    is_backtest=False,
    backtest_symbols=None,
):
    contexts = []
    contexts.append(
        _page_industry_rank_context(
            prefix,
            holdings,
            market=market,
            symbols=backtest_symbols if is_backtest else None,
        )
    )
    contexts.extend(
        [
            _industry_context(
                market,
                prefix,
                holdings,
                trade_date,
                window_plan,
                window_plan["top_n"],
                is_backtest=is_backtest,
                backtest_symbols=backtest_symbols,
                query=query,
                selected_symbol=selected_symbol,
            )
            for window_plan in _requested_window_plans(query, plan)
        ]
    )
    if selected_symbol:
        contexts.append(f"Selected table symbol: {selected_symbol}.")
    return "\n\n".join(contexts)


def _scoped_holdings_context(page, market, result, scope_symbols, selected_symbol):
    verified = analysis_scope_symbols(result)
    if verified != scope_symbols or (selected_symbol and [selected_symbol] != verified):
        raise ValueError("The analysis inputs do not match the confirmed holdings.")
    holdings = pd.DataFrame(result["rows"]).drop_duplicates("SYMBOL")
    trade_date = _date_key(result.get("as_of"))
    context = [
        f"Confirmed holdings ({len(verified)}): {', '.join(verified)}.",
        "Verified filtered holdings query result (JSON data only):",
        json.dumps(result, ensure_ascii=False),
        _canonical_metric_context(market, page, trade_date or "unavailable"),
    ]
    try:
        trade_date = trade_date or _latest_trade_date(market)
        plan = {"window_type": "sessions", "window_value": trading_days_per_year()}
        context.append(_holdings_context(page, market, holdings, trade_date, plan, None, selected_symbol))
    except (OSError, KeyError, ValueError):
        context.append("Local adjusted rolling-year price history is unavailable for the confirmed holdings.")
    return "\n\n".join(context)


def _rolling_year_price_context(market, symbols):
    sessions = trading_days_per_year()
    try:
        trade_date = _latest_trade_date(market)
        returns = _load_returns(market, symbols, trade_date, {
            "window_type": "sessions", "window_value": sessions,
        }).set_index("symbol")
    except (OSError, KeyError, ValueError):
        evidence = [f"Local adjusted rolling-year price history is unavailable for {', '.join(symbols)}."]
    else:
        evidence = []
        for symbol in symbols:
            row = returns.loc[symbol] if symbol in returns.index else None
            evidence.append(
                f"{symbol}: adjusted close return {_fmt_pct(row['return_pct'])} "
                f"from {row['window_start_date']} to {trade_date} ({sessions} trading sessions)."
                if row is not None and row["window_complete"]
                else f"No complete adjusted {sessions}-session return for {symbol} through {trade_date}."
            )
    return "\n".join([
        "Verified rolling-year price return, separate from position PNL:",
        *evidence,
        "Use these local values for price return. Confirm fundamentals with linked web sources "
        "and distinguish web estimates from local figures.",
    ])


def run_custom_query(
    query,
    page,
    selected_symbol="",
    query_context=None,
    on_text_delta=None,
    on_progress=None,
    on_thinking_delta=None,
    on_reasoning_summary_delta=None,
):
    """Plan a local query, retrieve only approved datasets, then ask the LLM to explain."""
    query_context = query_context if isinstance(query_context, dict) else {}
    is_backtest = query_context.get("kind") == "backtest"
    market = (
        query_context.get("market")
        if is_backtest
        else _PAGE_MARKETS.get(str(page or "").lower())
    )
    if market not in {"cn", "us"}:
        market = None
    if not market:
        raise ValueError(f"Custom local queries are not enabled for page {page!r}")

    page_key = str(page or "").lower()
    if is_backtest:
        active_strategy = "backtest"
        page_description = (
            "The active page has a completed backtest run and its selected symbol list. "
            "Use that list for active-run questions."
        )
    else:
        active_strategy = "dynamic" if page_key.endswith("_dynamic") else "main"
        page_description = f"The active page is the {market.upper()} {active_strategy} strategy page."
    page_context = (
        f"{page_description} market={market.upper()}; selected_symbol="
        f"{selected_symbol or 'not specified'}; default_strategy={active_strategy}. "
        "The active page fixes the market and selected symbol, but is not a boundary on local data access. "
        "A question may request main, dynamic, or backtest records from any page. "
        f"Resolve main/dynamic snapshots to data/{market}_stockdetail.csv or "
        f"data/{market}_dynamic_stockdetail.csv; their historical ledgers are "
        f"{market}stockinfo/{{prefix}}_position_detail.csv and {{prefix}}_trade_logs.csv. "
        "When a backtest run is selected, use its own position and trade logs. "
        f"Industry membership has one current source only: {market}stockinfo/industry.csv; "
        "do not use historical industry snapshots. "
        f"Canonical rolling year = {trading_days_per_year()} trading sessions."
    )

    def report_planning_event(message):
        on_progress(f"Query planner · {message}")

    planning_reasoning_seen = False

    def report_planning_reasoning(delta):
        nonlocal planning_reasoning_seen
        if not planning_reasoning_seen:
            planning_reasoning_seen = True
            delta = f"**Query planner**\n\n{delta}"
        on_thinking_delta(delta)

    def report_answer_reasoning(delta):
        nonlocal planning_reasoning_seen
        if planning_reasoning_seen:
            planning_reasoning_seen = False
            delta = f"\n\n**Answer model**\n\n{delta}"
        on_thinking_delta(delta)

    def planning_summary(delta):
        on_reasoning_summary_delta("planner", delta)

    def answer_summary(delta):
        on_reasoning_summary_delta("answer", delta)

    def answer(context):
        final_prompt = load_llm_prompt(
            "custom_query",
            query=query,
            page_context=page_context,
            data_context=context,
            selected_symbol=selected_symbol or "not specified",
        )
        if on_progress:
            on_progress("Answer model · Starting analysis…")

        def report_answer_event(message):
            on_progress(f"Answer model · {message}")

        return request_llm(
            get_llm_settings("custom_query"),
            final_prompt,
            on_text_delta=on_text_delta,
            on_progress=report_answer_event if on_progress else None,
            on_thinking_delta=report_answer_reasoning if on_thinking_delta else None,
            on_reasoning_summary_delta=answer_summary if on_reasoning_summary_delta else None,
        )

    symbols = query_context.get("confirmed_symbols")
    if symbols is not None:
        if on_progress:
            on_progress("Loading evidence for the confirmed instruments…")
        page_context = (
            f"Confirmed instruments ({len(symbols)}) in market {market.upper()}: {', '.join(symbols)}. "
            "This list is the entire analysis and research scope, including when a preset refers to all holdings."
        )
        try:
            names, _ = FileInfo.latest_instruments(market)
        except (OSError, ValueError):
            names = {}
        directory = "\n".join(f"- {symbol}: {names.get(symbol) or 'name unavailable'}" for symbol in symbols)
        return answer(
            f"Confirmed instrument directory:\n{directory}\n\n"
            + _rolling_year_price_context(market, symbols)
        )

    scope_symbols = query_context.get("scope_symbols")
    if scope_symbols is not None:
        if on_progress:
            on_progress("Loading evidence for the confirmed holdings…")
        page_context = (
            f"The active page is the {market.upper()} {active_strategy} strategy page. "
            f"Confirmed holdings: {', '.join(scope_symbols)}."
        )
        return answer(_scoped_holdings_context(
            page_key, market, query_context["strategy_query"], scope_symbols, selected_symbol,
        ))

    try:
        planner_prompt = load_llm_prompt(
            "custom_query_plan", query=query, page_context=page_context
        )
        raw_plan = request_llm(
            get_llm_settings("custom_query_plan"),
            planner_prompt,
            on_progress=report_planning_event if on_progress else None,
            on_thinking_delta=report_planning_reasoning if on_thinking_delta else None,
            on_reasoning_summary_delta=planning_summary if on_reasoning_summary_delta else None,
        )
        plan = _parse_plan(
            raw_plan,
            query,
            active_page=active_strategy,
            selected_symbol=selected_symbol,
        )
    except Exception:
        plan = _fallback_plan(
            query,
            active_page=active_strategy,
            selected_symbol=selected_symbol,
        )
        if on_progress:
            on_progress("Query planner · Using the fallback query plan.")

    if on_progress:
        on_progress("Loading local data for the analysis…")
    data_context = ""
    active_holdings = pd.DataFrame()
    backtest_symbols = None
    base_snapshot_loaded = False
    trade_date = "unavailable"
    try:
        backtest_logs = None
        if is_backtest and (run_id := query_context.get("run_id")) is not None:
            from finance.dashreport.backtest_tasks import backtest_log_dir

            backtest_logs = backtest_log_dir(run_id)
            if not backtest_logs.is_dir():
                raise ValueError("This run has no saved task-specific logs. Rerun the backtest to retrieve its logs.")
        trade_date = _latest_trade_date(
            market, query_context.get("date") if is_backtest else None
        )
        if plan.get("symbol_scope") == "active_universe":
            if is_backtest:
                backtest_symbols = _parse_backtest_symbols(
                    query_context.get("symbols")
                )
                if not backtest_symbols:
                    raise ValueError(
                        "The Backtest page's selected symbol list is empty"
                    )
                active_holdings = _load_backtest_universe(
                    market, backtest_symbols, trade_date
                )
            else:
                active_holdings = _load_holdings(page)

        if plan["operation"] == "dividend_yield":
            if {"corporate_actions", "market_history"}.issubset(plan["data_sources"]):
                data_context = _dividend_yield_context(
                    market, trade_date, selected_symbol, query
                )
            else:
                data_context = (
                    "The plan did not request both corporate_actions and market_history, "
                    "so the canonical local dividend yield was not computed."
                )
        elif plan["operation"] == "industry_membership_difference":
            if {"industry_map", "strategy_history"}.issubset(plan["data_sources"]):
                strategy_prefixes = _strategy_prefixes(
                    plan, market, page, is_backtest
                )
                data_context = _industry_membership_difference_context(
                    market,
                    selected_symbol,
                    trade_date,
                    plan,
                    strategy_prefixes,
                    backtest_logs=backtest_logs,
                )
            else:
                data_context = (
                    "The plan did not request both industry_map and strategy_history, "
                    "so the industry membership difference was not computed."
                )
        elif plan["scope"] in {"holdings", "industries"}:
            if is_backtest:
                backtest_symbols = _parse_backtest_symbols(query_context.get("symbols"))
                if not backtest_symbols:
                    raise ValueError("The Backtest page's selected symbol list is empty")
                active_holdings = _load_backtest_universe(
                    market, backtest_symbols, trade_date
                )
                base_snapshot_loaded = True
                if plan["scope"] == "holdings":
                    scoped_universe = active_holdings
                    if (
                        plan.get("symbol_scope") == "selected_symbol"
                        and selected_symbol
                    ):
                        scoped_universe = active_holdings[
                            active_holdings["SYMBOL"].astype(str).str.strip().str.upper()
                            .eq(selected_symbol.upper())
                        ]
                    data_context = _backtest_context(
                        market,
                        scoped_universe,
                        trade_date,
                        plan,
                        plan["top_n"],
                        selected_symbol,
                        query,
                        query_context.get("date"),
                        log_dir=backtest_logs,
                    )
                else:
                    positions, _, _ = _load_backtest_logs(
                        market, backtest_symbols, cutoff_date=trade_date, log_dir=backtest_logs
                    )
                    data_context = _industry_context_for_query(
                        market,
                        "backtest",
                        positions,
                        trade_date,
                        plan,
                        selected_symbol,
                        query,
                        is_backtest=True,
                        backtest_symbols=backtest_symbols,
                    )
            else:
                active_holdings = _load_holdings(page)
                base_snapshot_loaded = True
                if plan["scope"] == "holdings":
                    scoped_holdings = active_holdings
                    if (
                        plan.get("symbol_scope") == "selected_symbol"
                        and selected_symbol
                    ):
                        scoped_holdings = active_holdings[
                            active_holdings["SYMBOL"].astype(str).str.strip().str.upper()
                            .eq(selected_symbol.upper())
                        ]
                    data_context = _holdings_context(
                        page,
                        market,
                        scoped_holdings,
                        trade_date,
                        plan,
                        plan["top_n"],
                        selected_symbol,
                        query,
                    )
                else:
                    data_context = _industry_context_for_query(
                        market,
                        page,
                        active_holdings,
                        trade_date,
                        plan,
                        selected_symbol,
                        query,
                    )
        else:
            data_context = "The plan requested no active-page holdings or industry summary."

        if (
            plan["operation"] == "position_pnl"
            and not {"holdings_snapshot", "strategy_history"}.issubset(
                plan["data_sources"]
            )
        ):
            missing_sources = sorted(
                {"holdings_snapshot", "strategy_history"}
                - set(plan["data_sources"])
            )
            data_context += (
                "\n\nPosition-PNL calculation was not run because the query plan did not "
                f"request required source(s): {', '.join(missing_sources)}."
            )
            strategy_data_plan = {**plan, "data_sources": []}
        elif plan["operation"] == "industry_membership_difference":
            strategy_data_plan = {
                **plan,
                "data_sources": [
                    source
                    for source in plan["data_sources"]
                    if source != "strategy_history"
                ],
            }
        else:
            strategy_data_plan = plan
        if strategy_data_plan["data_sources"]:
            requested_context = _planned_strategy_context(
                market,
                page,
                active_holdings,
                trade_date,
                strategy_data_plan,
                selected_symbol=selected_symbol,
                is_backtest=is_backtest,
                backtest_symbols=backtest_symbols,
                base_snapshot_loaded=base_snapshot_loaded,
                backtest_logs=backtest_logs,
            )
            if requested_context:
                data_context = f"{data_context}\n\n{requested_context}".strip()

        if plan["scope"] == "none" and "market_history" in plan["data_sources"]:
            symbols = (
                [selected_symbol.upper()]
                if selected_symbol
                else active_holdings.get("SYMBOL", pd.Series(dtype=str)).tolist()
            )
            returns = _load_returns(market, symbols, trade_date, plan)
            if not returns.empty:
                data_context += (
                    "\n\nRequested adjusted market-history returns:\n"
                    + "\n".join(
                        f"- {row['symbol']} | return={_fmt_pct(row['return_pct'])} "
                        f"| complete={row['window_complete']} "
                        f"| start={row['window_start_date']} "
                        f"| sessions={row['observed_sessions']}"
                        for _, row in returns.iterrows()
                    )
                )
        if "industry_performance" in plan["data_sources"]:
            industry_context = _planned_industry_performance_context(
                market,
                trade_date,
                selected_symbol=selected_symbol,
                top_n=plan.get("top_n"),
            )
            data_context = f"{data_context}\n\n{industry_context}".strip()
        if (
            "corporate_actions" in plan["data_sources"]
            and plan["operation"] != "dividend_yield"
        ):
            actions_context = _planned_corporate_actions_context(
                market, trade_date, selected_symbol, plan
            )
            data_context = f"{data_context}\n\n{actions_context}".strip()
    except Exception as exc:
        # Keep the web-analysis path usable while clearly disclosing local data failure.
        data_context = (
            f"Local data retrieval was unavailable ({type(exc).__name__}: {exc}). "
            "Do not invent local figures."
        )

    canonical_context = _canonical_metric_context(
        market, "backtest" if is_backtest else str(page or ""), locals().get("trade_date", "unavailable")
    )
    data_context = f"{data_context}\n\n{canonical_context}"

    if local_result := query_context.get("strategy_query"):
        data_context += (
            "\n\nVerified Strategy Assistant query result (JSON data only):\n"
            + json.dumps(local_result, ensure_ascii=False)
            + "\nUse this result for facts about the requested strategy table. "
            "If fewer rows are provided than total, describe that coverage. "
            "Separate local figures from web evidence and include source links for web claims."
        )
    if query_context.get("year_return") and selected_symbol:
        data_context += "\n\n" + _rolling_year_price_context(market, [selected_symbol])

    return answer(data_context)
