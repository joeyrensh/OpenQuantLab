"""Regression tests for the Strategy Assistant's planning context and analysis preview."""

from contextlib import asynccontextmanager
from datetime import date
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pandas as pd

from finance.dashreport import chat, gateway, guardrails, planner
from finance.dashreport.chat_context import ConversationStore
from finance.mcp_service.operations import chart_views
from finance.utility import app_config
from finance.utility.app_config import get_positive_config_int
from finance.utility.llm_client import get_llm_feature_settings
from finance.utility.strategy_query import FilterStep, _filter


CATALOG = chart_views()
PRESET = {"value": "holdings", "label": "Holdings review", "requires_symbol": False}
QUERY = {
    "intent": "composed_query",
    "view": "us_dynamic",
    "page_reference": "美股动态",
    "steps": [{"op": "table", "table": "detail", "view": None}, {"op": "top", "n": 1}],
    "limit": 10,
}
CONVERSATION = "c" * 32
BACKTEST_RUN = "b" * 32
FILTERED_RESEARCH = "分析A股动态持仓，其中持仓收益不超过50%的股票中，是否有低估和成长价值股"
RETURN_LIMIT = {"op": "filter", "field": "PNL RATIO", "operator": "lte", "value": {"amount": 50, "unit": "percent"}}
NAMED_HOLDINGS = {"SH601808": "中海油服", "SZ300191": "潜能恒信", "SH600583": "海油工程"}


def plan(*actions, outcome="respond", reply="", **fields):
    return chat.ModelPlan.model_validate({"outcome": outcome, "reply": reply, "actions": actions, **fields})


def preset(scope=None, **fields):
    return {"intent": "analysis_preset", "view": "us_dynamic", "symbol": None,
            "preset": PRESET["value"], "preset_reference": "第一项", "number": None,
            "scope": scope, **fields}


def research(view=None):
    return {"intent": "strategy_research", "view": view, "symbol": None,
            "year_return": False, "steps": None}


class PlanGroundingTest(IsolatedAsyncioTestCase):
    async def test_chat_compatibility_surface_reexports_the_agent_layers(self):
        self.assertIs(chat.resolve_plan, planner.resolve_plan)
        self.assertIs(chat.register_mobile_chat, gateway.register_mobile_chat)
        self.assertTrue(callable(guardrails.prepare_write_preview))

    async def test_chat_gateway_exports_the_mobile_chat_assets(self):
        self.assertTrue((gateway.ASSETS / "index.html").is_file())
        self.assertIn("chat.css", {path.name for path in gateway.CHAT_ASSETS.values()})

    async def test_retention_settings_load_and_validate(self):
        self.assertEqual(get_positive_config_int("retention", "login_session_seconds", 1), 86400)
        self.assertEqual(get_positive_config_int("retention", "submission_record_seconds", 1), 86400)
        for value in (0, -1, True, 2.5):
            with self.subTest(value=value), patch.object(
                app_config, "load_app_config", return_value={"retention": {"login_session_seconds": value}},
            ), self.assertRaises(ValueError):
                get_positive_config_int("retention", "login_session_seconds", 1)

    async def test_stock_list_limit_setting_is_validated(self):
        self.assertEqual(chat.stock_list_limit({"max_stock_lists": 4}), 4)
        self.assertEqual(chat.stock_list_limit({}), chat.MAX_STOCK_LISTS)
        self.assertEqual(chat.stock_list_limit(get_llm_feature_settings("mobile_chat")), 6)
        for invalid in (0, 101, True, 2.5):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                chat.stock_list_limit({"max_stock_lists": invalid})

    async def test_conversation_retention_settings_are_validated(self):
        settings = get_llm_feature_settings("mobile_chat")
        self.assertEqual(chat.session_idle_limit(settings), 7200)
        self.assertEqual(chat.conversation_limit(settings), 256)
        self.assertEqual(chat.session_idle_limit({}), chat.SESSION_IDLE_SECONDS)
        self.assertEqual(chat.conversation_limit({}), chat.MAX_CONVERSATIONS)
        for key, validator in (
            ("session_idle_seconds", chat.session_idle_limit),
            ("max_conversations", chat.conversation_limit),
        ):
            for invalid in (0, -1, True, 2.5):
                with self.subTest(key=key, value=invalid), self.assertRaises(ValueError):
                    validator({key: invalid})

    async def test_current_catalog_dimensions_ground_a_page_without_verbatim_quote(self):
        action = {**QUERY, "page_reference": "美股动态持仓，近10个交易日开仓",
                  "steps": [QUERY["steps"][0], {"op": "recent_trade_days", "field": "OPEN DATE", "days": 10}]}
        actions = await chat.resolve_plan(
            plan(action), AsyncMock(), CATALOG, role="admin", repair_field=AsyncMock(),
            text="查询美股动态持仓，其中近10个交易日开仓的股票，进行内置分析第一项",
        )
        self.assertEqual(actions[0].arguments["query"]["view"], "us_dynamic")

    async def test_list_count_is_validated_without_quoted_language_evidence(self):
        names = list(NAMED_HOLDINGS.values())
        action = research("cn") | {
            "symbols": names, "requested_list_count": 2,
        }
        with self.assertRaisesRegex(chat.InvalidQueryPlan, "different number"):
            await chat.resolve_plan(
                plan(action), AsyncMock(), CATALOG, role="admin", repair_field=AsyncMock(),
                text="对比" + "、".join(names),
            )

        action["requested_list_count"] = 3
        actions = await chat.resolve_plan(
            plan(action), AsyncMock(), CATALOG, role="admin", repair_field=AsyncMock(),
            text="对比" + "、".join(names),
        )
        self.assertEqual(actions[0].arguments["symbols"], names)

    async def test_backtest_run_artifact_can_scope_ai_research(self):
        run = chat.BacktestRun("a" * 32, "us", ("AAPL", "NVDA"), "completed", None, 2.5)
        artifact = chat.Artifact(
            run.id, "backtest_run", run.market, "backtest", "completed backtest with 2 instruments",
            run.observed_at, {"symbols": run.symbols}, run,
        )
        actions = await chat.resolve_plan(
            plan(research("us_dynamic") | {"artifact_ref": run.id}),
            AsyncMock(), CATALOG, role="admin", repair_field=AsyncMock(),
            text="对这个回测结果中的标的做自定义分析", artifacts=[artifact],
        )
        self.assertEqual(actions[0].arguments["symbols"], ["AAPL", "NVDA"])
        self.assertEqual(actions[0].arguments["view"], "us_dynamic")

    def test_planner_receives_runtime_mcp_descriptions_and_schemas(self):
        tool = {
            "name": "runtime_specific_lookup",
            "description": "Find a verified instrument by its market and name.",
            "schema": {"type": "object", "properties": {"market": {"enum": ["cn", "us"]}}},
        }
        with patch.object(planner, "request_plan", return_value=plan(reply="Ready")) as request:
            result = chat.build_plan(
                "Look up a stock", [], [tool], [], [], {}, [], CATALOG, "cn", settings={},
            )

        context = json.loads(request.call_args.args[1].rsplit("\n", 1)[-1])
        self.assertEqual(context["tools"], [tool])
        self.assertEqual(result.reply, "Ready")
        allowed = request.call_args.kwargs["schema"]["$defs"]["Action"]["properties"]["name"]["enum"]
        self.assertIn(tool["name"], allowed)

    def test_observation_projection_marks_dropped_columns(self):
        row = {f"field_{index}": index for index in range(28)}
        observation = chat.planner_observation({"tool": "query_strategy_data", "data": {"rows": [row]}})
        self.assertTrue(observation["truncated"])

    async def test_market_reference_cannot_name_the_opposite_page(self):
        action = {"intent": "strategy_charts", "view": "us", "page_reference": "A股主策略",
                  "selection": "selected", "chart_ids": ["annual_return"], "industries": None,
                  "days": None, "include_figure": None}
        with self.assertRaises(chat.ClarificationNeeded):
            await chat.resolve_plan(plan(action), AsyncMock(), CATALOG, role="admin",
                                    text="请展示A股主策略收益图", repair_field=AsyncMock())

    async def test_rank_reference_cannot_name_another_metric(self):
        action = {"intent": "industry_rank", "view": "cn", "page_reference": "A股主策略",
                  "basis": "profit", "basis_reference": "胜率", "direction": "desc",
                  "top": 1, "members": None, "limit": 10}
        with self.assertRaises(chat.ClarificationNeeded):
            await chat.resolve_plan(plan(action), AsyncMock(), CATALOG, role="admin",
                                    text="A股主策略行业按胜率排名，取第一", repair_field=AsyncMock())

    async def test_max_drawdown_filters_keep_signed_threshold_semantics(self):
        cases = (
            ("A股主策略 ETF 持仓中最大回撤小于 -5%", "lt"),
            ("A股主策略 ETF 持仓中回撤幅度不超过 5%", "gte"),
        )
        for text, operator in cases:
            with self.subTest(text=text):
                action = {
                    "intent": "composed_query",
                    "view": "cn",
                    "page_reference": "A股主策略",
                    "steps": [
                        {"op": "table", "table": "cn_etf", "view": None},
                        {
                            "op": "filter",
                            "field": "MAX DD",
                            "operator": operator,
                            "value": {"amount": -5, "unit": "percent"},
                        },
                    ],
                    "limit": 10,
                }
                calls = await chat.resolve_plan(
                    plan(action), AsyncMock(), CATALOG, role="admin", text=text,
                    repair_field=AsyncMock(),
                )

                query = calls[0].arguments["query"]
                self.assertEqual(query["steps"][1]["operator"], operator)
                self.assertEqual(query["steps"][1]["value"], -0.05)

    async def test_sortino_filters_require_and_preserve_unitless_ratio_values(self):
        action = {
            "intent": "composed_query",
            "view": "us_dynamic",
            "page_reference": "美股动态持仓",
            "steps": [
                {"op": "table", "table": "detail", "view": None},
                {
                    "op": "filter",
                    "field": "SORTINO RATIO",
                    "operator": "gt",
                    "value": {"amount": -1.5, "unit": "ratio"},
                },
            ],
            "limit": 10,
        }
        calls = await chat.resolve_plan(
            plan(action), AsyncMock(), CATALOG, role="admin",
            text="筛选美股动态持仓中 Sortino Ratio 大于 -1.5",
            repair_field=AsyncMock(),
        )
        self.assertEqual(calls[0].arguments["query"]["steps"][1]["value"], -1.5)

        action["steps"][1]["value"] = {"amount": 1.5, "unit": "percent"}
        with self.assertRaisesRegex(planner.InvalidRatioFilter, "SORTINO RATIO"):
            await chat.resolve_plan(
                plan(action), AsyncMock(), CATALOG, role="admin",
                text="筛选美股动态持仓中 Sortino Ratio 大于 1.5%",
                repair_field=AsyncMock(),
            )

        summary = planner.analysis_scope_summary(
            chat.StrategyQuery.model_validate(calls[0].arguments["query"]),
            {},
            chinese=False,
        )
        self.assertIn("SORTINO RATIO > -1.5", summary)
        self.assertNotIn("%", summary)

    def test_signed_max_drawdown_filters_select_different_sides_of_the_threshold(self):
        frame = pd.DataFrame({
            "SYMBOL": ["ETF1", "ETF2", "ETF3"],
            "MAX DD": [-0.01, -0.05, -0.08],
        })
        cases = (
            ("lt", ["ETF3"]),
            ("gte", ["ETF1", "ETF2"]),
        )
        for operator, expected in cases:
            with self.subTest(operator=operator):
                filtered = _filter(
                    frame,
                    FilterStep(op="filter", field="MAX DD", operator=operator, value=-0.05),
                    -0.05,
                )
                self.assertEqual(filtered["SYMBOL"].tolist(), expected)

    def test_whole_page_scope_review_needs_a_verbatim_reference(self):
        turns = ("对上述列表执行第一项分析",)
        evidence = chat.WholePageEvidence(scope="whole_page", reference="整页持仓")
        with patch.object(planner, "request_plan", return_value=evidence):
            self.assertFalse(chat.whole_page_requested(turns, "cn", {}))


