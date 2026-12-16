"""One session-owned idle worker. Only small references survive run completion."""

import asyncio
import json
import time
from collections import deque
from dataclasses import replace

from agent_harness.agent.context import (
    default_convert_to_llm,
    default_transform_context,
)
from agent_harness.agent.progress import RunEnd, RunStart
from agent_harness.core.messages import ToolCallBlock, UserMessage
from agent_harness.hooks import HookType
from agent_harness.session.storage import SessionError, SessionLocked

from .consolidation import MemoryConsolidator
from .extraction import REFUSAL, ExtractionStats, MemoryExtractor, OverBudget, eligible
from .manager import _digest
from .progress import Changed, Progress, read_evidence, reference, work_key
from .store import body_key
from .topics import assignment

INVALID_SOURCE = (
    SessionError,
    ValueError,
    KeyError,
    TypeError,
    IndexError,
    OSError,
    RecursionError,
)


def eligible_refusal(text):
    # A standalone refusal withdraws still-pending history from this session.
    return any(
        eligible(piece.strip(" ，,。:：！!"), ()) for piece in REFUSAL.split(text)
    )


def withdrawal(session, text):
    denied = {
        body_key(part.strip(" ，,。:：！!"))
        for part in REFUSAL.split(text)
        if part.strip()
    }
    request = None
    if not eligible_refusal(text):
        request = {"withdraw": session.id, "before": session.log.last_write.offset}
    return time.time(), request, denied


def record_refusal(session, event):
    """Honor an explicit withdrawal even after automatic extraction is turned off."""
    if not isinstance(event, RunEnd):
        return
    manager = session.manager
    memory = session.agent.memory_manager
    if not memory.scopes or manager.log.frozen or not manager.log.last_write:
        return
    items = [
        withdrawal(manager, m.content[0].text)
        for m in event.result.new_messages
        if isinstance(m, UserMessage)
        and len(m.content) == 1
        and REFUSAL.search(m.content[0].text)
    ]
    if items and memory._store.path.is_file():
        Progress(memory, None).persist(items)


class Revoked(Exception):
    pass


class Paused(Exception):
    pass


