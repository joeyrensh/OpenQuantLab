"""Tests for the Dash table AI-analysis reload reconnect (streaming, not polling).

The reconnect reattaches to a still-running MCP job through ``watch_job`` -- a read-only
stream of the job's on-disk progress -- rather than polling ``get_job`` on a timer. These
cover the browser-independent core: ``stream_mcp_analysis`` in resume mode and the timed-out
branch, plus a guard that the old interval poller is gone for good. No live Dash app or real
MCP server is needed; the MCP client boundary is faked.
"""

import asyncio
from contextlib import asynccontextmanager
import inspect
from time import time as time_time
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from finance.dashreport.pages import table_callback


@asynccontextmanager
async def _fake_connect(_role, _account=None):
    yield object()


def _task(**overrides):
    task = {
        "status": "loading",
        "job_id": "job-1",
        "selection": {"symbol": "AAPL", "name": "Apple", "page": "us", "table": "detail"},
        "prompt": "",
        "header": "Symbol: AAPL Name: Apple:",
        "body": "已生成的半截内容",
        "thinking": "已经想过的内容",
        "progress": ["Searching fundamentals…"],
        "stock_analysis": True,
    }
    task.update(overrides)
    return task


class ResumeSignatureTest(TestCase):
    def test_stream_mcp_analysis_takes_resume_not_owner_epoch(self):
        params = inspect.signature(table_callback.stream_mcp_analysis).parameters
        self.assertIn("resume", params)
        self.assertNotIn("owner_epoch", params)

    def test_interval_poller_is_gone(self):
        # The 2s get_job poller and its owner/staleness helpers must no longer exist: a
        # reload now reconnects with a one-shot streaming callback, not a timer.
        for gone in ("_resume_should_poll", "resume_snapshot_from_job"):
            self.assertFalse(hasattr(table_callback, gone), gone)
        self.assertFalse(hasattr(table_callback, "HANDOFF_EPOCH"))
        self.assertFalse(hasattr(table_callback, "RESUME_POLL_SECONDS"))


class ReconnectStreamTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(table_callback, "connect_mcp", _fake_connect))
        self.enterContext(patch.object(table_callback, "show_full_dash_process", return_value=True))
        self.calls = []

    async def _collect(self, *args, **kwargs):
        frames = []
        async for frame in table_callback.stream_mcp_analysis(*args, **kwargs):
            frames.append(frame)
        return frames

    async def test_resume_reattaches_via_watch_without_submitting_a_new_job(self):
        async def fake_call_tool(session, tool, args, *, emit=None, watch=False):
            self.calls.append(tool)
            if tool == "watch_job":
                self.assertTrue(watch)
                self.assertEqual(args["job_id"], "job-1")
                self.assertTrue(args["stream_analysis"])
                if emit:
                    await emit("analysis_preview", {"text": "已生成的半截内容续写…"})
                return {"status": "done", "result": {"analysis": "最终结论"}}
            raise AssertionError(f"reconnect must never call {tool!r}")

        with patch.object(table_callback, "call_tool", fake_call_tool):
            task = _task()
            frames = await self._collect(
                task["selection"], "", account="dash-user-9", resume=task,
            )

        # No submit tool was ever called -- reconnect only watches the existing job.
        self.assertNotIn("submit_stock_analysis", self.calls)
        self.assertIn("watch_job", self.calls)
        # The first frame keeps the dead page's content (continuity), not a blank restart.
        first = frames[0]
        self.assertEqual(first["status"], "loading")
        self.assertEqual(first["body"], "已生成的半截内容")
        self.assertEqual(first["thinking"], "已经想过的内容")
        self.assertEqual(first["job_id"], "job-1")
        self.assertEqual(first["selection"], task["selection"])
        # The watch delta merged into the preview stream (real streaming, not a poll snapshot).
        self.assertTrue(any(f["status"] == "loading" and "续写" in f.get("body", "") for f in frames))
        # It streams through to the final answer.
        last = frames[-1]
        self.assertEqual(last["status"], "success")
        self.assertIn("最终结论", last["body"])
        self.assertEqual(last["job_id"], "job-1")

    async def test_resume_of_an_already_done_job_returns_its_answer(self):
        async def fake_call_tool(session, tool, args, *, emit=None, watch=False):
            self.calls.append(tool)
            # Job finished while the page was gone; watch returns the terminal state at once.
            return {"status": "done", "result": {"analysis": "断线期间已完成"}}

        with patch.object(table_callback, "call_tool", fake_call_tool):
            task = _task(body="")
            frames = await self._collect(task["selection"], "", account="u", resume=task)

        self.assertNotIn("submit_stock_analysis", self.calls)
        self.assertEqual(frames[-1]["status"], "success")
        self.assertIn("断线期间已完成", frames[-1]["body"])


    async def test_resume_failed_job_surfaces_the_reason_as_terminal(self):
        async def fake_call_tool(session, tool, args, *, emit=None, watch=False):
            return {"status": "failed", "error": "Missing API key in environment variable API_KEY"}

        with patch.object(table_callback, "call_tool", fake_call_tool):
            task = _task()
            frames = await self._collect(task["selection"], "", account="u", resume=task)

        self.assertEqual(frames[-1]["status"], "success")  # card closes, never hangs
        self.assertIn("Missing API key", frames[-1]["body"])

    async def test_custom_prompt_resume_watches_without_submitting(self):
        async def fake_call_tool(session, tool, args, *, emit=None, watch=False):
            self.calls.append(tool)
            if tool == "watch_job":
                return {"status": "done", "result": {"analysis": "对比结论"}}
            raise AssertionError("must not submit")

        with patch.object(table_callback, "call_tool", fake_call_tool):
            task = _task(prompt="对比这两只股票", stock_analysis=False)
            frames = await self._collect(
                task["selection"], "对比这两只股票", account="u", resume=task,
            )
        self.assertNotIn("submit_custom_research", self.calls)
        self.assertEqual(frames[-1]["status"], "success")
        self.assertIn("对比结论", frames[-1]["body"])
        self.assertFalse(frames[-1]["stock_analysis"])


class SubmitTimeoutStaysLoadingTest(IsolatedAsyncioTestCase):
    """A callback that times out mid-stream must NOT look dead: it stays loading with the
    job_id so the next page reload reconnects, instead of showing an unusable timeout card."""

    async def asyncSetUp(self):
        self.enterContext(patch.object(table_callback, "connect_mcp", _fake_connect))
        self.enterContext(patch.object(table_callback, "show_full_dash_process", return_value=True))

    async def test_timeout_hands_back_a_loading_task_carrying_the_job_id(self):
        cell = {"symbol": "SH601808", "name": "中海油服", "page": "cn_dynamic", "table": "detail"}

        async def slow_submit(session, tool, args, *, emit=None, watch=False):
            if tool == "watch_job":
                if emit:
                    await emit("analysis_preview", {"text": "部分预览"})
                await asyncio.sleep(5)  # never finishes within the timeout window
            return {"job_id": "job-timeout"}

        with (
            patch.object(table_callback, "call_tool", slow_submit),
            patch.object(table_callback, "AI_TIMEOUT_SECONDS", 0.3),
        ):
            frames = []
            async for frame in table_callback.stream_mcp_analysis(cell, "", account="u"):
                frames.append(frame)

        last = frames[-1]
        self.assertEqual(last["status"], "loading")            # not a dead "timeout" card
        self.assertEqual(last.get("job_id"), "job-timeout")    # reload can reconnect to it
        self.assertIn(table_callback.RESUME_REFRESH_HINT, last["body"])
        self.assertTrue(last["updated_ts"] <= time_time() + 1)

