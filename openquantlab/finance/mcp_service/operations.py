"""Adapters for the existing Dash report, settings, analysis, and backtest services."""

from __future__ import annotations

import hashlib
import json
import math
import re
import shlex
import subprocess
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from finance import FINANCE_ROOT
from finance.dashreport.pages.cron_manager import CronManager
from finance.utility import app_config as _app_config
from finance.utility.app_config import (
    RUNTIME_LIVE_KEYS,
    RUNTIME_RESTART_REQUIRED,
    validate_runtime_patch,
    validate_runtime_values,
)

VIEWS = ("cn", "us", "cn_dynamic", "us_dynamic")
MAIN_CHARTS = (
    "annual_return", "industry_strength", "strategy", "trade",
    "pnl_trend", "industry_position", "industry_profit",
)
VIEWS_CHARTS = {view: MAIN_CHARTS if "_" not in view else ("annual_return",) for view in VIEWS}
CHART_NAMES = {
    "annual_return": ("Annual Return", ("收益图", "收益曲线图", "累计收益图", "累计收益曲线", "净值曲线", "returns and drawdown")),
    "industry_strength": ("Industry Strength", ("行业强度图", "行业强弱图")),
    "strategy": ("Strategy Tracking", ("策略跟踪图",)),
    "trade": ("Position Trend", ("Trade Info", "Position Trend Info", "Trade Trend", "Trend Info", "交易趋势图", "持仓趋势图", "交易信息图")),
    "pnl_trend": ("Earnings Trend", ("PnL Trend", "Industry PnL Trend", "行业收益趋势图", "行业盈亏趋势图", "收益趋势图")),
    "industry_position": ("Position Weight", ("行业持仓权重图", "持仓权重图")),
    "industry_profit": ("Earnings Weight", ("行业收益权重图", "收益权重图", "行业盈利贡献图")),
    "kline": ("Candlestick & Trades", ("买卖点蜡烛图", "K线图")),
}
VIEW_NAMES = {
    "cn": ("A-share main strategy", "A股主策略", "a-share"),
    "us": ("US main strategy", "美股主策略", "us-stock"),
    "cn_dynamic": ("A-share dynamic strategy", "A股动态策略", "a-picks"),
    "us_dynamic": ("US dynamic strategy", "美股动态策略", "us-picks"),
}
TABLES = {
    "cn": ("category", "detail", "detail_short", "cn_etf"),
    "us": ("category", "detail", "detail_short"),
    "cn_dynamic": ("detail",),
    "us_dynamic": ("detail",),
}
TABLE_NAMES = {
    "category": ("Industries List", ("行业明细", "行业汇总", "行业列表", "行业表", "industry summary", "industry details")),
    "detail": ("Position Holding", ("持仓明细", "持仓列表", "持仓", "holdings", "open positions")),
    "detail_short": ("Position Reduction", ("减仓明细", "减仓列表", "清仓明细", "平仓明细", "已平仓持仓",
                                           "closed positions", "position reductions")),
    "cn_etf": ("ETF Position Holding", ("ETF持仓明细", "ETF持仓列表", "ETF持仓", "ETF明细", "ETF holdings")),
}
CONFIG = FINANCE_ROOT / "utility" / "scoring_weights.json"
DEFAULT_CONFIG = CONFIG.with_name("default_scoring_weights.json")
WRITABLE = {
    "weights", "sub_weights", "stock_filter", "chart_display",
    "grouping_settings_cn", "grouping_settings_us", "grouping_settings_etf",
    "backtest_settings", "schedule_settings", "runtime",
}
SELECTION_KEYS = {"weights", "sub_weights", "stock_filter"}
CRON = {
    "cn_stock": ("cnstock_main.py", None),
    "us_stock": ("usstock_main.py", None),
    "cn_proxy": ("proxy/fetch_cn_proxies.py", None),
    "overseas_proxy": ("proxy/fetch_overseas_proxies.py", None),
    "cn_actions": ("fetch_symbol_actions.py", "cn"),
    "us_actions": ("fetch_symbol_actions.py", "us"),
}
STRATEGIES = {
    "cn_stock": ("cn", "cnetf", "cn_dynamic", "report", "all"),
    "us_stock": ("us", "us_dynamic", "report", "all"),
}
SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9.\-]{0,15}")
CRON_FIELDS = {
    "cn_stock": {"skip_crawl", "force_run", "trade_date_offset", "strategies"},
    "us_stock": {"skip_crawl", "force_run", "trade_date_offset", "strategies"},
    "cn_proxy": {"target", "workers", "timeout", "max_pages"},
    "overseas_proxy": {"target", "workers", "timeout", "skip_verify"},
    "cn_actions": {"batch", "start_date", "force_refresh", "incremental", "lookback", "symbols"},
    "us_actions": {"batch", "start_date", "force_refresh", "incremental", "lookback", "symbols"},
}
BOOL_FLAGS = {"skip_crawl", "force_run", "skip_verify", "force_refresh", "incremental"}
LIST_FLAGS = {"strategies", "symbols"}
INT_LIMITS = {
    "trade_date_offset": (0, 365), "target": (1, 2000), "workers": (1, 50),
    "timeout": (1, 30), "max_pages": (1, 10), "batch": (1, 300),
}
LOOKBACKS = ("1w", "2w", "3w", "1m", "2m")
CRON_FIELD_HELP = {
    "strategies": ("Steps", "Pipeline steps to run (strategies and/or the market report). All follows the scheduled path: main → ETF → dynamic → market report. Pick any subset, e.g. only the market report."),
    "trade_date_offset": ("Trading-day offset", "Use 0 for the latest trading session, 1 for the previous session."),
    "skip_crawl": ("Skip market data fetch", "Use the market data already on the server."),
    "force_run": ("Force strategy run", "Run the strategy even if results already exist for the session."),
    "target": ("Proxy target", "Number of proxies to collect."),
    "workers": ("Workers", "Number of concurrent proxy checks."),
    "timeout": ("Timeout (seconds)", "Time limit for each proxy check."),
    "max_pages": ("Max source pages", "Limit how many source pages are fetched."),
    "skip_verify": ("Skip proxy verification", "Collect proxy addresses without testing them."),
    "symbols": ("Symbols", "Separate stock codes with commas or spaces. Leave blank for the configured universe."),
    "incremental": ("Incremental update", "Fetch corporate actions for recently affected instruments."),
    "lookback": ("Lookback", "Period to scan in incremental mode."),
    "start_date": ("Start date", "Earliest date to fetch in full-history mode."),
    "batch": ("Batch size", "Number of instruments written in each batch."),
    "force_refresh": ("Force refresh", "Clear the saved checkpoint and fetch the requested history again."),
}


