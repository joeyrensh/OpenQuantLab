from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from finance.utility.em_stock_uti_fqt import EMWebCrawlerUti
from finance.cncrawler.ak_history_crawler_fqt import AKCNHistoryDataCrawler
from finance.utility.split_stock_daily import split_into_daily
from finance import FINANCE_ROOT

# 历史数据起始时间，结束时间
# 文件名称定义
start_date = "20250101"
end_date = "20260922"  # yfinance的start/end为左闭右开
market = "cn"
# symbols=None 表示「全量」：从最新一日文件取完整标的列表，落盘后按交易日整日覆盖。
# 传入列表表示「指定标的」：只刷这些 symbol+date，当日其余标的保留，且本次没获取的字段
# （pe / total_value）从原文件同一条记录回填，不被清空。
# 注意：美股 get_his_stock_info_list 目前不接受 symbols，指定列表仅 A股链路可用。
symbols = None
file_path = FINANCE_ROOT / f"{market}stockinfo" / "new_stock_data_fqt.csv"
# em = EMWebCrawlerUti(use_proxy=True)
# em.get_his_stock_info_list(
#     market,
#     start_date,
#     end_date,
#     file_path,
# )

# em.restore_yfinance_raw_csv(trade_date=end_date, market=market, history_file_path=file_path)

# 使用AKshare下载A股历史数据
ak_his = AKCNHistoryDataCrawler()
ak_his.get_cn_stock_history_ak(start_date, end_date, file_path, source_type="file",
                               symbols=symbols)

# 下载原方法保持「整段落盘为单个 file_path」的既有行为与断点续跑逻辑不变，
# 全部落地后再按交易日切分；切分守恒校验通过才删除该中间产物。
# 美股链路必须在此步骤之前完成 restore_yfinance_raw_csv —— 还原依赖同一文件内
# 每只标的的完整时间序列，切分后该前提不再成立。
#
# 覆盖粒度取决于本次是不是全量下载：
#   全量（symbols 未指定）→ force=True，整日文件直接替换。此时 source 已含当日全部标的，
#     整文件替换既正确又能顺带清掉已退市/已移出的旧行。
#   指定列表 → merge=True，按 symbol+date 覆盖：本次获取到的字段取新值，未获取的字段
#     （pe / total_value）回填原记录，当日其余标的一律不动。若这里误用 force，只刷几只
#     标的就会把当天其余数千只标的全部抹掉。
# 两种模式最终都由 os.replace 原子落盘，中断不会留下半截文件。
if file_path.exists():
    split_into_daily(FINANCE_ROOT / f"{market}stockinfo", file_path,
                     delete_source=True, merge=symbols is not None,
                     force=symbols is None)
