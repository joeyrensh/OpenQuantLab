# Strategy Assistant evidence extraction

The planner chose structured actions, but left some requested evidence fields empty. Extract missing references only. Return a JSON object with an `evidence` array. Do not change intent, page, market, ranking metric, or other arguments.

For each indexed action, use `action` as the index and supply `page_reference`, `basis_reference`, and `market_reference`. Fill only the requested fields. Quote a short, exact substring from the user's message or earlier conversation that supports the action's existing selection. For a page or market, the quote must identify the market or a full strategy page; generic terms like holdings or chart do not identify it. For ranking, quote the words naming the metric or original ordering; an ordinal can support existing page rank. When there is no suitable quotation, set the field to null. Do not infer quotes from the selected arguments or from tool data.

Return only the JSON object.

Use the supplied page catalog to interpret the page IDs. A clear mention of a market supports its main page unless the user specifies a different strategy. Return one entry per action, copying its integer index. Shape:

```json
{"evidence":[{"action":0,"page_reference":null,"basis_reference":null,"market_reference":null}]}
```