def cron_argument_fields(name: str) -> list[dict]:
    fields = []
    for key, (label, help_text) in CRON_FIELD_HELP.items():
        if key not in CRON_FIELDS[name]:
            continue
        field = {"name": key, "label": label, "help": help_text}
        if key in BOOL_FLAGS:
            field["type"] = "boolean"
        elif key in INT_LIMITS:
            field.update(type="integer", minimum=INT_LIMITS[key][0], maximum=INT_LIMITS[key][1])
        elif key == "strategies":
            field.update(type="multi_choice", choices=STRATEGIES[name])
        elif key == "lookback":
            field.update(type="choice", choices=LOOKBACKS)
        else:
            field["type"] = "date" if key == "start_date" else "symbols"
        fields.append(field)
    return fields


def chart_views() -> dict:
    def catalog(kinds):
        return [{"kind": kind, "title": CHART_NAMES[kind][0], "aliases": list(CHART_NAMES[kind][1])} for kind in kinds]

    return {
        "views": [
            {"view": view, "title": VIEW_NAMES[view][0], "name_zh": VIEW_NAMES[view][1],
             "path": f"/dash-financial-report/{VIEW_NAMES[view][2]}",
             "charts": list(VIEWS_CHARTS[view]), "chart_catalog": catalog(VIEWS_CHARTS[view]), "tables": list(TABLES[view]),
             "table_catalog": [{"kind": key, "title": TABLE_NAMES[key][0], "aliases": list(TABLE_NAMES[key][1])}
                               for key in TABLES[view]]}
            for view in VIEWS
        ],
        "backtest": {"charts": ["annual_return", "kline"], "chart_catalog": catalog(("annual_return", "kline")),
                     "sections": ["summary", "trades", "positions"]},
    }


