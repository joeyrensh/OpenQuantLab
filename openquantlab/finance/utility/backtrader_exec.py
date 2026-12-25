#!/usr/bin/env python3
# -*- coding: UTF-8 -*-

import progressbar
from finance.utility.toolkit import ToolKit
from datetime import datetime
from pathlib import Path
from time import monotonic
import pandas as pd
import sys
from finance.backtraderref.globalstrategyv5 import GlobalStrategy
import backtrader as bt
from finance.utility.tickerinfo import TickerInfo
from finance.backtraderref.pandasdata_ext import BTPandasDataExt
import matplotlib.pyplot as plt
import matplotlib.ticker as ticker
import matplotlib.dates as mdates
import warnings

warnings.filterwarnings(
    "ignore",
    message='Module "zipline.assets" not found; multipliers will not be applied to position notionals.',
)
import pyfolio as pf
import gc
from finance.backtraderref.usfixedamount import FixedAmount as usFixedAmount
from finance.backtraderref.cnfixedamount import FixedAmount as cnFixedAmount
from matplotlib import rcParams
import matplotlib.colors as mcolors
import numpy as np
import pickle
from finance import FINANCE_ROOT


class _SimulationProgress(bt.Analyzer):
    """Observe the strategy clock after each session, including indicator warmup."""

    def __init__(self, sessions, on_progress):
        self.remaining = set(sessions)
        self.total = len(self.remaining)
        self.on_progress = on_progress
        self.next_report_at = 0.0

    def next(self):
        day = self.strategy.datetime.date()
        if day not in self.remaining:
            return
        self.remaining.remove(day)
        completed = self.total - len(self.remaining)
        now = monotonic()
        if completed in (1, self.total) or now >= self.next_report_at:
            self.on_progress(
                f"Strategy simulation · {completed}/{self.total} trading sessions"
                f" ({completed * 100 // self.total}%) · {day:%Y-%m-%d}"
            )
            self.next_report_at = now + 0.5


