"""Regression tests for gateway table-card deduplication.

A model that pages market_screen by hand used to render one table per call, which made a
single answer unreadable (six stacked tables for one question). The client paginates on its
own, so repeated calls that differ only in offset must collapse into one card.
"""

from __future__ import annotations

from datetime import date

from finance.dashreport.gateway import merge_table_card


def card(offset, **extra):
    args = {"market": "us", "ret": [250], "sort_by": "dividend_yield", "limit": 200,
            "offset": offset}
    args.update(extra)
    return {"tool": "market_screen", "type": "table", "title": "美股筛选 · 股票", "args": args}


def test_hand_paged_calls_collapse_into_one_card():
    items, cards = [], {}

    # Exactly the sequence the planner produced for one question.
    for offset in (0, 200, 400, 800, 1000):
        merge_table_card(items, cards, card(offset))

    assert len(items) == 1
    assert items[0]["args"]["offset"] == 0


def test_earliest_offset_wins_even_when_seen_last():
    items, cards = [], {}

    for offset in (400, 0, 800):
        merge_table_card(items, cards, card(offset))

    assert len(items) == 1
    assert items[0]["args"]["offset"] == 0


def test_different_query_still_gets_its_own_card():
    items, cards = [], {}

    merge_table_card(items, cards, card(0))
    merge_table_card(items, cards, card(0, pe_max=30))
    merge_table_card(items, cards, card(0, market="cn"))
    merge_table_card(items, cards, {"tool": "query_table", "type": "table",
                                    "title": "明细", "args": {"view": "v"}})

    assert len(items) == 4


def test_missing_offset_key_matches_explicit_zero():
    items, cards = [], {}

    merge_table_card(items, cards, card(0))
    merge_table_card(items, cards, {"tool": "market_screen", "type": "table", "title": "t",
                                    "args": {"market": "us", "ret": [250],
                                             "sort_by": "dividend_yield", "limit": 200}})

    assert len(items) == 1


def test_unserialisable_argument_does_not_crash_the_turn():
    items, cards = [], {}

    merge_table_card(items, cards, card(0, as_of=date(2026, 12, 29)))
    merge_table_card(items, cards, card(200, as_of=date(2026, 12, 29)))

    assert len(items) == 1
