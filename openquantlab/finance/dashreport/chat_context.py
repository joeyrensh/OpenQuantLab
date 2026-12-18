"""Short-lived, per-tab Strategy Assistant context."""

from dataclasses import dataclass, field, replace
from contextvars import ContextVar
import json
import logging
import re
from time import monotonic
from typing import Literal
from unicodedata import normalize
from uuid import uuid4

from finance.utility.strategy_query import StrategyQuery


SESSION_IDLE_SECONDS = 30 * 60
MAX_CONVERSATIONS = 256
MAX_STOCK_LISTS = 6
MAX_BACKTEST_RUNS = 6
CONTEXT_SCHEMA_VERSION = 1
LOG = logging.getLogger(__name__)
MARKET_ALIASES = {
    "cn": ("A股", "A 股", "A-share", "A-shares", "A share", "A shares", "CN"),
    "us": ("美股", "美国股票", "US", "U.S.", "US stock", "US stocks", "US equities", "US market"),
}
STRATEGY_ALIASES = {
    "main": ("主策略", "主组合", "main strategy", "main portfolio", "main holdings"),
    "dynamic": ("动态策略", "动态持仓", "动态组合", "动态选股", "dynamic"),
}
RANK_ALIASES = {
    "page_rank": ("原排名", "现有排名", "页面排名", "IDX", "page rank", "existing rank"),
    "holding_count": ("持仓数", "持仓数量", "持仓股票数", "持仓标的数", "holding count", "number of holdings"),
    "profit": ("盈亏金额", "盈亏额", "利润", "profit amount", "PROFIT"),
    "pnl_ratio": ("盈亏比率", "盈亏率", "收益率", "回报率", "PNL RATIO", "return ratio", "return rate"),
    "win_rate": ("胜率", "win rate", "win percentage"),
}


def _normalized(text):
    return normalize("NFKC", text).casefold().replace("–", "-").replace("‑", "-")


def dimensions(text, aliases):
    """Recognize catalog dimensions while leaving natural-language routing to the planner."""
    original = normalize("NFKC", text)
    text = _normalized(original)
    matches = set()
    for key, terms in aliases.items():
        for term in terms:
            case_sensitive = term in {"US", "CN"}
            pattern = re.escape(term if case_sensitive else _normalized(term))
            if term[0].isascii():
                pattern = r"(?<![A-Za-z0-9_])" + pattern
            if term[-1].isascii() and term[-1].isalnum():
                pattern += r"(?![A-Za-z0-9_])"
            if re.search(pattern, original if case_sensitive else text):
                matches.add(key)
                break
    return matches


def view_conflicts(view, text):
    if view is None:
        return False
    market, _, strategy = view.partition("_")
    markets = dimensions(text, MARKET_ALIASES)
    strategies = dimensions(text, STRATEGY_ALIASES)
    return (len(markets) == 1 and market not in markets) or (
        len(strategies) == 1 and (strategy or "main") not in strategies
    )


def market_answer(text):
    value = _normalized(text).strip().strip("。！!?？.")
    return next((market for market, aliases in MARKET_ALIASES.items()
                 if any(value == _normalized(alias).rstrip(".") for alias in aliases)), None)


@dataclass(frozen=True)
class Clarification:
    request: str
    question: str
    id: str = field(default_factory=lambda: uuid4().hex)
    additions: tuple[str, ...] = ()
    analysis: dict | None = None
    industry_lookup: dict | None = None

    def prompt_fields(self):
        return {"id": self.id, "request": self.request, "question": self.question,
                "additions": self.additions, "analysis": self.analysis, "industry_lookup": self.industry_lookup}

    def turns(self, answer):
        return (self.request, *self.additions, answer)

    def view_after_market(self, text):
        market = market_answer(text)
        if not market:
            return None
        strategies = dimensions(" ".join((self.request, *self.additions)), STRATEGY_ALIASES)
        if len(strategies) != 1:
            strategy = self.analysis.get("strategy") if self.analysis else None
            if strategies or not strategy:
                return None
        else:
            strategy = next(iter(strategies))
        return f"{market}_dynamic" if strategy == "dynamic" else market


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

    def matches_industry_query(self, market, source, query):
        return (self.market == market and bool(self.industry_source and self.industry_query)
                and source in {None, self.industry_source["source"]}
                and _normalized(self.industry_query).strip() == _normalized(query).strip())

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
        return {
            "id": self.id, "kind": self.kind, "market": self.market,
            "view": self.view, "summary": self.summary, "meta": self.meta,
        }


@dataclass
class Conversation:
    clarification: Clarification | None = None
    results: dict[str, QueryResult] = field(default_factory=dict)
    instrument_sets: dict[str, InstrumentSet] = field(default_factory=dict)
    backtest_runs: dict[str, BacktestRun] = field(default_factory=dict)
    instrument_set: InstrumentSet | None = None
    industry_catalogs: dict[tuple[str, str], dict] = field(default_factory=dict)
    listed_group_ids: tuple[str, ...] = ()
    last_activity: float = field(default_factory=monotonic)
    max_stock_lists: int = MAX_STOCK_LISTS

    def artifacts(self):
        artifacts = [
            Artifact(
                result.id, "query_result", result.query.view.split("_", 1)[0], result.query.view,
                f"{result.total} matching holdings",
                result.observed_at,
                {"as_of": result.as_of, "total": result.total, "sample_symbols": result.sample_symbols},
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
                {"terms": item.terms, "symbols": item.symbols, "industry_source": item.industry_source},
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
        )[:MAX_BACKTEST_RUNS]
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
        }

    @staticmethod
    def _deserialize(payload):
        try:
            if not isinstance(payload, dict):
                raise ValueError("Conversation payload must be an object.")
            version = payload.get("schema_version", 0)
            if version not in (0, CONTEXT_SCHEMA_VERSION):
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
            )
        except Exception as exc:
            LOG.warning("Discarding invalid mobile chat context payload: %s", type(exc).__name__)
            return Conversation()

    def get(self, owner, conversation_id, *, max_stock_lists=None,
            session_idle_seconds=SESSION_IDLE_SECONDS, max_conversations=MAX_CONVERSATIONS):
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