class MemoryScheduler:
    def __init__(self, session):
        self.session = session
        self.agent = session.agent
        self.memory = self.agent.memory_manager
        self.config = self.memory.config
        self.read_only = self._read_only()
        self.options = self.config.extraction
        self.stats = ExtractionStats()
        self.home = session.manager.home.resolve()
        self.startup = time.time()
        self.worker = None
        self.closed = False
        self.pending = []
        self.recent_values = deque(maxlen=128)
        self.force = False
        self.fresh = False
        self.wake = False
        self.generation = 0
        self.progress = None
        self.extractor = None
        self.unsubscribe = self.agent.subscribe(self._event)
        self._schedule()

    def _read_only(self):
        policy = getattr(self.agent._executor, "permission_policy", None)
        return getattr(policy, "mode", None) == "read-only"

    def _visible(self):
        return (
            self.agent._transform is default_transform_context
            and self.agent._convert is default_convert_to_llm
            and not self.agent._hooks.has(HookType.TRANSFORM_CONTEXT)
        )

    def _authorized(self):
        veto = self.memory.extraction_allowed
        try:
            return bool(
                self.memory.scopes
                and self.session.manager.home.resolve() == self.home
                and self.memory.config == self.config
                and self.read_only == self._read_only()
                and self._visible()
                and (veto is None or veto() is True)
            )
        except Exception:
            return False

    def _guard(self):
        if (
            self.closed
            or self.agent.is_running
            or self.generation != self.ticket
            or self.agent.requires_recovery
        ):
            raise Paused
        if not self._authorized():
            raise Revoked

    def _setup(self):
        if self.progress:
            return
        model = self.session.select(self.options.model or self.session.default)
        client = self.agent._client
        cfg = getattr(client, "config", None)
        endpoint = (
            cfg.providers[model.provider].base_url
            if hasattr(cfg, "providers")
            else None
        )
        partition = _digest(
            self.memory._allowed("project")[0][1],
            str(self.home),
            model.provider,
            model.id,
            endpoint,
            self.config.use_memory,
            self.options.auto_add,
            self.config.write_policy,
            self.read_only,
        )
        self.progress = Progress(self.memory, partition)
        self.extractor = MemoryExtractor(
            client, model, self.options, self.stats, self._guard
        )

    @property
    def secrets(self):
        return (*self.session.manager.secrets, *(self.agent._credentials or ()))

    def _event(self, event):
        if isinstance(event, RunStart):
            self.generation += 1
            self.visible = self._authorized()
            if self.worker and self.extractor and self.extractor.inflight:
                self.worker.cancel()
        elif isinstance(event, RunEnd):
            try:
                if self.visible and self._authorized():
                    self._record(event)
                else:
                    record_refusal(self.session, event)
            except Exception:
                self.stats.failures += 1
            self._schedule()

    def _record(self, event):
        session = self.session.manager
        result = event.result
        if session.log.frozen or session.log.deferred:
            return
        messages = []
        denied = set()
        explicit = False
        for msg in result.new_messages:
            if isinstance(msg, UserMessage) and len(msg.content) == 1:
                text = msg.content[0].text
                if REFUSAL.search(text):
                    explicit = True
                    self.pending.append(withdrawal(session, text))
                elif eligible(text, self.secrets):
                    messages.append(msg)
            if msg.role == "assistant":
                for block in msg.content:
                    if (
                        isinstance(block, ToolCallBlock)
                        and block.name == "write_memory"
                    ):
                        explicit = True
                        value = (block.arguments or {}).get("content")
                        if isinstance(value, str):
                            denied.add(body_key(value))
        if explicit:
            # Even an interrupted or denied foreground proposal must not fall back to auto-add.
            denied.update(body_key(m.content[0].text) for m in messages)
            self.pending.append((time.time(), None, denied))
        elif (
            messages
            and result.stop_reason == "completed"
            and not result.interrupted_batch
            and not session.pending
            and session.last_reason == "completed"
            and not session.run_id
        ):
            self.fresh = True
            self.pending.append(
                (time.time(), reference(session, event.run_id, messages), ())
            )

    def _schedule(self):
        if self.closed:
            return
        self.wake = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if not self.worker or self.worker.done():
            self.worker = loop.create_task(self._drive(), name="memory-extraction")

    async def wait_idle(self):
        while self.worker and not self.worker.done():
            await asyncio.shield(self.worker)
        return replace(self.stats)

    async def drain_on_exit(self):
        if self.options.exit_timeout:
            try:
                async with asyncio.timeout(self.options.exit_timeout):
                    await self.wait_idle()
            except TimeoutError:
                pass  # AgentSession.aclose cancels the owned request and releases its lease.

    async def process_pending(self):
        """Run one bounded batch even below threshold. Returns cumulative statistics."""
        await self.wait_idle()
        if not self.closed and not self.agent.is_running:
            self.force = True
            self._schedule()
        return await self.wait_idle()

    async def _drive(self):
        try:
            while self.wake and not self.closed and not self.agent.is_running:
                self.wake = False
                self.ticket = self.generation
                self._guard()
                self._setup()
                if self.pending:
                    items = self.pending[:]
                    await asyncio.to_thread(self.progress.persist, items)
                    del self.pending[: len(items)]
                self._guard()
                if self.startup is not None:
                    cutoff = self.startup
                    await self._batch(startup=cutoff)
                    self.startup = None
                if self.pending or self.wake:
                    self.wake = True
                    continue
                if self.force or self.fresh:
                    self._guard()
                    force, self.force = self.force, False
                    self.fresh = False
                    await self._batch(force=force)
        except Revoked:
            self._flush_refusals()
            self.pending.clear()
        except Paused:
            pass
        except asyncio.CancelledError:
            self.stats.cancelled += 1
        except Exception:
            self.stats.failures += 1
            self._flush_refusals()
        finally:
            self.worker = None
            if self.wake and not self.agent.is_running:
                self._schedule()

    async def _invalid(self, owner, key):
        self._guard()  # A foreground transition may have closed the old descriptor.
        self.stats.failures += 1
        await asyncio.to_thread(self.progress.release, owner, [key], "failed")

    async def _check(self, owner, keys, epoch):
        if not await asyncio.to_thread(self.progress.check_claim, owner, keys, epoch):
            raise Paused
        self._guard()

    def _screen_values(self, evidence):
        # A model can omit a clear assignment. A later incompatible value from
        # that session must not become authoritative solely because of the miss.
        current = {}
        known = {}
        for key, value in self.recent_values:
            known.setdefault(key, set()).add(value)
        for mid, (text, source) in evidence.items():
            pair = assignment(text) if len(text) <= 512 else None
            if pair:
                key = _digest(source.session_id, pair[0])
                value = _digest(key, pair[1])
                current[mid] = key, value
                known.setdefault(key, set()).add(value)
        for mid, (key, _) in current.items():
            if len(known[key]) > 1:
                del evidence[mid]
                self.stats.conflicts += 1
        return current

    async def _batch(self, **kw):
        self._guard()
        work = await asyncio.to_thread(
            self.progress.claim,
            self.options.batch_size,
            self.options.timeout,
            budget=self.options.max_input_tokens,
            **kw,
        )
        if not work:
            return
        owner, epoch, rows = work
        keys = [r["key"] for r in rows]
        try:
            self._guard()
            originals = {}
            evidence = {}
            payload = []
            used = []
            for row in rows:
                key = row["key"]
                try:
                    refs = json.loads(row["refs"])
                    if work_key(self.progress.scope, refs) != key:
                        raise ValueError("Source key mismatch.")
                    self._guard()
                    data = await asyncio.to_thread(
                        read_evidence, self.session.manager, refs, self.secrets
                    )
                    self._guard()
                    self.stats.messages += len(data)
                    part = [dict(id=k, text=v[0]) for k, v in data.items()]
                    self.extractor.prepare(payload + part)
                except SessionLocked:
                    await asyncio.to_thread(
                        self.progress.release, owner, [key], delay=2
                    )
                    self.stats.deferred += 1
                    continue
                except INVALID_SOURCE:
                    await self._invalid(owner, key)
                    continue
                except OverBudget:
                    await asyncio.to_thread(
                        self.progress.release,
                        owner,
                        [key],
                        "pending" if payload else "oversized",
                        budget=self.options.max_input_tokens,
                    )
                    self.stats.deferred += 1
                    continue
                originals[key] = refs
                evidence.update(data)
                payload.extend(part)
                used.append(key)
                self.stats.retries += int(bool(row["attempts"]))
            if not used:
                return
            candidates = []
            payload = await asyncio.to_thread(
                self.progress.filter_known, payload, self.stats
            )
            evidence = {p["id"]: evidence[p["id"]] for p in payload}
            observed = self._screen_values(evidence)
            payload = [p for p in payload if p["id"] in evidence]
            if payload:
                await self._check(owner, used, epoch)
                candidates = await self.extractor.extract(
                    payload, evidence, self.secrets
                )
                self._guard()
                consolidator = MemoryConsolidator(
                    self.memory, self.progress.binding, self.secrets, self.extractor
                )
                candidates, epoch = await consolidator.decide(
                    candidates, epoch, lambda: self._check(owner, used, epoch)
                )
            self._guard()
            if self.read_only:
                candidates = []
            if (
                candidates
                and self.options.auto_add
                and self.config.write_policy != "disabled"
            ):
                # Recheck indexed bytes after awaiting the provider.
                for key, refs in originals.items():
                    self._guard()
                    try:
                        current = await asyncio.to_thread(
                            read_evidence, self.session.manager, refs, self.secrets
                        )
                        if any(
                            mid in evidence
                            and (
                                mid not in current
                                or current[mid][0] != evidence[mid][0]
                            )
                            for _, mid, _ in refs["items"]
                        ):
                            raise ValueError("Changed evidence.")
                    except SessionLocked:
                        await asyncio.to_thread(
                            self.progress.release, owner, [key], delay=2
                        )
                        self.stats.deferred += 1
                    except INVALID_SOURCE:
                        await self._invalid(owner, key)
                    else:
                        continue
                    used.remove(key)
                    bad = {mid for _, mid, _ in refs["items"]}
                    candidates = [
                        c for c in candidates if c.sources[0].message_id not in bad
                    ]
                if not used:
                    return
                self._guard()
            self.stats.added += await asyncio.to_thread(
                self.progress.finish, owner, epoch, used, candidates, self._guard
            )
            self.stats.runs += len(used)
            if not self.closed:
                self.recent_values.extend(
                    observed[mid]
                    for key in used
                    for _, mid, _ in originals[key]["items"]
                    if mid in observed
                )
        except Changed:
            self.stats.deferred += len(used)
            await asyncio.to_thread(self.progress.retry_changed, owner)
        except (Paused, asyncio.CancelledError):
            self.fresh = True
            await asyncio.to_thread(self.progress.release, owner, keys)
            raise
        except OverBudget:
            await asyncio.to_thread(
                self.progress.release,
                owner,
                used,
                "oversized",
                budget=self.options.max_input_tokens,
            )
            self.stats.deferred += len(used)
        except Revoked:
            await asyncio.to_thread(self.progress.release, owner, keys, "revoked")
            raise
        except Exception:
            self.stats.failures += 1
            await asyncio.to_thread(self.progress.fail, owner)

    def _flush_refusals(self):
        # A broken auxiliary alias or revoked model access must not lose a veto.
        items = [item for item in self.pending if not item[1] or "withdraw" in item[1]]
        if items and self.memory.scopes:
            try:
                if self.memory._store.path.is_file():
                    Progress(self.memory, None).persist(items)
            except Exception:
                self.stats.failures += 1

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.recent_values.clear()
        self.unsubscribe()
        if self.worker and self.extractor and self.extractor.inflight:
            self.worker.cancel()
        if self.pending and self._authorized():
            try:
                self._setup()
                self.progress.persist(self.pending)
            except Exception:
                self.stats.failures += 1
                self._flush_refusals()
        else:
            self._flush_refusals()
        self.pending.clear()
