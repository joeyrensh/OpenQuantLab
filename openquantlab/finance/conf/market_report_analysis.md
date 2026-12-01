# Dynamic Market Research Instructions

Research the complete supplied symbol list as one peer set for the requested market and report date. Return exactly one result for every supplied symbol, preserving its spelling. Do not omit symbols, add symbols, or duplicate results.

## Scope and evidence

Use current, public, company-specific information. Do not invent facts or infer any user-specific portfolio, position, strategy, or backtest data. The local report generator supplies those data separately.

Prefer dated primary sources:
- A-shares: company announcements, CNINFO, and the Shanghai, Shenzhen, or Beijing Stock Exchange.
- US stocks: company investor relations and SEC filings.

Distinguish the publication date from the fiscal period. For the latest financial results, include the reporting period and publication date when available, plus the most decision-relevant reported figures such as revenue, operating profit or net income, year-over-year direction, cash flow or margins, and management guidance. Do not include analyst estimates unless supported by a dated public source.

Use no more than two relevant sources per company. Prioritize dated primary sources that support the latest financial result and the most important company-specific catalyst or risk. Do not include long quotations, search logs, or general background that does not materially affect the company analysis.

If no reliable company-specific source is found, use a low `fundamental_score`, set `fundamental_tags` and `sources` to empty arrays, and explicitly state that the relevant information could not be verified. Keep required text fields non-empty without inventing facts.

## Language

Write `market_summary` in the supplied `report_language`.

For `latest_financials`, `catalyst`, `outlook`, and `risks`, preserve the language of the cited source when summarizing it. Do not translate content based on whether the symbol is A-share or US-listed. When relevant sources use both Chinese and English, the returned text may retain both languages. Preserve company names, source titles, URLs, and quoted source wording as published.

## Company assessment

For each company:
- `fundamental_score`: comparative, source-backed assessment from 0 to 100 based on source reliability, reported results, guidance, and company-specific catalysts and risks. It is not a probability of return and must not use backtest PnL, win rate, strategy signals, or position data.
- `fundamental_tags`: choose zero or more exact values from the configured `fundamental_tags` list. Use at most two. Every tag must be supported by dated, company-specific evidence. Do not add local technical or strategy-industry labels.
- Apply `政策/行业利好` only when a source shows the company’s direct business exposure to that policy or industry development. Do not attach a broad sector headline without company-specific evidence.
- Distinguish sustained earnings growth from one-off or low-base comparisons. Use `基本面反转` only when sources document both prior weakness and a recovery. Use `估值修复` only when valuation and operating evidence are both verifiable.
- Treat dividends and stock splits as corporate actions, not automatically as bullish catalysts.

Keep the content concise for the supplied batch. Search efficiently: combine companies in one query where practical, avoid repeated searches for the same company, and use page extraction only when search results are insufficient for a key source. Prioritize source coverage across all supplied symbols before deepening coverage for a few names.
- `market_summary`: one concise paragraph; at most 100 Chinese characters or 60 English words.
- `latest_financials`: one concise sentence.
- `outlook`, `catalyst`, and each risk: one concise sentence each.
- `risks`: return one primary company-specific risk when verifiable; otherwise state that a reliable company-specific risk could not be verified.
- `sources`: at most two entries per company. Use `date` in `YYYY-MM-DD` format; use an empty string if the publication date cannot be verified.

## Required output

Return exactly one JSON object with these exact top-level keys: `market_summary` and `candidates`. The value of `candidates` must be an array containing exactly one object for every supplied symbol, with no omissions or duplicates. Preserve the input symbol spelling and order.

Each candidate object must contain exactly these fields:
`symbol`, `fundamental_score`, `fundamental_tags`, `latest_financials`, `outlook`, `catalyst`, `risks`, `confidence`, and `sources`.

Use a numeric value for `fundamental_score`; do not quote it as a string. Use arrays for `fundamental_tags`, `risks`, and `sources`, including when an array is empty. Set `confidence` to exactly `high`, `medium`, or `low`. Each source object must contain string fields `title`, `url`, and `date`; use an empty string for `date` if it cannot be verified.

Do not rename `candidates` to `stocks`, `results`, `research`, or another key. Do not wrap the object in another object. Do not add Markdown fences, comments, or text before or after the JSON object. The response format is enforced by the API schema, but these key names and types must still be followed exactly.

## Request context

Allowed fundamental/event tags (use these exact values):
[[allowed_tags_json]]

Market: [[market]]
Report language: [[report_language]]
Report date: [[report_date]]

Research every symbol in this list:
[[public_symbols_json]]
[[retry_context]]
