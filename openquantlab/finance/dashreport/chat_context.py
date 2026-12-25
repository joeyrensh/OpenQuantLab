"""Short-lived, per-tab Strategy Assistant context."""

from contextvars import ContextVar
from dataclasses import dataclass, field, replace
import json
import logging
import re
from time import monotonic, time
from typing import Literal
from uuid import uuid4

from finance.utility.app_config import get_feature_int
from finance.utility.strategy_query import StrategyQuery


# Every retention / limit knob below is read from llm_config.yaml (features.mobile_chat) with
# the previous hardcoded value kept as the fallback, so behavior is unchanged unless overridden.
SESSION_IDLE_SECONDS = get_feature_int("mobile_chat", "session_idle_seconds", 30 * 60)
MAX_CONVERSATIONS = get_feature_int("mobile_chat", "max_conversations", 256)
MAX_STOCK_LISTS = get_feature_int("mobile_chat", "max_stock_lists", 6, maximum=100)
MAX_BACKTEST_RUNS = get_feature_int("mobile_chat", "max_backtest_runs", 6, maximum=100)
# Rounds handed to the model. Deliberately separate from the retained-history window
# below: widening what a second device can read back must not change what the planner
# sees, so the LLM prompt still uses only the last few turns. This one is not configurable:
# it must never move with the restore window.
LLM_HISTORY_TURNS = 6
# Rounds retained on the server so the same account can restore its conversation, in
# true order, from another device. Overridable by ``features.mobile_chat.max_history_turns``.
MAX_HISTORY_TURNS = get_feature_int("mobile_chat", "max_history_turns", 20, maximum=100)
# Most chart/table render references attached to a single retained round, so a second
# device can re-request them instead of carrying expiring payloads across machines.
MAX_TIMELINE_ITEMS = get_feature_int("mobile_chat", "max_timeline_items", 8, maximum=100)
# Hard ceiling on the ordered event list, independent of how many rounds are retained.
MAX_TIMELINE_EVENTS = get_feature_int("mobile_chat", "max_timeline_events", 80, maximum=2000)
CONTEXT_SCHEMA_VERSION = 2
LOG = logging.getLogger(__name__)

# Keys copied verbatim into a stored chart/table re-request reference. A view_url, figure
# or any row data never lands here: only the arguments needed to ask MCP again.
_RENDER_KEYS = ("tool", "type", "title", "view", "kind", "run_id", "symbol", "days", "query", "args")


def _render_items(items):
    """Normalize one round's display references, keeping only re-request-safe fields."""
    if not items:
        return []
    kept = []
    for item in items[:MAX_TIMELINE_ITEMS]:
        if not isinstance(item, dict):
            continue
        entry = {}
        for key in _RENDER_KEYS:
            value = item.get(key)
            if value is None or isinstance(value, (str, int, float, bool)):
                if isinstance(value, str):
                    value = value[:160]
                entry[key] = value
            elif isinstance(value, (list, dict)):
                entry[key] = value
        if entry.get("tool") or entry.get("type"):
            kept.append(entry)
    return kept


@dataclass(frozen=True)
class Clarification:
    request: str
    question: str
    id: str = field(default_factory=lambda: uuid4().hex)
    additions: tuple[str, ...] = ()
    analysis: dict | None = None
    industry_lookup: dict | None = None

    def prompt_fields(self):
        return {
            "id": self.id,
            "original_request": self.request,
            "question_asked": self.question,
            "follow_ups": list(self.additions),
        }

    def turns(self, answer):
        return (self.request, *self.additions, answer)


@dataclass(frozen=True)
class QueryResult:
    query: StrategyQuery
    as_of: str | None
    total: int
    sample_symbols: tuple[str, ...]
    id: str = field(default_factory=lambda: uuid4().hex)
    observed_at: float = field(default_factory=monotonic)

    def prompt_fields(self):
        return {"id": self.id, "view": self.query.view, "as_of": self.as_of, "total": self.total,
                "query": self.query.model_dump(mode="json")}


