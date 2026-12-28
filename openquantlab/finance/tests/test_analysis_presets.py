"""Regression tests for the shared AI-analysis prompt presets (custom_query_presets.yaml).

These presets are the single source of truth for BOTH the Dash table panel and the Chat
agent (server.py list_analysis_presets / submit_preset_analysis read the same file). The tests
lock the intent of preset 1 "Best Opportunities in Holdings": the model must not judge a stock
cheap on PE alone, must cross-check fundamentals via web evidence, and must separate genuine
value / growth from value traps. If someone loosens the wording, these assertions fail.
"""

from unittest import TestCase

from finance.dashreport.pages.common_prompt_presets import (common_prompt_expand, common_prompt_summary,
                                                            load_common_prompt_presets)


class PromptPresetTest(TestCase):
    def setUp(self):
        self.presets = load_common_prompt_presets()
        self.by_value = {preset["value"]: preset for preset in self.presets}

    def test_expected_presets_present_and_shaped(self):
        self.assertEqual(
            [preset["value"] for preset in self.presets],
            ["holdings_growth_value", "selected_stock_value", "industry_cycle_top10",
             "industry_main_strategy_value"],
        )
        for preset in self.presets:
            self.assertTrue(preset.get("label"))
            self.assertTrue(preset.get("prompt"))
            self.assertLessEqual(len(preset["prompt"]), 8000)  # submit_analysis hard cap

    def test_only_holdings_preset_is_universewide(self):
        # Preset 1 spans all holdings; the other three are per-symbol (custom_query_plan/
        # submit_preset_analysis require a single symbol for them).
        self.assertFalse(self.by_value["holdings_growth_value"].get("requires_symbol"))
        for value in ("selected_stock_value", "industry_cycle_top10", "industry_main_strategy_value"):
            self.assertTrue(self.by_value[value].get("requires_symbol"), value)

    def test_best_oppositions_definitions_and_percentile_rule(self):
        prompt = self.by_value["holdings_growth_value"]["prompt"]
        # The three terms must be explicitly defined.
        for term in ("低估价值", "成长价值", "疑似价值陷阱"):
            self.assertIn(term, prompt)
        # Valuation must use own-history percentile (5y/10y), never raw PE absolute alone.
        self.assertIn("历史分位", prompt)
        self.assertIn("5 年", prompt)
        self.assertIn("10 年", prompt)
        self.assertIn("不得仅凭绝对 PE", prompt)
        # PE/PB lean on local data first but are explicitly not limited to local.
        self.assertIn("PE", prompt)
        self.assertIn("PB", prompt)
        self.assertIn("优先取本地", prompt)
        self.assertIn("不局限本地", prompt)
        # Ancillary holdings metrics are reference only, not required or decisive.
        self.assertIn("参考", prompt)
        self.assertIn("非决定项", prompt)
        # Effort must stay bounded so a holdings-wide query is fast: local pre-screen first,
        # only a small shortlist web-verified, no per-stock or repeated lookups.
        self.assertIn("不要对每只持仓逐一联网检索", prompt)
        self.assertIn("不超过 20 只", prompt)
        self.assertIn("不要反复检索", prompt)

    def test_selected_stock_preset_defines_investment_value(self):
        prompt = self.by_value["selected_stock_value"]["prompt"]
        # "投资价值" must be defined via the same 低估 + 成长 angles, with percentile-based
        # valuation and ancillary metrics kept as reference (not required/decisive).
        self.assertIn("投资价值", prompt)
        self.assertIn("低估", prompt)
        self.assertIn("成长", prompt)
        self.assertIn("历史分位", prompt)
        self.assertIn("疑似价值陷阱", prompt)
        self.assertIn("不局限本地", prompt)
        self.assertIn("非决定项", prompt)
        self.assertIn("不要反复检索", prompt)

    def test_dash_box_shows_short_summary_but_sends_full_prompt(self):
        # The editable box is filled with the short summary, yet the model receives the full
        # prompt: an untouched summary expands to prompt, and it is always shorter than prompt.
        for preset in self.presets:
            summary = common_prompt_summary(preset["value"])
            self.assertEqual(summary, preset["summary"])
            self.assertLess(len(summary), len(preset["prompt"]))
            self.assertEqual(common_prompt_expand(summary), preset["prompt"])
        # A user-edited question is sent verbatim, never expanded.
        custom = "帮我看这只票最近怎么样"
        self.assertEqual(common_prompt_expand(custom), custom)
        self.assertEqual(common_prompt_expand(""), "")


