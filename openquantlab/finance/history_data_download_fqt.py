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
ak_his.get_cn_stock_history_ak(start_date, end_date, file_path, source_type="file")

# 下载原方法保持「整段落盘为单个 file_path」的既有行为与断点续跑逻辑不变，
# 全部落地后再按交易日切分；切分守恒校验通过才删除该中间产物。
# 美股链路必须在此步骤之前完成 restore_yfinance_raw_csv —— 还原依赖同一文件内
# 每只标的的完整时间序列，切分后该前提不再成立。
if file_path.exists():
    split_into_daily(FINANCE_ROOT / f"{market}stockinfo", file_path, delete_source=True)