@dataclass(frozen=True)
class InstrumentSet:
    market: str
    terms: tuple[str, ...]
    symbols: tuple[str, ...]
    id: str = field(default_factory=lambda: uuid4().hex)
    observed_at: float = field(default_factory=monotonic)
    industry_source: dict | None = None
    industry_query: str | None = None

    def prompt_fields(self):
        return {"id": self.id, "market": self.market, "terms": self.terms, "symbols": self.symbols,
                "industry_source": self.industry_source}


@dataclass(frozen=True)
class BacktestRun:
    id: str
    market: str
    symbols: tuple[str, ...]
    status: str
    trade_date: str | None
    return_pct: float | None
    observed_at: float = field(default_factory=monotonic)

    def prompt_fields(self):
        return {
            "id": self.id, "market": self.market, "symbols": self.symbols,
            "status": self.status, "trade_date": self.trade_date, "return_pct": self.return_pct,
        }


@dataclass(frozen=True)
class Artifact:
    id: str
    kind: Literal["query_result", "instrument_set", "backtest_run"]
    market: str | None
    view: str | None
    summary: str
    observed_at: float
    meta: dict
    reference: QueryResult | InstrumentSet | BacktestRun = field(repr=False, compare=False)

    def prompt_fields(self):
        fields = {
            "id": self.id, "kind": self.kind, "market": self.market,
            "view": self.view, "summary": self.summary, "meta": self.meta,
        }
        if "group_number" in self.meta:
            fields["group_number"] = self.meta["group_number"]
        return fields