class BacktraderExec:
    def __init__(self, market, trade_date, test=False, stocklist=[], *, log_dir=None):
        self.market = market
        self.trade_date = trade_date
        self.test = test
        self.stocklist = stocklist
        self.log_dir = None if log_dir is None else Path(log_dir)

    @property
    def _pnl_cache_path(self):
        directory = self.log_dir if self.log_dir is not None else FINANCE_ROOT / "cache"
        return directory / f"pnl_{self.market}_{self.trade_date}.pkl"

    def _get_bt_params(self) -> dict:
        """从 JSON 实时读取最新配置并平铺为 Backtrader params 字典"""
        bt_cfg = ToolKit.get_config("backtest_settings", default={})

        macd = bt_cfg.get("macd", {})
        ma = bt_cfg.get("moving_average", {})
        vol_ma = bt_cfg.get("volume_ma", {})
        windows = bt_cfg.get("window_metrics", {})
        cap_flow = bt_cfg.get("capital_flow", {})
        ma_sqz = bt_cfg.get("ma_convergence", {})
        exit_rules = bt_cfg.get("exit_rules", {})
        cash_multipliers = bt_cfg.get("cash_multipliers") or {}
        extended_cash_market = self.test or self.market in (
            "cn_dynamic",
            "us_dynamic",
        )
        cash_multiplier_key = (
            "dynamic_backtest" if extended_cash_market else "main_strategy"
        )
        default_cash_multiplier = 1.5 if extended_cash_market else 1.0
        try:
            startup_cash_multiplier = float(
                cash_multipliers.get(cash_multiplier_key, default_cash_multiplier)
            )
            if (
                not np.isfinite(startup_cash_multiplier)
                or startup_cash_multiplier <= 0
            ):
                startup_cash_multiplier = default_cash_multiplier
        except (TypeError, ValueError):
            startup_cash_multiplier = default_cash_multiplier

        return {
            # MACD
            "macd_fast_period": macd.get("macd_fast_period", 10),
            "macd_slow_period": macd.get("macd_slow_period", 20),
            "macd_signal_period": macd.get("macd_signal_period", 8),
            # Moving Average
            "ma_short_period": ma.get("ma_short_period", 20),
            "ma_mid_period": ma.get("ma_mid_period", 60),
            "ma_long_period": ma.get("ma_long_period", 120),
            "annual_period": ma.get("annual_ma_period", 240),
            # Volume MA
            "vol_short_period": vol_ma.get("vol_short_period", 5),
            "vol_mid_period": vol_ma.get("vol_mid_period", 10),
            "vol_long_period": vol_ma.get("vol_long_period", 20),
            # Capital Flow & Windows
            "net_inflow_short_period": cap_flow.get("net_inflow_short_period", 10),
            "net_inflow_mid_period": cap_flow.get("net_inflow_mid_period", 20),
            "short_term_window": windows.get("short_term_window", 5),
            "risk_window": windows.get("risk_window", 20),
            # MA Convergence / Squeeze
            "ma_convergence_window": ma_sqz.get("ma_convergence_window", 20),
            "ma_convergence_threshold_pct": ma_sqz.get(
                "ma_convergence_threshold_pct", 0.02
            ),
            "ma_convergence_min_days": ma_sqz.get("ma_convergence_min_days", 5),
            # Exit Rules
            "min_holding_days": exit_rules.get("min_holding_days", 20),
            "hard_stop_loss_pct": exit_rules.get("hard_stop_loss_pct", 0.1),
            "trailing_tp_tier_1_threshold": exit_rules.get(
                "trailing_tp_tier_1_threshold", 1.0
            ),
            "trailing_tp_tier_1_drawback": exit_rules.get(
                "trailing_tp_tier_1_drawback", 0.2
            ),
            "trailing_tp_tier_2_threshold": exit_rules.get(
                "trailing_tp_tier_2_threshold", 0.5
            ),
            "trailing_tp_tier_2_drawback": exit_rules.get(
                "trailing_tp_tier_2_drawback", 0.3
            ),
            "trailing_tp_tier_3_threshold": exit_rules.get(
                "trailing_tp_tier_3_threshold", 0.2
            ),
            "trailing_tp_tier_3_drawback": exit_rules.get(
                "trailing_tp_tier_3_drawback", 0.5
            ),
            # Internal startup-cash setting; popped before passing params to the strategy.
            "_startup_cash_multiplier": startup_cash_multiplier,
        }

    def run_strategy(self, *, on_progress=None, return_feeds=False, start_date=None):
        """运行 backtrader 策略并返回 pnl, cash, total_value 。同时覆盖缓存文件。

        return_feeds=True 时额外返回喂给引擎的逐 symbol 历史帧（List[pd.DataFrame]），
        供调用方（聊天回测）据此重建图表 K 线，省去第二次整段读盘。默认 False 时
        主策略行为与返回结构完全不变。
        start_date 可选（'YYYY-MM-DD' 或 'YYYYMMDD'）：回测窗口的起始日，数据与引擎
        都从该日开始（省略则沿用历史默认起点）。作为调度/回测的通用区间参数，不在
        此硬编码任何业务语义。
        """
        # 1. 变量命名修复：避免使用 list 关键字，改用 data_feeds
        data_feeds = []
        cerebro = bt.Cerebro(stdstats=False, maxcpus=0)

        try:
            if self.log_dir is not None:
                self.log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            dynamic_params = self._get_bt_params()
            startup_cash_multiplier = dynamic_params.pop(
                "_startup_cash_multiplier"
            )
            cerebro.addstrategy(
                GlobalStrategy,
                trade_date=self.trade_date,
                market=self.market,
                log_dir=self.log_dir,
                **dynamic_params,
            )
            cerebro.addanalyzer(
                bt.analyzers.TimeReturn, _name="_TimeReturn", fund=False
            )

            if self.market in ("cn", "cnetf", "cn_dynamic", "cn_backtest"):
                cerebro.addsizer(cnFixedAmount, amount=10000)
            elif self.market in ("us", "us_special", "us_dynamic", "us_backtest"):
                cerebro.addsizer(usFixedAmount, amount=10000)

            cerebro.broker.setcommission(commission=0, stocklike=True)
            cerebro.broker.set_coc(True)

            # 获取 K 线数据
            ticker_info = TickerInfo(self.trade_date, self.market)
            if not self.test:
                if self.market in ("cn", "us"):
                    data_feeds = ticker_info.get_backtrader_data_feed(start_date=start_date)
                elif self.market == "cnetf":
                    data_feeds = ticker_info.get_etf_backtrader_data_feed(start_date=start_date)
                elif self.market == "us_special":
                    data_feeds = ticker_info.get_special_us_backtrader_data_feed(start_date=start_date)
                elif self.market in ("cn_dynamic", "us_dynamic"):
                    data_feeds = ticker_info.get_dynamic_backtrader_data_feed(start_date=start_date)
            else:
                if self.market in ("cn_backtest", "us_backtest"):
                    def report_history(completed, total):
                        on_progress(f"Market data · {completed}/{total} history files read")

                    data_feeds = ticker_info.get_backtrader_data_feed_testonly(
                        stocklist=self.stocklist,
                        on_file_read=report_history if on_progress else None,
                        start_date=start_date,
                    )
                    if on_progress:
                        on_progress(
                            f"Simulation inputs · {len(data_feeds)}/{len(set(self.stocklist))} symbols eligible"
                        )
                    if not data_feeds:
                        symbols = ", ".join(dict.fromkeys(self.stocklist))
                        raise ValueError(
                            f"No eligible price history for {symbols} on {self.trade_date}. "
                            "A backtest needs at least 61 daily bars and a bar on the selected end date."
                        )

            # 计算初始资金
            total_cash_needed = 0
            for h in data_feeds:
                last_price = h["close"].iloc[-1]
                if self.market in ("cn", "cn_dynamic", "cn_backtest"):
                    cash_per_stock = last_price * 100 if last_price > 100 else 10000
                else:
                    cash_per_stock = 10000
                total_cash_needed += cash_per_stock

            total_cash_needed *= startup_cash_multiplier

            cerebro.broker.setcash(total_cash_needed)

            # Use the same start date for the feeds and the progress denominator.
            feed_fromdate = datetime(2025, 1, 1)
            if start_date:
                try:
                    feed_fromdate = datetime.strptime(
                        str(start_date).replace("-", ""), "%Y%m%d"
                    )
                except ValueError:
                    raise ValueError(f"Invalid start_date: {start_date!r}") from None
            sessions = set() if on_progress and self.test else None
            for h in data_feeds:
                if sessions is not None:
                    # Only the last bar of each test feed is synthetic.
                    actual = h["datetime"].iloc[:-1]
                    sessions.update(actual[actual >= feed_fromdate].dt.date)
                data = BTPandasDataExt(
                    dataname=h,
                    name=h["symbol"][0],
                    fromdate=feed_fromdate,
                    datetime=-1,
                    timeframe=bt.TimeFrame.Days,
                )
                cerebro.adddata(data, name=h["symbol"][0])

            # 【关键内存优化 1】：加载完数据后立即释放外层 DataFrame 列表；
            # 仅当调用方要求复用时保留引用（帧本就被 cerebro 持有，保留外层列表不额外占内存），
            # 让聊天回测能据同一份已复权数据重建 h，而不必第二次读盘。
            feeds_out = data_feeds if return_feeds else None
            if not return_feeds:
                data_feeds.clear()
                del data_feeds
            gc.collect()

            if sessions:
                cerebro.addanalyzer(_SimulationProgress, sessions, on_progress)
            results = cerebro.run()
            if not results:
                raise ValueError("The strategy simulation returned no result. Check the input price history.")
            strat = results[0]

            # 提取结果（浅拷贝数据，避免绑定分析器）
            raw_pnl = strat.analyzers._TimeReturn.get_analysis()
            pnl = pd.Series(raw_pnl).iloc[:-1].copy()

            cash = round(cerebro.broker.get_cash(), 2)
            total_value = round(cerebro.broker.getvalue(), 2)

            # 写入 Pickle 缓存
            cache_path = self._pnl_cache_path
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with open(cache_path, "wb") as f:
                    pickle.dump((pnl, cash, total_value), f)
            except Exception:
                pass

            if return_feeds:
                return pnl, cash, total_value, feeds_out
            return pnl, cash, total_value

        finally:
            # 【关键内存优化 2】：无论成功或失败，强制解绑和清空 Cerebro 内部所有对象
            if "cerebro" in locals():
                cerebro.datas.clear()
                cerebro.strats.clear()
                del cerebro
            if "results" in locals():
                del results

            # 强制 GC 及 C 堆内存释放
            gc.collect()
            try:
                import ctypes

                ctypes.CDLL("libc.so.6").malloc_trim(0)
            except Exception:
                pass

    def plot_from_pnl(self, pnl, cash, total_value):
        """根据 pnl 进行绘图和统计（无返回值）"""
        # 计算累计收益
        cumulative = (pnl + 1).cumprod()

        # 计算回撤序列
        max_return = cumulative.cummax()
        drawdown = (cumulative - max_return) / max_return

        # 按年统计收益指标
        perf_stats_year = (
            (pnl)
            .groupby(pnl.index.to_period("Y"))
            .apply(lambda data: pf.timeseries.perf_stats(data))
            .unstack()
        )

        perf_stats = pd.concat([perf_stats_year], axis=0)

        perf_stats = perf_stats.drop(
            columns=[
                "Annual volatility",
                "Sortino ratio",
                "Tail ratio",
                "Sharpe ratio",
                "Calmar ratio",
                "Stability",
                "Omega ratio",
                "Skew",
                "Kurtosis",
            ]
        )

        perf_stats_ = perf_stats.reset_index()
        perf_stats_[perf_stats_.columns[1:]] = perf_stats_[
            perf_stats_.columns[1:]
        ].apply(lambda x: x.map(lambda y: f"{y * 100:.2f}%"))

        # ----------------------------
        # 绘图部分优化
        # ----------------------------

        def configure_theme(theme="light"):
            """统一配置主题颜色和样式"""
            theme_config = {
                "light": {
                    "text": "#333333",
                    "background": "none",
                    "grid": "#333333",
                    "cumret": "#e01c3a",  # 深蓝
                    "drawdown": "#0d876d",  # 红色
                    "table_edge": "#333333",
                    "table_header": "#F5F5F5",
                    "legend_text": "#333333",
                },
                "dark": {
                    "text": "#ffffffc5",
                    "background": "none",
                    "grid": "#FFFFFF",
                    "cumret": "#e01c3a",  # 亮蓝
                    "drawdown": "#0d876d",  # 亮红
                    "table_edge": "#FFFFFF",
                    "table_header": "#404040",
                    "legend_text": "#ffffffc5",
                },
            }
            colors = theme_config[theme]

            # 全局样式设置
            rcParams.update(
                {
                    "font.size": 30,
                    "axes.labelcolor": colors["text"],
                    "axes.edgecolor": colors["text"],
                    "xtick.color": colors["text"],
                    "ytick.color": colors["text"],
                    "grid.color": colors["grid"],
                    "grid.linestyle": "-",
                    "grid.alpha": 0.2,
                    "grid.linewidth": 1.5,
                    "figure.facecolor": colors["background"],
                    "savefig.transparent": True,
                    "svg.fonttype": "none",
                }
            )
            return colors

        def plot_chart(theme="light"):
            """绘制图表（含表格和曲线）"""
            cols_names = [
                "YEAR",
                "Ann.R",
                "Cum.R",
                "Mx.DD",
                "D.Rsk",
            ]
            plt.rcParams["axes.unicode_minus"] = False  # 用来正常显示负号
            colors = configure_theme(theme)

            # 创建画布和子图
            fig, (ax_table, ax_chart) = plt.subplots(
                1,
                2,
                gridspec_kw={"width_ratios": [1, 2.5]},
                figsize=(20, 12.5),
                facecolor=colors["background"],
            )

            perf_stats_display = perf_stats_.copy()
            if len(perf_stats_display) > 2:
                perf_stats_display = perf_stats_display.iloc[-2:]

            def shorten_percent(text: str) -> str:
                try:
                    v = float(text.strip().replace("%", ""))
                except:
                    return text
                a = abs(v)
                if a >= 1000:
                    return f"{v / 1_000:.2f}K%"
                else:
                    return f"{v:.2f}%"

            cellText = [
                [shorten_percent(x) for x in row] for row in perf_stats_display.T.values
            ]

            # ----------------------------
            # 绘制表格
            # ----------------------------
            ax_table.axis("off")
            table = ax_table.table(
                cellText=cellText,
                rowLabels=cols_names,
                # bbox=[0, 0, 1, 1],
                bbox=[0.03, 0.05, 1, 1],
                cellLoc="center",
                edges="horizontal",
            )
            table.auto_set_font_size(False)
            table.auto_set_column_width(range(len(perf_stats_.T.columns)))
            for (row, col), cell in table.get_celld().items():
                if col == 1 and row != 0:
                    try:
                        val_str = (
                            str(cell.get_text().get_text())
                            .replace("%", "")
                            .replace("K", "")
                            .replace(",", "")
                        )
                        val = float(val_str)
                        if val < 0:
                            cell.set_text_props(color="#0d876d")
                        elif val >= 0:
                            cell.set_text_props(color="#e01c3a")
                        else:
                            cell.set_text_props(color=colors["text"])
                    except Exception:
                        pass
                else:
                    cell.set_text_props(color=colors["text"])
                cell.set_edgecolor(mcolors.to_rgba(colors["table_edge"], alpha=0.2))
                cell.set_linewidth(1)
                cell.PAD = 0.15

            # ----------------------------
            # 绘制双轴曲线
            # ----------------------------
            ax_drawdown = ax_chart.twinx()
            ax_chart.set_zorder(ax_drawdown.get_zorder() + 1)
            ax_chart.patch.set_visible(False)

            ax_chart.plot(
                cumulative.index,
                cumulative.values,
                color=colors["cumret"],
                label="Cumulative Return",
                linewidth=2.5,
                zorder=3,
                marker="o",
                markersize=4,
                markerfacecolor=colors["cumret"],
                markeredgecolor=colors["cumret"],
            )
            ax_chart.grid(True, alpha=0.25)
            cum_max_idx = cumulative.idxmax()
            cum_max_val = cumulative.max()
            ax_chart.scatter(
                cum_max_idx, cum_max_val, color=colors["cumret"], s=55, zorder=4
            )
            ax_chart.text(
                cum_max_idx,
                cum_max_val,
                f" Max: {cum_max_val:.2f}",
                color=colors["text"],
                ha="right",
                va="bottom",
            )

            ax_drawdown.fill_between(
                drawdown.index,
                drawdown.values,
                0,
                color=colors["drawdown"],
                alpha=0.35,
                zorder=1,
                label="Drawdown",
            )
            ax_drawdown.step(
                drawdown.index,
                drawdown.values,
                where="post",
                color=colors["drawdown"],
                linewidth=1,
                alpha=0.9,
                zorder=2,
            )
            max_dd = drawdown.min()
            max_dd_idx = drawdown.idxmin()
            ax_drawdown.axhline(
                max_dd, linestyle="--", color=colors["drawdown"], linewidth=2, zorder=3
            )
            ax_chart.text(
                max_dd_idx,
                max_dd,
                f"Max DD: {max_dd:.2%}",
                color=colors["text"],
                ha="right",
                va="bottom",
                transform=ax_drawdown.transData,
                zorder=900,
            )

            end_date = drawdown.index.max()
            window_A_days = 120
            window_B_days = 30

            def get_window_dd(drawdown, days, end_date):
                window_start = end_date - pd.Timedelta(days=days)
                dd_window = drawdown[drawdown.index >= window_start]
                if len(dd_window) > 0:
                    idx = dd_window.idxmin()
                    val = dd_window.loc[idx]
                    return idx, val
                return None, None

            dd_A_idx, dd_A_val = get_window_dd(drawdown, window_A_days, end_date)
            dd_B_idx, dd_B_val = get_window_dd(drawdown, window_B_days, end_date)

            label_A = f"{window_A_days}D"
            label_B = f"{window_B_days}D"
            dd_candidates = []
            if dd_A_idx is not None and dd_A_idx != max_dd_idx:
                dd_candidates.append((label_A, dd_A_idx, dd_A_val))
            if dd_B_idx is not None and dd_B_idx != max_dd_idx and dd_B_idx != dd_A_idx:
                dd_candidates.append((label_B, dd_B_idx, dd_B_val))

            dd_points = {"max": max_dd}
            if dd_A_val is not None:
                dd_points[label_A] = dd_A_val
            if dd_B_val is not None:
                dd_points[label_B] = dd_B_val

            dd_vals = [v for _, v in dd_points.items()]
            dd_range = max(dd_vals) - min(dd_vals)
            # dd_range = max(dd_range, 1e-6)
            offset_sign = {label_A: 0.2, label_B: 0.2}

            if dd_A_val is not None and dd_B_val is not None:
                gap_AB = abs(dd_A_val - dd_B_val)
                if gap_AB < dd_range * 0.08:
                    deeper_label, deeper_val = (
                        (label_A, dd_A_val)
                        if dd_A_val < dd_B_val
                        else (label_B, dd_B_val)
                    )
                    test_offset = min(gap_AB * 0.6, dd_range * 0.15)
                    test_val = deeper_val - test_offset
                    if abs(test_val - max_dd) > dd_range * 0.08:
                        offset_sign[deeper_label] = -1

            ylim = ax_drawdown.get_ylim()
            y_top_threshold = ylim[1] - (ylim[1] - ylim[0]) * 0.05
            for label, idx, val in dd_candidates:
                ax_drawdown.scatter(idx, val, color=colors["drawdown"], s=55, zorder=4)
                min_dist = min(abs(val - v) for k, v in dd_points.items() if k != label)
                offset_mag = min(min_dist * 0.2, dd_range * 0.15)
                y_offset = offset_sign[label] * offset_mag
                if (val + y_offset) > y_top_threshold:
                    y_offset = y_top_threshold - val - 0.01 * dd_range
                    va_pos = "top"
                else:
                    va_pos = "bottom" if y_offset >= 0 else "top"
                ax_chart.text(
                    idx,
                    val + y_offset,
                    f"{label} Max DD: {val:.2%}",
                    color=colors["text"],
                    ha="right",
                    va=va_pos,
                    transform=ax_drawdown.transData,
                    zorder=1000,
                )
                ax_drawdown.axhline(
                    val,
                    linestyle="--",
                    color=colors["drawdown"],
                    linewidth=1.5,
                    alpha=0.7,
                    zorder=4,
                )

            ax_drawdown.grid(False)
            # ax_chart.xaxis.set_major_locator(ticker.AutoLocator())
            # ax_chart.xaxis.set_major_locator(ticker.MaxNLocator(base=8))

            # 获取x轴范围
            x_min, x_max = ax_chart.get_xlim()
            x_max_adjusted = x_max - 10  # 这里减去10，可以根据需要调整
            # 生成等距刻度，包含端点且避免重复（之前的写法会重复首尾）
            ticks = np.linspace(x_min, x_max_adjusted, 8).tolist()
            # 设置x轴刻度
            ax_chart.set_xticks(ticks)
            # 将刻度标签格式化为月份，显示为 "yyyy-mm"
            ax_chart.xaxis.set_major_locator(ticker.FixedLocator(ticks))
            ax_chart.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))

            lines, labels = ax_chart.get_legend_handles_labels()
            lines2, labels2 = ax_drawdown.get_legend_handles_labels()
            legend = ax_chart.legend(
                lines + lines2, labels + labels2, loc="upper left", frameon=False
            )
            for text in legend.get_texts():
                text.set_color(colors["legend_text"])
            for spine in ax_chart.spines.values():
                spine.set_visible(False)
            for spine in ax_drawdown.spines.values():
                spine.set_visible(False)
            # 将 x 轴刻度标签与图表靠得更近：通过减少 pad（标签与刻度线的距离）
            # 并把子图底部边距稍微减小以节省垂直空间
            ax_chart.tick_params(
                axis="x", rotation=-20, colors=colors["legend_text"], pad=-15
            )
            ax_chart.tick_params(
                axis="y", labelright=False, labelleft=True, direction="in"
            )
            ax_drawdown.tick_params(
                axis="y", labelright=True, labelleft=False, direction="in"
            )
            fmt = ticker.FormatStrFormatter("%.2f")
            ax_chart.yaxis.set_major_formatter(fmt)
            ax_drawdown.yaxis.set_major_formatter(fmt)
            plt.subplots_adjust(left=0.075, right=0.94, top=1, bottom=0.07, wspace=0.1)
            image_dir = (
                self.log_dir
                if self.log_dir is not None
                else FINANCE_ROOT / "dashreport/assets/images"
            )
            out_path = image_dir / f"{self.market}_tr_{theme}.svg"
            # 在 plot_chart 函数的最后 savefig 之后：
            plt.savefig(
                out_path,
                format="svg",
                bbox_inches=None,
                transparent=True,
                pad_inches=0.2,
            )

            # 【关键内存优化 3】：彻底销毁 Matplotlib 图形对象与子轴
            fig.clf()
            plt.close(fig)
            plt.close("all")

        # 生成两种主题图表
        plot_chart(theme="light")
        plot_chart(theme="dark")

        # 【关键内存优化 4】：绘图完成后彻底清理所有局部变量并强制回收内存
        plt.close("all")
        gc.collect()
        try:
            import ctypes

            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass

    def exec_btstrategy(self, force_run=False):
        """执行器：优先读取缓存（当 force_run=False 且缓存存在），否则运行策略并生成缓存，最后调用绘图函数。返回 (cash, total_value)"""
        cache_path = self._pnl_cache_path
        if not force_run and cache_path.exists():
            try:
                with open(cache_path, "rb") as f:
                    pnl, cash, total_value = pickle.load(f)
            except Exception:
                pnl, cash, total_value = self.run_strategy()
        else:
            pnl, cash, total_value = self.run_strategy()

        # 调用绘图（不返回值）
        try:
            self.plot_from_pnl(pnl, cash, total_value)
        except Exception:
            pass

        return cash, total_value
