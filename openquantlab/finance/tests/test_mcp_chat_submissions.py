from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

import pandas as pd
from starlette.testclient import TestClient

from finance.dashreport.data_loader import ReportDataLoader
from finance.mcp_service.chat_submissions import ChatSubmissions, RejectedSubmission
from finance.utility import custom_query
from finance.utility.fileinfo import FileInfo


SUBMISSION = "a" * 32
OWNER = "user:dash-test"


class TestMCPChatSubmissions(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "receipts.sqlite3"
        self.store = ChatSubmissions(self.path)
        self.arguments = {"market": "us", "symbols": ["SE"]}

    def test_lost_response_can_be_reconciled_after_restart(self):
        calls = []

        def launch():
            calls.append(True)
            return {"status": "running", "run_id": "b" * 32}

        self.store.submit(OWNER, SUBMISSION, "submit_backtest", self.arguments, launch)
        restarted = ChatSubmissions(self.path)
        receipt = restarted.get(OWNER, SUBMISSION)
        self.assertEqual(receipt["status"], "accepted")
        self.assertEqual(receipt["result"]["run_id"], "b" * 32)
        self.assertEqual(restarted.submit(OWNER, SUBMISSION, "submit_backtest",
                                           dict(reversed(list(self.arguments.items()))), launch), receipt)
        self.assertEqual(len(calls), 1)
        self.assertEqual(restarted.get("user:another", SUBMISSION)["status"], "not_found")

    def test_concurrent_duplicate_never_submits_twice(self):
        started, finish = Event(), Event()

        def launch():
            started.set()
            if not finish.wait(5):
                raise AssertionError("The test did not release the launch.")
            return {"run_id": "b" * 32}

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self.store.submit, OWNER, SUBMISSION,
                                     "submit_backtest", self.arguments, launch)
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(self.store.submit(OWNER, SUBMISSION, "submit_backtest",
                                                   self.arguments, self.fail)["status"], "submitting")
                restarted = ChatSubmissions(self.path)
                self.assertEqual(restarted.submit(OWNER, SUBMISSION, "submit_backtest",
                                                  self.arguments, self.fail)["status"], "unknown")
            finally:
                finish.set()
            self.assertEqual(future.result()["status"], "accepted")

    def test_same_id_with_different_action_or_arguments_is_rejected(self):
        self.store.submit(OWNER, SUBMISSION, "submit_backtest", self.arguments, dict)
        with self.assertRaises(ValueError):
            self.store.submit(OWNER, SUBMISSION, "submit_backtest", {"market": "cn"}, self.fail)
        with self.assertRaises(ValueError):
            self.store.submit(OWNER, SUBMISSION, "submit_analysis", self.arguments, self.fail)

    def test_rejected_and_uncertain_results_are_not_dispatched_again(self):
        def reject():
            raise RejectedSubmission("Capacity is busy.")

        def lose_after_acceptance():
            raise RuntimeError("Worker may have started.")

        rejected = self.store.submit(OWNER, SUBMISSION, "submit_backtest", self.arguments, reject)
        uncertain = self.store.submit(OWNER, "c" * 32, "submit_backtest", self.arguments, lose_after_acceptance)
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(uncertain["status"], "unknown")
        self.assertNotIn("Worker may", str(uncertain))
        self.assertEqual(self.store.submit(OWNER, SUBMISSION, "submit_backtest",
                                          self.arguments, self.fail), rejected)
        self.assertEqual(self.store.submit(OWNER, "c" * 32, "submit_backtest",
                                          self.arguments, self.fail), uncertain)

    def test_account_password_does_not_enter_receipt_or_fingerprint(self):
        secret = "isolated-test-password-Xm3"
        account = {"username": "reviewer", "password": secret}
        receipt = self.store.submit("superadmin:dash-test", SUBMISSION, "create_dash_user",
                                    account, lambda: {"user": {"username": "reviewer"}})
        without_first_password = {**account, "password": "another-password"}
        self.assertEqual(self.store.submit("superadmin:dash-test", SUBMISSION, "create_dash_user",
                                          without_first_password, self.fail), receipt)
        with closing(sqlite3.connect(self.path)) as db:
            database = "\n".join(db.iterdump())
        self.assertNotIn(secret, database)
        self.assertNotIn("password", str(receipt.get("result")))