@dataclass
class Conversation:
    clarification: Clarification | None = None
    results: dict[str, QueryResult] = field(default_factory=dict)
    instrument_sets: dict[str, InstrumentSet] = field(default_factory=dict)
    backtest_runs: dict[str, BacktestRun] = field(default_factory=dict)
    instrument_set: InstrumentSet | None = None
    industry_catalogs: dict[tuple[str, str], dict] = field(default_factory=dict)
    listed_group_ids: tuple[str, ...] = ()
    turns: list[dict[str, str]] = field(default_factory=list)
    # Ordered display history, kept separate from ``turns`` so the planner prompt and the
    # ``turns`` API contract never change. Each entry is a compact, wall-clock-stamped
    # reference (text plus render recipes) that a second device can replay in real order.
    timeline: list[dict] = field(default_factory=list)
    last_event_at: float = 0.0
    event_seq: int = 0
    # The account's pending preview card, in Pending.as_state() form. Keeping it here is
    # what lets a preview survive a Dash restart and be confirmed from another device.
    confirmation: dict | None = None
    last_activity: float = field(default_factory=monotonic)
    max_stock_lists: int = MAX_STOCK_LISTS
    history_turns: int = MAX_HISTORY_TURNS
    max_backtest_runs: int = MAX_BACKTEST_RUNS

    def record_turn(self, user_text: str, assistant_summary: str, *, max_turns: int = LLM_HISTORY_TURNS,
                    at: float | None = None, items: list[dict] | None = None):
        user = str(user_text or "")[:1500]
        assistant = str(assistant_summary or "Completed.")[:600]
        self.turns.append({"user": user, "assistant": assistant})
        # The model only reads the last few turns; a wider window is trimmed away. The
        # ordered timeline keeps its own, larger, configured window for cross-device
        # restore, so widening the latter can never change what the planner is given.
        if len(self.turns) > max_turns:
            self.turns = self.turns[-max_turns:]
        stamp = at if at is not None else time()
        self.event_seq += 1
        self.timeline.append({"seq": self.event_seq, "at": stamp, "kind": "qa",
                              "user": user, "assistant": assistant,
                              "items": _render_items(items)})
        self.last_event_at = stamp
        self._trim_timeline()

    def _trim_timeline(self):
        limit = min(max(1, int(self.history_turns)), MAX_TIMELINE_EVENTS)
        if len(self.timeline) > limit:
            del self.timeline[:len(self.timeline) - limit]

    def artifacts(self):
        group_map = {artifact_id: idx for idx, artifact_id in enumerate(self.listed_group_ids, 1)}
        artifacts = [
            Artifact(
                result.id, "query_result", result.query.view.split("_", 1)[0], result.query.view,
                f"{result.total} matching holdings",
                result.observed_at,
                {
                    "as_of": result.as_of, "total": result.total, "sample_symbols": result.sample_symbols,
                    "query": result.query.model_dump(mode="json"),
                    **({"group_number": group_map[result.id]} if result.id in group_map else {}),
                },
                result,
            )
            for result in self.results.values() if result.total
        ]
        sets = dict(self.instrument_sets)
        if self.instrument_set:
            sets.setdefault(self.instrument_set.id, self.instrument_set)
        artifacts.extend(
            Artifact(
                item.id, "instrument_set", item.market, None,
                f"{len(item.symbols)} instruments",
                item.observed_at,
                {
                    "terms": item.terms, "symbols": item.symbols, "industry_source": item.industry_source,
                    **({"group_number": group_map[item.id]} if item.id in group_map else {}),
                },
                item,
            )
            for item in sets.values()
        )
        artifacts.extend(
            Artifact(
                item.id, "backtest_run", item.market, "backtest",
                f"{item.status} backtest with {len(item.symbols)} instruments",
                item.observed_at,
                {
                    "symbols": item.symbols, "status": item.status,
                    "trade_date": item.trade_date, "return_pct": item.return_pct,
                },
                item,
            )
            for item in self.backtest_runs.values()
        )
        return sorted(artifacts, key=lambda item: item.observed_at, reverse=True)

    def artifact(self, artifact_id):
        return next((artifact for artifact in self.artifacts() if artifact.id == artifact_id), None)

    def remember_backtest_run(self, data):
        run_id = data.get("run_id")
        market = data.get("market")
        symbols = data.get("symbols")
        status = data.get("status")
        if (
            not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id)
            or market not in {"cn", "us"} or not isinstance(symbols, list) or not symbols
            or any(not isinstance(symbol, str) or not symbol for symbol in symbols)
            or not isinstance(status, str)
        ):
            return None
        run = BacktestRun(
            run_id, market, tuple(dict.fromkeys(symbols)), status,
            data.get("date") if isinstance(data.get("date"), str) else None,
            data.get("return_pct") if isinstance(data.get("return_pct"), (int, float)) else None,
        )
        self.backtest_runs[run.id] = run
        retained = sorted(
            self.backtest_runs.values(), key=lambda item: item.observed_at, reverse=True,
        )[:self.max_backtest_runs]
        self.backtest_runs = {item.id: item for item in retained}
        return run

    def remember_instrument_set(self, instrument_set):
        existing_sets = dict(self.instrument_sets)
        if self.instrument_set:
            existing_sets.setdefault(self.instrument_set.id, self.instrument_set)
        matching = [
            existing for existing in existing_sets.values()
            if existing.market == instrument_set.market and existing.symbols == instrument_set.symbols
        ]
        if matching:
            retained_id = max(matching, key=lambda item: item.observed_at).id
            instrument_set = replace(instrument_set, id=retained_id)
            replaced_ids = {item.id for item in matching if item.id != retained_id}
            for existing_id in replaced_ids:
                self.instrument_sets.pop(existing_id, None)
            if replaced_ids:
                self.listed_group_ids = tuple(
                    retained_id if listed_id in replaced_ids else listed_id
                    for listed_id in self.listed_group_ids
                )
        self.instrument_sets[instrument_set.id] = instrument_set
        self.instrument_set = instrument_set
        self.trim_stock_lists()

    def trim_stock_lists(self):
        sets = dict(self.instrument_sets)
        if self.instrument_set:
            sets.setdefault(self.instrument_set.id, self.instrument_set)
        keep = {
            artifact.id
            for artifact in sorted(
                (artifact for artifact in self.artifacts()
                 if artifact.kind in {"query_result", "instrument_set"}),
                key=lambda artifact: artifact.observed_at, reverse=True,
            )
            [:self.max_stock_lists]
        }
        self.results = {key: value for key, value in self.results.items() if key in keep}
        self.instrument_sets = {key: value for key, value in sets.items() if key in keep}
        if self.instrument_set and self.instrument_set.id not in keep:
            self.instrument_set = (
                self.instrument_sets[next(reversed(self.instrument_sets))] if self.instrument_sets else None
            )

    def instrument_groups(self):
        artifacts = [
            artifact for artifact in sorted(
                self.artifacts(), key=lambda item: item.observed_at, reverse=True,
            )
            if artifact.kind in {"query_result", "instrument_set"}
        ]
        return [
            artifact.reference for artifact in artifacts[:self.max_stock_lists]
        ]

    def listed_group(self, number):
        if not 1 <= number <= len(self.listed_group_ids):
            return None
        reference = self.listed_group_ids[number - 1]
        return self.instrument_sets.get(reference) or (
            self.instrument_set if self.instrument_set and self.instrument_set.id == reference else None
        ) or self.results.get(reference)

    def remember_industry_constituents(self, groups, limit, query=None):
        """Pin the union of complete constituent groups independently of display pagination."""
        if not groups or any(
            not group["complete"] or group["offset"] != 0 or group["next_offset"] is not None
            or not group["total"] or group["total"] != len(group["rows"])
            for group in groups
        ):
            return None
        markets = {group["market"] for group in groups}
        scopes = {(group["source"], group["classification"]) for group in groups}
        symbols = tuple(dict.fromkeys(row["SYMBOL"] for group in groups for row in group["rows"]))
        if len(markets) != 1 or len(scopes) != 1 or not 1 <= len(symbols) <= limit:
            return None
        terms = tuple(group["industry"]["name"] for group in groups)
        sources = [
            {key: group[key] for key in ("industry", "classification", "source", "source_url", "as_of")}
            for group in groups
        ]
        source = sources[0]
        if len(sources) > 1:
            dates = {item["as_of"] for item in sources}
            source = {**source, "industry": {"name": " / ".join(terms), "code": None, "parent": None, "level": None},
                      "source_url": None, "as_of": dates.pop() if len(dates) == 1 else None, "sources": sources}
        result = InstrumentSet(markets.pop(), terms, symbols, industry_source=source, industry_query=query)
        self.remember_instrument_set(result)
        return result

    def remember(self, query, data):
        total = data.get("total")
        if (
            query.view != data.get("view") or data.get("offset") != 0
            or type(total) is not int or total <= 0
        ):
            return None
        result = QueryResult(
            query, data.get("holdings_as_of") or data.get("as_of"), total,
            tuple(row["SYMBOL"] for row in data["rows"] if isinstance(row.get("SYMBOL"), str)),
        )
        query_key = json.dumps(query.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
        matching = []
        for existing_id, existing in tuple(self.results.items()):
            existing_key = json.dumps(existing.query.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
            if (
                existing_id != result.id and existing_key == query_key
                and existing.total == result.total and existing.sample_symbols == result.sample_symbols
            ):
                matching.append(existing)
        if matching:
            retained_id = max(matching, key=lambda item: item.observed_at).id
            replaced_ids = {item.id for item in matching if item.id != retained_id}
            result = replace(result, id=retained_id)
            for existing_id in replaced_ids:
                self.results.pop(existing_id, None)
            if replaced_ids:
                self.listed_group_ids = tuple(
                    retained_id if listed_id in replaced_ids else listed_id
                    for listed_id in self.listed_group_ids
                )
        self.results[result.id] = result
        self.trim_stock_lists()
        return result


class ConversationStore:
    def __init__(self, storage=None, max_stock_lists=MAX_STOCK_LISTS):
        self.conversations = {}
        self.storage = storage
        self.max_stock_lists = max_stock_lists
        self.current = ContextVar(f"conversation_{id(self)}", default=None)

    @staticmethod
    def _serialize_instrument_set(instrument_set):
        return {
            "market": instrument_set.market,
            "terms": instrument_set.terms,
            "symbols": instrument_set.symbols,
            "id": instrument_set.id,
            "observed_at": instrument_set.observed_at,
            "industry_source": instrument_set.industry_source,
            "industry_query": instrument_set.industry_query,
        }

    @staticmethod
    def _deserialize_instrument_set(instrument_set):
        return InstrumentSet(
            market=instrument_set["market"], terms=tuple(instrument_set.get("terms", ())),
            symbols=tuple(instrument_set["symbols"]), id=instrument_set.get("id", uuid4().hex),
            observed_at=instrument_set.get("observed_at", monotonic()),
            industry_source=instrument_set.get("industry_source"),
            industry_query=instrument_set.get("industry_query"),
        )

    @staticmethod
    def _serialize(state):
        clarification = state.clarification
        instrument_sets = dict(state.instrument_sets)
        if state.instrument_set:
            instrument_sets.setdefault(state.instrument_set.id, state.instrument_set)
        return {
            "schema_version": CONTEXT_SCHEMA_VERSION,
            "clarification": ({
                "request": clarification.request,
                "question": clarification.question,
                "id": clarification.id,
                "additions": clarification.additions,
                "analysis": clarification.analysis,
                "industry_lookup": clarification.industry_lookup,
            } if clarification else None),
            "results": {
                key: {
                    "query": result.query.model_dump(mode="json"),
                    "as_of": result.as_of,
                    "total": result.total,
                    "sample_symbols": result.sample_symbols,
                    "id": result.id,
                    "observed_at": result.observed_at,
                }
                for key, result in state.results.items()
            },
            "instrument_sets": {
                key: ConversationStore._serialize_instrument_set(value)
                for key, value in instrument_sets.items()
            },
            "instrument_set_id": state.instrument_set.id if state.instrument_set else None,
            "backtest_runs": {
                key: {
                    "id": run.id, "market": run.market, "symbols": run.symbols,
                    "status": run.status, "trade_date": run.trade_date,
                    "return_pct": run.return_pct, "observed_at": run.observed_at,
                }
                for key, run in state.backtest_runs.items()
            },
            "industry_catalogs": [
                {"market": key[0], "source": key[1], "catalog": value}
                for key, value in state.industry_catalogs.items()
            ],
            "listed_group_ids": state.listed_group_ids,
            "turns": state.turns[-LLM_HISTORY_TURNS:],
            "timeline": state.timeline,
            "last_event_at": state.last_event_at,
            "event_seq": state.event_seq,
            "confirmation": state.confirmation,
        }

    @staticmethod
    def _deserialize(payload):
        try:
            if not isinstance(payload, dict):
                raise ValueError("Conversation payload must be an object.")
            version = payload.get("schema_version", 0)
            if version not in (0, 1, CONTEXT_SCHEMA_VERSION):
                raise ValueError(f"Unsupported context schema version: {version!r}")
            clarification = payload.get("clarification")
            serialized_sets = payload.get("instrument_sets") or (
                {payload["instrument_set"]["id"]: payload["instrument_set"]}
                if payload.get("instrument_set") else {}
            )
            instrument_sets = {
                key: ConversationStore._deserialize_instrument_set(value)
                for key, value in serialized_sets.items()
            }
            if clarification:
                clarification = {
                    **clarification,
                    "additions": tuple(clarification.get("additions", ())),
                }
            results = {}
            for key, result in payload.get("results", {}).items():
                results[key] = QueryResult(
                    StrategyQuery.model_validate(result["query"]),
                    result.get("as_of"), result["total"],
                    tuple(result.get("sample_symbols", ())), result.get("id", key),
                    result.get("observed_at", monotonic()),
                )
            backtest_runs = {
                key: BacktestRun(
                    item.get("id", key), item["market"], tuple(item["symbols"]), item["status"],
                    item.get("trade_date"), item.get("return_pct"), item.get("observed_at", monotonic()),
                )
                for key, item in payload.get("backtest_runs", {}).items()
            }
            turns = [
                {"user": str(t["user"])[:1500], "assistant": str(t["assistant"])[:600]}
                for t in payload.get("turns", [])
                if isinstance(t, dict) and isinstance(t.get("user"), str) and isinstance(t.get("assistant"), str)
            ][-LLM_HISTORY_TURNS:]
            # A v1 payload predates the ordered display history, so rebuild a plain
            # question-and-answer timeline from its retained turns; a v2 payload carries the
            # real, timestamped events. Either way the planner window above stays the same.
            timeline = [entry for entry in payload.get("timeline", []) if isinstance(entry, dict)]
            last_event_at = payload.get("last_event_at") or 0.0
            event_seq = max([int(entry.get("seq", 0)) for entry in timeline], default=0)
            if not timeline:
                event_seq = len(turns)
                last_event_at = 0.0
                timeline = [{"seq": index, "at": 0.0, "kind": "qa", **turn, "items": []}
                            for index, turn in enumerate(turns, 1)]
            return Conversation(
                clarification=Clarification(**clarification) if clarification else None,
                results=results,
                instrument_sets=instrument_sets,
                backtest_runs=backtest_runs,
                instrument_set=instrument_sets.get(payload.get("instrument_set_id")) or (
                    instrument_sets[next(reversed(instrument_sets))] if instrument_sets else None
                ),
                industry_catalogs={
                    (item["market"], item["source"]): item["catalog"]
                    for item in payload.get("industry_catalogs", [])
                },
                listed_group_ids=tuple(payload.get("listed_group_ids", ())),
                turns=turns,
                timeline=timeline,
                last_event_at=float(last_event_at),
                event_seq=event_seq,
                confirmation=(
                    payload["confirmation"] if isinstance(payload.get("confirmation"), dict) else None
                ),
            )
        except Exception as exc:
            LOG.warning("Discarding invalid mobile chat context payload: %s", type(exc).__name__)
            return Conversation()

    def get(self, owner, conversation_id, *, max_stock_lists=None,
            session_idle_seconds=SESSION_IDLE_SECONDS, max_conversations=MAX_CONVERSATIONS,
            max_history_turns=MAX_HISTORY_TURNS, max_backtest_runs=MAX_BACKTEST_RUNS):
        now = monotonic()
        key = (owner, conversation_id)
        stock_list_limit = self.max_stock_lists if max_stock_lists is None else max_stock_lists
        if self.storage:
            payload = self.storage.load_conversation(owner, conversation_id)
            state = self._deserialize(payload) if payload else Conversation()
        else:
            for existing_key, existing_state in tuple(self.conversations.items()):
                if existing_state.last_activity <= now - session_idle_seconds:
                    del self.conversations[existing_key]
            state = self.conversations.pop(key, None) or Conversation()
        state.max_stock_lists = stock_list_limit
        state.history_turns = max_history_turns
        state.max_backtest_runs = max_backtest_runs
        for result_id, result in tuple(state.results.items()):
            if result.observed_at <= now - session_idle_seconds:
                del state.results[result_id]
        for set_id, instrument_set in tuple(state.instrument_sets.items()):
            if instrument_set.observed_at <= now - session_idle_seconds:
                del state.instrument_sets[set_id]
        for run_id, run in tuple(state.backtest_runs.items()):
            if run.observed_at <= now - session_idle_seconds:
                del state.backtest_runs[run_id]
        if state.instrument_set and state.instrument_set.observed_at <= now - session_idle_seconds:
            state.instrument_set = None
        state.trim_stock_lists()
        state.last_activity = now
        if self.storage:
            self.current.set((owner, conversation_id, state, session_idle_seconds, max_conversations))
        else:
            self.conversations[key] = state
            while len(self.conversations) > max_conversations:
                del self.conversations[next(iter(self.conversations))]
        return state

    def flush_current(self):
        current = self.current.get()
        self.current.set(None)
        if current and self.storage:
            owner, conversation_id, state, session_idle_seconds, max_conversations = current
            self.storage.save_conversation(owner, conversation_id, self._serialize(state),
                                          ttl=session_idle_seconds, limit=max_conversations)
