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

from finance.dashreport.chat_state import ChatState
from finance.dashreport.gateway import readable_tool_error as gateway_readable_error
from finance.dashreport.pages import table_callback
from finance.mcp_service.jobs import Jobs, configured_job_capacities, displayable_error
from finance.utility import app_config, custom_query
from finance.utility.llm_client import LLMConfigurationError


class JobConcurrencyConfigTest(TestCase):
    def test_shared_config_declares_global_and_account_ceilings(self):
        # What matters is the wiring: the ceiling the MCP process enforces is the one the
        # shared section states. The shipped numbers live in TASK_LIMIT_DEFAULTS, so a
        # small-memory server that tunes conf/llm_config.yaml down does not break this.
        limits = app_config.get_task_limits()
        capacities = configured_job_capacities()
        self.assertEqual(capacities["analysis"], limits["global_concurrency"])
        self.assertEqual(capacities["cron"], limits["cron_concurrency"])
        self.assertEqual(limits["per_account_concurrency"],
                         app_config.TASK_LIMIT_DEFAULTS["per_account_concurrency"])
        self.assertEqual(app_config.TASK_LIMIT_DEFAULTS["global_concurrency"], 6)
        self.assertEqual(app_config.TASK_LIMIT_DEFAULTS["cron_concurrency"], 1)

        for invalid in (0, -1, True, "2"):
            with self.subTest(value=invalid), patch.object(
                app_config, "load_app_config",
                return_value={"mcp": {"analysis_concurrency": invalid}},
            ), self.assertRaises(ValueError):
                configured_job_capacities()

    def test_task_limits_prefer_tasks_section_over_deprecated_alias(self):
        defaults = dict(app_config.TASK_LIMIT_DEFAULTS)
        with patch.object(app_config, "load_app_config", return_value={"mcp": {}}):
            self.assertEqual(app_config.get_task_limits(), defaults)
        with patch.object(
            app_config, "load_app_config",
            return_value={"mcp": {"analysis_concurrency": 3, "cron_concurrency": 2}},
        ):
            self.assertEqual(app_config.get_task_limits(),
                             {**defaults, "global_concurrency": 3, "cron_concurrency": 2})
        with patch.object(
            app_config, "load_app_config",
            return_value={"tasks": {"global_concurrency": 5}, "mcp": {"analysis_concurrency": 3}},
        ):
            self.assertEqual(app_config.get_task_limits(), {**defaults, "global_concurrency": 5})

    def test_task_limits_reject_invalid_or_unsatizable_values(self):
        for invalid in (0, -1, True, "2", None):
            with self.subTest(value=invalid), patch.object(
                app_config, "load_app_config",
                return_value={"tasks": {"per_account_concurrency": invalid}},
            ), self.assertRaises(ValueError):
                app_config.get_task_limits()
        with patch.object(
            app_config, "load_app_config",
            return_value={"tasks": {"per_account_concurrency": 4, "global_concurrency": 2}},
        ), self.assertRaises(ValueError):
            app_config.get_task_limits()

    def test_shipped_config_shares_one_task_limit_between_dash_and_mcp(self):
        limits = app_config.get_task_limits()
        # Every knob Dash, the chat and MCP read must exist in the one shipped section, so
        # tuning the server stays a single-file edit instead of a code hunt.
        self.assertEqual(sorted(limits), sorted(app_config.TASK_LIMIT_DEFAULTS))
        for key, value in limits.items():
            with self.subTest(key=key):
                self.assertTrue(type(value) is int and value >= 1, limits)
        # An account may never hold the whole pool by itself, and a scheduled rerun stays
        # narrower than the analysis pool it shares the process with.
        self.assertLessEqual(limits["per_account_concurrency"], limits["global_concurrency"])
        self.assertLessEqual(limits["cron_concurrency"], limits["global_concurrency"])

    def test_the_gateway_strips_the_kernel_error_framing(self):
        # The kernel wraps a refusal once per nested call. The reader needs the sentence,
        # not the framing, and an empty reply must not turn into an empty card.
        self.assertEqual(
            gateway_readable_error(
                "Error executing tool submit_stock_analysis: This account already has 2 task(s) running"
            ),
            "This account already has 2 task(s) running",
        )
        self.assertEqual(
            gateway_readable_error(
                "Error executing tool submit_chat_confirmation: Error executing tool submit_backtest: Backtest capacity is full."
            ),
            "Backtest capacity is full.",
        )
        self.assertEqual(
            gateway_readable_error(
                "Error executing tool submit_chat_confirmation: "
                "Scheduled-job concurrency is limiting this backtest: "
                "2/2 scheduled job(s) are active "
                "(scheduled jobs and backtests are mutually exclusive). "
                "Wait for the scheduled job(s) to finish."
            ),
            "Scheduled-job concurrency is limiting this backtest: "
            "2/2 scheduled job(s) are active "
            "(scheduled jobs and backtests are mutually exclusive). "
            "Wait for the scheduled job(s) to finish.",
        )
        self.assertEqual(gateway_readable_error(None), "")

    def test_planner_concurrency_comes_from_the_shared_task_section(self):
        # The chat planner is the memory-heavy stage, so its ceiling lives in the one
        # section that governs every other task limit instead of a code constant.
        limits = app_config.get_task_limits()
        self.assertEqual(limits["planner_slots"], 2)
        with patch.object(app_config, "load_app_config",
                          return_value={"tasks": {"planner_slots": 1}}):
            self.assertEqual(app_config.get_task_limits()["planner_slots"], 1)
        for invalid in (0, -3, "2", True, None):
            with self.subTest(value=invalid), patch.object(
                app_config, "load_app_config",
                return_value={"tasks": {"planner_slots": invalid}},
            ), self.assertRaises(ValueError):
                app_config.get_task_limits()

    def test_two_analysis_jobs_run_concurrently_and_third_is_bounded(self):
        with TemporaryDirectory() as tmp:
            # quota=None keeps the account ceiling out of this check: the global
            # ceiling is what is under scrutiny, and no account database is touched.
            jobs = Jobs(Path(tmp), capacities={"analysis": 2, "cron": 1}, quota=None)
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

    def test_chart_rendering_bounds_concurrent_requests(self):
        import concurrent.futures
        import json
        from types import SimpleNamespace
        import mcp_service.charts as charts

        active = {"count": 0, "maximum": 0}
        calls = threading.Lock()

        def run(*_args, **_kwargs):
            with calls:
                active["count"] += 1
                active["maximum"] = max(active["maximum"], active["count"])
            time.sleep(0.05)
            with calls:
                active["count"] -= 1
            payload = {"figure": {"data": [], "layout": {}}, "as_of": "2027-01-02"}
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload))

        with patch.object(charts.subprocess, "run", side_effect=run):
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda args: charts.render_in_worker(*args), [
                    ("backtest", "annual_return", "a" * 32, None, None, "light", None),
                    ("backtest", "kline", "a" * 32, "INTC", None, "light", None),
                    ("backtest", "annual_return", "a" * 32, None, None, "dark", None),
                    ("backtest", "kline", "a" * 32, "MSFT", None, "dark", None),
                ]))

        self.assertEqual(active["maximum"],
                         app_config.get_config_int("charts", "render_concurrency", 2, maximum=4))
        self.assertEqual(len(results), 4)

    def test_mobile_chat_kline_slider_moves_below_volume_only(self):
        html = (Path("mcp_service/chart.html").read_text(encoding="utf-8"))
        self.assertIn("sliderThicknessMobile: 0.045", html)
        self.assertIn('"xaxis.rangeslider.visible": true', html)
        self.assertIn('"xaxis2.rangeslider.visible": false', html)
        self.assertNotIn("transform: translateY(", html)
        self.assertIn('plot.style.visibility = "hidden"', html)
        self.assertNotIn('patch["margin.b"]', html)

    def test_account_ceiling_refuses_before_the_global_one(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {"OPENQUANT_DASH_AUTH_DB": str(root / "auth.sqlite3")}):
                jobs = Jobs(
                    root / "jobs", capacities={"analysis": 4, "cron": 1}, quota=ChatState(),
                )
                jobs.per_account_limit = 1
                started = threading.Event()
                release = threading.Event()

                def blocking(_job_id, _progress):
                    started.set()
                    release.wait(timeout=10)
                    return {"analysis": "Complete"}

                first = jobs.start("analysis", "acct-a", blocking)
                self.assertTrue(started.wait(timeout=5))
                # The global pool still has room, so this refusal is the account's own.
                with self.assertRaisesRegex(ValueError, r"This account already has 1 task"):
                    jobs.start("analysis", "acct-a", blocking)
                second = jobs.start("analysis", "acct-b", blocking)
                self.assertEqual(second["status"], "queued")

                release.set()
                jobs.executor.shutdown(wait=True)
                self.assertEqual(jobs.get(first["job_id"], "acct-a")["status"], "done")
                self.assertEqual(jobs.get(second["job_id"], "acct-b")["status"], "done")
                # Each finished job released the slot it held for its account.
                self.assertEqual(jobs.quota.active_task_count("acct-a"), 0)
                self.assertEqual(jobs.quota.active_task_count("acct-b"), 0)

    def test_job_records_are_not_readable_across_accounts(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {"OPENQUANT_DASH_AUTH_DB": str(root / "auth.sqlite3")}):
                jobs = Jobs(root / "jobs", capacities={"analysis": 2, "cron": 1}, quota=ChatState())
                # A token names a role, so without the account claim every user of
                # that role shared one owner and could read each other's results.
                done = jobs.start("analysis", "acct-a", lambda _job_id, _progress: {"analysis": "private"})
                jobs.executor.shutdown(wait=True)
                self.assertEqual(jobs.get(done["job_id"], "acct-a")["status"], "done")
                self.assertEqual(jobs.get(done["job_id"], "acct-b")["status"], "not_found")

    def test_a_failed_analysis_keeps_the_reason_the_reader_can_act_on(self):
        with TemporaryDirectory() as tmp:
            jobs = Jobs(Path(tmp), capacities={"analysis": 2, "cron": 1}, quota=None)

            def broken(_job_id, _progress):
                raise LLMConfigurationError("Missing API key in environment variable API_KEY")

            failed = jobs.start("analysis", "acct-a", broken)
            jobs.executor.shutdown(wait=True)
            state = jobs.get(failed["job_id"], "acct-a")
            self.assertEqual(state["status"], "failed")
            # Requirement: a bad credential names itself instead of hiding in the journal.
            self.assertEqual(state["error"], "Missing API key in environment variable API_KEY")

    def test_internal_faults_and_key_material_stay_out_of_the_task_card(self):
        with TemporaryDirectory() as tmp:
            jobs = Jobs(Path(tmp), capacities={"analysis": 2, "cron": 1}, quota=None)

            def crash(_job_id, _progress):
                raise IndexError("row 7 is out of range")

            failed = jobs.start("analysis", "acct-a", crash)
            jobs.executor.shutdown(wait=True)
            self.assertEqual(jobs.get(failed["job_id"], "acct-a")["error"],
                             "IndexError; see service journal")
            # A displayable message is still scrubbed of anything key-shaped.
            message = displayable_error(ValueError("auth failed api_key=sk-ABCDEFGHIJKLMNOP1234"))
            self.assertIn("auth failed", message)
            self.assertNotIn("sk-ABCDEFGHIJKLMNOP1234", message)

    def test_cron_stays_serial_and_outside_the_account_quota(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {"OPENQUANT_DASH_AUTH_DB": str(root / "auth.sqlite3")}):
                jobs = Jobs(root / "jobs", capacities={"analysis": 4, "cron": 1}, quota=ChatState())
                release = threading.Event()
                started = threading.Event()

                def blocking_cron(_job_id, _progress):
                    started.set()
                    release.wait(timeout=10)
                    return {"status": "ok"}

                first = jobs.start("cron", "admin", blocking_cron)
                self.assertTrue(started.wait(timeout=5))
                with self.assertRaisesRegex(ValueError, "Another cron job is running"):
                    jobs.start("cron", "admin", blocking_cron)
                # Scheduled reruns do not consume the account task quota.
                self.assertEqual(jobs.quota.active_task_count("admin"), 0)
                release.set()
                jobs.executor.shutdown(wait=True)
                self.assertEqual(jobs.get(first["job_id"], "admin")["status"], "done")

    def test_two_cron_jobs_run_concurrently_and_third_is_bounded(self):
        with TemporaryDirectory() as tmp:
            jobs = Jobs(
                Path(tmp) / "jobs",
                capacities={"analysis": 4, "cron": 2},
                quota=None,
            )
            started = threading.Barrier(3, timeout=5)
            release = threading.Event()

            def blocking_cron(_job_id, _progress):
                started.wait()
                release.wait(timeout=5)
                return {"status": "ok"}

            first = jobs.start("cron", "admin", blocking_cron)
            second = jobs.start("cron", "admin", blocking_cron)
            started.wait()

            with self.assertRaisesRegex(
                ValueError,
                r"Maximum concurrent cron jobs \(2\)",
            ):
                jobs.start("cron", "admin", blocking_cron)

            release.set()
            jobs.executor.shutdown(wait=True)
            self.assertEqual(jobs.get(first["job_id"], "admin")["status"], "done")
            self.assertEqual(jobs.get(second["job_id"], "admin")["status"], "done")

    def test_cron_rerun_mirrors_output_to_fixed_and_job_logs(self):
        from types import SimpleNamespace
        from finance.mcp_service import server

        class FakeProcess:
            returncode = 0

            def __init__(self, *args, **kwargs):
                kwargs["stdout"].write(b"scheduled output\n")

            def poll(self):
                return 0

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = SimpleNamespace(directory=root / "jobs")
            jobs.directory.mkdir()
            with patch.object(server, "FINANCE_ROOT", root), \
                 patch.object(server, "JOBS", jobs), \
                 patch.object(server.subprocess, "Popen", FakeProcess):
                result = server.execute_cron_process(
                    "a" * 32,
                    "cn_proxy",
                    ["python", "-u", str(root / "proxy/fetch_cn_proxies.py")],
                    lambda _message: None,
                )

            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(
                (root / "proxy/cn_proxy.log").read_text(encoding="utf-8"),
                "scheduled output\n",
            )
            self.assertEqual(
                (jobs.directory / ("a" * 32 + ".log")).read_text(encoding="utf-8"),
                "scheduled output\n",
            )


class DashMCPStreamingAnalysisTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Jobs resolve the account task quota lazily, so the account database must
        # point at this scratch directory for the whole test rather than only while
        # the MCP module is imported; otherwise the suite would open the live
        # /var/lib/openquantlab-dash database.
        self.enterContext(patch.dict(os.environ, {
            "OPENQUANT_DASH_AUTH_DB": str(Path(self.tmp.name) / "auth.sqlite3"),
        }))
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

        self.connections = []

        @asynccontextmanager
        async def inprocess_connect_mcp(_role, _account=None):
            self.connections.append((_role, _account))
            subapp = self.mcp.APPS["superadmin"]
            rejection = None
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
                            try:
                                yield session
                            except Exception as exc:
                                # Mirror gateway.connect_mcp: an application error raised by
                                # the caller must not unwind through the session's task group,
                                # or it arrives as "unhandled errors in a TaskGroup" instead of
                                # the reason the reader has to see.
                                rejection = exc
            if rejection is not None:
                raise rejection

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
            patch("finance.utility.llm_client.get_llm_settings", return_value={}),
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

    async def test_dash_analysis_forwards_the_signed_in_account_to_mcp(self):
        def fake_request_llm(_settings, _prompt, **_kwargs):
            return "Analysis body."

        cell_info = {"row": 0, "page": "cn_dynamic", "table": "detail", "symbol": "SH601808", "name": "中海油服"}
        with (
            patch.object(self.mcp.FileInfo, "resolve_analysis_instrument", return_value=("cn", "SH601808")),
            patch("finance.utility.llm_client.get_llm_settings", return_value={}),
            patch("finance.utility.llm_client.load_llm_prompt", return_value="Analyze SH601808"),
            patch("finance.utility.llm_client.request_llm", side_effect=fake_request_llm),
            patch.object(table_callback, "show_full_dash_process", return_value=False),
        ):
            frames = [frame async for frame in table_callback.stream_mcp_analysis(
                cell_info, "", account="dash-user-9",
            )]
        self.assertEqual(frames[-1]["status"], "success")
        self.assertEqual(self.connections[0], ("admin", "dash-user-9"))

    async def test_dash_analysis_names_a_missing_key_without_buying_a_task(self):
        cell_info = {"row": 0, "page": "cn_dynamic", "table": "detail", "symbol": "SH601808", "name": "中海油服"}

        def unconfigured(_feature):
            raise LLMConfigurationError("Missing API key in environment variable API_KEY")

        with (
            patch.object(self.mcp.FileInfo, "resolve_analysis_instrument", return_value=("cn", "SH601808")),
            patch("finance.utility.llm_client.get_llm_settings", side_effect=unconfigured),
        ):
            frames = [frame async for frame in table_callback.stream_mcp_analysis(
                cell_info, "", account="dash-user-9",
            )]

        # The card still closes with its body filled in: the page never hangs or blanks.
        self.assertEqual(frames[-1]["status"], "success")
        self.assertIn("Missing API key in environment variable API_KEY", frames[-1]["body"])
        # And the submission failed before a job existed, so no slot was ever held.
        self.assertEqual(list((Path(self.tmp.name) / "jobs").glob("*.json")), [])

    async def test_an_over_quota_refusal_keeps_its_reason_on_the_wire(self):
        # Requirement: passing an account's ceiling has to say so, not shrug. The MCP
        # kernel turns any exception that is not a ToolError into "Error executing tool
        # <name>", so the refusal must be converted at the tool boundary or the reason
        # never leaves the server and the card cannot show it.
        from mcp.server.mcpserver.exceptions import ToolError

        started, release = threading.Event(), threading.Event()

        def blocked(_settings, _prompt, **_kwargs):
            started.set()
            release.wait(timeout=10)
            return "Analysis body."

        self.mcp.JOBS.per_account_limit = 1
        token = self.mcp.IDENTITY.set(self.mcp.Identity("dash-admin", "superadmin", "quota-account"))
        try:
            with (
                patch.object(self.mcp.FileInfo, "resolve_analysis_instrument", return_value=("cn", "SH601808")),
                patch("finance.utility.llm_client.get_llm_settings", return_value={}),
                patch("finance.utility.llm_client.load_llm_prompt", return_value="Analyze SH601808"),
                patch("finance.utility.llm_client.request_llm", side_effect=blocked),
            ):
                first = self.mcp.submit_stock_analysis(symbol="SH601808", view="cn_dynamic")
                self.assertIn("job_id", first)
                self.assertTrue(started.wait(timeout=5))
                with self.assertRaises(ToolError) as caught:
                    self.mcp.submit_stock_analysis(symbol="SH600845", view="cn_dynamic")
                release.set()
        finally:
            self.mcp.IDENTITY.reset(token)
            self.mcp.JOBS.executor.shutdown(wait=True)
        self.assertIn("This account already has 1 task(s) running", str(caught.exception))
        # The account slot came back with the finished job instead of leaking.
        self.assertEqual(self.mcp.JOBS.quota.active_task_count("quota-account"), 0)

    def test_mcp_only_trusts_the_account_claim_from_the_loopback(self):
        def scope(host, account=None):
            headers = [(b"host", host), (b"authorization", b"Bearer fixture-admin")]
            if account is not None:
                headers.append((b"x-openquant-account", account))
            return {"headers": headers}

        local = self.mcp.identity_from(scope(b"127.0.0.1", b"dash-user-9"), True)
        self.assertEqual((local.account, local.owner), ("dash-user-9", "dash-user-9"))
        # A caller arriving on the public address cannot choose which account owns
        # its tasks, so it stays grouped by its token like before.
        public = self.mcp.identity_from(scope(b"203.0.113.7", b"dash-user-9"), False)
        self.assertEqual((public.account, public.owner), ("", "dash-admin"))
        # Anything that is not a plain identifier is dropped instead of trusted.
        for forged in (b"a b", b"a/b", b"", b"dash.user"):
            with self.subTest(value=forged):
                self.assertEqual(self.mcp.identity_from(scope(b"127.0.0.1", forged), True).account, "")
