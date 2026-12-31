#!/usr/bin/env python3
# -*- coding: UTF-8 -*-
"""市场级数据探查（market screen）读取器。

面向「行业 / 名称 / 收盘价 / 区间涨跌幅 / 最新 PE / 股息率」的自由组合筛选。刻意与
``TickerInfo.get_history_data`` 分开实现，原因只有两个：

1. **列裁剪**。``get_history_data`` 会读入 open/high/low/volume 等全部列，本机实测
   全市场 252 个交易日的峰值 RSS 约 919MB；这里只读 ``symbol,close`` 两列，同等规模
   降到约 254MB。生产机内存有限，这一条是硬要求。
2. **先收敛、再派生**。候选集先由「最新快照 + 代码/名称过滤」缩小到 ``max_symbols``
   以内，之后才去扫日文件；行业与股息只在截断后的集合上补齐，避免全表 join。

口径说明（务必与接口描述保持一致）：快照列（收盘价 / PE / 总市值）取最新一日文件；**区间涨跌
幅取前复权**，与 ``TickerInfo.get_history_data_fqt`` 及回测链路同口径，因此除权除息不会把一次
分红显示成暴跌。复权依赖 ``{market}_stock_actions_history.csv``，该文件缺失时退回未复权比值并在
``notes`` 中声明。
"""

from __future__ import annotations

import os
import re
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from finance import FINANCE_ROOT

MAX_RET_SESSIONS = 252          # 与 strategy_query.MAX_TRADE_DATE_OFFSET 一致
MAX_RET_PERIODS = 4             # 一次最多派生几个区间
MAX_CANDIDATES = 3000           # 派生计算的绝对上限
DEFAULT_CANDIDATES = 1200       # 未指定时的上限
MAX_PAGE = 200                  # 与其它 MCP 读工具的分页上限一致
MAX_FILTER_LIST = 300           # symbols 过滤列表长度上限
MAX_YIELD = 50.0                # 股息率合理上限（%）；超过即视为脏数据丢弃

SNAPSHOT_COLUMNS = ("symbol", "name", "close", "total_value", "pe")
SORTABLE = {"close", "pe", "total_value", "name", "symbol", "dividend_yield"}
INSTRUMENTS = frozenset({"stock", "etf", "any"})
_DAILY = re.compile(r"^stock_(\d{8})\.csv$")


class ScreenError(ValueError):
    """Raised for an unusable request; the message is meant to be read by the model."""


def _market_dir(market: str) -> Path:
    if market not in ("cn", "us"):
        raise ScreenError('market must be "cn" or "us".')
    return FINANCE_ROOT / f"{market}stockinfo"


def _to_float(value: Any) -> Optional[float]:
    """Coerce a snapshot cell to a finite float, or None when absent/unusable."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _to_percent(value: Any) -> Optional[float]:
    """Normalise a percent figure ("4.91%", 4.91, "-") into a plain number.

    The shared dividend map now stores numbers (4.91 means 4.91%), so the string branch is
    tolerance for cached or third-party values rather than the normal path. A percent sign is
    dropped, never divided out, because the value already carries the percent unit.

    Values outside 0..MAX_YIELD are dropped rather than returned: the actions feed contains
    stale or mis-scaled rows, which on us micro-caps produce yields in the tens of thousands
    of percent. A screener that ranks by yield must not hand those to the model as the answer.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        number = _to_float(value)
    else:
        text = str(value).strip().rstrip("%").strip()
        if not text or text in {"-", "--", "N/A", "nan", "None"}:
            return None
        number = _to_float(text)
    if number is None or number < 0 or number > MAX_YIELD:
        return None
    return number


def _round(value: Optional[float], digits: int) -> Optional[float]:
    return None if value is None else round(value, digits)


def _list_daily_files(directory: Path, upto: Optional[str] = None) -> list[str]:
    """Compact YYYYMMDD names of daily partitions, newest first."""
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    days = [match.group(1) for match in map(_DAILY.match, names) if match]
    if upto:
        days = [day for day in days if day <= upto]
    return sorted(days, reverse=True)


