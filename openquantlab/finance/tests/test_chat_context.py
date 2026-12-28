"""Regression tests for cross-model MCP tool calling, session artifacts, and write previews."""

from contextlib import asynccontextmanager
from datetime import date
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from finance.dashreport import chat, gateway, guardrails, planner
from finance.dashreport.chat_context import (
    Conversation, ConversationStore, CONTEXT_SCHEMA_VERSION, LLM_HISTORY_TURNS, MAX_HISTORY_TURNS,
    MAX_TIMELINE_ITEMS, MAX_TIMELINE_EVENTS,
)
from finance.mcp_service.operations import chart_views
from finance.utility import app_config
from finance.utility.app_config import get_positive_config_int, get_feature_int, get_config_int
from finance.utility import llm_client
from finance.utility.llm_client import ToolCall, ToolTurnResult, get_llm_feature_settings, request_tool_turn
from finance.utility.strategy_query import InvalidRatioFilter, query_field_catalog, validate_query_fields


CATALOG = {**chart_views(), "query_fields": query_field_catalog()}
PRESET = {"value": "holdings", "label": "Holdings review", "requires_symbol": False}
CONVERSATION = "c" * 32
BACKTEST_RUN = "b" * 32
FILTERED_RESEARCH = "分析A股动态持仓，其中持仓收益不超过50%的股票中，是否有低估和成长价值股"
RETURN_LIMIT = {"op": "filter", "field": "PNL RATIO", "operator": "lte", "value": {"amount": 50, "unit": "percent"}}
NAMED_HOLDINGS = {"SH601808": "中海油服", "SZ300191": "潜能恒信", "SH600583": "海油工程"}


def turn(*calls, text="", summary=""):
    tool_calls = tuple(
        call if isinstance(call, ToolCall)
        else ToolCall(id=f"call_{idx}", name=call[0], arguments=call[1])
        for idx, call in enumerate(calls, 1)
    )
    return ToolTurnResult(text=text, tool_calls=tool_calls, reasoning_summary=summary)


class CrossModelToolTurnTest(TestCase):
    def test_responses_api_native_function_call_roundtrip(self):
        fake_response = SimpleNamespace(
            status="completed",
            output=[
                SimpleNamespace(
                    type="reasoning",
                    summary=[SimpleNamespace(type="summary_text", text="Checking CN trade date.")],
                ),
                SimpleNamespace(
                    type="function_call",
                    call_id="fc_1",
                    name="get_trade_date",
                    arguments='{"market": "cn", "offset": 0}',
                ),
            ],
            output_text="",
        )
        mock_client = MagicMock()
        mock_client.responses.create.return_value = fake_response
        tools = [{"name": "get_trade_date", "description": "Read trading date", "schema": {"type": "object", "properties": {"market": {"type": "string"}}}}]
        messages = [
            {"role": "system", "content": "Assistant"},
            {"role": "user", "content": "今天A股交易日是哪天"},
            {"role": "assistant", "content": "", "tool_calls": [ToolCall("fc_0", "list_views", {})]},
            {"role": "tool", "tool_call_id": "fc_0", "content": {"views": []}},
        ]
        with patch.object(llm_client, "OpenAI", return_value=mock_client):
            result = request_tool_turn(
                {"api_key": "k", "api_type": "responses", "model": "qwen3.8-flash", "max_output_tokens": 1024},
                messages,
                tools,
            )
        self.assertEqual(result.reasoning_summary, "Checking CN trade date.")
        self.assertEqual(len(result.tool_calls), 1)
        self.assertEqual(result.tool_calls[0].name, "get_trade_date")
        self.assertEqual(result.tool_calls[0].arguments, {"market": "cn", "offset": 0})
        sent = mock_client.responses.create.call_args.kwargs
        self.assertEqual(sent["tools"][0]["type"], "function")
        self.assertEqual(sent["tools"][0]["name"], "get_trade_date")
        self.assertIn({"type": "function_call_output", "call_id": "fc_0", "output": '{"views": []}'}, sent["input"])

    def test_chat_completions_api_native_tool_calls(self):
        fake_response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="tool_calls",
                    message=SimpleNamespace(
                        content="",
                        reasoning_content="Looking up US holdings.",
                        tool_calls=[
                            SimpleNamespace(
                                id="call_abc",
                                function=SimpleNamespace(
                                    name="query_table",
                                    arguments='{"view": "us_dynamic", "table": "detail"}',
                                ),
                            )
                        ],
                    ),
                )
            ]
        )
        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value = fake_response
        tools = [{"name": "query_table", "description": "Read table", "schema": {"type": "object", "properties": {"view": {"type": "string"}}}}]
        with patch.object(llm_client, "OpenAI", return_value=mock_client):
            result = request_tool_turn(
                {
                    "api_key": "k",
                    "api_type": "chat_completions",
                    "model": "deepseek-v4.1-flash",
                    "max_output_tokens": 1024,
                    "request_params": {"reasoning": {"effort": "low"}},
                },
                [{"role": "system", "content": "Sys"}, {"role": "user", "content": "Show US dynamic"}],
                tools,
            )
        self.assertEqual(result.reasoning_summary, "Looking up US holdings.")
        self.assertEqual(result.tool_calls[0].name, "query_table")
        self.assertEqual(result.tool_calls[0].arguments, {"view": "us_dynamic", "table": "detail"})
        sent = mock_client.chat.completions.create.call_args.kwargs
        self.assertNotIn("reasoning", sent)
        self.assertEqual(sent["tools"][0]["function"]["name"], "query_table")

    def test_json_envelope_fallback_mode_supports_models_without_native_tools(self):
        envelope = json.dumps({
            "thought": "Using JSON fallback mode.",
            "reply": "",
            "tool_calls": [{"name": "get_settings", "arguments": {"source": "active"}}],
        })
        with patch.object(llm_client, "request_llm", return_value=envelope) as req:
            result = request_tool_turn(
                {
                    "api_key": "k",
                    "api_type": "responses",
                    "model": "custom-open-model",
                    "max_output_tokens": 1024,
                    "tool_call_mode": "json_envelope",
                },
                [{"role": "user", "content": "读取当前设置"}],
                [{"name": "get_settings", "description": "Read settings", "schema": {"type": "object", "properties": {}}}],
            )
        self.assertEqual(req.call_count, 1)
        self.assertEqual(result.reasoning_summary, "Using JSON fallback mode.")
        self.assertEqual(result.tool_calls[0].name, "get_settings")
        self.assertEqual(result.tool_calls[0].arguments, {"source": "active"})


