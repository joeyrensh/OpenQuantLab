#!/usr/bin/env python3
# -*- coding: UTF-8 -*-
"""把跨多日的 K线「胖文件」按交易日切分为 ``stock_{YYYYMMDD}.csv``。

设计要点：
* **流式两遍**：第一遍只读 ``date`` 列统计每个交易日的行数；第二遍分块写出
  临时文件。任何时刻内存中只有一个 chunk，2.6M/3.8M 行的归档文件也不会整表载入。
* **表头形态守恒**：源文件首列是无名索引（``,symbol,...``）时，产物必须保持同样的
  形态；``pd.read_csv`` 会把它读成 ``Unnamed: 0`` 数据列，写出前必须剔除，否则表头
  会漂移成 ``Unnamed: 0,symbol,...``（见 docs/partition-plan.md W-7②）。
* **先校验后落地**：产物先写 ``.split_tmp``，逐日行数与第一遍统计核对通过后，才用
  ``os.replace`` 原子替换进目录；任一校验失败则保留源文件并抛 :class:`SplitError`。
* **幂等**：目标日文件已存在时默认跳过并记录，``force=True`` 才覆盖。

顺序约束（务必遵守）::

    bulk 落胖文件  ->  （美股）restore_yfinance_raw_csv  ->  split_into_daily

``restore_yfinance_raw_csv`` 依赖「同一文件内含每个 symbol 的完整时间序列」来推导
未来拆股乘数；一旦按日切分，其内部 ``len(splits) > 1`` 恒为假，还原会静默变成空操作。
因此**严禁对已切分的日文件调用还原逻辑**，切分只能发生在还原之后。
"""

from __future__ import annotations

import csv
import os
import re
import shutil
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

STOCK_NAME = re.compile(r"^stock_(\d{8})\.csv$")
DEFAULT_CHUNK_ROWS = 50_000
TMP_DIR_SUFFIX = ".split_tmp"
TMP_FILE_SUFFIX = ".tmp"


class SplitError(RuntimeError):
    """Raised when a split cannot be completed or fails its conservation checks."""


def normalize_date(value: object) -> str:
    """Return the 8-digit ``YYYYMMDD`` key for a date cell, or ``""`` if unusable."""
    digits = re.sub(r"\D", "", str(value))
    return digits[:8] if len(digits) >= 8 else ""


def target_name(date_key: str) -> str:
    return f"stock_{date_key}.csv"


@dataclass
class SplitResult:
    """Outcome of one :func:`split_into_daily` invocation."""

    source: str
    directory: str
    dry_run: bool = False
    rows_read: int = 0
    rows_written: int = 0
    dates: list[str] = field(default_factory=list)
    expected_rows: dict[str, int] = field(default_factory=dict)
    written_rows: dict[str, int] = field(default_factory=dict)
    skipped_existing: list[str] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)
    has_unnamed_index: bool = False
    source_deleted: bool = False

    @property
    def date_count(self) -> int:
        return len(self.dates)


def _plan(source: Path, directory: Path, *, chunk_rows: int, force: bool,
          delete_source: bool) -> tuple[SplitResult, Counter, list[str]]:
    """Pass 1: stream the date column, count rows per date, capture header shape."""
    with open(source, newline="", encoding="utf-8-sig") as handle:
        header = next(csv.reader(handle), []) or []
    if "date" not in header:
        raise SplitError(f"{source}: no 'date' column in header {header[:4]}...")
    if "symbol" not in header:
        raise SplitError(f"{source}: no 'symbol' column in header {header[:4]}...")

    result = SplitResult(
        source=str(source),
        directory=str(directory),
        columns=list(header),
        has_unnamed_index=bool(header and header[0] == ""),
    )
    if result.has_unnamed_index and header[0] == "":
        # pandas names the leading empty column 'Unnamed: 0'; it must not leak out.
        result.columns[0] = "Unnamed: 0"

    import pandas as pd

    expected: Counter = Counter()
    reader = pd.read_csv(source, usecols=["date"], dtype=str,
                         chunksize=chunk_rows, keep_default_na=False)
    for chunk in reader:
        keys = [normalize_date(v) for v in chunk["date"]]
        bad = sum(1 for key in keys if not key)
        if bad:
            raise SplitError(f"{source}: {bad} rows have an unusable date value")
        result.rows_read += len(keys)
        expected.update(keys)

    unknown = sorted(expected)
    for date_key in unknown:
        existing = directory / target_name(date_key)
        if existing == source:
            # A fat archive often sits in the target directory and its own last date
            # collides with one partition name. Keeping it (skipping that partition) is
            # only safe when the source survives; if we are about to delete the source,
            # the partition must be rewritten from the source's own rows first.
            if not delete_source and not force:
                result.skipped_existing.append(existing.name)
            continue
        if existing.exists() and not force:
            result.skipped_existing.append(existing.name)
    result.dates = unknown
    result.expected_rows = {key: int(expected[key]) for key in unknown}
    return result, expected, unknown


