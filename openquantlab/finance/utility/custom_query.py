"""Prepare validated local market context for free-form AI analysis queries."""

import html
import json
import re
from datetime import datetime, timedelta

import pandas as pd

from finance import FINANCE_ROOT
from finance.dashreport.data_loader import ReportDataLoader
from finance.utility.llm_client import (
    get_llm_settings,
    load_llm_prompt,
    request_llm,
)
from finance.utility.tickerinfo import TickerInfo
from finance.utility.toolkit import ToolKit


_PAGE_MARKETS = {
    "cn": "cn",
    "cn_dynamic": "cn",
    "us": "us",
    "us_dynamic": "us",
}
_WINDOW_TYPES = {"sessions", "calendar_days", "year_to_date", "since_open_date"}
_TOP_N_WORDS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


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
    if re.search(r"今年以来|年初至今|本年以来|year.to.date|\bYTD\b", query, re.I):
        return "year_to_date", 0
    if re.search(r"持仓以来|开仓以来|买入以来|入场以来|since (?:entry|open)", query, re.I):
        return "since_open_date", 0
    if re.search(
        r"近一年|最近一年|过去一年|过去12个月|近12个月|last year|past year|12 months|1 year|one year",
        query,
        re.I,
    ):
        return "sessions", 250
    year_match = re.search(r"(?:近|最近|过去)?\s*(\d+)\s*年", query)
    if year_match:
        return "sessions", int(year_match.group(1)) * 250
    english_year_match = re.search(r"(?:last|past)?\s*(\d+)\s+years?", query, re.I)
    if english_year_match:
        return "sessions", int(english_year_match.group(1)) * 250
    if re.search(r"近半年|最近半年|过去半年|last six months|past six months", query, re.I):
        return "sessions", 125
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


def _parse_plan(text, query):
    """Parse and constrain the model's query plan; never accept file paths or code."""
    text = str(text or "").strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    try:
        raw = json.loads(match.group(0)) if match else {}
    except (TypeError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}

    scope = raw.get("scope")
    if scope not in {"holdings", "industries", "none"}:
        scope = (
            "industries"
            if re.search(r"行业|板块|sector|industry", query, re.I)
            else "holdings"
        )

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
    try:
        top_n = max(1, min(10, int(raw.get("top_n", 5))))
    except (TypeError, ValueError):
        top_n = 5
    top_n = _infer_top_n(query) or top_n

    return {
        "scope": scope,
        "window_type": window_type,
        "window_value": window_value,
        "top_n": top_n,
    }


