"""Tests for updating the runtime (session / concurrency) section over MCP.

The runtime section is the one settings block that lives in two files: scoring_weights.json holds
the applied copy the Settings page and get_settings report, while llm_config.yaml holds the values
the app actually reads. An MCP update must therefore accept the section, validate it, write both
files, and report which values still need a service restart. Saves are last-write-wins -- these are
superadmin-only settings with no real concurrent writer -- so a stale revision must not block a
save, and an out-of-band llm_config.yaml edit must not be reverted by an unrelated save.
"""

import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from finance.mcp_service import operations
from finance.utility import app_config


class McpRuntimeSettingsTest(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.json_path = Path(self.tmp.name) / "scoring_weights.json"
        self.yaml_path = Path(self.tmp.name) / "llm_config.yaml"
        self.json_path.write_bytes(Path(operations.CONFIG).read_bytes())
        self.yaml_path.write_text(
            app_config.APP_CONFIG_PATH.read_text(encoding="utf-8"), encoding="utf-8"
        )
        self.patcher = [
            patch.object(operations, "CONFIG", self.json_path),
            patch.object(operations, "DEFAULT_CONFIG", self.json_path),
            patch.object(app_config, "APP_CONFIG_PATH", self.yaml_path),
            patch("finance.dashreport.pages.settings.export_dynamic_list", lambda *a, **k: None),
        ]
        for handle in self.patcher:
            handle.start()
        self.addCleanup(lambda: [handle.stop() for handle in self.patcher])
        self.addCleanup(self.tmp.cleanup)

    def _revision(self):
        return operations.settings("active")["revision"]

    def _yaml(self):
        from ruamel.yaml import YAML

        return YAML(typ="safe").load(self.yaml_path.read_text(encoding="utf-8"))

    def test_runtime_is_advertised_as_writable(self):
        self.assertIn("runtime", operations.settings("active")["writable_sections"])

    def test_update_writes_json_mirror_and_llm_config(self):
        result = operations.save_settings(
            {"runtime": {"max_conversations": 512, "global_concurrency": 6}},
            self._revision(),
        )
        self.assertEqual(result["status"], "saved")
        self.assertEqual(result["changed_sections"], ["runtime"])
        applied = json.loads(self.json_path.read_text(encoding="utf-8"))["runtime"]
        self.assertEqual(applied["max_conversations"], 512)
        self.assertEqual(applied["global_concurrency"], 6)
        # The same values must reach the file the app actually reads.
        config = self._yaml()
        self.assertEqual(config["features"]["mobile_chat"]["max_conversations"], 512)
        self.assertEqual(config["tasks"]["global_concurrency"], 6)

    def test_llm_config_comments_survive_the_round_trip(self):
        operations.save_settings({"runtime": {"session_idle_seconds": 3600}}, self._revision())
        self.assertIn(
            "Shared by the Dash app and the Strategy Assistant chat.",
            self.yaml_path.read_text(encoding="utf-8"),
        )

    def test_effective_report_splits_restart_from_live(self):
        result = operations.save_settings(
            {"runtime": {"global_concurrency": 8, "max_history_turns": 4}}, self._revision()
        )
        effective = result["runtime_effective"]
        self.assertIn("global_concurrency", effective["requires_restart"])
        self.assertIn("max_history_turns", effective["live"])

    def test_rejects_unknown_runtime_key(self):
        with self.assertRaises(ValueError) as ctx:
            operations.save_settings({"runtime": {"nope": 1}}, self._revision())
        self.assertIn("Unknown runtime setting", str(ctx.exception))

    def test_rejects_out_of_bounds_value(self):
        with self.assertRaises(ValueError):
            operations.save_settings(
                {"runtime": {"planner_slots": 9999}}, self._revision()
            )

    def test_rejects_non_integer_value(self):
        with self.assertRaises(ValueError):
            operations.save_settings(
                {"runtime": {"planner_slots": "2"}}, self._revision()
            )

    def test_rejects_per_account_above_current_global(self):
        # global_concurrency is 4 in the shipped config, so a per-account quota of 5 is invalid even
        # though both numbers are individually inside their bounds.
        with self.assertRaises(ValueError) as ctx:
            operations.save_settings(
                {"runtime": {"per_account_concurrency": 5}}, self._revision()
            )
        self.assertIn("must not exceed", str(ctx.exception))

    def test_allows_per_account_within_raised_global(self):
        # Raising the global ceiling in the same patch must make a larger per-account quota
        # acceptable, so the check judges the merged result rather than the shipped defaults.
        result = operations.save_settings(
            {"runtime": {"global_concurrency": 8, "per_account_concurrency": 6}},
            self._revision(),
        )
        self.assertEqual(result["status"], "saved")

    def test_rejects_lowering_global_below_per_account(self):
        with self.assertRaises(ValueError):
            operations.save_settings({"runtime": {"global_concurrency": 1}}, self._revision())

    def test_stale_or_missing_revision_still_saves(self):
        # Configuration is superadmin-only, so the newest submit wins instead of being vetoed by a
        # token that goes stale whenever the other service writes first. This is the case that used
        # to trap the user behind "Active settings changed" after merely refreshing the page.
        stale = "0" * 64
        result = operations.save_settings({"runtime": {"max_conversations": 7}}, stale)
        self.assertEqual(result["status"], "saved")
        self.assertEqual(
            json.loads(self.json_path.read_text(encoding="utf-8"))["runtime"]["max_conversations"], 7
        )
        self.assertEqual(self._yaml()["features"]["mobile_chat"]["max_conversations"], 7)
        # Omitting the argument entirely must work the same way.
        result = operations.save_settings({"runtime": {"max_conversations": 9}})
        self.assertEqual(self._yaml()["features"]["mobile_chat"]["max_conversations"], 9)

    def test_non_runtime_save_leaves_the_llm_config_edit_alone(self):
        revision = operations.settings("active")["revision"]
        # An out-of-band edit of llm_config.yaml is visible in the revision even though the JSON is
        # untouched, and a save of a different section neither needs a fresh revision nor rewrites the
        # YAML. (A runtime save does realign the whole runtime block -- that is the point of the
        # mirror, so the two files cannot disagree about the limits the page reports.)
        current = self._yaml()["features"]["mobile_chat"]["max_conversations"]
        edited = int(current) + 144
        self.yaml_path.write_text(
            re.sub(
                r"(max_conversations: )\d+",
                rf"\g<1>{edited}",
                self.yaml_path.read_text(encoding="utf-8"),
            ),
            encoding="utf-8",
        )
        self.assertNotEqual(revision, operations.settings("active")["revision"])
        result = operations.save_settings({"chart_display": {"kline_limit": 444}}, revision)
        self.assertEqual(result["status"], "saved")
        self.assertEqual(self._yaml()["features"]["mobile_chat"]["max_conversations"], edited)
        # The JSON mirror keeps its old value until a runtime save realigns the two files, which is
        # exactly the gap get_settings' revision now surfaces to the caller.
        self.assertNotEqual(
            json.loads(self.json_path.read_text(encoding="utf-8"))["runtime"]["max_conversations"],
            edited,
        )

    def test_rejected_patch_leaves_both_files_untouched(self):
        before_json = self.json_path.read_bytes()
        before_yaml = self.yaml_path.read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            operations.save_settings(
                {"runtime": {"max_conversations": 512, "planner_slots": 9999}},
                self._revision(),
            )
        self.assertEqual(self.json_path.read_bytes(), before_json)
        self.assertEqual(self.yaml_path.read_text(encoding="utf-8"), before_yaml)

    def test_other_sections_still_work(self):
        revision = self._revision()
        result = operations.save_settings({"chart_display": {"kline_limit": 333}}, revision)
        self.assertEqual(result["status"], "saved")
        applied = json.loads(self.json_path.read_text(encoding="utf-8"))
        self.assertEqual(applied["chart_display"]["kline_limit"], 333)