def _count_data_rows(path: Path) -> int:
    with open(path, newline="", encoding="utf-8-sig") as handle:
        return max(0, sum(1 for _ in handle) - 1)


def _write_groups(frame, tmp_dir: Path, skipped: set[str], out_columns: list[str],
                  index_mode: bool, counted: Counter) -> None:
    """Append each date group of one chunk to its staging file."""
    keyed = frame["__date_key__"]
    for date_key in keyed.drop_duplicates().tolist():
        rows = frame[keyed == date_key]
        if not date_key:
            continue
        if date_key in skipped:
            counted[date_key] += len(rows)
            continue
        temp_path = tmp_dir / f"{target_name(date_key)}{TMP_FILE_SUFFIX}"
        first = not temp_path.exists()
        subset = rows.drop(columns=["Unnamed: 0"], errors="ignore")[out_columns]
        label = "" if index_mode else None
        if first:
            subset.to_csv(temp_path, mode="w", index=index_mode, index_label=label)
        else:
            subset.to_csv(temp_path, mode="a", header=False, index=index_mode, index_label=label)
        counted[date_key] += len(rows)


def _validate(result: SplitResult, tmp_dir: Path, counted: Counter,
              skipped: set[str]) -> None:
    """Fail loudly unless every planned date has exactly its expected row count."""
    problems: list[str] = []
    for date_key in result.dates:
        expected = result.expected_rows[date_key]
        actual = int(counted.get(date_key, 0))
        if actual != expected:
            problems.append(f"{date_key}: expected {expected} rows, staged {actual}")
        if date_key in skipped:
            continue
        temp_path = tmp_dir / f"{target_name(date_key)}{TMP_FILE_SUFFIX}"
        if not temp_path.exists():
            problems.append(f"{date_key}: staging file missing")
        elif temp_path.stat().st_size == 0:
            problems.append(f"{date_key}: staging file is empty")
        elif _count_data_rows(temp_path) != expected:
            problems.append(f"{date_key}: staged row count != plan")
    if result.rows_written != result.rows_read:
        problems.append(f"row conservation: read {result.rows_read}, dispatched {result.rows_written}")
    if problems:
        raise SplitError("; ".join(problems[:8]))


def split_into_daily(directory, source_file=None, *, delete_source=False,
                     dry_run=False, force=False,
                     chunk_rows=DEFAULT_CHUNK_ROWS) -> SplitResult:
    """Split multi-date ``stock_*.csv`` files into one file per trading date.

    :param directory: the ``{market}stockinfo`` directory holding the files.
    :param source_file: file to split; omit to auto-discover fat files in *directory*.
    :param delete_source: remove the source once conservation checks pass.
    :param dry_run: report the plan only; write nothing.
    :param force: overwrite an existing ``stock_{date}.csv`` instead of skipping it.
    """
    directory = Path(directory)
    if not directory.is_dir():
        raise SplitError(f"directory not found: {directory}")

    if source_file is not None:
        sources = [Path(source_file)]
    else:
        sources = [path for path in sorted(directory.iterdir())
                   if STOCK_NAME.match(path.name) and _is_multi_date(path)]
    if not sources:
        raise SplitError(f"no stock_*.csv to split under {directory}")
    for source in sources:
        if not source.is_file():
            raise SplitError(f"source not found: {source}")

    combined: "SplitResult | None" = None
    for source in sources:
        combined = _split_one(source, directory, delete_source=delete_source,
                              dry_run=dry_run, force=force, chunk_rows=chunk_rows,
                              base=combined)
    assert combined is not None
    return combined


