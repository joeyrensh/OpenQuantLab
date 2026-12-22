"""Regression tests for unified Dash -> MCP streaming AI analysis and configured job concurrency."""

from contextlib import asynccontextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from finance.dashreport.pages import table_callback
from finance.mcp_service.jobs import Jobs, configured_job_capacities
from finance.utility import app_config, custom_query


class JobConcurrencyConfigTest(TestCase):
    def test_llm_config_declares_two_analysis_slots_and_validates(self):
        capacities = configured_job_capacities()
        self.assertEqual(capacities["analysis"], 2)
        self.assertEqual(capacities["cron"], 1)

        for invalid in (0, -1, True, "2"):
            with self.subTest(value=invalid), patch.object(
                app_config, "load_app_config",
                return_value={"mcp": {"analysis_concurrency": invalid}},
            ), self.assertRaises(ValueError):
                configured_job_capacities()

    def test_two_analysis_jobs_run_concurrently_and_third_is_bounded(self):
        with TemporaryDirectory() as tmp:
            jobs = Jobs(Path(tmp), capacities={"analysis": 2, "cron": 1})
            # 2 worker threads + 1 test main thread = 3 parties
            started = threading.Barrier(3, timeout=5)
            release = threading.Event()

            def blocking_analysis(_job_id, progress, text_delta, _reasoning_delta, _thinking_delta):
                progress("Running concurrent analysis")
                text_delta("Partial markdown")
                started.wait()
                release.wait(timeout=5)
                return {"analysis": "Complete"}

            first = jobs.start("analysis", "admin", blocking_analysis, stream_output=True)
            second = jobs.start("analysis", "admin", blocking_analysis, stream_output=True)
            started.wait()

            with self.assertRaisesRegex(ValueError, r"Maximum concurrent analysis jobs \(2\)"):
                jobs.start("analysis", "admin", blocking_analysis, stream_output=True)

            release.set()
            # Wait briefly for worker threads to finish and release slots
            jobs.executor.shutdown(wait=True)
            self.assertEqual(jobs.get(first["job_id"], "admin")["status"], "done")
            self.assertEqual(jobs.get(second["job_id"], "admin")["status"], "done")


class DashMCPStreamingAnalysisTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(__file__).resolve().parents[1] / "mcp_service"
        tokens = Path(self.tmp.name) / "tokens.json"
        tokens.write_text(json.dumps([
            {"name": "dash-admin", "role": "superadmin",
             "sha256": hashlib.sha256(b"fixture-admin").hexdigest()},
        ]), encoding="utf-8")

        spec = importlib.util.spec_from_file_location("test_dash_mcp_server", root / "server.py")
        self.mcp = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.mcp
        self.addCleanup(sys.modules.pop, spec.name, None)
        with (
            patch.dict(os.environ, {"OPENQUANT_MCP_STATE": self.tmp.name, "OPENQUANT_MCP_TOKENS": str(tokens)}),
            patch.object(sys, "path", [str(root), *sys.path]),
        ):
            spec.loader.exec_module(self.mcp)

        @asynccontextmanager
        async def inprocess_connect_mcp(_role):
            subapp = self.mcp.APPS["superadmin"]
            async with subapp.router.lifespan_context(subapp):
                transport = httpx2.ASGITransport(app=self.mcp.app)
                async with httpx2.AsyncClient(
                    transport=transport,
                    base_url="http://127.0.0.1:8765",
                    headers={"Authorization": "Bearer fixture-admin"},
                ) as http_client:
                    async with streamable_http_client("http://127.0.0.1:8765/mcp", http_client=http_client) as (inc, out):
                        async with ClientSession(inc, out) as session:
                            await session.initialize()
                            yield session

        self.enterContext(patch.object(table_callback, "connect_mcp", inprocess_connect_mcp))

    async def test_dash_stock_analysis_streams_live_preview_and_thinking_over_mcp(self):
        preview_seen = threading.Event()

        def fake_request_llm(_settings, _prompt, *, on_text_delta=None, on_progress=None,
                             on_thinking_delta=None, on_reasoning_summary_delta=None):
            if on_progress:
                on_progress("Searching fundamentals…")
            if on_thinking_delta:
                on_thinking_delta("Checking valuation multiples.")
            if on_text_delta:
                on_text_delta("## 估值概览\n当前 PE 处于合理区间。")
            preview_seen.wait(timeout=5)
            return "## 估值概览\n当前 PE 处于合理区间。\n\n## 结论\n具备长期跟踪价值。"

        cell_info = {
            "row": 0, "page": "cn_dynamic", "table": "detail",
            "symbol": "SH601808", "name": "中海油服",
        }
        frames = []
        with (
            patch.object(self.mcp.FileInfo, "resolve_analysis_instrument", return_value=("cn", "SH601808")),
            patch("finance.utility.llm_client.get_llm_settings", return_value={}),
            patch("finance.utility.llm_client.load_llm_prompt", return_value="Analyze SH601808"),
            patch("finance.utility.llm_client.request_llm", side_effect=fake_request_llm),
            patch.object(table_callback, "show_full_dash_process", return_value=True),
        ):
            async for frame in table_callback.stream_mcp_analysis(cell_info, ""):
                frames.append(frame)
                if frame["status"] == "loading" and "估值概览" in frame.get("body", "") and "Checking valuation" in frame.get("thinking", ""):
                    preview_seen.set()

        self.assertEqual(frames[0]["status"], "starting")
        loading_frames = [f for f in frames if f["status"] == "loading"]
        self.assertTrue(loading_frames)
        # Verify live Markdown body preview and full thinking stream arrived during loading
        self.assertTrue(any("估值概览" in f.get("body", "") for f in loading_frames))
        self.assertTrue(any("Checking valuation multiples." in f.get("thinking", "") for f in loading_frames))

        final = frames[-1]
        self.assertEqual(final["status"], "success")
        self.assertTrue(final["stock_analysis"])
        self.assertEqual(final["header"], "Symbol: SH601808 Name: 中海油服:")
        self.assertIn("具备长期跟踪价值", final["body"])

    async def test_dash_backtest_table_without_run_id_passes_static_backtest_context_via_mcp(self):
        captured = {}

        def fake_custom_query(prompt, *, page, selected_symbol, query_context, on_text_delta=None,
                              on_progress=None, on_thinking_delta=None, on_reasoning_summary_delta=None):
            captured.update(prompt=prompt, page=page, selected_symbol=selected_symbol, query_context=query_context)
            if on_progress:
                on_progress("Query planner · Planning backtest query…")
            if on_text_delta:
                on_text_delta("回测持仓表现稳健。")
            return "回测持仓表现稳健，超额收益显著。"

        cell_info = {
            "row": 1,
            "page": "us",
            "table": "trade",
            "symbol": "NVDA",
            "name": "NVIDIA",
            "query_context": {
                "kind": "backtest",
                "run_id": None,
                "market": "us",
                "symbols": "NVDA,AAPL",
                "date": "2026-12-15",
            },
        }
        with (
            patch.object(self.mcp.FileInfo, "resolve_analysis_instrument", return_value=("us", "NVDA")),
            patch.object(custom_query, "run_custom_query", side_effect=fake_custom_query),
        ):
            frames = [frame async for frame in table_callback.stream_mcp_analysis(cell_info, "对比回测池内这两只股票表现")]

        self.assertEqual(captured["page"], "backtest")
        self.assertEqual(captured["selected_symbol"], "NVDA")
        self.assertEqual(captured["query_context"], {
            "kind": "backtest",
            "market": "us",
            "symbols": "NVDA,AAPL",
            "date": "2026-12-15",
            "run_id": None,
        })
        self.assertEqual(frames[-1]["status"], "success")
        self.assertFalse(frames[-1]["stock_analysis"])
        self.assertIn("超额收益显著", frames[-1]["body"])