def validate_view(view: str) -> None:
    if view not in VIEWS:
        raise ValueError("view must be cn, us, cn_dynamic, or us_dynamic")


def validate_symbols(values: list[str], maximum: int = 100) -> list[str]:
    symbols = list(dict.fromkeys(value.strip().upper() for value in values))
    if not 1 <= len(symbols) <= maximum or any(not SYMBOL.fullmatch(symbol) for symbol in symbols):
        raise ValueError(f"Supply 1–{maximum} distinct stock symbols in the format used by Dash")
    return symbols


def scalar(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if hasattr(value, "item"):
        return scalar(value.item())
    return str(value)


def records(frame, start: int = 0, limit: int = 50) -> list[dict]:
    view = frame.iloc[start : start + limit]
    return json.loads(view.to_json(orient="records", date_format="iso", force_ascii=False))


def dashboard(view: str) -> dict:
    validate_view(view)
    from finance.dashreport.data_loader import ReportDataLoader

    overall = ReportDataLoader.load(view, ("overall",), copy_data=False)["overall"]
    recent = records(overall, limit=2)
    return {
        "view": view, "as_of": recent[0].get("end_date") if recent else None,
        "currency": "CNY" if view.startswith("cn") else "USD",
        "latest": recent[0] if recent else None, "previous": recent[1] if len(recent) == 2 else None,
        "charts": list(VIEWS_CHARTS[view]), "tables": list(TABLES[view]),
    }


def table_rows(view: str, table: str, symbol: str | None, industry: str | None,
               offset: int, limit: int) -> dict:
    validate_view(view)
    if table not in TABLES[view] or not 0 <= offset or not 1 <= limit <= 200:
        raise ValueError("Unknown table or invalid pagination")
    from finance.dashreport.data_loader import ReportDataLoader

    frame = ReportDataLoader.load(view, (table,), copy_data=False)[table]["df"]
    if symbol and not frame.empty:
        if "SYMBOL" not in frame:
            raise ValueError("This table does not have a stock symbol column")
        frame = frame[frame["SYMBOL"].astype(str).str.upper() == validate_symbols([symbol])[0]]
    if industry and not frame.empty:
        if "IND" not in frame:
            raise ValueError("This table does not have an industry column")
        frame = frame[frame["IND"].astype(str).str.contains(industry, regex=False)]
    return {
        "view": view, "view_title": VIEW_NAMES[view][0], "table": table, "title": TABLE_NAMES[table][0],
        "as_of": dashboard(view)["as_of"],
        "total": len(frame), "offset": offset, "rows": records(frame, offset, limit),
        "next_offset": offset + limit if offset + limit < len(frame) else None,
    }


def backtest_result(run_id: str) -> dict:
    from finance.dashreport.backtest_tasks import get_backtest_task

    state = get_backtest_task(run_id)
    if state.get("status") != "done":
        raise ValueError(f"Backtest is {state.get('status', 'not_found')}")
    return state["result"]


def settings(source: Literal["active", "default"] = "active") -> dict:
    path = CONFIG if source == "active" else DEFAULT_CONFIG
    raw = path.read_bytes()
    # The revision is informational: saves are last-write-wins, so nothing vetoes a write with it.
    # For the active file it still covers llm_config.yaml as well as the JSON, because the runtime
    # section is stored in both, so a caller can tell whether either file moved since it last read.
    # The default template is never written by save_settings, so it keeps a JSON-only digest.
    revision = (
        _app_config.config_revision(path)
        if source == "active"
        else hashlib.sha256(raw).hexdigest()
    )
    return {
        "source": source, "revision": revision,
        "parameters": json.loads(raw), "writable_sections": sorted(WRITABLE),
    }


def _merge(before: dict, patch: dict, prefix: tuple = ()) -> dict:
    after = before.copy()
    for key, value in patch.items():
        name = ".".join((*prefix, key))
        if key not in before:
            raise ValueError(f"Unknown configuration field: {name}")
        previous = before[key]
        if isinstance(previous, dict):
            if not isinstance(value, dict):
                raise ValueError(f"{name} needs an object")
            value = _merge(previous, value, (*prefix, key))
        elif value is None or isinstance(value, (dict, list)):
            raise ValueError(f"{name} needs a scalar")
        elif isinstance(previous, bool):
            if not isinstance(value, bool):
                raise ValueError(f"{name} needs a boolean")
        elif isinstance(previous, (int, float)):
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"{name} needs a finite number")
            if isinstance(previous, int) and int(value) != value:
                raise ValueError(f"{name} needs an integer")
            if prefix and prefix[0] in {"weights", "sub_weights"} and not 0 <= value <= 1:
                raise ValueError(f"{name} must be between 0 and 1")
            if key == "quantile" and not 0 <= value <= 1:
                raise ValueError(f"{name} must be between 0 and 1")
            if "cash_multipliers" in prefix and value <= 0:
                raise ValueError(f"{name} must be positive")
            if prefix and prefix[0] == "chart_display" and not 1 <= value <= 5000:
                raise ValueError(f"{name} must be between 1 and 5000")
        elif isinstance(previous, str) and not isinstance(value, str):
            raise ValueError(f"{name} needs a string")
        after[key] = value
    return after


