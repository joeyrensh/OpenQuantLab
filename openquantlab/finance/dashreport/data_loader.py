from __future__ import annotations
from collections import OrderedDict
import os
import pickle
import re
import pandas as pd
from typing import Dict, Iterable, Optional, Tuple
import copy
from sys import getsizeof
from threading import Lock
from finance import FINANCE_ROOT
from finance.utility.app_config import get_positive_config_int
from finance.utility.toolkit import ToolKit


ETF_EXCLUDED_COLUMNS = frozenset({"IND", "PE", "ERP"})


class ReportDataLoader:
    """
    Dash 报告页面数据统一加载器（mtime-aware LRU）
    """

    DATA_PATH = FINANCE_ROOT / "data"
    CACHE_PATH = FINANCE_ROOT / "cache"
    # Dash in-memory dataset cache bounds; defaults equal the previous literals (24, 64 MiB).
    MAX_CACHED_DATASETS = get_positive_config_int("dash", "cache_max_datasets", 24)
    MAX_DATASET_CACHE_BYTES = get_positive_config_int("dash", "cache_max_bytes", 64 * 1024**2)

    _dataset_cache = OrderedDict()
    _dataset_cache_lock = Lock()

    # =========================
    # Table schemas（唯一真源）
    # =========================
    CATEGORY_SCHEMA = {
        "columns": [
            "IDX",
            "IND",
            "PROFIT TREND",
            "OPEN",
            "L5 OPEN",
            "L5 CLOSE",
            "PE",
            "ERP",
            "PNL RATIO",
            "WIN RATE",
            "LRATIO",
            "PROFIT",
            "AVG TRANS",
            "AVG DAYS",
        ],
        "formats": {
            "IDX": ("int",),
            "OPEN": ("int",),
            "L5 OPEN": ("int",),
            "L5 CLOSE": ("int",),
            "LRATIO": ("ratio",),
            "PROFIT": ("int", "format"),
            "PNL RATIO": ("ratio", "format"),
            "AVG TRANS": ("float",),
            "AVG DAYS": ("float",),
            "WIN RATE": ("ratio", "format"),
            "PE": ("float",),
            "ERP": ("float",),
        },
    }

    DETAIL_SCHEMA = {
        "columns": [
            "IDX",
            "SYMBOL",
            "IND",
            "NAME",
            "TOTAL VALUE",
            "PE",
            "DIVIDEND",
            "ERP",
            "SHARPE RATIO",
            "SORTINO RATIO",
            "MAX DD",
            "DAILY RETURN",
            "OPEN DATE",
            "BASE",
            "ADJBASE",
            "PNL",
            "PNL RATIO",
            "AVG TRANS",
            "AVG DAYS",
            "WIN RATE",
            "TOTAL PNL RATIO",
            "STRATEGY CNT",
            "STRATEGY",
        ],
        "formats": {
            "IDX": ("int",),
            "BASE": ("float",),
            "ADJBASE": ("float",),
            "PNL": ("int", "format"),
            "AVG TRANS": ("int",),
            "AVG DAYS": ("float",),
            "PNL RATIO": ("ratio", "format"),
            "WIN RATE": ("ratio", "format"),
            "TOTAL PNL RATIO": ("ratio", "format"),
            "OPEN DATE": ("date", "format"),
            "TOTAL VALUE": ("float",),
            "PE": ("float",),
            "DIVIDEND": ("percent_signed",),
            "ERP": ("float",),
            "SHARPE RATIO": ("float",),
            "SORTINO RATIO": ("float",),
            "MAX DD": ("ratio",),
            "STRATEGY CNT": ("int",),
        },
    }

    DETAIL_SHORT_SCHEMA = {
        "columns": [
            "IDX",
            "SYMBOL",
            "IND",
            "NAME",
            "TOTAL VALUE",
            "PE",
            "DIVIDEND",
            "ERP",
            "OPEN DATE",
            "CLOSE DATE",
            "BASE",
            "ADJBASE",
            "PNL",
            "PNL RATIO",
            "HIS DAYS",
            "STRATEGY",
        ],
        "formats": {
            "IDX": ("int",),
            "TOTAL VALUE": ("float",),
            "PE": ("float",),
            "DIVIDEND": ("percent_signed",),
            "ERP": ("float",),
            "BASE": ("float",),
            "ADJBASE": ("float",),
            "PNL": ("int", "format"),
            "PNL RATIO": ("ratio", "format"),
            "HIS DAYS": ("int",),
        },
    }

    CNETF_SCHEMA = {
        "columns": [column for column in DETAIL_SCHEMA["columns"] if column not in ETF_EXCLUDED_COLUMNS],
        "formats": {column: spec for column, spec in DETAIL_SCHEMA["formats"].items()
                    if column not in ETF_EXCLUDED_COLUMNS},
    }

    TABLE_SCHEMAS = {
        "category": CATEGORY_SCHEMA, "detail": DETAIL_SCHEMA,
        "detail_short": DETAIL_SHORT_SCHEMA, "cn_etf": CNETF_SCHEMA,
    }

    # Dividend yield (TTM) cache: base market -> (mtime signature, {symbol: percent number}).
    # Keyed by the actions file + latest snapshot file mtimes so a data refresh invalidates it.
    # Uses its own lock: _load_dataset holds _dataset_cache_lock while the loaders run, and the
    # loaders call dividend_yield_map, so reusing that (non-reentrant) lock would deadlock.
    _dividend_cache: Dict[str, Tuple[tuple, Dict[str, float]]] = {}
    _dividend_cache_lock = Lock()

    @staticmethod
    def _base_market(prefix: str) -> str:
        """Map a table prefix (cn_dynamic, us_special, cn, ...) to its stockinfo market dir."""
        return "us" if str(prefix).startswith("us") else "cn"

    @classmethod
    def dividend_yield_map(cls, prefix: str) -> Dict[str, float]:
        """Trailing-12-month cash dividend per share / latest close, as a percent number.

        ``4.41`` means 4.41%. The value is deliberately numeric: the strategy tables are read
        by MCP with ``copy_data=False``, so a pre-formatted ``"4.41%"`` string would make the
        column unfilterable and sort it lexicographically. The ``percent_signed`` column
        format adds the ``%`` at display time.

        Reads the corporate-actions snapshot (``{m}_stock_actions_history.csv`` -- the
        un-suffixed base file is the latest, matching the backtest loader) and the newest
        daily market file for the current price. A symbol with no trailing dividend, no
        price, or any read failure is simply absent, so it renders as ``"-"``.
        """
        base = cls._base_market(prefix)
        info_dir = FINANCE_ROOT / f"{base}stockinfo"
        actions_path = info_dir / f"{base}_stock_actions_history.csv"
        snapshot_path = cls._latest_snapshot_path(info_dir)
        if snapshot_path is None:
            return {}
        try:
            signature = (
                os.stat(actions_path).st_mtime_ns if actions_path.exists() else -1,
                os.stat(snapshot_path).st_mtime_ns,
            )
        except OSError:
            signature = (-1, -1)
        cached = cls._dividend_cache.get(base)
        if cached is not None and cached[0] == signature:
            return cached[1]

        yields = cls._compute_dividend_yield_map(actions_path, snapshot_path)
        with cls._dividend_cache_lock:
            cls._dividend_cache[base] = (signature, yields)
        return yields

    @staticmethod
    def _latest_snapshot_path(info_dir):
        """Newest ``stock_{YYYYMMDD}.csv`` daily snapshot in a market's stockinfo dir."""
        latest = None
        latest_key = ""
        try:
            entries = os.listdir(info_dir)
        except OSError:
            return None
        for name in entries:
            match = re.fullmatch(r"stock_(\d{8})\.csv", name)
            if match and match.group(1) > latest_key:
                latest_key = match.group(1)
                latest = info_dir / name
        return latest

    @staticmethod
    def _compute_dividend_yield_map(actions_path, snapshot_path) -> Dict[str, float]:
        try:
            snapshot = pd.read_csv(snapshot_path, usecols=["symbol", "close"], dtype={"symbol": str})
        except (OSError, ValueError, pd.errors.ParserError, pd.errors.EmptyDataError):
            return {}
        if snapshot.empty or "close" not in snapshot:
            return {}
        snapshot["symbol"] = snapshot["symbol"].astype(str).str.strip().str.upper()
        snapshot["close"] = pd.to_numeric(snapshot["close"], errors="coerce")
        close = (
            snapshot.dropna(subset=["close"])
            .groupby("symbol")["close"]
            .last()
        )
        close = close[close > 0]
        if close.empty:
            return {}

        as_of = pd.to_datetime(str(snapshot_path.stem.removeprefix("stock_")), format="%Y%m%d", errors="coerce")
        if pd.isna(as_of):
            return {}
        window_start = as_of - pd.Timedelta(days=365)

        try:
            actions = pd.read_csv(
                actions_path, usecols=["symbol", "date", "dividend"], dtype={"symbol": str, "date": str}
            )
        except (OSError, ValueError, KeyError, pd.errors.ParserError, pd.errors.EmptyDataError):
            return {}
        if actions.empty:
            return {}
        actions["symbol"] = actions["symbol"].astype(str).str.strip().str.upper()
        actions["dividend"] = pd.to_numeric(actions["dividend"], errors="coerce").fillna(0.0)
        action_dates = pd.to_datetime(actions["date"], errors="coerce")
        actions = actions[(action_dates > window_start) & (action_dates <= as_of) & (actions["dividend"] > 0)]
        if actions.empty:
            return {}
        per_share = actions.groupby("symbol")["dividend"].sum()

        # Stored as a plain percent number (4.41 means 4.41%). Formatting is the presentation
        # layer's job: MCP query_table/query_strategy_data read this same frame with
        # copy_data=False, and a "4.41%" string there makes the column unfilterable
        # (pd.to_numeric -> all NaN -> the mask is empty) and sorted lexicographically
        # ("10.00%" before "9.00%").
        yields: Dict[str, float] = {}
        for symbol, amount in per_share.items():
            price = close.get(symbol)
            if price is None or pd.isna(price) or price <= 0 or amount <= 0:
                continue
            yields[symbol] = round(amount / float(price) * 100, 2)
        return yields

    @staticmethod
    def _attach_dividend(df: pd.DataFrame, prefix: str) -> pd.DataFrame:
        """Add a numeric ``DIVIDEND`` column in percent units (4.41 means 4.41%), NaN when absent.

        Kept numeric on purpose so the shared frame stays filterable and sortable for MCP.
        The table schema declares ``("percent_signed",)``, which renders "x.xx%" and "-" for
        missing values in Dash and hands the same hint to the chat client.
        """
        if "SYMBOL" not in df.columns:
            df["DIVIDEND"] = float("nan")
            return df
        yields = ReportDataLoader.dividend_yield_map(prefix)
        normalized = df["SYMBOL"].astype(str).str.strip().str.upper()
        df["DIVIDEND"] = pd.to_numeric(normalized.map(yields), errors="coerce")
        return df

    @staticmethod
    def _apply_schema(df: pd.DataFrame, schema: dict) -> Dict[str, object]:
        """
        统一处理：
        - IDX
        - 列裁剪 / 顺序
        - 返回 df + columns + formats
        """
        df = df.assign(IDX=df.index).reindex(columns=schema["columns"])

        return {
            "df": df,
            "columns": schema["columns"],
            "formats": schema["formats"],
        }

    # =========================================================
    # 对外入口（默认返回调用方独立的数据副本）
    # =========================================================
    @staticmethod
    def load(
        prefix: str,
        datasets: Optional[Iterable[str]] = None,
        *,
        copy_data: bool = True,
    ) -> Dict[str, object]:
        """Load datasets. Use copy_data=False only when the caller never mutates them."""
        datasets_key = ReportDataLoader._normalize_datasets(datasets)
        loaders = {
            "overall": ReportDataLoader._load_overall,
            "annual_return": ReportDataLoader._load_annual_return,
            "heatmap": ReportDataLoader._load_heatmap,
            "strategy": ReportDataLoader._load_strategy,
            "trade": ReportDataLoader._load_trade_info,
            "pnl_trend": ReportDataLoader._load_pnl_trend,
            "industry_position": ReportDataLoader._load_industry_position,
            "industry_profit": ReportDataLoader._load_industry_profit,
            "category": ReportDataLoader._load_category,
            "detail": ReportDataLoader._load_detail,
            "detail_short": ReportDataLoader._load_detail_short,
            "cn_etf": ReportDataLoader._load_cnetf,
        }
        ranged_datasets = {"strategy", "trade", "pnl_trend"}
        chart_time_range = None
        if ranged_datasets.intersection(datasets_key):
            chart_time_range = ToolKit.get_config(
                "chart_display.chart_time_range", default=120
            )

        result: Dict[str, object] = {}
        for name in datasets_key:
            source = "heatmap" if name == "industry_strength" else name
            if source in loaders:
                kwargs = {"limit": chart_time_range} if source in ranged_datasets else {}
                data = ReportDataLoader._load_dataset(
                    prefix, source, loaders[source], kwargs
                )
                result[name] = copy.deepcopy(data) if copy_data else data
        return result

    @classmethod
    def _load_dataset(cls, prefix, dataset, loader, kwargs):
        key = (prefix, dataset)
        with cls._dataset_cache_lock:
            signature = (cls._mtime_signature(prefix, dataset), kwargs)
            cached = cls._dataset_cache.pop(key, None)
            if cached is not None and cached[0] == signature:
                cls._dataset_cache[key] = cached
                return cached[1]
            del cached

            data = loader(prefix, **kwargs)
            size = cls._dataset_bytes(data)
            if size <= cls.MAX_DATASET_CACHE_BYTES:
                total = size + sum(entry[2] for entry in cls._dataset_cache.values())
                while cls._dataset_cache and (
                    len(cls._dataset_cache) >= cls.MAX_CACHED_DATASETS
                    or total > cls.MAX_DATASET_CACHE_BYTES
                ):
                    _, (_, _, removed_size) = cls._dataset_cache.popitem(last=False)
                    total -= removed_size
                cls._dataset_cache[key] = (signature, data, size)
            return data

    @staticmethod
    def _dataset_bytes(data):
        if isinstance(data, pd.DataFrame):
            return int(data.memory_usage(deep=True).sum())
        if isinstance(data, pd.Series):
            return int(data.memory_usage(deep=True))
        if isinstance(data, dict):
            return getsizeof(data) + sum(
                getsizeof(key) + ReportDataLoader._dataset_bytes(value)
                for key, value in data.items()
            )
        if isinstance(data, (list, tuple)):
            return getsizeof(data) + sum(
                ReportDataLoader._dataset_bytes(value) for value in data
            )
        return getsizeof(data)

    # =========================================================
    # datasets 规范化
    # =========================================================
    @staticmethod
    def _normalize_datasets(
        datasets: Optional[Iterable[str]],
    ) -> Tuple[str, ...]:

        if datasets is None:
            return tuple(
                sorted(
                    (
                        "overall",
                        "annual_return",
                        "heatmap",
                        "industry_strength",
                        "strategy",
                        "trade",
                        "pnl_trend",
                        "industry_position",
                        "industry_profit",
                        "category",
                        "detail",
                        "detail_short",
                        "cn_etf",
                    )
                )
            )
        return tuple(sorted(datasets))

    # =========================================================
    # mtime 签名（cache 失效关键）
    # =========================================================
    @staticmethod
    def _mtime_signature(
        prefix: str,
        dataset: str,
    ) -> Tuple[Tuple[str, int, int], ...]:
        files = [FINANCE_ROOT / "utility" / "scoring_weights.json"]
        files.extend(ReportDataLoader._dataset_files(prefix, dataset))

        sig = []
        for path in files:
            try:
                file_stat = path.stat()
                sig.append((str(path), file_stat.st_mtime_ns, file_stat.st_size))
            except FileNotFoundError:
                sig.append((str(path), -1, -1))

        return tuple(sorted(sig))

    @staticmethod
    def _dataset_files(prefix: str, dataset: str):

        D = ReportDataLoader.DATA_PATH
        C = ReportDataLoader.CACHE_PATH

        mapping = {
            "overall": [D / f"{prefix}_df_result.csv"],
            "heatmap": [D / f"{prefix}_pd_calendar_heatmap.csv"],
            "industry_strength": [D / f"{prefix}_pd_calendar_heatmap.csv"],
            "strategy": [D / f"{prefix}_pd_strategy_tracking_lstndays.csv"],
            "trade": [D / f"{prefix}_pd_trade_info_lstndays.csv"],
            "pnl_trend": [D / f"{prefix}_pd_topn_industry_profit_trend.csv"],
            "industry_position": [D / f"{prefix}_pd_topn_industry.csv"],
            "industry_profit": [D / f"{prefix}_pd_topn_profit_industry.csv"],
            "category": [D / f"{prefix}_category.csv"],
            "detail": [D / f"{prefix}_stockdetail.csv"],
            "detail_short": [D / f"{prefix}_stockdetail_short.csv"],
            "cn_etf": [D / f"{prefix}etf.csv"],
        }

        # Holdings tables carry a computed DIVIDEND column, so their cache signature must also
        # watch the corporate-actions file and the latest market snapshot that feed it.
        if dataset in ("detail", "detail_short", "cn_etf"):
            info_dir = FINANCE_ROOT / f"{ReportDataLoader._base_market(prefix)}stockinfo"
            base = ReportDataLoader._base_market(prefix)
            mapping[dataset] = [
                *mapping[dataset],
                info_dir / f"{base}_stock_actions_history.csv",
                ReportDataLoader._latest_snapshot_path(info_dir) or (info_dir / "_missing"),
            ]

        if dataset == "annual_return":
            overall = D / f"{prefix}_df_result.csv"
            if not overall.exists():
                return []
            try:
                df = pd.read_csv(overall, usecols=[4], nrows=1)
                trade_date = str(df.iloc[0, 0]).replace("-", "")
                return [
                    overall,
                    C / f"pnl_{prefix}_{trade_date}.pkl",
                ]
            except Exception:
                return [overall]

        return mapping.get(dataset, [])

    # =========================================================
    # 数据加载器（dtype 全部就地定义）
    # =========================================================
    @staticmethod
    def _load_overall(prefix: str) -> pd.DataFrame:
        path = ReportDataLoader.DATA_PATH / f"{prefix}_df_result.csv"

        if not path.exists():
            return pd.DataFrame(
                columns=["cash", "final_value", "stock_cnt", "end_date"]
            )

        df = pd.read_csv(
            path,
            usecols=[1, 2, 3, 4],
            dtype={
                "cash": "float64",
                "final_value": "float64",
                "stock_cnt": "Int64",
                "end_date": "string",
            },
        )

        if df.empty or pd.isna(df.at[0, "stock_cnt"]) or df.at[0, "stock_cnt"] <= 0:
            df.at[0, "stock_cnt"] = 1

        return df

    @staticmethod
    def _load_annual_return(prefix: str):
        overall = ReportDataLoader._load_overall(prefix)
        if overall.empty:
            return None

        trade_date = str(overall.at[0, "end_date"]).replace("-", "")
        pkl = ReportDataLoader.CACHE_PATH / f"pnl_{prefix}_{trade_date}.pkl"

        if not pkl.exists():
            return None

        with open(pkl, "rb") as f:
            return pickle.load(f)

    @staticmethod
    def _safe_csv(filename: str) -> pd.DataFrame:
        path = ReportDataLoader.DATA_PATH / filename
        return pd.read_csv(path) if path.exists() else pd.DataFrame()

    @staticmethod
    def _filter_by_date_range(
        df: pd.DataFrame, date_col: str, limit: int
    ) -> pd.DataFrame:
        """根据唯一日期截取最新的 limit 个交易日内包含的所有记录，并按日期升序恢复"""
        if df.empty or date_col not in df.columns or limit <= 0:
            return df

        # 1. 提取去重后的日期列表，转换为 datetime 统一排序
        unique_dates = df[date_col].drop_duplicates()
        temp_unique = pd.to_datetime(unique_dates, errors="coerce")

        # 2. 拿到最新 limit 个唯一的日期（保持原有格式/值）
        latest_unique_dates = unique_dates.loc[
            temp_unique.sort_values(ascending=False).head(limit).index
        ]

        # 3. 筛选包含这些日期的所有行记录
        filtered_df = df[df[date_col].isin(latest_unique_dates)].copy()

        # 4. 按日期升序排序并重置索引，确保图标按时间轴从左到右正常展示
        return filtered_df.sort_values(
            by=date_col, ascending=True, kind="stable"
        ).reset_index(drop=True)

    @staticmethod
    def _load_heatmap(prefix: str) -> pd.DataFrame:
        return ReportDataLoader._safe_csv(f"{prefix}_pd_calendar_heatmap.csv")

    @staticmethod
    def _load_strategy(prefix: str, limit: int = 120) -> pd.DataFrame:
        df = ReportDataLoader._safe_csv(f"{prefix}_pd_strategy_tracking_lstndays.csv")
        return ReportDataLoader._filter_by_date_range(df, date_col="date", limit=limit)

    @staticmethod
    def _load_trade_info(prefix: str, limit: int = 120) -> pd.DataFrame:
        df = ReportDataLoader._safe_csv(f"{prefix}_pd_trade_info_lstndays.csv")
        return ReportDataLoader._filter_by_date_range(
            df, date_col="buy_date", limit=limit
        )

    @staticmethod
    def _load_pnl_trend(prefix: str, limit: int = 120) -> pd.DataFrame:
        df = ReportDataLoader._safe_csv(f"{prefix}_pd_topn_industry_profit_trend.csv")
        return ReportDataLoader._filter_by_date_range(
            df, date_col="buy_date", limit=limit
        )

    @staticmethod
    def _load_industry_position(prefix: str) -> pd.DataFrame:
        return ReportDataLoader._safe_csv(f"{prefix}_pd_topn_industry.csv")

    @staticmethod
    def _load_industry_profit(prefix: str) -> pd.DataFrame:
        return ReportDataLoader._safe_csv(f"{prefix}_pd_topn_profit_industry.csv")

    @staticmethod
    def _load_category(prefix: str) -> Dict[str, object]:
        path = ReportDataLoader.DATA_PATH / f"{prefix}_category.csv"
        if not path.exists():
            return ReportDataLoader._apply_schema(
                pd.DataFrame(),
                ReportDataLoader.CATEGORY_SCHEMA,
            )

        df = pd.read_csv(
            path,
            usecols=lambda column: column != "IDX" and column in ReportDataLoader.CATEGORY_SCHEMA["columns"],
            dtype={
                "IND": "string",
                "OPEN": "int64",
                "L5 OPEN": "int64",
                "L5 CLOSE": "int64",
                "PE": "string",
                "ERP": "string",
                "PROFIT": "float64",
                "PNL RATIO": "float64",
                "LRATIO": "float64",
                "AVG TRANS": "float64",
                "AVG DAYS": "float64",
                "WIN RATE": "float64",
                "PROFIT TREND": "string",
            },
        )

        return ReportDataLoader._apply_schema(
            df,
            ReportDataLoader.CATEGORY_SCHEMA,
        )

    @staticmethod
    def _load_detail(prefix: str) -> Dict[str, object]:
        return ReportDataLoader._load_holdings(
            f"{prefix}_stockdetail.csv", ReportDataLoader.DETAIL_SCHEMA, prefix
        )

    @staticmethod
    def _load_holdings(filename: str, schema: dict, prefix: str = None) -> Dict[str, object]:
        path = ReportDataLoader.DATA_PATH / filename
        if not path.exists():
            result = ReportDataLoader._apply_schema(pd.DataFrame(), schema)
            ReportDataLoader._attach_dividend(result["df"], prefix)
            return result

        df = pd.read_csv(
            path,
            usecols=lambda column: column != "IDX" and column in schema["columns"],
            dtype={
                "SYMBOL": "string",
                "IND": "string",
                "NAME": "string",
                "TOTAL VALUE": "float64",
                "PE": "string",
                "ERP": "string",
                "SHARPE RATIO": "float64",
                "SORTINO RATIO": "float64",
                "MAX DD": "float64",
                "STRATEGY CNT": "float64",
                "DAILY RETURN": "string",
                "OPEN DATE": "string",
                "BASE": "float64",
                "ADJBASE": "float64",
                "PNL": "float64",
                "PNL RATIO": "float64",
                "AVG TRANS": "float64",
                "AVG DAYS": "float64",
                "WIN RATE": "float64",
                "TOTAL PNL RATIO": "float64",
                "STRATEGY": "string",
            },
        )

        result = ReportDataLoader._apply_schema(df, schema)
        ReportDataLoader._attach_dividend(result["df"], prefix)
        return result

    @staticmethod
    def _load_detail_short(prefix: str) -> Dict[str, object]:
        path = ReportDataLoader.DATA_PATH / f"{prefix}_stockdetail_short.csv"
        if not path.exists():
            result = ReportDataLoader._apply_schema(
                pd.DataFrame(),
                ReportDataLoader.DETAIL_SHORT_SCHEMA,
            )
            ReportDataLoader._attach_dividend(result["df"], prefix)
            return result

        df = pd.read_csv(
            path,
            usecols=lambda column: column != "IDX" and column in ReportDataLoader.DETAIL_SHORT_SCHEMA["columns"],
            dtype={
                "SYMBOL": "string",
                "IND": "string",
                "NAME": "string",
                "TOTAL VALUE": "float64",
                "PE": "string",
                "ERP": "string",
                "OPEN DATE": "string",
                "CLOSE DATE": "string",
                "BASE": "float64",
                "ADJBASE": "float64",
                "PNL": "float64",
                "PNL RATIO": "float64",
                "HIS DAYS": "float64",
                "STRATEGY": "string",
            },
        )

        result = ReportDataLoader._apply_schema(
            df,
            ReportDataLoader.DETAIL_SHORT_SCHEMA,
        )
        ReportDataLoader._attach_dividend(result["df"], prefix)
        return result

    @staticmethod
    def _load_cnetf(prefix: str) -> Dict[str, object]:
        return ReportDataLoader._load_holdings(
            f"{prefix}etf.csv", ReportDataLoader.CNETF_SCHEMA, prefix
        )