def _read_snapshot(directory: Path, day: str):
    """Latest daily partition as a frame of the columns it actually has.

    ``pe``/``total_value`` 只存在于新写入的日文件里，历史归档没有这两列，所以按表头
    探测可用列，缺的字段留 None，绝不硬编码 usecols。
    """
    import pandas as pd

    path = directory / f"stock_{day}.csv"
    available = {str(column).strip().lstrip("\ufeff") for column in pd.read_csv(path, nrows=0).columns}
    usecols = [column for column in SNAPSHOT_COLUMNS if column in available]
    if "symbol" not in usecols:
        raise ScreenError(f"{path.name} has no symbol column.")
    frame = pd.read_csv(path, usecols=usecols, dtype={"symbol": str, "name": str})
    frame["symbol"] = frame["symbol"].astype(str).str.strip().str.upper()
    frame = frame[frame["symbol"].ne("")].drop_duplicates("symbol", keep="last")
    for column in ("close", "total_value", "pe"):
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame, date(int(day[:4]), int(day[4:6]), int(day[6:])), available


def _looks_like_etf(market: str, symbol: str, name: Any) -> bool:
    """Follow FileInfo.search_instruments: cn encodes the type in the symbol, us in the name."""
    if market == "cn":
        return str(symbol).startswith("ETF")
    return "etf" in str(name or "").casefold()


def _narrow_symbols(snapshot, directory: Path, *, industry: Optional[str], sector: Optional[str],
                    industry_kw: Optional[str], name_kw: Optional[str], symbols: Optional[Sequence[str]],
                    instrument: str, market: str, applied: dict[str, Any]) -> set[str]:
    """Cheap symbol-set narrowing done before any K-line scan."""
    import pandas as pd

    universe = set(snapshot["symbol"])
    names = dict(zip(snapshot["symbol"], snapshot.get("name", pd.Series(dtype=str))))
    if name_kw:
        key = str(name_kw).strip().casefold()
        named = snapshot[snapshot["name"].astype(str).str.casefold().str.contains(key, regex=False, na=False)]
        universe &= set(named["symbol"])
        applied["name_kw"] = name_kw
    if symbols is not None:
        wanted = _parse_symbols(symbols)
        universe &= wanted
        applied["symbols"] = sorted(wanted)
    if instrument == "stock":
        # industry.csv 是股票分类表：既不含 ETF 也不含指数（cn 的 SZ98xxxx 指数、us 的
        # 脏表头行都在这里被自然剔除），比按代码前缀猜类型可靠得多。映射表即股票口径的
        # 唯一来源，不再二次按名称排除，以免把名字里带 fund/trust 的正常股票误杀。
        mapped = set(_industry_frame(directory)["symbol"])
        before = len(universe)
        universe &= mapped
        excluded = before - len(universe)
        if excluded:
            applied["unmapped_excluded"] = excluded
    elif instrument == "etf":
        universe = {symbol for symbol in universe if _looks_like_etf(market, symbol, names.get(symbol))}
    if industry or sector or industry_kw:
        mapped = _industry_frame(directory)
        if industry:
            universe &= set(mapped[mapped["industry"].eq(industry)]["symbol"])
            applied["industry"] = industry
        if sector:
            universe &= set(mapped[mapped["sector"].eq(sector)]["symbol"])
            applied["sector"] = sector
        if industry_kw:
            key = str(industry_kw).casefold()
            hits = mapped[mapped["industry"].str.casefold().str.contains(key, regex=False, na=False)
                          | mapped["sector"].str.casefold().str.contains(key, regex=False, na=False)]
            universe &= set(hits["symbol"])
            applied["industry_kw"] = industry_kw
    return universe