def backtest_configuration(overrides: dict | None) -> dict | None:
    """Validate job-only overrides and capture a snapshot without writing config."""
    if not overrides:
        return None
    if set(overrides) != {"backtest_settings"}:
        raise ValueError("Temporary overrides must be nested under backtest_settings")
    patch = overrides["backtest_settings"]
    if not isinstance(patch, dict):
        raise ValueError("backtest_settings needs an object")
    if not patch:
        return None

    active = settings()
    base = active["parameters"]
    backtest = base["backtest_settings"]
    applied = {}
    for group, changes in patch.items():
        if group not in backtest:
            raise ValueError(f"Unknown configuration field: backtest_settings.{group}")
        if not isinstance(changes, dict):
            raise ValueError(f"backtest_settings.{group} needs an object")
        if group == "cash_multipliers" and "main_strategy" in changes:
            raise ValueError("Stock backtests use cash_multipliers.dynamic_backtest")
        # Periods are whole numbers. Exit ratios and cash multipliers can be
        # fractional even when their current JSON values happen to be integers.
        reference = {
            key: int(value) if key.endswith(("_period", "_window", "_days")) else float(value)
            for key, value in backtest[group].items()
        }
        validated = _merge(reference, changes, ("backtest_settings", group))
        for key in changes:
            value = validated[key]
            if isinstance(reference[key], int):
                minimum = 0 if key == "ma_convergence_min_days" else 1
                if value < minimum:
                    raise ValueError(f"backtest_settings.{group}.{key} must be at least {minimum}")
                value = int(value)
            applied.setdefault(group, {})[key] = value

    if not applied:
        return None
    snapshot = {
        **base,
        "backtest_settings": {
            **backtest,
            **{group: {**backtest[group], **changes} for group, changes in applied.items()},
        },
    }
    return {
        "snapshot": snapshot,
        "base_config_revision": active["revision"],
        "parameter_overrides": {"backtest_settings": applied},
    }


