"""Literal keyword matching and safe, one-way Markdown views."""

import heapq
import re

from .store import decode_tags


def ranked(rows, query, limit):
    phrase = query.casefold().strip()
    words = tuple(dict.fromkeys(phrase.split()))

    def matches():
        for row in rows:
            title = row["subject"].casefold()
            tags = tuple(t.casefold() for t in decode_tags(row["tags"]))
            body = row["content"].casefold()
            hits = tuple(
                6
                if w in title
                else 4
                if any(w in tag for tag in tags)
                else 1
                if w in body
                else 0
                for w in words
            )
            if any(hits):
                yield (
                    (
                        title == phrase,
                        phrase in tags,
                        sum(bool(v) for v in hits),
                        sum(hits),
                        phrase in body,
                    ),
                    row,
                )

    # rows arrive in deterministic time/id order. nlargest preserves ties.
    return (r for _, r in heapq.nlargest(limit, matches(), key=lambda pair: pair[0]))


def literal(value):
    if re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", value):
        return value
    return re.sub(r"([!-/:-@\[-\x60{-~])", r"\\\1", value)


def markdown(records):
    lines = ["# Agent Harness Memory", ""]
    for r in records:
        lines.extend(
            [
                f"## {r.scope.value} · {r.memory_type.value} · {literal(r.subject)}",
                "",
                f"- Scope ID: \x60{r.scope_id}\x60",
                f"- ID: \x60{r.id}\x60",
                f"- Revision: {r.revision}",
                f"- Pinned: {str(r.pinned).lower()}",
                f"- Updated: {r.updated_at.isoformat()}",
                "- Tags: " + ", ".join(map(literal, r.tags)),
            ]
        )
        for source in r.sources:
            fields = [source.kind, source.created_at.isoformat()]
            for name in (
                "session_id",
                "entry_id",
                "message_id",
                "run_id",
                "tool_call_id",
            ):
                value = getattr(source, name)
                if value:
                    fields.append(f"{name}={literal(value)}")
            lines.append("- Source: " + " · ".join(fields))
        fence = "\x60" * (
            1 + max([2, *[len(match) for match in re.findall(r"\x60+", r.content)]])
        )
        lines.extend(["", fence + "text", r.content, fence, ""])
    return "\n".join(lines)
