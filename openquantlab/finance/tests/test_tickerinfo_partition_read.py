"""Fast-path (date-partitioned) behaviour of the TickerInfo history reader."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from finance import FINANCE_ROOT
from finance.utility import fileinfo
from finance.utility.tickerinfo import TickerInfo

SYMBOLS = ("SH600000", "SH600519", "SZ000001")
HEADER = ",symbol,name,open,close,high,low,volume,total_value,pe,date"


def day_rows(day: str, base: float) -> list[dict]:
    """Three symbols with deterministic, monotone prices for one trading day."""
    return [
        {
            "symbol": symbol, "name": f"name-{i}",
            "open": base + i, "close": base + i + 0.5,
            "high": base + i + 1, "low": base + i - 0.5,
            "volume": 1000 + i, "total_value": 1e9 + i, "pe": 10 + i,
            "date": day,
        }
        for i, symbol in enumerate(SYMBOLS)
    ]


def write_daily(directory: Path, day: str, base: float = 10.0) -> Path:
    path = directory / f"stock_{day.replace('-', '')}.csv"
    path.write_text(
        HEADER + "\n" + "\n".join(
            f"{i}," + ",".join(
                str(row[c]) for c in ("symbol", "name", "open", "close", "high",
                                       "low", "volume", "total_value", "pe", "date")
            )
            for i, row in enumerate(day_rows(day, base))
        ) + "\n", encoding="utf-8",
    )
    return path


def write_fat(directory: Path, name: str, days: list[str]) -> Path:
    rows = [row for offset, day in enumerate(days) for row in day_rows(day, 10.0 + offset)]
    frame = pd.DataFrame(rows)
    path = directory / name
    frame.to_csv(path, index=True, index_label="")
    return path


@pytest.fixture
def cn_dir(tmp_path, monkeypatch):
    """A private cnstockinfo-style directory wired into FileInfo."""
    directory = tmp_path / "cnstockinfo"
    directory.mkdir()
    real = FINANCE_ROOT / "cnstockinfo"
    original = fileinfo.FileInfo.__init__

    def patched(self, trade_date=None, market=None, *, log_dir=None):
        original(self, trade_date, market, log_dir=log_dir)
        if market == "cn":
            self._file_path_dir = directory
            self._file_path_latest = directory / f"stock_{trade_date}.csv"
            self._file_path_actions_history = real / "cn_stock_actions_history.csv"
            self._file_path_industry = real / "industry.csv"

    monkeypatch.setattr(fileinfo.FileInfo, "__init__", patched)
    return directory


def test_partitioned_directory_uses_names_and_keeps_boundary_day(cn_dir):
    for day in ("2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07"):
        write_daily(cn_dir, day)
    ticker = TickerInfo("20260107", "cn")
    dates = ticker._authoritative_file_dates()
    assert dates is not None, "a fully partitioned directory must use the name-derived path"
    assert {next(iter(v)) for v in dates.values()} == {
        "20260102", "20260105", "20260106", "20260107"}
    assert [p.name for p in ticker.files] == [
        "stock_20260102.csv", "stock_20260105.csv",
        "stock_20260106.csv", "stock_20260107.csv"]

    frame = ticker.get_history_data(lookback_sessions=2)

    assert sorted(frame["date"].unique()) == ["2026-01-06", "2026-01-07"]
    assert len(frame) == 2 * len(SYMBOLS)


def test_start_date_window_includes_prior_baseline_day(cn_dir):
    for day in ("2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07"):
        write_daily(cn_dir, day)
    ticker = TickerInfo("20260107", "cn")

    frame = ticker.get_history_data(start_date="2026-01-06")

    # One earlier session is retained as a close-to-close baseline.
    assert sorted(frame["date"].unique()) == ["2026-01-05", "2026-01-06", "2026-01-07"]


def test_fat_archive_still_uses_content_lookback(cn_dir):
    """A multi-date archive must not be treated as its (newest) name-date."""
    write_fat(cn_dir, "stock_20260105.csv", ["2025-12-01", "2026-01-02", "2026-01-05"])
    ticker = TickerInfo("20260105", "cn")
    assert ticker._authoritative_file_dates() is None, "a multi-date file must not be trusted by name"

    frame = ticker.get_history_data(start_date="2025-12-01")

    assert sorted(frame["date"].unique()) == ["2025-12-01", "2026-01-02", "2026-01-05"]


def test_fast_path_equals_content_scanning_path(cn_dir, monkeypatch):
    """The name-derived window must return exactly what the full scan returns."""
    for day in ("2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"):
        write_daily(cn_dir, day)

    fast = TickerInfo("20260108", "cn").get_history_data(start_date="2026-01-05")
    monkeypatch.setattr(TickerInfo, "_authoritative_file_dates", lambda self: None)
    slow = TickerInfo("20260108", "cn").get_history_data(start_date="2026-01-05")

    pd.testing.assert_frame_equal(slow.reset_index(drop=True), fast.reset_index(drop=True))
    # Window = start_date and later sessions, plus one earlier baseline session.
    assert sorted(fast["date"].unique()) == [
        "2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08",
    ]
    assert len(fast) == 5 * len(SYMBOLS)


def test_files_beyond_the_cutoff_are_not_read(cn_dir):
    for day in ("2026-01-02", "2026-01-05", "2026-01-09"):
        write_daily(cn_dir, day)
    ticker = TickerInfo("20260105", "cn")

    frame = ticker.get_history_data()

    assert sorted(frame["date"].unique()) == ["2026-01-02", "2026-01-05"]


def test_edge_probe_detects_range_and_nonstandard_names(cn_dir):
    fat = write_fat(cn_dir, "stock_20260105.csv", ["2026-01-02", "2026-01-05"])
    write_daily(cn_dir, "2026-01-06")
    ticker = TickerInfo("20260106", "cn")

    assert ticker._edge_row_dates(fat) == {"20260102", "20260105"}
    # The archive's name-date is within range, so the name-derived path must bail out.
    assert any(p.name == "stock_20260105.csv" for p in ticker.files)
    assert ticker._authoritative_file_dates() is None


def test_non_daily_name_keeps_reader_on_safe_path(cn_dir):
    (cn_dir / "stock_backup.csv").write_text(
        HEADER + "\n0,SH600000,n,1,1,1,1,1,1,2026-01-02\n", encoding="utf-8"
    )
    write_daily(cn_dir, "2026-01-05")
    ticker = TickerInfo("20260105", "cn")

    assert [p.name for p in ticker.files] == ["stock_20260105.csv"]  # 非日文件不入库
    assert ticker._authoritative_file_dates() is not None
    assert sorted(ticker.get_history_data()["date"].unique()) == ["2026-01-05"]

