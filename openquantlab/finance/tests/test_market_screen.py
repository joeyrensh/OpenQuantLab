"""市场探查读取器（market_screen）的行为与内存护栏测试。

统一用 tmp_path 造目录，并把 market_screen.FINANCE_ROOT 指向它，因此这些用例与
本机/生产的真实数据目录无关，也不会触发真实股息加载。
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError

from finance.utility import market_screen as ms

HEADER = ",symbol,name,open,close,high,low,volume,date"
HEADER_PE = ",symbol,name,open,close,high,low,volume,total_value,pe,date"


def write_day(directory: Path, day: str, rows: list[tuple[str, float]], *, pe: bool = True) -> None:
    """rows 为 [(symbol, close)]，文件名与真实日分区一致。"""
    lines = [HEADER_PE if pe else HEADER]
    for index, (symbol, close) in enumerate(rows):
        extra = ",1000000.0,10.0" if pe else ""
        lines.append(f"{index},{symbol},名称{symbol},1.0,{close},1.0,1.0,100{extra},{day}")
    (directory / f"stock_{day}.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def market_dir(tmp_path: Path, monkeypatch) -> Path:
    directory = tmp_path / "cnstockinfo"
    directory.mkdir()
    monkeypatch.setattr(ms, "FINANCE_ROOT", tmp_path)
    monkeypatch.setattr(ms, "_dividend_map", lambda market: {"SH1000": "3.00%", "SH1001": "-"})
    return directory


def screen(market: str = "cn", **kwargs):
    """默认不筛标的类型，让各用例只检验自己的主题（排序/分页/历史窗口等）。"""
    return ms.market_screen(market, instrument=kwargs.pop("instrument", "any"), **kwargs)


def build(directory: Path, days: list[str], universe: int = 6, *, pe: bool = True) -> None:
    """每天 universe 只标的，收盘价逐日抬升，便于用差值断言涨跌幅。"""
    for offset, day in enumerate(days):
        rows = [(f"SH{1000 + index}", 10.0 + index + offset) for index in range(universe)]
        # 大 universe 时额外一只 ETF，让 etf_only / 行业过滤用例有真实的非股票标的；
        # 小组合保持纯净，便于断言收盘价排序与分页。
        if universe >= 6:
            rows.append(("ETF510300", 4.0 + offset))
        write_day(directory, day, rows, pe=pe)


def with_industry(directory: Path) -> None:
    """与生产同构：industry.csv 是股票分类表，不含 ETF，也不含指数。"""
    pd.DataFrame({
        "idx": range(4),
        "symbol": ["SH1000", "SH1001", "SH1002", "SH1003"],
        "industry": ["银行", "证券", "白酒", "啤酒"],
        "sector": ["金融", "金融", "消费", "消费"],
    }).to_csv(directory / "industry.csv", index=False)


# --- snapshot-only path: 不读历史 ----------------------------------------------------------

def test_snapshot_only_reads_no_history(market_dir, monkeypatch):
    build(market_dir, ["20260105", "20260106"])
    calls: list = []
    monkeypatch.setattr(ms, "_load_closes", lambda *a, **k: calls.append(a) or {})

    result = screen("cn", sort_by="close", sort_dir="desc", limit=10)

    assert calls == [], "省略 ret 时不得读取任何历史日文件"
    assert result["sessions_scanned"] == 0 and result["window"] is None
    assert result["universe_total"] == 7 and result["total"] == 7  # 6 只股票 + 1 只 ETF
    assert result["rows"][0]["close"] == 16.0  # 取自最新日文件 T=20260106
    assert result["as_of"] == "2026-01-06"


def test_sort_direction_is_honoured(market_dir):
    build(market_dir, ["20260105"])

    asc = screen("cn", sort_by="close", sort_dir="asc", limit=10)
    desc = screen("cn", sort_by="close", sort_dir="desc", limit=10)

    assert [row["close"] for row in asc["rows"]] == sorted(row["close"] for row in asc["rows"])
    assert [row["close"] for row in desc["rows"]] == sorted(
        (row["close"] for row in desc["rows"]), reverse=True)


# --- 派生涨跌幅：会话定位与口径 ------------------------------------------------------------

def test_returns_use_session_offsets(market_dir):
    # 20260101 与 20260106 之间没有更近的文件，会话序号按文件序而非自然日
    build(market_dir, ["20260101", "20260106", "20260107", "20260108"], universe=1)

    result = screen("cn", ret=[1, 2, 3], sessions=4, limit=5)

    row = result["rows"][0]
    assert row["close"] == 13.0
    assert row["ret_1d"] == pytest.approx((13.0 / 12.0 - 1) * 100, abs=0.01)
    assert row["ret_2d"] == pytest.approx((13.0 / 11.0 - 1) * 100, abs=0.01)
    assert row["ret_3d"] == pytest.approx((13.0 / 10.0 - 1) * 100, abs=0.01)
    assert result["sessions_scanned"] == 4, "应正好读到最深窗口 ret_3 对应的文件"
    assert result["window"] == ["20260101", "20260108"]


def test_symbol_missing_older_history_is_null(market_dir):
    build(market_dir, ["20260101", "20260106", "20260107", "20260108"], universe=2)
    # 把 T-3 的文件换成只含 SH1000 的版本，SH1001 在该会话缺席
    write_day(market_dir, "20260101", [("SH1000", 9.0)])

    result = screen("cn", ret=[1, 3], sessions=4, limit=5)
    values = {row["symbol"]: row for row in result["rows"]}

    assert values["SH1000"]["ret_3d"] is not None
    assert values["SH1001"]["ret_1d"] is not None
    assert values["SH1001"]["ret_3d"] is None, "历史不足应是 null，不是 0"


def test_missing_base_day_yields_null_not_zero(market_dir):
    build(market_dir, ["20260106", "20260107"], universe=2)
    write_day(market_dir, "20260106", [("SH1000", 10.0)])  # SH1001 缺 T-1

    result = screen("cn", ret=[1], sessions=2, limit=5)
    values = {row["symbol"]: row["ret_1d"] for row in result["rows"]}

    assert values["SH1000"] == pytest.approx(10.0, abs=0.01)
    assert values["SH1001"] is None, "缺基准日应是 null，不能算成 0 涨幅"


def test_deep_window_reports_actionable_error(market_dir):
    build(market_dir, ["20260105", "20260106"])
    with pytest.raises(ms.ScreenError, match="reduce ret or sessions"):
        screen("cn", ret=[250], sessions=2)


# --- 过滤组合 ------------------------------------------------------------------------------

def test_industry_filter_is_echoed_and_applied(market_dir):
    build(market_dir, ["20260105"])
    with_industry(market_dir)

    result = screen("cn", industry="银行", limit=10)

    assert [row["symbol"] for row in result["rows"]] == ["SH1000"]
    # filters 只回显用户给出的过滤条件；标的口径在顶层 instrument 里
    assert result["filters"] == {"industry": "银行"}
    assert result["instrument"] == "any"
    assert result["rows"][0]["industry"] == "银行"


def test_industry_keyword_covers_sector(market_dir):
    build(market_dir, ["20260105"])
    with_industry(market_dir)

    result = screen("cn", industry_kw="消费", limit=10)

    assert sorted(row["symbol"] for row in result["rows"]) == ["SH1002", "SH1003"]


def test_instrument_stock_drops_etf_and_unmapped(market_dir):
    build(market_dir, ["20260105"])
    with_industry(market_dir)

    stocks = screen("cn", instrument="stock", limit=10)

    assert "ETF510300" not in {row["symbol"] for row in stocks["rows"]}
    assert {row["symbol"] for row in stocks["rows"]} == {"SH1000", "SH1001", "SH1002", "SH1003"}
    assert stocks["filters"]["unmapped_excluded"] == 3  # SH1004/SH1005 未映射 + ETF510300
    assert any("industry mapping" in note for note in stocks["notes"])


def test_instrument_etf_and_any(market_dir):
    build(market_dir, ["20260105"])
    with_industry(market_dir)

    etfs = screen("cn", instrument="etf", limit=10)
    everything = screen("cn", instrument="any", limit=10)

    assert [row["symbol"] for row in etfs["rows"]] == ["ETF510300"]
    assert everything["total"] == 7 and everything["filters"] == {}


def test_instrument_stock_requires_industry_mapping(market_dir):
    build(market_dir, ["20260105"])
    with pytest.raises(ms.ScreenError, match="No industry mapping"):
        ms.market_screen("cn", instrument="stock", limit=5)
    # 显式放宽口径时不依赖映射表，仍可正常出结果
    assert ms.market_screen("cn", instrument="any", limit=5)["total"] == 7


def test_instrument_stock_is_the_default(market_dir):
    build(market_dir, ["20260105"])
    with_industry(market_dir)

    result = ms.market_screen("cn", limit=10)

    assert result["instrument"] == "stock"


def test_us_instrument_etf_keys_on_name(market_dir):
    """us 沿用 FileInfo 约定：名称含 etf 即为基金；映射表里的脏表头行必须被丢掉。"""
    us_dir = market_dir.parent / "usstockinfo"
    us_dir.mkdir()
    header = ",symbol,name,open,close,high,low,volume,date"
    lines = [header,
             "0,AAPL,Apple Inc,1,200,1,1,100,20260105",
             "1,QQQ,Invesco QQQ Trust ETF,1,390,1,1,100,20260105"]
    (us_dir / "stock_20260105.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    # 生产 usstockinfo/industry.csv 里那行自引用表头，必须被丢掉
    pd.DataFrame({"idx": [0, 1, 2], "symbol": ["symbol", "AAPL", "QQQ"],
                  "industry": ["industry", "消费电子", "半导体"],
                  "sector": ["sector", "科技", "科技"]}).to_csv(us_dir / "industry.csv", index=False)

    etfs = ms.market_screen("us", instrument="etf", limit=10)
    stocks = ms.market_screen("us", instrument="stock", limit=10)
    everything = ms.market_screen("us", instrument="any", limit=10)

    assert [row["symbol"] for row in etfs["rows"]] == ["QQQ"]
    assert "symbol" not in {row["symbol"] for row in stocks["rows"]}, "脏表头不得作为标的出现"
    assert {row["symbol"] for row in everything["rows"]} == {"AAPL", "QQQ"}


def test_stock_scope_follows_the_mapping_authority(market_dir):
    """股票口径以映射表为准：即便名称像基金，只要被归类就不排除（避免误杀正常股票）。"""
    build(market_dir, ["20260105"], universe=3)
    pd.DataFrame({"idx": [0], "symbol": ["SH1000"], "industry": ["银行"], "sector": ["金融"]}).to_csv(
        market_dir / "industry.csv", index=False)
    day = market_dir / "stock_20260105.csv"
    day.write_text(day.read_text(encoding="utf-8").replace("名称SH1000", "SH1000 增强基金"), encoding="utf-8")

    stocks = ms.market_screen("cn", instrument="stock", limit=10)

    assert [row["symbol"] for row in stocks["rows"]] == ["SH1000"]


def test_symbols_filter_and_empty_result(market_dir):
    build(market_dir, ["20260105"])

    hit = screen("cn", symbols=["sh1002"], limit=10)      # 大小写不敏感
    miss = screen("cn", symbols=["SH9999"], limit=10)

    assert [row["symbol"] for row in hit["rows"]] == ["SH1002"]
    assert miss["rows"] == [] and miss["total"] == 0 and miss["next_offset"] is None


def test_name_keyword_filters_on_snapshot_names(market_dir):
    build(market_dir, ["20260105"], universe=3)

    result = screen("cn", name_kw="SH1001", limit=10)

    assert [row["symbol"] for row in result["rows"]] == ["SH1001"]


# --- 股息与缺列 ----------------------------------------------------------------------------

def test_dividend_percent_string_becomes_a_number(market_dir):
    # 回归：共享 map 给的是 "3.00%" 字符串，早期实现解析失败导致整列 null
    build(market_dir, ["20260105"], universe=3)

    result = screen("cn", limit=10)
    values = {row["symbol"]: row["dividend_yield"] for row in result["rows"]}

    assert values["SH1000"] == pytest.approx(3.0)
    assert values["SH1001"] is None, '"-" 应视为无股息而非 0'
    assert values["SH1002"] is None
    assert result["columns"]["dividend_yield"].startswith("Trailing-12-month")


def test_dividend_off_skips_the_map(market_dir, monkeypatch):
    build(market_dir, ["20260105"])
    called: list = []
    monkeypatch.setattr(ms, "_dividend_map", lambda market: called.append(market) or {})

    result = screen("cn", with_dividend=False, limit=10)

    assert called == [] and "dividend_yield" not in result["rows"][0]


def test_archive_without_pe_gives_null_and_note(market_dir):
    build(market_dir, ["20260105"], universe=3, pe=False)

    result = screen("cn", limit=10)

    assert all(row["pe"] is None for row in result["rows"])
    assert any("no pe column" in note for note in result["notes"])


def test_non_positive_close_rows_are_dropped(market_dir):
    write_day(market_dir, "20260105", [("SH1000", 10.0), ("SH1001", 0.0)])

    result = screen("cn", limit=10)

    assert [row["symbol"] for row in result["rows"]] == ["SH1000"]


# --- 分页与预算 ----------------------------------------------------------------------------

def test_pagination_walks_with_next_offset(market_dir):
    build(market_dir, ["20260105"], universe=5)

    first = screen("cn", sort_by="close", sort_dir="asc", limit=2)
    second = screen("cn", sort_by="close", sort_dir="asc", limit=2, offset=first["next_offset"])

    assert first["next_offset"] == 2 and len(first["rows"]) == 2
    assert [row["symbol"] for row in second["rows"]] == ["SH1002", "SH1003"]
    assert screen("cn", limit=2, offset=99)["rows"] == []


def test_max_symbols_truncates_and_says_so(market_dir):
    build(market_dir, ["20260105"], universe=5)

    result = screen("cn", max_symbols=2, sort_by="close", sort_dir="asc", limit=10)

    assert result["truncated"] is True and result["total"] == 2
    assert result["filtered_total"] == 5
    assert any("cut to" in note for note in result["notes"])


def test_sort_by_unrequested_return_is_rejected(market_dir):
    build(market_dir, ["20260105"])
    with pytest.raises(ms.ScreenError, match="sort_by must be one of"):
        screen("cn", ret=[5], sort_by="ret_20d", limit=5)


@pytest.mark.parametrize(("kwargs", "message"), [
    ({"ret": [0]}, "between 1 and"),
    ({"ret": [1, 2, 3, 4, 5]}, "at most 4"),
    ({"ret": ["5"]}, "must be integers"),
    ({"ret": 5}, "must be a list"),
    ({"limit": 0}, "between 1 and"),
    ({"limit": 500}, "between 1 and"),
    ({"offset": -1}, "zero or greater"),
    ({"sessions": 1}, "between 2 and 260"),
    ({"max_symbols": 9999}, "between 1 and"),
    ({"sort_dir": "sideways"}, 'asc" or "desc'),
    ({"symbols": ["  "]}, "at least one"),
    ({"sort_by": "industry"}, "sort_by must be one of"),
    ({"instrument": "index"}, "instrument must be one of"),
])
def test_guardrails(market_dir, kwargs, message):
    build(market_dir, ["20260105", "20260106"], universe=2)
    with pytest.raises(ms.ScreenError, match=message):
        screen("cn", **kwargs)


def test_implausible_yield_and_nonpositive_pe_are_dropped(market_dir, monkeypatch):
    """actions 源含脏数据：us 微盘股能算出上万的股息率，必须丢弃而非当结论返回。"""
    build(market_dir, ["20260105"], universe=3)
    monkeypatch.setattr(ms, "_dividend_map",
                        lambda market: {"SH1000": "12292.68%", "SH1001": "-1%", "SH1002": "4.10%"})
    day = market_dir / "stock_20260105.csv"
    day.write_text(day.read_text(encoding="utf-8").replace(",1000000.0,10.0,", ",1000000.0,0.0,"),
                   encoding="utf-8")

    result = screen("cn", limit=10)
    rows = {row["symbol"]: row for row in result["rows"]}

    assert rows["SH1000"]["dividend_yield"] is None, "离谱股息应被丢弃"
    assert rows["SH1001"]["dividend_yield"] is None, "负股息应被丢弃"
    assert rows["SH1002"]["dividend_yield"] == pytest.approx(4.1)
    assert all(row["pe"] is None for row in result["rows"]), "pe=0 表示亏损/不适用，不是估值"
    assert "non-positive" in result["columns"]["pe"]


def test_formats_hint_the_client_per_field(market_dir):
    build(market_dir, ["20260105", "20260106"], universe=2)

    plain = screen("cn", limit=5)
    deep = screen("cn", ret=[1], sessions=2, limit=5)

    assert plain["formats"] == {"total_value": "compact", "dividend_yield": "percent_signed"}
    assert deep["formats"] == {"total_value": "compact", "ret_1d": "percent_signed",
                              "dividend_yield": "percent_signed"}
    # 关掉股息时不得再声明该列的格式，否则前端会给不存在的列套格式
    hidden = screen("cn", with_dividend=False, limit=5)
    assert "dividend_yield" not in hidden["formats"]
    assert "dividend_yield" not in hidden["rows"][0]


def test_table_page_union_replays_screen_value_bounds():
    """A later page must re-run the screen with its numeric bounds intact.

    /table-page rebuilds the call from MarketScreenPageRequest. If a bound is missing from
    that model, page two silently drops the filter and the user sees unrelated rows.
    """
    from finance.dashreport.planner import TABLE_PAGE_ADAPTER

    payload = {"tool": "market_screen", "market": "us", "ret": [250], "pe_max": 30,
               "ret_max": 5, "dividend_yield_min": 4, "max_symbols": 2000,
               "sort_by": "dividend_yield", "offset": 200, "limit": 200}

    parsed = TABLE_PAGE_ADAPTER.validate_python(payload)

    assert parsed.tool == "market_screen"
    assert (parsed.pe_max, parsed.ret_max, parsed.dividend_yield_min) == (30.0, 5.0, 4.0)
    assert parsed.offset == 200 and parsed.max_symbols == 2000
    # Round-trip back to the tool arguments the gateway will post.
    dumped = parsed.model_dump(mode="json", exclude={"tool"})
    assert dumped["pe_max"] == 30 and dumped["ret_max"] == 5
    assert dumped["dividend_yield_min"] == 4


def test_table_page_union_rejects_unknown_screen_argument():
    from finance.dashreport.planner import TABLE_PAGE_ADAPTER

    with pytest.raises(ValidationError):
        TABLE_PAGE_ADAPTER.validate_python({"tool": "market_screen", "market": "us",
                                            "pe_lower": 30})


def test_value_bounds_filter_before_truncation(market_dir):
    build(market_dir, ["20260105", "20260106"], universe=6)   # 6 只股票 + 1 只 ETF

    # 全部标的 pe=10.0：上界 5 应筛空，上界 15 应全中
    assert screen("cn", pe_max=5, limit=10)["rows"] == []
    assert screen("cn", pe_max=15, limit=10)["filtered_total"] == 7

    # 股息率：fixture 只给 SH1000 有 3.00%，SH1001 是 "-"（null 必须被丢弃）
    yields = screen("cn", dividend_yield_min=1, limit=10)
    assert [r["symbol"] for r in yields["rows"]] == ["SH1000"]
    assert yields["filtered_total"] == 1
    assert yields["filters"]["dividend_yield_min"] == 1

    # 收盘价逐日抬升，最后一日为 10+index+1
    closes = screen("cn", close_max=12, limit=10)
    assert closes["rows"] and all(r["close"] <= 12 for r in closes["rows"])
    assert closes["filters"]["close_max"] == 12


def test_ret_bounds_apply_to_deepest_window(market_dir):
    build(market_dir, [f"202601{day:02d}" for day in range(1, 8)], universe=6)

    # fixture 的 5 日涨幅约 31%~45%（ETF 更高），40 为界应筛掉高涨幅但留下部分
    limited = screen("cn", ret=[1, 5], ret_max=40, sessions=8, limit=10)

    # 回显解析后的真实列名，模型据此知道约束落在哪个窗口上
    assert limited["filters"]["ret_column"] == "ret_5d"
    assert limited["filters"]["ret_5d_max"] == 40
    assert limited["rows"] and all(r["ret_5d"] <= 40 for r in limited["rows"])
    assert limited["filtered_total"] < 7


def test_ret_bounds_without_ret_and_dividend_bounds_without_map_error(market_dir):
    build(market_dir, ["20260105", "20260106"], universe=3)

    with pytest.raises(ms.ScreenError, match="ret_min/ret_max need at least one window"):
        screen("cn", ret_max=5)
    with pytest.raises(ms.ScreenError, match="with_dividend=True"):
        screen("cn", with_dividend=False, dividend_yield_min=2)
    with pytest.raises(ms.ScreenError, match="pe_max must be a number"):
        screen("cn", pe_max="cheap")


def test_default_limit_matches_other_read_tools(market_dir):
    build(market_dir, ["20260105"], universe=1)
    assert screen("cn")["rows"], "默认 limit 应合法可用"


def test_unknown_market_and_missing_dir(market_dir):
    with pytest.raises(ms.ScreenError, match="market must be"):
        ms.market_screen("hk")
    with pytest.raises(ms.ScreenError, match="No daily market file"):
        screen("cn", limit=5)


def test_industry_filter_without_mapping_errors(market_dir):
    build(market_dir, ["20260105"])
    with pytest.raises(ms.ScreenError, match="No industry mapping"):
        screen("cn", industry="银行", limit=5)


# --- MCP / Dash wiring -------------------------------------------------------
# The screen is only useful in chat if the client can page it and restore it. Both paths
# funnel through the planner's discriminated union, which silently rejects unknown tools.

def test_screen_is_a_registered_paginated_read():
    from finance.dashreport.planner import PAGINATED_OUTPUTS, READ, TABLE_PAGE_ADAPTER
    from finance.mcp_service.schemas.strategy_reads import MarketScreenOutput

    assert "market_screen" in READ
    assert PAGINATED_OUTPUTS["market_screen"] is MarketScreenOutput

    request = TABLE_PAGE_ADAPTER.validate_python({
        "tool": "market_screen", "market": "cn", "industry_kw": "白酒", "ret": [1, 250],
        "sort_by": "ret_250d", "offset": 25, "limit": 25,
    })
    # /table-page replays exactly these arguments, minus the discriminator.
    replayed = request.model_dump(exclude={"tool"})
    assert replayed["offset"] == 25 and replayed["ret"] == [1, 250]
    assert "tool" not in replayed


def test_screen_page_rejects_unknown_arguments():
    from finance.dashreport.planner import TABLE_PAGE_ADAPTER

    with pytest.raises(Exception):
        TABLE_PAGE_ADAPTER.validate_python({"tool": "market_screen", "market": "cn", "bogus": 1})


def write_dated_day(directory: Path, day: str, rows) -> None:
    """Like write_day but the date COLUMN is ISO (2025-01-08), as production stores it.

    The adjustment engine merges daily bars with the actions feed on the literal date string,
    so a compact date here would silently match nothing and hide the behaviour under test.
    """
    iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"
    lines = [HEADER_PE]
    for index, (symbol, close) in enumerate(rows):
        lines.append(f"{index},{symbol},名称{symbol},1.0,{close},1.0,1.0,100,1000000.0,10.0,{iso}")
    (directory / f"stock_{day}.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_actions(directory: Path, market: str, rows, *, bom: bool = False) -> None:
    """rows: [(symbol, iso_date, dividend, split_ratio)]"""
    text = "symbol,date,dividend,split_ratio\n" + "".join(
        f"{symbol},{day},{dividend},{ratio}\n" for symbol, day, dividend, ratio in rows)
    (directory / f"{market}_stock_actions_history.csv").write_text(
        ("\ufeff" + text) if bom else text, encoding="utf-8")


SIX = ["20250110", "20250109", "20250108", "20250107", "20250106", "20250103"]  # newest first


def build_actions_case(directory: Path, events) -> None:
    """SH1000 10..15, SH1001 10..15, ETF510300 4..9, oldest -> newest."""
    for offset, day in enumerate(reversed(SIX)):
        write_dated_day(directory, day, [
            ("SH1000", 10.0 + offset), ("SH1001", 10.0 + offset), ("ETF510300", 4.0 + offset),
        ])
    write_actions(directory, "cn", events)


def test_dividend_is_adjusted_not_read_as_a_crash(market_dir):
    """0107 close 12 with a 0.7 dividend on 0108 -> adjusted 11.3, so 3-session gain is 32.74%.

    The unadjusted ratio would report 25.00%, i.e. it silently books the payout as a loss.
    """
    build_actions_case(market_dir, [("SH1000", "2025-01-08", 0.7, 1.0)])

    row = next(r for r in screen("cn", ret=[3], sessions=6, limit=10)["rows"] if r["symbol"] == "SH1000")

    assert row["ret_3d"] == 32.74
    assert row["ret_3d"] != 25.0


def test_split_is_halved_on_the_older_side(market_dir):
    """A 2:1 split on 0108 pulls 0107's 12 down to 6, turning +25% into +150%."""
    build_actions_case(market_dir, [("SH1001", "2025-01-08", 0.0, 2.0)])

    row = next(r for r in screen("cn", ret=[3], sessions=6, limit=10)["rows"] if r["symbol"] == "SH1001")

    assert row["ret_3d"] == 150.0


