"""Short-lived server context for a Strategy Assistant conversation."""

from dataclasses import dataclass, field
import re
from time import monotonic
from unicodedata import normalize
from uuid import uuid4

from finance.utility.strategy_query import StrategyQuery


SESSION_IDLE_SECONDS = 30 * 60
MAX_CONVERSATIONS = 256
MAX_RESULTS = 8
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

    def prompt_fields(self):
        return {"id": self.id, "request": self.request, "question": self.question,
                "additions": self.additions, "analysis": self.analysis}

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

    def prompt_fields(self):
        return {"id": self.id, "market": self.market, "terms": self.terms, "symbols": self.symbols}


@dataclass
class Conversation:
    clarification: Clarification | None = None
    results: dict[str, QueryResult] = field(default_factory=dict)
    instrument_set: InstrumentSet | None = None
    last_activity: float = field(default_factory=monotonic)

    def remember(self, query, data):
        if query.view != data.get("view") or data.get("offset") != 0:
            return None
        result = QueryResult(
            query, data.get("holdings_as_of") or data.get("as_of"), data["total"],
            tuple(row["SYMBOL"] for row in data["rows"] if isinstance(row.get("SYMBOL"), str)),
        )
        self.results[result.id] = result
        while len(self.results) > MAX_RESULTS:
            del self.results[next(iter(self.results))]
        return result


class ConversationStore:
    def __init__(self):
        self.conversations = {}

    def get(self, owner, conversation_id):
        now = monotonic()
        for key, state in tuple(self.conversations.items()):
            if state.last_activity <= now - SESSION_IDLE_SECONDS:
                del self.conversations[key]
        key = (owner, conversation_id)
        state = self.conversations.pop(key, None) or Conversation()
        for result_id, result in tuple(state.results.items()):
            if result.observed_at <= now - SESSION_IDLE_SECONDS:
                del state.results[result_id]
        if state.instrument_set and state.instrument_set.observed_at <= now - SESSION_IDLE_SECONDS:
            state.instrument_set = None
        state.last_activity = now
        self.conversations[key] = state
        if len(self.conversations) > MAX_CONVERSATIONS:
            del self.conversations[next(iter(self.conversations))]
        return state