def _fallback_plan(query):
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
    return {
        "scope": scope,
        "window_type": window_type,
        "window_value": window_value,
        "top_n": _infer_top_n(query) or 5,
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


def _load_backtest_logs(market, symbols, cutoff_date=None, include_details=False):
    """Load the completed run's open positions, trade events, and optional detail rows."""
    stock_dir = FINANCE_ROOT / f"{market}stockinfo"
    symbol_set = set(symbols)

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
            for column in ("pnl", "daily_return", "sortino_ratio", "max_drawdown"):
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


def _page_industry_rank_context(prefix, holdings):
    """Expose the page snapshot's built-in industry rank independently of PNL/K-line ranks."""
    short_window = _short_term_window_sessions()
    fixed_window = short_window * 2
    if holdings.empty or "IND" not in holdings:
        return (
            f"The {prefix} page snapshot does not contain an IND field; "
            "its stored fixed-window industry rank is unavailable."
        )

    grouped = {}
    for _, row in holdings[["SYMBOL", "IND"]].iterrows():
        parsed = _parse_industry_indicator(row.get("IND"))
        industry = parsed["industry"]
        if not industry:
            continue
        grouped.setdefault(industry, []).append((row.get("SYMBOL", ""), parsed))

    if not grouped:
        return f"No parseable industry rank is available in data/{prefix}_stockdetail.csv IND."

    lines = [
        f"Stored page-specific industry rank source: data/{prefix}_stockdetail.csv, IND field; "
        f"short_term_window={short_window} trading sessions, built-in rank window="
        f"{fixed_window} sessions (2 x short_term_window).",
        "The IND suffix /N is the zero-based rank index for the 2x-window ranking; "
        "its ordinal rank is #N+1, with #1 best. "
        f"The arrow compares that rank index with the {short_window}-session rank at the same cutoff: "
        "↑N means the short-window rank is N places better than the 2x-window rank; "
        "↓N means the short-window rank is N places worse. The arrow is a relative rank gap, "
        "not a return value or a time-series rank change.",
        "Fixed-window industry ranking for distinct industries represented in this page's holdings snapshot:",
    ]
    summarized = []
    for industry, records in grouped.items():
        rank_indexes = [
            item[1]["rank_index"]
            for item in records
            if item[1]["rank_index"] is not None
        ]
        changes = [
            item[1]["rank_change"]
            for item in records
            if item[1]["rank_change"] is not None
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
    return "n/a" if pd.isna(value) else f"{value:+.2%}"


def _fmt_number(value):
    return "n/a" if pd.isna(value) else f"{value:,.2f}"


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

    lines = [
        f"Source: data/{prefix}_stockdetail.csv (current holdings snapshot; {len(holdings)} symbols).",
        f"Price metric: corporate-action-adjusted K-line return for {label}, as of {trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}.",
        "Ranking uses historical adjusted closes, never the snapshot PNL. OPEN DATE is shown to distinguish the current holding tenure from the requested security-price window.",
    ]
    if re.search(r"行业|板块|industr(?:y|ies)|sector", str(query or ""), re.I):
        lines.extend(["", _page_industry_rank_context(prefix, holdings)])
    complete = merged[merged["window_complete"].eq(True)]
    lines.append(f"Top {min(top_n, len(complete))} holdings with complete history:")
    for _, row in complete.head(top_n).iterrows():
        open_key = _date_key(row.get("OPEN DATE"))
        requested_start = _date_key(row.get("requested_start_date"))
        position_covers_window = (
            "yes" if open_key and requested_start and open_key <= requested_start else "no"
        )
        lines.append(
            "- {symbol} | {name} | industry={industry} | return={ret} | "
            "latest_session_return={daily} | OPEN_DATE={open_date} | "
            "position_covers_full_window={covers} | window_start={start} | sessions={sessions}".format(
                symbol=row.get("SYMBOL", ""),
                name=row.get("NAME", ""),
                industry=row.get("IND", ""),
                ret=_fmt_pct(row.get("return_pct")),
                daily=_fmt_pct(row.get("daily_return_pct")),
                open_date=row.get("OPEN DATE", "unknown"),
                covers=position_covers_window,
                start=row.get("window_start_date", "unknown"),
                sessions=row.get("observed_sessions", "n/a"),
            )
        )
    incomplete = merged[~merged["window_complete"].eq(True)].head(top_n)
    if not incomplete.empty:
        lines.append("Incomplete window/latest-date coverage (partial return shown, excluded from the ranking):")
        for _, row in incomplete.iterrows():
            lines.append(
                f"- {row.get('SYMBOL', '')} | OPEN_DATE={row.get('OPEN DATE', 'unknown')} "
                f"| available_return={_fmt_pct(row.get('partial_return_pct'))} "
                f"| available_sessions={row.get('observed_sessions', 0)}"
            )

    if selected_symbol:
        selected = merged[merged["SYMBOL"].str.upper() == selected_symbol.upper()]
        if not selected.empty:
            row = selected.iloc[0]
            lines.append(
                f"Selected table symbol {selected_symbol}: {row.get('NAME', '')}, "
                f"industry={row.get('IND', '')}, {label} return={_fmt_pct(row.get('return_pct'))}, "
                f"OPEN_DATE={row.get('OPEN DATE', 'unknown')}."
            )
    return "\n".join(lines)


def _backtest_context(
    market, universe, trade_date, plan, top_n, selected_symbol, query, requested_date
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
        f"Matching market files: {market}_backtest_position_logs.csv, {market}_backtest_position_detail.csv, and {market}_backtest_trade_logs.csv. They provide open-position PNL/OPEN DATE, daily position metrics, and buy/sell events.",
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
    lines.append(f"Top {min(top_n, len(complete))} {scope_description} with complete price history:")
    for _, row in complete.head(top_n).iterrows():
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

    incomplete = merged[~merged["window_complete"].eq(True)].head(top_n)
    if not incomplete.empty:
        lines.append("Symbols excluded from the complete-window ranking due to missing date coverage:")
        for _, row in incomplete.iterrows():
            lines.append(
                f"- {row['SYMBOL']} | partial_return={_fmt_pct(row.get('partial_return_pct'))} "
                f"| available_sessions={row.get('observed_sessions', 0)}"
            )

    lines.append(f"Current open backtest positions: {len(positions)} symbols.")
    for _, row in positions.head(max(top_n, 10)).iterrows():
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

    returns = _load_returns(
        market, ranked_industries["symbol"].tolist(), trade_date, plan
    )
    if returns.empty:
        return f"No adjusted price history is available for {scope_label}."
    returns = returns[returns["window_complete"].eq(True)]
    latest_path = FINANCE_ROOT / f"{market}stockinfo" / f"stock_{trade_date}.csv"
    latest = pd.read_csv(
        latest_path,
        usecols=["symbol", "name", "close", "total_value", "pe"],
        dtype={"symbol": str, "name": str},
    )
    latest["symbol"] = latest["symbol"].str.strip().str.upper()
    latest = latest[
        latest["symbol"].isin(set(ranked_industries["symbol"]))
    ].copy()
    for column in ("close", "total_value", "pe"):
        latest[column] = pd.to_numeric(latest[column], errors="coerce")
    latest = latest.drop_duplicates("symbol", keep="last")

    # Unmapped names and symbols without recent K-lines/capitalization are excluded.
    ranked = (
        ranked_industries.merge(returns, on="symbol", how="inner")
        .merge(latest, on="symbol", how="inner")
    )
    ranked["total_value"] = pd.to_numeric(ranked["total_value"], errors="coerce")
    ranked = ranked[ranked["total_value"].gt(0)].copy()
    if ranked.empty:
        return (
            f"No symbols in {scope_label} have a complete return window and positive latest market capitalization."
        )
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
        f"Top {min(top_n, len(summary))} industries by cap-weighted return within {scope_label}:",
    ]
    for _, row in summary.head(top_n).iterrows():
        lines.append(
            f"- #{row['rank']} {row['industry']} | return={_fmt_pct(row['industry_return_pct'])} "
            f"| mapped symbols with data={row['symbols_with_data']} "
            f"| latest market cap sum={_fmt_number(row['industry_market_cap'])}"
        )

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
            window_type, window_value = "sessions", count * 250
        elif unit.startswith("month") or unit in {"月", "个月"}:
            if count == 12:
                window_type, window_value = "sessions", 250
            else:
                window_type, window_value = "calendar_days", count * 30
        else:
            window_type, window_value = "calendar_days", count
        max_value = 3650 if window_type == "calendar_days" else 5000
        windows.append((window_type, min(max_value, max(1, window_value))))

    special_windows = (
        (r"今年以来|年初至今|本年以来|year.to.date|\bYTD\b", "year_to_date", 0),
        (r"近半年|最近半年|过去半年|last six months|past six months", "sessions", 125),
        (r"近一年|最近一年|过去一年|last year|past year|one year", "sessions", 250),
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
    if not is_backtest:
        contexts.append(_page_industry_rank_context(prefix, holdings))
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
            )
            for window_plan in _requested_window_plans(query, plan)
        ]
    )
    if selected_symbol:
        contexts.append(f"Selected table symbol: {selected_symbol}.")
    return "\n\n".join(contexts)


