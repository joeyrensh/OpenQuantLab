#!/usr/bin/env python3
# -*- coding: UTF-8 -*-

"""Build and email a scored daily report for CN/US dynamic strategy holdings."""

import copy
import html
import json
import re
import time
from urllib.parse import urlparse

import pandas as pd
from ruamel.yaml import YAML

from finance import FINANCE_ROOT
from finance.utility.email_uti import MyEmail
from finance.utility.llm_client import (
    LLMResponseError,
    configure_structured_output,
    get_llm_feature_settings,
    get_llm_settings,
    load_llm_prompt,
    request_llm,
)
from finance.utility.portfolio_metrics import (
    load_strategy_history,
    summarize_lifetime_position_pnl,
)
from finance.utility.tickerinfo import TickerInfo


class DynamicMarketReport:
    def __init__(self, market, trade_date):
        self.market = market
        self.base_market = market.split("_")[0]
        self.trade_date = pd.to_datetime(trade_date).strftime("%Y-%m-%d")
        self.ticker_trade_date = pd.to_datetime(trade_date).strftime("%Y%m%d")
        yaml = YAML(typ="safe")
        conf_dir = FINANCE_ROOT / "conf"
        self.analysis = yaml.load((conf_dir / "market_report_analysis.yaml").read_text())
        self.format = yaml.load((conf_dir / "market_report_format.yaml").read_text())

    @staticmethod
    def _progress(message):
        print(f"[动态研判] {message}", flush=True)

    @staticmethod
    def _number(value):
        try:
            result = float(value)
            return result if pd.notna(result) else None
        except (TypeError, ValueError):
            return None

    @classmethod
    def _json_schema_errors(cls, value, schema, path=()):
        """Validate the JSON Schema subset used by market_report_analysis.yaml."""
        errors = []
        value_type = schema.get("type")
        valid_types = {
            "object": isinstance(value, dict),
            "array": isinstance(value, list),
            "string": isinstance(value, str),
            "number": isinstance(value, (int, float)) and not isinstance(value, bool),
            "integer": isinstance(value, int) and not isinstance(value, bool),
            "boolean": isinstance(value, bool),
        }
        expected_types = value_type if isinstance(value_type, list) else [value_type]
        if value_type and not any(valid_types.get(kind, False) for kind in expected_types):
            errors.append(".".join(map(str, path)) or "$type")
            return errors

        if "enum" in schema and value not in schema["enum"]:
            errors.append(".".join(map(str, path)) or "$enum")
        if isinstance(value, str):
            if len(value) < schema.get("minLength", 0):
                errors.append(".".join(map(str, path)) or "$minLength")
            if "pattern" in schema and not re.search(schema["pattern"], value):
                errors.append(".".join(map(str, path)) or "$pattern")
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in schema and value < schema["minimum"]:
                errors.append(".".join(map(str, path)) or "$minimum")
            if "maximum" in schema and value > schema["maximum"]:
                errors.append(".".join(map(str, path)) or "$maximum")
        elif isinstance(value, list):
            if len(value) < schema.get("minItems", 0):
                errors.append(".".join(map(str, path)) or "$minItems")
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                errors.append(".".join(map(str, path)) or "$maxItems")
            item_schema = schema.get("items")
            if isinstance(item_schema, dict):
                for index, item in enumerate(value):
                    errors.extend(
                        cls._json_schema_errors(item, item_schema, (*path, index))
                    )
        elif isinstance(value, dict):
            properties = schema.get("properties", {})
            for field in schema.get("required", []):
                if field not in value:
                    errors.append(".".join(map(str, (*path, field))) + "(missing)")
            for field, item in value.items():
                if field in properties:
                    errors.extend(
                        cls._json_schema_errors(
                            item, properties[field], (*path, field)
                        )
                    )
                elif schema.get("additionalProperties") is False:
                    errors.append(".".join(map(str, (*path, field))) + "(unexpected)")
        return errors

    @staticmethod
    def _parse_industry(value):
        """Parse main-strategy IND such as Industry<span>↑3</span>/12."""
        raw = "" if value is None or pd.isna(value) else str(value)
        plain = html.unescape(re.sub(r"<[^>]*>", "", raw))
        arrow = re.search(r"([↑↓])\s*(\d+)", plain)
        rank = re.search(r"/\s*(\d+)\s*$", plain)
        industry = re.sub(r"[↑↓]\s*\d+", "", plain)
        industry = re.sub(r"/\s*\d+\s*$", "", industry).strip()
        change = None
        if arrow:
            magnitude = int(arrow.group(2))
            # IND arrows encode the 5-day ranking change relative to the 10-day rank.
            change = magnitude if arrow.group(1) == "↑" else -magnitude
        return {
            "industry": industry or None,
            "industry_rank_10d": int(rank.group(1)) if rank else None,
            "industry_rank_improvement_5d": change,
        }

    @staticmethod
    def _percentile_score(value, distribution, higher_is_better=True):
        valid = [item for item in distribution if item is not None and pd.notna(item)]
        if value is None or pd.isna(value) or not valid:
            return None
        count = len(valid)
        if count == 1:
            return 50.0
        less = sum(item < value for item in valid)
        equal = sum(item == value for item in valid)
        rank = less + (equal + 1) / 2
        score = 100 * (rank - 1) / (count - 1)
        return score if higher_is_better else 100 - score

    def _read_csv(self, filename):
        path = FINANCE_ROOT / "data" / filename
        if not path.exists():
            return pd.DataFrame()
        return pd.read_csv(path, low_memory=False)

    def _load_industry_context(self):
        """Summarize the strategy's daily industry contribution and PnL snapshots."""
        by_industry = {}
        summary = {}
        topn_days = 0
        as_of = pd.Timestamp(self.trade_date)

        heatmap = self._read_csv(f"{self.base_market}_pd_calendar_heatmap.csv")
        if {"date", "industry_top3", "s_pnl"}.issubset(heatmap.columns):
            heatmap["date"] = pd.to_datetime(heatmap["date"], errors="coerce")
            heatmap["s_pnl"] = pd.to_numeric(heatmap["s_pnl"], errors="coerce")
            heatmap = heatmap[
                heatmap["date"].le(as_of)
            ].dropna(subset=["date", "s_pnl"]).sort_values("date")
            heatmap = heatmap.drop_duplicates("date", keep="last").tail(25)
            top3_count, top1_count = {}, {}
            for value in heatmap["industry_top3"].fillna(""):
                industries = [item.strip() for item in str(value).split(",") if item.strip()]
                if industries:
                    top1_count[industries[0]] = top1_count.get(industries[0], 0) + 1
                for industry in set(industries[:3]):
                    top3_count[industry] = top3_count.get(industry, 0) + 1

            days = len(heatmap)
            summary["heatmap_days"] = days
            for industry in set(top3_count) | set(top1_count):
                by_industry.setdefault(industry, {}).update(
                    {
                        "industry_heatmap_top3_count": top3_count.get(industry, 0),
                        "industry_heatmap_top1_count": top1_count.get(industry, 0),
                        "industry_heatmap_top3_rate": (
                            top3_count.get(industry, 0) / days if days else None
                        ),
                    }
                )
        trend = self._read_csv(f"{self.base_market}_pd_topn_industry_profit_trend.csv")
        if {"buy_date", "industry", "symbol", "pnl"}.issubset(trend.columns):
            trend["buy_date"] = pd.to_datetime(trend["buy_date"], errors="coerce")
            trend["pnl"] = pd.to_numeric(trend["pnl"], errors="coerce")
            trend["industry"] = trend["industry"].astype("string").str.strip()
            trend["symbol"] = trend["symbol"].astype("string").str.strip()
            trend = trend[
                trend["buy_date"].le(as_of)
                & trend["industry"].notna()
                & trend["symbol"].notna()
                & trend["symbol"].ne("")
                & trend["pnl"].notna()
            ].copy()
            if not trend.empty:
                topn_days = int(trend["buy_date"].nunique())
                trend["positive"] = trend["pnl"].gt(0).astype(float)
                snapshots = (
                    trend.groupby(["buy_date", "industry"], as_index=False)
                    .agg(
                        total_pnl=("pnl", "sum"),
                        positions=("symbol", "nunique"),
                        pnl_per_symbol=("pnl", "mean"),
                        positive_breadth=("positive", "mean"),
                    )
                    .sort_values(["industry", "buy_date"])
                )
                all_dates = sorted(trend["buy_date"].drop_duplicates())
                all_industries = sorted(trend["industry"].dropna().unique())
                daily_pnl_by_industry = {industry: [] for industry in all_industries}
                previous_positions = {}
                for date_index, date in enumerate(all_dates):
                    day_rows = trend[trend["buy_date"].eq(date)]
                    current_positions = {
                        industry: dict(zip(rows["symbol"], rows["pnl"]))
                        for industry, rows in day_rows.groupby("industry")
                    }
                    for industry in all_industries:
                        current = current_positions.get(industry, {})
                        previous = previous_positions.get(industry, {})
                        if date_index == 0:
                            # The first snapshot may contain PnL accumulated before
                            # this file's window; it is a baseline, not a daily gain.
                            daily_pnl = 0.0
                        else:
                            daily_pnl = sum(
                                pnl - previous[symbol]
                                if symbol in previous
                                else pnl
                                for symbol, pnl in current.items()
                            )
                        daily_pnl_by_industry[industry].append(float(daily_pnl))
                    # A missing symbol on the next date represents an exit. Its
                    # final day's PnL delta is already included above.
                    previous_positions = current_positions

                latest_date = trend["buy_date"].max()
                for industry, rows in snapshots.groupby("industry"):
                    daily_pnl = pd.Series(daily_pnl_by_industry.get(industry, []))
                    recent = daily_pnl.tail(5)
                    previous = daily_pnl.iloc[max(0, len(daily_pnl) - 10) : max(0, len(daily_pnl) - 5)]
                    latest = rows.iloc[-1]
                    current_snapshot = latest["buy_date"] == latest_date
                    change = (
                        float(recent.mean() - previous.mean())
                        if len(previous) >= 3 and len(recent) >= 3
                        else None
                    )
                    by_industry.setdefault(str(industry), {}).update(
                        {
                            "industry_pnl_change_5d": change,
                            "industry_pnl_per_symbol": float(latest["pnl_per_symbol"]),
                            "industry_pnl_total": float(latest["total_pnl"]),
                            "industry_pnl_breadth": (
                                float(latest["positive_breadth"])
                                if current_snapshot
                                else None
                            ),
                            "industry_position_count": int(latest["positions"]),
                            "industry_snapshot_date": latest["buy_date"].strftime("%Y-%m-%d"),
                            "industry_snapshot_days": len(rows),
                            "industry_snapshot_is_current": bool(current_snapshot),
                        }
                    )

        self._progress(
            f"行业上下文读取完成：日历样本 {summary.get('heatmap_days', 0)} 天，"
            f"TOP10 PnL 快照覆盖 {topn_days} 天。"
        )
        return by_industry, summary

    def _load_corporate_actions(self, symbols):
        """Load one-year dividend and split events using the report's data units."""
        market_dir = FINANCE_ROOT / f"{self.base_market}stockinfo"
        as_of = pd.Timestamp(self.trade_date)
        source_path = market_dir / f"{self.base_market}_stock_actions_history.csv"
        if not source_path.exists():
            self._progress("没有找到报告日期可用的公司行动历史文件。")
            return {}, None

        try:
            actions = pd.read_csv(
                source_path,
                usecols=["symbol", "date", "dividend", "split_ratio"],
                dtype={"symbol": str, "date": str},
            )
        except Exception as exc:
            self._progress(f"公司行动历史读取失败：{exc}")
            return {}, None
        actions["date"] = pd.to_datetime(actions["date"], errors="coerce")
        actions["dividend"] = pd.to_numeric(actions["dividend"], errors="coerce").fillna(0)
        actions["split_ratio"] = (
            pd.to_numeric(actions["split_ratio"], errors="coerce")
            .fillna(1)
            .replace(0, 1)
        )
        actions["symbol"] = actions["symbol"].astype("string").str.strip()
        source_rows = actions[
            actions["date"].notna() & actions["date"].le(as_of)
        ]
        if source_rows.empty:
            self._progress(f"公司行动文件无报告日期之前的数据：{source_path.name}")
            return {}, source_path.name

        cutoff = as_of - pd.DateOffset(years=1)
        previous_year_start = pd.Timestamp(year=as_of.year - 1, month=1, day=1)
        previous_year_end = pd.Timestamp(year=as_of.year - 1, month=12, day=31)
        coverage_start = pd.to_datetime(
            self.analysis.get("corporate_actions", {}).get("coverage_start_date"),
            errors="coerce",
        )
        one_year_coverage = not pd.isna(coverage_start) and coverage_start <= cutoff
        previous_year_coverage = (
            not pd.isna(coverage_start) and coverage_start <= previous_year_start
        )
        events = source_rows[
            source_rows["date"].ge(cutoff)
            & (source_rows["dividend"].gt(0) | (source_rows["split_ratio"].gt(0) & source_rows["split_ratio"].ne(1)))
            & source_rows["symbol"].isin(symbols)
        ].groupby(["symbol", "date"], as_index=False).agg(
            {"dividend": "sum", "split_ratio": "prod"}
        )
        previous_events = source_rows[
            source_rows["date"].between(previous_year_start, previous_year_end)
            & source_rows["dividend"].gt(0)
            & source_rows["symbol"].isin(symbols)
        ].groupby(["symbol", "date"], as_index=False).agg({"dividend": "sum"})
        summaries = {}
        for symbol in symbols:
            rows = events[events["symbol"].eq(symbol)].sort_values("date")
            dividends = rows[rows["dividend"].gt(0)]
            splits = rows[rows["split_ratio"].gt(0) & rows["split_ratio"].ne(1)]
            previous_dividends = previous_events[
                previous_events["symbol"].eq(symbol)
            ]
            split_events = []
            for _, action in splits.iterrows():
                ratio = float(action["split_ratio"])
                ratio_text = (
                    f"1变{ratio:g}" if ratio > 1 else f"{1 / ratio:g}合1"
                )
                split_events.append(
                    {"date": action["date"].strftime("%Y-%m-%d"), "ratio": ratio_text}
                )
            summaries[symbol] = {
                "actions_available": True,
                "one_year_coverage": one_year_coverage,
                "previous_year_coverage": previous_year_coverage,
                "dividend_per_share_1y": (
                    float(dividends["dividend"].sum())
                ),
                "dividend_amount_1y": float(dividends["dividend"].sum()),
                "dividend_events_1y": int(len(dividends)),
                "dividend_per_share_previous_year": float(
                    previous_dividends["dividend"].sum()
                ),
                "dividend_amount_previous_year": float(
                    previous_dividends["dividend"].sum()
                ),
                "dividend_events_previous_year": int(len(previous_dividends)),
                "split_events_1y": split_events,
            }
        self._progress(
            f"近一年分红/拆并股信息读取完成：来源 {source_path.name}，覆盖标的 {len(summaries)} 只。"
        )
        return summaries, source_path.name

    def _history_by_symbol(self, symbols, emit_progress=True):
        """Use TickerInfo's forward-adjusted daily feed and exclude its mock bar."""
        history = {}
        if not symbols:
            return history
        started = time.perf_counter()
        if emit_progress:
            self._progress(f"开始读取 {len(symbols)} 只标的一年复权日线数据。")
        try:
            feeds = TickerInfo(self.ticker_trade_date, self.market).get_backtrader_data_feed_testonly(
                list(symbols)
            )
        except Exception as exc:
            if emit_progress:
                self._progress(
                    f"一年日线数据读取失败，耗时 {time.perf_counter() - started:.1f}s：{exc}"
                )
            return history
        if emit_progress:
            self._progress(
                f"一年日线数据读取完成：返回 {len(feeds)} 个标的，耗时 {time.perf_counter() - started:.1f}s；开始计算收益和回撤。"
            )

        window = int(self.analysis.get("history", {}).get("trading_days_per_year", 250))
        end_date = pd.Timestamp(self.trade_date)
        year_start = end_date - pd.DateOffset(years=1)
        previous_year_start = pd.Timestamp(year=end_date.year - 1, month=1, day=1)
        previous_year_end = pd.Timestamp(year=end_date.year - 1, month=12, day=31)
        for frame in feeds:
            if frame.empty or "symbol" not in frame or "datetime" not in frame:
                continue
            symbol = str(frame["symbol"].iloc[0]).strip()
            if symbol not in symbols:
                continue
            prices = frame.copy()
            prices["datetime"] = pd.to_datetime(prices["datetime"], errors="coerce")
            prices["close"] = pd.to_numeric(prices["close"], errors="coerce")
            prices = prices[
                prices["datetime"].le(end_date) & prices["close"].gt(0)
            ].dropna(subset=["datetime", "close"])
            prices = prices.sort_values("datetime").drop_duplicates("datetime")
            period = prices.tail(window + 1)
            if len(period) < 2:
                continue
            closes = period["close"]
            full_year = len(period) >= window + 1
            year_prices = prices[prices["datetime"].ge(year_start)]
            previous_year_prices = prices[
                prices["datetime"].between(previous_year_start, previous_year_end)
            ]
            average_close_available = (
                not year_prices.empty
                and year_prices["datetime"].min() <= year_start + pd.Timedelta(days=10)
                and year_prices["datetime"].max() >= end_date - pd.Timedelta(days=7)
                and len(year_prices) >= 180
            )
            previous_year_average_close_available = (
                not previous_year_prices.empty
                and previous_year_prices["datetime"].min()
                <= previous_year_start + pd.Timedelta(days=10)
                and previous_year_prices["datetime"].max()
                >= previous_year_end - pd.Timedelta(days=7)
                and len(previous_year_prices) >= 180
            )
            return_1y = closes.iloc[-1] / closes.iloc[0] - 1 if full_year else None
            drawdown = closes / closes.cummax() - 1
            history[symbol] = {
                "return_1y": float(return_1y) if return_1y is not None else None,
                "return_available": float(closes.iloc[-1] / closes.iloc[0] - 1),
                "max_drawdown_1y": float(drawdown.min()) if full_year else None,
                "max_drawdown_available": float(drawdown.min()),
                "history_sessions": len(period) - 1,
                "history_days": len(period),
                "full_year_available": full_year,
                "average_close_1y": (
                    float(year_prices["close"].mean())
                    if average_close_available
                    else None
                ),
                "average_close_sessions_1y": len(year_prices),
                "average_close_previous_year": (
                    float(previous_year_prices["close"].mean())
                    if previous_year_average_close_available
                    else None
                ),
                "average_close_sessions_previous_year": len(previous_year_prices),
            }
        full_year_count = sum(item["full_year_available"] for item in history.values())
        if emit_progress:
            self._progress(
                f"一年行情指标计算完成：有行情 {len(history)}/{len(symbols)} 只，其中完整一年 {full_year_count} 只，其余按可用区间计算回撤；耗时 {time.perf_counter() - started:.1f}s。"
            )
        return history

    def _dividend_yield_metrics(self, actions, history):
        """Calculate both dividend yields with the report's canonical windows."""
        actions = actions or {}
        history = history or {}
        dividend_per_share_1y = (
            actions.get("dividend_per_share_1y")
            if actions.get("one_year_coverage")
            else None
        )
        dividend_per_share_previous_year = (
            actions.get("dividend_per_share_previous_year")
            if actions.get("previous_year_coverage")
            else None
        )
        average_close_1y = history.get("average_close_1y")
        average_close_previous_year = history.get("average_close_previous_year")
        return {
            "dividend_per_share_1y": dividend_per_share_1y,
            "dividend_per_share_previous_year": dividend_per_share_previous_year,
            "average_close_1y": average_close_1y,
            "average_close_previous_year": average_close_previous_year,
            "dividend_yield_1y": (
                dividend_per_share_1y / average_close_1y
                if dividend_per_share_1y is not None and average_close_1y
                else None
            ),
            "dividend_yield_previous_year": (
                dividend_per_share_previous_year / average_close_previous_year
                if dividend_per_share_previous_year is not None
                and average_close_previous_year
                else None
            ),
            "one_year_coverage": bool(actions.get("one_year_coverage")),
            "previous_year_coverage": bool(actions.get("previous_year_coverage")),
            "dividend_amount_1y": actions.get("dividend_amount_1y"),
            "dividend_amount_previous_year": actions.get(
                "dividend_amount_previous_year"
            ),
            "dividend_events_1y": actions.get("dividend_events_1y"),
            "dividend_events_previous_year": actions.get(
                "dividend_events_previous_year"
            ),
            "average_close_sessions_1y": history.get(
                "average_close_sessions_1y"
            ),
            "average_close_sessions_previous_year": history.get(
                "average_close_sessions_previous_year"
            ),
            "actions_source": actions.get("actions_source"),
        }

    def dividend_yield_context(self, symbols):
        """Return the same local dividend-yield calculations used by the report."""
        symbols = {str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()}
        action_by_symbol, source = self._load_corporate_actions(symbols)
        history_by_symbol = self._history_by_symbol(symbols, emit_progress=False)
        return {
            symbol: self._dividend_yield_metrics(
                {**action_by_symbol.get(symbol, {}), "actions_source": source},
                history_by_symbol.get(symbol, {}),
            )
            for symbol in symbols
        }

    def _load_candidates(self):
        started = time.perf_counter()
        self._progress("读取动态持仓、主策略行业排名和行业数据文件。")
        dynamic = self._read_csv(f"{self.market}_stockdetail.csv")
        main = self._read_csv(f"{self.base_market}_stockdetail.csv")
        category = self._read_csv(f"{self.base_market}_category.csv")
        if dynamic.empty or "SYMBOL" not in dynamic:
            self._progress("动态持仓明细为空或缺少 SYMBOL 列，没有候选标的。")
            return [], 0, []

        industry_context, market_context = self._load_industry_context()
        category_change_by_industry = {}
        if not category.empty and {"industry_new", "index_diff"}.issubset(category.columns):
            for _, row in category.dropna(subset=["industry_new"]).iterrows():
                category_change_by_industry[str(row["industry_new"]).strip()] = self._number(
                    row.get("index_diff")
                )
        industry_by_symbol, industry_by_name, industry_pe_values_by_name = {}, {}, {}
        if not main.empty and {"SYMBOL", "IND"}.issubset(main.columns):
            for _, row in main.dropna(subset=["SYMBOL"]).iterrows():
                industry = self._parse_industry(row["IND"])
                if industry["industry_rank_improvement_5d"] is None:
                    industry["industry_rank_improvement_5d"] = category_change_by_industry.get(
                        industry["industry"]
                    )
                symbol = str(row["SYMBOL"]).strip()
                industry_by_symbol[symbol] = industry
                name = industry.get("industry")
                if name:
                    peer_pe = self._number(row.get("PE"))
                    if peer_pe is not None and peer_pe > 0:
                        industry_pe_values_by_name.setdefault(name, []).append(peer_pe)
                    previous = industry_by_name.get(name, {})
                    industry_by_name[name] = {
                        key: value if value is not None else previous.get(key)
                        for key, value in industry.items()
                    }

        dynamic = dynamic.dropna(subset=["SYMBOL"]).drop_duplicates(
            subset=["SYMBOL"], keep="last"
        )
        symbols = [str(symbol).strip() for symbol in dynamic["SYMBOL"]]
        action_by_symbol, action_source = self._load_corporate_actions(set(symbols))
        market_context["actions_source"] = action_source
        history_by_symbol = self._history_by_symbol(set(symbols))
        trade_history, position_history = load_strategy_history(
            self.base_market, self.market, symbols=symbols, cutoff_date=self.trade_date
        )
        candidates = []
        strategy_column = self.analysis.get("categories", {}).get(
            "technical_source", "dynamic_stockdetail.STRATEGY"
        ).split(".")[-1]
        end_date = pd.Timestamp(self.trade_date)
        for _, row in dynamic.iterrows():
            symbol = str(row["SYMBOL"]).strip()
            main_industry = industry_by_symbol.get(symbol, {})
            industry_factors = industry_context.get(main_industry.get("industry"), {})
            history = history_by_symbol.get(symbol, {})
            actions = action_by_symbol.get(symbol)
            pe = self._number(row.get("PE"))
            strategy = row.get(strategy_column)
            open_timestamp = pd.to_datetime(row.get("OPEN DATE"), errors="coerce")
            open_date = (
                open_timestamp.strftime("%Y-%m-%d")
                if not pd.isna(open_timestamp)
                else None
            )
            holding_days = (
                max(0, int((end_date.normalize() - open_timestamp.normalize()).days))
                if not pd.isna(open_timestamp)
                else None
            )
            dividend_metrics = self._dividend_yield_metrics(actions, history)
            average_close_1y = dividend_metrics["average_close_1y"]
            average_close_previous_year = dividend_metrics[
                "average_close_previous_year"
            ]
            dividend_per_share_1y = dividend_metrics["dividend_per_share_1y"]
            dividend_per_share_previous_year = dividend_metrics[
                "dividend_per_share_previous_year"
            ]
            dividend_yield_1y = dividend_metrics["dividend_yield_1y"]
            dividend_yield_previous_year = dividend_metrics[
                "dividend_yield_previous_year"
            ]
            report_text = self.format["email"]["text"]
            if not actions:
                dividend_yield_note = report_text["corporate_actions_missing"]
            elif not actions.get("one_year_coverage"):
                dividend_yield_note = report_text["dividend_yield_actions_incomplete"]
            elif average_close_1y is None:
                dividend_yield_note = report_text["dividend_yield_price_incomplete"]
            else:
                dividend_yield_note = ""
            if not actions:
                dividend_yield_previous_year_note = report_text["corporate_actions_missing"]
            elif not actions.get("previous_year_coverage"):
                dividend_yield_previous_year_note = report_text[
                    "dividend_yield_previous_year_actions_incomplete"
                ]
            elif average_close_previous_year is None:
                dividend_yield_previous_year_note = report_text[
                    "dividend_yield_previous_year_price_incomplete"
                ]
            else:
                dividend_yield_previous_year_note = ""
            split_events = actions.get("split_events_1y", []) if actions else []
            if split_events:
                split_detail = "；".join(
                    f"{event['date']} {event['ratio']}"
                    for event in split_events
                )
                split_status = f"是（{split_detail}）"
            elif actions and actions.get("one_year_coverage"):
                split_status = report_text["split_no"]
            else:
                split_status = report_text["split_unverified"]
            current_pnl = self._number(row.get("PNL"))
            lifetime_pnl = summarize_lifetime_position_pnl(
                trade_history, position_history, symbol, current_pnl
            )
            candidate = {
                "symbol": symbol,
                "name": str(row.get("NAME", "") or ""),
                "industry": main_industry.get("industry"),
                "industry_rank_10d": main_industry.get("industry_rank_10d"),
                "industry_rank_improvement_5d": main_industry.get(
                    "industry_rank_improvement_5d"
                ),
                "pe": pe if pe is not None and pe > 0 else None,
                "open_date": open_date,
                "holding_days": holding_days,
                "pnl": current_pnl,
                "historical_realized_pnl": lifetime_pnl.get("realized_pnl"),
                "historical_total_pnl": lifetime_pnl.get("lifetime_pnl"),
                "historical_pnl_missing_exit_count": lifetime_pnl.get(
                    "missing_exit_pnl_count", 0
                ),
                "return_since_entry": self._number(row.get("PNL RATIO")),
                "sortino_risk_window": self._number(row.get("SORTINO RATIO")),
                "max_drawdown_risk_window": self._number(row.get("MAX DD")),
                "win_rate": self._number(row.get("WIN RATE")),
                "total_pnl_ratio": self._number(row.get("TOTAL PNL RATIO")),
                "avg_trans": self._number(row.get("AVG TRANS")),
                "avg_days": self._number(row.get("AVG DAYS")),
                "strategy_switch_count": self._number(row.get("STRATEGY CNT")),
                "return_1y": history.get("return_1y"),
                "return_available": history.get("return_available"),
                "max_drawdown_1y": history.get("max_drawdown_1y"),
                "max_drawdown_available": history.get("max_drawdown_available"),
                "history_sessions": history.get("history_sessions", 0),
                "history_days": history.get("history_days", 0),
                "full_year_available": history.get("full_year_available", False),
                "average_close_1y": average_close_1y,
                "average_close_sessions_1y": history.get(
                    "average_close_sessions_1y", 0
                ),
                "average_close_previous_year": average_close_previous_year,
                "average_close_sessions_previous_year": history.get(
                    "average_close_sessions_previous_year", 0
                ),
                "dividend_yield_1y": dividend_yield_1y,
                "dividend_yield_previous_year": dividend_yield_previous_year,
                "dividend_yield_previous_year_note": dividend_yield_previous_year_note,
                "dividend_amount_1y": (
                    actions.get("dividend_amount_1y") if actions else None
                ),
                "dividend_events_1y": (
                    actions.get("dividend_events_1y") if actions else None
                ),
                "dividend_amount_previous_year": (
                    actions.get("dividend_amount_previous_year") if actions else None
                ),
                "dividend_events_previous_year": (
                    actions.get("dividend_events_previous_year") if actions else None
                ),
                "dividend_yield_note": dividend_yield_note,
                "split_status_1y": split_status,
                "split_events_1y": (
                    actions.get("split_events_1y", []) if actions else []
                ),
                "main_industry_matched": bool(main_industry.get("industry")),
                "industry_factor_complete": (
                    main_industry.get("industry_rank_10d") is not None
                    and main_industry.get("industry_rank_improvement_5d") is not None
                ),
                "industry_heatmap_top3_count": industry_factors.get(
                    "industry_heatmap_top3_count"
                ),
                "industry_heatmap_top1_count": industry_factors.get(
                    "industry_heatmap_top1_count"
                ),
                "industry_heatmap_top3_rate": industry_factors.get(
                    "industry_heatmap_top3_rate"
                ),
                "industry_pnl_change_5d": industry_factors.get(
                    "industry_pnl_change_5d"
                ),
                "industry_pnl_per_symbol": industry_factors.get(
                    "industry_pnl_per_symbol"
                ),
                "industry_pnl_total": industry_factors.get("industry_pnl_total"),
                "industry_pnl_breadth": industry_factors.get(
                    "industry_pnl_breadth"
                ),
                "industry_position_count": industry_factors.get(
                    "industry_position_count"
                ),
                "industry_snapshot_date": industry_factors.get(
                    "industry_snapshot_date"
                ),
                "industry_snapshot_is_current": industry_factors.get(
                    "industry_snapshot_is_current"
                ),
                "technical_tag": "" if strategy is None or pd.isna(strategy) else str(strategy).strip(),
            }
            candidates.append(candidate)

        industry_count = len(industry_by_name)
        industry_rank_values = [
            item["industry_rank_10d"]
            for item in industry_by_name.values()
            if item.get("industry_rank_10d") is not None
        ]
        industry_trend_values = [
            item["industry_rank_improvement_5d"]
            for item in industry_by_name.values()
            if item.get("industry_rank_improvement_5d") is not None
        ]
        for candidate in candidates:
            candidate["score_industry_rank_10d"] = self._percentile_score(
                candidate["industry_rank_10d"], industry_rank_values,
                higher_is_better=False,
            )
            candidate["industry_rank_score"] = candidate["score_industry_rank_10d"]
            candidate["score_industry_rank_improvement_5d"] = self._percentile_score(
                candidate["industry_rank_improvement_5d"], industry_trend_values
            )

        industry_level_factors = {
            "industry_heatmap_top3_rate",
            "industry_pnl_change_5d",
            "industry_pnl_breadth",
        }
        for factor in industry_level_factors:
            distribution = [
                values.get(factor)
                for values in industry_context.values()
                if values.get(factor) is not None
            ]
            for candidate in candidates:
                candidate[f"score_{factor}"] = self._percentile_score(
                    candidate.get(factor), distribution
                )

        factors = self.analysis["scoring"]["factors"]
        for factor, settings in factors.items():
            if factor in (
                "industry_rank_10d",
                "industry_rank_improvement_5d",
                *industry_level_factors,
            ):
                continue
            higher_is_better = settings["direction"] == "higher_is_better"
            if factor == "pe":
                # PE is only ranked against same-industry peers, never across sectors.
                for candidate in candidates:
                    peers = industry_pe_values_by_name.get(
                        candidate.get("industry"), []
                    )
                    candidate[f"score_{factor}"] = (
                        self._percentile_score(
                            candidate.get(factor), peers, higher_is_better
                        )
                        if len(peers) >= 3
                        else None
                    )
            else:
                values = [candidate.get(factor) for candidate in candidates]
                for candidate in candidates:
                    candidate[f"score_{factor}"] = self._percentile_score(
                        candidate.get(factor), values, higher_is_better
                    )

        factor_weights = {
            factor: settings["weight"] for factor, settings in factors.items()
        }
        for candidate in candidates:
            weighted = [
                (candidate.get(f"score_{factor}"), weight)
                for factor, weight in factor_weights.items()
                if candidate.get(f"score_{factor}") is not None
            ]
            weight_sum = sum(weight for _, weight in weighted)
            candidate["quantitative_score"] = (
                sum(score * weight for score, weight in weighted) / weight_sum
                if weight_sum
                else 50.0
            )
        candidates.sort(key=lambda item: item["quantitative_score"], reverse=True)
        self._progress(
            f"候选数据及本地量化评分完成：{len(candidates)} 只标的，覆盖 {industry_count} 个行业，耗时 {time.perf_counter() - started:.1f}s。"
        )
        return candidates, industry_count, market_context

    def _market_report_schema(self, shortlist):
        """Copy the configured schema and bind it to this request's symbols/tags."""
        schema = copy.deepcopy(self.analysis.get("llm", {}).get("response_schema"))
        if not isinstance(schema, dict):
            raise ValueError(
                "LLM response_schema must be an object in market_report_analysis.yaml"
            )
        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            raise ValueError(
                "LLM response_schema properties must be an object in "
                "market_report_analysis.yaml"
            )
        candidates_schema = properties.get("candidates", {})
        if not isinstance(candidates_schema, dict):
            raise ValueError(
                "LLM response_schema candidates must be an object in "
                "market_report_analysis.yaml"
            )
        items_schema = candidates_schema.get("items", {})
        if not isinstance(items_schema, dict):
            raise ValueError(
                "LLM response_schema candidate items must be an object in "
                "market_report_analysis.yaml"
            )
        item_properties = items_schema.get("properties", {})
        if not isinstance(item_properties, dict):
            raise ValueError(
                "LLM response_schema candidate properties must be an object in "
                "market_report_analysis.yaml"
            )
        symbols = [item["symbol"] for item in shortlist]
        if symbols:
            symbol_schema = item_properties.setdefault("symbol", {})
            if not isinstance(symbol_schema, dict):
                raise ValueError("LLM response_schema symbol must be an object")
            symbol_schema["enum"] = symbols
            candidates_schema["minItems"] = len(symbols)
            candidates_schema["maxItems"] = len(symbols)

        tags = self.analysis.get("categories", {}).get("fundamental_tags", [])
        tag_items = item_properties.get("fundamental_tags", {}).get("items", {})
        if tags and isinstance(tag_items, dict):
            tag_items["enum"] = tags

        if schema.get("type") != "object":
            raise ValueError(
                "Market report response_schema structure is invalid in "
                "market_report_analysis.yaml"
            )
        return schema

    @classmethod
    def _parse_research_response(cls, response_text, shortlist, response_schema=None):
        fence = chr(96) * 3
        response_text = response_text.strip()
        if response_text.startswith(fence):
            response_text = response_text[len(fence):]
            if response_text.startswith("json"):
                response_text = response_text[4:]
            response_text = response_text.removesuffix(fence).strip()
        expected = {
            item["symbol"].strip().upper(): item["symbol"] for item in shortlist
        }
        payload = None
        parse_error = None
        try:
            payload = json.loads(response_text)
        except json.JSONDecodeError as exc:
            parse_error = exc
            start, end = response_text.find("{"), response_text.rfind("}")
            if start >= 0 and end > start:
                try:
                    payload = json.loads(response_text[start : end + 1])
                except json.JSONDecodeError:
                    pass

        raw_candidates = payload.get("candidates") if isinstance(payload, dict) else None
        salvaged_response = False
        if not isinstance(raw_candidates, list):
            # Recover complete candidate objects from an otherwise malformed
            # response. A broken item or wrapper should not discard siblings.
            decoder = json.JSONDecoder()
            recovered = {}
            for position, char in enumerate(response_text):
                if char != "{":
                    continue
                try:
                    item, _ = decoder.raw_decode(response_text, position)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                symbol = str(item.get("symbol", "")).strip().upper()
                if symbol in expected:
                    recovered[symbol] = item
            if not recovered:
                if parse_error:
                    raise parse_error
                if not isinstance(payload, dict):
                    raise ValueError("LLM response JSON 顶层必须是对象")
                raise ValueError("LLM response 缺少 candidates 列表")
            raw_candidates = list(recovered.values())
            salvaged_response = True

        returned = {}
        duplicate_symbols = set()
        for item in raw_candidates:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol", "")).strip().upper()
            if not symbol:
                continue
            if symbol in returned:
                duplicate_symbols.add(symbol)
            returned[symbol] = item

        if response_schema is None:
            response_schema = YAML(typ="safe").load(
                (FINANCE_ROOT / "conf" / "market_report_analysis.yaml").read_text(
                    encoding="utf-8"
                )
            ).get("llm", {}).get("response_schema")
            if not isinstance(response_schema, dict):
                raise ValueError(
                    "LLM response_schema is missing from market_report_analysis.yaml"
                )
        candidate_schema = (
            response_schema.get("properties", {})
            .get("candidates", {})
            .get("items", {})
        )
        researched, incomplete = {}, {}
        for symbol, original_symbol in expected.items():
            item = returned.get(symbol)
            if item is None:
                incomplete[original_symbol] = "missing_result"
                continue
            missing_fields = set()
            if symbol in duplicate_symbols:
                missing_fields.add("duplicate_result")
            missing_fields.update(cls._json_schema_errors(item, candidate_schema))
            if missing_fields:
                incomplete[original_symbol] = ",".join(sorted(missing_fields))
            else:
                researched[original_symbol] = item

        summary = ""
        if isinstance(payload, dict):
            summary_value = payload.get("market_summary", "")
            summary_schema = response_schema.get("properties", {}).get(
                "market_summary", {"type": "string", "minLength": 1}
            )
            expected_root_keys = set(response_schema.get("properties", {}))
            actual_symbols = set(returned)
            response_shape_matches = (
                all(field in payload for field in response_schema.get("required", []))
                and not (set(payload) - expected_root_keys)
                and isinstance(payload.get("candidates"), list)
                and len(raw_candidates) == len(expected)
                and actual_symbols == set(expected)
                and not duplicate_symbols
            )
            if response_shape_matches and not cls._json_schema_errors(
                summary_value, summary_schema
            ):
                summary = summary_value.strip()
        return researched, incomplete, str(summary).strip(), salvaged_response

    def _research_candidates(self, candidates):
        try:
            feature_settings = get_llm_feature_settings("market_report")
        except Exception as exc:
            self._progress(f"LLM 配置读取失败：{exc}")
            return self._research_failure(exc, retries=0)

        max_candidates = int(feature_settings.get("max_candidates", 20))
        shortlist = sorted(
            candidates,
            key=lambda item: (
                -float(item.get("quantitative_score", 0.0)),
                item["symbol"],
            ),
        )
        if max_candidates > 0:
            shortlist = shortlist[:max_candidates]
        if not shortlist:
            self._progress("没有候选标的，跳过 LLM 财报/新闻研判。")
            return {}

        batch_size = max(1, int(feature_settings.get("batch_size", 5)))
        if len(shortlist) > batch_size:
            batches = [
                shortlist[index : index + batch_size]
                for index in range(0, len(shortlist), batch_size)
            ]
            self._progress(
                f"按本地量化评分选取前 {len(shortlist)} 只标的，分为 {len(batches)} 批联网研判，"
                f"每批最多 {batch_size} 只；模型 {feature_settings.get('model')}。"
            )
            researched, summaries, issues = {}, [], []
            retries_used = 0
            for batch_index, batch in enumerate(batches, start=1):
                self._progress(
                    f"开始第 {batch_index}/{len(batches)} 批研判，共 {len(batch)} 只。"
                )
                result = self._research_candidates(batch)
                researched.update(result.get("candidates", {}))
                if result.get("market_summary"):
                    summaries.append(result["market_summary"])
                if result.get("error"):
                    issues.append(f"Batch {batch_index}: {result['error']}")
                retries_used += int(result.get("retries", 0))
                self._progress(
                    f"第 {batch_index}/{len(batches)} 批结束；"
                    f"累计取得 {len(researched)}/{len(shortlist)} 只有效研判。"
                )

            summary = " ".join(dict.fromkeys(summaries))
            issue = "; ".join(issues) or None
            if researched:
                return {
                    "market_summary": summary,
                    "candidates": researched,
                    "error": issue or (None if summary else "market_summary(missing)"),
                    "retries": retries_used,
                }
            return self._research_failure(
                ValueError(issue or "所有联网研判分批均失败"),
                retries=retries_used,
            )

        self._progress(
            f"准备单批联网研判 {len(shortlist)} 只标的；"
            f"服务商 {feature_settings.get('provider_name')}，模型 {feature_settings.get('model')}。"
        )

        try:
            settings = get_llm_settings("market_report", feature_settings)
        except Exception as exc:
            self._progress(f"LLM API 配置失败：{exc}")
            return self._research_failure(exc, retries=0)

        try:
            allowed_tags = self.analysis.get("categories", {}).get("fundamental_tags", [])
            report_language = (
                "简体中文"
                if self.base_market == "cn" or self.market == "us_dynamic"
                else "English"
            )
            prompt = load_llm_prompt(
                "market_report",
                allowed_tags_json=json.dumps(allowed_tags, ensure_ascii=False),
                market="A-share" if self.base_market == "cn" else "US stocks",
                report_language=report_language,
                report_date=self.trade_date,
                public_symbols_json="[[public_symbols_json]]",
                retry_context="[[retry_context]]",
            )
        except Exception as exc:
            self._progress(f"LLM 提示词准备失败：{exc}")
            return self._research_failure(exc, retries=0)

        # Keep valid symbol results and retry only the unresolved subset.
        retry_count = max(0, int(settings.get("retry_count", 1)))
        pending_shortlist = shortlist
        researched = {}
        incomplete = {}
        market_summary = ""
        last_error = None
        for attempt in range(retry_count + 1):
            public_symbols = [
                {"symbol": item["symbol"], "name": item["name"]}
                for item in pending_shortlist
            ]
            request_prompt = prompt.replace(
                "[[public_symbols_json]]",
                json.dumps(public_symbols, ensure_ascii=False),
            ).replace(
                "[[retry_context]]",
                (
                    "Retry only the symbols listed above; results for other symbols "
                    "have already been accepted. Return only these retry symbols."
                    if attempt
                    else ""
                ),
            )
            try:
                response_schema = self._market_report_schema(pending_shortlist)
                request_settings, output_mode = configure_structured_output(
                    settings, response_schema
                )
            except Exception as exc:
                self._progress(f"LLM 结构化输出配置失败：{exc}")
                return self._research_failure(exc, retries=attempt)

            request_params = dict(request_settings.get("request_params", {}))
            if request_params.get("max_tool_calls") is not None:
                request_params["max_tool_calls"] = min(
                    int(request_params["max_tool_calls"]),
                    max(2, 2 * len(pending_shortlist)),
                )
                request_settings["request_params"] = request_params
            if output_mode == "unsupported-by-provider":
                self._progress(
                    f"{settings.get('provider_name')} 的 {settings.get('api_type')} "
                    "未声明 JSON Schema 支持；本次不发送结构化输出参数，仍按本地 Schema 校验。"
                )
            elif output_mode not in ("disabled", "explicit-config"):
                self._progress(f"本次启用结构化输出：{output_mode}。")
            request_started = time.perf_counter()
            self._progress(
                f"LLM 请求中（第 {attempt + 1}/{retry_count + 1} 次，"
                f"本次 {len(pending_shortlist)} 只标的，"
                f"HTTP 空闲超时 {settings.get('timeout_seconds', 180)} 秒，"
                f"SDK 自动重试 {settings.get('sdk_max_retries', 2)} 次；）。"
            )
            try:
                response_text = request_llm(request_settings, request_prompt)
                self._progress(
                    f"LLM 已返回内容：{len(response_text)} 个字符，耗时 {time.perf_counter() - request_started:.1f}s；正在校验结果。"
                )
                response_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", response_text)
                found, unresolved, summary, salvaged_response = self._parse_research_response(
                    response_text, pending_shortlist, response_schema
                )
                if salvaged_response:
                    self._progress(
                        f"响应 JSON 结构不完整，已提取 {len(found)} 个完整候选对象；"
                        "缺失或字段不全的标的将单独重试。"
                    )
                researched.update(found)
                for item in pending_shortlist:
                    if item["symbol"] in found:
                        incomplete.pop(item["symbol"], None)
                incomplete.update(unresolved)
                market_summary = summary or market_summary
                if incomplete and attempt < retry_count:
                    pending_symbols = set(incomplete)
                    pending_shortlist = [
                        item for item in pending_shortlist
                        if item["symbol"] in pending_symbols
                    ]
                    self._progress(
                        f"{len(pending_shortlist)} 只标的缺少结果或字段；保留已有有效结果，"
                        f"仅重试：{', '.join(item['symbol'] for item in pending_shortlist)}。"
                    )
                    continue
                break
            except Exception as exc:
                last_error = exc
                self._progress(
                    f"LLM 第 {attempt + 1}/{retry_count + 1} 次请求失败，耗时 {time.perf_counter() - request_started:.1f}s：{exc}"
                )
                if isinstance(exc, LLMResponseError) and not exc.retryable:
                    self._progress("响应因输出 token 上限而未完成；相同请求重试不会增加可用输出，停止重试并使用量化回退。")
                    for item in pending_shortlist:
                        incomplete.setdefault(item["symbol"], "response_incomplete")
                    break
                if attempt < retry_count:
                    self._progress(
                        f"即将重试当前 {len(pending_shortlist)} 只标的；"
                        f"已保留 {len(researched)} 只通过校验的结果。"
                    )
                    for item in pending_shortlist:
                        incomplete.setdefault(item["symbol"], "retry_request_failed")
                    continue
                for item in pending_shortlist:
                    incomplete.setdefault(item["symbol"], "retry_request_failed")

        partial_items = [
            f"{symbol}({fields})" for symbol, fields in incomplete.items()
        ]
        if not market_summary:
            partial_items.append("market_summary(missing)")
        partial_error = "; ".join(partial_items[:10]) or None
        if len(partial_items) > 10:
            partial_error += "…"
        if researched:
            self._progress(
                f"LLM 研判结束：{len(researched)}/{len(shortlist)} 只有效结果；"
                f"已使用重试 {attempt} 次。"
            )
            return {
                "market_summary": market_summary,
                "candidates": researched,
                "error": partial_error,
                "retries": attempt,
            }

        details = "; ".join(partial_items[:10])
        if details:
            last_error = f"{last_error or 'LLM response 未包含有效个股研判结果'}；{details}"
        return self._research_failure(
            last_error, retries=attempt, api_key=settings.get("api_key")
        )

    @staticmethod
    def _research_failure(exc, retries, api_key=None):
        message = f"{type(exc).__name__}: {exc}" if exc else "未知错误"
        if api_key:
            message = message.replace(api_key, "[redacted]")
        return {
            "market_summary": "",
            "candidates": {},
            "error": message[:1000],
            "retries": retries,
        }

    def _apply_research_and_score(self, candidates, research):
        scoring = self.analysis["scoring"]
        quant_weight = float(scoring.get("quantitative_weight", 0.8))
        fundamental_weight = float(self.analysis.get("llm", {}).get("fundamental_weight", 0.2))
        categories = self.analysis.get("categories", {})
        allowed_fundamental_tags = set(categories.get("fundamental_tags", []))
        for candidate in candidates:
            details = research.get("candidates", {}).get(candidate["symbol"], {})
            fundamental_score = self._number(details.get("fundamental_score"))
            if fundamental_score is not None:
                fundamental_score = max(0.0, min(100.0, fundamental_score))
                candidate["score"] = (
                    candidate["quantitative_score"] * quant_weight
                    + fundamental_score * fundamental_weight
                ) / (quant_weight + fundamental_weight)
            else:
                candidate["score"] = candidate["quantitative_score"]
            raw_fundamental_tags = details.get("fundamental_tags", [])
            candidate["fundamental_tags"] = [
                tag for tag in raw_fundamental_tags
                if isinstance(tag, str) and tag in allowed_fundamental_tags
            ] if isinstance(raw_fundamental_tags, list) else []
            industry_tags = []
            for rule in categories.get("industry_rules", []):
                conditions = rule.get("conditions", [])
                matches = bool(conditions)
                for condition in conditions:
                    actual = self._number(candidate.get(condition.get("field")))
                    expected = self._number(condition.get("value"))
                    operator = condition.get("operator")
                    if actual is None or expected is None:
                        matches = False
                    elif operator == "gte":
                        matches = matches and actual >= expected
                    elif operator == "lte":
                        matches = matches and actual <= expected
                    elif operator == "gt":
                        matches = matches and actual > expected
                    elif operator == "lt":
                        matches = matches and actual < expected
                    elif operator == "eq":
                        matches = matches and actual == expected
                    else:
                        matches = False
                if matches:
                    industry_tags.append(rule.get("label", rule.get("id", "")))
            candidate["industry_tags"] = industry_tags
            category_parts = []
            if industry_tags:
                category_parts.append("行业=" + "、".join(industry_tags))
            if candidate["fundamental_tags"]:
                category_parts.append("个股基本面=" + "、".join(candidate["fundamental_tags"]))
            candidate["category"] = "；".join(category_parts) or categories.get(
                "fallback_tag", "暂无明确优势"
            )
            candidate["fundamental_score"] = fundamental_score
            for field in ("latest_financials", "outlook", "catalyst", "confidence"):
                candidate[field] = str(details.get(field, "") or "")
            candidate["risks"] = details.get("risks", []) if isinstance(details.get("risks", []), list) else []
            candidate["sources"] = details.get("sources", []) if isinstance(details.get("sources", []), list) else []
            candidate["market_summary"] = research.get("market_summary", "")
        candidates.sort(key=lambda item: item["score"], reverse=True)

    def _save_scores(self, candidates):
        rows = []
        for item in candidates:
            row = {
                    "REPORT DATE": self.trade_date,
                    "SYMBOL": item["symbol"],
                    "NAME": item["name"],
                    "INDUSTRY": item["industry"],
                    "INDUSTRY RANK 10D": item["industry_rank_10d"],
                    "INDUSTRY RANK IMPROVEMENT 5D": item["industry_rank_improvement_5d"],
                    "INDUSTRY RANK SCORE": item["industry_rank_score"],
                    "INDUSTRY HEATMAP TOP3 DAYS": item["industry_heatmap_top3_count"],
                    "INDUSTRY HEATMAP TOP1 DAYS": item["industry_heatmap_top1_count"],
                    "INDUSTRY HEATMAP TOP3 RATE": item["industry_heatmap_top3_rate"],
                    "INDUSTRY DAILY PNL AVG CHANGE 5D": item["industry_pnl_change_5d"],
                    "INDUSTRY PNL TOTAL SNAPSHOT": item["industry_pnl_total"],
                    "INDUSTRY PNL PER SYMBOL SNAPSHOT": item["industry_pnl_per_symbol"],
                    "INDUSTRY PNL BREADTH": item["industry_pnl_breadth"],
                    "INDUSTRY POSITION COUNT": item["industry_position_count"],
                    "INDUSTRY SNAPSHOT DATE": item["industry_snapshot_date"],
                    "INDUSTRY SNAPSHOT IS CURRENT": item.get("industry_snapshot_is_current"),
                    "OPEN DATE": item["open_date"],
                    "HOLDING DAYS": item["holding_days"],
                    "CURRENT PNL": item["pnl"],
                    "HISTORICAL REALIZED PNL": item["historical_realized_pnl"],
                    "HISTORICAL REALIZED PLUS CURRENT UNREALIZED PNL": item["historical_total_pnl"],
                    "HISTORICAL PNL MISSING EXIT COUNT": item["historical_pnl_missing_exit_count"],
                    "PE": item["pe"],
                    "RETURN SINCE ENTRY": item["return_since_entry"],
                    "SORTINO RISK WINDOW": item["sortino_risk_window"],
                    "MAX DD RISK WINDOW": item["max_drawdown_risk_window"],
                    "STRATEGY WIN RATE WINDOW": item["win_rate"],
                    "STRATEGY TOTAL PNL RATIO WINDOW": item["total_pnl_ratio"],
                    "STRATEGY TRANSACTION RECORDS WINDOW": item["avg_trans"],
                    "STRATEGY AVG HOLD DAYS WINDOW": item["avg_days"],
                    "STRATEGY SWITCHES SINCE OPEN": item["strategy_switch_count"],
                    "RETURN 1Y": item["return_1y"],
                    "MAX DD 1Y": item["max_drawdown_1y"],
                    "STRATEGY TAG": item["technical_tag"],
                    "AVERAGE CLOSE 1Y": item["average_close_1y"],
                    "AVERAGE CLOSE SESSIONS 1Y": item["average_close_sessions_1y"],
                    "DIVIDEND YIELD 1Y": item["dividend_yield_1y"],
                    "DIVIDEND AMOUNT 1Y PER SHARE": item["dividend_amount_1y"],
                    "DIVIDEND EVENTS 1Y": item["dividend_events_1y"],
                    "AVERAGE CLOSE PREVIOUS YEAR": item["average_close_previous_year"],
                    "AVERAGE CLOSE SESSIONS PREVIOUS YEAR": item["average_close_sessions_previous_year"],
                    "DIVIDEND YIELD PREVIOUS YEAR": item["dividend_yield_previous_year"],
                    "DIVIDEND AMOUNT PREVIOUS YEAR PER SHARE": item["dividend_amount_previous_year"],
                    "DIVIDEND EVENTS PREVIOUS YEAR": item["dividend_events_previous_year"],
                    "SPLIT STATUS 1Y": item["split_status_1y"],
                    "SPLIT EVENTS 1Y": ";".join(
                        f"{event['date']} {event['ratio']}"
                        for event in item["split_events_1y"]
                    ),
                    "INDUSTRY TAGS": ";".join(item["industry_tags"]),
                    "FUNDAMENTAL TAGS": ";".join(item["fundamental_tags"]),
                    "QUANTITATIVE SCORE": item["quantitative_score"],
                    "FUNDAMENTAL SCORE": item.get("fundamental_score"),
                    "SCORE": item["score"],
                    "CATEGORY": item["category"],
                }
            for factor in self.analysis["scoring"]["factors"]:
                row[f"SCORE {factor.upper()}"] = item.get(f"score_{factor}")
            rows.append(row)
        output = FINANCE_ROOT / "data" / f"{self.market}_recommendation_scores.csv"
        pd.DataFrame(rows).to_csv(output, index=False)

    @staticmethod
    def _esc(value):
        return html.escape(str(value if value is not None else ""), quote=True)

    def _format_pct(self, value, digits=1):
        value = self._number(value)
        return self.format["email"]["text"]["missing"] if value is None else f"{value * 100:+.{digits}f}%"

    def _format_amount(self, value):
        value = self._number(value)
        if value is None:
            return self.format["email"]["text"]["missing"]
        currency = "¥" if self.base_market == "cn" else "$"
        sign = "+" if value >= 0 else "−"
        return f"{sign}{currency}{abs(value):,.2f}"

    def _render_scoring_methodology(self, style):
        scoring = self.analysis.get("scoring", {})
        methodology = scoring.get("methodology", {})
        factors = scoring.get("factors", {})
        categories = self.analysis.get("categories", {})
        group_labels = methodology.get("factor_groups", {})
        direction_labels = methodology.get("direction_labels", {})

        def pct(value):
            return f"{float(value):.0%}"

        def cell(content, width=None, bold=False):
            width_style = f"width:{width};" if width else ""
            weight_style = "font-weight:bold;" if bold else ""
            return (
                f'<td style="padding:5px 7px;vertical-align:top;'
                f'border-bottom:1px solid {style["border"]};{width_style}{weight_style}">'
                f"{content}</td>"
            )

        grouped_factors = {}
        for factor, settings in factors.items():
            group = settings.get("group", "strategy")
            grouped_factors.setdefault(group, []).append((factor, settings))

        ordered_groups = list(group_labels)
        ordered_groups.extend(
            group for group in grouped_factors if group not in group_labels
        )
        factor_rows = []
        for group in ordered_groups:
            group_factors = grouped_factors.get(group, [])
            if not group_factors:
                continue
            group_weight = sum(
                float(settings.get("weight", 0)) for _, settings in group_factors
            )
            group_label = group_labels.get(group, group)
            factor_rows.append(
                '<tr>'
                + cell(
                    self._esc(
                        f"{group_label} · 占量化因子权重 {pct(group_weight)}"
                    ),
                    bold=True,
                )
                + '<td colspan="2" style="padding:5px 7px;border-bottom:1px solid '
                + style["border"]
                + ';">&nbsp;</td></tr>'
            )
            for factor, settings in group_factors:
                direction = direction_labels.get(
                    settings.get("direction"), settings.get("direction", "")
                )
                description = settings.get("description", factor)
                explanation = f"{direction}；{description}" if direction else description
                factor_rows.append(
                    "<tr>"
                    + cell(self._esc(settings.get("label", factor)), "24%")
                    + cell(self._esc(pct(settings.get("weight", 0))), "12%")
                    + cell(self._esc(explanation))
                    + "</tr>"
                )

        quant_weight = float(scoring.get("quantitative_weight", 0.8))
        fundamental_weight = float(
            self.analysis.get("llm", {}).get("fundamental_weight", 0.2)
        )
        combined_weight = quant_weight + fundamental_weight
        formula = (
            f"(量化分 × {pct(quant_weight)} + 基本面分 × "
            f"{pct(fundamental_weight)}) ÷ {pct(combined_weight)}"
            if combined_weight
            else "未配置有效的量化/基本面权重"
        )
        score_notes = [
            methodology.get("score_scale", ""),
            methodology.get("missing_factor_policy", ""),
            f"量化权重 {pct(quant_weight)}，基本面权重 {pct(fundamental_weight)}；"
            f"有基本面评分时，综合分 = {formula}。"
            f"{methodology.get('final_score_note', '')}",
            methodology.get("calibration_note", ""),
        ]
        note_html = "".join(
            f'<p style="margin:5px 0;">{self._esc(note)}</p>'
            for note in score_notes
            if note
        )
        factor_table = (
            '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
            'style="border-collapse:collapse;margin:8px 0 14px;font-size:12px;line-height:1.45;">'
            "<tr>"
            + cell("量化因子", "24%", bold=True)
            + cell("权重", "12%", bold=True)
            + cell("方向与口径", bold=True)
            + "</tr>"
            + "".join(factor_rows)
            + "</table>"
        )

        operator_labels = {"gte": "≥", "lte": "≤", "gt": ">", "lt": "<", "eq": "="}
        rate_fields = {"industry_heatmap_top3_rate", "industry_pnl_breadth"}
        field_descriptions = categories.get("industry_rule_fields", {})

        def condition_text(condition):
            field = condition.get("field", "")
            value = self._number(condition.get("value"))
            if value is None:
                value_text = str(condition.get("value", ""))
            elif field in rate_fields:
                value_text = pct(value)
            elif field == "industry_rank_score":
                value_text = f"{value:g}/100"
            elif field == "industry_rank_improvement_5d":
                value_text = f"{value:+g}位"
            else:
                value_text = f"{value:g}"
            description = field_descriptions.get(field, field)
            operator = operator_labels.get(condition.get("operator"), condition.get("operator", ""))
            return f"{description} {operator} {value_text}".strip()

        rules = categories.get("industry_rules", [])
        rule_rows = []
        for rule in rules:
            conditions = "；".join(
                condition_text(condition)
                for condition in rule.get("conditions", [])
            )
            rule_rows.append(
                "<tr>"
                + cell(self._esc(rule.get("label", rule.get("id", ""))), "23%")
                + cell(self._esc(conditions), "42%")
                + cell(self._esc(rule.get("description", "")))
                + "</tr>"
            )
        rules_table = (
            '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
            'style="border-collapse:collapse;margin:8px 0 10px;font-size:12px;line-height:1.45;">'
            "<tr>"
            + cell("行业标签", "23%", bold=True)
            + cell("触发条件", "42%", bold=True)
            + cell("含义", bold=True)
            + "</tr>"
            + "".join(rule_rows)
            + "</table>"
        )
        rules_note = categories.get("industry_rules_note", "")
        fallback_tag = categories.get("fallback_tag", "")
        if fallback_tag:
            rules_note = f"{rules_note} 无行业/基本面标签时显示兜底标签：{fallback_tag}。"

        metric_definition_rows = []
        for section, definitions in self.analysis.get("metric_definitions", {}).items():
            metric_definition_rows.append(
                f'<tr><td colspan="2" style="padding:6px 7px;border-bottom:1px solid {style["border"]};font-weight:bold;">'
                f'{self._esc(section)}</td></tr>'
            )
            if isinstance(definitions, dict):
                for label, definition in definitions.items():
                    metric_definition_rows.append(
                        "<tr>"
                        + cell(self._esc(label), "25%")
                        + cell(self._esc(definition))
                        + "</tr>"
                    )
        metric_definitions_table = (
            '<p style="margin:10px 0 4px;font-weight:bold;">统一指标定义</p>'
            '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
            f'style="border-collapse:collapse;margin:5px 0 10px;font-size:12px;line-height:1.45;">'
            + "".join(metric_definition_rows)
            + "</table>"
        )

        return (
            '<div style="font-size:12px;line-height:1.5;">'
            + note_html
            + factor_table
            + f'<p style="margin:8px 0 4px;font-weight:bold;">行业规则（仅生成标签）</p>'
            + rules_table
            + f'<p style="margin:4px 0;">{self._esc(rules_note)}</p>'
            + metric_definitions_table
            + "</div>"
        )

    def _render(
        self, candidates, dynamic_count, research_count, industry_count,
        research_error=None, research_retries=0, market_context=None,
    ):
        email = self.format["email"]
        labels = email["labels"]
        text = email["text"]
        style = email["style"]
        limit = int(email.get("recommendation_limit", 3))
        recommendation_rules = self.analysis.get("recommendations", {})
        eligible = candidates
        if recommendation_rules.get("require_main_industry_match", True):
            eligible = [item for item in eligible if item["industry_factor_complete"]]
        if recommendation_rules.get("require_fundamental_assessment", True):
            researched = [item for item in eligible if item.get("fundamental_score") is not None]
            if researched:
                eligible = researched
            elif not (
                research_error
                and recommendation_rules.get(
                    "allow_quantitative_fallback_on_research_failure", True
                )
            ):
                eligible = []
        picks = eligible[:limit]
        market_name = "A股" if self.base_market == "cn" else "美股"
        subject = email["subject"].format(market_name=market_name, trade_date=self.trade_date)

        def metric(item, key, suffix=""):
            value = item.get(key)
            if value is None or pd.isna(value):
                return text["missing"]
            digits = 1 if key == "pe" else 2
            return f"{value:.{digits}f}{suffix}" if isinstance(value, (int, float)) else f"{value}{suffix}"

        def dividend_yield_text(item):
            value = item.get("dividend_yield_1y")
            if value is None:
                return item.get("dividend_yield_note") or text["missing"]
            return f"{value * 100:.2f}%"

        def previous_year_dividend_yield_text(item):
            value = item.get("dividend_yield_previous_year")
            if value is None:
                return item.get("dividend_yield_previous_year_note") or text["missing"]
            return f"{value * 100:.2f}%"

        def historical_realized_pnl_text(item):
            value = item.get("historical_realized_pnl")
            missing_exits = int(item.get("historical_pnl_missing_exit_count") or 0)
            if value is None:
                if missing_exits:
                    return f"{text['missing']}（{missing_exits}笔退出记录缺少PnL）"
                return text["missing"]
            rendered = self._format_amount(value)
            return f"{rendered}（{missing_exits}笔退出记录缺少PnL）" if missing_exits else rendered

        def historical_total_pnl_text(item):
            value = item.get("historical_total_pnl")
            if value is None:
                return text["missing"]
            return self._format_amount(value)

        def industry_context_text(item):
            parts = []
            days = (market_context or {}).get("heatmap_days", 0)
            top3 = item.get("industry_heatmap_top3_count")
            if days and top3 is not None:
                top1 = item.get("industry_heatmap_top1_count") or 0
                parts.append(f"近{days}日策略行业日贡献Top3出现{top3}天、Top1出现{top1}天")
            position_count = item.get("industry_position_count")
            if position_count:
                parts.append(
                    f"TOP10策略持仓快照截至{item.get('industry_snapshot_date')}："
                    f"当前持仓累计PnL {self._format_amount(item.get('industry_pnl_total'))}，"
                    f"{position_count}只，单股累计PnL均值 {self._format_amount(item.get('industry_pnl_per_symbol'))}，"
                    f"持仓累计盈利占比 {self._format_pct(item.get('industry_pnl_breadth'))}"
                )
                change = item.get("industry_pnl_change_5d")
                if change is not None:
                    parts.append(
                        f"近5日行业日净PnL均值较前5日变化 {self._format_amount(change)}"
                    )
            return "；".join(parts) or text["no_industry_context"]

        def source_links(sources):
            links = []
            for source in sources[:3]:
                if not isinstance(source, dict):
                    continue
                url = str(source.get("url", ""))
                if urlparse(url).scheme not in ("https", "http"):
                    continue
                title = self._esc(source.get("title") or url)
                links.append(f'<a href="{self._esc(url)}" style="color:{style["accent"]};">{title}</a>')
            return " · ".join(links) or text["missing"]

        card_html = []
        for index, item in enumerate(picks):
            rank_improvement = item.get("industry_rank_improvement_5d")
            if rank_improvement is None:
                industry_change = text["missing"]
            elif rank_improvement > 0:
                industry_change = email["rank_improved_template"].format(value=rank_improvement)
            elif rank_improvement < 0:
                industry_change = email["rank_deteriorated_template"].format(value=abs(rank_improvement))
            else:
                industry_change = email["rank_unchanged"]
            if item.get("full_year_available"):
                return_1y = self._format_pct(item.get("return_1y"))
                drawdown_1y = self._format_pct(item.get("max_drawdown_1y"))
                drawdown_label = labels["max_drawdown_1y"]
            else:
                available_return = self._format_pct(item.get("return_available"))
                return_1y = email["partial_history_template"].format_map(
                    {
                        "required_sessions": int(
                            self.analysis.get("history", {}).get(
                                "trading_days_per_year", 250
                            )
                        ),
                        "sessions": item.get("history_sessions", 0),
                        "return": available_return,
                    }
                )
                available_drawdown = item.get("max_drawdown_available")
                if available_drawdown is not None:
                    drawdown_label = labels.get(
                        "max_drawdown_available", labels["max_drawdown_1y"]
                    )
                    drawdown_1y = email["partial_drawdown_template"].format(
                        value=self._format_pct(available_drawdown),
                        days=item.get("history_days", 0),
                    )
                else:
                    drawdown_label = labels["max_drawdown_1y"]
                    drawdown_1y = text["missing"]
            rows = [
                (labels["industry"], item.get("industry") or text["missing"]),
                (labels["industry_rank"], f"#{item['industry_rank_10d'] + 1}" if item.get("industry_rank_10d") is not None else text["missing"]),
                (labels["industry_change"], industry_change),
                (labels["open_date"], item.get("open_date") or text["missing"]),
                (labels["holding_days"], f"{item['holding_days']} days" if item.get("holding_days") is not None else text["missing"]),
                (labels["current_pnl"], self._format_amount(item.get("pnl"))),
                (labels["historical_realized_pnl"], historical_realized_pnl_text(item)),
                (labels["historical_total_pnl"], historical_total_pnl_text(item)),
                (labels["pe"], metric(item, "pe")),
                (labels["dividend_yield"], dividend_yield_text(item)),
                (labels["dividend_yield_previous_year"], previous_year_dividend_yield_text(item)),
                (labels["split_status"], item.get("split_status_1y") or text["missing"]),
                (labels["entry_return"], self._format_pct(item.get("return_since_entry"))),
                (labels["sortino"], metric(item, "sortino_risk_window")),
                (labels["max_drawdown"], self._format_pct(item.get("max_drawdown_risk_window"))),
                (labels["strategy_win_rate"], self._format_pct(item.get("win_rate"))),
                (labels["strategy_total_return"], self._format_pct(item.get("total_pnl_ratio"))),
                (labels["avg_trans"], metric(item, "avg_trans")),
                (labels["avg_days"], metric(item, "avg_days", " days")),
                (labels["strategy_count"], metric(item, "strategy_switch_count")),
                (labels["return_1y"], return_1y),
                (drawdown_label, drawdown_1y),
            ]
            risks = "；".join(str(risk) for risk in item.get("risks", [])) or text["missing"]
            heading = email["first_pick_label"] if index == 0 else f'{email["other_pick_label"]} {index}'
            metric_cells = [
                f'<td style="padding:7px 9px;border:1px solid {style["border"]};width:25%;">'
                f'<div style="font-size:11px;color:{style["muted"]};">{self._esc(label)}</div>'
                f'<div style="font-size:14px;font-weight:bold;color:{style["text"]};">{self._esc(value)}</div></td>'
                for label, value in rows
            ]
            rows_html = "".join(
                f'<tr>{"".join(metric_cells[i:i + 4])}</tr>'
                for i in range(0, len(metric_cells), 4)
            )
            score_text = f"{item['score']:.1f}{email['score_suffix']}"
            tag_groups = [
                (labels["technical_tags"], [item.get("technical_tag")] if item.get("technical_tag") else []),
                (labels["industry_tags"], item.get("industry_tags", [])),
                (labels["fundamental_tags"], item.get("fundamental_tags", [])),
            ]
            tag_rows = []
            for group_label, tags in tag_groups:
                if not tags:
                    continue
                pills = "".join(
                    f'<span style="display:inline-block;margin:2px 4px 2px 0;padding:3px 8px;border:1px solid {style["border"]};border-radius:12px;background:{style["tag_background"]};font-size:11px;color:{style["text"]};">{self._esc(tag)}</span>'
                    for tag in tags
                )
                tag_rows.append(
                    f'<tr><td colspan="4" style="padding:4px 12px;"><b>{self._esc(group_label)}：</b>{pills}</td></tr>'
                )
            evidence_rows = (
                f'<tr><td colspan="4" style="padding:7px 12px 8px;"><b>{self._esc(labels["industry_context"])}：</b>{self._esc(industry_context_text(item))}</td></tr>'
            )
            card_html.append(
                f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border:1px solid {style["border"]};border-collapse:collapse;margin:0 0 14px;background:{style["surface"]};">'
                f'<tr><td colspan="4" style="padding:10px 14px;background:{style["accent"]};color:#ffffff;">'
                '<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr>'
                f'<td><div style="font-size:11px;">{self._esc(heading)}</div>'
                f'<strong style="font-size:18px;">{self._esc(item["name"])} ({self._esc(item["symbol"])})</strong></td>'
                f'<td align="right" style="font-size:16px;font-weight:bold;white-space:nowrap;">{self._esc(score_text)}</td>'
                '</tr></table></td></tr>'
                f'{rows_html}'
                + evidence_rows
                + "".join(tag_rows)
                + f'<tr><td colspan="4" style="padding:10px 12px 4px;"><b>{self._esc(labels["latest_financials"])}：</b>{self._esc(item.get("latest_financials") or text["no_research"])}</td></tr>'
                + f'<tr><td colspan="4" style="padding:4px 12px;"><b>{self._esc(labels["catalyst"])}：</b>{self._esc(item.get("catalyst") or text["missing"])}</td></tr>'
                + f'<tr><td colspan="4" style="padding:4px 12px;"><b>{self._esc(labels["outlook"])}：</b>{self._esc(item.get("outlook") or text["no_research"])}</td></tr>'
                + f'<tr><td colspan="4" style="padding:4px 12px;"><b>{self._esc(labels["risks"])}：</b>{self._esc(risks)}</td></tr>'
                + f'<tr><td colspan="4" style="padding:4px 12px 11px;font-size:12px;"><b>{self._esc(labels["references"])}：</b>{source_links(item.get("sources", []))}</td></tr>'
                + '</table>'
            )

        overall = candidates[0].get("market_summary", "") if picks else ""
        if not picks:
            empty_message = text["no_candidates"] if not candidates else text["no_eligible_candidates"]
            card_html.append(f'<p style="color:{style["muted"]};">{self._esc(empty_message)}</p>')
        subtitle = email.get("subtitle", "").format(
            screened=dynamic_count,
            scored=len(candidates),
            researched=research_count,
            industry_count=industry_count,
        )
        failure_notice = ""
        if research_error:
            message_key = "llm_partial" if research_count else "llm_failure"
            failure_message = text.get(
                message_key,
                "部分标的联网研判不完整，已仅对通过校验的结果计入基本面评分。"
                if research_count
                else "LLM研判失败，报告中未包含可靠的基本面摘要。",
            ).format(retries=research_retries, error=research_error)
            failure_notice = (
                '<div style="margin:12px 0;padding:10px 12px;border:1px solid #d9822b;'
                'background:#fff7e8;color:#7a4b12;">'
                f'{self._esc(failure_message)}</div>'
            )
        body = (
            f'<div style="max-width:900px;margin:0 auto;padding:16px;background:{style["surface"]};color:{style["text"]};font-family:Arial,\'Microsoft YaHei\',sans-serif;line-height:1.55;">'
            f'<div style="padding:16px 18px;background:{style["accent"]};color:#ffffff;">'
            f'<div style="font-size:21px;font-weight:bold;">{self._esc(email["title"])}</div>'
            f'<div style="font-size:13px;margin-top:4px;">{self._esc(market_name)} · {self._esc(self.trade_date)}</div>'
            f'<div style="font-size:12px;margin-top:6px;">{self._esc(subtitle)}</div></div>'
            + failure_notice
            + f'<div style="padding:12px 2px 4px;">{self._esc(overall)}</div>'
            + f'<h3 style="margin:10px 0 8px;">{self._esc(email["recommendation_heading"])}</h3>'
            + "".join(card_html)
            + f'<div style="padding-top:10px;border-top:1px solid {style["border"]};font-size:11px;color:{style["muted"]};">'
            + '<details style="margin:8px 0;">'
            + f'<summary style="cursor:pointer;font-size:12px;font-weight:bold;">{self._esc(labels["methodology"])}</summary>'
            + f'<p style="margin:5px 0;">{self._esc(text["methodology"])}</p>'
            + self._render_scoring_methodology(style)
            + '</details>'
            + f'<p style="margin:8px 0 0;">{self._esc(text["source_note"])}</p>'
            '</div></div>'
        )
        return subject, '<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head><body style="margin:0;padding:12px;background:' + style["background"] + ';">' + body + '</body></html>'

    def send(self):
        if self.market not in ("cn_dynamic", "us_dynamic"):
            return
        started = time.perf_counter()
        self._progress(f"开始生成 {self.market} 研判报告，交易日 {self.trade_date}。")
        stage_started = time.perf_counter()
        candidates, industry_count, market_context = self._load_candidates()
        self._progress(
            f"候选准备阶段结束，耗时 {time.perf_counter() - stage_started:.1f}s。"
        )
        stage_started = time.perf_counter()
        research = self._research_candidates(candidates)
        self._progress(
            f"LLM 研判阶段结束：成功 {len(research.get('candidates', {}))} 只，耗时 {time.perf_counter() - stage_started:.1f}s。"
        )
        stage_started = time.perf_counter()
        self._apply_research_and_score(candidates, research)
        self._save_scores(candidates)
        self._progress(
            f"综合评分和评分文件保存完成，耗时 {time.perf_counter() - stage_started:.1f}s。"
        )
        research_count = len(research.get("candidates", {}))
        self._progress("读取动态股票列表，用于报告候选数量统计。")
        try:
            dynamic_count = len(
                TickerInfo(self.ticker_trade_date, self.market).get_stock_list()
            )
        except Exception as exc:
            dynamic_count = len(candidates)
            self._progress(f"动态股票列表读取失败，改用候选明细数量：{exc}")
        self._progress(f"动态列表统计完成：{dynamic_count} 只。")
        subject, report_html = self._render(
            candidates,
            dynamic_count,
            research_count,
            industry_count,
            research_error=research.get("error"),
            research_retries=research.get("retries", 0),
            market_context=market_context,
        )
        report_path = FINANCE_ROOT / "data" / f"{self.market}_market_report.html"
        try:
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(report_html, encoding="utf-8")
            self._progress(f"报告网页版本已更新：{report_path.name}。")
        except OSError as exc:
            self._progress(f"报告网页版本保存失败，继续发送邮件：{exc}")
        self._progress("报告 HTML 已生成，正在发送邮件。")
        stage_started = time.perf_counter()
        MyEmail().send_email(subject, report_html)
        self._progress(
            f"报告邮件已发送：{subject}；发送耗时 {time.perf_counter() - stage_started:.1f}s，总耗时 {time.perf_counter() - started:.1f}s。"
        )