class PlanGroundingTest(IsolatedAsyncioTestCase):
    async def test_chat_compatibility_surface_reexports_the_agent_layers(self):
        self.assertIs(chat.run_tool_round, planner.run_tool_round)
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
        self.assertEqual(chat.stock_list_limit(get_llm_feature_settings("mobile_chat")), 8)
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

    async def test_history_turn_setting_is_validated(self):
        # Cross-device restore retention is an explicit config knob, kept separate from
        # the planner's fixed prompt window and validated like every other limit.
        settings = get_llm_feature_settings("mobile_chat")
        # features.mobile_chat.max_history_turns in llm_config.yaml (production retention setting).
        self.assertEqual(chat.history_turn_limit(settings), 10)
        self.assertEqual(chat.history_turn_limit({}), MAX_HISTORY_TURNS)
        self.assertNotEqual(chat.history_turn_limit({}), LLM_HISTORY_TURNS)
        for invalid in (0, -1, 101, True, 2.5):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                chat.history_turn_limit({"max_history_turns": invalid})

    def test_select_llm_tools_sanitizes_internal_and_sensitive_fields(self):
        mcp_tools = [
            {"name": "submit_chat_confirmation", "description": "Internal", "schema": {}},
            {"name": "submit_analysis", "description": "Internal umbrella", "schema": {}},
            {"name": "submit_custom_research", "description": "Research", "schema": {"type": "object", "properties": {"prompt": {"type": "string"}}}},
            {"name": "create_dash_user", "description": "Create user", "schema": {"type": "object", "properties": {"username": {"type": "string"}, "password": {"type": "string"}}}},
            {"name": "update_settings", "description": "Update settings", "schema": {"type": "object", "properties": {"patch": {"type": "object"}, "expected_revision": {"type": "string"}}, "required": ["patch", "expected_revision"]}},
        ]
        exposed = {item["name"]: item for item in planner.select_llm_tools(mcp_tools)}
        self.assertNotIn("submit_chat_confirmation", exposed)
        self.assertNotIn("submit_analysis", exposed)
        self.assertIn("submit_custom_research", exposed)
        self.assertIn("get_session_status", exposed)
        self.assertIn("list_saved_stock_lists", exposed)
        self.assertNotIn("password", exposed["create_dash_user"]["schema"]["properties"])
        self.assertNotIn("expected_revision", exposed["update_settings"]["schema"]["properties"])
        self.assertEqual(exposed["update_settings"]["schema"]["required"], ["patch"])

    def test_observation_projection_marks_dropped_columns(self):
        row = {f"field_{index}": index for index in range(28)}
        observation = chat.planner_observation({"tool": "query_strategy_data", "data": {"rows": [row]}})
        self.assertTrue(observation["truncated"])

    async def test_max_drawdown_filters_keep_signed_threshold_semantics(self):
        for operator in ("lt", "gte"):
            with self.subTest(operator=operator):
                query = chat.StrategyQuery.model_validate({
                    "view": "cn",
                    "steps": [
                        {"op": "table", "table": "cn_etf", "view": None},
                        {"op": "filter", "field": "MAX DD", "operator": operator, "value": {"amount": -5, "unit": "percent"}},
                    ],
                })
                validated = validate_query_fields(query, CATALOG["query_fields"], require_ratio_units=True)
                self.assertEqual(validated.steps[1].operator, operator)
                self.assertEqual(validated.steps[1].value, -0.05)

    async def test_sortino_filters_accept_unitless_ratio_and_reject_percent(self):
        valid = chat.StrategyQuery.model_validate({
            "view": "cn",
            "steps": [
                {"op": "table", "table": "detail", "view": None},
                {"op": "filter", "field": "SORTINO RATIO", "operator": "gt", "value": -1.5},
            ],
        })
        checked = validate_query_fields(valid, CATALOG["query_fields"], require_ratio_units=True)
        self.assertEqual(checked.steps[1].value, -1.5)

        invalid = chat.StrategyQuery.model_validate({
            "view": "cn",
            "steps": [
                {"op": "table", "table": "detail", "view": None},
                {"op": "filter", "field": "SORTINO RATIO", "operator": "gt", "value": {"amount": 1.5, "unit": "percent"}},
            ],
        })
        with self.assertRaisesRegex(InvalidRatioFilter, "SORTINO RATIO"):
            validate_query_fields(invalid, CATALOG["query_fields"], require_ratio_units=True)


