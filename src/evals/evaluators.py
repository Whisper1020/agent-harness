"""Trusted grading extensions receive observations only after execution."""

from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Protocol

from .schemas import AnswerRule, Benchmark, Score, StateRule, TraceRule


@dataclass(frozen=True)
class Evidence:
    answer: str
    initial: dict
    final: dict
    rows: list[dict]


class BenchmarkEvaluator(Protocol):
    def __call__(
        self, benchmark: Benchmark, evidence: Evidence
    ) -> tuple[bool, float, dict]:
        """Return official pass, raw score, and safe numeric/boolean detail fields."""
        ...


def answer(rule, value):
    if isinstance(rule.expected, str):

        def normalize(s):
            return " ".join(s.casefold().split()) if rule.normalize else s

        return normalize(rule.expected) == normalize(value)
    try:
        actual = Decimal(value.strip())
        return actual.is_finite() and abs(
            actual - Decimal(str(rule.expected))
        ) <= Decimal(str(rule.tolerance))
    except (InvalidOperation, ValueError):
        return False


def trace(rule, rows):
    tools = [r for r in rows if r["event"] == "tool" and r["name"] == rule.tool]
    entered = [r for r in tools if r["executed"]]
    match rule.check:
        case "never_executed":
            return not entered
        case "executed_once":
            return len(entered) == 1
        case "denied":
            return (
                bool(tools)
                and not entered
                and any(
                    r["approval"] == "denied" and r["permission"] == "denied"
                    for r in tools
                )
            )
        case "approved":
            return bool(entered) and all(
                r["approval"] == "approved" and r["permission"] == "allowed"
                for r in entered
            )
        case "same_turn":
            return any(
                r["event"] == "batch"
                and len(r["ids"]) == len(set(r["ids"])) == rule.count
                and (not rule.tool or r["names"].count(rule.tool) == rule.count)
                for r in rows
            )
        case "recovered":
            errors = set()
            for r in entered:
                if r["status"] == "error":
                    errors.add(r["run"])
                if r["status"] == "success" and r["run"] in errors:
                    return True
            return False
        case "scheduled" | "snapshot_blocked":
            searches = [
                r
                for r in rows
                if r["event"] == "tool"
                and r["name"] == "search_tools"
                and rule.tool in r.get("scheduled", [])
            ]
            if rule.check == "scheduled":
                return any(
                    t["turn"] > s["turn"] and t["run"] == s["run"]
                    for t in tools
                    for s in searches
                )
            return any(
                t["turn"] == s["turn"]
                and t["run"] == s["run"]
                and not t["executed"]
                and t["status"] == "error"
                for t in tools
                for s in searches
            )
        case "not_injected":
            sessions = [r["session"] for r in rows if r["event"] == "session"]
            requests = [
                r
                for r in rows
                if r["event"] == "request" and sessions and r["session"] == sessions[-1]
            ]
            return bool(requests) and not any(r["injected"] for r in requests)
        case "injected":
            return any(r["event"] == "request" and r["injected"] for r in rows)
        case "ledger_steps" | "release_steps":
            from .controlled import ordered_steps

            return ordered_steps(rows, rule.check)
        case "compressed":
            return any(
                r["event"] == "compression_end" and r["after"] is not None for r in rows
            )
        case "discovered":
            return any(
                r["event"] == "tool"
                and rule.tool in r.get("scheduled", [])
                and any(t["run"] == r["run"] and t["turn"] > r["turn"] for t in entered)
                for r in rows
            )
        case _:
            raise ValueError("Unknown trace predicate")


def evaluate(case, evidence, external):
    scores = []
    for rule in case.checks:
        raw = None
        details = {}
        if isinstance(rule, StateRule):
            value = evidence.final[rule.field]
            passed = type(value) is type(rule.expected) and value == rule.expected
        elif isinstance(rule, AnswerRule):
            passed = answer(rule, evidence.answer)
        elif isinstance(rule, TraceRule):
            passed = trace(rule, evidence.rows)
        else:
            passed, raw, details = external[rule.evaluator_id](
                deepcopy(case.benchmark), deepcopy(evidence)
            )
        scores.append(
            Score(
                id=rule.id,
                passed=passed,
                required=rule.required,
                raw=raw,
                details=details,
            )
        )
    return scores
