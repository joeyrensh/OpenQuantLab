"""Tests for the date-partition aware behaviour of the backfill script."""

from __future__ import annotations

import csv
from pathlib import Path

import pandas as pd
import pytest

from finance.history_data_backfill_fqt import StockDataUpdater, _file_date_key

KEYS = ["symbol", "date"]
VALUES = ["open", "close", "high", "low", "volume"]


def make_daily(directory: Path, date_dash: str, symbols_to_close: dict) -> Path:
    rows = [
        {"symbol": symbol, "name": f"{symbol}-n", "open": close, "close": close,
         "high": close, "low": close, "volume": 100, "date": date_dash}
        for symbol, close in symbols_to_close.items()
    ]
    path = directory / f"stock_{date_dash.replace('-', '')}.csv"
    pd.DataFrame(rows).to_csv(path, index=True, index_label="")
    return path


def make_updater(directory: Path) -> StockDataUpdater:
    return StockDataUpdater(directory, update_cols=VALUES, key_cols=KEYS, batch_size=1000)


def read_rows(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def header_line(path: Path) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.readline().rstrip("\n")


def test_file_date_key_helper(tmp_path):
    assert _file_date_key(tmp_path / "stock_20260102.csv") == "20260102"
    assert _file_date_key("a/b/stock_20260102_new.csv") == ""
    assert _file_date_key(tmp_path / "industry.csv") == ""


def test_files_outside_the_window_are_not_rewritten(tmp_path):
    make_daily(tmp_path, "2026-01-02", {"SH600000": 10.0})
    untouched = make_daily(tmp_path, "2026-01-05", {"SH600000": 11.0})
    before = untouched.read_bytes()

    updater = make_updater(tmp_path)
    updater.process_files({("SH600000", "2026-01-02"): {"open": 1.0, "close": 2.0,
                                                        "high": 3.0, "low": 4.0,
                                                        "volume": 5.0}})

    assert untouched.read_bytes() == before, "an out-of-window day file must not be touched"
    assert not list(tmp_path.glob("stock_20260105_new.csv"))
    produced = tmp_path / "stock_20260102_new.csv"
    assert produced.exists()
    rows = {r["symbol"]: r for r in read_rows(produced)}
    assert rows["SH600000"]["close"] == "2.0"


def test_daily_update_keeps_the_unnamed_index_column(tmp_path):
    source = make_daily(tmp_path, "2026-01-02", {"SH600000": 10.0, "SZ000001": 12.0})
    assert header_line(source).startswith(",")

    updater = make_updater(tmp_path)
    updater.process_files({("SH600000", "2026-01-02"): {"open": 1.0, "close": 9.5,
                                                        "high": 9.6, "low": 9.4,
                                                        "volume": 77.0}})

    produced = tmp_path / "stock_20260102_new.csv"
    assert header_line(produced).startswith(",")
    assert "Unnamed: 0" not in header_line(produced)
    rows = {r["symbol"]: r for r in read_rows(produced)}
    assert rows["SH600000"]["close"] == "9.5"
    assert rows["SZ000001"]["close"] == "12.0", "untouched symbols must keep their values"


def test_new_symbol_is_appended_to_its_own_day_only(tmp_path):
    make_daily(tmp_path, "2026-01-02", {"SH600000": 10.0})
    other = make_daily(tmp_path, "2026-01-03", {"SH600000": 10.5})

    updater = make_updater(tmp_path)
    updater.process_files({("SH601808", "2026-01-02"): {"open": 1.0, "close": 2.0,
                                                        "high": 3.0, "low": 4.0,
                                                        "volume": 5.0}})

    produced = read_rows(tmp_path / "stock_20260102_new.csv")
    assert {r["symbol"] for r in produced} == {"SH600000", "SH601808"}
    assert not list(tmp_path.glob("stock_20260103_new.csv"))
    assert len(read_rows(other)) == 1


def test_fat_file_outside_its_name_date_still_gets_processed(tmp_path):
    """A multi-date archive whose *name* is later than the window must not be skipped."""
    rows = [
        {"symbol": "SH600000", "name": "x", "open": 1.0, "close": 1.0, "high": 1.0,
         "low": 1.0, "volume": 10, "date": "2025-01-02"},
        {"symbol": "SH600000", "name": "x", "open": 2.0, "close": 2.0, "high": 2.0,
         "low": 2.0, "volume": 20, "date": "2026-09-15"},
    ]
    fat = tmp_path / "stock_20260915.csv"
    pd.DataFrame(rows).to_csv(fat, index=True, index_label="")

    updater = make_updater(tmp_path)
    updater.process_files({("SH600000", "2025-01-02"): {"open": 5.0, "close": 6.0,
                                                        "high": 7.0, "low": 8.0,
                                                        "volume": 9.0}})

    produced = tmp_path / "stock_20260915_new.csv"
    assert produced.exists(), "the archive file must be reachable for in-window dates"
    by_date = {r["date"]: r for r in read_rows(produced)}
    assert by_date["2025-01-02"]["close"] == "6.0"
    assert by_date["2026-09-15"]["close"] == "2.0", "other dates must stay untouched"
