"""Exercise the Chat HTTP routes with an isolated MCP transport and state."""

import asyncio
from contextlib import asynccontextmanager
from inspect import getclosurevars
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from finance.dashreport import chat, gateway
from finance.utility.task_stream import CRON_LOG_PREFIX, SCHEDULED_LOG_STATE_PREFIX


ORIGIN = "https://chat.test"
PREVIEW = "a" * 32
BACKTEST = "b" * 32
SECOND_PREVIEW = "c" * 32
ANALYSIS = "d" * 32
FIRST_TAB = "1" * 32
SECOND_TAB = "2" * 32


class ScheduledLogStreamingTest(unittest.TestCase):
    def test_scheduled_watch_forwards_running_state_and_log_before_completion(self):
        running = {"task": "cn_stock", "source": "cn.log", "status": "running"}
        snapshot = {"offset": 42, "text": "doing task: 15%"}
        complete = {**running, "status": "done"}

        async def call_tool(name, arguments, *, read_timeout_seconds, progress_callback):
            self.assertEqual((name, arguments), ("watch_scheduled_strategy_log", {"task": "cn_stock"}))
            await progress_callback(1, None, SCHEDULED_LOG_STATE_PREFIX + json.dumps(running))
            await progress_callback(2, None, CRON_LOG_PREFIX + json.dumps(snapshot))
            return SimpleNamespace(is_error=False, structured_content=complete)

        @asynccontextmanager
        async def connect(role):
            self.assertEqual(role, "admin")
            yield SimpleNamespace(call_tool=call_tool)

        with TemporaryDirectory() as root, patch.dict(
            os.environ, {"OPENQUANT_DASH_AUTH_DB": str(Path(root) / "auth.sqlite3")},
        ), patch.object(gateway, "connect_mcp", connect):
            app = FastAPI()
            gateway.register_mobile_chat(app, lambda: {"role": "admin", "sid": "log-test"})
            with TestClient(app, base_url=ORIGIN) as browser:
                response = browser.get(chat.PREFIX + "/scheduled-logs/cn_stock/events")

        self.assertEqual(response.status_code, 200)
        events = []
        for block in response.text.strip().split("\n\n"):
            event, data = block.splitlines()
            if event != "event: tool":
                events.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
        self.assertEqual(events, [("state", running), ("cron_log", snapshot), ("complete", complete)])

    def test_missing_watch_id_does_not_follow_a_later_run(self):
        with TemporaryDirectory() as root, patch.dict(
            os.environ, {"OPENQUANT_DASH_AUTH_DB": str(Path(root) / "auth.sqlite3")},
        ), patch.object(gateway, "connect_mcp") as connect:
            app = FastAPI()
            gateway.register_mobile_chat(app, lambda: {"role": "admin", "sid": "log-test"})
            with TestClient(app, base_url=ORIGIN) as browser:
                response = browser.get(
                    chat.PREFIX + "/scheduled-logs/cn_stock/events",
                    params={"watch_id": "f" * 32, "after": 2},
                )

        self.assertEqual(response.status_code, 200)
        self.assertIn("event: unavailable", response.text)
        connect.assert_not_called()


class ScheduledLogResumeTest(unittest.IsolatedAsyncioTestCase):
    async def test_resume_replays_only_events_after_the_cursor(self):
        finish_run = asyncio.Event()
        initial_log = asyncio.Event()
        watch_calls = []
        received = []

        async def watch(emit):
            watch_calls.append(True)
            await emit("state", {"status": "running"})
            await emit("cron_log", {"text": "first"})
            await finish_run.wait()
            await emit("cron_log", {"text": "second"})
            await emit("complete", {"status": "done"})

        async def collect(event, data):
            received.append((event, data))
            if event == "cron_log":
                initial_log.set()

        subscription = gateway.ScheduledLogWatch(watch, lambda: None)
        try:
            client = asyncio.create_task(subscription.replay(0, collect))
            await asyncio.wait_for(initial_log.wait(), 1)
            client.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await client
            self.assertFalse(subscription.task.done())

            finish_run.set()
            await asyncio.wait_for(subscription.task, 1)
            await asyncio.wait_for(subscription.replay(received[-1][1]["cursor"], collect), 1)
            self.assertEqual(received, [
                ("state", {"status": "running", "cursor": 1}),
                ("cron_log", {"text": "first", "cursor": 2}),
                ("cron_log", {"text": "second", "cursor": 3}),
                ("complete", {"status": "done", "cursor": 4}),
            ])
            self.assertEqual(len(watch_calls), 1)
        finally:
            subscription.expiry.cancel()
            subscription.task.cancel()


class ChatTaskRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.env = {"OPENQUANT_DASH_AUTH_DB": str(Path(temporary) / "auth.sqlite3")}
        self.enterContext(patch.dict(os.environ, self.env))
        self.enterContext(patch.object(gateway, "connect_mcp", self.connect))
        self.enterContext(patch.object(gateway, "call_tool", self.tool))
        self.receipts = {}
        self.writes = []
        self.drop_reply = False
        self.receipts_offline = False
        self.status = {BACKTEST: "running", ANALYSIS: "done"}

    @asynccontextmanager
    async def connect(self, role):
        yield role

    async def tool(self, role, name, arguments=None, **kwargs):
        arguments = arguments or {}
        if name in ("submit_backtest", "submit_analysis", "submit_chat_confirmation"):
            action = arguments.get("action", name)
            submission = arguments.get("submission_id")
            if existing := self.receipts.get(submission):
                return existing
            if action == "submit_backtest":
                result = {"run_id": BACKTEST, "status": "queued"}
            elif action == "submit_analysis":
                result = {"job_id": ANALYSIS, "kind": "analysis", "status": "queued"}
            else:
                raise AssertionError(action)
            self.writes.append(action)
            if submission is None:
                if self.drop_reply:
                    raise chat.MCPServiceError("Accepted upstream, reply lost")
                return result
            receipt = {"submission_id": submission, "action": action, "status": "accepted", "result": result}
            self.receipts[submission] = receipt
            if self.drop_reply:
                raise chat.MCPServiceError("Accepted upstream, reply lost")
            return receipt
        if name == "get_chat_submission":
            if self.receipts_offline:
                raise chat.MCPServiceError("Temporarily unavailable")
            submission = arguments["submission_id"]
            return self.receipts.get(submission) or {"submission_id": submission, "status": "not_found"}
        if name in ("get_backtest", "get_job"):
            job_id = arguments.get("run_id") or arguments["job_id"]
            return {"status": self.status[job_id], "result": {}}
        raise AssertionError(name)

    def browser(self, *, sid="session-one", user_id="account-one", role="admin"):
        server = FastAPI()
        chat.register_mobile_chat(server, lambda: {"role": role, "user_id": user_id, "sid": sid})
        return self.enterContext(TestClient(server, base_url=ORIGIN))

    def preview(self, browser, preview_id=PREVIEW, *, action="submit_backtest", conversation_id=None):
        route = next(route for route in browser.app.routes if route.path == chat.PREFIX + "/confirm")
        pending_for = getclosurevars(route.endpoint).nonlocals["pending_for"]
        pending = getclosurevars(pending_for).nonlocals["pending"]
        identity = browser.get(chat.PREFIX + "/session").json().get("identity", "session-one")
        args = {"market": "us", "symbols": ["SE"]} if action == "submit_backtest" else {"kind": "stock_analysis"}
        owner = chat.conversation_owner(identity, conversation_id)
        pending[owner] = chat.Pending(preview_id, action, args, monotonic() + 300, {}, "light")

    def confirm(self, browser, preview_id=PREVIEW, *, conversation_id=None):
        return browser.post(chat.PREFIX + "/confirm", json={"id": preview_id, "conversation_id": conversation_id},
                            headers={"origin": ORIGIN})

    def test_dash_restart_recovers_multiple_jobs_and_enforces_ownership(self):
        browser = self.browser()
        self.preview(browser)
        self.assertEqual(self.confirm(browser).json()["job"]["job_id"], BACKTEST)
        self.preview(browser, SECOND_PREVIEW, action="submit_analysis")
        self.assertEqual(self.confirm(browser, SECOND_PREVIEW).json()["job"]["job_id"], ANALYSIS)
        reloaded = self.browser()
        job_url = chat.PREFIX + "/jobs/" + BACKTEST
        self.assertEqual(reloaded.get(chat.PREFIX + "/session").status_code, 200)
        self.assertEqual(reloaded.get(job_url).json().get("status"), "running")
        self.assertEqual(
            {item["job_id"]: item["status"] for item in reloaded.get(chat.PREFIX + "/jobs").json()["jobs"]},
            {BACKTEST: "running", ANALYSIS: "done"},
        )
        for foreign in (self.browser(sid="session-two"), self.browser(user_id="account-two")):
            self.assertEqual(foreign.get(job_url).status_code, 404)
            self.assertEqual(foreign.get(chat.PREFIX + "/jobs").json()["jobs"], [])
        self.assertEqual(self.writes.count("submit_backtest"), 1)

    def test_lost_confirmation_response_reconciles_after_restart(self):
        browser = self.browser()
        self.preview(browser)
        self.drop_reply = self.receipts_offline = True
        submitted = self.confirm(browser)
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(submitted.json()["status"], "unknown")
        self.assertEqual(self.writes, ["submit_backtest"])

        reloaded = self.browser()
        self.receipts_offline = False
        recovered = reloaded.get(chat.PREFIX + "/submissions/" + PREVIEW)
        self.assertEqual(recovered.json()["status"], "accepted", recovered.text)
        self.assertEqual(recovered.json()["job"]["job_id"], BACKTEST)
        self.assertEqual(self.confirm(reloaded).json()["job"]["job_id"], BACKTEST)
        self.assertEqual(reloaded.get(chat.PREFIX + "/jobs/" + BACKTEST).json()["status"], "running")
        self.assertEqual(self.writes, ["submit_backtest"])

    def test_duplicate_confirmation_returns_the_original_receipt(self):
        browser = self.browser()
        self.preview(browser)
        first = self.confirm(browser)
        second = self.confirm(browser)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json(), first.json())
        self.assertEqual(self.writes, ["submit_backtest"])

    def test_other_tab_cannot_restore_or_submit_the_first_tabs_preview_or_job(self):
        browser = self.browser()
        first = {"conversation_id": FIRST_TAB}
        second = {"conversation_id": SECOND_TAB}
        self.preview(browser, conversation_id=FIRST_TAB)
        self.preview(browser, SECOND_PREVIEW, action="submit_analysis", conversation_id=SECOND_TAB)
        conversation_url = chat.PREFIX + "/conversation"
        self.assertEqual(browser.get(conversation_url, params=first).json()["confirmation"]["id"], PREVIEW)
        self.assertEqual(browser.get(conversation_url, params=second).json()["confirmation"]["id"], SECOND_PREVIEW)
        self.assertEqual(self.confirm(browser, conversation_id=SECOND_TAB).status_code, 409)
        self.assertEqual(self.writes, [])
        submitted = self.confirm(browser, conversation_id=FIRST_TAB)
        self.assertEqual(submitted.json()["job"]["job_id"], BACKTEST)
        self.assertEqual(browser.get(conversation_url, params=first).json(), {})
        self.assertEqual(browser.get(conversation_url, params=second).json()["confirmation"]["id"], SECOND_PREVIEW)
        self.assertEqual(self.confirm(browser, conversation_id=FIRST_TAB).json(), submitted.json())
        reloaded = self.browser()
        for path in (f"/submissions/{PREVIEW}", f"/jobs/{BACKTEST}"):
            self.assertEqual(reloaded.get(chat.PREFIX + path, params=first).status_code, 200)
            self.assertEqual(reloaded.get(chat.PREFIX + path, params=second).status_code, 404)
        job_list = chat.PREFIX + "/jobs"
        self.assertEqual(reloaded.get(job_list, params=first).json()["jobs"][0]["job_id"], BACKTEST)
        self.assertEqual(reloaded.get(job_list, params=second).json()["jobs"], [])
        self.assertEqual(reloaded.get(job_list).json()["jobs"], [])
        self.assertEqual(self.writes, ["submit_backtest"])


if __name__ == "__main__":
    unittest.main()