class TestMCPChatSubmissionRPC(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(__file__).resolve().parents[1] / "mcp_service"
        tokens = Path(directory.name) / "tokens.json"
        tokens.write_text(json.dumps([
            {"name": "test-member", "role": "user",
             "sha256": hashlib.sha256(b"fixture-member").hexdigest()},
            {"name": "test-other", "role": "user",
             "sha256": hashlib.sha256(b"fixture-other").hexdigest()},
            {"name": "test-admin", "role": "superadmin",
             "sha256": hashlib.sha256(b"fixture-admin").hexdigest()},
        ]), encoding="utf-8")
        spec = importlib.util.spec_from_file_location("test_receipt_mcp_server", root / "server.py")
        self.mcp = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.mcp
        self.addCleanup(sys.modules.pop, spec.name, None)
        with (
            patch.dict(os.environ, {"OPENQUANT_MCP_STATE": directory.name, "OPENQUANT_MCP_TOKENS": str(tokens)}),
            patch.object(sys, "path", [str(root), *sys.path]),
        ):
            spec.loader.exec_module(self.mcp)

    def rpc(self, client, token, name, arguments):
        response = client.post("/mcp", headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer fixture-" + token,
        }, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        response.raise_for_status()
        payload = json.loads(next(line[6:] for line in response.text.splitlines() if line.startswith("data: ")))
        return payload["result"]

    def test_native_argument_schema_role_and_owner_are_enforced(self):
        base = {"submission_id": SUBMISSION, "action": "submit_backtest",
                "arguments": {"market": "us", "symbols": ["SE"]}}
        with (
            TestClient(self.mcp.app, base_url="http://127.0.0.1") as client,
            patch.object(self.mcp._CHAT_ACTIONS["submit_backtest"], "fn",
                         return_value={"status": "running", "run_id": "b" * 32}) as launch,
        ):
            invalid = self.rpc(client, "member", "submit_chat_confirmation", {
                **base, "arguments": {**base["arguments"], "market": "wrong"},
            })
            self.assertTrue(invalid["isError"])
            forbidden = self.rpc(client, "member", "submit_chat_confirmation", {
                **base, "action": "run_cron_task", "arguments": {"name": "us_stock"},
            })
            self.assertTrue(forbidden["isError"])
            launch.assert_not_called()
            accepted = self.rpc(client, "member", "submit_chat_confirmation", base)["structuredContent"]
            self.assertEqual(accepted["status"], "accepted")
            duplicate = self.rpc(client, "member", "submit_chat_confirmation", base)["structuredContent"]
            self.assertEqual(duplicate, accepted)
            self.assertEqual(launch.call_count, 1)
            lookup = {"submission_id": SUBMISSION}
            self.assertEqual(self.rpc(client, "member", "get_chat_submission", lookup)["structuredContent"],
                             accepted)
            self.assertEqual(self.rpc(client, "other", "get_chat_submission", lookup)["structuredContent"]["status"],
                             "not_found")

    def test_account_validation_errors_do_not_echo_password(self):
        secret = "isolated-secret-Rp34"
        with TestClient(self.mcp.app, base_url="http://127.0.0.1") as client:
            invalid_account = self.rpc(client, "admin", "submit_chat_confirmation", {
                "submission_id": SUBMISSION, "action": "create_dash_user",
                "arguments": {"username": "", "password": secret},
            })
            invalid_id = self.rpc(client, "admin", "submit_chat_confirmation", {
                "submission_id": "invalid", "action": "create_dash_user",
                "arguments": {"username": "reviewer", "password": secret},
            })
        for result in (invalid_account, invalid_id):
            self.assertTrue(result["isError"])
            self.assertNotIn(secret, str(result))

    def test_scoped_custom_query_uses_verified_holdings_and_rejects_changed_membership(self):
        holdings = pd.DataFrame({
            "SYMBOL": ["SH600000", "SZ000001", "SH600519"],
            "PNL RATIO": [0.5, -0.1, 0.5001],
        })
        query = {"view": "cn_dynamic", "steps": [
            {"op": "table", "table": "detail", "view": None},
            {"op": "filter", "field": "PNL RATIO", "operator": "lte",
             "value": {"amount": 50, "unit": "percent"}},
        ]}
        prompt = "分析这些持仓中是否有低估和成长价值股。"
        request = {"submission_id": SUBMISSION, "action": "submit_analysis", "arguments": {
            "view": "cn_dynamic", "kind": "custom_query", "prompt": prompt, "local_query": query,
            "scope_symbols": ["SZ000001", "SH600000"],
        }}
        completed = []

        def run_job(_kind, _owner, operation, *, stream_output):
            self.assertTrue(stream_output)
            completed.append(operation("b" * 32, lambda _: None, lambda _: None, lambda *_: None))
            return {"job_id": "b" * 32, "status": "queued"}

        with (
            TestClient(self.mcp.app, base_url="http://127.0.0.1") as client,
            patch.object(ReportDataLoader, "load", return_value={"detail": {"df": holdings}}) as load,
            patch.object(self.mcp.ops, "dashboard", return_value={"as_of": "2026-12-14"}),
            patch.object(self.mcp.JOBS, "start", side_effect=run_job) as start,
            patch.object(custom_query, "_holdings_context", return_value="Verified local price history.") as history,
            patch.object(custom_query, "get_llm_settings", return_value={}),
            patch.object(custom_query, "load_llm_prompt", return_value="Scoped prompt.") as template,
            patch.object(custom_query, "request_llm", return_value="Scoped answer.") as model,
        ):
            denied = self.rpc(client, "member", "submit_chat_confirmation", request)
            self.assertTrue(denied["isError"])
            start.assert_not_called()
            accepted = self.rpc(client, "admin", "submit_chat_confirmation", request)["structuredContent"]
            self.assertEqual(accepted["status"], "accepted")
            self.assertEqual(self.rpc(client, "admin", "submit_chat_confirmation", request)["structuredContent"], accepted)
            start.assert_called_once()
            load.assert_called_once()
            model.assert_called_once()
            template.assert_called_once()
            self.assertEqual(template.call_args.args, ("custom_query",))
            self.assertEqual(template.call_args.kwargs["query"], prompt)
            data = template.call_args.kwargs["data_context"]
            self.assertIn("Confirmed holdings (2): SH600000, SZ000001", data)
            self.assertNotIn("SH600519", data)
            self.assertEqual(history.call_args.args[2]["SYMBOL"].tolist(), ["SH600000", "SZ000001"])
            self.assertEqual([row["SYMBOL"] for row in completed[0]["local_data"]["rows"]], ["SH600000", "SZ000001"])

            holdings.loc[1, "PNL RATIO"] = 0.6
            changed = {**request, "submission_id": "c" * 32}
            rejected = self.rpc(client, "admin", "submit_chat_confirmation", changed)["structuredContent"]
            self.assertEqual(rejected["status"], "rejected")
            self.assertIn("The filtered holdings changed.", rejected["error"])
            start.assert_called_once()

    def test_explicit_analysis_list_bounds_free_research_and_presets(self):
        symbols = ["SH601808", "SZ300191", "SH600583"]
        names = {**dict(zip(symbols, ["中海油服", "潜能恒信", "海油工程"])), "SH600519": "贵州茅台"}
        returns = pd.DataFrame({
            "symbol": symbols[:2], "return_pct": [0.1, 0.2], "window_complete": [True, True],
            "window_start_date": ["20251215", "20251215"],
        })
        completed = []

        def run_job(_kind, _owner, operation, *, stream_output):
            completed.append(operation("b" * 32, lambda _: None, lambda _: None, lambda *_: None))
            return {"job_id": "b" * 32, "status": "queued"}

        with (
            TestClient(self.mcp.app, base_url="http://127.0.0.1") as client,
            patch.object(FileInfo, "latest_instruments", return_value=(names, "20261215")),
            patch.object(self.mcp.JOBS, "start", side_effect=run_job) as start,
            patch.object(custom_query, "_load_holdings") as holdings,
            patch.object(custom_query, "_latest_trade_date", return_value="20261215"),
            patch.object(custom_query, "_load_returns", return_value=returns) as history,
            patch.object(custom_query, "get_llm_settings", return_value={}),
            patch.object(custom_query, "load_llm_prompt", return_value="Scoped prompt.") as template,
            patch.object(custom_query, "request_llm", return_value="Scoped answer.") as model,
        ):
            base = {"view": "cn", "kind": "custom_query", "symbols": symbols}
            for index, goal in enumerate((
                {"prompt": "分析这三家公司的基本面和近一年走势", "year_return": True},
                {"preset": "holdings_growth_value"},
            ), start=1):
                with self.subTest(goal=goal):
                    request = {"submission_id": f"{index:032x}", "action": "submit_analysis",
                               "arguments": {**base, **goal}}
                    receipt = self.rpc(client, "admin", "submit_chat_confirmation", request)["structuredContent"]
                    self.assertEqual(receipt["status"], "accepted")
                    self.assertEqual(completed[-1]["symbols"], symbols)
                    self.assertEqual(history.call_args.args[:3], ("cn", symbols, "20261215"))
                    self.assertEqual(template.call_args.args, ("custom_query",))
                    data = template.call_args.kwargs["data_context"]
                    for symbol in symbols:
                        self.assertIn(f"{symbol}: {names[symbol]}", data)
                    self.assertNotIn("SH600519", data)
                    self.assertIn("adjusted close return +10.00%", data)
                    self.assertIn("return for SH600583 through 20261215", data)
                    self.assertIn("Confirmed instruments (3)", template.call_args.kwargs["page_context"])

            for index, invalid in enumerate((
                {"preset": "selected_stock_value"},
                {"prompt": "分析名单", "symbol": symbols[0]},
                {"prompt": "分析名单", "symbols": [symbols[0], symbols[0]]},
            ), start=3):
                with self.subTest(invalid=invalid):
                    request = {"submission_id": f"{index:032x}", "action": "submit_analysis",
                               "arguments": {**base, **invalid}}
                    receipt = self.rpc(client, "admin", "submit_chat_confirmation", request)["structuredContent"]
                    self.assertEqual(receipt["status"], "rejected")
            holdings.assert_not_called()
            self.assertEqual(start.call_count, 2)
            self.assertEqual(model.call_count, 2)
            self.assertEqual(template.call_count, 2)


if __name__ == "__main__":
    unittest.main()
