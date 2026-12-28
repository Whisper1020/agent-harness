"""Allowlisted observations. Never serialize a provider response or full message."""

import json
from collections import Counter
from contextlib import contextmanager
from time import perf_counter

from agent_harness.agent import progress as ev
from agent_harness.core.messages import AssistantMessage, ToolCallBlock, Usage


def aggregate(requests):
    # Individual terminal records are authoritative. RunEnd and scheduler totals
    # are cross-checks only, never extra billable calls.
    def group(rows):
        amounts = {}
        for k in Usage.model_fields:
            values = [r["usage"].get(k) for r in rows]
            known = [x for x in values if x is not None]
            amounts["known_" + k] = sum(known) if known or not values else None
            amounts[k] = sum(known) if len(known) == len(values) else None
            amounts["missing_" + k] = len(values) - len(known)
        return dict(
            requests=len(rows),
            complete=sum(
                all(
                    r["usage"].get(k) is not None
                    for k in ("input_tokens", "output_tokens")
                )
                for r in rows
            ),
            estimated_input=sum(r["estimated_input"] for r in rows),
            **amounts,
        )

    return {
        name: group([r for r in requests if r["source"] == name or name == "all"])
        for name in ("main", "summary", "memory", "judge", "all")
    }


class Collector:
    def __init__(self, journal=None):
        self.journal = journal
        self.public = False
        self.user_turn = None
        self.start = perf_counter()
        self.timings = Counter()
        self.rows = []
        self.counts = Counter(
            dict(
                sessions=0,
                runs=0,
                turns=0,
                tool_calls=0,
                executions=0,
                requests=0,
                http_requests=0,
                compactions=0,
                injections=0,
                extractions=0,
                memory_writes=0,
                resumes=0,
                dispatches=0,
                denied=0,
                tool_errors=0,
            )
        )
        self.session = self.run_id = self.turn = None
        self.calls = {}
        self.requests = []
        self.stop = None
        self.failed = False
        self.cleanup_failed = False

    @contextmanager
    def timed(self, key):
        start = perf_counter()
        try:
            yield
        finally:
            self.timings[key] += perf_counter() - start

    def export(self, row):
        if not self.public:
            return row
        from .public import redact

        return redact(row)

    def add(self, event, **data):
        self.rows.append(
            dict(
                event=event,
                user_turn=self.user_turn,
                time=perf_counter() - self.start,
                session=self.session,
                run=self.run_id,
                turn=self.turn,
                **data,
            )
        )

        if self.journal:
            self.journal(self.export(self.rows[-1]))

    def opened(self, sid, restored):
        self.session = sid
        self.run_id = self.turn = None
        self.counts["resumes" if restored else "sessions"] += 1
        self.add("session", restored=restored)

    def permission(self, call_id, allowed):
        if call_id not in self.calls:
            self.failed = True
            return
        self.calls[call_id]["permission"] = "allowed" if allowed else "denied"

    def handler(self, call_id):
        if call_id not in self.calls:
            self.failed = True
            return
        self.counts["executions"] += 1
        self.calls[call_id]["executed"] = True
        self.add("handler", call_id=call_id)

    def begin(self, source, model, protocol, ctx, estimated):
        rid = len(self.requests) + 1
        self.counts["requests"] += 1
        self.counts["injections"] += int(bool(ctx.memory_reference))
        self.add(
            "request",
            request=rid,
            source=source,
            model=model.id,
            protocol=protocol,
            tools=[t.name for t in ctx.tools],
            injected=bool(ctx.memory_reference),
            estimated_input=estimated,
            submitted=True,
            http=False,
        )
        item = dict(source=source, request=rid, usage={}, estimated_input=estimated)
        self.requests.append(item)
        return item

    def __call__(self, event):
        try:
            self.observe(event)
        except Exception:
            # Agent notifications are isolated. Never grade incomplete evidence.
            self.failed = True

    def observe(self, e):
        if isinstance(e, ev.RunStart):
            self.run_id = e.run_id
            self.turn = None
            self.calls = {}
            self.counts["runs"] += 1
            self.add("run_start")
        elif isinstance(e, ev.TurnStart):
            self.turn = e.turn_index
            self.counts["turns"] += 1
            self.add("turn_start")
        elif isinstance(e, ev.TurnEnd):
            self.add("turn_end", reason=e.reason)
        elif isinstance(e, ev.ContextUsageUpdated):
            u = e.usage
            self.add(
                "context",
                estimated=u.total,
                hard=u.hard,
                threshold=u.threshold,
                memory=u.memory,
                tools=u.tools,
            )
        elif isinstance(e, ev.CompactionStart):
            self.compression_start = perf_counter()
            self.compression_before = e.before
            self.add("compression_start", reason=e.reason, before=e.before)
        elif isinstance(e, ev.CompactionEnd):
            self.timings["compression"] += perf_counter() - self.compression_start
            self.counts["summary_us"] += round(
                1e6 * (perf_counter() - self.compression_start)
            )
            self.counts["compactions"] += int(e.after is not None)
            self.add(
                "compression_end",
                after=e.after,
                before=self.compression_before,
                non_adoption=None
                if e.after is not None
                else {
                    "Compaction cannot free sufficient input capacity.": "insufficient_reduction",
                    "No older history can be compacted.": "no_older_history",
                    "Summary input exceeds model capacity.": "summary_capacity",
                    "No visible history to summarize.": "no_visible_history",
                    "Compaction persistence failed.": "persistence",
                }.get(e.diagnostic, "other"),
                calls=e.model_calls,
                seconds=perf_counter() - self.compression_start,
                reason=e.reason,
            )
        elif isinstance(e, ev.MessageCommitted) and isinstance(
            e.message, AssistantMessage
        ):
            self.add("committed", message_id=e.message.id)
            calls = [b for b in e.message.content if isinstance(b, ToolCallBlock)]
            if self.public:
                from agent_harness.core.messages import TextBlock

                self.add(
                    "assistant",
                    message_id=e.message.id,
                    text="".join(
                        b.text for b in e.message.content if isinstance(b, TextBlock)
                    ),
                    stop=e.message.stop_reason,
                )
            if calls:
                self.add(
                    "batch", ids=[c.id for c in calls], names=[c.name for c in calls]
                )
            self.counts["tool_calls"] += len(calls)
            for c in calls:
                args = c.arguments or {}
                safe = {
                    k: v
                    for k, v in args.items()
                    if (k == "sku" and v in ("A", "B"))
                    or (k == "quantity" and type(v) is int)
                    or (k == "query" and v in ("inventory", "reserve"))
                }
                self.add(
                    "tool",
                    call_id=c.id,
                    name=c.name,
                    args=c.arguments if self.public else safe,
                    executed=False,
                    permission="unchecked",
                    approval=None,
                    status="pending",
                )
                self.calls[c.id] = self.rows[-1]
        elif isinstance(e, ev.ToolCallStart):
            self.counts["dispatches"] += 1
            self.calls[e.tool_call_id]["start"] = perf_counter() - self.start
        elif isinstance(e, (ev.PermissionRequested, ev.PermissionResolved)):
            status = e.status if isinstance(e, ev.PermissionResolved) else "requested"
            self.calls[e.request.call_id]["approval"] = status
            self.add("approval", call_id=e.request.call_id, status=status)
        elif isinstance(e, ev.ToolCallEnd):
            row = self.calls[e.tool_call_id]
            row.update(
                seconds=perf_counter() - self.start - row["start"], status=e.status
            )
            self.timings["tools"] += row["seconds"]
            if e.message:
                msg = e.message.message
                if self.public:
                    row["output"] = "".join(b.text for b in msg.content)
                err = (e.message.details or {}).get("error_code")
                row["status"] = "error" if msg.is_error else "success"
                if msg.is_error:
                    self.counts["tool_errors"] += 1
                    self.counts["denied"] += int(err == "permission_denied")
                    row["error"] = (
                        err
                        if err
                        in {
                            "temporary",
                            "permission_denied",
                            "invalid_arguments",
                            "tool_not_available",
                        }
                        else "tool_error"
                    )
                if msg.tool_name == "search_tools" and not msg.is_error:
                    payload = json.loads(msg.content[0].text)
                    row["scheduled"] = [t["name"] for t in payload["scheduled_tools"]]
                    row["matched"] = payload["matched"]
            self.add("tool_end", call_id=e.tool_call_id, status=row["status"])
        elif isinstance(e, ev.RunEnd):
            r = e.result
            self.stop = r.stop_reason
            self.add(
                "run_end",
                stop=r.stop_reason,
                calls=r.model_call_count,
                attempts=r.model_attempt_count,
                summary_calls=r.summary_calls,
                http=r.http_requests,
                tools=r.tool_call_count,
                turns=r.turn_count,
                usage=r.usage.model_dump() if r.usage else None,
            )

    def verify(self):
        """Reconcile completed SDK runs with individual client submissions."""
        if (
            sum(
                (r.get("http") or 0)
                for r in self.rows
                if r["event"] in ("run_end", "memory")
            )
            != self.counts["http_requests"]
        ):
            raise ValueError("HTTP count mismatch")
        for source in ("main", "memory"):
            aux = source == "memory"
            ends = [
                r for r in self.rows if r["event"] == ("memory" if aux else "run_end")
            ]
            submitted = [r for r in self.requests if (r["source"] == "memory") == aux]
            calls = sum(
                r["extractions"] + r["consolidation"] if aux else r["calls"]
                for r in ends
            )
            if calls != len(submitted):
                raise ValueError("Submission count mismatch")
            for field in ("input_tokens", "output_tokens"):
                measured = [r["usage"].get(field) for r in submitted]
                sdk = [(r if aux else r["usage"] or {}).get(field) for r in ends]
                if None not in measured + sdk and sum(measured) != sum(sdk):
                    raise ValueError("Usage mismatch")

    def memory(self, stats):
        self.timings["extraction"] += stats.extraction_seconds
        self.timings["consolidation"] += stats.consolidation_seconds
        self.counts["candidate_count"] += stats.candidates
        self.counts["memory_rejected"] += stats.rejected
        self.counts["memory_processed"] += stats.runs
        self.counts["memory_failures"] += stats.failures
        self.counts["memory_retries"] += stats.retries
        self.counts["memory_duplicates"] += stats.duplicates
        self.counts["memory_conflicts"] += stats.conflicts
        self.counts["consolidations"] += stats.consolidation_calls
        self.counts["extractions"] += stats.extraction_calls
        self.counts["memory_writes"] += stats.added
        self.add(
            "memory",
            http=stats.http_requests,
            extractions=stats.extraction_calls,
            consolidation=stats.consolidation_calls,
            added=stats.added,
            failures=stats.failures,
            missing=stats.missing_usage,
            input_tokens=stats.input_tokens if not stats.missing_usage else None,
            output_tokens=stats.output_tokens if not stats.missing_usage else None,
            retries=stats.retries,
            cancellations=stats.cancelled,
            processed=stats.runs,
        )
