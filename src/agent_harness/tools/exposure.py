"""One run's bounded proposals and immutable per-request execution boundary."""

import json
from dataclasses import dataclass

from agent_harness.core.estimation import estimate_tool
from agent_harness.core.tool_types import ExposurePolicy
from agent_harness.llm.errors import ModelCompatibilityError
from agent_harness.llm.functions import resolve_functions
from agent_harness.llm.types import NamedFunction

from .context import ToolContext
from .registry import ActiveToolSet
from .search import SEARCH, SearchIndex, SearchTool


@dataclass(frozen=True, slots=True)
class ExposureStatus:
    policy: ExposurePolicy
    loaded: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    schema_tokens: int = 0
    request_count: int = 0
    last_matches: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RequestSnapshot:
    run_id: str
    turn: int
    attempt: int
    declarations: tuple[bytes, ...]
    allowed: ActiveToolSet

    def restrict(self, definitions, allowed):
        """An adapter may narrow the signed-off projection, never expand it."""
        declarations = tuple(d.model_dump_json().encode() for d in definitions)
        if not set(declarations).issubset(self.declarations):
            raise ModelCompatibilityError("Adapter changed a tool definition.")
        tools = ActiveToolSet(
            [self.allowed.get(n) for n in allowed if self.allowed.contains(n)]
        )
        return RequestSnapshot(
            self.run_id, self.turn, self.attempt, declarations, tools
        )


def available(tool):
    return tool.available is None or tool.available()


def check_policy(active, policy, choice):
    if active.contains(SEARCH):
        raise ModelCompatibilityError("Reserved internal tool: search_tools.")
    if active.contains("load_skill") and active.get("load_skill").exposure != "direct":
        raise ModelCompatibilityError("load_skill requires direct exposure.")
    if isinstance(choice, NamedFunction):
        if not active.contains(choice.name):
            raise ModelCompatibilityError("Named tool_choice is not active.")
        tool = active.get(choice.name)
        if tool.exposure == "hidden" or not available(tool):
            raise ModelCompatibilityError("Named tool_choice hidden or unavailable.")
        if tool.exposure == "deferred" and (
            not policy.max_deferred_tools_per_run
            or estimate_tool(tool.definition) > policy.max_deferred_schema_tokens
        ):
            raise ModelCompatibilityError(
                "Named tool_choice exceeds deferred tool budget."
            )
    return any(active.get(n).exposure != "hidden" for n in active.list_names())


class RunExposure:
    def __init__(self, active, policy=ExposurePolicy(), choice=None):
        check_policy(active, policy, choice)
        self.active = active
        self.policy = policy
        self.choice = choice
        self.direct = {}
        self.deferred = {}
        for name in active.list_names():
            tool = active.get(name)
            if tool.exposure == "direct":
                self.direct[name] = tool
            elif tool.exposure == "deferred":
                self.deferred[name] = tool
        self.loaded = {}
        self.pending = {}
        self.proposal = None
        self.request_count = 0
        self.last_matches = ()
        self._index = None
        self._available = ()
        self.search = None
        if isinstance(choice, NamedFunction):
            if choice.name in self.deferred:
                self.loaded[choice.name] = estimate_tool(
                    self.deferred[choice.name].definition
                )
        elif choice != "none" and self.deferred:
            self.search = SearchTool.create(self._search, policy)

    def status(self):
        return ExposureStatus(
            self.policy,
            tuple(self.loaded),
            tuple(self.pending),
            sum(self.loaded.values()) + sum(self.pending.values()),
            self.request_count,
            self.last_matches,
        )

    def candidates(self):
        tools = dict(self.direct)
        if self.search and any(available(t) for t in self.deferred.values()):
            tools[SEARCH] = self.search
        tools.update((n, self.deferred[n]) for n in self.loaded)
        return tools

    def definitions(self):
        return [t.definition for t in self.candidates().values() if available(t)]

    def snapshot(self, definitions, record):
        projected, allowed = resolve_functions(definitions, self.choice)
        candidates = self.candidates()
        payloads = []
        for d in projected:
            tool = candidates.get(d.name)
            if tool is None or d.model_dump_json().encode() != tool._declaration:
                raise ModelCompatibilityError("Tool identity changed before request.")
            payloads.append(tool._declaration)
        self.request_count = len(projected)
        return RequestSnapshot(
            record.run_id,
            record.turn,
            record.model_attempts + 1,
            tuple(payloads),
            ActiveToolSet([candidates[n] for n in allowed]),
        )

    async def _search(self, query: str, context: ToolContext, limit=None):
        self.proposal = None
        # Bindings are frozen for this run. Re-evaluate availability on each search.
        current = tuple(n for n, t in self.deferred.items() if available(t))
        if self._index is None or current != self._available:
            self._index = SearchIndex(self.active.metadata(n) for n in current)
            self._available = current
        used = self.loaded | self.pending
        hits = self._index.rank(
            query, int(limit or self.policy.search_default_limit), known=used
        )
        scheduled = {}
        result = {
            "scheduled_tools": [],
            "already_loaded": [],
            "already_scheduled": [],
            "not_loaded": [],
            "available_from": "next_turn",
            "matched": len(hits),
            "status": "matched" if hits else "no_match",
        }
        tokens = sum(used.values())
        for hit in hits:
            name = hit.name
            if name in self.loaded:
                result["already_loaded"].append(name)
                continue
            if name in self.pending:
                result["already_scheduled"].append(name)
                continue
            if len(used) + len(scheduled) >= self.policy.max_deferred_tools_per_run:
                reason = "count_limit"
            else:
                cost = estimate_tool(self.deferred[name].definition)
                if tokens + cost <= self.policy.max_deferred_schema_tokens:
                    scheduled[name] = cost
                    tokens += cost
                    summary = " ".join(hit.description[:160].split())
                    result["scheduled_tools"].append(
                        dict(name=name, description=summary)
                    )
                    continue
                reason = "schema_budget"
            result["not_loaded"].append(dict(name=name, reason=reason))
        text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        self.proposal = (context.call_id, scheduled, tuple(h.name for h in hits))
        return text

    def committed(self, snapshot, call, wrapped):
        """Only a successful, durable result from this run's own handler counts."""
        if (
            call.name != SEARCH
            or not snapshot.allowed.contains(SEARCH)
            or snapshot.allowed.get(SEARCH) is not self.search
        ):
            return
        proposal, self.proposal = self.proposal, None
        if proposal and proposal[0] == call.id and not wrapped.message.is_error:
            self.pending.update(proposal[1])
            self.last_matches = proposal[2]

    def advance(self):
        for name, cost in self.pending.items():
            if available(self.deferred[name]):
                self.loaded[name] = cost
        self.pending.clear()

    def clear(self):
        self.pending.clear()
        self.loaded.clear()
        self._index = None
        self._available = ()
        self.proposal = None
        self.search = None
