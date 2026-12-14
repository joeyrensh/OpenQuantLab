# OpenQuantLab

Quantitative research, stock backtesting, and portfolio analytics for **China A-shares and US equities**. Explore strategy results in Plotly Dash or query the same data from an AI agent through MCP.

[Features](#features) · [Quick start](#quick-start) · [Built-in AI analysis](#built-in-ai-analysis) · [Strategy Assistant](#strategy-assistant) · [MCP service](#mcp-service) · [简体中文](#简体中文)

![Dashboard Dark](openquantlab/finance/screenshots/dashboard-dark.png)

## Features

| Area | What you can do |
| --- | --- |
| **Strategy dashboards** | Explore A-share and US main and dynamic portfolios, holdings, industry strength, and trading activity. |
| **Backtesting** | Select a market, stocks, and an end date. Review cumulative returns, drawdowns, annual metrics, and buy/sell markers on candlestick charts. |
| **Strategy Assistant** | Ask about portfolios, view charts, submit backtests, and follow task progress in a browser chat. |
| **Strategy settings** | Configure scoring weights, stock filters, grouping, indicator periods, and scheduled jobs. |
| **Data workflows** | Collect and update local market data and run the A-share and US strategy workflows on a schedule. |

<details>
<summary>Backtest, AI analysis, and settings screenshots</summary>

![Backtest Light](openquantlab/finance/screenshots/backtest-light.png)

![Backtest Dark](openquantlab/finance/screenshots/backtest-dark.png)

![AI Analysis Light](openquantlab/finance/screenshots/summary-light.png)

![AI Analysis Dark](openquantlab/finance/screenshots/summary-dark.png)

![Settings Light](openquantlab/finance/screenshots/settings-light.png)

![Settings Dark](openquantlab/finance/screenshots/settings-dark.png)

</details>

## Strategy Assistant

Open `/dash-financial-report/chat` on your Dash HTTPS URL and sign in with your existing Dash account. The desktop and mobile chat follows your device's light or dark theme. The Dash server connects to MCP using server-side credentials.

![Strategy Assistant Light](openquantlab/finance/screenshots/chat-light.png)

![Strategy Assistant Dark](openquantlab/finance/screenshots/chat-dark.png)

- **Member** can query strategies and holdings, view interactive charts and settings, and submit backtests after confirmation.
- **Superadmin** can also run stock AI Analysis and built-in or custom queries, save settings, change schedules, and rerun configured jobs. A schedule change updates both the active settings JSON and the matching crontab entry after confirmation.
- Long-running jobs stream progress into the chat. AI answers render incrementally as Markdown, including tables and formulas.

Try “Show the US dynamic strategy's return chart” or “Backtest SE in the US market and show the return and candlestick charts.”

Enable the chat with `OPENQUANT_MOBILE_CHAT_ENABLED=1` in the server's project `.env`. Run Dash and MCP on the same server, configure the role-specific MCP token files, and use `features.mobile_chat` in `conf/llm_config.yaml` to select the chat model. [Chat server configuration](dashreport/README.md#手机聊天)

## Quick start

Use a Python 3.13 environment. Run the commands from a shell with Git available.

```bash
git clone https://github.com/joeyrensh/pub_finance.git
cd pub_finance/openquantlab
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r finance/requirements.txt
```

1. Initialize a private Dash account database and set the superadmin password at the terminal prompt. Keep this database path in the environment when starting Dash.

   ```bash
   export OPENQUANT_DASH_AUTH_DB="$HOME/.local/share/openquantlab-dash/auth.sqlite3"
   python -m finance.dashreport.accounts init-admin
   ```

2. Populate the local datasets for the markets you want to use. The update entry points are [`cnstock_main.py`](cnstock_main.py) and [`usstock_main.py`](usstock_main.py). Batch workflows may also require Java for Spark and market-data configuration.
3. Run `python -m uvicorn finance.dashreport.app:server --host 127.0.0.1 --port 8050` and open [the local A-share dashboard](http://127.0.0.1:8050/dash-financial-report/a-share).

The [Dash deployment guide](dashreport/README.md#生产部署) includes service startup, account migration, and superadmin password recovery.

### Serving Dash

The dashboard runs on FastAPI and Uvicorn. The production command
`python -m finance.dashreport.dash_wsgi` still binds port 80. Dash sends server
callbacks over WebSocket. Dash uses an opaque session cookie and validates it
against the account database. Reuse the same database path across restarts.
Users sign in again after migration. Superadmins manage accounts in **Settings → Users**.

The browser receives AI and backtest progress over WebSocket. Reopening the
backtest page restores the result selected in that browser. Behind a proxy,
forward the WebSocket upgrade for `/_dash-ws-callback` along with Dash's HTTP
routes.

## Built-in AI analysis

Configure your model provider in [`conf/llm_config.yaml`](openquantlab/finance/conf/llm_config.yaml) and set the environment variable referenced by its `api_key_env` before starting the service. Web research depends on the provider's enabled tools. Interactive analysis uses the Dash Superadmin role.

| Feature | Use it to |
| --- | --- |
| **AI Analysis** | Research recent filings, valuation, catalysts, and risks for the selected stock. |
| **Custom Query** | Ask about current holdings, a selected stock, or its industry. Use a preset or ask your own question about local data and available web evidence. |
| **Market Report** | Review a scheduled report for the dynamic portfolio, combining local quantitative scores with source-backed fundamental research. |

Prompts and presets live in [`conf/prompts/`](openquantlab/finance/conf/prompts/). Set `dash.show_full_process` in the LLM configuration to choose between a compact progress display and detailed model activity.

## MCP service

OpenQuantLab MCP exposes Dash data and workflows to compatible agents over **Streamable HTTP**.

- **Ordinary user** can query portfolio data, open interactive charts, read settings, and submit and inspect their own backtests.
- **Superadmin** can also run AI Analysis and Custom Query, save online strategy settings, and preview or trigger existing scheduled jobs.

Follow the [MCP deployment guide](openquantlab/finance/mcp_service/README.md) to install the service on a server that already runs Dash. Configure your agent with the deployed HTTPS `/mcp` URL and a role-specific Bearer token. Dash sign-in and MCP credentials are managed separately.

Example request: “Use OpenQuantLab to show the A-share main portfolio's holdings count and cumulative return chart.”

## Repository layout

| Path under `openquantlab/finance/` | Contents |
| --- | --- |
| [`dashreport/`](openquantlab/finance/dashreport/) | Dash pages, chart builders, and backtest tasks |
| [`backtraderref/`](openquantlab/finance/backtraderref/) | Backtrader strategy components |
| [`cncrawler/`](openquantlab/finance/cncrawler/) and [`uscrawler/`](openquantlab/finance/uscrawler/) | Market-data collection |
| [`utility/`](openquantlab/finance/utility/) and [`conf/`](openquantlab/finance/conf/) | Data processing, market reports, and configuration |
| [`mcp_service/`](openquantlab/finance/mcp_service/) | MCP tools, authentication, and deployment scripts |

## 简体中文

OpenQuantLab 是面向 **A 股和美股**的量化投研工具。Dash 提供主策略、动态策略、股票回测和参数设置页面。回测支持查看累计收益、回撤、年度指标及 K 线买卖点。

- **内置 AI 分析**：用 AI Analysis 研究选中的股票，用 Custom Query 分析持仓、个股或行业，也可以查看动态组合的每日研判报告。交互式分析需要 Dash 超级管理员权限和已配置的 LLM 服务。
- **MCP 服务**：兼容的 Agent 可以直接访问持仓和交互图表、运行回测。使用 Superadmin 令牌时，还可以执行 AI 分析、保存线上参数及手动触发已有定时任务。

本地运行见 [Quick start](#quick-start)，服务器安装和客户端配置见 [MCP 部署指南](openquantlab/finance/mcp_service/README.md)。

---

Issues and pull requests are welcome. OpenQuantLab is for research and education. Backtest results do not guarantee future performance.

欢迎提交 Issue 或 Pull Request。本项目仅供研究和学习使用，历史回测结果不代表未来表现。
