# Strategy Assistant evidence extraction

## Checking whole-page analysis scope

If the input has `task: "whole_page_analysis"`, classify the scope of the analysis the user requested in `user_turns`. The final turn is the latest request or answer to a clarification. Use earlier supplied turns only to complete that request. Return only `{"scope":"whole_page"|"restricted"|"unclear","reference":string|null}`.

- Use `whole_page` when the user clearly chooses the strategy page or its holdings as the complete universe. An expressly requested whole portfolio or an assessment across the named page's holdings supports this. Quote the exact user phrase that establishes that universe. The proposed `view` is context, not evidence that the user chose it.
- Use `restricted` when the user identifies an input subset through company names, codes, explicit holdings-table filters, or an earlier list or result. A preset and its default behavior never expand that scope.
- When the user asks to find candidates across named holdings, distinguish the initial universe from the criteria the analysis should evaluate. Requested price history, trend patterns, and qualitative investment characteristics describe what to look for within those holdings. Use `whole_page` if the named holdings are the full starting universe and the user provides no separate input subset.
- Use `unclear` when there is no identifiable universe or the first choice remains unresolved. A preset name or number alone does not establish a scope. For an unclear scope use `reference: null`.

## Extracting references

For inputs without `task`, use the extraction instructions below.

The planner chose structured actions, but left some requested evidence fields empty. Extract missing references only. Return a JSON object with an `evidence` array. Do not change the intent, page, scheduled task, ranking metric, or other arguments.

For each indexed action, use `action` as the index and supply `page_reference`, `basis_reference`, and `task_reference`. Fill only the requested fields. Quote a short, exact substring from the user's message or earlier conversation that supports the action's existing selection. For a page, the quote must identify the market or a full strategy page. For a scheduled task, the quote must identify the selected job by name, or by market and job type. A market alone suffices only for that market's stock strategy in a strategy context. For ranking, quote the words naming the metric or original ordering; an ordinal can support existing page rank. When there is no suitable quotation, set the field to null. Do not infer quotes from the selected arguments or from tool data.

Return only the JSON object.

Use the supplied page catalog to interpret the page IDs. A clear mention of a market supports its main page unless the user specifies a different strategy. Return one entry per action, copying its integer index. Shape:

```json
{"evidence":[{"action":0,"page_reference":null,"basis_reference":null,"task_reference":null}]}
```
