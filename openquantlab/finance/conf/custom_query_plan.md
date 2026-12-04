Turn the user's custom stock-analysis question into a small, safe local-data query plan.

Active page data scope:
[[page_context]]

User question:
[[query]]

Return exactly one JSON object and no markdown or explanation, using this shape:
{"scope":"holdings|industries|none","window_type":"sessions|calendar_days|year_to_date|since_open_date","window_value":10}

Add `top_n` only when the user explicitly specifies a result count, for example `top 3`, `前3只`, or `前五名`:
{"scope":"holdings","window_type":"sessions","window_value":10,"top_n":3}

Rules:
- Choose `holdings` for questions about the active page's associated symbol universe or portfolio positions. On the Backtest page, use the completed run's selected symbol list and matching backtest logs.
- Choose `industries` for industry/sector performance, holdings by industry, or strongest industry constituents.
- Keep industry-rank questions in `industries` scope, including the built-in `2 x short_term_window` rank; the local context maps the active page's holdings or Backtest universe to the same-market main-strategy rank, separately from K-line and PNL rankings.
- Choose `none` only when local holdings and price history cannot help answer the question.
- Use any positive integer for `window_value`, up to 5000 trading sessions or 3650 calendar days. Do not round a requested window to a fixed preset.
- Use `window_type: "sessions"` for a stated number of trading sessions. Follow the canonical rolling-year session count provided in local context; a rolling six months is about half that count.
- Use `window_type: "calendar_days"` for a stated calendar-day period or month; map one month to 30 days and three months to 90 days.
- Use `window_type: "year_to_date"` for year-to-date / this year. The app supplies the year boundary from the active page's local market cutoff date (the completed run date on Backtest).
- Use `window_type: "since_open_date"` for holding-period questions such as since purchase/opening. This is valid only with `scope: "holdings"`; the app reads each symbol's OPEN DATE.
- Use 1 session for yesterday/the latest trading session. For a day count without an explicit trading-session qualifier, use calendar days.
- Do not include `top_n` by default. Include it only for an explicit count in the user question; otherwise the local query must provide all matching holdings or industries to the analysis.
- If included, `top_n` must be an integer from 1 to 10. Do not infer a count from broad requests such as “analyze my holdings” or “find the strongest industry.”
- Do not include symbols, SQL, Python, file names, paths, API instructions, or additional keys.
