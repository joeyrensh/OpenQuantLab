"""Tests for the date-partition splitter (S-1) and its conservation guarantees."""

from __future__ import annotations

import re
from pathlib import Path

import pandas as pd
import pytest

from finance.utility.split_stock_daily import (
    SplitError,
    TMP_DIR_SUFFIX,
    TMP_FILE_SUFFIX,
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


def test_download_driver_picks_granularity_from_the_symbol_scope():
    """Full-list downloads replace the day; specified-symbol downloads re-flash per symbol.

    The driver is a top-level script (importing it would start a download), so the call site
    is checked directly. Bare force on a partial list destroys every other symbol of the day,
    and bare merge on a full list would keep rows the market no longer contains.
    """
    source = Path(__file__).resolve().parents[1] / "history_data_download_fqt.py"
    text = source.read_text(encoding="utf-8")

    call = re.search(r"split_into_daily\((.*?)\)", text, re.DOTALL)
    assert call, "download driver no longer splits into daily partitions"
    arguments = call.group(1)
    assert "merge=symbols is not None" in arguments
    assert "force=symbols is None" in arguments
    assert re.search(r"^symbols = ", text, re.MULTILINE), "driver lost its scope switch"
    # The backfill driver was retired because these two modes now cover its use case.
    assert not (Path(__file__).resolve().parents[1] / "history_data_backfill_fqt.py").exists()


def test_merge_backfills_columns_the_download_did_not_fetch(tmp_path):
    """A re-flashed row must keep pe/total_value from its stored record, not blank them.

    The history crawlers fetch only OHLCV, so those columns are never in the incoming rows.
    Overwriting the whole row would silently delete a day's valuation data for whichever
    symbols happened to be re-downloaded.
    """
    rich = ",symbol,name,open,close,high,low,volume,total_value,pe,date"
    (tmp_path / "stock_20250102.csv").write_text(
        rich + "\n"
        "0,SH600000,浦发银行,9.0,9.5,9.8,8.9,12345,2800000000,5.1,2025-01-02\n", encoding="utf-8")
    bulk = tmp_path / "bulk.csv"
    bulk.write_text(
        ",symbol,name,open,close,high,low,volume,date\n"
        "0,SH600000,浦发银行,9.1,9.7,9.9,9.0,13000,2025-01-02\n", encoding="utf-8")

    split_into_daily(tmp_path, bulk, merge=True)

    line = (tmp_path / "stock_20250102.csv").read_text(encoding="utf-8").splitlines()[1]
    fields = line.split(",")
    # Fetched columns took the new values...
    assert fields[3] == "9.1" and fields[4] == "9.7" and fields[7] == "13000"
    # ...and the columns this download never carried came back from the stored record.
    assert fields[8] == "2800000000" and fields[9] == "5.1"
    assert line == "0,SH600000,浦发银行,9.1,9.7,9.9,9.0,13000,2800000000,5.1,2025-01-02"


def test_merge_leaves_unfetched_columns_empty_only_for_brand_new_symbols(tmp_path):
    """A symbol with no stored record has nothing to backfill from, so it stays blank."""
    rich = ",symbol,name,open,close,high,low,volume,total_value,pe,date"
    (tmp_path / "stock_20250102.csv").write_text(
        rich + "\n"
        "0,SH600000,浦发银行,9.0,9.5,9.8,8.9,12345,2800000000,5.1,2025-01-02\n", encoding="utf-8")
    bulk = tmp_path / "bulk.csv"
    bulk.write_text(
        ",symbol,name,open,close,high,low,volume,date\n"
        "0,NEWSTOCK,新标的,1.1,1.2,1.3,1.0,500,2025-01-02\n", encoding="utf-8")

    result = split_into_daily(tmp_path, bulk, merge=True)

    lines = (tmp_path / "stock_20250102.csv").read_text(encoding="utf-8").splitlines()
    fresh = next(line for line in lines if "NEWSTOCK" in line)
    assert fresh.split(",")[-3:] == ["", "", "2025-01-02"]
    assert result.preserved_rows == {"20250102": 1}


def test_merge_replaces_only_the_supplied_symbols(tmp_path):
    source = tmp_path / "bulk.csv"
    write_fat(source, dates=("2025-01-02",))
    day = tmp_path / "stock_20250102.csv"
    columns = DATA_COLUMNS
    originals = pd.DataFrame([
        {"symbol": "SH600000", "name": "旧值", "open": 1.0, "close": 1.0, "high": 1.0,
         "low": 1.0, "volume": 1, "date": "2025-01-02"},
        {"symbol": "ZZZZZZ", "name": "本次没下载", "open": 8.0, "close": 8.8, "high": 9.0,
         "low": 7.0, "volume": 77, "date": "2025-01-02"},
    ])[columns]
    originals.to_csv(day, index=True, index_label="")

    result = split_into_daily(tmp_path, source, merge=True)

    merged = pd.read_csv(day, index_col=0)
    # 3 replaced + 1 carried over: the exact count is what proves replacement happened
    # rather than the whole day being kept or the whole day being replaced.
    assert len(merged) == 4
    assert set(merged["symbol"]) == {"SH600000", "SZ000001", "SH600519", "ZZZZZZ"}
    survivor = merged[merged["symbol"] == "ZZZZZZ"].iloc[0]
    assert float(survivor["close"]) == 8.8 and int(survivor["volume"]) == 77
    replaced = merged[merged["symbol"] == "SH600000"].iloc[0]
    assert replaced["name"] != "旧值" and float(replaced["close"]) != 1.0
    assert result.preserved_rows == {"20250102": 1}
    # Incoming-row conservation still holds and is independent of what was carried over.
    assert result.rows_written == result.rows_read


def test_merge_creates_missing_partition_and_keeps_atomicity(tmp_path):
    source = tmp_path / "bulk.csv"
    write_fat(source)

    result = split_into_daily(tmp_path, source, merge=True)

    assert sorted(result.dates) == ["20250102", "20250103"]
    assert sum(result.preserved_rows.values()) == 0
    assert list(tmp_path.glob("*" + TMP_DIR_SUFFIX)) == []
    assert list(tmp_path.glob("*" + TMP_FILE_SUFFIX)) == []


def test_merge_widens_incoming_rows_to_the_richer_existing_schema(tmp_path):
    """The real daily case: a stored day file holds pe/total_value, a partial download does not.

    Refusing here would break the scheduled job, and dropping the columns would erase the
    whole day's valuation data, so the merge must widen the incoming rows and keep every
    carried-over value byte-identical.
    """
    rich = ",symbol,name,open,close,high,low,volume,total_value,pe,date"
    (tmp_path / "stock_20250102.csv").write_text(
        rich + "\n"
        "0,SH600000,浦发银行,9.0,9.5,9.8,8.9,12345,2800000000,5.1,2025-01-02\n"
        "1,ZZZZZZ,本次没下载,8.0,8.8,9.0,7.0,777,1000000,3.3,2025-01-02\n", encoding="utf-8")
    bulk = tmp_path / "bulk.csv"
    bulk.write_text(
        ",symbol,name,open,close,high,low,volume,date\n"
        "0,SH600000,浦发银行,9.1,9.7,9.9,9.0,13000,2025-01-02\n", encoding="utf-8")

    result = split_into_daily(tmp_path, bulk, merge=True)

    lines = (tmp_path / "stock_20250102.csv").read_text(encoding="utf-8").splitlines()
    assert lines[0] == rich
    assert len(lines) == 3
    survivor = next(line for line in lines if "ZZZZZZ" in line)
    assert survivor == "1,ZZZZZZ,本次没下载,8.0,8.8,9.0,7.0,777,1000000,3.3,2025-01-02"
    replaced = next(line for line in lines if "SH600000" in line)
    assert ",9.7," in replaced and ",13000," in replaced
    assert result.preserved_rows == {"20250102": 1}


def test_merge_keeps_new_columns_and_blanks_them_on_carried_rows(tmp_path):
    """The reverse case: the download introduces a column the stored day file lacks."""
    (tmp_path / "stock_20250102.csv").write_text(
        ",symbol,name,open,close,high,low,volume,date\n"
        "0,ZZZZZZ,本次没下载,8.0,8.8,9.0,7.0,777,2025-01-02\n", encoding="utf-8")
    bulk = tmp_path / "bulk.csv"
    bulk.write_text(
        ",symbol,name,open,close,high,low,volume,pe,date\n"
        "0,SH600000,浦发银行,9.1,9.7,9.9,9.0,13000,5.4,2025-01-02\n", encoding="utf-8")

    split_into_daily(tmp_path, bulk, merge=True)

    lines = (tmp_path / "stock_20250102.csv").read_text(encoding="utf-8").splitlines()
    assert "pe" in lines[0].split(",")
    survivor = next(line for line in lines if "ZZZZZZ" in line)
    # pe is left empty on the carried row, never invented from the other symbol's value.
    assert survivor.split(",")[-1] == ""
    assert len(survivor.split(",")) == len(lines[0].split(","))


def test_merge_rejects_a_partition_without_a_symbol_column(tmp_path):
    source = tmp_path / "bulk.csv"
    write_fat(source, dates=("2025-01-02",))
    (tmp_path / "stock_20250102.csv").write_text(
        ",code,close,date\n0,SH600000,2025-01-02\n", encoding="utf-8")

    with pytest.raises(SplitError, match="no 'symbol' column"):
        split_into_daily(tmp_path, source, merge=True)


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

