"""Tests for the Settings "Runtime" section: llm_config.yaml round-trip + layout wiring.

The Runtime card mirrors a subset of llm_config.yaml (tasks / retention / chat). Saving must
write those values back into llm_config.yaml without destroying its comments, and the page must
register the new inputs without callback collisions.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from dash import Dash

from finance.dashreport.pages import settings


class WriteLlmRuntimeTest(TestCase):
    def test_sets_nested_values_and_preserves_comments(self):
        source = Path(settings.FINANCE_ROOT) / "conf" / "llm_config.yaml"
        original = source.read_text(encoding="utf-8")
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "llm_config.yaml"
            target.write_text(original, encoding="utf-8")
            with patch("finance.utility.app_config.APP_CONFIG_PATH", target):
                settings._write_llm_runtime({
                    "per_account_concurrency": 3,
                    "global_concurrency": 8,
                    "session_idle_seconds": 1234,
                    "max_history_turns": 7,
                })
            written = target.read_text(encoding="utf-8")
            # A known comment survives the round-trip rewrite.
            self.assertIn("Shared by the Dash app and the Strategy Assistant chat.", written)
            from ruamel.yaml import YAML
            data = YAML(typ="safe").load(written)
            self.assertEqual(data["tasks"]["per_account_concurrency"], 3)
            self.assertEqual(data["tasks"]["global_concurrency"], 8)
            self.assertEqual(data["features"]["mobile_chat"]["session_idle_seconds"], 1234)
            self.assertEqual(data["features"]["mobile_chat"]["max_history_turns"], 7)

    def test_rejects_per_account_exceeding_global(self):
        source = Path(settings.FINANCE_ROOT) / "conf" / "llm_config.yaml"
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "llm_config.yaml"
            target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
            with patch("finance.utility.app_config.APP_CONFIG_PATH", target):
                with self.assertRaises(ValueError):
                    settings._write_llm_runtime({"per_account_concurrency": 9, "global_concurrency": 2})


class RuntimeLayoutTest(TestCase):
    def test_runtime_inputs_present_and_callbacks_register(self):
        app = Dash(__name__)
        layout = settings.create_layout(app)
        app.layout = layout
        settings.register_callbacks(app)  # must not raise DuplicateCallback

        ids = set(self._iter_ids(layout))
        for key in settings.RUNTIME_KEYS:
            self.assertIn(f"input_rt_{key}", ids, key)
        self.assertIn("settings-panel-runtime", ids)

    @classmethod
    def _iter_ids(cls, node):
        component_id = getattr(node, "id", None)
        if isinstance(component_id, str):
            yield component_id
        children = getattr(node, "children", None)
        if children is None:
            return
        if not isinstance(children, (list, tuple)):
            children = [children]
        for child in children:
            if hasattr(child, "children") or hasattr(child, "id"):
                yield from cls._iter_ids(child)
