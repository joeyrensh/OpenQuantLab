"""Shared definitions and position-ledger helpers for research contexts."""

import re

import pandas as pd
from ruamel.yaml import YAML

from finance import FINANCE_ROOT


POSITION_DETAIL_COLUMNS = [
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
TRADE_LOG_COLUMNS = ["row_id", "symbol", "date", "type", "price", "volume", "strategy"]


def date_key(value):
    """Normalize a date-like value to YYYYMMDD without assuming its input format."""
    if value is None or pd.isna(value):
        return ""
    digits = "".join(re.findall(r"\d", str(value)))
    return digits[:8] if len(digits) >= 8 else ""


def load_strategy_history(market, strategy_prefix, symbols=None, cutoff_date=None, *, log_dir=None):
    """Read one strategy's position detail and trade logs using the shared CSV schema."""
    stock_dir = log_dir if log_dir is not None else FINANCE_ROOT / f"{market}stockinfo"
    symbol_set = (
        {str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()}
        if symbols is not None
        else None
    )
    cutoff_key = date_key(cutoff_date)

    trade_path = stock_dir / f"{strategy_prefix}_trade_logs.csv"
    trade_log_available = trade_path.exists()
    try:
        trades = (
            pd.read_csv(
                trade_path,
                header=None,
                names=TRADE_LOG_COLUMNS,
                usecols=range(len(TRADE_LOG_COLUMNS)),
                dtype={"symbol": str},
            )
            if trade_path.exists()
            else pd.DataFrame(columns=TRADE_LOG_COLUMNS)
        )
    except (pd.errors.EmptyDataError, pd.errors.ParserError):
        trades = pd.DataFrame(columns=TRADE_LOG_COLUMNS)
        trade_log_available = False
    trades.attrs["source_available"] = trade_log_available
    if not trades.empty:
        trades["SYMBOL"] = trades["symbol"].astype(str).str.strip().str.upper()
        trades["date_key"] = trades["date"].map(date_key)
        trades["type"] = trades["type"].astype(str).str.strip().str.lower()
        trades["row_id"] = pd.to_numeric(trades["row_id"], errors="coerce")
        if symbol_set is not None:
            trades = trades[trades["SYMBOL"].isin(symbol_set)].copy()
        if cutoff_key:
            trades = trades[trades["date_key"].le(cutoff_key)].copy()

    detail_path = stock_dir / f"{strategy_prefix}_position_detail.csv"
    try:
        details = (
            pd.read_csv(
                detail_path,
                header=None,
                names=POSITION_DETAIL_COLUMNS,
                usecols=[0, 1, 2, 3, 5, 6],
                dtype={"symbol": str},
            )
            if detail_path.exists()
            else pd.DataFrame(columns=["idx", "symbol", "date", "price", "shares", "pnl"])
        )
    except (pd.errors.EmptyDataError, pd.errors.ParserError):
        details = pd.DataFrame(
            columns=["idx", "symbol", "date", "price", "shares", "pnl"]
        )
    if not details.empty:
        details["SYMBOL"] = details["symbol"].astype(str).str.strip().str.upper()
        details["date_key"] = details["date"].map(date_key)
        if symbol_set is not None:
            details = details[details["SYMBOL"].isin(symbol_set)].copy()
        if cutoff_key:
            details = details[details["date_key"].le(cutoff_key)].copy()
        for column in ("idx", "price", "shares", "pnl"):
            details[column] = pd.to_numeric(details[column], errors="coerce")
        details.sort_values(["SYMBOL", "date_key", "idx"], inplace=True)
    else:
        for column, dtype in (("SYMBOL", str), ("date_key", str), ("pnl", float)):
            if column not in details:
                details[column] = pd.Series(dtype=dtype)
    return trades, details


def summarize_lifetime_position_pnl(trades, details, symbol, current_pnl=None):
    """Combine realized PNL at sell-date snapshots with current open-position PNL.

    Realized PNL is the final ``position_detail.pnl`` value on each sell date.
    The total is marked incomplete if any sell event has no corresponding detail.
    """
    symbol = str(symbol or "").strip().upper()
    empty = {
        "history_available": False,
        "closed_trade_count": 0,
        "realized_pnl": None,
        "missing_exit_pnl_count": 0,
        "current_unrealized_pnl": current_pnl,
        "lifetime_pnl": None,
        "lifetime_pnl_complete": False,
    }
    if not symbol or trades is None or details is None:
        return empty
    symbol_trades = trades[
        trades.get("SYMBOL", pd.Series(index=trades.index, dtype=str)).eq(symbol)
    ].copy()
    matching_trades = symbol_trades[
        symbol_trades.get("type", pd.Series(index=symbol_trades.index, dtype=str)).eq("sell")
    ].copy()
    matching_details = details[
        details.get("SYMBOL", pd.Series(index=details.index, dtype=str)).eq(symbol)
    ].copy()
    if not matching_trades.empty and "date_key" in matching_trades:
        matching_trades = matching_trades.sort_values(
            ["date_key", "row_id"] if "row_id" in matching_trades else ["date_key"]
        ).drop_duplicates("date_key", keep="last")
    if not matching_details.empty and "date_key" in matching_details:
        matching_details.sort_values(
            ["date_key", "idx"] if "idx" in matching_details else ["date_key"],
            inplace=True,
        )

    realized_values = []
    missing = 0
    for _, event in matching_trades.iterrows():
        date = event.get("date_key", "")
        same_day = matching_details[matching_details["date_key"].eq(date)]
        pnl_values = pd.to_numeric(same_day.get("pnl"), errors="coerce").dropna()
        if pnl_values.empty:
            missing += 1
        else:
            realized_values.append(float(pnl_values.iloc[-1]))

    trade_log_available = bool(trades.attrs.get("source_available", True))
    history_available = bool(not symbol_trades.empty or not matching_details.empty)
    if matching_trades.empty:
        realized_pnl = 0.0 if trade_log_available and history_available else None
    else:
        realized_pnl = sum(realized_values) if realized_values else None
    current_value = pd.to_numeric(pd.Series([current_pnl]), errors="coerce").iloc[0]
    has_current = pd.notna(current_value)
    lifetime_pnl = (
        (realized_pnl or 0.0) + float(current_value)
        if history_available
        and realized_pnl is not None
        and has_current
        and missing == 0
        and trade_log_available
        else None
    )
    return {
        "history_available": history_available,
        "closed_trade_count": int(len(matching_trades)),
        "realized_pnl": realized_pnl,
        "missing_exit_pnl_count": missing,
        "current_unrealized_pnl": float(current_value) if has_current else None,
        "lifetime_pnl": lifetime_pnl,
        "lifetime_pnl_complete": bool(lifetime_pnl is not None),
    }


def format_metric_definitions(analysis):
    """Render canonical metric definitions from market_report/analysis.yaml."""
    sections = analysis.get("metric_definitions", {}) if isinstance(analysis, dict) else {}
    lines = []
    for section, definitions in sections.items():
        lines.append(f"{section}:")
        if isinstance(definitions, dict):
            lines.extend(f"- {label}: {definition}" for label, definition in definitions.items())
        elif isinstance(definitions, (list, tuple)):
            lines.extend(f"- {definition}" for definition in definitions)
    return "\n".join(lines)


def load_metric_analysis():
    """Load the single YAML source that defines report/custom-query metric semantics."""
    config_path = FINANCE_ROOT / "conf" / "market_report" / "analysis.yaml"
    return YAML(typ="safe").load(config_path.read_text()) or {}


def trading_days_per_year(analysis=None):
    """Return the configured rolling-year session count, with the project default."""
    analysis = analysis or load_metric_analysis()
    try:
        return max(1, int(analysis.get("history", {}).get("trading_days_per_year", 250)))
    except (AttributeError, TypeError, ValueError):
        return 250
