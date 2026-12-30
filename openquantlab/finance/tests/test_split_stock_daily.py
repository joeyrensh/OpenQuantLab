"""Tests for the date-partition splitter (S-1) and its conservation guarantees."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from finance.utility.split_stock_daily import (
    SplitError,
    latest_snapshot_date,
    split_into_daily,
)

FAT_HEADER = ",symbol,name,open,close,high,low,volume,date"
DATA_COLUMNS = ["symbol", "name", "open", "close", "high", "low", "volume", "date"]


def write_fat(path: Path, *, unnamed_index: bool = True,
              dates=("2025-01-02", "2025-01-03")) -> pd.DataFrame:
    rows = []
    for day_index, day in enumerate(dates):
        for index, symbol in enumerate(("SH600000", "SZ000001", "SH600519")):
            rows.append({
                "symbol": symbol, "name": f"{symbol}-n",
                "open": 10.0 + index + day_index, "close": 11.5 + index + day_index,
                "high": 12.0 + index + day_index, "low": 9.5 + index + day_index,
                "volume": 1000 * (index + 1) + day_index, "date": day,
            })
    frame = pd.DataFrame(rows)
    if unnamed_index:
        frame.to_csv(path, index=True, index_label="")
    else:
        frame.to_csv(path, index=False)
    return frame


def read_partitions(directory: Path) -> pd.DataFrame:
    files = sorted(Path(directory).glob("stock_20*.csv"))
    if not files:
        raise AssertionError("no partition files were produced")
    return pd.concat(
        [pd.read_csv(path, dtype=str) for path in files], ignore_index=True, sort=False
    )


def test_split_is_row_for_row_identical(tmp_path):
    source = tmp_path / "bulk.csv"
    expected = write_fat(source)

    result = split_into_daily(tmp_path, source)

    assert result.rows_written == result.rows_read == len(expected)
    produced = pd.concat(
        [pd.read_csv(tmp_path / f"stock_{key}.csv", dtype=str) for key in result.dates],
        ignore_index=True, sort=False,
    )
    left = expected[DATA_COLUMNS].sort_values(
        ["date", "symbol"], kind="mergesort").reset_index(drop=True)
    right = produced[DATA_COLUMNS].copy()
    for column in DATA_COLUMNS:
        right[column] = right[column].astype(left[column].dtype)
    right = right.sort_values(["date", "symbol"], kind="mergesort").reset_index(drop=True)
    pd.testing.assert_frame_equal(left, right)


def test_split_preserves_unnamed_index_header(tmp_path):
    source = tmp_path / "bulk.csv"
    write_fat(source, unnamed_index=True)

    split_into_daily(tmp_path, source)

    header = (tmp_path / "stock_20250102.csv").read_text(encoding="utf-8").splitlines()[0]
    assert header == FAT_HEADER
    assert "Unnamed: 0" not in header


def test_split_keeps_named_header_when_source_has_no_index(tmp_path):
    source = tmp_path / "bulk.csv"
    write_fat(source, unnamed_index=False)

    split_into_daily(tmp_path, source)

    header = (tmp_path / "stock_20250102.csv").read_text(encoding="utf-8").splitlines()[0]
    assert header == "symbol,name,open,close,high,low,volume,date"


def test_each_partition_holds_exactly_one_date(tmp_path):
    source = tmp_path / "bulk.csv"
    write_fat(source, dates=("2025-01-02", "2025-01-03", "2025-01-06"))

    split_into_daily(tmp_path, source)

    for path in sorted(tmp_path.glob("stock_20*.csv")):
        dates = pd.read_csv(path, usecols=["date"], dtype=str)["date"].unique()
        assert len(dates) == 1
        assert dates[0].replace("-", "") == path.stem.removeprefix("stock_")


def test_existing_partition_is_left_untouched_by_default(tmp_path):
    source = tmp_path / "bulk.csv"
    write_fat(source)
    keeper = tmp_path / "stock_20250102.csv"
    keeper.write_text("ORIGINAL\n", encoding="utf-8")

    result = split_into_daily(tmp_path, source)

    assert keeper.read_text(encoding="utf-8") == "ORIGINAL\n"
    assert result.skipped_existing == ["stock_20250102.csv"]
    assert (tmp_path / "stock_20250103.csv").exists()


def test_force_rewrites_existing_partition(tmp_path):
    source = tmp_path / "bulk.csv"
    write_fat(source)
    (tmp_path / "stock_20250102.csv").write_text("ORIGINAL\n", encoding="utf-8")

    result = split_into_daily(tmp_path, source, force=True)

    assert result.skipped_existing == []
    assert "symbol" in (tmp_path / "stock_20250102.csv").read_text(encoding="utf-8")


def test_dry_run_writes_nothing(tmp_path):
    source = tmp_path / "bulk.csv"
    write_fat(source)

    result = split_into_daily(tmp_path, source, dry_run=True)

    assert result.dates == ["20250102", "20250103"]
    assert not list(tmp_path.glob("stock_*.csv"))


def test_deleting_an_in_directory_source_keeps_every_trading_day(tmp_path):
    """Regression: the archive name collides with its own last partition."""
    source = tmp_path / "stock_20250103.csv"
    expected = write_fat(source, dates=("2025-01-02", "2025-01-03"))

    split_into_daily(tmp_path, source, delete_source=True)

    # The colliding path is now a valid single-date partition, not the archive, and
    # it must not be deleted: no trading day may go missing.
    produced = read_partitions(tmp_path)
    assert len(produced) == len(expected)
    assert sorted(produced["date"].unique()) == ["2025-01-02", "2025-01-03"]
    assert pd.read_csv(source, usecols=["date"], dtype=str)["date"].nunique() == 1
    assert not list(tmp_path.glob("*split_tmp*"))


def test_source_outside_directory_is_split_and_removed(tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    source = staging / "new_stock_data_fqt.csv"
    write_fat(source)
    target = tmp_path / "cnstockinfo"
    target.mkdir()

    result = split_into_daily(target, source, delete_source=True)

    assert not source.exists()
    assert result.source_deleted is True
    assert sorted(p.name for p in target.glob("stock_*.csv")) == [
        "stock_20250102.csv", "stock_20250103.csv",
    ]


def test_failure_leaves_source_and_no_temp_files(tmp_path, monkeypatch):
    import finance.utility.split_stock_daily as splitter

    source = tmp_path / "bulk.csv"
    write_fat(source)

    def break_after_plan(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(splitter, "_write_groups", break_after_plan)

    with pytest.raises(RuntimeError, match="boom"):
        split_into_daily(tmp_path, source, delete_source=True)

    assert source.exists()
    assert not list(tmp_path.glob("*split_tmp*"))
    assert not list(tmp_path.glob("*.tmp"))


def test_source_without_date_column_is_rejected(tmp_path):
    source = tmp_path / "bulk.csv"
    source.write_text(",symbol,name\n0,SH600000,x\n", encoding="utf-8")

    with pytest.raises(SplitError, match="no 'date' column"):
        split_into_daily(tmp_path, source)


def test_missing_symbol_column_is_rejected(tmp_path):
    source = tmp_path / "bulk.csv"
    source.write_text(",close,date\n1.0,2025-01-02\n", encoding="utf-8")

    with pytest.raises(SplitError, match="no 'symbol' column"):
        split_into_daily(tmp_path, source)


def test_unusable_date_values_are_rejected(tmp_path):
    source = tmp_path / "bulk.csv"
    source.write_text(
        ",symbol,name,open,close,high,low,volume,date\n"
        "0,SH600000,x,1,1,1,1,1000,2025-01-02\n"
        "1,SZ000001,y,1,1,1,1,1000,\n",
        encoding="utf-8",
    )

    with pytest.raises(SplitError, match="unusable date"):
        split_into_daily(tmp_path, source)


def test_auto_discovery_targets_only_multi_date_files(tmp_path):
    daily = tmp_path / "stock_20250102.csv"
    daily.write_text(
        ",symbol,name,open,close,high,low,volume,date\n0,SH600000,x,1,1,1,1,1000,2025-01-02\n",
        encoding="utf-8",
    )
    fat = tmp_path / "stock_20250110.csv"
    write_fat(fat, dates=("2025-01-06", "2025-01-07"))

    split_into_daily(tmp_path)

    assert (tmp_path / "stock_20250106.csv").exists()
    assert (tmp_path / "stock_20250107.csv").exists()
    assert fat.exists()      # the archive stays until its own date is written
    assert daily.exists()    # a real daily file is never touched


def test_latest_snapshot_date_uses_filename_not_mtime(tmp_path):
    (tmp_path / "stock_20250102.csv").write_bytes(b",symbol,date\n0,SH600000\n")
    (tmp_path / "stock_20260915.csv").write_bytes(b",symbol,date\n0,SH600000\n")
    (tmp_path / "stock_20250103.csv").touch()
    (tmp_path / "industry.csv").write_bytes(b"symbol,industry\n")

    assert latest_snapshot_date(tmp_path) == "20260915"

