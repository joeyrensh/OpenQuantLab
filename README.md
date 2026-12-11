# OpenQuantLab

Quantitative research, stock backtesting, and portfolio analytics for **China A-shares and US equities**. Explore strategy results in Plotly Dash, use the browser-based Strategy Assistant, or connect an external agent through MCP.

[Features](#features) · [Quick start](#quick-start) · [Built-in AI analysis](#built-in-ai-analysis) · [Strategy Assistant](#strategy-assistant) · [MCP service](#mcp-service) · [简体中文](#简体中文)

![OpenQuantLab dashboard showing portfolio metrics and strategy charts](screenshots/dashboard-dark.png)

## Features

| Area | What you can do |
| --- | --- |
| **Strategy dashboards** | Explore A-share and US main and dynamic portfolios, holdings, industry strength, and trading activity. |
| **Backtesting** | Select a market, stocks, and an end date. Review cumulative returns, drawdowns, annual metrics, and buy/sell markers on candlestick charts. |
| **Strategy Assistant** | Ask about portfolios, view charts, run backtests, and follow task progress in a browser chat. |
| **Strategy settings** | Configure scoring weights, stock filters, grouping, indicator periods, and scheduled jobs. |
| **Data workflows** | Collect and update local market data and run the A-share and US strategy workflows on a schedule. |

<details>
<summary>Backtest, AI analysis, and settings screenshots</summary>

| Backtest | AI analysis | Settings |
| --- | --- | --- |
| [Light](screenshots/backtest-light.png) · [Dark](screenshots/backtest-dark.png) | [Light](screenshots/summary-light.png) · [Dark](screenshots/summary-dark.png) | [Light](screenshots/settings-light.png) · [Dark](screenshots/settings-dark.png) |

</details>

## Quick start

Use a Python 3.13 environment. Run the commands from a shell with Git available.

```bash
git clone https://github.com/joeyrensh/pub_finance.git
cd pub_finance/openquantlab
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r finance/requirements.txt
```

1. Configure a Dash login in `finance/dashreport/login.ini`. The `[credentials]` section is for ordinary users and `[superadmin]` is for operators. Use Werkzeug password hashes for your own accounts.
2. Populate the local datasets for the markets you want to use. The update entry points are [`cnstock_main.py`](cnstock_main.py) and [`usstock_main.py`](usstock_main.py). Batch workflows may also require Java for Spark and market-data configuration.
3. Run `python -m finance.dashreport.backtest_app` and open [the local A-share dashboard](http://127.0.0.1:8050/dash-financial-report/a-share).

### Serving Dash

The dashboard runs on FastAPI and Uvicorn. The production command
`python -m finance.dashreport.dash_wsgi` still binds port 80. Dash sends server
callbacks over WebSocket. The login form uses HTTP to set the signed session
cookie. Existing Flask login cookies expire at the cutover, so users sign in again.
Set `OPENQUANT_DASH_SECRET_KEY` to a stable private value if sessions should
survive ASGI service restarts.

The browser receives AI and backtest progress over WebSocket. Reopening the
backtest page restores the result selected in that browser. Behind a proxy,
forward the WebSocket upgrade for `/_dash-ws-callback` along with Dash's HTTP
routes.

## Built-in AI analysis

Configure your model provider in [`conf/llm_config.yaml`](conf/llm_config.yaml) and set the environment variable referenced by its `api_key_env` before starting the service. Web research depends on the provider's enabled tools. Interactive analysis uses the Dash Superadmin role.

| Feature | Use it to |
| --- | --- |
| **AI Analysis** | Research recent filings, valuation, catalysts, and risks for the selected stock. |
| **Custom Query** | Ask about current holdings, a selected stock, or its industry. Use a preset or ask your own question about local data and available web evidence. |
| **Market Report** | Review a scheduled report for the dynamic portfolio, combining local quantitative scores with source-backed fundamental research. |

Prompts and presets live in [`conf/prompts/`](conf/prompts/). Set `dash.show_full_process` in the LLM configuration to choose between a compact progress display and detailed model activity.

## Strategy Assistant

Open `/dash-financial-report/chat` on your Dash HTTPS URL and sign in with your existing Dash account. The desktop and mobile chat follows your device's light or dark theme. The Dash server connects to MCP using server-side credentials.

| Light theme | Dark theme |
| --- | --- |
| ![Strategy Assistant sign-in in light mode](screenshots/chat-light.png) | ![Strategy Assistant sign-in in dark mode](screenshots/chat-dark.png) |

- **Member** can query strategies and holdings, view interactive charts and settings, and submit backtests after confirmation.
- **Superadmin** can also run stock AI Analysis and built-in or custom queries, save settings, change schedules, and rerun configured jobs. A schedule change updates both the active settings JSON and the matching crontab entry after confirmation.
- Long-running jobs stream progress into the chat. AI answers render incrementally as Markdown, including tables and formulas.

Try “Show the US dynamic strategy's return chart” or “Backtest SE in the US market and show the return and candlestick charts.”

Enable the chat with `OPENQUANT_MOBILE_CHAT_ENABLED=1` in the server's project `.env`. Run Dash and MCP on the same server, configure the role-specific MCP token files, and use `features.mobile_chat` in `conf/llm_config.yaml` to select the chat model. [Chat server configuration](dashreport/README.md#手机聊天)

## MCP service

OpenQuantLab MCP exposes Dash data and workflows to compatible agents over **Streamable HTTP**.

- **Ordinary user** can query portfolio data, open interactive charts, read settings, and submit and inspect their own backtests.
- **Superadmin** can also run AI Analysis and Custom Query, save online strategy settings, and preview or trigger existing scheduled jobs.

Follow the [MCP deployment guide](mcp_service/README.md) to install the service on a server that already runs Dash. Configure your agent with the deployed HTTPS `/mcp` URL and a role-specific Bearer token. Dash sign-in and MCP credentials are managed separately.

Example request: “Use OpenQuantLab to show the A-share main portfolio's holdings count and cumulative return chart.”

## Repository layout

| Path under `openquantlab/finance/` | Contents |
| --- | --- |
| [`dashreport/`](dashreport/) | Dash pages, chart builders, and backtest tasks |
| [`backtraderref/`](backtraderref/) | Backtrader strategy components |
| [`cncrawler/`](cncrawler/) and [`uscrawler/`](uscrawler/) | Market-data collection |
| [`utility/`](utility/) and [`conf/`](conf/) | Data processing, market reports, and configuration |
| [`mcp_service/`](mcp_service/) | MCP tools, authentication, and deployment scripts |

## 简体中文

OpenQuantLab 是面向 **A 股和美股**的量化投研工具。Dash 提供主策略、动态策略、股票回测和参数设置页面。回测支持查看累计收益、回撤、年度指标及 K 线买卖点。

- **内置 AI 分析**：用 AI Analysis 研究选中的股票，用 Custom Query 分析持仓、个股或行业，也可以查看动态组合的每日研判报告。交互式分析需要 Dash 超级管理员权限和已配置的 LLM 服务。
- **策略聊天**：在电脑或手机浏览器打开 `/dash-financial-report/chat`，用 Dash 账号登录。支持查询持仓和图表、运行回测和实时查看进度。超级管理员还可执行 AI 分析、保存设置和调整调度。
- **MCP 服务**：兼容的 Agent 可以直接访问持仓和交互图表、运行回测。使用 Superadmin 令牌时，还可以执行 AI 分析、保存线上参数及手动触发已有定时任务。

本地运行见 [Quick start](#quick-start)，服务器安装和客户端配置见 [MCP 部署指南](mcp_service/README.md)。

---

Issues and pull requests are welcome. OpenQuantLab is for research and education. Backtest results do not guarantee future performance.

欢迎提交 Issue 或 Pull Request。本项目仅供研究和学习使用，历史回测结果不代表未来表现。