def test_etf_split_lands_on_the_next_session(market_dir):
    """CN ETF events take effect T+1, so the ex-date bar itself stays unadjusted.

    Index 2 is 0108, the event day: the stock rule would leave it at 7 (+28.57%) while the
    ETF rule moves the split to 0109 and halves it to 3.5 (+157.14%).
    """
    build_actions_case(market_dir, [("ETF510300", "2025-01-08", 0.0, 2.0)])

    etf = next(r for r in screen("cn", ret=[2], sessions=6, limit=10)["rows"] if r["symbol"] == "ETF510300")
    stock = next(r for r in screen("cn", ret=[2], sessions=6, limit=10)["rows"] if r["symbol"] == "SH1001")

    assert etf["ret_2d"] == 157.14
    assert stock["ret_2d"] == 15.38          # SH1001 has no event here: 15 / 13 - 1


def test_returns_equal_the_backtest_adjustment_engine(market_dir, monkeypatch):
    """The screen's ret must match TickerInfo.get_history_data_fqt on identical files.

    This is the guard against someone re-introducing a raw-close ratio for the sake of speed:
    the authoritative engine is the reference, not a hand-written expectation.
    """
    from finance.utility import fileinfo, tickerinfo
    from finance.utility.tickerinfo import TickerInfo

    events = [("SH1000", "2025-01-08", 0.7, 1.0), ("SH1001", "2025-01-08", 0.0, 2.0),
              ("ETF510300", "2025-01-08", 0.0, 2.0)]
    build_actions_case(market_dir, events)
    monkeypatch.setattr(fileinfo, "FINANCE_ROOT", market_dir.parent)
    monkeypatch.setattr(tickerinfo, "FINANCE_ROOT", market_dir.parent)

    bars = TickerInfo("20250110", "cn").get_history_data_fqt(
        target_symbols=["SH1000", "SH1001", "ETF510300"])
    bars = bars.sort_values(["symbol", "date"])
    expected = {}
    for symbol, group in bars.groupby("symbol"):
        closes = list(group["close"].astype(float))
        for period in (2, 3):
            if len(closes) > period:
                expected[(symbol, period)] = round((closes[-1] / closes[-1 - period] - 1) * 100, 2)

    rows = {row["symbol"]: row for row in screen("cn", ret=[2, 3], sessions=6, limit=10)["rows"]}
    for (symbol, period), value in expected.items():
        assert rows[symbol][f"ret_{period}d"] == value, f"{symbol} ret_{period}d"


