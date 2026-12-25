"""Exercise the Chat HTTP routes with an isolated MCP transport and state."""

import asyncio
from contextlib import asynccontextmanager
from inspect import getclosurevars
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from finance.dashreport import chat, gateway
from finance.utility import app_config
from finance.utility.llm_client import LLMConfigurationError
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
        async def connect(role, account=None):
            self.assertEqual(role, "admin")
            yield SimpleNamespace(call_tool=call_tool)

        with TemporaryDirectory() as root, patch.dict(
            os.environ, {"OPENQUANT_DASH_AUTH_DB": str(Path(root) / "auth.sqlite3")},
        ), patch.object(gateway, "connect_mcp", connect):
            app = FastAPI()
            gateway.register_mobile_chat(app, lambda: {"role": "admin", "sid": "log-test", "user_id": "log-account"})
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
            gateway.register_mobile_chat(app, lambda: {"role": "admin", "sid": "log-test", "user_id": "log-account"})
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
        self.charts = []
        self.drop_reply = False
        self.receipts_offline = False
        self.status = {BACKTEST: "running", ANALYSIS: "done"}
        self.mcp_connections = []

    @asynccontextmanager
    async def connect(self, role, account=None):
        # MCP must be told which signed-in account this is, because the token it
        # authenticates with only names the role.
        self.mcp_connections.append((role, account))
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
        if name == "get_chart":
            # A re-rendered chart always mints a fresh short-lived view, which is the whole
            # reason a second device re-requests it instead of replaying a stored link.
            self.charts.append(arguments)
            return {"view": arguments.get("view"), "kind": arguments.get("kind"),
                    "view_url": "http://127.0.0.1:8901/charts/" + "c" * 32, "expires_in_seconds": 900}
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
        owner = identity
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
        # A task belongs to the account, so a second browser or device on the same
        # account keeps recovering the same runs.
        second_device = self.browser(sid="session-two")
        self.assertEqual(second_device.get(job_url).json().get("status"), "running")
        self.assertEqual(
            {item["job_id"]: item["status"] for item in second_device.get(chat.PREFIX + "/jobs").json()["jobs"]},
            {BACKTEST: "running", ANALYSIS: "done"},
        )
        # Another account sees nothing, on any device.
        for foreign in (self.browser(user_id="account-two"),
                        self.browser(user_id="account-two", sid="session-two")):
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

    def test_confirmation_and_jobs_follow_the_account_across_tabs(self):
        # A preview and its tasks belong to the account, so a second tab, a reload
        # or another device of the same account continues the same work, while a
        # different account still sees nothing.
        browser = self.browser()
        first = {"conversation_id": FIRST_TAB}
        second = {"conversation_id": SECOND_TAB}
        self.preview(browser, conversation_id=FIRST_TAB)
        conversation_url = chat.PREFIX + "/conversation"
        self.assertEqual(browser.get(conversation_url, params=first).json()["confirmation"]["id"], PREVIEW)
        self.assertEqual(browser.get(conversation_url, params=second).json()["confirmation"]["id"], PREVIEW)
        self.assertEqual(self.confirm(browser, conversation_id=FIRST_TAB).json()["job"]["job_id"], BACKTEST)
        self.assertEqual(self.confirm(browser, conversation_id=SECOND_TAB).json(),
                         self.confirm(browser, conversation_id=FIRST_TAB).json())
        self.assertEqual(self.writes, ["submit_backtest"])
        # The chat told MCP which account it was acting for, not just its role.
        self.assertIn(("admin", "account-one"), self.mcp_connections)

        reloaded = self.browser()
        job_list = chat.PREFIX + "/jobs"
        for params in (first, second, {}):
            for path in (f"/submissions/{PREVIEW}", f"/jobs/{BACKTEST}"):
                self.assertEqual(reloaded.get(chat.PREFIX + path, params=params).status_code, 200)
            self.assertEqual(reloaded.get(job_list, params=params).json()["jobs"][0]["job_id"], BACKTEST)
        self.assertEqual(reloaded.get(job_list).json()["jobs"][0]["job_id"], BACKTEST)

        second_device = self.browser(sid="session-two")
        self.assertEqual(second_device.get(chat.PREFIX + f"/jobs/{BACKTEST}").json()["status"], "running")

        stranger = self.browser(user_id="account-two")
        self.assertEqual(stranger.get(chat.PREFIX + f"/jobs/{BACKTEST}").status_code, 404)
        self.assertEqual(stranger.get(job_list).json()["jobs"], [])
        # The restore endpoint now answers with the account's kept rounds as well.
        # A different account still sees nothing: no rounds and no ordered history entries.
        self.assertEqual(stranger.get(conversation_url, params=first).json(), {"turns": [], "entries": []})


    def test_llm_credentials_never_take_the_chat_offline(self):
        # Requirement: a missing key may fail one reply, never the page or the sign-in.
        self.enterContext(patch.object(
            gateway, "get_llm_settings",
            side_effect=LLMConfigurationError("Missing API key in environment variable API_KEY"),
        ))
        browser = self.browser()
        self.assertEqual(browser.get(chat.PREFIX).status_code, 200)
        self.assertEqual(browser.get(chat.PREFIX + "/session").status_code, 200)
        reply = browser.post(chat.PREFIX + "/messages", headers={"origin": ORIGIN},
                             json={"text": "筛一下美股半导体"})
        self.assertEqual(reply.status_code, 503, reply.text)
        self.assertIn("Missing API key in environment variable API_KEY", reply.text)
        self.assertEqual(self.writes, [])


    def test_planner_slots_follow_the_shared_configuration(self):
        # The registered chat process limits planning to the configured ceiling rather
        # than a number baked into the code, so a small server can lower it in one file.
        self.enterContext(patch.object(gateway, "get_task_limits",
                                       return_value=dict(app_config.TASK_LIMIT_DEFAULTS, planner_slots=1)))
        server = FastAPI()
        chat.register_mobile_chat(server, lambda: {"role": "admin", "sid": "slots", "user_id": "account-one"})
        with TestClient(server, base_url=ORIGIN) as browser:
            route = next(item for item in browser.app.routes if item.path == chat.PREFIX + "/messages")
            planner = getclosurevars(route.endpoint).nonlocals["execute_message"]
            slots = getclosurevars(planner).nonlocals["planner_slots"]
            self.assertEqual(slots._value, 1)


    def state_card(self, owner="account-one", *, identifier=PREVIEW, minutes=5,
                   action="submit_backtest", turns=None):
        """Write a preview card into the account state, as a previous process left it."""
        card = chat.Pending(
            identifier, action, {"market": "us", "symbols": ["NVDA"]},
            monotonic() + minutes * 60, {"market": "us", "symbols": ["NVDA"], "trade_date": "2026-12-18"}, "light",
        )
        payload = {"confirmation": card.as_state()}
        if turns is not None:
            payload["turns"] = turns
        chat.ChatState().save_conversation(owner, None, payload, ttl=7200)
        return card

    def test_a_saved_card_survives_a_dash_restart_for_the_account(self):
        card = self.state_card()
        # A fresh process holds no in-memory previews at all: the account state is enough.
        after_restart = self.browser(sid="after-restart")
        restored = after_restart.get(chat.PREFIX + "/conversation", params={"conversation_id": FIRST_TAB}).json()
        self.assertEqual(restored["confirmation"]["id"], card.id)
        self.assertEqual(restored["confirmation"]["symbols"], ["NVDA"])
        # Another device of the same account is shown the same card, and nothing leaks out.
        second_device = self.browser(sid="phone", user_id="account-one")
        self.assertEqual(
            second_device.get(chat.PREFIX + "/conversation",
                              params={"conversation_id": SECOND_TAB}).json()["confirmation"]["id"], card.id,
        )
        self.assertEqual(
            self.browser(user_id="account-two").get(
                chat.PREFIX + "/conversation", params={"conversation_id": FIRST_TAB}).json(),
            {"turns": [], "entries": []},
        )

    def test_a_restored_card_can_be_confirmed_from_another_device(self):
        card = self.state_card()
        phone = self.browser(sid="phone")
        confirmed = self.confirm(phone, card.id, conversation_id=SECOND_TAB)
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(confirmed.json()["job"]["job_id"], BACKTEST)
        self.assertEqual(self.writes, ["submit_backtest"])
        # Confirming consumed the card everywhere, so no device is prompted again.
        for viewer in (phone, self.browser(sid="laptop")):
            self.assertIsNone(viewer.get(chat.PREFIX + "/conversation",
                                         params={"conversation_id": FIRST_TAB}).json().get("confirmation"))
        self.assertEqual([job["job_id"] for job in phone.get(chat.PREFIX + "/jobs").json()["jobs"]], [BACKTEST])

    def test_an_expired_card_is_not_restored_and_cancel_clears_the_state(self):
        live = self.state_card()
        self.state_card(owner="account-two", identifier=SECOND_PREVIEW, minutes=-1)
        self.assertEqual(
            self.browser().get(chat.PREFIX + "/conversation",
                               params={"conversation_id": FIRST_TAB}).json()["confirmation"]["id"], live.id,
        )
        # The other account's card was already past its deadline, so it stays hidden.
        self.assertEqual(self.browser(user_id="account-two").get(
            chat.PREFIX + "/conversation", params={"conversation_id": FIRST_TAB}).json(),
            {"turns": [], "entries": []})
        cancelled = self.browser().post(chat.PREFIX + "/cancel", headers={"origin": ORIGIN},
                                        json={"id": live.id, "conversation_id": FIRST_TAB})
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        # Cancelling removes the stored copy too, so a restart cannot revive the card.
        self.assertIsNone(self.browser(sid="after-restart").get(
            chat.PREFIX + "/conversation", params={"conversation_id": FIRST_TAB}).json().get("confirmation"))

    def test_recent_rounds_are_offered_to_a_fresh_device(self):
        self.state_card(turns=[{"user": "查一下油服成分股", "assistant": "已保存 12 只"}, {"user": "缺字段"}])
        body = self.browser(sid="phone").get(chat.PREFIX + "/conversation",
                                             params={"conversation_id": FIRST_TAB}).json()
        self.assertEqual(body["turns"], [{"user": "查一下油服成分股", "assistant": "已保存 12 只"}])

    def test_entries_interleave_rounds_and_tasks_in_real_order(self):
        # A preview card prepared earlier, then a task confirmed after it, must come back
        # on a second device in the order they happened, not with every card pushed to the
        # bottom. The shared wall clock is the only thing that has to line up.
        self.state_card(turns=[{"user": "先看持仓", "assistant": "已展示持仓"}])
        now = time()
        chat.ChatState().save_conversation("account-one", None, {
            "confirmation": self.state_card().as_state(),
            "timeline": [
                {"seq": 1, "at": now - 30, "kind": "qa", "user": "先看持仓",
                 "assistant": "已展示持仓", "items": []},
            ],
        }, ttl=7200)
        # The confirmed task was created after that round, so its card follows it.
        chat.ChatState().start("account-one", "s" * 32, "submit_backtest", "light", "")
        chat.ChatState().finish("account-one", "s" * 32, {"submission_id": "s" * 32, "status": "accepted",
                             "job": {"job_id": BACKTEST, "kind": "backtest"}}, job_id=BACKTEST, job_kind="backtest")
        body = self.browser(sid="phone").get(chat.PREFIX + "/conversation",
                                             params={"conversation_id": FIRST_TAB}).json()
        kinds = [entry["kind"] for entry in body["entries"]]
        self.assertEqual(kinds, ["qa", "task"])
        self.assertEqual(body["entries"][1]["job_id"], BACKTEST)
        self.assertEqual(body["entries"][1]["task_kind"], "backtest")
        self.assertIn("created_at", body["entries"][1])
        self.assertEqual([entry["at"] for entry in body["entries"]],
                         sorted(entry["at"] for entry in body["entries"]))

    def test_second_device_re_requests_a_chart_instead_of_replaying_an_expired_link(self):
        now = time()
        chat.ChatState().save_conversation("account-one", None, {"timeline": [{
            "seq": 1, "at": now - 60, "kind": "qa", "user": "画个回测图", "assistant": "已绘制",
            "items": [{"tool": "get_chart", "type": "chart", "view": "backtest",
                       "kind": "annual_return", "run_id": BACKTEST}],
        }]}, ttl=7200)
        # A tracked backtest run lets the reference be re-rendered for the same account...
        chat.ChatState().start("account-one", "s" * 32, "submit_backtest", "light", "")
        chat.ChatState().finish("account-one", "s" * 32, {"submission_id": "s" * 32, "status": "accepted",
                             "job": {"job_id": BACKTEST, "kind": "backtest"}}, job_id=BACKTEST, job_kind="backtest")
        phone = self.browser(sid="phone")
        rendered = phone.post(chat.PREFIX + "/charts", headers={"origin": ORIGIN},
                              json={"view": "backtest", "kind": "annual_return", "run_id": BACKTEST})
        self.assertEqual(rendered.status_code, 200, rendered.text)
        self.assertEqual(self.charts, [{"view": "backtest", "kind": "annual_return",
                                        "run_id": BACKTEST, "theme": "light"}])
        # ...but a run this account does not own is refused before MCP is ever asked.
        foreign = self.browser(sid="other", user_id="account-two")
        self.assertEqual(foreign.post(chat.PREFIX + "/charts", headers={"origin": ORIGIN},
                                      json={"view": "backtest", "run_id": BACKTEST}).status_code, 404)

    def test_chart_re_render_rejects_unknown_arguments(self):
        # The re-render boundary only accepts stable get_chart arguments, never a caller-
        # chosen tool name or an arbitrary payload.
        browser = self.browser()
        self.assertEqual(browser.post(chat.PREFIX + "/charts", headers={"origin": ORIGIN},
                                      json={"view": "not-a-view"}).status_code, 422)
        self.assertEqual(browser.post(chat.PREFIX + "/charts", headers={"origin": ORIGIN},
                                      json={"view": "cn", "tool": "submit_backtest"}).status_code, 422)
        self.assertEqual(self.charts, [])


    def test_a_card_never_keeps_credentials(self):
        card = chat.Pending(
            "a" * 32, "create_dash_user", {"username": "bob", "password": "hunter2"},
            monotonic() + 300, {"username": "bob", "api_key": "sk-ABCDEFGHIJKLMNOP1234"}, "light",
        )
        stored = json.dumps(card.as_state())
        self.assertNotIn("hunter2", stored)
        self.assertNotIn("sk-ABCDEFGHIJKLMNOP1234", stored)
        rebuilt = chat.Pending.from_state(card.as_state())
        self.assertEqual((rebuilt.id, rebuilt.name, rebuilt.arguments["username"]),
                         ("a" * 32, "create_dash_user", "bob"))
        for junk in (None, "text", {}, {"id": "zz", "tool": "submit_backtest", "expires_at": time() + 60},
                     {"id": "a" * 32, "tool": "submit_backtest", "expires_at": time() - 1}):
            with self.subTest(stored=junk):
                self.assertIsNone(chat.Pending.from_state(junk))


if __name__ == "__main__":
    unittest.main()
