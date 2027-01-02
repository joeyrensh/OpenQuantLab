"""Regression tests for the batched mobile-chat restore endpoint (/conversation/data).

The endpoint rebuilds one restored round's tables/charts inside a single MCP session so a page
refresh costs one request + one connection per visible round instead of one per item. These tests
pin the three properties that matter: session reuse, index-aligned results, and per-item failure
isolation (a stale reference must not sink the whole round).
"""

from contextlib import asynccontextmanager
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from finance.dashreport import chat, gateway

ORIGIN = {"Origin": "https://fixture.test"}
URL = chat.PREFIX + "/conversation/data"
RUN = "b" * 32

CHART_DATA = {"title": "Annual return", "kind": "annual_return", "view_url": "/v/chart.png"}
TABLE_DATA = {"view": "us", "table": "detail", "total": 2, "offset": 0, "next_offset": None,
              "as_of": "2026-12-14", "rows": [{"SYMBOL": "NVDA"}, {"SYMBOL": "AAPL"}]}


class RestoreDataTest(TestCase):
    def setUp(self):
        self.connects = 0
        self.calls = []

        @asynccontextmanager
        async def connect(role, account=None):
            self.connects += 1
            yield object()

        async def call(_session, name, arguments=None, **kwargs):
            self.calls.append((name, dict(arguments or {})))
            return dict(CHART_DATA) if name == "get_chart" else dict(TABLE_DATA)

        self.enterContext(patch.object(gateway, "connect_mcp", connect))
        self.enterContext(patch.object(gateway, "call_tool", call))
        app = FastAPI()
        chat.register_mobile_chat(app, lambda: {"role": "admin", "sid": "s", "user_id": "u"})
        self.client = self.enterContext(TestClient(app, base_url="https://fixture.test"))

    def post(self, items, **kwargs):
        kwargs.setdefault("headers", ORIGIN)
        return self.client.post(URL, json={"items": items}, **kwargs)

    def test_single_session_aligned_results(self):
        items = [
            {"type": "chart", "view": "us", "kind": "annual_return", "theme": "light"},
            {"type": "table", "tool": "query_table", "args": {"view": "us", "table": "detail"}},
        ]
        reply = self.post(items)
        self.assertEqual(reply.status_code, 200, reply.text)
        results = reply.json()["results"]
        self.assertEqual([item["index"] for item in results], [0, 1])
        self.assertTrue(all(item["ok"] for item in results), results)
        self.assertEqual(results[0]["tool"], "get_chart")
        self.assertEqual(results[0]["data"], CHART_DATA)
        self.assertEqual(results[1]["data"], TABLE_DATA)
        # The whole point of the batch endpoint: one MCP connection reused for every item.
        self.assertEqual(self.connects, 1)
        self.assertEqual([name for name, _ in self.calls], ["get_chart", "query_table"])

    def test_items_run_concurrently_and_results_keep_input_order(self):
        import asyncio

        active = 0
        maximum = 0

        async def call(_session, name, arguments=None, **kwargs):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep((4 - arguments["offset"]) * 0.005)
            active -= 1
            return {"offset": arguments["offset"]}

        self.enterContext(patch.object(gateway, "call_tool", call))
        items = [
            {"type": "table", "tool": "query_table",
             "args": {"view": "us", "table": "detail", "offset": index}}
            for index in range(5)
        ]

        reply = self.post(items)

        self.assertEqual(reply.status_code, 200, reply.text)
        results = reply.json()["results"]
        self.assertEqual([item["index"] for item in results], list(range(5)))
        self.assertEqual([item["data"]["offset"] for item in results], list(range(5)))
        self.assertGreater(maximum, 1)
        self.assertLessEqual(maximum, gateway.RESTORE_ITEM_CONCURRENCY)
        self.assertEqual(self.connects, 1)

    def test_per_item_isolation(self):
        items = [
            {"type": "chart", "view": "us", "kind": "annual_return"},
            {"type": "table", "tool": "bogus_tool", "args": {}},
            {"type": "chart", "view": "backtest", "kind": "pnl_trend"},  # run_id missing -> guarded
            {"type": "nonsense"},
        ]
        reply = self.post(items)
        self.assertEqual(reply.status_code, 200, reply.text)
        results = reply.json()["results"]
        self.assertEqual([item["index"] for item in results], [0, 1, 2, 3])
        self.assertTrue(results[0]["ok"])
        self.assertFalse(results[1]["ok"])       # invalid table reference
        self.assertFalse(results[2]["ok"])       # backtest chart without a run_id
        self.assertFalse(results[3]["ok"])       # unknown item type
        self.assertEqual(self.connects, 1)       # still one session even with failures

    def test_empty_round(self):
        reply = self.post([])
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json(), {"results": []})
        self.assertEqual(self.connects, 1)

    # --- nested args + every table shape in one round ------------------------
    def test_mixed_round_preserves_nested_strategy_query(self):
        strategy = {"type": "table", "tool": "query_strategy_data", "args": {
            "query": {"view": "us", "steps": [{"op": "table", "table": "detail", "view": None}]},
            "offset": 0, "limit": 6}}
        industry = {"type": "table", "tool": "get_industry_constituents",
                    "args": {"market": "cn", "source": "local", "code": "SW1", "offset": 0, "limit": 10}}
        search = {"type": "table", "tool": "search_instruments",
                  "args": {"market": "cn", "query": "NVDA", "offset": 0, "limit": 10}}
        chart = {"type": "chart", "view": "us", "kind": "heatmap", "theme": "dark"}
        reply = self.post([strategy, industry, search, chart])
        self.assertEqual(reply.status_code, 200, reply.text)
        results = reply.json()["results"]
        self.assertTrue(all(item["ok"] for item in results), results)
        self.assertEqual(self.connects, 1)       # 4 items -> still a single MCP session
        self.assertEqual([name for name, _ in self.calls],
                         ["query_strategy_data", "get_industry_constituents",
                          "search_instruments", "get_chart"])
        # The nested query.steps pipeline must reach the tool verbatim (never flattened).
        self.assertEqual(dict(self.calls[0][1])["query"]["steps"][0]["op"], "table")
        self.assertEqual(self.calls[0][1]["limit"], 6)
        self.assertEqual(self.calls[2][1]["kind"], "any")   # search default preserved
        self.assertEqual(self.calls[3][1]["theme"], "dark")  # chart theme propagated

    # --- backtest run-id ownership guard -------------------------------------
    def test_backtest_chart_rejects_unowned_run(self):
        # With an empty account state the run-id does not belong to this session, so the
        # ownership guard inside tracked_job must reject it BEFORE any data tool is called.
        items = [{"type": "chart", "view": "backtest", "kind": "pnl_trend", "run_id": RUN}]
        results = self.post(items).json()["results"]
        self.assertFalse(results[0]["ok"])        # foreign/unknown backtest -> refused
        self.assertEqual(self.calls, [])          # guard fired before touching MCP data tools

    # --- request-level guards -------------------------------------------------
    def test_oversize_batch_rejected(self):
        items = [{"type": "table", "tool": "query_table", "args": {"view": "us"}} for _ in range(25)]
        self.assertEqual(self.post(items).status_code, 422)
        self.assertEqual(self.connects, 0)        # rejected before opening any session

    def test_missing_origin_rejected(self):
        self.assertEqual(self.client.post(URL, json={"items": []}).status_code, 403)