def test_missing_actions_file_falls_back_and_says_so(market_dir):
    """No dividend feed: keep the screen usable, but never hide the口径 change silently."""
    build_actions_case(market_dir, [])
    (market_dir / "cn_stock_actions_history.csv").unlink(missing_ok=True)

    result = screen("cn", ret=[3], sessions=6, limit=10)

    row = next(r for r in result["rows"] if r["symbol"] == "SH1000")
    assert row["ret_3d"] == 25.0                     # raw ratio
    assert any("raw closes" in note for note in result["notes"])


def test_bom_prefixed_actions_file_still_applies(market_dir):
    """Production's us_stock_actions_history.csv starts with a UTF-8 BOM."""
    for offset, day in enumerate(reversed(SIX)):
        write_dated_day(market_dir, day, [("SH1000", 10.0 + offset)])
    (market_dir / "cn_stock_actions_history.csv").write_text(
        "\ufeffsymbol,date,dividend,split_ratio\nSH1000,2025-01-08,0.7,1.0\n", encoding="utf-8")

    row = next(r for r in screen("cn", ret=[3], sessions=6, limit=10)["rows"] if r["symbol"] == "SH1000")

    assert row["ret_3d"] == 32.74


def test_screen_output_contract_covers_every_returned_field(market_dir):
    """A field the core returns but the schema omits is silently dropped by MCP validation."""
    from finance.mcp_service.schemas.strategy_reads import MarketScreenOutput

    build(market_dir, ["20260105", "20260106"], universe=2)
    returned = set(screen("cn", ret=[1], sessions=2, limit=5))

    missing = returned - set(MarketScreenOutput.model_fields)
    assert not missing, f"returned but not declared in schema: {sorted(missing)}"

