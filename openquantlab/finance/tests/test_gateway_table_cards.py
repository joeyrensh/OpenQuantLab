"""Regression tests for gateway table-card deduplication.

A model that pages by hand renders one table per call, which made a single answer unreadable
(six stacked tables for one question). The client paginates on its own, so repeated calls that
differ only in offset/limit must collapse into one card - in both the live ``results`` the client
draws and the persisted timeline used for restore.
"""

from __future__ import annotations

from datetime import date

from finance.dashreport.gateway import collapse_repeated_tables, merge_table_card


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


def test_changing_limit_alongside_offset_is_still_the_same_table():
    """The reported regression: query_table(detail, limit=30) then (limit=20, offset=5).

    Ignoring only ``offset`` left two cards, because the model also resized the page. Both
    calls describe one table, and the second page is a strict subset of the first here.
    """
    items, cards = [], {}
    holdings = {"view": "cn_dynamic", "table": "detail"}

    merge_table_card(items, cards, {"tool": "query_table", "type": "table", "title": "持仓",
                                    "args": {**holdings, "limit": 30, "offset": 0}})
    merge_table_card(items, cards, {"tool": "query_table", "type": "table", "title": "持仓",
                                    "args": {**holdings, "limit": 20, "offset": 5}})

    assert len(items) == 1
    assert items[0]["args"]["limit"] == 30          # widest page is the one kept


def test_narrower_page_never_replaces_a_wider_one():
    items, cards = [], {}
    holdings = {"view": "cn_dynamic", "table": "detail"}

    merge_table_card(items, cards, {"tool": "query_table", "type": "table", "title": "持仓",
                                    "args": {**holdings, "limit": 5, "offset": 0}})
    assert len(items) == 1
    merge_table_card(items, cards, {"tool": "query_table", "type": "table", "title": "持仓",
                                    "args": {**holdings, "limit": 2, "offset": 0}})
    assert items[0]["args"]["limit"] == 5


def test_row_number_lookup_stays_a_separate_card():
    """row_number is a real scope change (one position), not a page of the same table."""
    items, cards = [], {}
    base = {"view": "cn_dynamic", "table": "detail", "limit": 10}

    merge_table_card(items, cards, {"tool": "query_table", "type": "table", "title": "t",
                                    "args": {**base, "offset": 0}})
    merge_table_card(items, cards, {"tool": "query_table", "type": "table", "title": "t",
                                    "args": {**base, "row_number": 7}})

    assert len(items) == 2


def collapse(offset=None, limit=None, **extra):
    out = {"tool": "query_table", "data": {"rows": [], "total": 21}}
    out["pagination"] = {"view": "cn_dynamic", "table": "detail",
                         **({"offset": offset} if offset is not None else {}),
                         **({"limit": limit} if limit is not None else {}), **extra}
    return out


def test_live_results_lose_the_duplicate_page():
    """The client draws ``results``, so dedup has to happen there too, not just the timeline."""
    kept = collapse_repeated_tables([collapse(0, 30), collapse(5, 20)])

    assert len(kept) == 1
    assert kept[0]["pagination"]["limit"] == 30


def test_distinct_tables_and_unpaginated_outputs_survive():
    chart = {"tool": "get_chart", "data": {"url": "/x"}}

    kept = collapse_repeated_tables([
        collapse(0, 10),
        collapse(10, 10),
        collapse(0, 10, symbol="SH600519"),
        chart,
    ])

    assert [out["tool"] for out in kept] == ["query_table", "query_table", "get_chart"]
    assert kept[0]["pagination"]["offset"] == 0            # the first page anchors the card
    assert kept[1]["pagination"]["symbol"] == "SH600519"   # a filter change is its own table


def test_missing_pagination_keys_default_to_one_display_page():
    kept = collapse_repeated_tables([collapse(), collapse()])

    assert len(kept) == 1

