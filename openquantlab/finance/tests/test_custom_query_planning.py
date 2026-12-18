import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd

from finance.utility import custom_query


def plan_data(**overrides):
    return {
        "scope": "industries",
        "operation": "standard",
        "strategy_sources": ["active_page"],
        "data_sources": ["industry_map", "market_history"],
        "symbol_scope": "strategy_universe",
        "window_type": "sessions",
        "window_value": 10,
        "additional_windows": [],
        "top_n": None,
        "include_closed_positions": False,
        "peer_comparison": False,
        "industry_return_scope": "market",
        **overrides,
    }


class CustomQueryPlanningTest(unittest.TestCase):
    def test_explicit_top_n_is_not_capped_by_the_default_peer_limit(self):
        parsed = custom_query._parse_plan(
            json.dumps(plan_data(top_n=300)),
            active_page="main",
            selected_symbol="AAA",
        )

        self.assertEqual(parsed["top_n"], 300)

    def test_unspecified_top_n_remains_unset_for_configured_web_limit(self):
        parsed = custom_query._parse_plan(
            json.dumps(plan_data()),
            active_page="main",
            selected_symbol="AAA",
        )

        self.assertIsNone(parsed["top_n"])
        with patch.object(
            custom_query, "get_llm_feature_settings",
            return_value={"peer_research_limit": 10},
        ):
            self.assertEqual(custom_query._configured_peer_research_limit(), 10)

    def test_planner_windows_are_validated_and_deduplicated(self):
        parsed = custom_query._parse_plan(
            json.dumps(plan_data(additional_windows=[
                {"window_type": "calendar_days", "window_value": 30},
                {"window_type": "sessions", "window_value": 10},
            ])),
            active_page="main",
            selected_symbol="AAA",
        )

        self.assertEqual(parsed["additional_windows"], [
            {"window_type": "calendar_days", "window_value": 30},
        ])
        windows = custom_query._requested_window_plans(parsed)
        self.assertEqual(
            [(window["window_type"], window["window_value"]) for window in windows],
            [("sessions", 10), ("calendar_days", 30)],
        )

    def test_invalid_top_n_is_rejected(self):
        for value in (0, -1, True, 2.5, "300"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                custom_query._parse_plan(
                    json.dumps(plan_data(top_n=value)),
                    active_page="main",
                    selected_symbol="AAA",
                )

    def test_peer_comparison_requires_selected_symbol_and_sources(self):
        with self.assertRaisesRegex(ValueError, "selected-symbol peer comparison"):
            custom_query._parse_plan(
                json.dumps(plan_data(peer_comparison=True)),
                active_page="main",
            )

        with self.assertRaisesRegex(ValueError, "missing data sources"):
            custom_query._parse_plan(
                json.dumps(plan_data(peer_comparison=True)),
                active_page="main",
                selected_symbol="AAA",
            )

    def test_planner_failure_is_not_replaced_by_a_regex_fallback(self):
        with (
            patch.object(custom_query, "load_llm_prompt", return_value="planner prompt"),
            patch.object(custom_query, "get_llm_settings", return_value={}),
            patch.object(
                custom_query, "request_llm",
                side_effect=RuntimeError("planner unavailable"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "planner unavailable"):
                custom_query.run_custom_query("show holdings", "cn")


class PeerResearchLimitTest(unittest.TestCase):
    def setUp(self):
        self.symbols = [f"SH{index:06d}" for index in range(600000, 600013)]
        self.industry_map = pd.DataFrame({
            "symbol": self.symbols,
            "industry": ["Semiconductors"] * len(self.symbols),
        })
        self.returns = pd.DataFrame({
            "symbol": self.symbols,
            "window_complete": [True] * len(self.symbols),
            "return_pct": [index / 100 for index in range(len(self.symbols))],
            "partial_return_pct": [None] * len(self.symbols),
            "window_start_date": ["20261201"] * len(self.symbols),
            "observed_sessions": [10] * len(self.symbols),
        })
        self.latest = pd.DataFrame({
            "symbol": self.symbols,
            "name": self.symbols,
            "close": [10.0] * len(self.symbols),
            "pe": [12.0] * len(self.symbols),
            "total_value": [100.0] * len(self.symbols),
        })
        self.plan = {"window_type": "sessions", "window_value": 10}

    def test_default_web_research_limit_only_restricts_candidate_list(self):
        context = custom_query._selected_industry_peer_context(
            self.symbols[0], self.industry_map, self.returns, self.latest,
            self.plan, "cn", "20261217", research_limit=10,
        )
        text = "\n".join(context)

        self.assertIn("Fundamental web-research candidates: 10/12", text)
        self.assertIn("all mapped members were calculated", text)
        self.assertEqual(text.count("| adjusted_return="), 10)

    def test_explicit_top_n_overrides_default_web_research_limit(self):
        context = custom_query._selected_industry_peer_context(
            self.symbols[0], self.industry_map, self.returns, self.latest,
            self.plan, "cn", "20261217", top_n=300, research_limit=10,
        )
        text = "\n".join(context)

        self.assertIn("Fundamental web-research candidates: 12/12", text)
        self.assertIn("limit=300 (explicit user-requested TOP_N)", text)
        self.assertEqual(text.count("| adjusted_return="), 12)


class BacktestQueryContextTest(unittest.TestCase):
    def test_planner_receives_the_exact_backtest_universe(self):
        raw_plan = plan_data(scope="none", data_sources=[], symbol_scope="strategy_universe")
        requests = iter([json.dumps(raw_plan), "Analysis complete."])

        def request_llm(_settings, prompt, **_kwargs):
            return next(requests)

        with (
            patch.object(custom_query, "load_llm_prompt", return_value="prompt") as prompt_loader,
            patch.object(custom_query, "get_llm_settings", return_value={}),
            patch.object(custom_query, "request_llm", side_effect=request_llm),
            patch("finance.dashreport.backtest_tasks.backtest_log_dir", return_value=Path("/missing-run")),
            patch.object(custom_query, "_canonical_metric_context", return_value="Canonical metrics."),
        ):
            answer = custom_query.run_custom_query(
                "Review this backtest",
                "cn",
                selected_symbol="SH600000",
                query_context={
                    "kind": "backtest",
                    "run_id": "a" * 32,
                    "market": "cn",
                    "symbols": ["sh600000", "SZ000001"],
                    "date": "2026-12-17",
                },
            )

        self.assertEqual(answer, "Analysis complete.")
        page_context = prompt_loader.call_args_list[0].kwargs["page_context"]
        self.assertIn("run_id=" + "a" * 32, page_context)
        self.assertIn("cutoff_date=2026-12-17", page_context)
        self.assertIn("exact_backtest_symbols (2): SH600000, SZ000001", page_context)

    def test_planned_backtest_holdings_load_the_exact_symbols(self):
        symbols = ["SH600000", "SZ000001"]
        raw_plan = plan_data(
            scope="holdings",
            data_sources=["holdings_snapshot"],
            symbol_scope="active_universe",
        )
        requests = iter([json.dumps(raw_plan), "Analysis complete."])

        with (
            TemporaryDirectory() as run_dir,
            patch.object(custom_query, "load_llm_prompt", return_value="prompt"),
            patch.object(custom_query, "get_llm_settings", return_value={}),
            patch.object(custom_query, "request_llm", side_effect=lambda *_args, **_kwargs: next(requests)),
            patch("finance.dashreport.backtest_tasks.backtest_log_dir", return_value=Path(run_dir)),
            patch.object(custom_query, "_latest_trade_date", return_value="20261217"),
            patch.object(custom_query, "_load_backtest_universe", return_value=pd.DataFrame({"SYMBOL": symbols})) as load_universe,
            patch.object(custom_query, "_holdings_context", return_value="All backtest holdings."),
            patch.object(custom_query, "_planned_strategy_context", return_value=""),
            patch.object(custom_query, "_canonical_metric_context", return_value="Canonical metrics."),
        ):
            answer = custom_query.run_custom_query(
                "Review all backtest holdings",
                "cn",
                query_context={
                    "kind": "backtest",
                    "run_id": "a" * 32,
                    "market": "cn",
                    "symbols": symbols,
                    "date": "2026-12-17",
                },
            )

        self.assertEqual(answer, "Analysis complete.")
        self.assertEqual(load_universe.call_count, 2)
        for call_args in load_universe.call_args_list:
            self.assertEqual(call_args.args, ("cn", symbols, "20261217"))

    def test_backtest_query_requires_a_nonempty_symbol_list(self):
        with self.assertRaisesRegex(ValueError, "selected symbol list is empty"):
            custom_query.run_custom_query(
                "Review this backtest",
                "cn",
                query_context={"kind": "backtest", "market": "cn", "symbols": []},
            )


if __name__ == "__main__":
    unittest.main()
