Turn the user's question into a validated local-data query plan. The plan selects data by meaning; runtime retrieval must follow these plan fields, not depend on exact prompt phrases.

Active page and market:
[[page_context]]

User question:
[[query]]

Return exactly one JSON object, with no markdown or explanation. Use this shape:
{"scope":"holdings|industries|none","operation":"standard|position_pnl|dividend_yield|industry_membership_difference","strategy_sources":["active_page"],"data_sources":["holdings_snapshot"],"symbol_scope":"selected_symbol|active_universe|strategy_universe|industry_members","window_type":"sessions|calendar_days|year_to_date|since_open_date","window_value":10,"top_n":null,"include_closed_positions":false}

Allowed `strategy_sources` values are `active_page`, `main`, `dynamic`, and `backtest`. Include one or more values only when needed. `active_page` means the page's default strategy. An explicit request for another strategy overrides that default while keeping the market and selected symbol from the active page.

Allowed `data_sources` values are `holdings_snapshot`, `strategy_history`, `industry_map`, `market_history`, `corporate_actions`, `industry_rank`, and `industry_performance`.

Rules:
- Treat retrieval and calculation as separate decisions. `operation` describes how loaded fields are calculated; `data_sources` explicitly selects the files to read. The runtime reads files from the validated `data_sources`/`scope`, not because a metric label or prompt phrase appeared. Include every source required by the chosen calculation.
- Select data sources based on the facts needed to answer. Do not assume that the active page is the only available source. Main, dynamic, and backtest records can be requested from any page when the question identifies them.
- The active page determines the market and selected table symbol. `strategy_sources` determines which strategy's records to read. Resolve `main`, `dynamic`, and `backtest` to that market's corresponding files.
- `symbol_scope` determines which symbols to retrieve from the selected strategy: use `selected_symbol` only when the user explicitly asks about the selected/clicked stock. Wording such as “动态持仓列表”, “持仓列表”, “所有持仓”, or “持仓中的股票” means all symbols in the active page's holdings snapshot and must use `active_universe`, even when the page has a selected table row. Use `active_universe` when comparing another strategy against the active page/backtest list; use `strategy_universe` for strategy-wide queries. A selected table symbol is context, not an automatic filter on a request for multiple/all strategy records.
- For an industry-membership difference, set `symbol_scope` to `industry_members`; the membership file defines this symbol set.
- For a selected stock's same-industry peer comparison, request `industry_map`, `market_history`, `industry_rank`, and `holdings_snapshot`. Use the current `industry.csv` mapping to calculate adjusted K-line returns for all members over the requested window. The analysis stage applies a configured cap to web-research candidates (or the user's explicit TOP_N), so local coverage can remain complete without asking the model to research every member. An industry aggregate or its top contributors alone does not answer a peer-comparison request.
- `holdings_snapshot` means the selected main/dynamic strategy's current `data/{prefix}_stockdetail.csv`; `strategy_history` means `{prefix}_position_detail.csv` and `{prefix}_trade_logs.csv` under the market's stockinfo directory. For Backtest, use `{market}_backtest_position_logs.csv`, `{market}_backtest_position_detail.csv`, and `{market}_backtest_trade_logs.csv`.
- `industry_map` always means the market's single `industry.csv` mapping. Do not substitute stockdetail IND fields or infer historical industry membership.
- `market_history` means the market's historical daily K-lines and latest daily stock snapshot. `corporate_actions` means the market's stock-actions history file. `industry_rank` means the main-strategy category/rank data. `industry_performance` means the main-strategy contribution files `data/{market}_pd_calendar_heatmap.csv` and `data/{market}_pd_topn_industry_profit_trend.csv`; these describe strategy-held positions, not whole-market price returns.
- Choose `holdings` for questions about holdings or a strategy's symbol records, `industries` for industry/sector queries, and `none` only when no local dataset can help.
- Use `industry_membership_difference` when the user asks which members of a selected stock's industry have no matching strategy event. For “no buy/open record”, request `industry_map` and `strategy_history`; use `strategy_sources` from the question and compare industry symbols with distinct BUY-event symbols in the requested window. This operation is a local set difference; do not ask the model to invent or calculate the members.
- If the question says “strategy signal hit” rather than a BUY transaction, do not treat trade logs as signal history. State that signal-history data is needed unless such a source is explicitly available.
- Use `position_pnl` for position-PnL calculations, and independently include `holdings_snapshot` plus `strategy_history` because those files provide its inputs. Set `include_closed_positions` true when closed positions in the requested window/lifetime are part of the question. The operation defines the calculation, not an implicit file-loading trigger.
- Use `dividend_yield` for the canonical local dividend calculation, and independently include `corporate_actions` plus `market_history` because those files provide its inputs.
- Use any positive `window_value` up to 5000 trading sessions or 3650 calendar days. Do not round a requested window to a preset. Use `sessions` for trading-session windows, `calendar_days` for calendar periods, and `year_to_date` for YTD. “One month” means 30 calendar days; “yesterday” means 1 trading session.
- A rolling year uses the canonical session count provided in context. A requested session window is counted using that market's session calendar and includes the cutoff session.
- Include `top_n` only when the user explicitly asks for a count, for example `top 3`, `前3只`, or `前五名`; otherwise return all matching records.
- Do not include file paths, SQL, Python, API instructions, or unlisted source identifiers.