def run_custom_query(
    query,
    page,
    selected_symbol="",
    query_context=None,
    on_text_delta=None,
    on_progress=None,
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

    if is_backtest:
        page_context = (
            f"Backtest page; market={market.upper()}; use the completed run's exact symbol list, "
            "matching backtest position logs and trade logs."
        )
    else:
        page_context = {
            "cn": "CN main portfolio page; use data/cn_stockdetail.csv as the holdings snapshot.",
            "cn_dynamic": "CN dynamic portfolio page; use data/cn_dynamic_stockdetail.csv as the holdings snapshot.",
            "us": "US main portfolio page; use data/us_stockdetail.csv as the holdings snapshot.",
            "us_dynamic": "US dynamic portfolio page; use data/us_dynamic_stockdetail.csv as the holdings snapshot.",
        }.get(str(page or "").lower(), f"Page={page}; use only its associated holdings snapshot.")

    def emit(message):
        if on_progress:
            on_progress(message)

    emit("Planning a local data query…")
    try:
        planner_prompt = load_llm_prompt(
            "custom_query_plan", query=query, page_context=page_context
        )
        raw_plan = request_llm(get_llm_settings("custom_query_plan"), planner_prompt)
        plan = _parse_plan(raw_plan, query)
    except Exception:
        plan = _fallback_plan(query)
        emit("Query planning used local fallback rules.")
    if plan["scope"] == "none":
        data_context = "No local holdings or price data was requested by the query plan."
    else:
        emit("Loading this page's associated portfolio and market data…")
        try:
            trade_date = _latest_trade_date(
                market, query_context.get("date") if is_backtest else None
            )
            if is_backtest:
                symbols = _parse_backtest_symbols(query_context.get("symbols"))
                if not symbols:
                    raise ValueError("The Backtest page's selected symbol list is empty")
                holdings = _load_backtest_universe(market, symbols, trade_date)
                if plan["scope"] == "holdings":
                    data_context = _backtest_context(
                        market,
                        holdings,
                        trade_date,
                        plan,
                        plan["top_n"],
                        selected_symbol,
                        query,
                        query_context.get("date"),
                    )
                else:
                    positions, _, _ = _load_backtest_logs(market, symbols)
                    data_context = _industry_context_for_query(
                        market,
                        "backtest",
                        positions,
                        trade_date,
                        plan,
                        selected_symbol,
                        query,
                        is_backtest=True,
                        backtest_symbols=symbols,
                    )
            else:
                holdings = _load_holdings(page)
                if plan["scope"] == "holdings":
                    data_context = _holdings_context(
                        page,
                        market,
                        holdings,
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
                        holdings,
                        trade_date,
                        plan,
                        selected_symbol,
                        query,
                    )
        except Exception as exc:
            # Keep the web-analysis path usable while clearly disclosing local data failure.
            data_context = (
                f"Local data retrieval was unavailable ({type(exc).__name__}: {exc}). "
                "Do not invent local figures."
            )

    emit("Preparing the answer from available local data and relevant sources…")
    final_prompt = load_llm_prompt(
        "custom_query",
        query=query,
        page_context=page_context,
        data_context=data_context,
        selected_symbol=selected_symbol or "not specified",
    )
    return request_llm(
        get_llm_settings("custom_query"),
        final_prompt,
        on_text_delta=on_text_delta,
        on_progress=on_progress,
    )
