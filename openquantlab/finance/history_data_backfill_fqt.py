#!/usr/bin/env python3
# -*- coding: UTF-8 -*-

import argparse
import csv
import datetime
import glob
import os
import re
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Dict, List, Set, Union

import pandas as pd
from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from finance import FINANCE_ROOT
from finance.utility.em_stock_uti_fqt import EMWebCrawlerUti

FILE_DATE = re.compile(r"^stock_(\d{8})\.csv$")


def _file_date_key(file_path: Union[str, Path]) -> str:
    """Date encoded in a daily file name, or "" when the name is not a daily file."""
    match = FILE_DATE.match(os.path.basename(str(file_path)))
    return match.group(1) if match else ""


def _normalize_row_date(value: object) -> str:
    """8-digit key for a date cell, accepting both 2026-01-02 and 20260102 forms."""
    digits = re.sub(r"\D", "", str(value))
    return digits[:8] if len(digits) >= 8 else ""


class StockDataUpdater:
    def __init__(
        self,
        data_dir: Path,
        update_cols: List[str],
        key_cols: List[str] = ["symbol", "date"],
        batch_size: int = 10000,
    ):
        """
        指定特定股票进行历史数据回刷，解决不复权/复权纠偏问题
        :param data_dir: 数据文件目录
        :param update_cols: 需要更新的列名列表
        :param key_cols: 关键列（用于匹配数据行），默认 ['symbol', 'date']
        :param batch_size: 批次处理大小，默认 10000 行
        """
        self.data_dir = Path(data_dir)
        self.update_cols = update_cols
        self.key_cols = key_cols
        self.batch_size = batch_size

        # 排除中断残留的 _new.csv 与 .bk 备份（glob 的 .csv 后缀已排除 .bk）
        raw_files = sorted(glob.glob(os.path.join(self.data_dir, "stock_*.csv")))
        self.all_files = [f for f in raw_files if not f.endswith("_new.csv")]

        # 验证关键列和更新列不重叠
        if set(key_cols) & set(update_cols):
            raise ValueError("关键列和更新列不能重叠")

    def get_latest_stock_file(self) -> Path:
        """按**文件名日期**取最新日文件，作为默认 symbol 全集来源。

        不能用 mtime：一次定向回刷会把某个旧日文件touch成"最新"，从而把 symbol
        全集错取成那一天的清单；拆分前的胖文件同样只应按其内容日期参与。
        """
        dated = []
        for name in self.all_files:
            match = FILE_DATE.match(os.path.basename(name))
            if match:
                dated.append((match.group(1), Path(name)))
        if not dated:
            raise FileNotFoundError(
                f"未在目录 {self.data_dir} 下找到任何 stock_YYYYMMDD.csv 文件"
            )
        date_key, latest_file = max(dated, key=lambda item: item[0])
        print(f"📌 自动从最新日文件提取 Symbol 列表: {latest_file.name} (日期 {date_key})")
        return latest_file

    def get_etf_market_code(self, symbol: str) -> str:
        """根据去掉 ETF 前缀后的纯数字 symbol 判定市场代码 (1: 上交所 SH, 0: 深交所 SZ)"""
        symbol = symbol.strip()
        if symbol.startswith("5"):
            return "1"
        elif symbol.startswith("1"):
            return "0"
        else:
            return "0"

    def get_symbols_from_latest_file(self, market: str = "us") -> List[Dict[str, str]]:
        """从最新的股票数据文件中提取去重后的 Symbol 记录及其准确的 mkt_code"""
        latest_file = self.get_latest_stock_file()
        df = pd.read_csv(latest_file, usecols=lambda c: c.lower() in ["symbol"])
        col_name = next(c for c in df.columns if c.lower() == "symbol")

        unique_symbols = (
            df[col_name].dropna().astype(str).str.strip().str.upper().unique().tolist()
        )

        result = []
        if market == "us":
            # 美股后续走 yfinance 无需精确 mkt_code，默认初始化为 "0"
            for sym in sorted(unique_symbols):
                result.append({"symbol": sym, "mkt_code": "0"})

        elif market == "cn":
            # A 股根据 Symbol 前缀解析 mkt_code
            for sym in sorted(unique_symbols):
                actual_mkt_code = "0"
                if sym.startswith("SH"):
                    actual_mkt_code = "1"
                elif sym.startswith("SZ"):
                    actual_mkt_code = "0"
                elif sym.startswith("ETF"):
                    raw_code = sym[3:]  # 去掉 ETF 前缀
                    actual_mkt_code = self.get_etf_market_code(raw_code)

                result.append({"symbol": sym, "mkt_code": str(actual_mkt_code)})

        print(f"✅ 成功从 {latest_file.name} 提取并还原了 {len(result)} 个 Symbol 记录")
        return result

    def fetch_market_data(
        self,
        symbol_items: List[Dict[str, str]],
        start_date: str,
        end_date: str,
        new_data_path: Path,
        market: str = "us",
        max_retries: int = 3,
        symbol_batch_size: int = 100,
    ):
        """根据 market 参数分流抓取逻辑：'us' 走 yfinance (海外 Proxy)，'cn' 走东财接口 (国内 Proxy)"""
        em = EMWebCrawlerUti()
        fetched_symbols: Set[str] = set()

        # 检查是否存在已抓取的断点缓存文件
        if new_data_path.exists() and new_data_path.stat().st_size > 0:
            print(
                f"🔍 检测到已存在缓存文件 {new_data_path.name}，正在分批扫描已抓取的 Symbol..."
            )
            try:
                for chunk in pd.read_csv(
                    new_data_path,
                    usecols=lambda c: c.lower() in ["symbol"],
                    chunksize=50000,
                    dtype=str,
                ):
                    col_name = next(c for c in chunk.columns if c.lower() == "symbol")
                    unique_in_chunk = (
                        chunk[col_name].dropna().str.strip().str.upper().unique()
                    )
                    fetched_symbols.update(unique_in_chunk)

                print(
                    f"✅ 成功提取到已完成的 {len(fetched_symbols)} 个 Symbol，自动启用断点续抓。"
                )
            except Exception as e:
                print(f"⚠️ 解析缓存文件失败 ({e})，将重置临时文件并重新抓取。")
                new_data_path.unlink()
                fetched_symbols.clear()

        is_first_write = not (
            new_data_path.exists() and new_data_path.stat().st_size > 0
        )
        remaining_items = [
            item
            for item in symbol_items
            if item["symbol"].upper() not in fetched_symbols
        ]
        skipped_count = len(symbol_items) - len(remaining_items)

        if skipped_count > 0:
            print(
                f"⏭️ 自动跳过已抓取的 {skipped_count} 个 Symbol，剩余 {len(remaining_items)} 个 Symbol 待抓取。"
            )

        if not remaining_items:
            print(
                f"🎉 所有 {len(symbol_items)} 个 Symbol 均已抓取完毕，跳过数据请求流程。"
            )
            return

        print(f"🚀 开始抓取 [{market.upper()}] 历史数据 ({start_date} ~ {end_date})...")

        batch_buffer = []
        total_fetched_count = 0
        total_remaining = len(remaining_items)

        for idx, item in enumerate(remaining_items, 1):
            symbol = item["symbol"]
            mkt_code = int(item.get("mkt_code", "0"))
            symbol_data = None

            for retry in range(max_retries):
                try:
                    if market == "us":
                        # 美股使用 yfinance (海外 Proxy)
                        symbol_data = em.get_us_his_stock_info_yf(
                            symbol=symbol,
                            start_date=start_date,
                            end_date=end_date,
                            cache_path=None,
                        )
                    elif market == "cn":
                        # A 股使用已判定的精确 mkt_code 调用东财 API (国内 Proxy)
                        symbol_data = em.get_his_stock_info(
                            mkt_code=mkt_code,
                            symbol=symbol,
                            start_date=start_date,
                            end_date=end_date,
                            cache_path=None,
                        )

                    if symbol_data:
                        batch_buffer.extend(symbol_data)
                        print(
                            f"[{idx}/{total_remaining}] Symbol: {symbol} (mkt_code: {mkt_code}) | 成功获取 {len(symbol_data)} 条数据"
                        )
                        break

                    print(
                        f"  ⚠️ [Symbol: {symbol}] 数据返回为空，进行第 {retry + 1} 次重试..."
                    )
                except Exception as e:
                    print(
                        f"  ❌ [Symbol: {symbol}] 请求异常: {e}，进行第 {retry + 1} 次重试..."
                    )

            # 分批保存，降低内存消耗并防跌落
            if len(batch_buffer) >= symbol_batch_size or idx == total_remaining:
                if batch_buffer:
                    df_batch = pd.DataFrame(batch_buffer)

                    required_cols = set(self.key_cols + self.update_cols)
                    missing_cols = required_cols - set(df_batch.columns)
                    if missing_cols:
                        raise ValueError(f"抓取的数据缺少以下必要字段: {missing_cols}")

                    df_batch.to_csv(
                        new_data_path,
                        mode="a",
                        index=False,
                        header=is_first_write,
                        encoding="utf-8",
                    )

                    total_fetched_count += len(batch_buffer)
                    is_first_write = False
                    batch_buffer.clear()
                    print(
                        f"💾 [Progress] 已累积追加保存 {total_fetched_count} 条记录至 {new_data_path.name}"
                    )

        if not new_data_path.exists() or new_data_path.stat().st_size == 0:
            raise RuntimeError("未抓取到任何有效数据，终止后续更新流程。")

        print(f"🎉 数据抓取落盘完成，文件位置: {new_data_path}")

    def load_new_data(self, new_data_path: Path) -> Dict:
        """加载新爬取的股票数据并构建快速查找字典"""
        new_df = pd.read_csv(new_data_path, dtype={col: str for col in self.key_cols})

        for col in self.update_cols:
            if col in new_df.columns:
                new_df[col] = pd.to_numeric(new_df[col], errors="coerce")

        new_df = new_df.drop_duplicates(subset=self.key_cols, keep="last")
        return new_df.set_index(self.key_cols)[self.update_cols].to_dict("index")

    def _row_date_keys(self, file_path: str) -> Set[str]:
        """All distinct content dates of a file, normalized to YYYYMMDD.

        Used only for files whose *name* falls outside the backfill window, which is
        just the legacy bulk archive. A full date-column scan (not a head+tail guess)
        keeps the pre-filter correct even if a file is not written in date order.
        """
        dates: Set[str] = set()
        try:
            for chunk in pd.read_csv(file_path, usecols=["date"], dtype=str,
                                     chunksize=100_000, keep_default_na=False):
                dates.update(
                    d for d in (_normalize_row_date(v) for v in chunk["date"]) if len(d) == 8
                )
        except Exception:
            return set()
        return dates

    def _should_process(self, file_path: str, wanted: Set[str]) -> bool:
        """Decide by file name first, falling back to content only when needed."""
        name_key = _file_date_key(file_path)
        if name_key and name_key in wanted:
            return True
        if not name_key:
            return True  # not a daily file: let the existing date scan decide
        return bool(self._row_date_keys(file_path) & wanted)

    def process_files(self, new_data_dict: Dict):
        """处理所有历史数据文件，逐个替换更新并生成 _new.csv"""
        wanted = {d for d in map(_normalize_row_date, (key[1] for key in new_data_dict))
                  if len(d) == 8}
        candidates = [
            f for f in self.all_files if not f.endswith("_new.csv") and not f.endswith(".bk")
        ]
        selected = []
        for file_path in candidates:
            if not wanted or self._should_process(file_path, wanted):
                selected.append(file_path)
        skipped = len(candidates) - len(selected)
        if skipped:
            print(f"⏭️ 依据文件名日期跳过 {skipped} 个不在回刷窗口({len(wanted)}天)内的文件")

        for file_path in tqdm(selected, desc="回刷历史 CSV 文件中"):
            base_name = os.path.basename(file_path)
            new_file_path = os.path.join(
                self.data_dir, base_name.replace(".csv", "_new.csv")
            )

            self._process_single_file(
                file_path, new_file_path, new_data_dict, _file_date_key(file_path)
            )

    def _process_single_file(
        self, input_path: str, output_path: str, new_data_dict: Dict,
        name_date_key: str = "",
    ):
        with open(input_path, "r", encoding="utf-8") as f:
            reader = csv.reader(f)
            try:
                raw_header = next(reader)
            except StopIteration:
                print(f"文件 {input_path} 为空，跳过。")
                return

        existing_keys = set()
        file_dates = set()
        # A daily partition holds exactly one trading date, so pass 1 only needs the
        # key columns. Keep the *raw* date strings: new_data_dict is keyed by the
        # values as written in the CSV, and a normalized key would silently turn
        # every update into an append.
        fast_probe = len(name_date_key) == 8

        for chunk in self._read_csv_in_chunks(input_path, only_keys=fast_probe):
            if chunk is None or chunk.empty:
                continue
            keys = set(
                zip(
                    chunk[self.key_cols[0]].astype(str),
                    chunk[self.key_cols[1]].astype(str),
                )
            )
            existing_keys.update(keys)
            dates_in_chunk = set(chunk[self.key_cols[1]].dropna().astype(str).unique())
            file_dates.update(dates_in_chunk)

        if not file_dates:
            print(f"文件 {input_path} 无有效日期，跳过")
            return

        filtered_data = {
            (symbol, date_str): values
            for (symbol, date_str), values in new_data_dict.items()
            if date_str in file_dates
        }

        if not filtered_data:
            print(f"文件 {os.path.basename(input_path)} 无匹配的新数据日期")
            return

        update_dict = {}
        append_dict = {}
        for key, values in filtered_data.items():
            if key in existing_keys:
                update_dict[key] = values
            else:
                append_dict[key] = values

        print(
            f"文件 {os.path.basename(input_path)}: 待更新 {len(update_dict)} 行, 待追加 {len(append_dict)} 行"
        )

        temp_file = tempfile.NamedTemporaryFile(
            mode="w", delete=False, suffix=".csv", newline="", encoding="utf-8"
        )
        temp_path = temp_file.name
        # 中间态一律不带索引列：无名索引由收尾的 _sort_and_save 依 raw_header 统一重建，
        # 在此写出反而会产生 ",Unnamed: 0," 双索引列。
        try:
            is_first_chunk = True
            for chunk in self._read_csv_in_chunks(input_path):
                if chunk is None or chunk.empty:
                    continue
                updated_chunk = self._update_chunk_with_dict(chunk, update_dict)
                updated_chunk.to_csv(
                    temp_path,
                    mode="a",
                    index=False,
                    header=is_first_chunk,
                    encoding="utf-8",
                )
                is_first_chunk = False

            if append_dict:
                data_columns = [c for c in raw_header if c != ""]
                new_rows_df = self._build_new_rows_df(append_dict, data_columns)
                new_rows_df.to_csv(
                    temp_path,
                    mode="a",
                    index=False,
                    header=is_first_chunk,
                    encoding="utf-8",
                )

            temp_file.close()
            self._sort_and_save(temp_path, output_path, raw_header)

        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    def _read_csv_in_chunks(self, file_path: str, only_keys: bool = False):
        # 只取键列时无需（也不能）再按位置指定无名索引列：usecols 会重排列序，
        # index_col=0 会把 symbol 误当成索引，导致后续按列名取值全部错位。
        if only_keys:
            return pd.read_csv(
                file_path,
                chunksize=self.batch_size,
                usecols=list(self.key_cols),
                dtype={col: str for col in self.key_cols},
            )
        return pd.read_csv(
            file_path,
            chunksize=self.batch_size,
            index_col=0 if self._has_unnamed_index(file_path) else None,
            dtype={col: str for col in self.key_cols},
        )

    def _has_unnamed_index(self, file_path: str) -> bool:
        with open(file_path, "r", encoding="utf-8") as f:
            reader = csv.reader(f)
            try:
                header = next(reader)
                return len(header) > 0 and header[0] == ""
            except StopIteration:
                return False

    def _update_chunk_with_dict(
        self, chunk_df: pd.DataFrame, update_dict: Dict
    ) -> pd.DataFrame:
        if not update_dict:
            return chunk_df

        temp_keys = zip(
            chunk_df[self.key_cols[0]].astype(str),
            chunk_df[self.key_cols[1]].astype(str),
        )

        for idx, key in zip(chunk_df.index, temp_keys):
            if key in update_dict:
                vals = update_dict[key]
                for col, new_val in vals.items():
                    if col in chunk_df.columns:
                        chunk_df.at[idx, col] = new_val

        return chunk_df

    def _build_new_rows_df(self, append_dict: Dict, columns: List[str]) -> pd.DataFrame:
        rows = []
        for (symbol, date), values in append_dict.items():
            row = {col: None for col in columns}
            row[self.key_cols[0]] = symbol
            row[self.key_cols[1]] = date
            for col, val in values.items():
                if col in row:
                    row[col] = val
            rows.append(row)
        return pd.DataFrame(rows)[columns]

    def _sort_and_save(self, temp_path: str, output_path: str, raw_header: List[str]):
        full_df = pd.read_csv(temp_path, dtype={col: str for col in self.key_cols})

        if self.key_cols[0] in full_df.columns and self.key_cols[1] in full_df.columns:
            full_df.sort_values(by=self.key_cols, ascending=[True, True], inplace=True)

        full_df.reset_index(drop=True, inplace=True)
        has_unnamed_first_col = len(raw_header) > 0 and raw_header[0] == ""

        if has_unnamed_first_col:
            full_df.to_csv(output_path, index=True, index_label="", encoding="utf-8")
        else:
            full_df.to_csv(output_path, index=False, encoding="utf-8")

    def replace_old_files_with_new(self):
        new_files = glob.glob(os.path.join(self.data_dir, "stock_*_new.csv"))

        if not new_files:
            print("⚠️ 未找到任何待更新的 _new.csv 文件。")
            return

        for new_file in new_files:
            old_file = new_file.replace("_new.csv", ".csv")
            bk_file = f"{old_file}.bk"

            if os.path.exists(old_file):
                shutil.copy2(old_file, bk_file)
                print(
                    f"📦 已备份原文件: {os.path.basename(old_file)} -> {os.path.basename(bk_file)}"
                )

            os.replace(new_file, old_file)

        print("所有新生成的文件更名成功，原文件已成功备份为 .bk 并完成替换覆盖！")