def _industry_frame(directory: Path):
    """(symbol, industry, sector) from the local mapping, upper-cased and deduped."""
    import pandas as pd

    path = directory / "industry.csv"
    if not path.is_file():
        raise ScreenError("No industry mapping is available for this market.")
    try:
        frame = pd.read_csv(path, usecols=["symbol", "industry", "sector"], dtype=str)
    except (OSError, ValueError, KeyError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        raise ScreenError(f"The industry mapping could not be read: {exc}") from exc
    frame = frame.dropna(subset=["symbol"])
    frame["symbol"] = frame["symbol"].astype(str).str.strip().str.upper()
    for column in ("industry", "sector"):
        frame[column] = frame[column].astype(str).str.strip()
    # 生产 usstockinfo/industry.csv 里混有一行重复表头（symbol=="SYMBOL"），必须丢掉，
    # 否则它会作为一个假标的进入探查结果。
    frame = frame[~frame["symbol"].isin({"SYMBOL"}) & ~frame["industry"].isin({"INDUSTRY", "NAN"})]
    return frame.drop_duplicates("symbol", keep="last")


def _session_days(directory: Path, as_of: date, sessions: int) -> list[str]:
    """Up to ``sessions`` newest day files on/before ``as_of``: index 0 is T, index n is T-n.

    Returning fewer than asked is fine here; only the caller that actually needs a deep
    window raises, so a snapshot-only screen works even in a thin directory.
    """
    days = _list_daily_files(directory, upto=as_of.strftime("%Y%m%d"))
    if not days:
        raise ScreenError(f"No daily market file on or before {as_of.isoformat()}.")
    return days[:sessions]


def _load_closes(directory: Path, days: Sequence[str], candidates: set[str]) -> dict[str, dict[int, float]]:
    """symbol -> {session index: close}, reading only ``symbol,close`` and only candidates.

    A symbol missing on a day simply has no entry there, which surfaces as a null return
    rather than a misleading zero.
    """
    import pandas as pd

    closes: dict[str, dict[int, float]] = {}
    for index, day in enumerate(days):
        try:
            frame = pd.read_csv(directory / f"stock_{day}.csv", usecols=["symbol", "close"], dtype={"symbol": str})
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
            continue
        frame["symbol"] = frame["symbol"].astype(str).str.strip().str.upper()
        frame = frame[frame["symbol"].isin(candidates)]
        if frame.empty:
            continue
        frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
        for symbol, close in zip(frame["symbol"], frame["close"]):
            number = _to_float(close)
            if number is not None and number > 0:
                closes.setdefault(symbol, {})[index] = number
    return closes


def _actions_file(market: str, directory: Path) -> Path:
    """Dividend/split feed, the same file TickerInfo.get_history_data_fqt consumes."""
    return directory / f"{market}_stock_actions_history.csv"


def _load_actions(market: str, directory: Path, days: Sequence[str],
                  candidates: set[str]) -> dict[str, dict[int, list[float]]]:
    """symbol -> {session index: [dividend, split_ratio]} for events inside the window.

    A missing or unreadable feed yields ``{}``, which leaves returns unadjusted rather than
    failing the screen: the daily files are still usable, and the caller notes the gap.
    """
    import pandas as pd

    path = _actions_file(market, directory)
    if not path.is_file():
        return {}
    try:
        # utf-8-sig: the production us_stock_actions_history.csv starts with a BOM, which
        # would otherwise rename the first column and make usecols fail silently.
        frame = pd.read_csv(path, usecols=["symbol", "date", "dividend", "split_ratio"],
                            dtype={"symbol": str, "date": str}, encoding="utf-8-sig")
    except (OSError, ValueError, KeyError, pd.errors.ParserError, pd.errors.EmptyDataError):
        return {}
    frame["symbol"] = frame["symbol"].astype(str).str.strip().str.upper()
    frame = frame[frame["symbol"].isin(candidates) & frame["symbol"].ne("")]
    if frame.empty:
        return {}
    positions = {day: index for index, day in enumerate(days)}   # index 0 is the newest session
    keys = frame["date"].astype(str).str.replace(r"\D", "", regex=True).str.slice(0, 8)
    frame = frame[keys.isin(positions)]
    if frame.empty:
        return {}
    frame["_index"] = keys[keys.isin(positions)].map(positions)
    frame["dividend"] = pd.to_numeric(frame["dividend"], errors="coerce").fillna(0.0)
    frame["split_ratio"] = (
        pd.to_numeric(frame["split_ratio"], errors="coerce").fillna(1.0).replace(0.0, 1.0)
    )
    events: dict[str, dict[int, list[float]]] = {}
    for symbol, index, dividend, ratio in zip(
        frame["symbol"], frame["_index"], frame["dividend"], frame["split_ratio"]
    ):
        bucket = events.setdefault(str(symbol), {}).setdefault(int(index), [0.0, 1.0])
        bucket[0] += float(dividend)          # same-day events aggregate, as the engine does
        bucket[1] *= float(ratio)
    return events


def _effective_events(market: str, symbol: str, events: dict[int, list[float]],
                      sessions: Iterable[int]) -> dict[int, tuple[float, float]]:
    """Apply the CN ETF T+1 rule so this matches ``get_history_data_fqt`` bar for bar.

    Cash dividends stay on the ex-date; share-count changes take effect on the instrument's
    next bar. Non-ETF and US symbols keep events where they are.
    """
    if not str(market).lower().startswith("cn") or not str(symbol).upper().startswith("ETF"):
        return {index: (values[0], values[1]) for index, values in events.items()}
    ordered = sorted(sessions, reverse=True)          # oldest first, like the ascending read
    later_bar = dict(zip(ordered, ordered[1:]))       # session index -> the next trading bar
    shifted: dict[int, list[float]] = {}
    for index, (dividend, ratio) in events.items():
        target = later_bar.get(index, index)          # no later bar -> the event cannot move
        if dividend > 0:                              # cash dividend stays on T
            shifted.setdefault(index, [0.0, 1.0])[0] += dividend
        if ratio != 1.0 and ratio > 0:                # share-count change lands on T+1
            shifted.setdefault(target, [0.0, 1.0])[1] *= ratio
    return {index: (values[0], values[1]) for index, values in shifted.items()}


def _adjusted_closes(closes: dict[int, float], events: dict[int, tuple[float, float]],
                     keep: Sequence[int]) -> dict[int, float]:
    """Forward-adjust ``closes`` and return only the sessions in ``keep``.

    Mirrors ``TickerInfo.get_history_data_fqt``: a bar is scaled by every event strictly
    after it, so the newest bar keeps its raw price and older bars are pulled down. Because
    the anchor is the newest session, a window that ends there yields the same factors a
    full-history read would, which is what lets the screen stay on a thin date window.
    Only the requested indices are returned, so this never copies the whole series.
    """
    wanted = {int(index) for index in keep}
    if not closes or not (wanted & set(closes)):
        return {}
    seq = sorted(closes, reverse=True)                # oldest first
    raw = [closes[index] for index in seq]
    count = len(seq)
    splits = [events.get(index, (0.0, 1.0))[1] or 1.0 for index in seq]
    dividends = [events.get(index, (0.0, 1.0))[0] for index in seq]

    cum_split = [1.0] * count
    running = 1.0
    for position in range(count - 1, -1, -1):         # product over strictly later bars
        cum_split[position] = running
        running /= splits[position] or 1.0

    step = [1.0] * count
    for position in range(count):
        factor = 1.0
        if dividends[position] > 0 and position > 0:
            previous = raw[position - 1] * cum_split[position]
            if previous > 0:
                factor = max((previous - dividends[position]) / previous, 0.0001)
        step[position] = (1.0 / (splits[position] or 1.0)) * factor

    cum_price = [1.0] * count
    running = 1.0
    for position in range(count - 1, -1, -1):
        cum_price[position] = running
        running *= step[position]
    return {index: raw[position] * cum_price[position]
            for position, index in enumerate(seq) if index in wanted}


def _dividend_map(market: str) -> dict[str, float]:
    """Reuse the strategy tables' cached trailing-12-month yield map (market-wide, percent numbers)."""
    try:
        from finance.dashreport.data_loader import ReportDataLoader

        return ReportDataLoader.dividend_yield_map(market) or {}
    except Exception:  # pragma: no cover - a dividend cache hiccup must not break the screen
        return {}


def _within(value: Optional[float], low: Optional[float], high: Optional[float]) -> bool:
    """True when a value satisfies both bounds. A missing value fails any applied bound.

    "PE<30" cannot be satisfied by an unknown PE, so nulls are dropped rather than kept;
    the caller reports how many rows were lost that way.
    """
    if low is None and high is None:
        return True
    if value is None:
        return False
    if low is not None and value < low:
        return False
    return not (high is not None and value > high)


def market_screen(market: str, *, industry: Optional[str] = None, sector: Optional[str] = None,
                  industry_kw: Optional[str] = None, name_kw: Optional[str] = None,
                  symbols: Optional[Sequence[str]] = None, instrument: str = "stock",
                  ret: Optional[Sequence[int]] = None, with_dividend: bool = True,
                  pe_min: Optional[float] = None, pe_max: Optional[float] = None,
                  close_min: Optional[float] = None, close_max: Optional[float] = None,
                  total_value_min: Optional[float] = None, total_value_max: Optional[float] = None,
                  dividend_yield_min: Optional[float] = None, dividend_yield_max: Optional[float] = None,
                  ret_min: Optional[float] = None, ret_max: Optional[float] = None,
                  sessions: int = 253, max_symbols: int = DEFAULT_CANDIDATES,
                  sort_by: str = "total_value", sort_dir: str = "desc",
                  offset: int = 0, limit: int = MAX_PAGE,
                  as_of: Optional[date] = None) -> dict[str, Any]:
    """Screen a whole market and return a paginated, self-describing result."""
    if market not in ("cn", "us"):
        raise ScreenError('market must be "cn" or "us".')
    if instrument not in INSTRUMENTS:
        raise ScreenError(f"instrument must be one of {', '.join(sorted(INSTRUMENTS))}.")
    periods = _validated_periods(ret)
    sort_by, sort_dir = _validated_sort(sort_by, periods, sort_dir)
    offset, limit, sessions, max_symbols = _validated_bounds(offset, limit, sessions, max_symbols)
    for label, value in (("pe_min", pe_min), ("pe_max", pe_max), ("close_min", close_min),
                         ("close_max", close_max), ("total_value_min", total_value_min),
                         ("total_value_max", total_value_max),
                         ("dividend_yield_min", dividend_yield_min),
                         ("dividend_yield_max", dividend_yield_max),
                         ("ret_min", ret_min), ("ret_max", ret_max)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise ScreenError(f"{label} must be a number.")
    if (dividend_yield_min is not None or dividend_yield_max is not None) and not with_dividend:
        raise ScreenError("dividend_yield bounds need with_dividend=True.")

    directory = _market_dir(market)
    days = _session_days(directory, as_of or date.today(), sessions)
    snapshot, snapshot_date, available = _read_snapshot(directory, days[0])
    as_of = as_of or snapshot_date
    days = _session_days(directory, as_of, sessions)
    applied: dict[str, Any] = {}

    universe = _narrow_symbols(snapshot, directory, industry=industry, sector=sector,
                               industry_kw=industry_kw, name_kw=name_kw, symbols=symbols,
                               instrument=instrument, market=market, applied=applied)
    base = snapshot[snapshot["symbol"].isin(universe)]
    if "close" in base.columns:
        base = base[base["close"].gt(0)]
    rows = _base_rows(base)
    notes: list[str] = []
    if applied.get("unmapped_excluded"):
        notes.append(
            f"instrument=stock dropped {applied['unmapped_excluded']} snapshot symbols that the industry mapping "
            "does not cover (indices, ETFs, newly listed names); pass instrument=\"any\" to include them."
        )

    returns: dict[str, dict[int, Optional[float]]] = {}
    scanned: list[str] = []
    if rows and periods:
        deepest = max(periods)
        if len(days) <= deepest:
            raise ScreenError(
                f"Only {len(days)} stored sessions exist on or before {as_of.isoformat()}, which cannot "
                f"cover ret={deepest}; reduce ret or sessions to {len(days) - 1} or below."
            )
        scanned = days[: deepest + 1]
        wanted = {row["symbol"] for row in rows}
        closes = _load_closes(directory, scanned, wanted)
        if len(scanned) < sessions:
            notes.append(f"sessions={sessions} was not needed; only the newest {len(scanned)} files were read.")
        # 涨跌幅一律取前复权，与回测链路口径一致。用未复权 close 会把除权除息读成从未发生
        # 的暴跌：生产全市场实测 719 个标的偏差 >1pp、61 个 >20pp、最大 56pp，且存在涨跌
        # 符号被算反的情况。最新一根 bar 的复权因子恒为 1，所以 current 无需换算。
        actions = _load_actions(market, directory, scanned, wanted)
        adjusted: dict[str, dict[int, float]] = {}
        for symbol, series in closes.items():
            events = _effective_events(market, symbol, actions.get(symbol, {}), series)
            adjusted[symbol] = _adjusted_closes(series, events, periods)
        actions_path = _actions_file(market, directory)
        if not actions_path.is_file():
            notes.append(
                f"{actions_path.name} is missing, so ret falls back to raw closes and will "
                "understate returns across ex-dividend dates."
            )
        base_close = {row["symbol"]: _to_float(row["close"]) for row in rows}
        for row in rows:
            symbol = row["symbol"]
            series = closes.get(symbol, {})
            current = base_close.get(symbol) or series.get(0)
            adjusted_series = adjusted.get(symbol, {})
            row_returns: dict[int, Optional[float]] = {}
            for period in periods:
                past = adjusted_series.get(period, series.get(period))
                if current and past and period < len(scanned):
                    row_returns[period] = _round((current / past - 1) * 100, 2)
                else:
                    row_returns[period] = None
            returns[symbol] = row_returns

    for row in rows:
        for period in periods:
            row[f"ret_{period}d"] = returns.get(row["symbol"], {}).get(period)

    if with_dividend:
        dividends = _dividend_map(market)
        for row in rows:
            row["dividend_yield"] = _to_percent(dividends.get(row["symbol"], ""))

    # Value predicates run before truncation: filtering after max_symbols would report
    # "N matches" from only the first slice and silently lose qualifying rows.
    bounds: dict[str, tuple[Optional[float], Optional[float]]] = {}
    for column, low, high in (("pe", pe_min, pe_max), ("close", close_min, close_max),
                              ("total_value", total_value_min, total_value_max),
                              ("dividend_yield", dividend_yield_min, dividend_yield_max)):
        if low is not None or high is not None:
            bounds[column] = (low, high)
    if ret_min is not None or ret_max is not None:
        if not periods:
            raise ScreenError("ret_min/ret_max need at least one window in ret to compare against.")
        ret_column = f"ret_{max(periods)}d"
        bounds[ret_column] = (ret_min, ret_max)
        applied["ret_column"] = ret_column
    if bounds:
        for column, (low, high) in bounds.items():
            if low is not None:
                applied[f"{column}_min"] = low
            if high is not None:
                applied[f"{column}_max"] = high
        bounded = tuple(bounds)
        matched, dropped_nulls = [], 0
        for row in rows:
            if all(_within(row.get(column), *bounds[column]) for column in bounded):
                matched.append(row)
            elif any(row.get(column) is None for column in bounded):
                # Counted separately: this is the difference between "no rows match" and
                # "rows exist but the screened value is unknown".
                dropped_nulls += 1
        rows = matched
        notes.append(
            "Value bounds drop rows whose screened column is null (an unknown pe or dividend "
            "yield cannot satisfy a threshold)"
            + (f"; {dropped_nulls} rows were excluded for that reason." if dropped_nulls else ".")
        )

    rows = _sort_rows(rows, sort_by, sort_dir)
    truncated = len(rows) > max_symbols
    if truncated:
        notes.append(
            f"Results were cut to the first {max_symbols} rows in {sort_by} {sort_dir} order; "
            "narrow with industry/symbols or raise max_symbols to screen the rest."
        )
    computed = rows[:max_symbols]
    page = computed[offset:offset + limit]
    _attach_industry(page, directory)

    if "pe" not in available:
        notes.append("The latest market file has no pe column, so every pe is null.")
    columns = {
        "symbol": "Canonical market symbol usable with the other tools",
        "name": "Security name from the latest daily file",
        "close": "Latest close from the daily snapshot (CNY for cn, USD for us); equals its forward-adjusted value, since that day anchors the series",
        "pe": "PE from the newest daily snapshot only; null when absent or non-positive (loss-making or ETF)",
        "total_value": "Market cap from the latest daily snapshot",
        "dividend_yield": ("Trailing-12-month cash dividend yield as a percent number (4.41 means 4.41%), "
                           "null when unavailable or implausible (>50%)"),
        **{f"ret_{period}d": f"Forward-adjusted (前复权) price change over {period} trading sessions "
                             f"ending at as_of, in percent"
           for period in periods},
        "industry": "Local industry name for rows on this page",
        "sector": "Local sector name for rows on this page",
    }
    # Display hints the client applies generically, so column formatting stays a backend
    # concern instead of being hard-coded per tool in the front end. Only describe fields
    # that are actually present in rows, otherwise the client formats a column that is absent.
    # "percent_signed" is deliberate: the number already carries the percent unit, so the
    # client appends the sign without rescaling (unlike a 0-1 ratio).
    formats = {"total_value": "compact"}
    formats.update({f"ret_{period}d": "percent_signed" for period in periods})
    if with_dividend:
        formats["dividend_yield"] = "percent_signed"
    return {
        "market": market,
        "instrument": instrument,
        "as_of": as_of.isoformat(),
        "snapshot_date": snapshot_date.isoformat(),
        "universe_total": len(snapshot["symbol"]),
        "filtered_total": len(rows),
        "truncated": truncated,
        "sessions_scanned": len(scanned),
        "window": [scanned[-1], scanned[0]] if scanned else None,
        "filters": applied,
        "sort": {"by": sort_by, "dir": sort_dir},
        "price_basis": ("ret uses forward-adjusted (前复权) closes, matching the backtest chain, so "
                        "ex-dividend days do not read as drops; close/pe/total_value are the newest "
                        "snapshot's raw values, equal to adjusted on that day"),
        "columns": columns,
        "formats": formats,
        "notes": notes,
        "total": len(computed),
        "offset": offset,
        "next_offset": offset + limit if offset + limit < len(computed) else None,
        "rows": page,
    }


# --- next: validators ---
def _validated_periods(ret: Optional[Sequence[int]]) -> list[int]:
    if ret is None:
        return []
    if isinstance(ret, (str, bytes)) or not isinstance(ret, Iterable):
        raise ScreenError("ret must be a list of trading-session counts, such as [1, 20].")
    periods: list[int] = []
    for value in ret:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ScreenError(f"ret entries must be integers, got {value!r}.")
        if not 1 <= value <= MAX_RET_SESSIONS:
            raise ScreenError(f"ret entries must be between 1 and {MAX_RET_SESSIONS}.")
        periods.append(value)
    periods = sorted(dict.fromkeys(periods), reverse=True)
    if len(periods) > MAX_RET_PERIODS:
        raise ScreenError(f"Request at most {MAX_RET_PERIODS} return windows per call, got {periods}.")
    return periods


def _validated_sort(sort_by: str, periods: Sequence[int], sort_dir: str) -> tuple[str, str]:
    sort_by = str(sort_by or "total_value").strip().lower()
    allowed = set(SORTABLE) | {f"ret_{period}d" for period in periods}
    if sort_by not in allowed:
        raise ScreenError(f"sort_by must be one of {', '.join(sorted(allowed))}.")
    sort_dir = str(sort_dir or "desc").strip().lower()
    if sort_dir not in ("asc", "desc"):
        raise ScreenError('sort_dir must be "asc" or "desc".')
    return sort_by, sort_dir


def _validated_bounds(offset: int, limit: int, sessions: int, max_symbols: int) -> tuple[int, int, int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE:
        raise ScreenError(f"limit must be an integer between 1 and {MAX_PAGE}.")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ScreenError("offset must be an integer zero or greater.")
    if isinstance(sessions, bool) or not isinstance(sessions, int) or not 2 <= sessions <= 260:
        raise ScreenError("sessions must be an integer between 2 and 260.")
    if isinstance(max_symbols, bool) or not isinstance(max_symbols, int) or not 1 <= max_symbols <= MAX_CANDIDATES:
        raise ScreenError(f"max_symbols must be an integer between 1 and {MAX_CANDIDATES}.")
    return offset, limit, sessions, max_symbols


def _parse_symbols(values: Sequence[str]) -> set[str]:
    if isinstance(values, (str, bytes)):
        values = [values]
    wanted = {str(value).strip().upper() for value in values if str(value).strip()}
    if not wanted:
        raise ScreenError("symbols must contain at least one non-empty symbol.")
    if len(wanted) > MAX_FILTER_LIST:
        raise ScreenError(f"symbols accepts at most {MAX_FILTER_LIST} entries per call.")
    return wanted


def _positive_or_none(value: Any, digits: Optional[int] = None) -> Optional[float]:
    """Numeric field for a snapshot cell where zero/negative means "not available"."""
    number = _to_float(value)
    if number is None or number <= 0:
        return None
    return _round(number, digits) if digits is not None else number


def _base_rows(frame) -> list[dict[str, Any]]:
    """Snapshot rows, tolerating a market file that lacks pe/total_value entirely."""
    columns = set(frame.columns)
    rows: list[dict[str, Any]] = []
    for record in frame.to_dict("records"):
        rows.append({
            "symbol": record.get("symbol"),
            "name": None if record.get("name") is None else str(record.get("name")).strip(),
            "close": _round(_to_float(record.get("close")), 4) if "close" in columns else None,
            "pe": _positive_or_none(record.get("pe"), 2) if "pe" in columns else None,
            "total_value": _positive_or_none(record.get("total_value")) if "total_value" in columns else None,
        })
    return rows


def _sort_rows(rows: list[dict[str, Any]], sort_by: str, sort_dir: str) -> list[dict[str, Any]]:
    reverse = sort_dir == "desc"
    if sort_by in ("name", "symbol"):
        return sorted(rows, key=lambda row: (row.get(sort_by) or "").casefold(), reverse=reverse)
    ranked = [row for row in rows if _to_float(row.get(sort_by)) is not None]
    rest = [row for row in rows if _to_float(row.get(sort_by)) is None]
    ranked.sort(key=lambda row: _to_float(row.get(sort_by)), reverse=reverse)
    return ranked + rest


def _attach_industry(rows: list[dict[str, Any]], directory: Path) -> None:
    """Enrich only the returned page, so the mapping is never joined across the market."""
    import pandas as pd

    mapping_path = directory / "industry.csv"
    if not rows or not mapping_path.is_file():
        return
    wanted = {row["symbol"] for row in rows}
    try:
        mapping = _industry_frame(directory)
    except ScreenError:
        return
    lookup = {record.symbol: (record.industry, record.sector)
              for record in mapping.itertuples() if record.symbol in wanted}
    for row in rows:
        industry, sector = lookup.get(row["symbol"], (None, None))
        row["industry"] = industry
        row["sector"] = sector



