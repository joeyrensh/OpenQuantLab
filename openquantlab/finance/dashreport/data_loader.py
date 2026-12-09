from __future__ import annotations
from collections import OrderedDict
import pickle
import pandas as pd
from typing import Dict, Iterable, Optional, Tuple
import copy
from sys import getsizeof
from threading import Lock
from finance import FINANCE_ROOT
from finance.utility.toolkit import ToolKit


class ReportDataLoader:
    """
    Dash 报告页面数据统一加载器（mtime-aware LRU）
    """

    DATA_PATH = FINANCE_ROOT / "data"
    CACHE_PATH = FINANCE_ROOT / "cache"
    MAX_CACHED_DATASETS = 24
    MAX_DATASET_CACHE_BYTES = 64 * 1024**2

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
            "ERP",
            "SHARPE RATIO",
            "SORTINO RATIO",
            "MAX DD",
            "STRATEGY CNT",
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
            "STRATEGY",
        ],
        "formats": {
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
            "ERP": ("float",),
            "SHARPE RATIO": ("float",),
            "SORTINO RATIO": ("float",),
            "MAX DD": ("ratio",),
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
            "TOTAL VALUE": ("float",),
            "PE": ("float",),
            "ERP": ("float",),
            "BASE": ("float",),
            "ADJBASE": ("float",),
            "PNL": ("int", "format"),
            "PNL RATIO": ("ratio", "format"),
            "HIS DAYS": ("int",),
        },
    }

    CNETF_SCHEMA = {
        "columns": [
            "IDX",
            "SYMBOL",
            "NAME",
            "TOTAL VALUE",
            "OPEN DATE",
            "BASE",
            "ADJBASE",
            "PNL",
            "PNL RATIO",
            "AVG TRANS",
            "AVG DAYS",
            "WIN RATE",
            "TOTAL PNL RATIO",
            "STRATEGY",
        ],
        "formats": {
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
        },
    }

    @staticmethod
    def _apply_schema(df: pd.DataFrame, schema: dict) -> Dict[str, object]:
        """
        统一处理：
        - IDX
        - 列裁剪 / 顺序
        - 返回 df + columns + formats
        """
        if df.empty:
            return {
                "df": df,
                "columns": schema["columns"],
                "formats": schema["formats"],
            }

        df["IDX"] = df.index

        df = df[schema["columns"]]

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
            usecols=[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 16],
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
        path = ReportDataLoader.DATA_PATH / f"{prefix}_stockdetail.csv"
        if not path.exists():
            return ReportDataLoader._apply_schema(
                pd.DataFrame(),
                ReportDataLoader.DETAIL_SCHEMA,
            )

        df = pd.read_csv(
            path,
            usecols=range(1, 22),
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

        return ReportDataLoader._apply_schema(
            df,
            ReportDataLoader.DETAIL_SCHEMA,
        )

    @staticmethod
    def _load_detail_short(prefix: str) -> Dict[str, object]:
        path = ReportDataLoader.DATA_PATH / f"{prefix}_stockdetail_short.csv"
        if not path.exists():
            return ReportDataLoader._apply_schema(
                pd.DataFrame(),
                ReportDataLoader.DETAIL_SHORT_SCHEMA,
            )

        df = pd.read_csv(
            path,
            usecols=range(1, 15),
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

        return ReportDataLoader._apply_schema(
            df,
            ReportDataLoader.DETAIL_SHORT_SCHEMA,
        )

    @staticmethod
    def _load_cnetf(prefix: str) -> Dict[str, object]:
        path = ReportDataLoader.DATA_PATH / f"{prefix}etf.csv"
        if not path.exists():
            return ReportDataLoader._apply_schema(
                pd.DataFrame(),
                ReportDataLoader.CNETF_SCHEMA,
            )

        df = pd.read_csv(
            path,
            usecols=range(1, 14),
            dtype={
                "SYMBOL": str,
                "NAME": str,
                "TOTAL VALUE": float,
                "OPEN DATE": str,
                "BASE": float,
                "ADJBASE": float,
                "PNL": float,
                "PNL RATIO": float,
                "AVG TRANS": float,
                "AVG DAYS": float,
                "WIN RATE": float,
                "TOTAL PNL RATIO": float,
                "STRATEGY": str,
            },
        )

        return ReportDataLoader._apply_schema(
            df,
            ReportDataLoader.CNETF_SCHEMA,
        )
