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
DASHBOARD = "/dash-financial-report/a-share"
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
        self.filter_owners = {}
        self.required_filter = None
        self.messages = []
        self.confirm_calls = []
        self.confirmed_job = None
        self.receipt_calls = []
        self.settings_receipt_on_reload = False
        self.job_list_calls = 0
        self.failed_status_requests = 0
        self.timeline_entries = None
        self.restore_calls = []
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
        elif path == DASHBOARD:
            route.fulfill(content_type="text/html", body=f'<a href="{PREFIX}">Strategy Assistant</a>')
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
            # Tasks belong to the account, so every tab of the account lists them.
            route.fulfill(json={
                "jobs": [
                    {"job_id": job_id, "kind": job["kind"], "status": job["status"]}
                    for job_id, job in self.jobs.items()
                ],
                "submissions": self.submissions,
            })
        elif path == PREFIX + "/conversation":
            if self.timeline_entries is not None:
                route.fulfill(json={"entries": self.timeline_entries, "turns": []})
            else:
                preview = self.previews.get(self.session["identity"] if self.session else None)
                route.fulfill(json={"confirmation": preview} if preview else {})
        elif path == PREFIX + "/conversation/data":
            body = route.request.post_data_json
            self.restore_calls.append(body["items"])
            results = []
            for index, item in enumerate(body["items"]):
                if item["type"] == "chart":
                    results.append({
                        "index": index, "ok": True, "tool": "get_chart",
                        "data": {"view": "us", "kind": "annual_return",
                                 "view_url": "http://127.0.0.1:8123/charts/" + "d" * 32},
                    })
                else:
                    results.append({
                        "index": index, "ok": True, "tool": item["tool"],
                        "data": {"view": "us_dynamic", "title": "Holdings",
                                 "rows": [{"SYMBOL": "NVDA", "NAME": "NVIDIA"}], "total": 1},
                    })
            route.fulfill(json={"results": results})
        elif path.startswith(PREFIX + "/jobs/"):
            if self.failed_status_requests:
                self.failed_status_requests -= 1
                route.fulfill(status=503, json={"detail": "Dash is restarting."})
            else:
                job = self.jobs.get(path.rsplit("/", 1)[-1])
                if job:
                    route.fulfill(json=job)
                else:
                    route.fulfill(status=404, json={"detail": "Task not found."})
        elif path == PREFIX + "/messages":
            body = route.request.post_data_json
            self.messages.append(body)
            if self.session is None:
                route.fulfill(status=401, json={"detail": "Sign in to continue."})
            else:
                owner = self.session["identity"]
                if self.required_filter and self.filter_owners.get(self.required_filter) != owner:
                    route.fulfill(json={"reply": "Which holdings should I analyze?", "clarification": True})
                else:
                    for result in self.reply.get("results", []):
                        if reference := result.get("result_ref"):
                            self.filter_owners[reference] = owner
                    if preview := self.reply.get("confirmation"):
                        self.previews[owner] = preview
                    route.fulfill(json=self.reply)
        elif path == PREFIX + "/confirm":
            body = route.request.post_data_json
            self.confirm_calls.append(body)
            # A confirmation card is account-wide, so confirming consumes it once.
            self.previews.pop(self.session["identity"] if self.session else None, None)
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

    def open_dashboard(self):
        self.page.get_by_role("link", name="Dashboard", exact=True).click()
        expect(self.page).to_have_url("http://127.0.0.1:8123" + DASHBOARD)

    def return_to_chat(self):
        self.page.get_by_role("link", name="Strategy Assistant", exact=True).click()
        expect(self.page.locator("#chat")).to_be_visible()

    def send(self, prompt, page=None):
        page = page or self.page
        page.locator("#question").fill(prompt)
        page.get_by_role("button", name="Send", exact=True).click()

    def analysis_preview(self, *, view="us", kind="stock_analysis", **fields):
        self.reply = {"confirmation": {
            "id": ANALYSIS_PREVIEW, "tool": "submit_analysis", "view": view, "kind": kind, **fields,
        }}

    def test_analysis_confirmation_shows_exact_instrument_list_and_count(self):
        self.analysis_preview(view="cn", kind="custom_query", symbols=["SH601808", "SZ300191", "SH600583"],
                              symbol_count=3, scope_summary="指定标的名单", year_return=True)
        self.open_chat()
        self.send("分析中海油服、潜能恒信、海油工程的基本面和近1年走势")
        card = self.page.locator(".confirmation")
        expect(card.get_by_role("cell", name="SH601808, SZ300191, SH600583", exact=True)).to_be_visible()
        expect(card.get_by_role("row", name="Instruments 3", exact=True)).to_be_visible()
        expect(card.get_by_role("cell", name="Adjusted rolling-year return", exact=True)).to_be_visible()
        self.assertEqual(self.confirm_calls, [])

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

    def test_restored_charts_and_holdings_wait_for_explicit_load(self):
        self.timeline_entries = [{
            "kind": "qa", "user": "Show annual returns.", "assistant": "Here is the chart.",
            "items": [
                {"tool": "get_chart", "type": "chart", "title": "Annual Return",
                 "view": "us", "kind": "annual_return"},
                {"tool": "query_table", "type": "table", "title": "Holdings",
                 "args": {"view": "us_dynamic", "table": "detail", "limit": 10, "offset": 0}},
            ],
        }]

        self.open_chat()

        self.page.locator("#messages > article.message").last.scroll_into_view_if_needed()
        expect(self.page.get_by_role("button", name="Load charts", exact=True)).to_be_visible()
        expect(self.page.get_by_role("button", name="Load holdings", exact=True)).to_be_visible()
        expect(self.page.locator(".chart-card")).to_have_count(0)
        expect(self.page.get_by_role("cell", name="NVDA", exact=True)).to_have_count(0)
        self.assertEqual([], self.restore_calls)

        self.page.get_by_role("button", name="Load charts", exact=True).click()
        chart = self.page.locator(".chart-card")
        expect(chart).to_be_visible(timeout=2000)
        self.assertEqual(
            chart.evaluate("""element => {
                let ancestor = element.parentElement;
                while (ancestor && ancestor.id !== "messages") {
                    if (ancestor.matches("article.message")) return ancestor.className;
                    ancestor = ancestor.parentElement;
                }
                return null;
            }"""),
            None,
        )
        self.assertEqual(1, len(self.restore_calls))
        self.assertEqual("chart", self.restore_calls[0][0]["type"])

        self.page.get_by_role("button", name="Load holdings", exact=True).click()
        expect(self.page.get_by_role("cell", name="NVDA", exact=True)).to_be_visible(timeout=2000)
        self.assertEqual(2, len(self.restore_calls))
        self.assertEqual("table", self.restore_calls[1][0]["type"])

    def test_restored_holdings_stay_before_later_backtest(self):
        self.timeline_entries = [
            {"kind": "qa", "user": "Get holdings.", "assistant": "Here are the holdings.",
             "at": 100, "items": [
                 {"tool": "query_table", "type": "table", "title": "Holdings",
                  "args": {"view": "us_dynamic", "table": "detail", "limit": 10, "offset": 0}},
             ]},
            {"kind": "task", "task_kind": "backtest", "job_id": COMPLETED_JOB,
             "status": "done", "at": 200},
        ]
        self.jobs[COMPLETED_JOB] = {
            "kind": "backtest", "status": "done", "market": "us",
            "symbols": ["INTC"], "date": "2026-12-14",
        }

        self.open_chat()
        expect(self.page.get_by_role("heading", name="Task progress")).to_be_visible()
        self.page.get_by_role("button", name="Load holdings", exact=True).click()
        holdings = self.page.get_by_role("heading", name="US Dynamic · Holdings", exact=True)
        expect(holdings).to_be_visible(timeout=2000)
        order = self.page.locator("#messages").evaluate("""messages => {
            function topLevel(element) {
                while (element.parentElement !== messages) element = element.parentElement;
                return [...messages.children].indexOf(element);
            }
            const headings = [...messages.querySelectorAll("h2")];
            const holdings = headings.find(element => element.textContent === "US Dynamic · Holdings");
            const backtest = headings.find(element => element.textContent === "Task progress");
            return [topLevel(holdings), topLevel(backtest)];
        }""")
        self.assertLess(order[0], order[1])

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
        # Tasks follow the account, so a second tab restores the finished run.
        self.assertEqual([COMPLETED_JOB], [item["job_id"] for item in lookup.value.json()["jobs"]])
        expect(second.locator("#chat")).to_be_visible()
        expect(second.locator("p.task-id", has_text=COMPLETED_JOB)).to_be_visible()
        # A card the account still holds pending is offered to this tab as well: it belongs
        # to the account rather than to the tab that created it. Merely opening it here
        # never confirms anything.
        expect(second.get_by_role("heading", name="Review AI analysis")).to_have_count(1)
        self.assertEqual(1, len(self.confirm_calls))

    def test_dashboard_return_restores_filtered_holdings_task_and_confirmation(self):
        query = "筛选美股动态持仓最近10个交易日开仓的股票"
        filter_scope = "OPEN DATE · 最近 10 个交易日"
        reference = "d" * 32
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

        self.reply = {"results": [{
            "tool": "query_strategy_data", "result_ref": reference,
            "data": {"view": "us_dynamic", "rows": [{"SYMBOL": "NVDA"}], "total": 1},
        }]}
        self.send(query)
        expect(self.page.get_by_role("cell", name="NVDA", exact=True)).to_be_visible()
        self.open_dashboard()
        self.return_to_chat()
        expect(self.page.get_by_text(query, exact=True)).to_be_visible()
        expect(self.page.get_by_role("cell", name="NVDA", exact=True)).to_be_visible()
        expect(self.page.get_by_role("cell", name="INTC", exact=True)).to_be_visible()

        self.required_filter = reference
        self.analysis_preview(view="us_dynamic", kind="custom_query", scope_summary=filter_scope, local_data_count=1)
        self.send("对这些股票执行内置分析第一项")
        expect(self.page.get_by_role("cell", name=filter_scope, exact=True)).to_be_visible()
        self.assertEqual(conversation_id, self.messages[-1]["conversation_id"])
        self.assertEqual(COMPLETED_JOB, self.messages[-1]["last_backtest_id"])

        self.open_dashboard()
        self.return_to_chat()
        expect(self.page.get_by_role("cell", name=filter_scope, exact=True)).to_be_visible()
        expect(self.page.get_by_role("button", name="Confirm", exact=True)).to_have_count(1)
        expect(self.page.get_by_role("cell", name="INTC", exact=True)).to_be_visible()
        self.assertEqual(3, len(self.messages))
        self.assertEqual([{"id": SUBMISSION, "conversation_id": conversation_id}], self.confirm_calls)

    def test_dashboard_return_resumes_storage_created_before_tab_names(self):
        self.open_chat()
        self.send("查看当前持仓")
        expect(self.page.get_by_text(self.reply["reply"], exact=True)).to_be_visible()
        conversation_id = self.messages[0]["conversation_id"]

        self.open_dashboard()
        self.page.evaluate("""() => {
            const key = 'openquant_chat_conversation';
            const snapshot = JSON.parse(sessionStorage.getItem(key));
            delete snapshot.tabName;
            sessionStorage.setItem(key, JSON.stringify(snapshot));
            window.name = '';
        }""")
        self.return_to_chat()
        expect(self.page.get_by_text("查看当前持仓", exact=True)).to_be_visible()
        snapshot = self.page.evaluate("JSON.parse(sessionStorage.getItem('openquant_chat_conversation'))")
        self.assertEqual(conversation_id, snapshot["conversationId"])
        self.assertEqual(self.page.evaluate("window.name"), snapshot["tabName"])
        self.assertEqual(1, len(self.messages))

    def test_popup_from_dashboard_does_not_resume_the_source_tabs_conversation(self):
        self.context.add_init_script(
            "window.initialChatSnapshot = sessionStorage.getItem('openquant_chat_conversation')"
        )
        self.open_chat()
        query = "查询美股持仓"
        self.send(query)
        expect(self.page.get_by_text(self.reply["reply"], exact=True)).to_be_visible()
        conversation_id = self.messages[0]["conversation_id"]
        self.jobs[COMPLETED_JOB] = {
            "kind": "analysis", "status": "done", "conversation_id": conversation_id,
            "result": {"analysis": "Prior completed analysis."},
        }
        self.open_dashboard()
        self.page.wait_for_function("""id => !navigator.locks || navigator.locks.query().then(
            ({held}) => !held.some(lock => lock.name === `openquant-chat:${id}`)
        )""", arg=conversation_id)

        with self.page.expect_popup() as popup:
            self.page.evaluate("path => window.open(path, '_blank')", PREFIX)
        second = popup.value
        expect(second.locator("#chat")).to_be_visible()
        self.assertEqual(conversation_id, second.evaluate("JSON.parse(window.initialChatSnapshot).conversationId"))
        # The transcript stays with the tab that wrote it, while the account's
        # finished tasks are still restored in the popup.
        expect(second.get_by_text(query, exact=True)).to_have_count(0)
        expect(second.get_by_text("Prior completed analysis.", exact=True)).to_be_visible()
        self.reply = {"reply": "Which holdings should I analyze?", "clarification": True}
        self.send("对这些股票执行内置分析第一项", second)
        expect(second.get_by_text(self.reply["reply"], exact=True)).to_be_visible()
        self.assertNotEqual(conversation_id, self.messages[-1]["conversation_id"])
        self.assertEqual([], self.messages[-1]["history"])

        self.return_to_chat()
        expect(self.page.get_by_text(query, exact=True)).to_be_visible()
        expect(self.page.get_by_text("Prior completed analysis.", exact=True)).to_be_visible()
        self.assertEqual([], self.confirm_calls)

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
