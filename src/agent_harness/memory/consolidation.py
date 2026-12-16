"""Deterministic checks before a single optional comparison, never a model edit."""

import asyncio
import re

from agent_harness.core.messages import TextBlock, UserMessage

from .context import task_query
from .extraction import safe
from .manager import _fingerprint
from .progress import Changed
from .retrieval import ranked
from .store import body_key
from .topics import assignment, incompatible

# Never silently treat a proposed replacement as independent new knowledge,
# even when no existing target made it through keyword retrieval.
_REPLACEMENT = re.compile(
    r"改为|改用|改成|变更为|换成|取代|替换|不再|迁移到|instead of|replac(?:e|es|ing)|switch(?:ed)? to|no longer|changed? to",
    re.I,
)


def related_query(text):
    query = task_query([UserMessage(content=[TextBlock(text=text)])])
    # Adjacent CJK pairs and alphabetic identifier stems also match a changed value.
    extra = re.findall(r"(?=([\u3400-\u9fff]{2}))|([a-zA-Z]{3,})(?=[-_.\d])", query)
    return " ".join(dict.fromkeys([*query.split(), *(a or b for a, b in extra[:24])]))[
        :384
    ]


class MemoryConsolidator:
    def __init__(self, memory, binding, secrets, extractor):
        self.memory, self.binding, self.secrets, self.extractor = (
            memory,
            binding,
            secrets,
            extractor,
        )
        self.stats = extractor.stats

    def _lookup(self, tx, c):
        query = related_query(c.content)
        matches = (
            list(ranked(tx.rows((self.binding,), status="active"), query, 3))
            if query
            else []
        )
        direct = tx.get(
            (self.binding,),
            status="active",
            subject=c.subject,
            memory_type=c.memory_type,
        )
        if direct and not any(r["id"] == str(direct.id) for r in matches):
            matches.insert(0, direct.model_dump(mode="json"))
        return matches[:3]

    def _recheck(self, accepted, epoch, previous):
        with self.memory._store.transaction() as tx:
            current = tx.epoch(self.binding[1])
            if current != epoch:
                for c in accepted:
                    rows = self._lookup(tx, c)
                    if (
                        [(r["id"], r["revision"]) for r in rows] != previous[c.content]
                        or tx.blocked(self.binding[1], body_key(c.content))
                        or tx.blocked(self.binding[1], _fingerprint(c))
                    ):
                        raise Changed
            return current

    def _related(self, candidates, epoch):
        key = self.binding[1]
        pending = []
        seen = set()
        versions = {}
        values = {}
        for candidate in candidates:
            pair = assignment(candidate.content)
            if pair and not _REPLACEMENT.search(candidate.content):
                values.setdefault(pair[0], set()).add(pair[1])
        with self.memory._store.transaction() as tx:
            if tx.epoch(key) != epoch:
                raise Changed
            for c in candidates:
                if _REPLACEMENT.search(c.content):
                    self.stats.conflicts += 1
                    continue
                digest = body_key(c.content)
                if tx.blocked(key, digest) or tx.blocked(key, _fingerprint(c)):
                    self.stats.rejected += 1
                    continue
                if (
                    digest in seen
                    or tx.db.execute(
                        "SELECT 1 FROM memories WHERE scope_id=? AND content=?",
                        (key, c.content),
                    ).fetchone()
                ):
                    self.stats.duplicates += 1
                    continue
                seen.add(digest)
                pair = assignment(c.content)
                rows = self._lookup(tx, c)
                if pair and (
                    len(values.get(pair[0], ())) > 1
                    or any(incompatible(pair, r) for r in rows)
                ):
                    self.stats.conflicts += 1
                    continue
                versions[c.content] = [(r["id"], r["revision"]) for r in rows]
                if any(body_key(r["content"]) == digest for r in rows):
                    self.stats.duplicates += 1
                    continue
                if rows and (
                    not self.memory.config.use_memory
                    or any(
                        not safe(r["content"], self.secrets)
                        or not safe(r["subject"], self.secrets)
                        for r in rows
                    )
                ):
                    self.stats.rejected += 1
                    continue
                related = [
                    dict(id=r["id"], subject=r["subject"], content=r["content"])
                    for r in rows
                ]
                pending.append(
                    (c, dict(index=len(pending), content=c.content, related=related))
                )
        return pending, versions

    async def decide(self, candidates, epoch, check):
        if not candidates:
            return [], epoch
        pending, versions = await asyncio.to_thread(self._related, candidates, epoch)
        if not pending or (len(pending) == 1 and not pending[0][1]["related"]):
            return [c for c, _ in pending], epoch
        await check()
        results = (
            await self.extractor.request([item for _, item in pending], compare=True)
        ).decisions
        if sorted(d.index for d in results) != list(range(len(pending))):
            raise ValueError("Missing or duplicate decisions.")
        accepted = []
        for d in results:
            candidate, item = pending[d.index]
            if d.target is not None and (
                d.action == "ADD" or d.target not in {r["id"] for r in item["related"]}
            ):
                self.stats.rejected += 1
            elif d.action == "ADD":
                accepted.append(candidate)
            elif d.action == "NOOP":
                self.stats.duplicates += 1
            elif d.action in ("UPDATE", "MERGE", "CONFLICT"):
                self.stats.conflicts += 1
            else:
                self.stats.rejected += 1
        if accepted:
            epoch = await asyncio.to_thread(self._recheck, accepted, epoch, versions)
        return accepted, epoch