class ConversationContextTest(TestCase):
    def setUp(self):
        self.planner = AsyncMock()
        self.writes = []
        self.query_calls = []
        self.conversations = chat.ConversationStore()
        self.matched_symbol = "SH601808"
        self.search_data = {name: [{"SYMBOL": code, "NAME": name}] for code, name in NAMED_HOLDINGS.items()}
        self.industry = {"code": "SW1", "name": "油服工程", "parent": None, "level": 1}
        self.industry_catalog = {
            "market": "cn", "source": "local", "classification": "SW2021",
            "as_of": "2026-12-15", "source_url": None, "industries": [self.industry],
        }
        self.industry_rows = [
            {"SYMBOL": code, "NAME": name} for code, name in NAMED_HOLDINGS.items()
        ]
        self.presets = [
            PRESET,
            {"value": "selected_stock_value", "label": "Selected Stock Analysis", "requires_symbol": True},
        ]
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"OPENQUANT_DASH_AUTH_DB": str(Path(root) / "accounts.sqlite3")}))
        tools = [
            SimpleNamespace(name=name, description="", input_schema={})
            for name in (
                "list_views", "list_analysis_presets", "query_strategy_data", "query_table", "search_instruments",
                "list_industries", "get_industry_constituents", "get_backtest", "list_cron_tasks", "get_settings",
                "submit_stock_analysis", "submit_preset_analysis", "submit_custom_research",
                "submit_analysis", "submit_backtest", "update_cron_schedule", "update_settings",
            )
        ]
        session = SimpleNamespace(list_tools=AsyncMock(return_value=SimpleNamespace(tools=tools)))

        @asynccontextmanager
        async def connect(role, account=None):
            yield session

        async def call(_session, name, arguments=None, **kwargs):
            if name == "list_views":
                return CATALOG
            if name == "list_analysis_presets":
                return {"presets": self.presets}
            if name == "get_settings":
                return {
                    "source": "active",
                    "revision": "r1",
                    "writable_sections": ["weights", "schedule_settings"],
                    "parameters": {
                        "weights": {"industry": 0.5},
                        "schedule_settings": {"cn_stock_cron": "0 18 * * 1-5"},
                    },
                }
            if name == "list_cron_tasks":
                return {"jobs": [{"name": "cn_stock", "schedule": "0 18 * * 1-5", "defaults": {}, "allowed_args": []}]}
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
                return {"view": query["view"], "table": "detail", "total": 1,
                        "offset": 0, "next_offset": None, "as_of": "2026-12-14",
                        "rows": [{"SYMBOL": self.matched_symbol}]}
            if name == "query_table":
                row_number = arguments.get("row_number")
                offset = (row_number - 1) if row_number else arguments.get("offset", 0)
                return {"view": arguments["view"], "table": arguments.get("table", "detail"), "total": 3,
                        "offset": offset, "next_offset": None, "as_of": "2026-12-14",
                        "rows": [{"SYMBOL": self.matched_symbol}]}
            if name == "search_instruments":
                term = arguments["query"]
                rows = self.search_data.get(term, [])
                return {"market": arguments["market"], "query": term, "kind": "any",
                        "as_of": "2026-12-15", "total": len(rows), "offset": 0, "next_offset": None, "rows": rows}
            if name == "get_backtest" and arguments["run_id"] == BACKTEST_RUN:
                return {"run_id": BACKTEST_RUN, "status": "done", "market": "cn", "symbols": ["SH601808"]}
            self.writes.append((name, arguments))
            self.fail(f"No tool may write while preparing a confirmation: {name}")

        def resolve_symbol(term, market=None, allow_unlisted=False):
            if market in (None, "cn"):
                for code, name in NAMED_HOLDINGS.items():
                    if term in {code, name, code[-6:]}:
                        return "cn", code
            if market in (None, "us") and term in {"NVDA", "AAPL", "MSFT"}:
                return "us", term
            raise chat.InstrumentNotFound(f"Unknown symbol: {term}")

        def resolve_symbols(market, symbols):
            return [resolve_symbol(s, market)[1] for s in symbols]

        self.enterContext(patch.object(gateway, "connect_mcp", connect))
        self.enterContext(patch.object(gateway, "call_tool", call))
        self.enterContext(patch.object(gateway, "get_llm_settings", return_value={"max_iterations": 4}))
        self.enterContext(patch.object(gateway, "run_tool_round", self.planner))
        self.enterContext(patch.object(gateway, "ConversationStore", return_value=self.conversations))
        self.enterContext(patch.object(chat.FileInfo, "resolve_analysis_instrument", side_effect=resolve_symbol))
        self.enterContext(patch.object(chat.FileInfo, "resolve_analysis_symbols", side_effect=resolve_symbols))
        self.enterContext(patch.object(chat.FileInfo, "resolve_backtest_symbols", side_effect=resolve_symbols))
        self.enterContext(patch.object(chat.FileInfo, "latest_stock_snapshot", return_value=(None, date(2026, 12, 18))))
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
        query = chat.StrategyQuery(view="us_dynamic", steps=[{"op": "table", "table": "detail", "view": None}])
        result = state.remember(query, {"view": "us_dynamic", "offset": 0, "total": 2, "rows": [{"SYMBOL": "NVDA"}]})
        state.listed_group_ids = (result.id,)
        state.instrument_set = chat.InstrumentSet("us", ("Software",), ("NVDA", "MSFT"))
        run = state.remember_backtest_run({
            "run_id": BACKTEST_RUN, "market": "us", "symbols": ["INTC"], "status": "completed",
        })
        first.flush_current()

        second = ConversationStore(chat.ChatState())
        restored = second.get("persistent-owner", CONVERSATION)
        self.assertEqual(restored.listed_group_ids, (result.id,))
        self.assertEqual(restored.listed_group(1).query, query)
        self.assertEqual(restored.instrument_set.symbols, ("NVDA", "MSFT"))
        self.assertEqual(restored.artifact(run.id).kind, "backtest_run")
        second.flush_current()

    def test_multi_round_industry_discovery_caches_constituents_for_backtest_and_research(self):
        self.planner.side_effect = [
            turn(("list_industries", {"market": "cn", "source": "local", "keyword": "油服"})),
            turn(("get_industry_constituents", {"market": "cn", "source": "local", "code": "SW1"})),
            turn(text="已查到 3 只油服工程成分股。"),
        ]
        res = self.message("查询A股油服行业成分股", conversation_id=CONVERSATION, tab_scoped=True)
        artifact_id = res["results"][0]["instrument_set_ref"]
        self.assertEqual(res["reply"], "已查到 3 只油服工程成分股。")

        self.planner.side_effect = [
            turn(("submit_backtest", {"artifact_id": artifact_id, "prefix_count": 2}), text="已准备前 2 只股票回测确认卡。"),
        ]
        bt = self.message("用刚才名单的前2只回测", conversation_id=CONVERSATION, tab_scoped=True)
        self.assertEqual(bt["confirmation"]["tool"], "submit_backtest")
        self.assertEqual(bt["confirmation"]["symbols"], ["SH601808", "SZ300191"])

    def test_filtered_holdings_artifact_refines_and_scopes_custom_research(self):
        self.query_result_rows = [{"SYMBOL": "SH601808"}, {"SYMBOL": "SZ300191"}]
        base_query = {
            "view": "cn_dynamic",
            "steps": [{"op": "table", "table": "detail", "view": None}, RETURN_LIMIT],
        }
        self.planner.side_effect = [
            turn(("query_strategy_data", {"query": base_query})),
            turn(text="筛选出 2 只持仓股。"),
        ]
        screened = self.message("筛选A股动态持仓收益不超过50%的股票", conversation_id=CONVERSATION, tab_scoped=True)
        artifact_id = screened["results"][0]["result_ref"]

        # Prepare custom research referencing that exact artifact_id
        self.planner.side_effect = [
            turn(("submit_custom_research", {"prompt": FILTERED_RESEARCH, "artifact_id": artifact_id})),
        ]
        card = self.message("分析这些股票是否有低估价值", conversation_id=CONVERSATION, tab_scoped=True)["confirmation"]
        self.assertEqual(card["tool"], "submit_analysis")
        self.assertEqual(card["view"], "cn_dynamic")
        self.assertEqual(card["local_data_count"], 2)
        self.assertIn("PNL RATIO", card["scope_summary"])

        # Drift check: if underlying holdings change before preparing a new preview, reject stale artifact
        self.query_result_rows = [{"SYMBOL": "SH600583"}]
        self.planner.side_effect = [
            turn(("submit_preset_analysis", {"preset": "holdings", "artifact_id": artifact_id})),
            turn(text="筛选结果已变化，请重新查询后再分析？"),
        ]
        stale = self.message("再用第一项预设分析刚才那组列表", conversation_id=CONVERSATION, tab_scoped=True)
        self.assertTrue(stale.get("clarification"))

    def test_named_research_and_inline_confirmation_editing(self):
        names = list(NAMED_HOLDINGS.values())
        self.planner.side_effect = [
            turn(("submit_custom_research", {
                "prompt": "对比基本面和近一年走势",
                "symbols": names,
                "year_return": True,
            })),
        ]
        card = self.message("对比中海油服、潜能恒信、海油工程近1年走势与基本面", conversation_id=CONVERSATION, tab_scoped=True)["confirmation"]
        self.assertEqual(card["symbols"], list(NAMED_HOLDINGS.keys()))
        self.assertTrue(card["year_return"])

        edited = self.client.post(
            chat.PREFIX + "/analysis-preview",
            headers={"Origin": "https://fixture.test"},
            json={
                "id": card["id"],
                "conversation_id": CONVERSATION,
                "symbols": ["SH601808", "SZ300191"],
                "prompt": "只对比这两只股票",
            },
                )
        self.assertEqual(edited.status_code, 200, edited.text)
        updated = edited.json()["confirmation"]
        self.assertEqual(updated["symbols"], ["SH601808", "SZ300191"])
        self.assertEqual(updated["prompt"], "只对比这两只股票")

    def test_clarification_and_goal_switch_to_backtest(self):
        self.planner.side_effect = [turn(text="请问要分析 A 股还是美股？")]
        first = self.message("分析动态持仓", conversation_id=CONVERSATION, tab_scoped=True)
        self.assertTrue(first["clarification"])

        self.planner.side_effect = [
            turn(("submit_backtest", {"market": "us", "symbols": ["NVDA"]}), text="已准备 NVDA 回测确认卡。"),
        ]
        switched = self.message("不执行分析，只回测美股NVDA", conversation_id=CONVERSATION, tab_scoped=True)
        self.assertEqual(switched["confirmation"]["tool"], "submit_backtest")
        self.assertEqual(switched["confirmation"]["symbols"], ["NVDA"])

    def test_update_cron_schedule_tool_builds_settings_confirmation_card(self):
        self.planner.side_effect = [
            turn(("update_cron_schedule", {"task": "cn_stock", "time": "19:15"}), text="已准备调度修改预览。"),
        ]
        res = self.message("把A股策略定时任务改到19:15", conversation_id=CONVERSATION, tab_scoped=True)
        card = res["confirmation"]
        self.assertEqual(card["tool"], "update_settings")
        self.assertTrue(any(change["new"] == "15 19 * * 1-5" for change in card["changes"]))

    def test_list_saved_stock_lists_and_reference_by_group_number(self):
        # Search two stocks -> saved as instrument_set artifact
        self.planner.side_effect = [
            turn(
                ("search_instruments", {"market": "cn", "query": "中海油服"}),
                ("search_instruments", {"market": "cn", "query": "潜能恒信"}),
            ),
            turn(text="已查到 2 只股票代码。"),
        ]
        self.message("查中海油服和潜能恒信的代码", conversation_id=CONVERSATION, tab_scoped=True)

        self.planner.side_effect = [
            turn(("list_saved_stock_lists", {})),
            turn(text="当前标签页有 1 组股票名单：第 1 组 中海油服、潜能恒信（2 只）。"),
        ]
        listed = self.message("当前对话有几组股票列表", conversation_id=CONVERSATION, tab_scoped=True)
        self.assertIn("第 1 组", listed["reply"])

        # Model can pass group number "1" or exact artifact_id
        self.planner.side_effect = [
            turn(("submit_preset_analysis", {"preset": "1", "artifact_id": "1"})),
        ]
        card = self.message("对第1组执行第一项预设分析", conversation_id=CONVERSATION, tab_scoped=True)["confirmation"]
        self.assertEqual(card["tool"], "submit_analysis")
        self.assertEqual(card["preset"], PRESET["label"])
        self.assertEqual(card["symbols"], ["SH601808", "SZ300191"])

    def test_mixed_read_and_write_in_same_turn_defers_write_until_read_completes(self):
        def step_side_effect(_emit, round_num, _zh, messages, _tools, **kwargs):
            if round_num == 1:
                return turn(
                    ("query_table", {"view": "cn_dynamic", "table": "detail", "row_number": 1}),
                    ("submit_stock_analysis", {"symbol": "SH601808", "view": "cn_dynamic"}),
                )
            # Round 2 sees the deferred notice + observed row and emits the write alone
            tool_msgs = [m for m in messages if m["role"] == "tool"]
            self.assertEqual(len(tool_msgs), 2)
            return turn(("submit_stock_analysis", {"symbol": "SH601808", "view": "cn_dynamic"}))

        self.planner.side_effect = step_side_effect
        res = self.message("看A股动态第1只股票并做个股AI分析", conversation_id=CONVERSATION, tab_scoped=True)
        self.assertEqual(res["confirmation"]["tool"], "submit_analysis")
        self.assertEqual(res["confirmation"]["kind"], "stock_analysis")
        self.assertEqual(res["confirmation"]["symbol"], "SH601808")

    def test_context_retains_bounded_lists_and_shares_one_row_per_account(self):
        state = self.conversations.get("list-owner", CONVERSATION)
        lists = [
            chat.InstrumentSet("us", (f"List {index}",), (f"SYM{index}",))
            for index in range(chat.MAX_STOCK_LISTS + 2)
        ]
        for item in lists:
            state.remember_instrument_set(item)
        groups = state.instrument_groups()
        self.assertEqual(len(groups), chat.MAX_STOCK_LISTS)
        self.assertNotIn(lists[0].id, {group.id for group in groups})

        # Context belongs to the account: another tab identifier must not open a
        # second context row for the same signed-in account.
        self.planner.side_effect = [
            turn(("submit_backtest", {"market": "cn", "symbols": ["SH601808"]})),
            turn(("submit_backtest", {"market": "cn", "symbols": ["SH601808"]})),
        ]
        self.message("回测中海油服", conversation_id=CONVERSATION, tab_scoped=True)
        other = self.message("再回测一次中海油服", conversation_id="d" * 32, tab_scoped=True)
        self.assertEqual(other["confirmation"]["symbols"], ["SH601808"])
        self.assertEqual(
            [key for key in self.conversations.conversations if key[0] == "fixture-user"],
            [("fixture-user", None)],
        )

    def test_prior_history_turns_are_paired_with_assistant_completions_never_bare_user_backlog(self):
        captured_messages = []

        def capture_round(_emit, round_num, _zh, messages, _tools, **kwargs):
            captured_messages.append([dict(m) for m in messages])
            if round_num == 1:
                return turn(("query_table", {"view": "cn_dynamic", "table": "detail"}))
            return turn(text="已展示 A 股动态持仓。")

        # Case 1: Legacy client sends `history` before server `turns` exist
        self.planner.side_effect = capture_round
        self.message(
            "A股动态持仓中，近10日开仓的股票",
            conversation_id=CONVERSATION,
            tab_scoped=True,
            history=["查A股主策略持仓", "查看A股调度日志"],
        )
        first_round = captured_messages[0]
        roles = [m["role"] for m in first_round]
        self.assertEqual(roles, ["system", "user", "assistant", "user", "assistant", "user"])
        self.assertEqual(first_round[-1]["content"], "A股动态持仓中，近10日开仓的股票")

        # Case 2: Subsequent turn uses server-recorded completed turns paired with tool completion tags
        captured_messages.clear()
        def capture_second(_emit, _round_num, _zh, messages, _tools, **kwargs):
            captured_messages.append([dict(m) for m in messages])
            return turn(text="收到。")

        self.planner.side_effect = capture_second
        self.message(
            "谢谢",
            conversation_id=CONVERSATION,
            tab_scoped=True,
            history=["查A股主策略持仓", "查看A股调度日志", "A股动态持仓中，近10日开仓的股票"],
        )
        next_round = captured_messages[0]
        self.assertEqual([m["role"] for m in next_round], ["system", "user", "assistant", "user"])
        self.assertIn("Completed tools: query_table", next_round[2]["content"])
        self.assertEqual(next_round[-1]["content"], "谢谢")

    def test_history_window_is_independent_from_the_planner_prompt_window(self):
        # Retaining more rounds for cross-device restore must never widen what the model
        # is given: turns stay capped at the small planner window, the timeline at config.
        state = self.conversations.get("history-owner", CONVERSATION, max_history_turns=4)
        for index in range(10):
            state.record_turn(f"问 {index}", f"答 {index}", at=1000.0 + index)
        self.assertEqual(len(state.turns), LLM_HISTORY_TURNS)
        self.assertEqual(len(state.timeline), 4)
        self.assertEqual([entry["seq"] for entry in state.timeline], list(range(7, 11)))
        # The two windows are independent: the model sees six, the restore timeline four.
        self.assertEqual(state.turns[-1]["user"], "问 9")
        self.assertEqual(state.timeline[0]["user"], "问 6")
        self.assertTrue(all(entry["kind"] == "qa" for entry in state.timeline))

    def test_display_references_store_only_re_request_arguments(self):
        # A stored round keeps stable chart/table arguments and never an expiring
        # view_url, figure, or row body, so a second device must re-request them.
        state = self.conversations.get("refs-owner", CONVERSATION)
        state.record_turn("看看", "好了", items=[
            {"tool": "get_chart", "type": "chart", "view": "cn", "kind": "annual_return",
             "run_id": "b" * 32, "view_url": "http://127.0.0.1:9/charts/" + "a" * 32,
             "figure": {"huge": True}, "title": "回测"},
            {"tool": "query_strategy_data", "type": "table",
             "args": {"view": "cn", "query": {"view": "cn", "steps": []}, "limit": 10}},
            {"note": "no tool or type"},
        ])
        items = state.timeline[-1]["items"]
        self.assertEqual(len(items), 2)
        chart = items[0]
        self.assertEqual(chart["view"], "cn")
        self.assertNotIn("view_url", chart)
        self.assertNotIn("figure", chart)
        self.assertEqual(items[1]["args"]["limit"], 10)

    def test_serialize_roundtrip_keeps_timeline_and_bumps_schema(self):
        state = self.conversations.get("roundtrip-owner", CONVERSATION)
        state.record_turn("查油服", "已展示", at=1234.5,
                          items=[{"tool": "query_table", "type": "table", "args": {"view": "cn"}}])
        payload = ConversationStore._serialize(state)
        self.assertEqual(payload["schema_version"], CONTEXT_SCHEMA_VERSION)
        self.assertEqual(len(payload["turns"]), 1)
        self.assertEqual(payload["timeline"][0]["items"][0]["tool"], "query_table")

        restored = ConversationStore._deserialize(payload)
        self.assertEqual(restored.timeline, state.timeline)
        self.assertEqual(restored.event_seq, state.event_seq)
        self.assertEqual(restored.last_event_at, 1234.5)

    def test_v1_payload_without_timeline_replays_as_ordered_qa(self):
        # An account row written before the timeline upgrade still restores, in order, as
        # plain question-and-answer rounds, so no stored conversation is dropped on upgrade.
        legacy = ConversationStore._deserialize({
            "schema_version": 1,
            "turns": [{"user": "一", "assistant": "1"}, {"user": "二", "assistant": "2"}],
        })
        self.assertEqual([entry["kind"] for entry in legacy.timeline], ["qa", "qa"])
        self.assertEqual([entry["user"] for entry in legacy.timeline], ["一", "二"])
        self.assertEqual([entry["seq"] for entry in legacy.timeline], [1, 2])
        self.assertTrue(all(not entry["items"] for entry in legacy.timeline))

