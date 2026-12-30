"""Tests for history_data_cleanup: daily-file fast paths and header preservation."""

from __future__ import annotations

import csv
from pathlib import Path

import pandas as pd

from finance.history_data_cleanup import (
    _date_key_from_name,
    _header_shape,
    clean_stock_data_pandas_batch,
)


def write_daily(directory: Path, date_dash: str, rows: int = 3) -> Path:
    frame = pd.DataFrame([
        {"symbol": f"SH60000{i}", "name": f"n{i}", "open": 1.0, "close": 2.0,
         "high": 3.0, "low": 4.0, "volume": 100, "date": date_dash}
        for i in range(rows)
    ])
    path = directory / f"stock_{date_dash.replace('-', '')}.csv"
    frame.to_csv(path, index=True, index_label="")
    return path


def write_fat(directory: Path, name: str, dates) -> Path:
    rows = [
        {"symbol": "SH600000", "name": "n", "open": 1.0, "close": 2.0, "high": 3.0,
         "low": 4.0, "volume": 100, "date": day}
        for day in dates
    ]
    path = directory / name
    pd.DataFrame(rows).to_csv(path, index=True, index_label="")
    return path


def header_of(path: Path) -> str:
    return path.read_text(encoding="utf-8").splitlines()[0]


def test_date_key_helper(tmp_path):
    assert _date_key_from_name(tmp_path / "stock_20260102.csv") == "20260102"
    assert _date_key_from_name("x/stock_20260102_new.csv") == ""
    assert _date_key_from_name(tmp_path / "industry.csv") == ""


def test_header_shape_detects_unnamed_index(tmp_path):
    path = write_daily(tmp_path, "2026-01-02")
    header, unnamed = _header_shape(path)
    assert unnamed is True
    assert header[0] == ""
    assert header[1] == "symbol"


def test_whole_expired_day_is_deleted_without_reading(tmp_path):
    doomed = write_daily(tmp_path, "2023-12-01")
    keeper = write_daily(tmp_path, "2024-06-01")
    snapshot = keeper.read_bytes()

    clean_stock_data_pandas_batch([str(doomed), str(keeper)], "2024-01-01")

    assert not doomed.exists()
    assert keeper.read_bytes() == snapshot, "an in-range day file must stay byte-identical"


def test_rewrite_keeps_leading_index_column(tmp_path):
    """Regression: rewriting used to emit an 'Unnamed: 0' header and shift columns."""
    fat = write_fat(tmp_path, "stock_20240630.csv", ["2023-11-01", "2024-05-01"])
    original_header = header_of(fat)
    assert original_header.startswith(",")

    clean_stock_data_pandas_batch([str(fat)], "2024-01-01")

    produced = header_of(fat)
    assert produced == original_header, f"header drifted: {produced!r}"
    assert "Unnamed: 0" not in produced
    rows = list(csv.DictReader(open(fat, newline="", encoding="utf-8")))
    assert [r["date"] for r in rows] == ["2024-05-01"]
    assert rows[0]["symbol"] == "SH600000"


def test_named_index_source_stays_named(tmp_path):
    frame = pd.DataFrame([
        {"symbol": "SH600000", "close": 1.0, "date": "2023-01-01"},
        {"symbol": "SH600001", "close": 2.0, "date": "2024-05-01"},
    ])
    path = tmp_path / "stock_20240630.csv"
    frame.to_csv(path, index=False)

    clean_stock_data_pandas_batch([str(path)], "2024-01-01")

    assert header_of(path) == "symbol,close,date"
    rows = list(csv.DictReader(open(path, newline="", encoding="utf-8")))
    assert [r["symbol"] for r in rows] == ["SH600001"]


def test_preview_does_not_modify_files(tmp_path):
    path = write_daily(tmp_path, "2023-01-05")
    before = path.read_bytes()
    assert path.read_bytes() == before
