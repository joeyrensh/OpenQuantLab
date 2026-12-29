from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import shutil
import numpy as np
import pandas as pd
from dash import ClientsideFunction, Dash, Input, Output, State, ctx, dcc, html, no_update
import dash_bootstrap_components as dbc
from finance.dashreport.asgi import session_role

from finance import FINANCE_ROOT
from finance.dashreport.data_loader import ReportDataLoader
from finance.dashreport.utils import Header
from finance.utility.toolkit import ToolKit
from finance.dashreport.pages.cron_manager import CronManager
from finance.dashreport.pages.users import USERS_PATH, settings_link

# -------------------------- 路径定义与工具函数 --------------------------
JSON_FILE_PATH = os.path.join(FINANCE_ROOT, "utility", "scoring_weights.json")
DEFAULT_JSON_FILE_PATH = os.path.join(
    FINANCE_ROOT, "utility", "default_scoring_weights.json"
)


def init_config_files():
    """初始化检查：确保默认配置文件与当前配置文件均存在"""
    utility_full_path = os.path.join(FINANCE_ROOT, "utility")
    os.makedirs(utility_full_path, exist_ok=True)

    # 若 scoring_weights.json 不存在，首次启动时直接拷贝 default_scoring_weights.json
    if not os.path.exists(JSON_FILE_PATH):
        if os.path.exists(DEFAULT_JSON_FILE_PATH):
            shutil.copy(DEFAULT_JSON_FILE_PATH, JSON_FILE_PATH)
        else:
            raise FileNotFoundError(f"未找到默认配置文件: {DEFAULT_JSON_FILE_PATH}")


