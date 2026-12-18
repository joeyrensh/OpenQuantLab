from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import time as clock
import unittest
from unittest.mock import patch

from finance.dashreport.chat_context import ConversationStore
from finance.dashreport.chat_state import ChatState


class ChatStatePersistenceTest(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.entered = patch(
            "finance.dashreport.chat_state.database_path",
            return_value=self.root / "accounts.sqlite3",
        )
        self.entered.start()
        self.addCleanup(self.entered.stop)
        self.store = ChatState()

    def test_legacy_and_missing_field_conversation_payloads_restore(self):
        old_payload = {
            "instrument_set": {
                "market": "us",
                "terms": ["NVIDIA"],
                "symbols": ["NVDA"],
                "id": "a" * 32,
            },
            "listed_group_ids": ["a" * 32],
        }
        self.store.save_conversation("owner", "tab", old_payload, ttl=60)
        restored_payload = self.store.load_conversation("owner", "tab")
        restored = ConversationStore._deserialize(restored_payload)
        self.assertEqual(restored.instrument_set.symbols, ("NVDA",))
        self.assertEqual(restored.listed_group(1).market, "us")

    def test_corrupt_and_unsupported_conversation_payloads_degrade_cleanly(self):
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute(
                "INSERT INTO conversations (owner, conversation_id, payload, expires_at) VALUES (?, ?, ?, ?)",
                ("owner", "corrupt", "{not-json", 9999999999),
            )
            connection.execute(
                "INSERT INTO conversations (owner, conversation_id, payload, expires_at) VALUES (?, ?, ?, ?)",
                ("owner", "future", json.dumps({"schema_version": 99, "data": {}}), 9999999999),
            )
        self.assertIsNone(self.store.load_conversation("owner", "corrupt"))
        self.assertIsNone(self.store.load_conversation("owner", "future"))
        restored = ConversationStore._deserialize({"schema_version": 1, "results": {"bad": {}}})
        self.assertEqual(restored.results, {})

    def test_conversation_payloads_are_versioned_and_capacity_is_enforced(self):
        for index in range(4):
            self.store.save_conversation(
                "owner", f"tab-{index}", {"listed_group_ids": []}, ttl=60, limit=2,
            )
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            payload = connection.execute(
                "SELECT payload FROM conversations WHERE owner = ? LIMIT 1", ("owner",),
            ).fetchone()[0]
            count = connection.execute(
                "SELECT count(*) FROM conversations WHERE owner = ?", ("owner",),
            ).fetchone()[0]
        self.assertEqual(json.loads(payload)["schema_version"], 1)
        self.assertLessEqual(count, 2)

    def test_capacity_cleanup_uses_bounded_batches_until_within_limit(self):
        expires_at = clock() + 10
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.executemany(
                "INSERT INTO conversations (owner, conversation_id, payload, expires_at) VALUES (?, ?, ?, ?)",
                [("owner", f"old-{index}", "{}", expires_at) for index in range(140)],
            )
            connection.executemany(
                """INSERT INTO artifacts (owner, artifact_id, kind, payload, observed_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [("owner", f"old-{index}", "query_result", "{}", index, expires_at) for index in range(140)],
            )
        self.store.save_conversation("owner", "new", {}, ttl=60, limit=3)
        self.store.save_artifact(
            "owner", "new", "query_result", {}, observed_at=141, ttl=60, limit=3,
        )
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            conversations = connection.execute(
                "SELECT count(*) FROM conversations WHERE owner = ?", ("owner",),
            ).fetchone()[0]
            artifacts = connection.execute(
                "SELECT count(*) FROM artifacts WHERE owner = ?", ("owner",),
            ).fetchone()[0]
        self.assertEqual(conversations, 3)
        self.assertEqual(artifacts, 3)

    def test_artifact_records_are_generic_ttl_scoped_and_capacity_bounded(self):
        with patch("finance.dashreport.chat_state.time", return_value=100):
            for index in range(3):
                self.store.save_artifact(
                    "owner", f"artifact-{index}", "query_result", {"value": index},
                    observed_at=index, ttl=10, limit=2,
                )
        with patch("finance.dashreport.chat_state.time", return_value=105):
            artifacts = self.store.list_artifacts("owner")
        self.assertEqual([item.id for item in artifacts], ["artifact-2", "artifact-1"])
        with patch("finance.dashreport.chat_state.time", return_value=105):
            self.assertEqual(self.store.load_artifact("owner", "artifact-2").payload, {"value": 2})
        with patch("finance.dashreport.chat_state.time", return_value=111):
            self.assertEqual(self.store.list_artifacts("owner"), [])


if __name__ == "__main__":
    unittest.main()
