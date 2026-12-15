"""Browser regression tests for Strategy Assistant task recovery.

Run with Playwright installed. Set PLAYWRIGHT_CHROMIUM_EXECUTABLE to use a
system Chromium build in place of Playwright's bundled browser.
"""

import os
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


PREFIX = "/dash-financial-report/chat"
ASSETS = Path(__file__).resolve().parents[1] / "mobile_chat"
ACTIVE_JOB = "a" * 32
COMPLETED_JOB = "b" * 32
SUBMISSION = "c" * 32
ANALYSIS_PREVIEW = "e" * 32


@unittest.skipIf(sync_playwright is None, "Playwright is required for browser checks")
class TestChatRecoveryBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        executable_path = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE")
        cls.browser = cls.playwright.chromium.launch(executable_path=executable_path)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.session = {"identity": "first-login", "role": "admin"}
        self.jobs = {}
        self.submissions = []
        self.previews = {}
        self.messages = []
        self.confirm_calls = []
        self.confirmed_job = None
        self.receipt_calls = []
        self.settings_receipt_on_reload = False
        self.job_list_calls = 0
        self.failed_status_requests = 0
        self.reply = {"reply": "Result for this conversation."}
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.context.add_init_script("""
            window.testStreams = [];
            window.EventSource = class extends EventTarget {
                constructor(url) {
                    super();
                    this.url = url;
                    this.closed = false;
                    window.testStreams.push(this);
                }
                close() { this.closed = true; }
            };
        """)
        self.context.route("http://127.0.0.1:8123/**", self.route)
        self.page = self.context.new_page()

    def route(self, route):
        url = urlsplit(route.request.url)
        path = url.path
        conversation_id = parse_qs(url.query).get("conversation_id", [None])[0]
        if path == PREFIX:
            route.fulfill(content_type="text/html", body=(ASSETS / "index.html").read_text())
        elif path == PREFIX + "/static/chat.js":
            route.fulfill(content_type="application/javascript", body=(ASSETS / "chat.js").read_text())
        elif path.startswith(PREFIX + "/static/"):
            route.fulfill(content_type="text/css", body="")
        elif path == PREFIX + "/session":
            if self.session is None:
                route.fulfill(status=401, json={"detail": "Sign in to continue."})
            else:
                route.fulfill(json=self.session)
        elif path == "/dash-financial-report/_session":
            self.session = {"identity": "second-login", "role": "user"}
            self.jobs = {}
            route.fulfill(json={"logged_in": True})
        elif path == PREFIX + "/jobs":
            self.job_list_calls += 1
            route.fulfill(json={
                "jobs": [
                    {"job_id": job_id, "kind": job["kind"], "status": job["status"]}
                    for job_id, job in self.jobs.items()
                    if job.get("conversation_id", conversation_id) == conversation_id
                ],
                "submissions": self.submissions,
            })
        elif path == PREFIX + "/conversation":
            preview = self.previews.get(conversation_id)
            route.fulfill(json={"confirmation": preview} if preview else {})
        elif path.startswith(PREFIX + "/jobs/"):
            if self.failed_status_requests:
                self.failed_status_requests -= 1
                route.fulfill(status=503, json={"detail": "Dash is restarting."})
            else:
                job = self.jobs.get(path.rsplit("/", 1)[-1])
                if job and job.get("conversation_id", conversation_id) == conversation_id:
                    route.fulfill(json=job)
                else:
                    route.fulfill(status=404, json={"detail": "Task not found."})
        elif path == PREFIX + "/messages":
            body = route.request.post_data_json
            self.messages.append(body)
            if self.session is None:
                route.fulfill(status=401, json={"detail": "Sign in to continue."})
            else:
                if preview := self.reply.get("confirmation"):
                    self.previews[body["conversation_id"]] = preview
                route.fulfill(json=self.reply)
        elif path == PREFIX + "/confirm":
            body = route.request.post_data_json
            self.confirm_calls.append(body)
            self.previews.pop(body.get("conversation_id"), None)
            route.abort("connectionreset")
        elif path == PREFIX + "/submissions/" + SUBMISSION:
            self.receipt_calls.append((path, conversation_id))
            if self.settings_receipt_on_reload:
                receipt = {"status": "accepted", "saved": {"status": "updated"}} if self.job_list_calls > 1 else {
                    "status": "submitting",
                }
            elif self.confirmed_job is not None:
                job_id, job = self.confirmed_job
                self.jobs[job_id] = {**job, "conversation_id": self.confirm_calls[-1]["conversation_id"]}
                receipt = {"status": "accepted", "job": {"job_id": job_id, "kind": job["kind"]}}
            else:
                self.jobs[ACTIVE_JOB] = {"kind": "analysis", "status": "running"}
                receipt = {"status": "accepted", "job": {"job_id": ACTIVE_JOB, "kind": "analysis"}}
            route.fulfill(json={"submission_id": SUBMISSION, **receipt})
        else:
            route.fulfill(status=404, json={"detail": "Not found."})

    def open_chat(self):
        self.page.goto("http://127.0.0.1:8123" + PREFIX)
        expect(self.page.locator("#chat")).to_be_visible(timeout=2000)

    def send(self, prompt, page=None):
        page = page or self.page
        page.locator("#question").fill(prompt)
        page.get_by_role("button", name="Send", exact=True).click()

    def analysis_preview(self, *, view="us", kind="stock_analysis", **fields):
        self.reply = {"confirmation": {
            "id": ANALYSIS_PREVIEW, "tool": "submit_analysis", "view": view, "kind": kind, **fields,
        }}

    def test_reload_restores_pending_clarification_and_one_word_reply_reaches_confirmation(self):
        original = "查询动态持仓，分析是否具备低估价值股票"
        question = "请选择要分析的市场。"
        self.reply = {"reply": question, "clarification": True}
        self.open_chat()
        self.send(original)
        expect(self.page.get_by_text(question, exact=True)).to_be_visible()
        conversation_id = self.messages[0]["conversation_id"]

        self.page.reload()
        expect(self.page.get_by_text(original, exact=True)).to_be_visible()
        expect(self.page.get_by_text(question, exact=True)).to_be_visible()
        self.assertEqual(1, len(self.messages))

        self.analysis_preview(view="us_dynamic", kind="custom_query", prompt=f"{original}（美股）")
        self.send("美股")
        expect(self.page.get_by_role("heading", name="Review AI analysis")).to_be_visible()
        self.assertEqual(conversation_id, self.messages[-1]["conversation_id"])
        self.assertEqual([original], self.messages[-1]["history"])
        self.assertEqual(question, self.messages[-1]["last_clarification"])
        self.assertEqual("美股", self.messages[-1]["text"])

        self.page.reload()
        expect(self.page.get_by_role("button", name="Confirm", exact=True)).to_have_count(1)
        expect(self.page.get_by_text(original, exact=True)).to_be_visible()
        self.assertEqual(2, len(self.messages))
        self.assertEqual([], self.confirm_calls)

    def test_reload_restores_filtered_table_and_its_stock_reference(self):
        original = "查询美股动态持仓第一只股票"
        self.reply = {
            "reply": "筛选完成。",
            "instrument_lookup": {"market": "us", "symbol": "NVDA"},
            "results": [{
                "tool": "query_strategy_data", "result_ref": "d" * 32,
                "data": {"view": "us_dynamic", "rows": [{"SYMBOL": "NVDA"}], "total": 1},
            }],
        }
        self.open_chat()
        self.send(original)
        expect(self.page.get_by_role("cell", name="NVDA", exact=True)).to_be_visible()
        conversation_id = self.messages[0]["conversation_id"]

        self.page.reload()
        expect(self.page.get_by_role("cell", name="NVDA", exact=True)).to_be_visible()
        self.assertEqual(1, len(self.messages))
        self.analysis_preview(view="us_dynamic", symbol="NVDA")
        self.send("分析这只股票的基本面")
        confirmation = self.page.locator(".confirmation")
        expect(confirmation.get_by_role("cell", name="NVDA", exact=True)).to_be_visible()
        self.assertEqual(conversation_id, self.messages[-1]["conversation_id"])
        self.assertEqual({"market": "us", "symbol": "NVDA"}, self.messages[-1]["last_instrument"])
        self.assertEqual("us_dynamic", self.messages[-1]["strategy_view"])
        self.assertEqual([], self.confirm_calls)

    def test_completed_backtest_is_a_restored_reference_without_resubmitting_it(self):
        self.reply = {"confirmation": {
            "id": SUBMISSION, "tool": "submit_backtest", "market": "us",
            "symbols": ["INTC"], "trade_date": "2026-12-14",
        }}
        self.confirmed_job = (COMPLETED_JOB, {
            "kind": "backtest", "status": "done", "market": "us",
            "symbols": ["INTC"], "date": "2026-12-14",
        })
        self.open_chat()
        self.send("执行美股英特尔回测")
        self.page.get_by_role("button", name="Confirm", exact=True).click()
        expect(self.page.get_by_text(COMPLETED_JOB, exact=True)).to_be_visible()
        conversation_id = self.messages[0]["conversation_id"]

        self.page.reload()
        expect(self.page.get_by_role("cell", name="INTC", exact=True)).to_be_visible()
        self.analysis_preview(view="backtest", symbol="INTC", run_id=COMPLETED_JOB)
        self.send("分析这只股票的基本面")
        expect(self.page.locator(".confirmation").get_by_role("cell", name="INTC", exact=True)).to_be_visible()
        self.assertEqual(conversation_id, self.messages[-1]["conversation_id"])
        self.assertEqual(COMPLETED_JOB, self.messages[-1]["last_backtest_id"])
        self.assertEqual([{"id": SUBMISSION, "conversation_id": conversation_id}], self.confirm_calls)

        second = self.context.new_page()
        with second.expect_response(lambda response: urlsplit(response.url).path == PREFIX + "/jobs") as lookup:
            second.goto("http://127.0.0.1:8123" + PREFIX)
        self.assertEqual([], lookup.value.json()["jobs"])
        expect(second.locator("#chat")).to_be_visible()
        expect(second.get_by_text(COMPLETED_JOB, exact=True)).to_have_count(0)
        expect(second.get_by_role("heading", name="Review AI analysis")).to_have_count(0)

    def test_opened_tab_does_not_inherit_conversation_history_or_references(self):
        self.reply = {"reply": "Previous symbol found.", "instrument_lookup": {"market": "us", "symbol": "INTC"}}
        self.open_chat()
        self.send("Find Intel")
        expect(self.page.get_by_text("Previous symbol found.", exact=True)).to_be_visible()
        conversation_id = self.messages[-1]["conversation_id"]

        with self.page.expect_popup() as popup:
            self.page.evaluate("window.open(location.href, '_blank')")
        second = popup.value
        expect(second.locator("#chat")).to_be_visible()
        expect(second.get_by_text("Previous symbol found.", exact=True)).to_have_count(0)
        self.reply = {"reply": "Which stock?", "clarification": True}
        self.send("分析这只股票的基本面", second)
        expect(second.get_by_text("Which stock?", exact=True)).to_be_visible()
        self.assertNotEqual(conversation_id, self.messages[-1]["conversation_id"])
        self.assertEqual([], self.messages[-1]["history"])
        self.assertIsNone(self.messages[-1]["last_instrument"])
        self.assertIsNone(self.messages[-1]["last_backtest_id"])
        expect(self.page.get_by_text("Previous symbol found.", exact=True)).to_be_visible()

    def test_duplicate_with_copied_storage_cannot_take_over_an_open_tab(self):
        self.reply = {"reply": "Existing conversation."}
        self.open_chat()
        self.send("Original message")
        expect(self.page.get_by_text("Existing conversation.", exact=True)).to_be_visible()
        conversation_id = self.messages[-1]["conversation_id"]
        storage = self.page.evaluate("Object.entries(sessionStorage)")
        self.assertTrue(storage)

        duplicate = self.context.new_page()
        duplicate.goto("http://127.0.0.1:8123" + PREFIX)
        expect(duplicate.locator("#chat")).to_be_visible()
        duplicate.evaluate("entries => { for (const [key, value] of entries) sessionStorage.setItem(key, value); }",
                           storage)
        duplicate.reload()
        expect(duplicate.locator("#chat")).to_be_visible()
        expect(duplicate.get_by_text("Existing conversation.", exact=True)).to_have_count(0)
        self.reply = {"reply": "Independent conversation."}
        self.send("New message", duplicate)
        expect(duplicate.get_by_text("Independent conversation.", exact=True)).to_be_visible()
        self.assertNotEqual(conversation_id, self.messages[-1]["conversation_id"])
        self.assertEqual([], self.messages[-1]["history"])
        expect(self.page.get_by_text("Existing conversation.", exact=True)).to_be_visible()

    def test_restores_multiple_tasks_through_snapshot_without_resubmitting(self):
        self.jobs = {
            ACTIVE_JOB: {"kind": "analysis", "status": "running"},
            COMPLETED_JOB: {
                "kind": "analysis", "status": "done",
                "result": {"analysis": "Prior completed analysis."},
            },
        }
        self.open_chat()
        expect(self.page.get_by_text(ACTIVE_JOB, exact=True)).to_be_visible(timeout=2000)
        expect(self.page.get_by_text("Prior completed analysis.", exact=True)).to_be_visible(timeout=2000)
        self.assertEqual([], self.confirm_calls)
        stream, = self.page.evaluate("window.testStreams.map(stream => stream.url)")
        url = urlsplit(stream)
        self.assertEqual(f"{PREFIX}/jobs/{ACTIVE_JOB}/events", url.path)
        self.assertRegex(parse_qs(url.query)["conversation_id"][0], r"^[a-f0-9]{32}$")

    def test_lost_confirm_response_recovers_the_receipt_without_a_second_post(self):
        self.reply = {"confirmation": {
            "id": SUBMISSION, "tool": "submit_analysis", "view": "us",
            "kind": "custom_query", "prompt": "Analyze this symbol.",
        }}
        self.open_chat()
        self.send("Analyze this symbol")
        self.page.get_by_role("button", name="Confirm", exact=True).click()
        expect(self.page.get_by_text(ACTIVE_JOB, exact=True)).to_be_visible(timeout=2000)
        self.assertEqual([{"id": SUBMISSION, "conversation_id": self.messages[0]["conversation_id"]}], self.confirm_calls)
        self.assertEqual([(f"{PREFIX}/submissions/{SUBMISSION}", self.messages[0]["conversation_id"])],
                         self.receipt_calls)

    def test_reload_recovers_accepted_settings_receipt_without_a_task_id(self):
        self.settings_receipt_on_reload = True
        self.reply = {"confirmation": {
            "id": SUBMISSION, "tool": "update_settings",
            "changes": [{"path": "example", "old": 1, "new": 2}],
        }}
        self.open_chat()
        self.send("Update settings")
        self.page.get_by_role("button", name="Confirm", exact=True).click()
        expect(self.page.get_by_text("The submission is being processed.", exact=True)).to_be_visible(timeout=2000)
        self.page.reload()
        expect(self.page.get_by_text("Settings saved.", exact=True)).to_be_visible(timeout=2000)
        self.assertEqual([{"id": SUBMISSION, "conversation_id": self.messages[0]["conversation_id"]}], self.confirm_calls)
        self.assertEqual([(f"{PREFIX}/submissions/{SUBMISSION}", self.messages[0]["conversation_id"])] * 2,
                         self.receipt_calls)
        self.assertIsNone(self.page.evaluate("sessionStorage.getItem('openquant_chat_submissions:first-login')"))

    def test_current_task_reconnects_after_dash_is_temporarily_unavailable(self):
        self.jobs[ACTIVE_JOB] = {"kind": "analysis", "status": "running"}
        self.open_chat()
        expect(self.page.get_by_text(ACTIVE_JOB, exact=True)).to_be_visible(timeout=2000)
        self.failed_status_requests = 1
        self.page.evaluate("window.testStreams[0].onerror()")
        self.page.wait_for_function("window.testStreams.length === 2", timeout=3500)
        expect(self.page.get_by_text(ACTIVE_JOB, exact=True)).to_have_count(1)
        self.assertTrue(self.page.evaluate("window.testStreams[0].closed"))
        self.assertEqual([], self.confirm_calls)

    def test_relogin_discards_the_old_conversation_and_closes_its_streams(self):
        self.jobs[ACTIVE_JOB] = {"kind": "analysis", "status": "running"}
        self.reply = {"reply": "Prior user's result."}
        self.open_chat()
        self.send("First login")
        expect(self.page.get_by_text("Prior user's result.", exact=True)).to_be_visible(timeout=2000)
        expect(self.page.get_by_text(ACTIVE_JOB, exact=True)).to_be_visible(timeout=2000)
        first_id = self.messages[-1]["conversation_id"]
        self.assertRegex(first_id, r"^[a-f0-9]{32}$")
        self.page.evaluate("""id => {
            sessionStorage.setItem("openquant_chat_submissions:first-login", JSON.stringify([id]));
            sessionStorage.setItem("openquant_chat_submissions:unrelated", JSON.stringify([id]));
        }""", SUBMISSION)
        self.session = None
        self.send("An expired login")
        expect(self.page.locator("#login")).to_be_visible(timeout=2000)
        self.page.get_by_label("Username").fill("second")
        self.page.get_by_label("Password").fill("fixture")
        self.page.get_by_role("button", name="Sign in").click()
        expect(self.page.locator("#chat")).to_be_visible(timeout=2000)
        expect(self.page.get_by_text("Prior user's result.", exact=True)).to_have_count(0)
        self.assertTrue(self.page.evaluate("window.testStreams[0].closed"))
        self.assertIsNone(self.page.evaluate("sessionStorage.getItem('openquant_chat_submissions:first-login')"))
        self.assertIsNotNone(self.page.evaluate("sessionStorage.getItem('openquant_chat_submissions:unrelated')"))
        self.reply = {"reply": "Second login result."}
        self.send("Second login")
        expect(self.page.get_by_text("Second login result.", exact=True)).to_be_visible(timeout=2000)
        self.assertNotEqual(first_id, self.messages[-1]["conversation_id"])
        self.assertEqual([], self.messages[-1]["history"])


if __name__ == "__main__":
    unittest.main()