def load_default_config() -> dict:
    """从 default_scoring_weights.json 读取默认模版配置"""
    init_config_files()
    with open(DEFAULT_JSON_FILE_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def load_config() -> dict:
    """服务启动/页面加载时读取最新的 scoring_weights.json"""
    init_config_files()
    with open(JSON_FILE_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


# 【界面名称映射】
LABEL_MAPPING = {
    # 全局权重
    "industry": "Industry Factor",
    "pnl": "PnL Factor",
    "stability": "Stability Factor",
    "erp": "Equity Risk Premium Factor",
    "strategy": "Strategy Factor",
    # industry子项
    "arrow": "Uptrend",
    "bracket": "Industry Ranking",
    # pnl子项
    "daily": "Daily PnL",
    "weighted_return": "Weighted PnL",
    # stability子项
    "win_rate": "Win Rate",
    "avg_trans": "Trade Frequency",
    "sortino": "Sortino Ratio",
    "maxdd": "Max Drawdown",
    # strategy子项
    "cnt": "Strategy Intensity",
    "signal": "Strategy Tier",
    # 股票过滤器
    "stock_filter": "Stock Filter",
    "collection_days": "Collection Days",
    "capital_flow": "Capital Flow",
    "up_days": "Up Days",
    "quantile": "Quantile",
    # 图表显示范围
    "chart_display": "Chart Display",
    "chart_time_range": "Chart Time Range",
    "minichart_time_range": "Mini Chart Time Range",
    "kline_limit": "Max Klines",
    "min_kline_time_range": "Min Kline Time Range",
    # 运行时（会话 / 并发）——镜像 llm_config.yaml
    "runtime": "Session & Concurrency",
    "per_account_concurrency": "Per-Account Concurrency",
    "global_concurrency": "Global Analysis Concurrency",
    "global_backtest_concurrency": "Global Backtest Concurrency",
    "cron_concurrency": "Scheduled Job Concurrency",
    "planner_slots": "Planner Slots",
    "login_session_seconds": "Login Session (s)",
    "submission_record_seconds": "Submission Retention (s)",
    "session_idle_seconds": "Chat Session Idle (s)",
    "max_conversations": "Max Conversations",
    "max_history_turns": "Max History Turns",
    # 股票分组设置
    "grouping_settings": "Market & Grouping Settings",
    "market": "Target Market Config",
    "grouping_mode": "Grouping Mode",
    "bins": "Manual Bins",
    "n_groups": "Auto Groups",
    "top_n_per_group": "Top N per Group",
    # 策略与回测设置映射
    "backtest_settings": "Strategy Configuration",
    "macd": "MACD Indicators",
    "moving_average": "Price Moving Averages",
    "volume_ma": "Volume Moving Averages",
    "window_metrics": "Lookback & Performance Windows",
    "capital_flow": "Fund Net Inflow Windows",
    "ma_convergence": "MA Convergence",
    "exit_rules": "Stop Loss & Trailing Take-Profit",
    # 策略的具体细节
    "macd_fast_period": "MACD Fast Period",
    "macd_slow_period": "MACD Slow Period",
    "macd_signal_period": "MACD Signal Period",
    "ma_short_period": "MA Short Period",
    "ma_mid_period": "MA Mid Period",
    "ma_long_period": "MA Long Period",
    "annual_ma_period": "Annual MA Period",
    "vol_short_period": "Vol MA Short Period",
    "vol_mid_period": "Vol MA Mid Period",
    "vol_long_period": "Vol MA Long Period",
    "short_term_window": "Short-term Window",
    "risk_window": "Risk Window",
    "net_inflow_short_period": "Inflow Short Period",
    "net_inflow_mid_period": "Inflow Mid Period",
    "ma_convergence_window": "MA Convergence Window",
    "ma_convergence_threshold_pct": "Convergence Dist Thresh (%)",
    "ma_convergence_min_days": "Convergence Min Days",
    "min_holding_days": "Min Holding Days",
    "hard_stop_loss_pct": "Hard Stop Loss (%)",
    "trailing_tp_tier_1_threshold": "Tier 1 TP Profit (%)",
    "trailing_tp_tier_1_drawback": "Tier 1 TP Drawback (%)",
    "trailing_tp_tier_2_threshold": "Tier 2 TP Profit (%)",
    "trailing_tp_tier_2_drawback": "Tier 2 TP Drawback (%)",
    "trailing_tp_tier_3_threshold": "Tier 3 TP Profit (%)",
    "trailing_tp_tier_3_drawback": "Tier 3 TP Drawback (%)",
    # 调度配置
    "schedule_settings": "Schedule Configuration",
    "strategy_schedule": "Strategy Schedule",
    "proxy_schedule": "Proxy Schedule",
    "actions_schedule": "Corporate Actions Fetch Schedule",
    "cn_stock_cron": "A-Share Cron",
    "us_stock_cron": "US Market Cron",
    "cn_proxy_cron": "CN Proxy Cron",
    "oversea_proxy_cron": "Oversea Proxy Cron",
    "cn_actions_cron": "CN Actions Cron",
    "us_actions_cron": "US Actions Cron",
}


def parse_bins_str(bins_str: str) -> list:
    if not bins_str or not isinstance(bins_str, str):
        return [2e9, 1e10, 5e10, 1e11, 2e11, np.inf]

    clean_items = [item.strip().lower() for item in bins_str.split(",") if item.strip()]
    parsed_bins = []

    for item in clean_items:
        if item in ("inf", "+inf", "np.inf"):
            parsed_bins.append(np.inf)
        else:
            try:
                parsed_bins.append(float(item))
            except ValueError:
                pass

    if not parsed_bins:
        return [2e9, 1e10, 5e10, 1e11, 2e11, np.inf]

    parsed_bins = sorted(list(set(parsed_bins)))
    if parsed_bins[0] > 0:
        parsed_bins.insert(0, 0.0)

    return parsed_bins


def get_default_trade_date(market: str = "cn") -> str:
    try:
        data = ReportDataLoader.load(prefix=market, datasets=("overall",))
        df_overall = data.get("overall")
        if df_overall is not None and not df_overall.empty:
            end_date = df_overall.at[0, "end_date"]
            if isinstance(end_date, pd.Timestamp):
                return end_date.strftime("%Y%m%d")
            return str(end_date).replace("-", "")
    except Exception:
        pass

    try:
        if market == "us":
            return ToolKit.get_us_latest_trade_date(0)
        return ToolKit.get_cn_latest_trade_date(0)
    except Exception:
        return datetime.now().strftime("%Y%m%d")


def export_dynamic_list(market: str = None, trade_date: str = None) -> None:
    column_map_default = {
        "symbol": "SYMBOL",
        "name": "NAME",
        "industry": "IND",
        "erp": "ERP",
        "open_date": "OPEN DATE",
        "daily_return_array": "DAILY RETURN",
        "pnl_ratio": "PNL RATIO",
        "win_rate": "WIN RATE",
        "avg_trans": "AVG TRANS",
        "sortino": "SORTINO RATIO",
        "max_dd": "MAX DD",
        "strategy_cnt": "STRATEGY CNT",
        "strategy": "STRATEGY",
    }

    markets = [market] if market else ["cn", "us"]

    for mkt in markets:
        csv_path = FINANCE_ROOT / f"data/{mkt}_stockdetail.csv"
        if not csv_path.exists():
            print(f"[{mkt.upper()}] 错误: 文件不存在 -> {csv_path}")
            continue

        pd_position_history = pd.read_csv(csv_path)
        if pd_position_history.empty:
            print(f"[{mkt.upper()}] 警告: 数据为空，跳过导出")
            continue

        mkt_date = trade_date or get_default_trade_date(mkt)

        toolkit = ToolKit("股票排名导出")
        selected_symbols, _ = toolkit.score_and_select_symbols(
            pd_position_history, column_map_default, mkt, mkt_date
        )
        toolkit.export_if_changed(selected_symbols, mkt)


# -------------------------- 静态键名定义 --------------------------
_init_cfg_for_keys = load_config()

ROOT_KEYS = list(_init_cfg_for_keys.get("weights", {}).keys())
IND_KEYS = list(_init_cfg_for_keys.get("sub_weights", {}).get("industry", {}).keys())
PNL_KEYS = list(_init_cfg_for_keys.get("sub_weights", {}).get("pnl", {}).keys())
STA_KEYS = list(_init_cfg_for_keys.get("sub_weights", {}).get("stability", {}).keys())
STR_KEYS = list(_init_cfg_for_keys.get("sub_weights", {}).get("strategy", {}).keys())
SCORING_GROUPS = {
    "root": ("Global Weights", None, ROOT_KEYS),
    "sta": ("Stability Sub-weights", "stability", STA_KEYS),
    "ind": ("Industry Sub-weights", "industry", IND_KEYS),
    "pnl": ("PnL Sub-weights", "pnl", PNL_KEYS),
    "str": ("Strategy Sub-weights", "strategy", STR_KEYS),
}
WEIGHT_UNITS = 100
STK_KEYS = list(_init_cfg_for_keys.get("stock_filter", {}).keys())
CHT_KEYS = list(_init_cfg_for_keys.get("chart_display", {}).keys())

# Runtime section mirrors llm_config.yaml. Each key maps to a path in that file so a save
# writes both the applied scoring_weights.json and the live llm_config.yaml. Defaults come from
# default_scoring_weights.json so the card still renders if the active file predates this section.
# The schema lives in app_config so this page and the MCP adapter can never drift apart.
from finance.utility import app_config as _app_config
from finance.utility.app_config import (
    RUNTIME_BOUNDS,
    RUNTIME_LLM_PATHS,
    validate_runtime_patch,
    validate_runtime_values,
)

RUNTIME_KEYS = list(RUNTIME_LLM_PATHS)
RUNTIME_DEFAULTS = _init_cfg_for_keys.get("runtime", {}) or load_default_config().get("runtime", {})

_bt_cfg_for_keys = _init_cfg_for_keys.get("backtest_settings", {})
BT_MACD_KEYS = list(_bt_cfg_for_keys.get("macd", {}).keys())
BT_MA_KEYS = list(_bt_cfg_for_keys.get("moving_average", {}).keys())
BT_VOL_KEYS = list(_bt_cfg_for_keys.get("volume_ma", {}).keys())
BT_WIN_KEYS = list(_bt_cfg_for_keys.get("window_metrics", {}).keys())
BT_FLOW_KEYS = list(_bt_cfg_for_keys.get("capital_flow", {}).keys())
BT_CONVERGENCE_KEYS = list(_bt_cfg_for_keys.get("ma_convergence", {}).keys())
BT_EXIT_KEYS = list(_bt_cfg_for_keys.get("exit_rules", {}).keys())

SCHEDULE_KEYS = list(_init_cfg_for_keys.get("schedule_settings", {}).keys())
if not SCHEDULE_KEYS:
    SCHEDULE_KEYS = [
        "cn_stock_cron",
        "us_stock_cron",
        "cn_proxy_cron",
        "oversea_proxy_cron",
        "cn_actions_cron",
        "us_actions_cron",
    ]


# -------------------------- 卡片构建函数 --------------------------
def _scoring_units(cfg, section, keys):
    """Prepare an exact 0.01-step draft, including for legacy settings."""
    values = cfg.get("weights", {}) if section is None else cfg.get("sub_weights", {}).get(section, {})
    weights = []
    for key in keys:
        try:
            weight = Decimal(str(values.get(key, 0)))
        except InvalidOperation:
            weight = Decimal(0)
        weights.append(min(Decimal(1), max(Decimal(0), weight)) if weight.is_finite() else Decimal(0))
    total = sum(weights)
    if not total:
        weights = [Decimal(1)] * len(keys)
        total = len(keys)
    shares = [weight * WEIGHT_UNITS / total for weight in weights]
    units = [int(share) for share in shares]
    ranked = sorted(range(len(shares)), key=lambda index: shares[index] - units[index], reverse=True)
    for index in ranked[:WEIGHT_UNITS - sum(units)]:
        units[index] += 1
    return units


def _scoring_slider_ids(group, keys):
    return [f"slider_{group}_{key}" for key in keys]


def build_scoring_card(cfg, group, title, section, keys):
    sliders = _scoring_slider_ids(group, keys)
    units = _scoring_units(cfg, section, keys)
    rows = []
    for key, slider_id, unit in zip(keys, sliders, units):
        label = LABEL_MAPPING.get(key, key)
        weight = unit / WEIGHT_UNITS
        rows.append(
            dbc.Row(
                [
                    dbc.Label(label, className="mb-0 fw-normal l2_label"),
                    dbc.Col(
                        html.Div(
                            [
                                html.Div(
                                    dcc.Slider(
                                        id=slider_id,
                                        min=0,
                                        max=1,
                                        step=0.01,
                                        value=weight,
                                        updatemode="drag",
                                        marks=None,
                                        tooltip={"placement": "top", "always_visible": False},
                                        className="mb-0 weight-slider-primary scoring-slider",
                                    ),
                                    id=f"{slider_id}_range",
                                    className="scoring-slider-range",
                                ),
                                html.Div(
                                    [
                                        html.Span(str(mark), style={"--scoring-mark": str(mark)})
                                        for mark in (0.25, 0.5, 0.75, 1)
                                    ],
                                    className="scoring-slider-marks",
                                    **{"aria-hidden": "true"},
                                ),
                            ],
                            className="scoring-slider-ruler",
                        ),
                        className="weight-slider-column",
                    ),
                    html.Div(
                        [
                            _weight_current_value(slider_id, weight, 0.01),
                            html.Button(
                                id=f"{slider_id}_pin",
                                type="button",
                                className="scoring-pin",
                                title="Switch between automatic rebalancing and a fixed weight",
                                **{"aria-pressed": "false", "aria-label": f"Fix {label} weight"},
                            ),
                        ],
                        className="scoring-weight-controls",
                    ),
                ],
                className="mb-3 align-items-center",
            )
        )
    return dbc.Card(
        [
            dcc.Store(
                id=f"scoring-draft-{group}",
                data={"group": group, "sliders": sliders, "units": units, "pinned": [False] * len(keys)},
            ),
            dbc.CardHeader(
                [html.H3(title, className="fs-5 fw-bold text-dark l1_label"),
                 html.Span("Total 1.00", className="scoring-total")],
                className="scoring-card-header",
            ),
            dbc.CardBody(rows, className="py-3 card-body"),
            html.P(id=f"scoring-status-{group}", className="scoring-status", role="status"),
        ],
        className="h-100 shadow-sm border-0 rounded-3 mb-4 weight-config-card",
    )


def build_stock_filter_card(cfg):
    row_list = []
    for k in STK_KEYS:
        display_text = LABEL_MAPPING.get(k, k)
        is_days = k == "collection_days"
        is_quantile = k == "quantile"

        min_v = 1 if is_days else (0.8 if is_quantile else 0)
        max_v = 30 if is_days else (0.99 if is_quantile else 1)
        step_v = 1 if is_days else 0.01

        if is_days:
            marks_v = {10: "10", 20: "20", 30: "30"}
        elif is_quantile:
            marks_v = {0.85: "0.85", 0.9: "0.9", 0.95: "0.95", 0.99: "0.99"}
        else:
            marks_v = {0.25: "0.25", 0.5: "0.5", 0.75: "0.75", 1: "1"}

        row_list.append(
            dbc.Row(
                [
                    dbc.Label(
                        display_text, width=2, className="mb-0 fw-normal l2_label"
                    ),
                    dbc.Col(
                        dcc.Slider(
                            id=f"slider_stk_{k}",
                            min=min_v,
                            max=max_v,
                            step=step_v,
                            value=cfg.get("stock_filter", {}).get(
                                k, 0.95 if is_quantile else 0
                            ),
                            marks=marks_v,
                            tooltip={"placement": "top", "always_visible": False},
                            className="mb-0 weight-slider-primary",
                            drag_value=0,
                            disabled=False,
                        ),
                        className="weight-slider-column",
                        width=8,
                    ),
                    _weight_current_value(
                        f"slider_stk_{k}",
                        cfg.get("stock_filter", {}).get(k, 0.95 if is_quantile else 0),
                        step_v,
                    ),
                ],
                className="mb-3 align-items-center",
            )
        )
    return dbc.Card(
        [
            dbc.CardHeader(
                html.H3(
                    LABEL_MAPPING.get("stock_filter", "Stock Filter"),
                    className="fs-5 fw-bold text-dark l1_label",
                )
            ),
            dbc.CardBody(row_list, className="py-3 card-body"),
        ],
        className="h-100 shadow-sm border-0 rounded-3 mb-4 weight-config-card",
    )


def build_chart_display_card(cfg):
    row_list = []
    for k in CHT_KEYS:
        display_text = LABEL_MAPPING.get(k, k)
        if k == "kline_limit":
            min_v, max_v, step_v = 0, 20, 1
            marks_v = {10: "10", 20: "20"}
        elif k in ("chart_time_range", "minichart_time_range"):
            min_v = 10
            max_v = 200 if k == "chart_time_range" else 120
            step_v = 5
            marks_v = (
                {50: "50", 100: "100", 150: "150", 200: "200"}
                if k == "chart_time_range"
                else {30: "30", 60: "60", 90: "90", 120: "120"}
            )
        elif k == "min_kline_time_range":
            min_v, max_v, step_v = 0, 400, 5
            marks_v = {100: "100", 200: "200", 300: "300", 400: "400"}
        else:
            min_v, max_v, step_v = 0, 100, 1
            marks_v = {100: "100"}

        row_list.append(
            dbc.Row(
                [
                    dbc.Label(
                        display_text, width=2, className="mb-0 fw-normal l2_label"
                    ),
                    dbc.Col(
                        dcc.Slider(
                            id=f"slider_cht_{k}",
                            min=min_v,
                            max=max_v,
                            step=step_v,
                            value=cfg.get("chart_display", {}).get(k, min_v),
                            marks=marks_v,
                            tooltip={"placement": "top", "always_visible": False},
                            className="mb-0 weight-slider-primary",
                            drag_value=0,
                            disabled=False,
                        ),
                        className="weight-slider-column",
                        width=8,
                    ),
                    _weight_current_value(
                        f"slider_cht_{k}",
                        cfg.get("chart_display", {}).get(k, min_v),
                        step_v,
                    ),
                ],
                className="mb-3 align-items-center",
            )
        )

    return dbc.Card(
        [
            dbc.CardHeader(
                html.H3(
                    LABEL_MAPPING.get("chart_display", "Chart Display"),
                    className="fs-5 fw-bold text-dark l1_label",
                )
            ),
            dbc.CardBody(row_list, className="py-3 card-body"),
        ],
        className="h-100 shadow-sm border-0 rounded-3 mb-4 weight-config-card",
    )


def build_runtime_card(cfg):
    """Session & concurrency inputs whose values are mirrored into llm_config.yaml on save."""
    runtime_cfg = {**RUNTIME_DEFAULTS, **(cfg.get("runtime", {}) or {})}
    row_list = []
    for k in RUNTIME_KEYS:
        min_v, max_v, step_v, is_int = RUNTIME_BOUNDS[k]
        value = runtime_cfg.get(k, RUNTIME_DEFAULTS.get(k, min_v))
        row_list.append(
            dbc.Row(
                [
                    dbc.Label(
                        LABEL_MAPPING.get(k, k), width=4, className="mb-0 fw-normal l2_label"
                    ),
                    dbc.Col(
                        dbc.Input(
                            id=f"input_rt_{k}",
                            type="number",
                            min=min_v,
                            max=max_v,
                            step=step_v,
                            value=value,
                            debounce=True,
                            className="custom-grp-input",
                        ),
                        width=8,
                    ),
                ],
                className="mb-3 align-items-center",
            )
        )
    return dbc.Card(
        [
            dbc.CardHeader(
                html.H3(
                    LABEL_MAPPING.get("runtime", "Session & Concurrency"),
                    className="fs-5 fw-bold text-dark l1_label",
                )
            ),
            dbc.CardBody(
                [
                    html.P(
                        "These mirror llm_config.yaml (tasks / retention / chat), so saving writes "
                        "both this file and that one. Concurrency, planner slots and the retention "
                        "limits are read once at startup, so restart the MCP service (and Dash for "
                        "planner slots / login session) to apply them; the chat limits "
                        "(session idle, max conversations, max history turns) apply to new messages "
                        "immediately.",
                        className="scoring-instructions mb-3",
                    ),
                    *row_list,
                ],
                className="py-3 card-body",
            ),
        ],
        className="h-100 shadow-sm border-0 rounded-3 mb-4 weight-config-card",
    )


def _llm_config_lock(target: Path):
    """Advisory lock guarding llm_config.yaml against concurrent Dash + MCP writers.

    Both entry points rewrite the whole file round-trip, so without a shared lock the last writer
    would silently drop the other's keys. The lock lives in a sidecar file because the target may
    not exist yet; the sidecar is created with O_CREAT so two racers still take the same inode.
    """
    import fcntl
    from contextlib import contextmanager

    @contextmanager
    def acquire():
        target.parent.mkdir(parents=True, exist_ok=True)
        sidecar = target.with_name(f".{target.name}.lock")
        handle = os.open(str(sidecar), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            os.close(handle)

    return acquire()


def _write_llm_runtime(values: dict) -> None:
    """Persist runtime values into llm_config.yaml, preserving comments via ruamel round-trip.

    Bounds are validated before the file is opened, and the concurrency ceiling against the values
    already in llm_config.yaml, so a partial write cannot leave the two limits in an impossible
    pair. The path is read from app_config at call time so callers (and tests) can retarget it.
    """
    from ruamel.yaml import YAML

    validate_runtime_values(values)
    target = Path(_app_config.APP_CONFIG_PATH)
    with _llm_config_lock(target):
        yaml = YAML(typ="rt")
        yaml.preserve_quotes = True
        yaml.indent(mapping=2, sequence=4, offset=2)
        data = yaml.load(target.read_text(encoding="utf-8")) if target.exists() else {}
        data = data or {}
        # Read the limits already in force from llm_config.yaml, walking each mapped path the same
        # way the write below does, so the ceiling check judges the real current pair.
        def _current_value(path):
            node = data
            for segment in path:
                if not isinstance(node, dict):
                    return None
                node = node.get(segment)
            return node

        current = {key: _current_value(path) for key, path in RUNTIME_LLM_PATHS.items()}
        for key, value in validate_runtime_patch(values, current).items():
            path = RUNTIME_LLM_PATHS[key]
            node = data
            for segment in path[:-1]:
                node = node.setdefault(segment, {})
            node[path[-1]] = value
        tmp = target.with_suffix(".yaml.tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            yaml.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)


def format_to_sci(val) -> str:
    if val is None or val == "":
        return ""
    try:
        f_val = float(val)
        if f_val == float("inf"):
            return "inf"
        s = f"{f_val:.2e}"
        num, exp = s.split("e")
        num_str = f"{float(num):g}"
        exp_int = int(exp)
        return f"{num_str}e{exp_int}" if exp_int != 0 else num_str
    except (ValueError, TypeError):
        return str(val)


def build_grouping_settings_card(cfg: dict) -> dbc.Card:
    grp_cfg = cfg.get("grouping_settings_cn", {})
    etf_cfg = cfg.get("grouping_settings_etf", {})
    mode = grp_cfg.get("grouping_mode", "manual")

    card_body = [
        html.Div(
            [
                html.Span(f"{LABEL_MAPPING['market']}：", className="grp-label-fixed"),
                dbc.RadioItems(
                    id="grp_market",
                    options=[
                        {"label": "A-Share", "value": "cn"},
                        {"label": "US Market", "value": "us"},
                    ],
                    value="cn",
                    className="custom-grp-radio",
                ),
            ],
            className="grp-flex-row",
        ),
        html.Div(
            [
                html.Span(
                    f"{LABEL_MAPPING['grouping_mode']}：", className="grp-label-fixed"
                ),
                dbc.RadioItems(
                    id="grp_mode",
                    options=[
                        {"label": "Custom Bins", "value": "manual"},
                        {"label": "Auto Groups", "value": "auto"},
                    ],
                    value=mode,
                    className="custom-grp-radio",
                ),
            ],
            className="grp-flex-row",
        ),
        html.Div(
            [
                html.Div(
                    [
                        html.Label(LABEL_MAPPING["bins"], className="mb-1 l2_label"),
                        dbc.Input(
                            id="grp_bins",
                            type="text",
                            value=str(grp_cfg.get("bins", "")),
                            placeholder="e.g. 2e9, 1e10, 5e10, inf",
                            disabled=(mode != "manual"),
                            className="custom-grp-input",
                        ),
                    ],
                    style={"flex": "2"},
                ),
                html.Div(
                    [
                        html.Label(
                            LABEL_MAPPING["n_groups"],
                            className="mb-1 l2_label text-truncate",
                        ),
                        dbc.Input(
                            id="grp_n_groups",
                            type="number",
                            min=1,
                            max=50,
                            step=1,
                            value=grp_cfg.get("n_groups", 5),
                            disabled=(mode == "manual"),
                            className="custom-grp-input",
                        ),
                    ],
                    style={"flex": "1"},
                ),
                html.Div(
                    [
                        html.Label(
                            LABEL_MAPPING["top_n_per_group"],
                            className="mb-1 l2_label text-truncate",
                        ),
                        dbc.Input(
                            id="grp_top_n",
                            type="number",
                            min=1,
                            max=500,
                            step=1,
                            value=grp_cfg.get("top_n_per_group", 10),
                            className="custom-grp-input",
                        ),
                    ],
                    style={"flex": "1"},
                ),
            ],
            className="grp-inputs-row",
        ),
        html.Div(
            [
                html.Div(
                    "ETF Grouping Config (Auto Mode Only)",
                    className="fw-bold mb-2 text-secondary fs-6",
                ),
                html.Div(
                    [
                        html.Div(
                            [
                                html.Label(
                                    LABEL_MAPPING.get("min_threshold", "Min Threshold"),
                                    className="mb-1 l2_label text-truncate",
                                ),
                                dbc.Input(
                                    id="etf_min_threshold",
                                    type="text",
                                    value=format_to_sci(
                                        etf_cfg.get("min_threshold", "5e9")
                                    ),
                                    placeholder="e.g. 5e9",
                                    className="custom-grp-input",
                                ),
                            ],
                            style={"flex": "1"},
                        ),
                        html.Div(
                            [
                                html.Label(
                                    LABEL_MAPPING.get("n_groups", "Auto Groups"),
                                    className="mb-1 l2_label text-truncate",
                                ),
                                dbc.Input(
                                    id="etf_n_groups",
                                    type="number",
                                    min=1,
                                    max=50,
                                    step=1,
                                    value=etf_cfg.get("n_groups", 1),
                                    className="custom-grp-input",
                                ),
                            ],
                            style={"flex": "1"},
                        ),
                        html.Div(
                            [
                                html.Label(
                                    LABEL_MAPPING.get("top_n_per_group", "Top N"),
                                    className="mb-1 l2_label text-truncate",
                                ),
                                dbc.Input(
                                    id="etf_top_n",
                                    type="number",
                                    min=1,
                                    max=500,
                                    step=1,
                                    value=etf_cfg.get("top_n_per_group", 50),
                                    className="custom-grp-input",
                                ),
                            ],
                            style={"flex": "1"},
                        ),
                    ],
                    className="grp-inputs-row",
                ),
            ],
            id="etf_settings_container",
            className="border-top pt-3 mt-3",
        ),
    ]

    return dbc.Card(
        [
            dbc.CardHeader(
                html.H3(
                    LABEL_MAPPING.get(
                        "grouping_settings", "Market & Grouping Settings"
                    ),
                    className="fs-5 fw-bold text-dark l1_label",
                )
            ),
            dbc.CardBody(card_body, className="py-3 card-body"),
        ],
        className="h-100 shadow-sm border-0 rounded-3 mb-4 weight-config-card",
    )


def get_slider_bounds_and_marks(k: str):
    if k in ("macd_fast_period", "macd_slow_period", "macd_signal_period"):
        return 0, 30, 1, {10: "10", 20: "20", 30: "30"}
    elif k == "ma_short_period":
        return 0, 30, 1, {10: "10", 20: "20", 30: "30"}
    elif k == "ma_mid_period":
        return 0, 90, 1, {30: "30", 60: "60", 90: "90"}
    elif k == "ma_long_period":
        return 0, 150, 1, {50: "50", 100: "100", 150: "150"}
    elif k == "annual_ma_period":
        return 200, 260, 1, {220: "220", 240: "240", 260: "260"}
    elif k == "vol_short_period":
        return 0, 20, 1, {10: "10", 20: "20"}
    elif k == "vol_mid_period":
        return 0, 40, 1, {10: "10", 20: "20", 30: "30", 40: "40"}
    elif k == "vol_long_period":
        return 0, 60, 1, {20: "20", 40: "40", 60: "60"}
    elif k == "short_term_window":
        return 0, 20, 1, {10: "10", 20: "20"}
    elif k == "risk_window":
        return 0, 60, 1, {20: "20", 40: "40", 60: "60"}
    elif k == "net_inflow_short_period":
        return 5, 20, 1, {10: "10", 15: "15", 20: "20"}
    elif k == "net_inflow_mid_period":
        return 0, 60, 1, {20: "20", 40: "40", 60: "60"}

    return 0, 100, 1, {100: "100"}


def build_strategy_sub_card(category_key: str, key_list: list, cfg: dict) -> dbc.Card:
    bt_cfg = cfg.get("backtest_settings", {}).get(category_key, {})
    card_title = LABEL_MAPPING.get(category_key, category_key)

    row_list = []
    for k in key_list:
        display_text = LABEL_MAPPING.get(k, k)
        val = bt_cfg.get(k, 0)
        min_v, max_v, step_v, marks_v = get_slider_bounds_and_marks(k)

        row_list.append(
            dbc.Row(
                [
                    dbc.Label(
                        display_text,
                        width=2,
                        className="mb-0 fw-normal l2_label align-self-center form-label text-truncate",
                    ),
                    dbc.Col(
                        dcc.Slider(
                            id=f"slider_bt_{k}",
                            min=min_v,
                            max=max_v,
                            step=step_v,
                            value=val,
                            marks=marks_v,
                            tooltip={"placement": "top", "always_visible": False},
                            className="mb-0 weight-slider-primary",
                            drag_value=0,
                            disabled=False,
                        ),
                        className="weight-slider-column",
                        width=8,
                    ),
                    _weight_current_value(f"slider_bt_{k}", val, step_v),
                ],
                className="mb-3 align-items-center",
            )
        )

    return dbc.Card(
        [
            dbc.CardHeader(
                html.H3(card_title, className="fs-5 fw-bold text-dark l1_label")
            ),
            dbc.CardBody(row_list, className="py-3 card-body"),
        ],
        className="h-100 shadow-sm border-0 rounded-3 mb-4 weight-config-card",
    )


def build_ma_convergence_card(cfg: dict) -> dbc.Card:
    sqz_cfg = cfg.get("backtest_settings", {}).get("ma_convergence", {})

    card_body = html.Div(
        [
            html.Div(
                [
                    html.Label(
                        LABEL_MAPPING.get(
                            "ma_convergence_window", "ma_convergence_window"
                        ),
                        className="mb-1 l2_label text-truncate",
                    ),
                    dbc.Input(
                        id="input_bt_ma_convergence_window",
                        type="number",
                        min=5,
                        max=120,
                        step=1,
                        value=sqz_cfg.get("ma_convergence_window", 20),
                        className="custom-grp-input",
                    ),
                ],
                style={"flex": "1"},
            ),
            html.Div(
                [
                    html.Label(
                        LABEL_MAPPING.get(
                            "ma_convergence_threshold_pct",
                            "ma_convergence_threshold_pct",
                        ),
                        className="mb-1 l2_label text-truncate",
                    ),
                    dbc.Input(
                        id="input_bt_ma_convergence_threshold_pct",
                        type="number",
                        min=0.0,
                        max=0.5,
                        step=0.005,
                        value=sqz_cfg.get("ma_convergence_threshold_pct", 0.02),
                        className="custom-grp-input",
                    ),
                ],
                style={"flex": "1"},
            ),
            html.Div(
                [
                    html.Label(
                        LABEL_MAPPING.get(
                            "ma_convergence_min_days", "ma_convergence_min_days"
                        ),
                        className="mb-1 l2_label text-truncate",
                    ),
                    dbc.Input(
                        id="input_bt_ma_convergence_min_days",
                        type="number",
                        min=0,
                        max=30,
                        step=1,
                        value=sqz_cfg.get("ma_convergence_min_days", 5),
                        className="custom-grp-input",
                    ),
                ],
                style={"flex": "1"},
            ),
        ],
        className="grp-inputs-row",
    )

    return dbc.Card(
        [
            dbc.CardHeader(
                html.H3(
                    LABEL_MAPPING.get("ma_convergence", "MA Convergence"),
                    className="fs-5 fw-bold text-dark l1_label",
                )
            ),
            dbc.CardBody(card_body, className="py-3 card-body"),
        ],
        className="h-100 shadow-sm border-0 rounded-3 mb-4 weight-config-card",
    )


def build_exit_rules_card(cfg: dict) -> dbc.Card:
    exit_cfg = cfg.get("backtest_settings", {}).get("exit_rules", {})

    card_body = [
        html.Div(
            [
                html.Div(
                    [
                        html.Label(
                            LABEL_MAPPING.get("min_holding_days", "min_holding_days"),
                            className="mb-1 l2_label text-truncate",
                        ),
                        dbc.Input(
                            id="input_bt_min_holding_days",
                            type="number",
                            min=1,
                            max=120,
                            step=1,
                            value=exit_cfg.get("min_holding_days", 20),
                            className="custom-grp-input",
                        ),
                    ],
                    style={"flex": "1"},
                ),
                html.Div(
                    [
                        html.Label(
                            LABEL_MAPPING.get(
                                "hard_stop_loss_pct", "hard_stop_loss_pct"
                            ),
                            className="mb-1 l2_label text-truncate",
                        ),
                        dbc.Input(
                            id="input_bt_hard_stop_loss_pct",
                            type="number",
                            min=0.0,
                            max=0.5,
                            step=0.01,
                            value=exit_cfg.get("hard_stop_loss_pct", 0.10),
                            className="custom-grp-input",
                        ),
                    ],
                    style={"flex": "1"},
                ),
            ],
            className="grp-inputs-row mb-3",
        ),
        html.Div(
            [
                html.Div(
                    "Trailing Take-Profit Tiers (Profit Threshold / Drawback)",
                    className="fw-bold mb-2 text-secondary fs-6",
                ),
                html.Div(
                    [
                        html.Div(
                            [
                                html.Label(
                                    "Tier 1 Profit",
                                    className="mb-1 l2_label text-truncate",
                                ),
                                dbc.Input(
                                    id="input_bt_trailing_tp_tier_1_threshold",
                                    type="number",
                                    value=exit_cfg.get(
                                        "trailing_tp_tier_1_threshold", 1.0
                                    ),
                                    min=0,
                                    max=5,
                                    step=0.05,
                                    placeholder="Profit",
                                    className="custom-grp-input",
                                ),
                            ],
                            style={"flex": "1"},
                        ),
                        html.Div(
                            [
                                html.Label(
                                    "Tier 1 Drawback",
                                    className="mb-1 l2_label text-truncate",
                                ),
                                dbc.Input(
                                    id="input_bt_trailing_tp_tier_1_drawback",
                                    type="number",
                                    value=exit_cfg.get(
                                        "trailing_tp_tier_1_drawback", 0.2
                                    ),
                                    min=0,
                                    max=1,
                                    step=0.05,
                                    placeholder="Drawback",
                                    className="custom-grp-input",
                                ),
                            ],
                            style={"flex": "1"},
                        ),
                    ],
                    className="grp-inputs-row mb-3",
                ),
                html.Div(
                    [
                        html.Div(
                            [
                                html.Label(
                                    "Tier 2 Profit",
                                    className="mb-1 l2_label text-truncate",
                                ),
                                dbc.Input(
                                    id="input_bt_trailing_tp_tier_2_threshold",
                                    type="number",
                                    value=exit_cfg.get(
                                        "trailing_tp_tier_2_threshold", 0.5
                                    ),
                                    min=0,
                                    max=5,
                                    step=0.05,
                                    placeholder="Profit",
                                    className="custom-grp-input",
                                ),
                            ],
                            style={"flex": "1"},
                        ),
                        html.Div(
                            [
                                html.Label(
                                    "Tier 2 Drawback",
                                    className="mb-1 l2_label text-truncate",
                                ),
                                dbc.Input(
                                    id="input_bt_trailing_tp_tier_2_drawback",
                                    type="number",
                                    value=exit_cfg.get(
                                        "trailing_tp_tier_2_drawback", 0.3
                                    ),
                                    min=0,
                                    max=1,
                                    step=0.05,
                                    placeholder="Drawback",
                                    className="custom-grp-input",
                                ),
                            ],
                            style={"flex": "1"},
                        ),
                    ],
                    className="grp-inputs-row mb-3",
                ),
                html.Div(
                    [
                        html.Div(
                            [
                                html.Label(
                                    "Tier 3 Profit",
                                    className="mb-1 l2_label text-truncate",
                                ),
                                dbc.Input(
                                    id="input_bt_trailing_tp_tier_3_threshold",
                                    type="number",
                                    value=exit_cfg.get(
                                        "trailing_tp_tier_3_threshold", 0.2
                                    ),
                                    min=0,
                                    max=5,
                                    step=0.05,
                                    placeholder="Profit",
                                    className="custom-grp-input",
                                ),
                            ],
                            style={"flex": "1"},
                        ),
                        html.Div(
                            [
                                html.Label(
                                    "Tier 3 Drawback",
                                    className="mb-1 l2_label text-truncate",
                                ),
                                dbc.Input(
                                    id="input_bt_trailing_tp_tier_3_drawback",
                                    type="number",
                                    value=exit_cfg.get(
                                        "trailing_tp_tier_3_drawback", 0.5
                                    ),
                                    min=0,
                                    max=1,
                                    step=0.05,
                                    placeholder="Drawback",
                                    className="custom-grp-input",
                                ),
                            ],
                            style={"flex": "1"},
                        ),
                    ],
                    className="grp-inputs-row mb-2",
                ),
            ]
        ),
    ]

    return dbc.Card(
        [
            dbc.CardHeader(
                html.H3(
                    LABEL_MAPPING.get("exit_rules", "Stop Loss & Trailing Take-Profit"),
                    className="fs-5 fw-bold text-dark l1_label",
                )
            ),
            dbc.CardBody(card_body, className="py-3 card-body"),
        ],
        className="h-100 shadow-sm border-0 rounded-3 mb-4 weight-config-card",
    )


def create_schedule_card(config: dict) -> html.Div:
    sch_cfg = config.get("schedule_settings", {})

    strategy_schedules = [
        ("cn_stock_cron", sch_cfg.get("cn_stock_cron", "30 15 * * *")),
        ("us_stock_cron", sch_cfg.get("us_stock_cron", "00 07 * * *")),
    ]

    proxy_schedules = [
        ("cn_proxy_cron", sch_cfg.get("cn_proxy_cron", "30 07 * * *")),
        ("oversea_proxy_cron", sch_cfg.get("oversea_proxy_cron", "30 08 * * *")),
    ]

    actions_schedules = [
        ("cn_actions_cron", sch_cfg.get("cn_actions_cron", "0 6 * * 0")),
        ("us_actions_cron", sch_cfg.get("us_actions_cron", "30 6 * * 0")),
    ]

    def render_cron_input(key_name: str, val: str):
        return html.Div(
            [
                html.Label(
                    LABEL_MAPPING.get(key_name, key_name),
                    htmlFor=f"input_cron_{key_name}",
                    className="mb-1 l2_label text-truncate",
                ),
                dbc.Input(
                    id=f"input_cron_{key_name}",
                    type="text",
                    value=val,
                    placeholder="e.g. 0 6 * * 0",
                    autoComplete="off",
                    className="custom-grp-input",
                ),
            ],
            style={"flex": "1"},
        )

    strategy_card = dbc.Card(
        [
            dbc.CardHeader(
                html.H3(
                    LABEL_MAPPING.get(
                        "strategy_schedule", "Strategy Execution Schedule"
                    ),
                    className="fs-5 fw-bold text-dark l1_label mb-0",
                )
            ),
            dbc.CardBody(
                html.Div(
                    [render_cron_input(k, v) for k, v in strategy_schedules],
                    className="grp-inputs-row",
                ),
                className="py-3 card-body",
            ),
        ],
        className="h-100 shadow-sm border-0 rounded-3 mb-4 weight-config-card",
    )

    proxy_card = dbc.Card(
        [
            dbc.CardHeader(
                html.H3(
                    LABEL_MAPPING.get("proxy_schedule", "Proxy Execution Schedule"),
                    className="fs-5 fw-bold text-dark l1_label mb-0",
                )
            ),
            dbc.CardBody(
                html.Div(
                    [render_cron_input(k, v) for k, v in proxy_schedules],
                    className="grp-inputs-row",
                ),
                className="py-3 card-body",
            ),
        ],
        className="h-100 shadow-sm border-0 rounded-3 mb-4 weight-config-card",
    )

    actions_card = dbc.Card(
        [
            dbc.CardHeader(
                html.H3(
                    LABEL_MAPPING.get(
                        "actions_schedule", "Corporate Actions Fetch Schedule"
                    ),
                    className="fs-5 fw-bold text-dark l1_label mb-0",
                )
            ),
            dbc.CardBody(
                html.Div(
                    [render_cron_input(k, v) for k, v in actions_schedules],
                    className="grp-inputs-row",
                ),
                className="py-3 card-body",
            ),
        ],
        className="h-100 shadow-sm border-0 rounded-3 mb-4 weight-config-card",
    )

    return html.Div([strategy_card, proxy_card, actions_card], className="settings-card-grid")


# -------------------------- 页面布局 --------------------------
def create_layout(app: Dash):
    init_config_files()
    init_cfg = (
        load_config()
    )  # 逻辑1：服务重新启动/加载页面时，加载 scoring_weights.json

    cash_multiplier_cfg = (
        init_cfg.get("backtest_settings", {}).get("cash_multipliers") or {}
    )
    startup_cash_card = dbc.Card(
        [
            dbc.CardHeader(
                html.H3(
                    "Startup Cash Multipliers",
                    className="fs-5 fw-bold text-dark l1_label",
                )
            ),
            dbc.CardBody(
                html.Div(
                    [
                        html.Div(
                            [
                                html.Label(
                                    "Main Strategy (CN / US)",
                                    className="mb-1 l2_label text-truncate",
                                ),
                                dbc.Input(
                                    id="input_bt_main_cash_multiplier",
                                    type="number",
                                    min=0.1,
                                    max=10,
                                    step=0.1,
                                    value=cash_multiplier_cfg.get("main_strategy")
                                    or 1.0,
                                    className="custom-grp-input",
                                ),
                            ],
                            style={"flex": "1"},
                        ),
                        html.Div(
                            [
                                html.Label(
                                    "Dynamic & Backtest Pages",
                                    className="mb-1 l2_label text-truncate",
                                ),
                                dbc.Input(
                                    id="input_bt_dynamic_backtest_cash_multiplier",
                                    type="number",
                                    min=0.1,
                                    max=10,
                                    step=0.1,
                                    value=cash_multiplier_cfg.get("dynamic_backtest")
                                    or 1.5,
                                    className="custom-grp-input",
                                ),
                            ],
                            style={"flex": "1"},
                        ),
                    ],
                    className="grp-inputs-row",
                ),
                className="py-3 card-body",
            ),
        ],
        className="h-100 shadow-sm border-0 rounded-3 mb-4 weight-config-card",
    )

    weights = html.Div(
        [
            dcc.Store(id="scoring-reset"),
            html.P(
                "Edited weights are pinned. Other unpinned weights absorb the change. Unpin a weight to let it rebalance.",
                className="scoring-instructions settings-wide-card",
            ),
            *(build_scoring_card(init_cfg, group, *spec) for group, spec in SCORING_GROUPS.items()),
        ],
        className="settings-card-grid",
    )
    runtime = html.Div(
        [
            build_chart_display_card(init_cfg),
            build_runtime_card(init_cfg),
        ],
        className="settings-card-grid",
    )
    strategy = html.Div(
        [
            html.Div(startup_cash_card, className="settings-wide-card"),
            build_stock_filter_card(init_cfg),
            build_grouping_settings_card(init_cfg),
            build_strategy_sub_card("macd", BT_MACD_KEYS, init_cfg),
            build_strategy_sub_card("moving_average", BT_MA_KEYS, init_cfg),
            build_strategy_sub_card("volume_ma", BT_VOL_KEYS, init_cfg),
            build_strategy_sub_card("window_metrics", BT_WIN_KEYS, init_cfg),
            build_strategy_sub_card("capital_flow", BT_FLOW_KEYS, init_cfg),
            build_ma_convergence_card(init_cfg),
            html.Div(build_exit_rules_card(init_cfg), className="settings-wide-card"),
        ],
        className="settings-card-grid",
    )
    panels = [
        ("weights", "Scoring & display", "Set the relative importance of each signal and the chart display ranges.", weights),
        ("strategy", "Strategy rules", "Set capital, stock filters, signals, and exit conditions.", strategy),
        ("runtime", "Runtime", "Set chart display ranges, session lifetimes, and task concurrency (mirrored into llm_config.yaml).", runtime),
        ("schedule", "Scheduled jobs", "Edit the cron expressions for strategy runs, proxies, and corporate actions.",
         create_schedule_card(init_cfg)),
    ]
    navigation = dcc.RadioItems(
        id="settings-section",
        options=[
            {"label": "Weights", "value": "weights"},
            {"label": "Strategy", "value": "strategy"},
            {"label": "Runtime", "value": "runtime"},
            {"label": "Schedule", "value": "schedule"},
        ],
        value="weights",
        className="settings-section-nav",
    )
    actions = html.Div(
        [
            html.Div(id="save-msg", className="settings-save-message", role="status", **{"aria-live": "polite"}),
            html.Div(
                [
                    dbc.Button("Save changes", id="btn-save", className="settings-save-primary"),
                    dbc.Button("Save as default", id="btn-save-default", className="settings-save-secondary"),
                    dbc.Button("Reset to default", id="btn-reset", className="settings-reset"),
                ],
                className="settings-action-buttons",
            ),
        ],
        className="settings-action-bar",
    )
    preview = html.Details(
        [
            html.Summary("Live JSON preview"),
            dcc.Textarea(
                id="json-preview", className="json-preview-box", readOnly=True,
                title="Live configuration JSON",
            ),
        ],
        className="settings-json",
    )
    return html.Div(
        [
            html.Header(
                [
                    html.H1("Settings"),
                    html.P("Configure scoring, strategy rules, and scheduled jobs."),
                    html.Div(
                        [
                            settings_link("Users", USERS_PATH) if session_role() == "admin" else None,
                            html.Button("Sign out", id="settings-logout", type="button",
                                        className="settings-heading-link"),
                        ],
                        className="settings-heading-actions",
                    ),
                ],
                className="settings-heading",
            ),
            html.Div(id="settings-logout-status", role="status"),
            html.Div(
                [
                    html.Aside(
                        [navigation, actions],
                        className="settings-sidebar",
                        **{"aria-label": "Settings sections and actions"},
                    ),
                    html.Div(
                        [
                            html.Section(
                                [
                                    html.Header(
                                        [html.H2(title, id=f"settings-{key}-title"), html.P(description)],
                                        className="settings-section-heading",
                                    ),
                                    content,
                                ],
                                id=f"settings-panel-{key}",
                                hidden=key != "weights",
                                **{"aria-labelledby": f"settings-{key}-title"},
                            )
                            for key, title, description, content in panels
                        ] + [preview],
                        id="settings-main",
                        className="settings-content",
                    ),
                ],
                className="settings-workspace",
            ),
        ],
        className="page settings-page",
    )


# -------------------------- Slider 当前值标记 --------------------------
def _format_slider_mark_value(value, step):
    if value is None or value == "":
        return ""
    step_text = f"{float(step):.8f}".rstrip("0").rstrip(".")
    precision = len(step_text.partition(".")[2]) if "." in step_text else 0
    precision = min(precision, 4)
    rounded_value = round(float(value), precision)
    if precision == 0:
        return str(int(rounded_value))
    return f"{rounded_value:.{precision}f}".rstrip("0").rstrip(".")


def _weight_current_value(slider_id, value, step):
    return html.Span(
        _format_slider_mark_value(value, step),
        id=f"{slider_id}_value",
        className="weight-current-value",
    )


def _settings_slider_mark_specs():
    specs = []
    common_marks = {0.25: "0.25", 0.5: "0.5", 0.75: "0.75", 1: "1"}

    for key in STK_KEYS:
        is_days = key == "collection_days"
        is_quantile = key == "quantile"
        min_value = 1 if is_days else (0.8 if is_quantile else 0)
        max_value = 30 if is_days else (0.99 if is_quantile else 1)
        step = 1 if is_days else 0.01
        if is_days:
            marks = {10: "10", 20: "20", 30: "30"}
        elif is_quantile:
            marks = {0.85: "0.85", 0.9: "0.9", 0.95: "0.95", 0.99: "0.99"}
        else:
            marks = common_marks
        specs.append((f"slider_stk_{key}", min_value, max_value, step, marks))

    for key in CHT_KEYS:
        if key == "kline_limit":
            min_value, max_value, step, marks = 0, 20, 1, {10: "10", 20: "20"}
        elif key in ("chart_time_range", "minichart_time_range"):
            min_value = 10
            max_value = 200 if key == "chart_time_range" else 120
            step = 5
            marks = (
                {50: "50", 100: "100", 150: "150", 200: "200"}
                if key == "chart_time_range"
                else {30: "30", 60: "60", 90: "90", 120: "120"}
            )
        elif key == "min_kline_time_range":
            min_value, max_value, step = 0, 400, 5
            marks = {100: "100", 200: "200", 300: "300", 400: "400"}
        else:
            min_value, max_value, step, marks = 0, 100, 1, {100: "100"}
        specs.append((f"slider_cht_{key}", min_value, max_value, step, marks))

    for keys in (BT_MACD_KEYS, BT_MA_KEYS, BT_VOL_KEYS, BT_WIN_KEYS, BT_FLOW_KEYS):
        for key in keys:
            min_value, max_value, step, marks = get_slider_bounds_and_marks(key)
            specs.append((f"slider_bt_{key}", min_value, max_value, step, marks))

    return specs


# -------------------------- 回调注册主函数 --------------------------
def register_callbacks(app: Dash):
    app.clientside_callback(
        """
        function(section) {
            const sectionChanged = dash_clientside.callback_context.triggered_id === "settings-section";
            requestAnimationFrame(() => {
                const content = document.getElementById("settings-main");
                if (sectionChanged && content && content.getBoundingClientRect().top < 0) {
                    content.scrollIntoView();
                }
                const selectedTab = document.getElementById("tab-settings");
                const menu = selectedTab?.closest(".all-tabs");
                if (menu) {
                    const clipped = selectedTab.getBoundingClientRect().right - menu.getBoundingClientRect().right;
                    if (clipped > 0) menu.scrollLeft += Math.ceil(clipped);
                }
            });
            return ["weights", "strategy", "runtime", "schedule"].map(key => key !== section);
        }
        """,
        [Output(f"settings-panel-{key}", "hidden") for key in ("weights", "strategy", "runtime", "schedule")],
        Input("settings-section", "value"),
    )

    for group, (_, _, keys) in SCORING_GROUPS.items():
        sliders = _scoring_slider_ids(group, keys)
        draft_id = f"scoring-draft-{group}"
        app.clientside_callback(
            ClientsideFunction(namespace="settingsWeights", function_name="balance"),
            [Output(draft_id, "data"), Output(f"scoring-status-{group}", "children")]
            + [Output(slider, "value") for slider in sliders]
            + [Output(f"{slider}_pin", "aria-pressed") for slider in sliders]
            + [Output(f"{slider}_value", "children") for slider in sliders]
            + [Output(slider, "max") for slider in sliders]
            + [Output(slider, "disabled") for slider in sliders]
            + [Output(f"{slider}_range", "style") for slider in sliders],
            [Input(slider, "value") for slider in sliders]
            + [Input(f"{slider}_pin", "n_clicks") for slider in sliders]
            + [Input("scoring-reset", "data")],
            State(draft_id, "data"),
            prevent_initial_call=True,
        )

    slider_mark_specs = _settings_slider_mark_specs()
    if slider_mark_specs:

        @app.callback(
            [
                Output(f"{slider_id}_value", "children")
                for slider_id, *_ in slider_mark_specs
            ],
            [Input(slider_id, "value") for slider_id, *_ in slider_mark_specs],
        )
        def update_slider_current_values(*values):
            return [
                _format_slider_mark_value(value, step)
                for value, (_, _, _, step, _) in zip(values, slider_mark_specs)
            ]

    bt_inputs = (
        [Input(f"slider_bt_{k}", "value") for k in BT_MACD_KEYS]
        + [Input(f"slider_bt_{k}", "value") for k in BT_MA_KEYS]
        + [Input(f"slider_bt_{k}", "value") for k in BT_VOL_KEYS]
        + [Input(f"slider_bt_{k}", "value") for k in BT_WIN_KEYS]
        + [Input(f"slider_bt_{k}", "value") for k in BT_FLOW_KEYS]
        + [Input(f"input_bt_{k}", "value") for k in BT_CONVERGENCE_KEYS]
        + [Input(f"input_bt_{k}", "value") for k in BT_EXIT_KEYS]
    )

    bt_outputs = (
        [Output(f"slider_bt_{k}", "value") for k in BT_MACD_KEYS]
        + [Output(f"slider_bt_{k}", "value") for k in BT_MA_KEYS]
        + [Output(f"slider_bt_{k}", "value") for k in BT_VOL_KEYS]
        + [Output(f"slider_bt_{k}", "value") for k in BT_WIN_KEYS]
        + [Output(f"slider_bt_{k}", "value") for k in BT_FLOW_KEYS]
        + [Output(f"input_bt_{k}", "value") for k in BT_CONVERGENCE_KEYS]
        + [Output(f"input_bt_{k}", "value") for k in BT_EXIT_KEYS]
    )

    schedule_inputs = [Input(f"input_cron_{k}", "value") for k in SCHEDULE_KEYS]
    schedule_outputs = [Output(f"input_cron_{k}", "value") for k in SCHEDULE_KEYS]

    all_slider_input_list = (
        [Input(f"scoring-draft-{group}", "data") for group in SCORING_GROUPS]
        + [Input(f"slider_stk_{k}", "value") for k in STK_KEYS]
        + [Input(f"slider_cht_{k}", "value") for k in CHT_KEYS]
        + [
            Input("grp_market", "value"),
            Input("grp_mode", "value"),
            Input("grp_bins", "value"),
            Input("grp_n_groups", "value"),
            Input("grp_top_n", "value"),
            Input("etf_min_threshold", "value"),
            Input("etf_n_groups", "value"),
            Input("etf_top_n", "value"),
        ]
        + [
            Input("input_bt_main_cash_multiplier", "value"),
            Input("input_bt_dynamic_backtest_cash_multiplier", "value"),
        ]
        + bt_inputs
        + schedule_inputs
        + [Input(f"input_rt_{k}", "value") for k in RUNTIME_KEYS]
    )

    reset_outputs = (
        [Output("scoring-reset", "data")]
        + [Output(f"slider_stk_{k}", "value") for k in STK_KEYS]
        + [Output(f"slider_cht_{k}", "value") for k in CHT_KEYS]
        + [
            Output("grp_market", "value"),
            Output("grp_mode", "value"),
            Output("grp_bins", "value"),
            Output("grp_n_groups", "value"),
            Output("grp_top_n", "value"),
            Output("etf_min_threshold", "value"),
            Output("etf_n_groups", "value"),
            Output("etf_top_n", "value"),
        ]
        + [
            Output("input_bt_main_cash_multiplier", "value"),
            Output("input_bt_dynamic_backtest_cash_multiplier", "value"),
        ]
        + bt_outputs
        + schedule_outputs
        + [Output(f"input_rt_{k}", "value") for k in RUNTIME_KEYS]
    )

    @app.callback(
        [Output("grp_bins", "disabled"), Output("grp_n_groups", "disabled")],
        Input("grp_mode", "value"),
    )
    def toggle_grouping_mode(mode):
        if mode == "manual":
            return False, True
        return True, False

    @app.callback(
        [
            Output("grp_mode", "value", allow_duplicate=True),
            Output("grp_bins", "value", allow_duplicate=True),
            Output("grp_n_groups", "value", allow_duplicate=True),
            Output("grp_top_n", "value", allow_duplicate=True),
        ],
        Input("grp_market", "value"),
        prevent_initial_call=True,
    )
    def switch_market_settings(market):
        cfg = load_config()
        grp_key = f"grouping_settings_{market}"
        def_cfg = load_default_config()
        def_grp = def_cfg.get(grp_key, {})
        grp_cfg = cfg.get(grp_key, def_grp)

        return (
            grp_cfg.get("grouping_mode", "manual"),
            grp_cfg.get("bins", ""),
            grp_cfg.get("n_groups", 5),
            grp_cfg.get("top_n_per_group", 100),
        )

    @app.callback(
        Output("etf_settings_container", "style"), Input("grp_market", "value")
    )
    def toggle_etf_settings(market):
        if market == "cn":
            return {"display": "block"}
        return {"display": "none"}

    # -------------------------- 逻辑3：Reset 恢复默认 --------------------------
    @app.callback(
        reset_outputs,
        Input("btn-reset", "n_clicks"),
        prevent_initial_call=True,
    )
    def reset_to_default(n_clicks):
        if not n_clicks:
            return [no_update] * len(reset_outputs)

        def_cfg = load_default_config()

        reset_scoring = {
            group: _scoring_units(def_cfg, section, keys)
            for group, (_, section, keys) in SCORING_GROUPS.items()
        }
        reset_scoring["revision"] = n_clicks
        stk_vals = [def_cfg.get("stock_filter", {}).get(k) for k in STK_KEYS]
        cht_vals = [def_cfg.get("chart_display", {}).get(k) for k in CHT_KEYS]

        grp_cn = def_cfg.get("grouping_settings_cn", {})
        etf_cfg = def_cfg.get("grouping_settings_etf", {})
        grp_vals = [
            "cn",
            grp_cn.get("grouping_mode", "manual"),
            grp_cn.get("bins", ""),
            grp_cn.get("n_groups", 5),
            grp_cn.get("top_n_per_group", 100),
            format_to_sci(etf_cfg.get("min_threshold", "5e9")),
            etf_cfg.get("n_groups", 1),
            etf_cfg.get("top_n_per_group", 50),
        ]

        bt_cfg = def_cfg.get("backtest_settings", {})
        cash_multiplier_cfg = bt_cfg.get("cash_multipliers", {})
        cash_multiplier_vals = [
            cash_multiplier_cfg.get("main_strategy", 1.0),
            cash_multiplier_cfg.get("dynamic_backtest", 1.5),
        ]
        bt_macd = [bt_cfg.get("macd", {}).get(k) for k in BT_MACD_KEYS]
        bt_ma = [bt_cfg.get("moving_average", {}).get(k) for k in BT_MA_KEYS]
        bt_vol = [bt_cfg.get("volume_ma", {}).get(k) for k in BT_VOL_KEYS]
        bt_win = [bt_cfg.get("window_metrics", {}).get(k) for k in BT_WIN_KEYS]
        bt_flow = [bt_cfg.get("capital_flow", {}).get(k) for k in BT_FLOW_KEYS]
        bt_sqz = [bt_cfg.get("ma_convergence", {}).get(k) for k in BT_CONVERGENCE_KEYS]
        bt_exit = [bt_cfg.get("exit_rules", {}).get(k) for k in BT_EXIT_KEYS]

        sch_cfg = def_cfg.get("schedule_settings", {})
        cron_vals = [sch_cfg.get(k) for k in SCHEDULE_KEYS]

        def_cfg_runtime = {**RUNTIME_DEFAULTS, **(def_cfg.get("runtime", {}) or {})}
        rt_vals = [def_cfg_runtime.get(k) for k in RUNTIME_KEYS]

        return (
            [reset_scoring]
            + stk_vals
            + cht_vals
            + grp_vals
            + cash_multiplier_vals
            + bt_macd
            + bt_ma
            + bt_vol
            + bt_win
            + bt_flow
            + bt_sqz
            + bt_exit
            + cron_vals
            + rt_vals
        )

    # -------------------------- 逻辑2：Save 与 Save as Default --------------------------
    @app.callback(
        [Output("json-preview", "value"), Output("save-msg", "children")],
        [Input("btn-save", "n_clicks"), Input("btn-save-default", "n_clicks")]
        + all_slider_input_list,
    )
    def update_and_save(btn_save_clicks, btn_save_default_clicks, *args):
        idx = len(SCORING_GROUPS)
        scoring = {}
        for draft, (group, (title, section, keys)) in zip(args[:idx], SCORING_GROUPS.items()):
            units = draft.get("units") if isinstance(draft, dict) and draft.get("group") == group else None
            if (
                not isinstance(units, list)
                or len(units) != len(keys)
                or any(type(unit) is not int or not 0 <= unit <= WEIGHT_UNITS for unit in units)
                or sum(units) != WEIGHT_UNITS
            ):
                return no_update, html.Span(f"{title} must total 1.00.", style={"color": "#dc3545"})
            scoring[section] = {key: unit / WEIGHT_UNITS for key, unit in zip(keys, units)}

        stk_vals = args[idx : idx + len(STK_KEYS)]
        idx += len(STK_KEYS)

        cht_vals = args[idx : idx + len(CHT_KEYS)]
        idx += len(CHT_KEYS)

        (
            market,
            mode,
            bins,
            n_groups,
            top_n,
            etf_min,
            etf_n,
            etf_top_n,
        ) = args[idx : idx + 8]
        idx += 8

        main_cash_multiplier, dynamic_backtest_cash_multiplier = args[idx : idx + 2]
        idx += 2

        bt_macd_vals = args[idx : idx + len(BT_MACD_KEYS)]
        idx += len(BT_MACD_KEYS)

        bt_ma_vals = args[idx : idx + len(BT_MA_KEYS)]
        idx += len(BT_MA_KEYS)

        bt_vol_vals = args[idx : idx + len(BT_VOL_KEYS)]
        idx += len(BT_VOL_KEYS)

        bt_win_vals = args[idx : idx + len(BT_WIN_KEYS)]
        idx += len(BT_WIN_KEYS)

        bt_flow_vals = args[idx : idx + len(BT_FLOW_KEYS)]
        idx += len(BT_FLOW_KEYS)

        bt_sqz_vals = args[idx : idx + len(BT_CONVERGENCE_KEYS)]
        idx += len(BT_CONVERGENCE_KEYS)

        bt_exit_vals = args[idx : idx + len(BT_EXIT_KEYS)]
        idx += len(BT_EXIT_KEYS)

        schedule_vals = args[idx : idx + len(SCHEDULE_KEYS)]
        idx += len(SCHEDULE_KEYS)

        runtime_vals = args[idx : idx + len(RUNTIME_KEYS)]
        runtime_dict = {}
        for key, value in zip(RUNTIME_KEYS, runtime_vals):
            min_v, max_v, _step, _is_int = RUNTIME_BOUNDS[key]
            if value is None or int(value) != value or not min_v <= int(value) <= max_v:
                return no_update, html.Span(
                    f"{LABEL_MAPPING.get(key, key)} must be a whole number between {min_v} and {max_v}.",
                    style={"color": "#dc3545"},
                )
            runtime_dict[key] = int(value)
        if runtime_dict["per_account_concurrency"] > runtime_dict["global_concurrency"]:
            return no_update, html.Span(
                "Per-Account Concurrency must not exceed Global Analysis Concurrency.",
                style={"color": "#dc3545"},
            )

        init_config_files()
        raw_config = Path(JSON_FILE_PATH).read_bytes()
        current_cfg = json.loads(raw_config)
        old_schedule = current_cfg.get("schedule_settings", {})

        current_cfg["weights"] = scoring.pop(None)
        current_cfg.setdefault("sub_weights", {}).update(scoring)
        current_cfg["stock_filter"] = dict(zip(STK_KEYS, stk_vals))
        current_cfg["chart_display"] = dict(zip(CHT_KEYS, cht_vals))

        target_grp_key = f"grouping_settings_{market}"
        current_cfg[target_grp_key] = {
            "grouping_mode": mode,
            "bins": bins,
            "n_groups": n_groups,
            "top_n_per_group": top_n,
        }

        current_cfg["grouping_settings_etf"] = {
            "min_threshold": etf_min,
            "n_groups": etf_n,
            "top_n_per_group": etf_top_n,
        }

        current_cfg["backtest_settings"] = {
            "cash_multipliers": {
                "main_strategy": main_cash_multiplier,
                "dynamic_backtest": dynamic_backtest_cash_multiplier,
            },
            "macd": dict(zip(BT_MACD_KEYS, bt_macd_vals)),
            "moving_average": dict(zip(BT_MA_KEYS, bt_ma_vals)),
            "volume_ma": dict(zip(BT_VOL_KEYS, bt_vol_vals)),
            "window_metrics": dict(zip(BT_WIN_KEYS, bt_win_vals)),
            "capital_flow": dict(zip(BT_FLOW_KEYS, bt_flow_vals)),
            "ma_convergence": dict(zip(BT_CONVERGENCE_KEYS, bt_sqz_vals)),
            "exit_rules": dict(zip(BT_EXIT_KEYS, bt_exit_vals)),
        }

        schedule_dict = dict(zip(SCHEDULE_KEYS, schedule_vals))
        current_cfg["schedule_settings"] = schedule_dict
        current_cfg["runtime"] = runtime_dict

        preview_json = json.dumps(current_cfg, indent=4, ensure_ascii=False)
        triggered = ctx.triggered_prop_ids
        save_as_default = "btn-save-default.n_clicks" in triggered
        msg = ""

        if save_as_default or "btn-save.n_clicks" in triggered:
            role = session_role()
            if role != "admin":
                msg = html.Span(
                    "⛔ Only super administrators can modify the configuration.",
                    style={"color": "#dc3545"},
                )
            else:
                try:
                    # The runtime mirror rewrites llm_config.yaml with the same submit payload, so the
                    # two files cannot diverge within a save. Configuration writes are superadmin-only
                    # and effectively single-writer, so the last save wins rather than being vetoed by
                    # a revision token that goes stale across an out-of-band or other-service write.
                    if runtime_dict != current_cfg.get("runtime"):
                        _write_llm_runtime(runtime_dict)
                    saved = CronManager.save_config(
                        JSON_FILE_PATH,
                        current_cfg,
                        schedules=schedule_dict,
                        required={key for key, value in schedule_dict.items() if old_schedule.get(key) != value},
                    )
                    if save_as_default:
                        active = Path(JSON_FILE_PATH).read_bytes()
                        Path(DEFAULT_JSON_FILE_PATH).write_bytes(active)
                        msg_text = "✅ Saved to default, active & llm_config.yaml successfully."
                    else:
                        msg_text = "✅ Active configuration & llm_config.yaml saved successfully."

                    export_dynamic_list()

                    if saved["cron_status"] == "unavailable":
                        msg_text += " (Crontab update failed)"

                    msg = html.Span(msg_text, style={"color": "#198754"})
                except Exception as e:
                    msg = html.Span(
                        f"❌ Save failed: {str(e)}", style={"color": "#dc3545"}
                    )

        return preview_json, msg