def save_settings(patch: dict, expected_revision: str | None = None) -> dict:
    """Apply a partial settings patch; the newest save wins.

    ``expected_revision`` is accepted for call compatibility but deliberately not enforced: these
    are superadmin-only settings with no real concurrent writer, and a token derived from an earlier
    read goes stale whenever the other service (or an editor) touches either file first, which only
    blocks a legitimate save. What is still enforced is correctness of the submitted values,
    including the cross-field runtime ceiling against the merged result.
    """
    old = settings()
    if not patch or set(patch) - WRITABLE:
        raise ValueError("Only the listed writable settings sections can be updated")
    # Validate the runtime patch before touching either file, so a rejected update cannot leave the
    # JSON mirror and llm_config.yaml describing different limits. The ceiling is checked against the
    # merged result so lowering only global_concurrency cannot drop it below the per-account quota.
    runtime = patch.get("runtime")
    if runtime is not None:
        validate_runtime_values(runtime)
        validate_runtime_patch(
            runtime, {**old["parameters"].get("runtime", {}), **runtime}
        )
    schedules = patch.get("schedule_settings", {})
    if not isinstance(schedules, dict) or set(schedules) - set(CronManager.SCRIPT_MAPPING.values()):
        raise ValueError("Unknown schedule fields")
    if schedules:
        schedules = {key: CronManager.normalize_schedule(value) for key, value in schedules.items()}
        patch = {**patch, "schedule_settings": schedules}
    after = _merge(old["parameters"], patch)
    changed = sorted(key for key in patch if old["parameters"][key] != after[key])
    if not changed and not schedules:
        return {"status": "unchanged", "revision": old["revision"], "changed_sections": []}

    if "runtime" in changed:
        # Mirror the runtime section into the live llm_config.yaml the app actually reads, using the
        # same helper and shared schema as the Settings page. Both files come from this one payload,
        # so they cannot end up describing different limits.
        from finance.dashreport.pages.settings import _write_llm_runtime

        _write_llm_runtime(after["runtime"])
    saved = CronManager.save_config(
        CONFIG, after, schedules=schedules, required=schedules,
    )
    status = "saved" if changed or saved["cron_status"] == "updated" else "unchanged"
    response = {**saved, "status": status, "changed_sections": changed}
    if "runtime" in changed:
        # Report only the keys whose values actually moved, so the caller is not told to restart
        # for a no-op field that merely appeared in the patch.
        moved = {
            key for key in patch["runtime"]
            if old["parameters"].get("runtime", {}).get(key) != after["runtime"][key]
        }
        response["runtime_effective"] = {
            "requires_restart": sorted(moved & set(RUNTIME_RESTART_REQUIRED)),
            "live": sorted(moved & set(RUNTIME_LIVE_KEYS)),
        }
    if SELECTION_KEYS.intersection(changed):
        try:
            from finance.dashreport.pages.settings import export_dynamic_list

            export_dynamic_list()
            response["dynamic_candidates"] = "refresh_requested"
        except Exception:
            response["dynamic_candidates"] = "refresh_failed"
    return response


def _parse_cron_flags(tokens: list[str]) -> dict:
    parsed = {}
    i = 0
    while i < len(tokens):
        flag = tokens[i]
        if flag.startswith("--"):
            key = flag[2:].replace("-", "_")
        else:
            raise ValueError("Unsupported token in the configured cron arguments")
        i += 1
        if key in BOOL_FLAGS:
            parsed[key] = True
        elif key in LIST_FLAGS:
            start = i
            while i < len(tokens) and not tokens[i].startswith("--"):
                i += 1
            parsed[key] = tokens[start:i]
        elif i < len(tokens) and not tokens[i].startswith("--"):
            parsed[key] = int(tokens[i]) if key in INT_LIMITS else tokens[i]
            i += 1
        else:
            raise ValueError(f"Missing configured value for --{key.replace('_', '-')}")
    return parsed