class ChatLimitConfigTest(TestCase):
    """Every chat/dash TTL / max-limit is a single-source llm_config option (defaults preserved)."""

    def test_config_readers_fallback_validate_and_reject_bool(self):
        for bad in (0, -1, True, 2.5, "5"):
            with self.subTest(value=bad), patch.object(
                app_config, "load_app_config",
                return_value={"features": {"mobile_chat": {"confirmation_ttl_seconds": bad}}},
            ), self.assertRaises(ValueError):
                get_feature_int("mobile_chat", "confirmation_ttl_seconds", 300)
        # Absent section/key falls back to the caller-provided default (unchanged behavior).
        with patch.object(app_config, "load_app_config", return_value={}), self.subTest("fallback"):
            self.assertEqual(get_feature_int("mobile_chat", "confirmation_ttl_seconds", 300), 300)
            self.assertEqual(get_config_int("chat_limits", "argument_limit_bytes", 65536), 65536)
        # An upper bound is enforced too.
        with patch.object(app_config, "load_app_config",
                          return_value={"features": {"mobile_chat": {"max_stock_lists": 101}}}), \
                self.assertRaises(ValueError):
            get_feature_int("mobile_chat", "max_stock_lists", 6, maximum=100)

    def test_shipped_defaults_keep_prior_hardcoded_values(self):
        # Lock the values that used to live inline in code so a config edit is always deliberate.
        self.assertEqual(chat.SESSION_IDLE_SECONDS, 7200)
        self.assertEqual(chat.MAX_CONVERSATIONS, 256)
        self.assertEqual(chat.MAX_STOCK_LISTS, 8)
        self.assertEqual(chat.MAX_BACKTEST_RUNS, 6)
        self.assertEqual(MAX_TIMELINE_ITEMS, 8)
        self.assertEqual(MAX_TIMELINE_EVENTS, 80)
        self.assertEqual(gateway.CONFIRMATION_TTL_SECONDS, 300)
        self.assertEqual(gateway.MAX_PENDING_CONFIRMATIONS, 256)
        self.assertEqual(gateway.LOG_WATCH_TTL_SECONDS, 3600)
        self.assertEqual(gateway.LOG_WATCH_BUFFER_EVENTS, 512)
        self.assertEqual(gateway.LOG_WATCH_BUFFER_CHARACTERS, 512 * 1024)
        self.assertEqual(gateway.MAX_CLARIFICATION_ADDITIONS, 4)
        self.assertEqual(gateway.TURN_SUMMARY_SNIPPET, 300)
        self.assertEqual(gateway.STREAM_QUEUE_SIZE, 32)
        self.assertEqual(
            (gateway.MCP_CONNECT_TIMEOUT_SECONDS, gateway.MCP_WRITE_TIMEOUT_SECONDS,
             gateway.MCP_POOL_TIMEOUT_SECONDS, gateway.MCP_INITIALIZE_TIMEOUT_SECONDS),
            (5, 10, 5, 10),
        )

    def test_constants_track_the_config_not_a_second_literal(self):
        # The constant is derived from the same config key, so there is no duplicate definition.
        self.assertEqual(gateway.CONFIRMATION_TTL_SECONDS,
                         get_feature_int("mobile_chat", "confirmation_ttl_seconds", 300))
        self.assertEqual(chat.MAX_BACKTEST_RUNS,
                         get_feature_int("mobile_chat", "max_backtest_runs", 6, maximum=100))

    def test_backtest_run_limit_is_validated(self):
        self.assertEqual(chat.backtest_run_limit({"max_backtest_runs": 10}), 10)
        self.assertEqual(chat.backtest_run_limit({}), chat.MAX_BACKTEST_RUNS)
        for invalid in (0, -1, 101, True, 2.5):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                chat.backtest_run_limit({"max_backtest_runs": invalid})

    def test_backtest_runs_trim_to_configured_window(self):
        conversation = Conversation()
        conversation.max_backtest_runs = 3
        for index in range(5):
            conversation.remember_backtest_run({
                "run_id": f"{index:032x}", "market": "cn", "symbols": ["SH600000"], "status": "completed",
            })
        self.assertEqual(len(conversation.backtest_runs), 3)
        # The three most recent runs survive; the two oldest are evicted.
        self.assertEqual(set(conversation.backtest_runs), {f"{index:032x}" for index in (2, 3, 4)})

    def test_store_threads_max_backtest_runs(self):
        store = ConversationStore()
        state = store.get("acct", "conv", max_backtest_runs=4)
        self.assertEqual(state.max_backtest_runs, 4)


