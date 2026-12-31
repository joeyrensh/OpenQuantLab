"""Column labels and pinning shared by dashboard and Chat strategy tables."""

from finance.dashreport.data_loader import ETF_EXCLUDED_COLUMNS, ReportDataLoader


TABLE_COLUMN_LABELS = {
    # --- 基础标识 & 分类 ---
    "IDX": "Idx",
    "SYMBOL": "Symbol",
    "NAME": "Name",
    "IND": "Industry",
    "INDUSTRY": "Industry",
    "STRATEGY": "Strat",
    "STRATEGY CNT": "Strat Int",
    # --- 价格 & 资产价值 ---
    "TOTAL VALUE": "Mkt Cap",
    "BASE": "Cost",
    "PRICE": "Cost",
    "ADJBASE": "Last",
    "OPEN": "Open Pos",
    "L5 OPEN": "5d Opens",
    "L5 CLOSE": "5d Closes",
    "TYPE": "Type",
    "VOLUME": "Volume",
    # --- 估值 & 风险指标 ---
    "PE": "P/E",
    "DIVIDEND": "Dividend (%)",
    "ERP": "ERP",
    "SHARPE RATIO": "Sharpe",
    "SORTINO RATIO": "Sortino",
    "MAX DD": "Max DD (%)",
    # --- 收益 & 盈亏指标 ---
    "PNL": "Pnl",
    "PROFIT": "Pnl",
    "PNL RATIO": "Pnl (%)",
    "TOTAL PNL RATIO": "Cum Pnl (%)",
    "DAILY RETURN": "1d Ret (%)",
    "PROFIT TREND": "Trend",
    # --- 交易统计 & 胜率 ---
    "WIN RATE": "Win Rate (%)",
    "LRATIO": "Ind Ratio (%)",
    "AVG TRANS": "Trades",
    "AVG DAYS": "Hold Days",
    "HIS DAYS": "Hist Days",
    # --- 日期 ---
    "DATE": "Date",
    "OPEN DATE": "Open Date",
    "CLOSE DATE": "Close Date",
}

TABLE_PINNED_COLUMNS = {
    "category": "IND",
    "detail": "NAME",
    "cn_etf": "NAME",
    "detail_short": "NAME",
    "trade": "NAME",
}
TABLE_HIDDEN_COLUMNS = {"DAILY RETURN"}


def strategy_table_presentation():
    return {
        "labels": TABLE_COLUMN_LABELS,
        "hidden_columns": sorted(TABLE_HIDDEN_COLUMNS),
        "tables": {
            table: {
                "columns": [column for column in schema["columns"] if column not in TABLE_HIDDEN_COLUMNS],
                "pinned_column": TABLE_PINNED_COLUMNS[table],
                "hidden_columns": sorted(TABLE_HIDDEN_COLUMNS | ETF_EXCLUDED_COLUMNS)
                if table == "cn_etf" else sorted(TABLE_HIDDEN_COLUMNS),
                "number_formats": {
                    column: format_spec[0] for column, format_spec in schema["formats"].items()
                    if format_spec[0] in ("int", "float", "ratio", "percent_signed")
                },
            }
            for table, schema in ReportDataLoader.TABLE_SCHEMAS.items()
        },
    }