class ConversationContextTest(TestCase):
    def setUp(self):
        self.planner = AsyncMock()
        self.writes = []
        self.query_calls = []
        self.conversations = chat.ConversationStore()
        self.matched_symbol = "NVDA"
        self.search_data = {name: [{"SYMBOL": code, "NAME": name}] for code, name in NAMED_HOLDINGS.items()}
        self.industry = {"code": "SW1", "name": "半导体", "parent": None, "level": 1}
        self.industry_catalog = {
            "market": "cn", "source": "local", "classification": "SW2021",
            "as_of": "2026-12-15", "source_url": None, "industries": [self.industry],
        }
        self.industry_rows = [
            {"SYMBOL": "SH600519", "NAME": "贵州茅台"},
            {"SYMBOL": "SH600036", "NAME": "招商银行"},
            {"SYMBOL": "SZ000858", "NAME": "五粮液"},
        ]
        self.presets = [PRESET, {"value": "risk_review", "label": "Risk review", "requires_symbol": False}]
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"OPENQUANT_DASH_AUTH_DB": str(Path(root) / "accounts.sqlite3")}))
        tools = [
            SimpleNamespace(name=name, description="", input_schema={})
            for name in ("list_views", "list_analysis_presets", "query_strategy_data", "query_table", "search_instruments",
                         "list_industries", "get_industry_constituents", "get_backtest",
                         "submit_analysis", "submit_backtest")
        ]
        session = SimpleNamespace(list_tools=AsyncMock(return_value=SimpleNamespace(tools=tools)))

        @asynccontextmanager
        async def connect(role):
            yield session

        async def call(_session, name, arguments=None, **kwargs):
            if name == "list_views":
                return CATALOG
            if name == "list_analysis_presets":
                return {"presets": self.presets}
            if name == "list_industries":
                return self.industry_catalog
            if name == "get_industry_constituents":
                return {
                    "market": arguments["market"], "source": arguments["source"],
                    "classification": self.industry_catalog["classification"],
                    "industry": self.industry, "as_of": "2026-12-15", "source_url": None,
                    "complete": True, "total": len(self.industry_rows), "offset": 0,
                    "next_offset": None, "rows": self.industry_rows,
                }
            if name == "query_strategy_data":
                query = arguments["query"]
                self.query_calls.append(query)
                if hasattr(self, "query_result_rows"):
                    rows = self.query_result_rows
                    offset = arguments.get("offset", 0)
                    limit = arguments.get("limit", 10)
                    table = query["steps"][0]["table"]
                    return {"view": query["view"], "table": table, "total": len(rows),
                            "offset": offset, "next_offset": offset + limit if offset + limit < len(rows) else None,
                            "as_of": "2026-12-14", "rows": rows[offset:offset + limit]}
                if getattr(self, "unfiltered_holdings", None) and query["steps"] == [
                    {"op": "table", "table": "detail", "view": None},
                ]:
                    return {"view": query["view"], "table": "detail", "total": len(self.unfiltered_holdings),
                            "offset": 0, "next_offset": None, "as_of": "2026-12-14",
                            "rows": self.unfiltered_holdings}
                return {"view": arguments["query"]["view"], "table": "detail", "total": 1,
                        "offset": 0, "next_offset": None, "as_of": "2026-12-14",
                        "rows": [{"SYMBOL": self.matched_symbol}]}
            if name == "query_table":
                return {"view": arguments["view"], "table": arguments["table"], "total": 3,
                        "offset": arguments.get("offset", 0), "next_offset": None, "as_of": "2026-12-14",
                        "rows": [{"SYMBOL": self.matched_symbol}]}
            if name == "search_instruments":
                term = arguments["query"]
                rows = self.search_data.get(term, [])
                return {"market": arguments["market"], "query": term, "kind": "any",
                        "as_of": "2026-12-15", "total": len(rows), "offset": 0, "next_offset": None, "rows": rows}
            if name == "get_backtest" and arguments["run_id"] == BACKTEST_RUN:
                return {"run_id": BACKTEST_RUN, "status": "done", "market": "us", "symbols": ["INTC"]}
            self.writes.append((name, arguments))
            self.fail(f"No tool may write while preparing a confirmation: {name}")

        self.enterContext(patch.object(gateway, "connect_mcp", connect))
        self.enterContext(patch.object(gateway, "call_tool", call))
        self.enterContext(patch.object(gateway, "get_llm_settings", return_value={"max_iterations": 4}))
        self.enterContext(patch.object(gateway, "run_plan_round", self.planner))
        self.enterContext(patch.object(gateway, "ConversationStore", return_value=self.conversations))
        self.whole_page = self.enterContext(patch.object(gateway, "whole_page_requested", return_value=True))
        app = FastAPI()
        chat.register_mobile_chat(app, lambda: {"role": "admin", "sid": "isolated-session", "user_id": "fixture-user"})
        self.client = self.enterContext(TestClient(app, base_url="https://fixture.test"))

    def message(self, text, **fields):
        reply = self.client.post(chat.PREFIX + "/messages", headers={"Origin": "https://fixture.test"},
                                 json={"text": text, **fields})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(self.writes, [])
        return reply.json()

    def test_stock_context_survives_a_new_worker_store(self):
        first = ConversationStore(chat.ChatState())
        state = first.get("persistent-owner", CONVERSATION)
        query = chat.StrategyQuery(view="us_dynamic", steps=[
            {"op": "table", "table": "detail", "view": None},
        ])
        result = state.remember(query, {
            "view": "us_dynamic", "offset": 0, "total": 2, "rows": [{"SYMBOL": "NVDA"}],
        })
        state.listed_group_ids = (result.id,)
        state.instrument_set = chat.InstrumentSet("us", ("Software",), ("NVDA", "MSFT"))
        run = state.remember_backtest_run({
            "run_id": BACKTEST_RUN, "market": "us",
            "symbols": ["INTC"], "status": "completed",
        })
        first.flush_current()

        second = ConversationStore(chat.ChatState())
        restored = second.get("persistent-owner", CONVERSATION)
        self.assertEqual(restored.listed_group_ids, (result.id,))
        self.assertEqual(restored.listed_group(1).query, query)
        self.assertEqual(restored.instrument_set.symbols, ("NVDA", "MSFT"))
        self.assertEqual(restored.artifact(run.id).kind, "backtest_run")
        self.assertEqual(restored.artifact(run.id).meta["symbols"], ("INTC",))
        second.flush_current()

        other_tab = second.get("persistent-owner", "d" * 32)
        self.assertEqual(other_tab.instrument_groups(), [])
        second.flush_current()

    def test_context_retains_at_most_six_distinct_stock_lists(self):
        state = self.conversations.get("list-owner", CONVERSATION)
        lists = [
            chat.InstrumentSet("us", (f"List {index}",), (f"SYM{index}",))
            for index in range(7)
        ]
        for item in lists:
            state.remember_instrument_set(item)

        groups = state.instrument_groups()
        self.assertEqual(len(groups), 6)
        self.assertNotIn(lists[0].id, {group.id for group in groups})

    def test_artifact_view_replaces_identical_query_and_instrument_lists(self):
        state = self.conversations.get("artifact-owner", CONVERSATION)
        query = chat.StrategyQuery(view="us_dynamic", steps=[
            {"op": "table", "table": "detail", "view": None},
        ])
        first = state.remember(query, {
            "view": "us_dynamic", "offset": 0, "total": 1, "rows": [{"SYMBOL": "NVDA"}],
        })
        state.listed_group_ids = (first.id,)
        second = state.remember(query, {
            "view": "us_dynamic", "offset": 0, "total": 1, "rows": [{"SYMBOL": "NVDA"}],
        })
        self.assertEqual(second.id, first.id)
        self.assertEqual(len(state.instrument_groups()), 1)
        self.assertEqual(state.listed_group_ids, (first.id,))
        self.assertEqual(state.artifact(second.id).kind, "query_result")
        self.assertEqual(state.artifact(second.id).meta["sample_symbols"], ("NVDA",))

        old_set = chat.InstrumentSet("us", ("NVIDIA",), ("NVDA",))
        state.remember_instrument_set(old_set)
        latest_set = chat.InstrumentSet("us", ("NVIDIA Corp.",), ("NVDA",))
        state.remember_instrument_set(latest_set)
        self.assertEqual(state.instrument_set.id, old_set.id)
        self.assertEqual(state.instrument_set.terms, ("NVIDIA Corp.",))
        self.assertEqual(
            [item.id for item in state.instrument_groups()],
            [old_set.id, second.id],
        )
        self.assertEqual(state.artifact(old_set.id).kind, "instrument_set")

    def test_backtest_runs_are_bounded_artifacts_not_stock_list_groups(self):
        state = self.conversations.get("backtest-artifact-owner", CONVERSATION)
        runs = []
        for index in range(7):
            run = state.remember_backtest_run({
                "run_id": f"{index + 1:032x}", "market": "us",
                "symbols": [f"SYM{index}"], "status": "completed",
            })
            runs.append(run)

        artifacts = [item for item in state.artifacts() if item.kind == "backtest_run"]
        self.assertEqual(len(artifacts), chat.MAX_BACKTEST_RUNS)
        self.assertNotIn(runs[0].id, {item.id for item in artifacts})
        self.assertEqual(state.instrument_groups(), [])
        self.assertEqual(state.artifact(runs[-1].id).reference.symbols, ("SYM6",))

    def test_stock_list_limit_is_shared_by_query_results_and_instrument_sets(self):
        state = self.conversations.get("mixed-list-owner", CONVERSATION)
        query = chat.StrategyQuery(view="us_dynamic", steps=[
            {"op": "table", "table": "detail", "view": None},
        ])
        results = [
            state.remember(query, {
                "view": "us_dynamic", "offset": 0, "total": 1, "rows": [{"SYMBOL": f"AAPL{index}"}],
            })
            for index in range(3)
        ]
        sets = [chat.InstrumentSet("us", (f"Named {index}",), (f"NVDA{index}",)) for index in range(4)]
        for item in sets:
            state.remember_instrument_set(item)

        retained = {group.id for group in state.instrument_groups()}
        self.assertEqual(len(retained), 6)
        self.assertNotIn(results[0].id, retained)
        self.assertTrue(all(result.id in retained for result in results[1:]))
        self.assertTrue(all(item.id in retained for item in sets))

    def test_configured_stock_list_limit_applies_to_existing_context(self):
        store = ConversationStore(max_stock_lists=3)
        state = store.get("configured-owner", CONVERSATION)
        for index in range(4):
            state.remember_instrument_set(chat.InstrumentSet("us", (f"List {index}",), (f"SYM{index}",)))
        self.assertEqual(len(state.instrument_groups()), 3)

        state = store.get("configured-owner", CONVERSATION, max_stock_lists=2)
        self.assertEqual(len(state.instrument_groups()), 2)

    def test_configured_conversation_retention_limits_are_applied(self):
        store = ConversationStore()
        state = store.get("idle-owner", CONVERSATION, session_idle_seconds=1)
        instrument_set = chat.InstrumentSet("us", ("Saved list",), ("NVDA",), observed_at=0)
        state.remember_instrument_set(instrument_set)
        state.last_activity = float("inf")

        expired = store.get("idle-owner", CONVERSATION, session_idle_seconds=1)
        self.assertEqual(expired.instrument_groups(), [])

        store.get("other-owner", CONVERSATION, max_conversations=1)
        restored = store.get("idle-owner", CONVERSATION, max_conversations=1)
        self.assertEqual(restored.instrument_groups(), [])

    def test_mobile_chat_configured_limit_is_applied_and_reported_for_evicted_list(self):
        first_ref = None
        with patch.object(gateway, "get_llm_settings", return_value={
            "max_iterations": 4, "max_stock_lists": 2,
        }):
            for index in range(3):
                self.matched_symbol = f"SYM{index}"
                self.planner.return_value = plan({
                    "intent": "strategy_table", "view": "us_dynamic", "table": "detail",
                    "symbol": None, "industry": None, "limit": 10, "row_number": None,
                })
                result = self.message(
                    "查询美股动态持仓列表", conversation_id=CONVERSATION, tab_scoped=True,
                )["results"][0]
                first_ref = first_ref or result["result_ref"]

            state = self.conversations.get(
                chat.conversation_owner(self.client.get(chat.PREFIX + "/session").json()["identity"], CONVERSATION),
                CONVERSATION,
            )
            self.assertEqual(len(state.instrument_groups()), 2)
            self.planner.return_value = plan({
                "intent": "backtest", "market": None, "symbols": [], "instrument_set_ref": None,
                "result_ref": first_ref, "trade_date": None, "date_reference": None, "parameters_json": None,
            })
            response = self.message(
                "对刚才筛出的列表执行回测", conversation_id=CONVERSATION, tab_scoped=True,
            )

        self.assertTrue(response["clarification"])
        self.assertIn("最多保存2组", response["reply"])

    def test_empty_query_does_not_consume_a_stock_list_slot(self):
        state = self.conversations.get("empty-list-owner", CONVERSATION)
        query = chat.StrategyQuery(view="us_dynamic", steps=[
            {"op": "table", "table": "detail", "view": None},
        ])
        self.assertIsNone(state.remember(query, {
            "view": "us_dynamic", "offset": 0, "total": 0, "rows": [],
        }))
        self.assertEqual(state.instrument_groups(), [])

    def test_market_only_reply_retains_original_goal_without_history_index(self):
        initial = "查询动态持仓，分析是否具备低估价值股票"
        self.planner.side_effect = [
            plan(outcome="clarify", reply="请指定市场。"),
            plan(research("us_dynamic")),
        ]
        self.assertTrue(self.message(initial, conversation_id=CONVERSATION, tab_scoped=True)["clarification"])
        refreshed = self.client.get(chat.PREFIX + "/conversation", params={"conversation_id": CONVERSATION})
        self.assertEqual(refreshed.status_code, 200)
        result = self.message("美股", conversation_id=CONVERSATION, tab_scoped=True)
        prompt = result["confirmation"]["prompt"]
        self.assertIn(initial, prompt)
        self.assertIn("美股", prompt)
        self.assertEqual(result["confirmation"]["view"], "us_dynamic")

    def test_holdings_research_with_one_year_price_window_reaches_confirmation(self):
        question = "分析A股动态持仓，是否存在过去1年走势下跌，最近走势企稳的价值股"
        self.planner.return_value = plan(research("cn_dynamic") | {"year_return": True})

        card = self.message(question)["confirmation"]

        self.assertEqual(card["view"], "cn_dynamic")
        self.assertEqual(card["kind"], "custom_query")
        self.assertEqual(card["prompt"], question)
        self.assertNotIn("symbol", card)
        self.assertNotIn("year_return", card)
        self.whole_page.assert_called_once_with((question,), "cn_dynamic", {"max_iterations": 4})

    def test_invalid_research_pipeline_replans_before_asking_the_user(self):
        self.matched_symbol = "SH600519"
        action = research("cn_dynamic")
        self.planner.side_effect = [
            plan(action | {"steps": [RETURN_LIMIT]}),
            plan(action | {"steps": [QUERY["steps"][0], RETURN_LIMIT]}),
        ]
        confirmation = self.message(FILTERED_RESEARCH)["confirmation"]
        self.assertIn("Start from a strategy table", self.planner.call_args.kwargs["observations"][-1]["error"])
        self.assertEqual(confirmation["prompt"], FILTERED_RESEARCH)
        self.assertEqual(confirmation["scope_summary"], "PNL RATIO ≤ 50%")
        self.assertEqual(confirmation["local_data_count"], 1)

    def test_repeating_the_original_question_does_not_duplicate_the_custom_query(self):
        self.matched_symbol = "SH600519"
        self.planner.return_value = plan(outcome="clarify", reply="请确认筛选范围。")
        self.assertTrue(self.message(FILTERED_RESEARCH)["clarification"])

        async def complete_request(_emit, _round, *args, **kwargs):
            action = research("cn_dynamic") | {"steps": [QUERY["steps"][0], RETURN_LIMIT]}
            return plan(action, clarification_id=kwargs["pending_clarification"]["id"])

        self.planner.side_effect = complete_request
        confirmation = self.message(FILTERED_RESEARCH)["confirmation"]
        self.assertEqual(confirmation["prompt"], FILTERED_RESEARCH)
        self.assertEqual(confirmation["scope_summary"], "PNL RATIO ≤ 50%")

    def test_research_after_a_read_keeps_its_scope_without_selecting_a_preset(self):
        self.matched_symbol = "SH600519"
        query = QUERY | {"view": "cn_dynamic", "page_reference": "A股动态",
                         "steps": [QUERY["steps"][0], RETURN_LIMIT]}

        async def plan_from_context(_emit, round_number, *args, **kwargs):
            if round_number == 1:
                return plan(query, outcome="observe")
            reference = kwargs["filtered_results"][0]["id"]
            if round_number == 2:
                return plan(preset("result_ref", result_ref=reference) | {"view": "cn_dynamic"})
            self.assertIn("verbatim user phrase", kwargs["observations"][-1]["error"])
            return plan(research("cn_dynamic") | {"result_ref": reference})

        self.planner.side_effect = plan_from_context
        confirmation = self.message(FILTERED_RESEARCH)["confirmation"]
        self.assertNotIn("preset", confirmation)
        self.assertEqual(confirmation["prompt"], FILTERED_RESEARCH)
        self.assertEqual(confirmation["scope_summary"], "PNL RATIO ≤ 50%")
        self.assertEqual(confirmation["local_data_count"], 1)

    def test_research_with_no_market_cannot_invent_a_default_market(self):
        initial = "给动态组合做个估值研判，找找有没有被低估、值得继续看的股票"
        self.planner.side_effect = [plan(
            {"intent": "strategy_research", "view": "cn_dynamic", "symbol": None,
             "year_return": False, "steps": None},
        )]
        self.assertTrue(self.message(initial)["clarification"])
        confirmation = self.message("美国股票")["confirmation"]
        self.assertEqual(confirmation["view"], "us_dynamic")
        self.assertIn(initial, confirmation["prompt"])
        self.assertIn("美国股票", confirmation["prompt"])

    def test_market_reply_cannot_switch_free_research_to_an_implicit_preset(self):
        initial = "查询动态持仓，分析是否具备低估价值股票"
        self.planner.side_effect = [
            plan(
                outcome="clarify", reply="请指定市场。",
                clarification={"missing": "market", "strategy": "dynamic", "action": preset("whole_page")},
            ),
            plan(preset("whole_page")),
            plan(research("us_dynamic")),
        ]
        self.assertTrue(self.message(initial)["clarification"])
        confirmation = self.message("美股")["confirmation"]
        self.assertNotIn("preset", confirmation)
        self.assertIn(initial, confirmation["prompt"])

    def test_explicit_preset_can_complete_pending_research_clarification(self):
        names = list(NAMED_HOLDINGS.values())
        self.planner.return_value = plan(*[
            {"intent": "instrument_search", "market": "cn", "query": name, "kind": None, "limit": None}
            for name in names
        ])
        self.message("查询" + "、".join(names) + "的A股代码",
                     conversation_id=CONVERSATION, tab_scoped=True)

        self.planner.return_value = plan(
            outcome="clarify", reply="请确认要分析的股票组和分析方式。",
            clarification={"missing": "scope", "strategy": None, "action": research()},
        )
        self.message("所以我可以对两组股票执行分析，是吗",
                     conversation_id=CONVERSATION, tab_scoped=True)

        async def select_preset(_emit, _round, *args, **kwargs):
            return plan(
                preset("instruments", number=1, instrument_set_ref=kwargs["instrument_set"]["id"])
                | {"view": "cn", "preset": None},
                clarification_id=kwargs["pending_clarification"]["id"],
            )

        self.planner.side_effect = select_preset
        planner_calls = self.planner.await_count
        with patch.object(guardrails, "resolve_analysis_list", return_value=("cn", list(NAMED_HOLDINGS))):
            result = self.message("对第2组执行内置分析第一项",
                                  conversation_id=CONVERSATION, tab_scoped=True)

        self.assertIn("confirmation", result)
        self.assertEqual(self.planner.await_count - planner_calls, 1)
        self.assertEqual(result["confirmation"]["preset"], PRESET["label"])
        self.assertEqual(result["confirmation"]["symbols"], list(NAMED_HOLDINGS))

    def test_market_alias_supplies_view_for_original_dynamic_portfolio_goal(self):
        initial = "看看动态组合里有没有估值偏低、值得研究的标的"
        self.planner.side_effect = [plan(outcome="clarify", reply="请补充市场。"), plan(research())]
        self.assertTrue(self.message(initial)["clarification"])
        confirmation = self.message("美国股票")["confirmation"]
        self.assertEqual(confirmation["view"], "us_dynamic")
        self.assertIn(initial, confirmation["prompt"])

    def test_typed_pending_action_only_needs_the_missing_market(self):
        initial = "给动态组合做个估值研判，找找有没有被低估、值得继续看的股票"
        self.planner.side_effect = [plan(
            outcome="clarify", reply="请先指定市场。",
            clarification={"missing": "market", "strategy": "dynamic", "action": research()},
        )]
        self.assertTrue(self.message(initial)["clarification"])
        confirmation = self.message("美国股票")["confirmation"]
        self.assertEqual(confirmation["view"], "us_dynamic")
        self.assertIn(initial, confirmation["prompt"])
        self.assertIn("美国股票", confirmation["prompt"])

    def test_explicit_goal_switch_unlocks_pending_analysis_to_backtest(self):
        initial = "给美股动态组合做估值研判"
        backtest = {
            "intent": "backtest",
            "market": "us",
            "symbols": ["NVDA"],
            "instrument_set_ref": None,
            "context_list_reference": False,
            "context_list_reference_quote": None,
            "list_group_number": None,
            "result_ref": None,
            "trade_date": None,
            "date_reference": None,
            "parameters_json": None,
        }
        async def switch_plan(_emit, _round, text, *args, **kwargs):
            if text == initial:
                return plan(
                    outcome="clarify",
                    reply="请确认要分析的市场。",
                    clarification={"missing": "market", "strategy": "dynamic", "action": research("us")},
                )
            return plan(backtest)

        self.planner.side_effect = switch_plan
        self.assertTrue(self.message(initial)["clarification"])
        with patch.object(chat.FileInfo, "resolve_backtest_symbols", return_value=["NVDA"]):
            result = self.message("不执行分析，只执行回测NVDA", conversation_id=CONVERSATION, tab_scoped=True)
        self.assertIn("confirmation", result)
        self.assertEqual(result["confirmation"]["tool"], "submit_backtest")
        self.assertEqual(result["confirmation"]["symbols"], ["NVDA"])

    def test_market_reply_to_read_only_screen_stays_read_only(self):
        query = {**QUERY, "page_reference": "美国股票"}
        self.planner.side_effect = [plan(outcome="clarify", reply="请先指定市场。"), plan(query)]
        self.assertTrue(self.message("列出动态组合估值最低的一只股票")["clarification"])
        result = self.message("美国股票")
        self.assertNotIn("confirmation", result)
        self.assertEqual(result["results"][0]["tool"], "query_strategy_data")

    def test_explicit_whole_page_never_inherits_a_query_observation(self):
        self.planner.side_effect = [plan(QUERY, outcome="observe"), plan(preset("whole_page"))]
        result = self.message("先查美股动态持仓第一只，然后对整页持仓执行第一项分析")
        self.assertNotIn("local_data_count", result["confirmation"])
        self.assertEqual(result["confirmation"]["scope_summary"], "预设默认范围")

    def test_unique_context_list_reference_binds_analysis_without_widening(self):
        self.planner.side_effect = [
            plan(QUERY),
            plan(preset() | {"context_list_reference": True, "context_list_reference_quote": "这些标的"}),
        ]
        self.assertEqual(self.message("查询美股动态持仓第一只")["results"][0]["data"]["total"], 1)
        result = self.message("对这些标的执行第一项分析")
        self.assertEqual(result["confirmation"]["local_data_count"], 1)
        self.assertTrue(result["confirmation"]["scope_summary"])

    def test_ambiguous_context_list_reference_asks_for_a_specific_group(self):
        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        query = chat.StrategyQuery(view="us_dynamic", steps=[
            {"op": "table", "table": "detail", "view": None},
        ])
        async def reference_list(_emit, _round, text, *args, **kwargs):
            return plan({
                "intent": "backtest", "market": None, "symbols": [], "instrument_set_ref": None,
                "context_list_reference": True, "context_list_reference_quote": text,
                "result_ref": None, "trade_date": None, "date_reference": None, "parameters_json": None,
            })

        self.planner.side_effect = reference_list
        for index, phrase in enumerate((
            "对上述执行回测", "对上面列表执行回测", "对本列表执行回测", "对此列表执行回测",
            "对上下文中列表执行回测",
        )):
            conversation_id = f"{index + 1:x}" * 32
            state = self.conversations.get(
                chat.conversation_owner(identity, conversation_id), conversation_id,
            )
            for symbol in ("AAPL", "MSFT"):
                state.remember(query, {
                    "view": "us_dynamic", "offset": 0, "total": 1, "rows": [{"SYMBOL": symbol}],
                })
            result = self.message(phrase, conversation_id=conversation_id, tab_scoped=True)

            with self.subTest(phrase=phrase):
                self.assertTrue(result["clarification"])
                self.assertIn("第 1 组", result["reply"])
                self.assertNotIn("confirmation", result)
        self.assertEqual(self.planner.await_count, 5)

    def test_evicted_context_list_reference_explains_the_six_list_limit(self):
        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        state = self.conversations.get(chat.conversation_owner(identity, CONVERSATION), CONVERSATION)
        query = chat.StrategyQuery(view="us_dynamic", steps=[
            {"op": "table", "table": "detail", "view": None},
        ])
        old = state.remember(query, {
            "view": "us_dynamic", "offset": 0, "total": 1, "rows": [{"SYMBOL": "AAPL"}],
        })
        for index in range(6):
            state.remember(query, {
                "view": "us_dynamic", "offset": 0, "total": 1,
                "rows": [{"SYMBOL": f"MSFT{index}"}],
            })

        self.planner.return_value = plan({
            "intent": "backtest", "market": None, "symbols": [], "instrument_set_ref": None,
            "result_ref": old.id, "trade_date": None, "date_reference": None, "parameters_json": None,
        })
        result = self.message("对刚才筛出的列表执行回测", conversation_id=CONVERSATION, tab_scoped=True)

        self.assertTrue(result["clarification"])
        self.assertIn("最多保存6组", result["reply"])
        self.assertIn("重新查询", result["reply"])
        self.assertNotIn("confirmation", result)

        analysis_conversation = "d" * 32
        analysis_owner = chat.conversation_owner(identity, analysis_conversation)
        analysis_state = self.conversations.get(analysis_owner, analysis_conversation)
        old_analysis_ref = analysis_state.remember(query, {
            "view": "us_dynamic", "offset": 0, "total": 1, "rows": [{"SYMBOL": "AAPL"}],
        })
        for index in range(6):
            analysis_state.remember(query, {
                "view": "us_dynamic", "offset": 0, "total": 1,
                "rows": [{"SYMBOL": f"NVDA{index}"}],
            })
        self.planner.return_value = plan(research("us_dynamic") | {"result_ref": old_analysis_ref.id})
        analysis = self.message(
            "分析刚才筛出的列表", conversation_id=analysis_conversation, tab_scoped=True,
        )

        self.assertTrue(analysis["clarification"])
        self.assertIn("最多保存6组", analysis["reply"])
        self.assertNotIn("confirmation", analysis)

    def test_filtered_result_reference_binds_the_next_confirmation(self):
        self.planner.side_effect = [plan(QUERY)]
        initial = self.message("查询美股动态持仓第一只", conversation_id=CONVERSATION, tab_scoped=True)
        result_ref = initial["results"][0]["result_ref"]
        self.planner.side_effect = [plan(preset("result_ref", result_ref=result_ref))]
        confirmation = self.message("对这组标的执行第一项分析", conversation_id=CONVERSATION, tab_scoped=True)["confirmation"]
        self.assertEqual(confirmation["local_data_count"], 1)
        self.assertTrue(confirmation["scope_summary"])

    def test_unfiltered_holdings_table_is_listed_and_analyzed_as_its_own_group(self):
        self.unfiltered_holdings = [{"SYMBOL": symbol} for symbol in ("NVDA", "MSFT", "AAPL")]
        table = {"intent": "strategy_table", "view": "us_dynamic", "table": "detail",
                 "symbol": None, "industry": None, "limit": 50, "row_number": None}
        self.planner.side_effect = [plan(table)]

        result = self.message("查询美股动态持仓列表", conversation_id=CONVERSATION, tab_scoped=True)
        result_ref = result["results"][0]["result_ref"]
        self.assertTrue(result_ref)

        self.planner.side_effect = [plan({"intent": "list_instrument_groups"})]
        listing = self.message("当前对话有哪些可分析的股票列表", conversation_id=CONVERSATION,
                               tab_scoped=True)["reply"]
        self.assertIn("第 1 组", listing)
        self.assertIn("3 只", listing)

        self.planner.side_effect = [plan(research("us_dynamic") | {"result_ref": result_ref})]
        confirmation = self.message("对第1组进行基本面分析", conversation_id=CONVERSATION,
                                    tab_scoped=True)["confirmation"]
        self.assertEqual(confirmation["view"], "us_dynamic")
        self.assertEqual(confirmation["local_data_count"], 3)

    def test_numbered_group_without_a_displayed_mapping_cannot_use_another_result(self):
        self.planner.return_value = plan(QUERY)
        result = self.message("查询美股动态持仓第一只", conversation_id=CONVERSATION, tab_scoped=True)
        previous = result["results"][0]["result_ref"]
        self.planner.return_value = plan(research("us_dynamic") | {
            "result_ref": previous, "list_group_number": 2,
        })

        response = self.message("对第2组执行自定义分析", conversation_id=CONVERSATION, tab_scoped=True)

        self.assertTrue(response["clarification"])
        self.assertNotIn("confirmation", response)

    def test_numbered_research_uses_the_group_the_user_actually_saw(self):
        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        state = self.conversations.get(chat.conversation_owner(identity, CONVERSATION), CONVERSATION)
        query = chat.StrategyQuery(view="cn_dynamic", steps=[
            {"op": "table", "table": "detail", "view": None},
            {"op": "recent_trade_days", "field": "OPEN DATE", "days": 10},
        ])
        holdings = state.remember(query, {
            "view": "cn_dynamic", "offset": 0, "total": 4, "rows": [{"SYMBOL": "SH600519"}],
        })
        stocks = {f"SH6000{i:02d}": f"测试股票{i}" for i in range(8)}
        source = {"industry": {"name": "摩托车", "code": "859999"}, "classification": "申万2021",
                  "source": "online", "source_url": None, "as_of": None}
        state.instrument_set = chat.InstrumentSet("cn", ("摩托车",), tuple(stocks), industry_source=source)
        listed_id = state.instrument_set.id
        fields = {"conversation_id": CONVERSATION, "tab_scoped": True}
        self.planner.return_value = plan({"intent": "list_instrument_groups"})
        listing = self.message("上下文中共有几组股票列表", **fields)["reply"]
        self.assertIn("第 1 组", listing)
        self.assertIn("第 1 组 摩托车成分股（8 只）", listing)
        self.assertIn("最近 10 个交易日（4 只）", listing)

        # A newer holdings result cannot change the order of the last list shown to the user.
        state.remember(query, {"view": "cn_dynamic", "offset": 0, "total": 12, "rows": [{"SYMBOL": "SH600519"}]})
        question = "对第1组执行自定义分析，结合基本面和近1年走势，选出最具成长价值或者低估值股票"
        self.planner.reset_mock()
        self.planner.return_value = plan(research("cn_dynamic") | {
            "list_group_number": 1, "year_return": True,
        })
        with patch.object(chat.FileInfo, "latest_instruments", return_value=(stocks, "20261216")):
            reply = self.client.post(chat.PREFIX + "/messages", json={"text": question, **fields}, headers={
                "Origin": "https://fixture.test", "Accept": "text/event-stream",
            })
        self.assertEqual(reply.status_code, 200)
        events = {}
        for block in reply.text.strip().split("\n\n"):
            event, payload = block.splitlines()
            events[event] = json.loads(payload.removeprefix("data: "))
        self.assertIn("第 1 组 摩托车成分股（8 只）", events["event: planning_summary"]["text"])
        self.assertEqual(self.writes, [])
        card = events["event: result"]["confirmation"]
        self.assertEqual(card["symbols"], list(stocks))
        self.assertEqual(card["symbol_count"], 8)
        self.assertEqual(card["industry_source"], source)
        self.assertEqual(card["prompt"], question)
        self.assertTrue(card["year_return"])
        self.planner.assert_awaited_once()
        self.assertEqual(self.planner.call_args.kwargs["listed_group_ids"], (listed_id, holdings.id))

        # A newer list does not replace a previously displayed list.
        state.remember_instrument_set(chat.InstrumentSet("cn", ("其他行业",), tuple(stocks)))
        with patch.object(chat.FileInfo, "latest_instruments", return_value=(stocks, "20261216")):
            still_selected = self.message(question, **fields)
        self.assertIn("confirmation", still_selected, still_selected)
        self.assertEqual(still_selected["confirmation"]["symbols"], list(stocks))

    def test_instrument_from_a_query_can_be_used_after_refresh(self):
        self.planner.side_effect = [plan(QUERY)]
        original = self.message("查询美股动态持仓第一只", conversation_id=CONVERSATION, tab_scoped=True)
        lookup = original["instrument_lookup"]
        self.assertEqual(lookup, {"market": "us", "symbol": "NVDA"})
        self.planner.side_effect = [plan(research("us_dynamic") | {"symbol": {"source": "last_lookup"}})]
        with patch.object(chat.FileInfo, "resolve_analysis_instrument", return_value=("us", "NVDA")):
            result = self.message("分析这只股票的基本面", conversation_id=CONVERSATION, tab_scoped=True,
                                  last_instrument=lookup)
        self.assertEqual(result["confirmation"]["symbol"], "NVDA")

    def test_analysis_can_propose_an_observed_symbol_from_a_multi_row_result(self):
        self.query_result_rows = [
            {"SYMBOL": "NVDA"}, {"SYMBOL": "MSFT"}, {"SYMBOL": "PAYP"}, {"SYMBOL": "AAPL"},
        ]
        query = {**QUERY, "steps": [QUERY["steps"][0]], "limit": 10}
        self.planner.side_effect = [
            plan(query, outcome="observe"),
            plan(research("us_dynamic") | {"symbol": "PAYP"}),
        ]
        with patch.object(chat.FileInfo, "resolve_analysis_instrument", return_value=("us", "PAYP")):
            result = self.message(
                "分析美股动态上述列表中第四只股票", conversation_id=CONVERSATION, tab_scoped=True,
            )

        self.assertEqual(result["confirmation"]["symbol"], "PAYP")
        self.assertEqual(result["confirmation"]["view"], "us_dynamic")

    def test_analysis_does_not_propose_a_symbol_absent_from_observed_results(self):
        self.query_result_rows = [{"SYMBOL": "NVDA"}, {"SYMBOL": "MSFT"}]
        query = {**QUERY, "steps": [QUERY["steps"][0]], "limit": 10}
        self.planner.side_effect = [
            plan(query, outcome="observe"),
            plan(research("us_dynamic") | {"symbol": "PAYP"}),
        ]
        with patch.object(chat.FileInfo, "resolve_analysis_instrument", return_value=("us", "PAYP")):
            result = self.message(
                "分析美股动态上述列表中的股票", conversation_id=CONVERSATION, tab_scoped=True,
            )

        self.assertTrue(result["clarification"])
        self.assertNotIn("confirmation", result)

    def test_analysis_can_propose_an_observed_symbol_list_for_confirmation(self):
        requested = ["NVDA", "PAYP"]
        self.query_result_rows = [{"SYMBOL": symbol} for symbol in ("NVDA", "MSFT", "PAYP")]
        query = {**QUERY, "steps": [QUERY["steps"][0]], "limit": 10}
        self.planner.side_effect = [
            plan(query, outcome="observe"),
            plan(research("us_dynamic") | {"symbols": requested}),
        ]
        with (
            patch.object(guardrails, "resolve_analysis_list", return_value=("us", requested)),
            patch.object(chat.FileInfo, "latest_instruments", return_value=({symbol: symbol for symbol in requested}, None)),
        ):
            result = self.message("分析美股动态列表中的相关股票", conversation_id=CONVERSATION, tab_scoped=True)

        self.assertEqual(result["confirmation"]["symbols"], requested)
        self.assertEqual(result["confirmation"]["symbol_count"], len(requested))

    def test_analysis_confirmation_symbols_can_be_edited_and_reconfirmed(self):
        self.planner.return_value = plan(research("us") | {"symbol": "NVDA"})
        with patch.object(chat.FileInfo, "resolve_analysis_instrument", return_value=("us", "NVDA")):
            original = self.message("分析NVDA的基本面", conversation_id=CONVERSATION, tab_scoped=True)
        preview = original["confirmation"]

        with patch.object(chat.FileInfo, "resolve_analysis_instrument", return_value=("us", "AAPL")):
            response = self.client.post(
                chat.PREFIX + "/analysis-preview",
                headers={"Origin": "https://fixture.test"},
                json={"id": preview["id"], "symbol": "AAPL",
                      "conversation_id": CONVERSATION},
            )

        self.assertEqual(response.status_code, 200, response.text)
        updated = response.json()["confirmation"]
        self.assertNotEqual(updated["id"], preview["id"])
        self.assertEqual(updated["symbol"], "AAPL")
        restored = self.client.get(
            chat.PREFIX + "/conversation", params={"conversation_id": CONVERSATION},
        )
        self.assertEqual(restored.json()["confirmation"]["symbol"], "AAPL")

    def test_analysis_confirmation_symbol_list_can_be_edited(self):
        requested = ["NVDA", "MSFT"]
        self.planner.return_value = plan(research("us") | {"symbols": requested})
        with (
            patch.object(guardrails, "resolve_analysis_list", return_value=("us", requested)),
            patch.object(chat.FileInfo, "latest_instruments", return_value=({symbol: symbol for symbol in requested}, None)),
        ):
            preview = self.message(
                "分析NVDA和MSFT的基本面", conversation_id=CONVERSATION, tab_scoped=True,
            )["confirmation"]

        edited = ["AAPL", "AMZN"]
        with patch.object(chat.FileInfo, "resolve_analysis_symbols", return_value=edited):
            response = self.client.post(
                chat.PREFIX + "/analysis-preview",
                headers={"Origin": "https://fixture.test"},
                json={"id": preview["id"], "symbols": edited, "conversation_id": CONVERSATION},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["confirmation"]["symbols"], edited)
        self.assertEqual(response.json()["confirmation"]["symbol_count"], 2)

    def test_direct_named_analysis_keeps_all_instruments_and_rolling_year(self):
        requested = list(NAMED_HOLDINGS.values())
        self.planner.return_value = plan(research() | {"symbols": requested, "year_return": True})
        with patch.object(chat.FileInfo, "latest_instruments",
                          side_effect=lambda market: (NAMED_HOLDINGS if market == "cn" else {}, "20261215")):
            card = self.message("结合基本面和近1年走势，分析" + "、".join(requested))["confirmation"]
        self.assertEqual(card["symbols"], list(NAMED_HOLDINGS))
        self.assertEqual(card["symbol_count"], 3)
        self.assertTrue(card["year_return"])
        self.assertEqual(card["view"], "cn")
        self.whole_page.assert_not_called()
        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        groups = self.conversations.get(identity, None).instrument_groups()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].symbols, tuple(NAMED_HOLDINGS))

        self.planner.return_value = plan(research("cn") | {"instrument_set_ref": groups[0].id})
        with patch.object(chat.FileInfo, "latest_instruments", return_value=(NAMED_HOLDINGS, "20261215")):
            next_card = self.message("继续分析这组股票", last_clarification="").get("confirmation")
        self.assertEqual(next_card["symbols"], list(NAMED_HOLDINGS))

        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        state = self.conversations.get(identity, None)
        instrument_set = state.instrument_set
        self.planner.return_value = plan({
            "intent": "backtest", "market": "cn", "symbols": [],
            "instrument_set_ref": instrument_set.id, "result_ref": None,
            "trade_date": None, "date_reference": None, "parameters_json": None,
        })
        symbols = list(NAMED_HOLDINGS)
        with (
            patch.object(chat.FileInfo, "resolve_backtest_symbols", return_value=symbols),
            patch.object(chat.FileInfo, "latest_stock_snapshot", return_value=(None, date(2026, 12, 16))),
        ):
            backtest = self.message("对这组A股进行回测")["confirmation"]
        self.assertEqual(backtest["symbols"], symbols)

    def test_explicit_backtest_list_is_cached_and_reused_for_ai_analysis(self):
        requested = ["AAPL", "MSFT", "NVDA"]
        self.planner.return_value = plan({
            "intent": "backtest", "market": "us", "symbols": requested,
            "instrument_set_ref": None, "result_ref": None, "trade_date": None,
            "date_reference": None, "parameters_json": None,
        })
        with (
            patch.object(chat.FileInfo, "resolve_backtest_symbols", return_value=requested),
            patch.object(chat.FileInfo, "latest_stock_snapshot", return_value=(None, date(2026, 12, 16))),
        ):
            backtest = self.message("回测 AAPL、MSFT、NVDA", conversation_id=CONVERSATION,
                                   tab_scoped=True)["confirmation"]
        self.assertEqual(backtest["symbols"], requested)

        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        state = self.conversations.get(chat.conversation_owner(identity, CONVERSATION), CONVERSATION)
        instrument_set = state.instrument_set
        self.assertIsNotNone(instrument_set)
        self.assertEqual(instrument_set.symbols, tuple(requested))

        self.planner.return_value = plan(research("us") | {"instrument_set_ref": instrument_set.id})
        with patch.object(chat.FileInfo, "latest_instruments",
                          return_value=({symbol: symbol for symbol in requested}, "20261216")):
            analysis = self.message(
                "对这组回测股票执行自定义AI分析", conversation_id=CONVERSATION, tab_scoped=True,
            )["confirmation"]
        self.assertEqual(analysis["symbols"], requested)

    def test_completed_backtest_artifact_can_seed_a_new_backtest(self):
        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        state = self.conversations.get(
            chat.conversation_owner(identity, CONVERSATION), CONVERSATION,
        )
        run = state.remember_backtest_run({
            "run_id": BACKTEST_RUN, "market": "us",
            "symbols": ["AAPL", "NVDA"], "status": "completed",
        })
        self.planner.return_value = plan({
            "intent": "backtest", "market": None, "symbols": [],
            "instrument_set_ref": None, "artifact_ref": run.id,
            "context_list_reference": True, "list_group_number": None,
            "result_ref": None, "trade_date": None, "date_reference": None,
            "parameters_json": None,
        })
        with (
            patch.object(chat.FileInfo, "resolve_backtest_symbols", return_value=["AAPL", "NVDA"]),
            patch.object(chat.FileInfo, "latest_stock_snapshot", return_value=(None, date(2026, 12, 16))),
        ):
            card = self.message(
                "基于最近回测的标的重新回测",
                conversation_id=CONVERSATION, tab_scoped=True,
            )["confirmation"]

        self.assertEqual(card["symbols"], ["AAPL", "NVDA"])
        self.assertEqual(card["market"], "us")

    def test_instrument_search_list_is_cached_for_both_follow_up_actions(self):
        names = list(NAMED_HOLDINGS.values())
        self.planner.return_value = plan(*[
            {"intent": "instrument_search", "market": "cn", "query": name, "kind": None, "limit": None}
            for name in names
        ])
        self.message("查询" + "、".join(names) + "的A股代码", conversation_id=CONVERSATION, tab_scoped=True)

        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        state = self.conversations.get(chat.conversation_owner(identity, CONVERSATION), CONVERSATION)
        instrument_set = state.instrument_set
        self.assertIsNotNone(instrument_set)
        self.assertEqual(instrument_set.symbols, tuple(NAMED_HOLDINGS))

        self.planner.return_value = plan({
            "intent": "backtest", "market": "cn", "symbols": [], "instrument_set_ref": instrument_set.id,
            "result_ref": None, "trade_date": None, "date_reference": None, "parameters_json": None,
        })
        symbols = list(NAMED_HOLDINGS)
        with (
            patch.object(chat.FileInfo, "resolve_backtest_symbols", return_value=symbols),
            patch.object(chat.FileInfo, "latest_stock_snapshot", return_value=(None, date(2026, 12, 16))),
        ):
            backtest = self.message(
                "对刚才查询的股票列表执行回测", conversation_id=CONVERSATION, tab_scoped=True,
            )["confirmation"]
        self.assertEqual(backtest["symbols"], symbols)

        self.planner.return_value = plan(research("cn") | {"instrument_set_ref": instrument_set.id})
        with patch.object(chat.FileInfo, "latest_instruments",
                          return_value=(NAMED_HOLDINGS, "20261216")):
            analysis = self.message(
                "对刚才查询的股票列表执行自定义AI分析",
                conversation_id=CONVERSATION, tab_scoped=True,
            )["confirmation"]
        self.assertEqual(analysis["symbols"], symbols)

    def test_single_named_analysis_is_saved_as_a_stock_list(self):
        self.planner.return_value = plan(research("us") | {"symbol": "NVDA"})
        with patch.object(chat.FileInfo, "latest_instruments", return_value=({"NVDA": "NVIDIA"}, "20261215")):
            card = self.message("分析 NVDA 的基本面")["confirmation"]
        self.assertEqual(card["symbol"], "NVDA")
        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        groups = self.conversations.get(identity, None).instrument_groups()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].symbols, ("NVDA",))

    def test_referenced_five_stocks_keep_the_list_and_analysis_goal(self):
        stocks = {"SH600600": "青岛啤酒", "SH601888": "中国中免", "SZ000568": "泸州老窖",
                  "SH600309": "万华化学", "SH688169": "石头科技"}
        names = list(stocks.values())
        question = "对比上述5只股票，结合基本面和近1年走势，选出最佳投资价值股"
        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        state = self.conversations.get(
            chat.conversation_owner(identity, CONVERSATION), CONVERSATION,
        )
        saved = chat.InstrumentSet("cn", tuple(names), tuple(stocks))
        state.remember_instrument_set(saved)
        self.planner.return_value = plan(research() | {
            "artifact_ref": saved.id, "year_return": True,
            "context_list_reference": True, "requested_list_count": 5,
        })
        card = self.message(question, conversation_id=CONVERSATION, tab_scoped=True)["confirmation"]

        self.assertEqual(card["view"], "cn")
        self.assertEqual(card["symbols"], list(stocks))
        self.assertEqual(card["symbol_count"], 5)
        self.assertEqual(card["prompt"], question)
        self.assertTrue(card["year_return"])
        self.planner.assert_awaited_once()
        self.whole_page.assert_not_called()

    def test_prior_named_group_can_be_selected_without_repeating_its_size(self):
        names = list(NAMED_HOLDINGS.values())
        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        state = self.conversations.get(
            chat.conversation_owner(identity, CONVERSATION), CONVERSATION,
        )
        saved = chat.InstrumentSet("cn", tuple(names), tuple(NAMED_HOLDINGS))
        state.remember_instrument_set(saved)
        self.planner.return_value = plan(
            preset("instruments", number=1) | {
                "view": "cn", "preset": None, "symbols": None,
                "artifact_ref": saved.id, "context_list_reference": True,
            },
        )
        card = self.message(
            "对已保存的A股列表进行内置第一项分析",
            conversation_id=CONVERSATION, tab_scoped=True,
        )["confirmation"]

        self.assertEqual(card["preset"], PRESET["label"])
        self.assertEqual(card["symbols"], list(NAMED_HOLDINGS))
        self.assertEqual(card["symbol_count"], len(names))

    def test_referenced_stocks_cannot_be_pieced_together_or_expanded(self):
        names = list(NAMED_HOLDINGS.values())
        for question, history, context_quote, count in (
            ("对比上述3只股票的近1年走势", [names[0], "、".join(names[1:])], "上述3只股票", 3),
            ("对比上述2只股票的近1年走势", ["、".join(names)], "上述2只股票", 2),
            ("分析平安银行的基本面", ["、".join(names)], "上面列表", None),
        ):
            self.planner.return_value = plan(research("cn") | {
                "symbols": names, "year_return": True,
                "context_list_reference": context_quote is not None,
                "context_list_reference_quote": context_quote,
                "requested_list_count": count,
                "list_count_reference": context_quote if count is not None else None,
            })
            with self.subTest(question=question):
                result = self.message(question, history=history)
                self.assertTrue(result["clarification"])
                self.assertNotIn("confirmation", result)

    def test_names_expanded_from_previous_lookup_match_the_verified_codes(self):
        names = list(NAMED_HOLDINGS.values())
        self.planner.return_value = plan(*[
            {"intent": "instrument_search", "market": "cn", "query": term, "kind": None, "limit": None}
            for term in names
        ])
        self.message("查询" + "、".join(names) + "的A股代码", conversation_id=CONVERSATION, tab_scoped=True)
        async def use_verified_list(_emit, _round, *args, **kwargs):
            reference = kwargs["instrument_sets"][0]["id"]
            return plan(research() | {
                "instrument_set_ref": reference, "year_return": True,
                "requested_list_count": 3, "list_count_reference": "上述3只股票",
            })

        self.planner.side_effect = use_verified_list
        question = "对比上述3只股票的基本面和近1年走势"
        card = self.message(question, conversation_id=CONVERSATION, tab_scoped=True)["confirmation"]
        self.assertEqual(card["symbols"], list(NAMED_HOLDINGS))
        self.assertTrue(card["year_return"])
        state = self.conversations.get(
            chat.conversation_owner(self.client.get(chat.PREFIX + "/session").json()["identity"], CONVERSATION),
            CONVERSATION,
        )
        self.assertEqual(len(state.instrument_groups()), 1)
        self.assertEqual(state.instrument_set.symbols, tuple(NAMED_HOLDINGS))

    def test_referenced_holdings_use_verified_scope_for_rolling_year_research(self):
        first = "查询美股动态持仓第一只"
        self.planner.return_value = plan(QUERY)
        result = self.message(first, conversation_id=CONVERSATION, tab_scoped=True)
        ref = result["results"][0]["result_ref"]
        self.planner.return_value = plan(research("us_dynamic") | {"result_ref": ref, "year_return": True})
        question = "分析上述标的的基本面和近1年走势"
        card = self.message(question, conversation_id=CONVERSATION, tab_scoped=True)["confirmation"]
        self.assertEqual(card["prompt"], question)
        self.assertEqual(card["local_data_count"], 1)
        self.whole_page.assert_not_called()

    def test_named_preset_binds_a_direct_list(self):
        terms = list(NAMED_HOLDINGS.values())
        self.planner.return_value = plan(preset("instruments") | {"view": "cn", "symbols": terms})
        with patch.object(chat.FileInfo, "latest_instruments", return_value=(NAMED_HOLDINGS, "20261215")):
            card = self.message("针对" + "、".join(terms) + "执行内置分析第一项")["confirmation"]
        self.assertEqual(card["symbols"], list(NAMED_HOLDINGS))
        self.assertEqual(card["preset"], PRESET["label"])

    def test_verified_directory_list_can_be_referenced_only_in_the_same_conversation(self):
        terms = list(NAMED_HOLDINGS.values())
        self.planner.return_value = plan(*[
            {"intent": "instrument_search", "market": "cn", "query": term, "kind": None, "limit": None}
            for term in terms
        ])
        result = self.message("查询" + "、".join(terms) + "的A股代码",
                              conversation_id=CONVERSATION, tab_scoped=True)
        self.assertEqual(len(result["results"]), 3)
        self.whole_page.return_value = False
        references = []

        async def plan_from_context(_emit, round_number, *args, **kwargs):
            if round_number == 1:
                return plan(preset("whole_page") | {"view": "cn"})
            if group := kwargs["instrument_set"]:
                self.assertIn("did not specify a whole-page", kwargs["observations"][-1]["error"])
                references.append(group["id"])
            return plan(preset("instruments") | {"view": None, "instrument_set_ref": references[0]})

        self.planner.side_effect = plan_from_context
        with patch.object(chat.FileInfo, "latest_instruments", return_value=(NAMED_HOLDINGS, "20261215")):
            reply = self.message("对上述列表执行第一项分析", conversation_id=CONVERSATION, tab_scoped=True)
            foreign = self.message("对上述列表执行第一项分析", conversation_id="a" * 32, tab_scoped=True)
        self.assertEqual(reply["confirmation"]["symbols"], list(NAMED_HOLDINGS))
        self.assertEqual(reply["confirmation"]["symbol_count"], 3)
        self.assertTrue(foreign["clarification"])
        self.assertNotIn("confirmation", foreign)

    def test_completed_backtest_can_supply_the_instrument_after_refresh(self):
        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        owner = chat.conversation_owner(identity, CONVERSATION)
        state = chat.ChatState()
        submission_id = "e" * 32
        state.start(owner, submission_id, chat.BACKTEST, "light")
        state.finish(owner, submission_id, {"status": "accepted"}, job_id=BACKTEST_RUN, job_kind="backtest")
        snapshot = self.client.get(chat.PREFIX + "/jobs/" + BACKTEST_RUN, params={"conversation_id": CONVERSATION})
        self.assertEqual(snapshot.json()["symbols"], ["INTC"])

        action = research() | {"symbol": {"source": "last_backtest"}}
        self.planner.side_effect = [plan(action), plan(action)]
        with patch.object(chat.FileInfo, "resolve_analysis_instrument", return_value=("us", "INTC")):
            result = self.message("分析这只股票的基本面", conversation_id=CONVERSATION, tab_scoped=True,
                                  last_backtest_id=snapshot.json()["run_id"])
            foreign = self.message("分析这只股票的基本面", conversation_id="a" * 32, tab_scoped=True,
                                   last_backtest_id=BACKTEST_RUN)
        self.assertEqual(result["confirmation"]["symbol"], "INTC")
        self.assertTrue(foreign["clarification"])
        self.assertNotIn("confirmation", foreign)

    def test_result_reference_cannot_cross_conversations_in_one_login(self):
        self.planner.side_effect = [plan(QUERY)]
        initial = self.message("查询美股动态持仓第一只", conversation_id="a" * 32)
        result_ref = initial["results"][0]["result_ref"]
        self.planner.side_effect = [plan(preset("result_ref", result_ref=result_ref))]
        result = self.message("对这组标的执行第一项分析", conversation_id="b" * 32)
        self.assertTrue(result["clarification"])
        self.assertNotIn("confirmation", result)

    def test_scoped_analysis_recovers_an_invalid_planner_reference(self):
        self.planner.side_effect = [plan(QUERY)]
        reference = self.message("查询美股动态持仓第一只")["results"][0]["result_ref"]
        self.planner.side_effect = [plan(preset("result_ref", result_ref="f" * 32) | {
                                        "context_list_reference": True,
                                    }),
                                    plan(preset("result_ref", result_ref=reference))]
        result = self.message("用内置第一项分析刚才筛出的标的")
        self.assertEqual(result["confirmation"]["local_data_count"], 1)

    def test_same_turn_filtered_plan_can_use_observed_result(self):
        async def plan_from_context(_emit, round_number, *args, **kwargs):
            if round_number == 1:
                return plan(QUERY, outcome="observe")
            reference = kwargs["filtered_results"][0]["id"]
            self.assertEqual(kwargs["observations"][0]["result_ref"], reference)
            return plan(preset("result_ref", result_ref=reference))

        self.planner.side_effect = plan_from_context
        result = self.message("筛出美股动态持仓第一只，然后对筛出的持仓执行第一项分析")
        self.assertEqual(result["confirmation"]["local_data_count"], 1)

    def test_consistent_preset_name_and_number_keep_the_filtered_scope(self):
        async def plan_from_context(_emit, round_number, *args, **kwargs):
            if round_number == 1:
                return plan(QUERY, outcome="observe")
            reference = kwargs["filtered_results"][0]["id"]
            return plan(preset("result_ref", result_ref=reference) | {"number": 1})

        self.planner.side_effect = plan_from_context
        result = self.message("筛出美股动态持仓第一只，对结果运行内置分析第一项")
        self.assertEqual(result["confirmation"]["preset"], PRESET["label"])
        self.assertEqual(result["confirmation"]["local_data_count"], 1)

    def test_conflicting_preset_selectors_allow_replanning_without_losing_scope(self):
        async def plan_from_context(_emit, round_number, *args, **kwargs):
            if round_number == 1:
                return plan(QUERY, outcome="observe")
            reference = kwargs["filtered_results"][0]["id"]
            action = preset("result_ref", result_ref=reference)
            if round_number == 2:
                return plan(action | {"number": 2})
            self.assertIn("preset", kwargs["observations"][-1]["error"])
            return plan(action | {"preset": None, "number": 1})

        self.planner.side_effect = plan_from_context
        result = self.message("筛出美股动态持仓第一只，对结果运行内置分析第一项")
        self.assertEqual(result["confirmation"]["preset"], PRESET["label"])
        self.assertEqual(result["confirmation"]["local_data_count"], 1)

    def test_changed_result_does_not_confirm_a_different_symbol_set(self):
        self.planner.side_effect = [plan(QUERY)]
        initial = self.message("查询美股动态持仓第一只")
        result_ref = initial["results"][0]["result_ref"]
        self.matched_symbol = "MSFT"
        self.planner.side_effect = [plan(preset("result_ref", result_ref=result_ref))]
        result = self.message("对这些标的执行第一项分析")
        self.assertTrue(result["clarification"])
        self.assertNotIn("confirmation", result)

    def test_selected_table_row_can_be_used_as_a_filtered_scope(self):
        action = {"intent": "strategy_table", "view": "us_dynamic", "table": "detail",
                  "symbol": None, "industry": None, "limit": 1, "row_number": 3}
        self.planner.side_effect = [plan(action)]
        result = self.message("查美股动态持仓第三只")["results"][0]
        self.assertEqual(result["data"]["offset"], 2)
        self.planner.side_effect = [plan(preset("result_ref", result_ref=result["result_ref"]))]
        confirmation = self.message("用第一项分析这只股票")["confirmation"]
        self.assertEqual(confirmation["local_data_count"], 1)

    def test_composed_filters_refine_and_save_a_context_list_without_confirmation(self):
        source_query = {
            "intent": "composed_query", "view": "us_dynamic", "page_reference": "美股动态持仓",
            "steps": [{"op": "table", "table": "detail", "view": None}], "limit": 10,
        }
        self.planner.side_effect = [plan(source_query)]
        original = self.message(
            "查询美股动态持仓列表", conversation_id=CONVERSATION, tab_scoped=True,
        )["results"][0]
        source_ref = original["result_ref"]

        self.planner.side_effect = [plan({
            "intent": "composed_query", "view": "us_dynamic", "page_reference": None,
            "result_ref": source_ref, "limit": 10,
            "steps": [
                {"op": "filter", "field": "IDX", "operator": "gte", "value": 1},
                {"op": "filter", "field": "IDX", "operator": "lte", "value": 7},
                {"op": "filter", "field": "IND", "operator": "contains", "value": "Packaging"},
            ],
        })]
        filtered = self.message(
            "按 IDX 1 到 7 且行业包含 Packaging 过滤刚才的列表",
            conversation_id=CONVERSATION, tab_scoped=True,
        )

        self.assertNotIn("confirmation", filtered)
        result = filtered["results"][0]
        self.assertEqual(result["tool"], "query_strategy_data")
        expected_steps = [
            {"op": "table", "table": "detail", "view": None},
            {"op": "filter", "field": "IDX", "operator": "gte", "value": 1},
            {"op": "filter", "field": "IDX", "operator": "lte", "value": 7},
            {"op": "filter", "field": "IND", "operator": "contains", "value": "Packaging"},
        ]
        self.assertEqual(self.query_calls[-1]["steps"], expected_steps)
        self.assertEqual(self.writes, [])

        owner = chat.conversation_owner(
            self.client.get(chat.PREFIX + "/session").json()["identity"], CONVERSATION,
        )
        state = self.conversations.get(owner, CONVERSATION)
        saved = state.results[result["result_ref"]]
        self.assertEqual(saved.query.steps, chat.StrategyQuery.model_validate({
            "view": "us_dynamic", "steps": expected_steps,
        }).steps)

    def test_filtered_context_list_can_be_backtested_by_reference(self):
        self.query_result_rows = [
            {"SYMBOL": "FFIV", "IDX": 11},
            {"SYMBOL": "PANW", "IDX": 12},
        ]
        filtered_query = {
            "intent": "composed_query", "view": "us_dynamic", "page_reference": "美股动态持仓",
            "limit": 10,
            "steps": [
                {"op": "table", "table": "detail", "view": None},
                {"op": "filter", "field": "WIN RATE", "operator": "gt",
                 "value": {"amount": 50, "unit": "percent"}},
                {"op": "recent_trade_days", "field": "OPEN DATE", "days": 20},
            ],
        }
        self.planner.side_effect = [plan(filtered_query)]
        result = self.message(
            "筛选美股动态持仓，胜率高于50%且近20个交易日开仓",
            conversation_id=CONVERSATION, tab_scoped=True,
        )["results"][0]
        result_ref = result["result_ref"]

        self.planner.side_effect = [plan({
            "intent": "backtest", "market": None, "symbols": [], "instrument_set_ref": None,
            "result_ref": result_ref, "trade_date": None, "date_reference": None, "parameters_json": None,
        })]
        symbols = ["FFIV", "PANW"]
        with (
            patch.object(chat.FileInfo, "resolve_backtest_symbols", return_value=symbols),
            patch.object(chat.FileInfo, "latest_stock_snapshot", return_value=(None, date(2026, 12, 16))),
        ):
            confirmation = self.message(
                "对本列表执行回测", conversation_id=CONVERSATION, tab_scoped=True,
            )["confirmation"]

        self.assertEqual(confirmation["symbols"], symbols)
        self.assertEqual(self.query_calls[1], self.query_calls[0])
        owner = chat.conversation_owner(
            self.client.get(chat.PREFIX + "/session").json()["identity"], CONVERSATION,
        )
        state = self.conversations.get(owner, CONVERSATION)
        self.assertEqual(state.instrument_set.symbols, tuple(symbols))

    def test_contains_filter_matches_any_keyword(self):
        keywords = ["沪深300", "中证500", "科创50", "中证1000"]
        rows = pd.DataFrame({
            "NAME": ["沪深300ETF", "中证500ETF", "科创50ETF", "中证1000ETF", "红利ETF", None],
        })

        filtered = _filter(
            rows, FilterStep(op="filter", field="NAME", operator="contains", value=keywords), keywords,
        )

        self.assertEqual(filtered["NAME"].tolist(), [
            "沪深300ETF", "中证500ETF", "科创50ETF", "中证1000ETF",
        ])

    def test_etf_keyword_filter_can_be_backtested_by_reference(self):
        keywords = ["沪深300", "中证500", "科创50", "中证1000"]
        symbols = ["ETF510300", "ETF510500", "ETF588000", "ETF512100"]
        self.query_result_rows = [{"SYMBOL": symbol} for symbol in symbols]
        filtered_query = {
            "intent": "composed_query", "view": "cn", "page_reference": "A股主策略",
            "limit": 10,
            "steps": [
                {"op": "table", "table": "cn_etf", "view": None},
                {"op": "filter", "field": "NAME", "operator": "contains", "value": keywords},
            ],
        }
        self.planner.side_effect = [plan(filtered_query)]
        result = self.message(
            "筛选A股主策略的CNETF持仓列表，ETF Name包含沪深300、中证500、科创50、中证1000任一关键词",
            conversation_id=CONVERSATION, tab_scoped=True,
        )["results"][0]

        self.planner.side_effect = [plan({
            "intent": "backtest", "market": None, "symbols": [], "instrument_set_ref": None,
            "result_ref": result["result_ref"], "trade_date": None, "date_reference": None,
            "parameters_json": None,
        })]
        with (
            patch.object(chat.FileInfo, "resolve_backtest_symbols", return_value=symbols),
            patch.object(chat.FileInfo, "latest_stock_snapshot", return_value=(None, date(2026, 12, 16))),
        ):
            confirmation = self.message(
                "对筛选后的列表执行回测", conversation_id=CONVERSATION, tab_scoped=True,
            )["confirmation"]

        self.assertEqual(self.query_calls[0]["steps"][-1]["value"], keywords)
        self.assertEqual(self.query_calls[1], self.query_calls[0])
        self.assertEqual(confirmation["symbols"], symbols)

    def test_same_turn_filtered_result_can_be_backtested_without_prior_list_wording(self):
        symbols = ["AAPL", "MSFT", "NVDA", "AMZN"]
        self.query_result_rows = [{"SYMBOL": symbol} for symbol in symbols]
        filtered_query = {
            "intent": "composed_query", "view": "us_dynamic", "page_reference": "美股动态持仓明细",
            "limit": 10,
            "steps": [
                {"op": "table", "table": "detail", "view": None},
                {"op": "recent_trade_days", "field": "OPEN DATE", "days": 5},
            ],
        }

        async def plan_from_context(_emit, round_number, *args, **kwargs):
            if round_number == 1:
                return plan(filtered_query, outcome="observe")
            observed_ref = kwargs["observations"][-1]["result_ref"]
            self.assertEqual(kwargs["filtered_results"][0]["id"], observed_ref)
            return plan({
                "intent": "backtest", "market": None, "symbols": [], "instrument_set_ref": None,
                "result_ref": None, "trade_date": None, "date_reference": None, "parameters_json": None,
            })

        self.planner.side_effect = plan_from_context
        with (
            patch.object(chat.FileInfo, "resolve_backtest_symbols", return_value=symbols),
            patch.object(chat.FileInfo, "latest_stock_snapshot", return_value=(None, date(2026, 12, 16))),
        ):
            confirmation = self.message(
                "对美股动态持仓明细中，近5个交易日开仓的股票列表，执行回测",
                conversation_id=CONVERSATION, tab_scoped=True,
            )["confirmation"]

        self.assertEqual(confirmation["symbols"], symbols)
        self.assertEqual(self.query_calls[1], self.query_calls[0])

    def test_same_turn_filtered_result_can_scope_custom_ai_analysis_without_explicit_ref(self):
        symbols = ["AAPL", "MSFT", "NVDA", "AMZN"]
        self.query_result_rows = [{"SYMBOL": symbol} for symbol in symbols]
        filtered_query = {
            "intent": "composed_query", "view": "us_dynamic", "page_reference": "美股动态持仓",
            "limit": 10,
            "steps": [
                {"op": "table", "table": "detail", "view": None},
                {"op": "recent_trade_days", "field": "OPEN DATE", "days": 5},
            ],
        }

        async def plan_from_context(_emit, round_number, *args, **kwargs):
            if round_number == 1:
                return plan(filtered_query, outcome="observe")
            return plan(research("us_dynamic"))

        self.planner.side_effect = plan_from_context
        confirmation = self.message(
            "筛选美股动态持仓近5个交易日开仓的股票列表，然后做自定义AI分析",
            conversation_id=CONVERSATION, tab_scoped=True,
        )["confirmation"]

        self.assertEqual(confirmation["local_data_count"], len(symbols))
        self.assertEqual(self.query_calls[1]["steps"], self.query_calls[0]["steps"])

    def test_filtered_holdings_reductions_and_etfs_support_analysis_and_backtest(self):
        cases = [
            ("us_dynamic", "detail", "NVDA", ["NVDA", "MSFT", "AAPL"], "美股动态持仓"),
            ("us", "detail_short", "SKHY", ["SKHY", "QCOM", "MRVL"], "美股主策略"),
            ("cn", "cn_etf", "ETF560780", ["ETF560780", "ETF159870", "ETF159545"], "A股主策略"),
        ]
        for view, table, sample, symbols, page in cases:
            with self.subTest(table=table):
                self.matched_symbol = sample
                self.query_result_rows = [{"SYMBOL": symbol} for symbol in symbols]
                query = {
                    "intent": "composed_query", "view": view,
                    "page_reference": page,
                    "limit": 10,
                    "steps": [
                        {"op": "table", "table": table, "view": None},
                        {"op": "filter", "field": "SYMBOL", "operator": "ne", "value": sample},
                    ],
                }
                self.planner.side_effect = [plan(query)]
                filtered = self.message(
                    f"筛选{page}的{table}明细列表", conversation_id=CONVERSATION, tab_scoped=True,
                )["results"][0]
                result_ref = filtered["result_ref"]

                self.planner.side_effect = [plan(research(view) | {"result_ref": result_ref})]
                with patch.object(chat.FileInfo, "latest_instruments",
                                  return_value=({symbol: symbol for symbol in symbols}, "20261216")):
                    analysis = self.message(
                        "对本列表执行自定义AI分析", conversation_id=CONVERSATION, tab_scoped=True,
                    )["confirmation"]
                self.assertEqual(analysis["local_data_count"], len(symbols))
                self.assertEqual(self.query_calls[-1]["steps"][0]["table"], table)

                self.planner.side_effect = [plan({
                    "intent": "backtest", "market": None, "symbols": [], "instrument_set_ref": None,
                    "result_ref": result_ref, "trade_date": None, "date_reference": None,
                    "parameters_json": None,
                })]
                with (
                    patch.object(chat.FileInfo, "resolve_backtest_symbols", return_value=symbols),
                    patch.object(chat.FileInfo, "latest_stock_snapshot",
                                 return_value=(None, date(2026, 12, 16))),
                ):
                    backtest = self.message(
                        "对本列表执行回测", conversation_id=CONVERSATION, tab_scoped=True,
                    )["confirmation"]
                self.assertEqual(backtest["symbols"], symbols)

    def test_industry_constituent_list_is_cached_for_analysis_and_backtest(self):
        identity = self.client.get(chat.PREFIX + "/session").json()["identity"]
        owner = chat.conversation_owner(identity, CONVERSATION)
        state = self.conversations.get(owner, CONVERSATION)
        lookup = {
            "intent": "industry_lookup", "market": "cn", "source": "local",
            "query": "半导体", "industry_codes": ["SW1"],
        }
        self.planner.side_effect = [
            plan(lookup | {"industry_codes": []}, outcome="observe"),
            plan(lookup),
        ]

        result = self.message(
            "查询A股半导体行业成分股名单", conversation_id=CONVERSATION, tab_scoped=True,
        )["results"][0]
        result_ref = result["instrument_set_ref"]
        symbols = [row["SYMBOL"] for row in self.industry_rows]
        self.assertEqual(state.instrument_sets[result_ref].symbols, tuple(symbols))
        self.assertIn(("cn", "local"), state.industry_catalogs)
        self.assertEqual(self.planner.await_count, 2)

        self.planner.side_effect = None
        self.planner.return_value = plan(research("cn") | {"instrument_set_ref": result_ref})
        with patch.object(chat.FileInfo, "latest_instruments",
                          return_value=({symbol: symbol for symbol in symbols}, "20261216")):
            analysis = self.message(
                "对刚才半导体行业列表执行自定义AI分析",
                conversation_id=CONVERSATION, tab_scoped=True,
            )["confirmation"]
        self.assertEqual(analysis["symbols"], symbols)

        self.planner.return_value = plan({
            "intent": "backtest", "market": "cn", "symbols": [], "instrument_set_ref": result_ref,
            "result_ref": None, "trade_date": None, "date_reference": None, "parameters_json": None,
        })
        with (
            patch.object(chat.FileInfo, "resolve_analysis_symbols", return_value=symbols),
            patch.object(chat.FileInfo, "resolve_backtest_symbols", return_value=symbols),
            patch.object(chat.FileInfo, "latest_stock_snapshot", return_value=(None, date(2026, 12, 16))),
        ):
            backtest = self.message(
                "对刚才半导体行业列表执行回测", conversation_id=CONVERSATION, tab_scoped=True,
            )["confirmation"]
        self.assertEqual(backtest["symbols"], symbols)

    def test_reduction_and_etf_tables_are_saved_as_context_lists(self):
        requests = [
            ("us", "detail_short", "获取美股减仓明细", "SKHY"),
            ("cn", "cn_etf", "获取A股ETF持仓明细", "ETF560780"),
        ]
        references = []
        for view, table, text, symbol in requests:
            self.matched_symbol = symbol
            self.planner.side_effect = [plan({
                "intent": "strategy_table", "view": view, "table": table,
                "symbol": None, "industry": None, "limit": 10, "row_number": None,
            })]
            output = self.message(text, conversation_id=CONVERSATION, tab_scoped=True)["results"][0]
            references.append(output["result_ref"])

        owner = chat.conversation_owner(
            self.client.get(chat.PREFIX + "/session").json()["identity"], CONVERSATION,
        )
        state = self.conversations.get(owner, CONVERSATION)
        self.assertEqual(
            [state.results[reference].query.steps[0].table for reference in references],
            ["detail_short", "cn_etf"],
        )
        self.assertTrue(all(reference in {group.id for group in state.instrument_groups()}
                            for reference in references))

        symbols = ["ETF560780", "ETF159870", "ETF159545"]
        self.query_result_rows = [{"SYMBOL": symbol} for symbol in symbols]
        self.planner.side_effect = [plan({
            "intent": "backtest", "market": None, "symbols": [], "instrument_set_ref": None,
            "result_ref": references[1], "trade_date": None, "date_reference": None, "parameters_json": None,
        })]
        with (
            patch.object(chat.FileInfo, "resolve_backtest_symbols", return_value=symbols),
            patch.object(chat.FileInfo, "latest_stock_snapshot", return_value=(None, date(2026, 12, 16))),
        ):
            confirmation = self.message(
                "对上述列表执行回测", conversation_id=CONVERSATION, tab_scoped=True,
            )["confirmation"]
        self.assertEqual(confirmation["symbols"], symbols)

    def test_reduction_result_can_scope_free_form_ai_analysis(self):
        self.matched_symbol = "SKHY"
        self.planner.side_effect = [plan({
            "intent": "strategy_table", "view": "us", "table": "detail_short",
            "symbol": None, "industry": None, "limit": 10, "row_number": None,
        })]
        result = self.message("查询美股减仓明细", conversation_id=CONVERSATION, tab_scoped=True)
        result_ref = result["results"][0]["result_ref"]
        symbols = ["SKHY", "QCOM", "MRVL"]
        self.query_result_rows = [{"SYMBOL": symbol} for symbol in symbols]

        self.planner.side_effect = [plan(research("us") | {"result_ref": result_ref})]
        confirmation = self.message(
            "分析刚才美股减仓明细中的股票", conversation_id=CONVERSATION, tab_scoped=True,
        )["confirmation"]

        self.assertEqual(confirmation["view"], "us")
        self.assertEqual(confirmation["local_data_count"], len(symbols))
        self.assertEqual(self.query_calls[-1]["steps"][0]["table"], "detail_short")

    def test_etf_result_can_scope_a_preset_analysis(self):
        self.matched_symbol = "ETF560780"
        self.planner.side_effect = [plan({
            "intent": "strategy_table", "view": "cn", "table": "cn_etf",
            "symbol": None, "industry": None, "limit": 10, "row_number": None,
        })]
        result = self.message("查询A股ETF明细", conversation_id=CONVERSATION, tab_scoped=True)
        result_ref = result["results"][0]["result_ref"]
        symbols = ["ETF560780", "ETF159870", "ETF159545"]
        self.query_result_rows = [{"SYMBOL": symbol} for symbol in symbols]

        self.planner.side_effect = [plan(preset(
            "result_ref", result_ref=result_ref, number=1,
        ) | {"view": "cn", "preset": None})]
        confirmation = self.message(
            "对刚才A股ETF列表执行内置分析第一项",
            conversation_id=CONVERSATION, tab_scoped=True,
        )["confirmation"]

        self.assertEqual(confirmation["view"], "cn")
        self.assertEqual(confirmation["local_data_count"], len(symbols))
        self.assertEqual(confirmation["preset"], PRESET["label"])
        self.assertEqual(self.query_calls[-1]["steps"][0]["table"], "cn_etf")

    def test_numbered_filtered_group_backtest_uses_its_saved_table_query(self):
        self.query_result_rows = [{"SYMBOL": "SKHY"}, {"SYMBOL": "QCOM"}]
        self.planner.side_effect = [plan({
            "intent": "composed_query", "view": "us_dynamic", "page_reference": "美股动态",
            "limit": 10, "steps": [{"op": "table", "table": "detail_short", "view": None}],
        })]
        self.message("查询美股动态减仓列表", conversation_id=CONVERSATION, tab_scoped=True)

        self.planner.side_effect = [plan({"intent": "list_instrument_groups"})]
        self.message("当前会话中有哪些股票列表", conversation_id=CONVERSATION, tab_scoped=True)

        self.planner.side_effect = [plan({
            "intent": "backtest", "market": None, "symbols": [], "instrument_set_ref": None,
            "result_ref": None, "list_group_number": 1, "trade_date": None, "date_reference": None,
            "parameters_json": None,
        })]
        symbols = ["SKHY", "QCOM"]
        with (
            patch.object(chat.FileInfo, "resolve_backtest_symbols", return_value=symbols),
            patch.object(chat.FileInfo, "latest_stock_snapshot", return_value=(None, date(2026, 12, 16))),
        ):
            confirmation = self.message(
                "对第1组执行回测", conversation_id=CONVERSATION, tab_scoped=True,
            )["confirmation"]

        self.assertEqual(confirmation["symbols"], symbols)
        self.assertEqual(self.query_calls[0]["steps"], self.query_calls[1]["steps"])

    def test_backtest_uses_only_the_ordered_prefix_of_a_numbered_group(self):
        symbols = ["SH600583", "SZ300191", "SH601808", "SH600036", "SH600519"]
        self.query_result_rows = [
            {"SYMBOL": symbol} for symbol in symbols + [f"SH{601000 + i}" for i in range(200)]
        ]
        original_query = {
            "intent": "composed_query", "view": "cn_dynamic", "page_reference": "A股动态",
            "limit": 3, "steps": [{"op": "table", "table": "detail", "view": None}],
        }
        backtest = {
            "intent": "backtest", "market": None, "symbols": [], "list_group_number": 1,
            "list_prefix_count": 5, "trade_date": None, "date_reference": None, "parameters_json": None,
        }
        self.planner.side_effect = [
            plan(original_query), plan({"intent": "list_instrument_groups"}), plan(backtest), plan(backtest),
        ]
        tab = {"conversation_id": CONVERSATION, "tab_scoped": True}
        self.message("查询A股动态持仓", **tab)
        listing = self.message("会话中保存了哪些列表", **tab)
        self.assertIn("第 1 组", listing["reply"])
        with (
            patch.object(chat.FileInfo, "resolve_backtest_symbols", side_effect=lambda _market, items: items) as resolve,
            patch.object(chat.FileInfo, "latest_stock_snapshot", return_value=(None, date(2026, 12, 16))),
        ):
            result = self.message("对第1组前5只执行回测", **tab)

        self.assertEqual(result["confirmation"]["symbols"], symbols)
        resolve.assert_called_once_with("cn", symbols)
        self.assertEqual(self.query_calls[-1], self.query_calls[0])

        self.query_result_rows[0], self.query_result_rows[1] = self.query_result_rows[1], self.query_result_rows[0]
        result = self.message("对第1组前5只执行回测", **tab)
        self.assertNotIn("confirmation", result)
        self.assertIn("筛选结果已变化", result["reply"])
