"""Build Plotly charts with the dashboard's existing figure builders."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from contextlib import redirect_stdout
import re
import time
from pathlib import Path
from uuid import uuid4

from operations import VIEWS_CHARTS, backtest_result, dashboard, validate_view


def make_figure(view, kind, run_id, symbol, industries, theme, days):
    import pandas as pd

    from finance.dashreport.backtest_tasks import backtest_valuations
    from finance.dashreport.chart_builder import ChartBuilder
    from finance.dashreport.data_loader import ReportDataLoader
    from finance.utility.toolkit import ToolKit

    builder = ChartBuilder()
    width = 1200
    if view == "backtest":
        if not run_id:
            raise ValueError("run_id is required for a backtest chart")
        result = backtest_result(run_id)
        if kind == "annual_return":
            pnl = pd.Series(result["pnl"]["values"], index=pd.to_datetime(result["pnl"]["index"]))
            figure = builder.annual_return(
                page="backtest", pnl=pnl, theme=theme, client_width=width,
                chart_time_range=days or ToolKit.get_config("chart_display.chart_time_range", default=120),
            )
        elif kind == "kline":
            symbols = list(result["s"])
            symbol = symbol or (symbols[0] if symbols else None)
            if symbol not in symbols:
                raise ValueError("The requested stock is not present in this backtest")
            frame = pd.DataFrame(result["h"][symbols.index(symbol)])
            if frame.empty:
                raise ValueError("No K-line data is available for this stock")
            frame["datetime"] = pd.to_datetime(frame["datetime"])
            frame = frame.sort_values("datetime")
            trades = [row for row in result["tr"] if row.get("symbol") == symbol]
            if days is not None:
                start = frame["datetime"].max() - pd.Timedelta(days=days)
            else:
                # The saved price history can include warm-up bars before the run.
                sessions = pd.to_datetime(result.get("pnl", {}).get("index", []))
                trade_dates = pd.to_datetime([row["date"] for row in trades], errors="coerce")
                start = sessions.union(trade_dates).dropna().min()
                if pd.isna(start):
                    start = frame["datetime"].min()
            figure = builder.kl_fig(
                his=frame[frame["datetime"] >= start],
                trades=trades,
                pos_detail=[row for row in result["pos_detail"] if row.get("symbol") == symbol],
                actions=[row for row in result["actions"] if row.get("symbol") == symbol],
                market=result["market"], symbol=symbol, theme=theme, client_width=width,
                stock_valuation=backtest_valuations(result).get(symbol),
            )
        else:
            raise ValueError("Backtest charts support annual_return and kline")
        figure.update_layout(meta={
            **(figure.layout.meta or {}),
            "mcp_backtest_chart": kind,
            "mcp_backtest_theme": theme,
        })
        return figure, result.get("date")

    validate_view(view)
    if kind != "heatmap" and kind not in VIEWS_CHARTS[view]:
        raise ValueError(f"{kind} is not available in the {view} view")
    data = ReportDataLoader.load(view, (kind,), copy_data=False).get(kind)
    meta = {}
    if kind == "annual_return":
        if data is None:
            raise ValueError("No annual return data is available")
        figure = builder.annual_return(
            page=view, pnl=data[0], theme=theme, client_width=width,
            chart_time_range=days or ToolKit.get_config("chart_display.chart_time_range", default=120),
        )
    else:
        if data is None or data.empty:
            raise ValueError("No chart data is available")
        # Some Plotly builders mutate temporary data while adding derived display columns.
        frame = data.copy()
        if days and kind in {"strategy", "trade", "pnl_trend"}:
            key = "date" if kind == "strategy" else "buy_date"
            frame = ReportDataLoader._filter_by_date_range(frame, key, days)
        methods = {
            "heatmap": builder.calendar_heatmap,
            "industry_strength": builder.industry_strength_chart,
            "strategy": builder.strategy_chart,
            "trade": builder.trade_info_chart,
            "pnl_trend": builder.industry_pnl_trend,
            "industry_position": builder.industry_position_treemap,
            "industry_profit": builder.industry_profit_treemap,
        }
        options = {}
        if kind == "pnl_trend":
            choices = builder.get_current_industry_pnl_options(frame)
            if not choices:
                raise ValueError("No industry PnL data is available")
            available = set(map(str, builder.get_industry_pnl_order(frame)))
            selected = choices[:3] if industries is None else list(dict.fromkeys(industries))
            if not set(selected) <= available:
                raise ValueError("One or more requested industries are unavailable")
            options["selected_industries"] = selected
            meta["mcp_industry_selector"] = {"options": list(dict.fromkeys(choices + selected)), "selected": selected}
        figure = methods[kind](page=view, df=frame, theme=theme, client_width=width, **options)
    figure.update_layout(meta={
        **(figure.layout.meta or {}),
        **meta,
        "mcp_strategy_chart": kind,
        "mcp_strategy_theme": theme,
    })
    return figure, dashboard(view)["as_of"]


class ChartArtifacts:
    """Short-lived chart views reached over the same private MCP tunnel."""

    def __init__(self, directory: Path, client_url: str, *, ttl_seconds: int = 900, max_files: int = 24):
        self.directory = directory
        self.client_url = client_url.rstrip("/")
        # Bounds come from retention config (see server.py) but default to the previous
        # hardcoded values so this module stays importable inside the render subprocess,
        # where the repository is not on sys.path.
        self.ttl_seconds = ttl_seconds
        self.max_files = max_files
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    def put(self, payload: dict) -> tuple[str, dict]:
        cutoff = time.time() - self.ttl_seconds
        for path in self.directory.glob("*.json"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
        while len(existing := sorted(self.directory.glob("*.json"), key=lambda path: path.name)) >= self.max_files:
            oldest = min(existing, key=lambda path: path.stat().st_mtime)
            oldest.unlink(missing_ok=True)
        chart_id = uuid4().hex
        (self.directory / f"{chart_id}.json").write_text(
            json.dumps(payload, ensure_ascii=False, allow_nan=False), encoding="utf-8",
        )
        return f"{self.client_url}/charts/{chart_id}", payload

    def get(self, chart_id: str):
        if not re.fullmatch(r"[0-9a-f]{32}", chart_id):
            return None
        path = self.directory / f"{chart_id}.json"
        try:
            if path.stat().st_mtime < time.time() - self.ttl_seconds:
                return None
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None


_RENDER_SLOTS = None
_RENDER_SLOTS_LOCK = threading.Lock()


def _render_slots():
    global _RENDER_SLOTS
    if _RENDER_SLOTS is None:
        with _RENDER_SLOTS_LOCK:
            if _RENDER_SLOTS is None:
                from finance.utility.app_config import get_config_int

                _RENDER_SLOTS = threading.BoundedSemaphore(
                    get_config_int("charts", "render_concurrency", 2, maximum=4)
                )
    return _RENDER_SLOTS


def render_in_worker(*arguments):
    """Bound chart worker concurrency so parallel Chat/Dash requests are not serialized."""
    with _render_slots():
        completed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve())],
            input=json.dumps(arguments), text=True, stdout=subprocess.PIPE,
            timeout=90, check=False,
        )
        if completed.returncode:
            raise ValueError("The chart worker failed; see the MCP journal")
        outcome = json.loads(completed.stdout)
        if "error" in outcome:
            raise ValueError(outcome["error"])
        return outcome["figure"], outcome["as_of"]


if __name__ == "__main__":
    request = json.load(sys.stdin)
    try:
        with redirect_stdout(sys.stderr):
            figure, as_of = make_figure(*request)
        response = {"figure": json.loads(figure.to_json()), "as_of": as_of}
    except ValueError as exc:
        response = {"error": str(exc)}
    print(json.dumps(response, ensure_ascii=False, allow_nan=False, default=str))