def configured_cron() -> dict:
    try:
        content = CronManager.read_crontab()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("The service account's crontab could not be read") from exc
    jobs = {}
    for line in content.splitlines():
        parts = line.strip().split(None, 5)
        if not parts or parts[0].startswith("#") or len(parts) != 6 or "=" in parts[0]:
            continue
        lexer = shlex.shlex(parts[5], posix=True, punctuation_chars=";&|<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        try:
            tokens = list(lexer)
        except ValueError:
            continue
        for name, (script, market) in CRON.items():
            script_at = next((i for i, token in enumerate(tokens) if Path(token).name == Path(script).name), None)
            if script_at is None or script_at == 0:
                continue
            tail = []
            for token in tokens[script_at + 1:]:
                if re.fullmatch(r"[;&|<>]+", token):
                    if ">" in token and tail and tail[-1].isdigit() and (
                        len(tail) == 1 or not tail[-2].startswith("--")
                    ):
                        tail.pop()
                    break
                tail.append(token)
            try:
                arguments = _parse_cron_flags(tail)
            except ValueError:
                continue
            if arguments.pop("market", None) != market:
                continue
            executable_at = script_at - 1
            while executable_at > 0 and tokens[executable_at] in {"-u", "-B"}:
                executable_at -= 1
            executable = tokens[executable_at]
            if not Path(executable).is_absolute() or not re.fullmatch(r"python(?:3(?:\.\d+)?)?", Path(executable).name):
                continue
            if Path(tokens[script_at]).resolve() != (FINANCE_ROOT / script).resolve():
                continue
            jobs[name] = {"schedule": " ".join(parts[:5]), "defaults": arguments, "python": executable}
    return jobs


def cron_arguments(name: str, overrides: dict) -> tuple[list[str], dict]:
    jobs = configured_cron()
    if name not in jobs:
        raise ValueError("This named job is not available in the current crontab")
    if set(overrides) - CRON_FIELDS[name]:
        raise ValueError(f"Allowed arguments for {name}: {', '.join(sorted(CRON_FIELDS[name]))}")
    job = jobs[name]
    args = {**job["defaults"], **overrides}
    script, market = CRON[name]
    command = [job["python"], "-u", str(FINANCE_ROOT / script)]
    if market:
        command += ["--market", market]
    for key, value in args.items():
        option = "--" + key.replace("_", "-")
        if key not in CRON_FIELDS[name]:
            raise ValueError(f"Unsupported argument in current cron: {key}")
        if key in BOOL_FLAGS:
            if type(value) is not bool:
                raise ValueError(f"{key} must be boolean")
            if value:
                command.append(option)
        elif key in INT_LIMITS:
            minimum, maximum = INT_LIMITS[key]
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"{key} must be an integer in {minimum}–{maximum}")
            command += [option, str(value)]
        elif key == "strategies":
            if not isinstance(value, list) or not value or any(item not in STRATEGIES[name] for item in value):
                raise ValueError(f"strategies must be drawn from {STRATEGIES[name]}")
            if "all" in value and len(value) != 1:
                raise ValueError("all cannot be combined with other strategies")
            command += [option, *value]
        elif key == "symbols":
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise ValueError("symbols must be a list of stock symbols")
            args[key] = validate_symbols(value)
            command += [option, *args[key]]
        elif key == "start_date":
            try:
                args[key] = date.fromisoformat(value).isoformat()
            except (TypeError, ValueError) as exc:
                raise ValueError("start_date must be a valid date in YYYY-MM-DD format") from exc
            command += [option, args[key]]
        elif key == "lookback":
            if value not in LOOKBACKS:
                raise ValueError("lookback must be 1w, 2w, 3w, 1m, or 2m")
            command += [option, value]
    return command, args