def _split_one(source, directory, *, delete_source, dry_run, force, chunk_rows, base):
    result, expected, dates = _plan(source, directory, chunk_rows=chunk_rows,
                                    force=force, delete_source=delete_source)
    if base is not None:
        result.skipped_existing = list(dict.fromkeys(base.skipped_existing + result.skipped_existing))
        result.rows_read += base.rows_read
    result.dates = dates
    if dry_run:
        return result

    import pandas as pd

    skipped = {STOCK_NAME.match(name).group(1)
               for name in result.skipped_existing if STOCK_NAME.match(name)}
    index_mode = result.has_unnamed_index
    out_columns = [c for c in result.columns if c != "Unnamed: 0"]

    tmp_dir = directory / f"{source.name}{TMP_DIR_SUFFIX}"
    shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True)
    counted: Counter = Counter()
    consumed: set[Path] = set()
    try:
        reader = pd.read_csv(source, dtype=str, keep_default_na=False, chunksize=chunk_rows)
        for chunk in reader:
            chunk["__date_key__"] = [normalize_date(v) for v in chunk["date"]]
            _write_groups(chunk, tmp_dir, skipped, out_columns, index_mode, counted)
            result.rows_written += len(chunk)
        _validate(result, tmp_dir, counted, skipped)
        for date_key in dates:
            if date_key in skipped:
                continue
            final = directory / target_name(date_key)
            os.replace(tmp_dir / f"{target_name(date_key)}{TMP_FILE_SUFFIX}", final)
            # With --force the staging file can land exactly on the source path; that
            # partition is now correct data and must never be deleted below.
            if final == source:
                consumed.add(final)
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    shutil.rmtree(tmp_dir, ignore_errors=True)

    if delete_source and source.exists() and source not in consumed:
        source.unlink()
        result.source_deleted = True
    return result


def _is_multi_date(path: Path) -> bool:
    """Cheap probe: does this file hold more than one trading date?"""
    seen: set[str] = set()
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        header = next(reader, None) or []
        if "date" not in header:
            return False
        index = header.index("date")
        for row in reader:
            if index >= len(row):
                continue
            key = normalize_date(row[index])
            if key:
                seen.add(key)
                if len(seen) > 1:
                    return True
    return False


def latest_snapshot_date(directory) -> str:
    """Latest trading date by *file name*; mtime is unreliable after a backfill."""
    dates = [match.group(1) for path in sorted(Path(directory).iterdir())
             if (match := STOCK_NAME.match(path.name))]
    return dates[-1] if dates else ""


def main(argv=None) -> int:
    import argparse

    if str(Path(__file__).resolve().parents[2]) not in sys.path:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from finance import FINANCE_ROOT

    parser = argparse.ArgumentParser(description="按交易日切分 K线胖文件")
    parser.add_argument("--market", choices=("cn", "us"), required=True)
    parser.add_argument("--source", help="指定要切分的文件；缺省自动识别胖文件")
    parser.add_argument("--directory", help="覆盖 {market}stockinfo 目录（副本演练用）")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--delete-source", action="store_true")
    parser.add_argument("--isolate", action="store_true",
                        help="守恒校验通过后把源文件改名为 .bak（存量迁移）")
    args = parser.parse_args(list(argv) if argv is not None else None)

    directory = Path(args.directory) if args.directory else FINANCE_ROOT / f"{args.market}stockinfo"
    result = split_into_daily(directory, args.source, dry_run=args.dry_run,
                              force=args.force, delete_source=args.delete_source)
    print(f"source={Path(result.source).name} rows={result.rows_read:,} "
          f"dates={result.date_count} skipped_existing={len(result.skipped_existing)} "
          f"deleted_source={result.source_deleted}")
    if result.dates:
        print(f"range: {result.dates[0]} .. {result.dates[-1]}")
    if args.isolate and not args.dry_run:
        source = Path(result.source)
        if source.exists():
            source.rename(source.with_name(source.name + ".bak"))
            print(f"isolated -> {source.name}.bak")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


