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

from starlette.testclient import TestClient

from finance.mcp_service.chat_submissions import ChatSubmissions, RejectedSubmission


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


if __name__ == "__main__":
    unittest.main()