def parse_args():
    parser = argparse.ArgumentParser(description="股票历史数据采集与回刷工具")
    parser.add_argument(
        "-m",
        "--market",
        type=str,
        default="us",
        choices=["us", "cn"],
        help="目标市场: us (美股) 或 cn (A股)，默认 us",
    )
    parser.add_argument(
        "-s",
        "--start",
        type=str,
        default="20250101",
        help="开始日期 (YYYYMMDD)，默认 20250101",
    )
    parser.add_argument(
        "-e",
        "--end",
        type=str,
        default=datetime.datetime.now().strftime("%Y%m%d"),
        help="结束日期 (YYYYMMDD)，默认今天",
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=None,
        help="手动指定的 Symbol 列表 (例如: --symbols AAPL TSLA 或 --symbols SZ000001 SH600000 ETF510300)。若不传则默认从最新数据文件提取全量 Symbol",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()

    MARKET = args.market.lower()
    DATA_DIR = FINANCE_ROOT / f"{MARKET}stockinfo"
    UPDATE_COLS = ["open", "close", "high", "low", "volume"]
    NEW_DATA_PATH = DATA_DIR / "new_stock_data.csv"
    START_DATE = args.start
    END_DATE = args.end

    print(
        f"🎯 当前运行模式: [Market: {MARKET.upper()}] | [Date: {START_DATE} ~ {END_DATE}]"
    )

    updater = StockDataUpdater(
        data_dir=DATA_DIR, update_cols=UPDATE_COLS, batch_size=10000
    )

    symbol_items = []
    # 1. 如果命令行手工传入了 --symbols，则进行解析判定
    if args.symbols:
        raw_symbols = [s.strip().upper() for s in args.symbols]
        print(f"📌 使用手动输入的 Symbol 列表 ({len(raw_symbols)} 个)")

        if MARKET == "us":
            symbol_items = [{"symbol": sym, "mkt_code": "0"} for sym in raw_symbols]
        else:
            for sym in raw_symbols:
                mkt_code = "0"
                if sym.startswith("SH"):
                    mkt_code = "1"
                elif sym.startswith("SZ"):
                    mkt_code = "0"
                elif sym.startswith("ETF"):
                    mkt_code = updater.get_etf_market_code(sym[3:])

                symbol_items.append({"symbol": sym, "mkt_code": mkt_code})
    else:
        # 2. 默认：自动从目录下最新的文件提取并在内部判定 mkt_code
        symbol_items = updater.get_symbols_from_latest_file(market=MARKET)

    if not symbol_items:
        print("❌ 未获取到有效的 Symbol 记录，退出执行。")
        sys.exit(1)

    # 执行分流抓取逻辑
    updater.fetch_market_data(
        symbol_items=symbol_items,
        start_date=START_DATE,
        end_date=END_DATE,
        new_data_path=NEW_DATA_PATH,
        market=MARKET,
    )

    # 加载新数据字典
    try:
        new_data_dict = updater.load_new_data(NEW_DATA_PATH)
        print(f"📖 成功加载了 {len(new_data_dict)} 条待回刷的差异记录")
    except Exception as e:
        print(f"❌ 加载新数据失败: {e}")
        sys.exit(1)

    # 替换更新与备份
    updater.process_files(new_data_dict)
    updater.replace_old_files_with_new()

    print("🎉 全部历史数据回刷工作完美结束！")
