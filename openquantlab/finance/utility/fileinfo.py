#!/usr/bin/env python3
# -*- coding: UTF-8 -*-
import csv
from datetime import date
import os
from pathlib import Path
import re
import unicodedata
from finance import FINANCE_ROOT

""" 获取文件相关信息 """

CN_SYMBOL = re.compile(r"(?:SH|SZ|BJ|ETF)[0-9]{6}")
US_SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9.\-]{0,15}")
BARE_CN_CODE = re.compile(r"[0-9]{6}")


class AmbiguousBacktestSymbol(ValueError):
    def __init__(self, term, matches):
        self.term = term
        self.matches = matches
        choices = ", ".join(f"{symbol} ({name})" for symbol, name in matches)
        super().__init__(f"Multiple instruments match {term!r}. Choose a full symbol: {choices}")


class InstrumentNotFound(ValueError):
    pass


def _lookup_key(value):
    return "".join(unicodedata.normalize("NFKC", value).split()).casefold()


class FileInfo:
    """
    market:
    美股：us
    A股：cn
    """

    def __init__(self, trade_date=None, market=None, *, log_dir=None):
        # 市场编码
        decode_market = {
            "us_special": "us",
            "us_dynamic": "us",
            "cnetf": "cn",
            "cn_dynamic": "cn",
            "cn_backtest": "cn",
            "us_backtest": "us",
        }.get(market, market)
        self.market = market
        # 交易日期
        self.trade_date = trade_date
        # stock每日数据存储文件
        self._file_path_latest = (
            FINANCE_ROOT / f"{decode_market}stockinfo" / f"stock_{trade_date}.csv"
        )
        # 10年期国债每日数据存储文件
        self._file_path_gz = (
            FINANCE_ROOT / f"{decode_market}stockinfo" / f"gz_{trade_date}.csv"
        )
        # stock目录
        self._file_path_dir = FINANCE_ROOT / f"{decode_market}stockinfo"
        output_dir = self._file_path_dir if log_dir is None else Path(log_dir)
        # talib策略文件
        self._file_path_sta = (
            FINANCE_ROOT / f"{decode_market}strategy" / f"strategy_{trade_date}.csv"
        )
        # stock行业文件
        self._file_path_industry = (
            FINANCE_ROOT / f"{decode_market}stockinfo" / "industry.csv"
        )
        # 仓位日志文件
        self._file_path_position = output_dir / f"{market}_position_logs.csv"
        # 仓位明细文件
        self._file_path_position_detail = output_dir / f"{market}_position_detail.csv"
        # 交易日志文件
        self._file_path_trade = output_dir / f"{market}_trade_logs.csv"
        # 固定追踪股票列表
        self._file_path_fixed_list = (
            FINANCE_ROOT / f"{decode_market}stockinfo" / "fixed_list.csv"
        )
        # 动态追踪股票列表
        self._file_path_dynamic_list = (
            FINANCE_ROOT / f"{decode_market}stockinfo" / "dynamic_list.csv"
        )
        # 每日现金和total asset记录
        self._file_path_cash_asset = output_dir / f"{market}_cash_asset.csv"
        # 复权因子文件
        self._file_path_actions_history = (
            FINANCE_ROOT
            / f"{decode_market}stockinfo"
            / f"{decode_market}_stock_actions_history.csv"
        )

    """ 返回某日数据文件路径 """

    @property
    def get_file_path_latest(self):
        return self._file_path_latest

    @property
    def get_file_path_gz(self):
        return self._file_path_gz

    """ 返回数据文件路径，用来查找数据文件列表 """

    @property
    def get_file_path(self):
        return self._file_path_dir

    """ 返回日数据文件列表，返回List """

    @property
    def get_file_list(self):
        """
        获取小于等于当前交易日期的合法 stock_*.csv 文件列表
        自动排除 .bk 备份文件、_new 缓存文件等非标准文件
        """
        file_list = []
        if not os.path.exists(self._file_path_dir):
            return file_list

        # 1. 强制将 trade_date 转化为纯 8 位数字格式（去除 "-"、"/" 及空白字符）
        clean_trade_date = re.sub(r"\D", "", str(self.trade_date))

        # 正则精准匹配: 以 stock_ 开头，中间 8 位数字日期，以 .csv 结尾
        pattern = re.compile(r"^stock_(\d{8})\.csv$")

        for file in os.listdir(self._file_path_dir):
            match = pattern.match(file)
            if match:
                file_date = match.group(1)

                if file_date <= clean_trade_date:
                    file_list.append(self._file_path_dir / file)

        # 按 Path 对象按路径/文件名升序排序
        file_list.sort()
        return file_list

    def _earliest_row_date(self, path):
        """Return the 8-digit date of the first data row, or "" if unknown.

        Daily files hold a single date; the leading "fat" archive files are
        written in ascending date order, so their first row is their earliest
        (minimum) content date. This lets us decide relevance by content instead
        of by the file name, which is required because a fat file's name-date is
        its newest row, far later than its oldest row.
        """
        try:
            with open(path, newline="", encoding="utf-8") as handle:
                reader = csv.reader(handle)
                header = next(reader, None)
                if not header:
                    return ""
                try:
                    index = header.index("date")
                except ValueError:
                    return ""
                first = next(reader, None)
                if not first or index >= len(first):
                    return ""
                return re.sub(r"\D", "", str(first[index]))[:8]
        except (OSError, UnicodeDecodeError, csv.Error):
            return ""

    @property
    def get_relevant_history_files(self):
        """History files whose *content* reaches dates <= trade_date.

        Same as ``get_file_list`` (files whose name-date <= trade_date) plus the
        fat archive files whose name-date is after the cutoff but whose earliest
        content row is on/before it. Without this, a backtest ending inside a fat
        file's range would see no files at all, because the only file holding
        those dates is dropped by its (newer) name. For the latest trade_date no
        such file exists, so this equals ``get_file_list`` and is a no-op.
        """
        file_list = []
        if not os.path.exists(self._file_path_dir):
            return file_list

        clean_trade_date = re.sub(r"\D", "", str(self.trade_date))
        pattern = re.compile(r"^stock_(\d{8})\.csv$")

        for file in os.listdir(self._file_path_dir):
            match = pattern.match(file)
            if not match:
                continue
            path = self._file_path_dir / file
            if match.group(1) <= clean_trade_date:
                file_list.append(path)
                continue
            # Name-date is after the cutoff; keep only if content reaches back.
            earliest = self._earliest_row_date(path)
            if earliest and earliest <= clean_trade_date:
                file_list.append(path)

        file_list.sort()
        return file_list

    @classmethod
    def latest_stock_snapshot(cls, market):
        """Return the latest daily market data file and its date."""
        for path in reversed(cls("99991231", market).get_file_list):
            if path.is_file():
                try:
                    return path, date.fromisoformat(path.stem.removeprefix("stock_"))
                except ValueError:
                    continue
        return None, None

    @classmethod
    def latest_instruments(cls, market):
        """Read full symbols and names from the latest market file."""
        path, trade_date = cls.latest_stock_snapshot(market)
        instruments = {}
        if path:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    symbol = (row.get("symbol") or "").strip().upper()
                    if symbol:
                        instruments[symbol] = (row.get("name") or "").strip()
        return instruments, trade_date

    @classmethod
    def search_instruments(cls, market, query, *, etf_only=False):
        """Find symbols and names containing a search term."""
        key = _lookup_key(query)
        instruments, trade_date = cls.latest_instruments(market)
        matches = []
        for symbol, name in instruments.items():
            name_key = _lookup_key(name)
            # CN symbols encode the instrument type. US daily data names identify ETFs.
            if etf_only and not (symbol.startswith("ETF") if market == "cn" else "etf" in name_key):
                continue
            if key in _lookup_key(symbol) or key in name_key:
                matches.append((symbol, name))
        return sorted(matches), trade_date

    @classmethod
    def resolve_backtest_symbols(cls, market, terms):
        """Resolve company names and unprefixed CN codes using the market snapshot."""
        return cls._resolve_instrument_symbols(market, terms, allow_unlisted=True)

    @classmethod
    def resolve_analysis_symbols(cls, market, terms):
        """Resolve a requested list to distinct instruments in the market snapshot."""
        if not isinstance(terms, (list, tuple)):
            raise ValueError("Specify a list of stock or ETF symbols or names.")
        return cls._resolve_instrument_symbols(market, terms, allow_unlisted=False)

    @classmethod
    def resolve_analysis_instrument(cls, term, market=None, *, allow_unlisted=False):
        """Return the market and canonical analysis symbol from the daily instrument directory."""
        if not isinstance(term, str) or not term.strip() or len(term) > 160:
            raise ValueError("Enter a stock name or code.")
        code = _lookup_key(term).upper()
        if market is None and (CN_SYMBOL.fullmatch(code) or BARE_CN_CODE.fullmatch(code)):
            market = "cn"
        if market is not None:
            symbol, = cls._resolve_instrument_symbols(market, [term], allow_unlisted=allow_unlisted)
            return market, symbol

        matches = []
        for candidate in ("cn", "us"):
            try:
                symbol, = cls._resolve_instrument_symbols(candidate, [term], allow_unlisted=False)
            except InstrumentNotFound:
                continue
            matches.append((candidate, symbol))
        if len(matches) > 1:
            raise ValueError("The instrument matches both markets. Specify A-shares or US equities.")
        if not matches:
            raise InstrumentNotFound(f"No match for {term!r} in the latest CN or US market data. Enter the full symbol.")
        return matches[0]

    @classmethod
    def _resolve_instrument_symbols(cls, market, terms, *, allow_unlisted):
        if market not in ("cn", "us"):
            raise ValueError("Choose the CN or US market.")
        if not 1 <= len(terms) <= 100 or any(
            not isinstance(term, str) or not term.strip() or len(term) > 160 for term in terms
        ):
            raise ValueError("Enter 1 to 100 stock or ETF symbols or names.")
        instruments, _ = cls.latest_instruments(market)

        symbols = []
        for term in terms:
            key = _lookup_key(term)
            code = key.upper()
            if code in instruments:
                symbols.append(code)
                continue

            if market == "cn" and BARE_CN_CODE.fullmatch(code):
                matches = [(symbol, name) for symbol, name in instruments.items()
                           if CN_SYMBOL.fullmatch(symbol) and symbol.endswith(code)]
            else:
                names = [(symbol, name, _lookup_key(name)) for symbol, name in instruments.items() if name]
                matches = [(symbol, name) for symbol, name, name_key in names if name_key == key]
                if not matches:
                    # Explicit tickers may refer to securities absent from today's snapshot.
                    if allow_unlisted and ((market == "cn" and CN_SYMBOL.fullmatch(code)) or (
                        market == "us" and term.strip() == code and US_SYMBOL.fullmatch(code)
                    )):
                        symbols.append(code)
                        continue
                    matches = [(symbol, name) for symbol, name, name_key in names if key in name_key]
            if len(matches) > 1:
                raise AmbiguousBacktestSymbol(term, sorted(matches))
            if not matches:
                raise InstrumentNotFound(f"No match for {term!r} in the latest {market.upper()} market data. Enter the full symbol.")
            symbols.append(matches[0][0])
        return list(dict.fromkeys(symbols))

    """ 返回日数据文件列表，返回List """

    @property
    def get_gz_file_list(self):
        path_list = os.listdir(self._file_path_dir)
        file_list = []
        for file in path_list:
            """返回小于等于当前交易日期的文件列表"""
            if (
                re.search("gz_", file)
                and str(file).replace("gz_", "").replace(".csv", "") <= self.trade_date
            ):
                file_list.append(self._file_path_dir / file)
        file_list.sort()
        return file_list

    """ 返回策略数据文件路径 """

    @property
    def get_file_path_sta(self):
        return self._file_path_sta

    """ 返回股票板块文件路径 """

    @property
    def get_file_path_industry(self):
        return self._file_path_industry

    """ 返回股票仓位文件路径 """

    @property
    def get_file_path_position(self):
        return self._file_path_position

    @property
    def get_file_path_position_detail(self):
        return self._file_path_position_detail

    @property
    def get_file_path_trade(self):
        return self._file_path_trade

    @property
    def get_file_path_fixed_list(self):
        return self._file_path_fixed_list

    @property
    def get_file_path_dynamic_list(self):
        return self._file_path_dynamic_list

    @property
    def get_file_path_cash_asset(self):
        return self._file_path_cash_asset

    @property
    def get_file_path_actions_history(self):
        return self._file_path_actions_history
