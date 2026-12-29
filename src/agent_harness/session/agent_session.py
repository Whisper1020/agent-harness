from agent_harness.agent.management import Compaction
from agent_harness.skills.runtime import task_preview

from .entries import ImportReady, ImportStart, Name
from .manager import SessionManager, _BoundSink
from .storage import SessionError

MAX_TREE_INDENT = 12


class AgentSession:
    def __init__(self, agent, manager, select, alias, *, override=None):
        self.agent = agent
        self.manager = manager
        self.select = select
        self.default = alias
        self.ready()
        if self.agent._history.sink is not None or manager._bound:
            raise SessionError(
                "Use the existing AgentSession to switch a bound session."
            )
        self._activate(
            manager, manager.head, override=override, seed=not manager.entry_count
        )

        self.scheduler = None
        self._refusal_listener = None
        memory = agent.memory_manager
        if memory and memory.has_workspace and memory.config.extraction.enabled:
            from agent_harness.memory.scheduling import MemoryScheduler

            self.scheduler = MemoryScheduler(self)
        elif memory and memory.has_workspace:
            from agent_harness.memory.scheduling import record_refusal

            self._refusal_listener = agent.subscribe(
                lambda event: record_refusal(self, event)
            )

    def subagent_history(self):
        """Read-only diagnostic snapshots. No live capabilities are restored."""
        from agent_harness.subagents.journal import read_history

        self.ready()
        return read_history(self.manager.log.path.with_suffix(".subagents"))

    def ready(self):
        if (
            self.agent.is_running
            or self.agent.requires_recovery
            or self.manager.log.frozen
        ):
            raise SessionError(
                "Finish the run, recover the pending batch, or reopen a frozen session first."
            )

    def _activate(
        self, manager, head, *, override=None, navigate=False, fork=False, seed=False
    ):
        if self.agent.memory_manager:
            self.agent.memory_manager.check_workspace(manager.cwd)
        manager.log.ensure_writable()
        writer = _BoundSink(manager)
        record = manager.model_at(head)
        alias = override or (record.alias if record else self.default)
        model = self.select(alias)
        if (
            record
            and not override
            and (model.id, model.provider) != (record.model_id, record.provider_id)
        ):
            raise SessionError(
                "Historical model mapping changed. Select an explicit --model."
            )
        batch = manager.interrupted()
        if batch and record and alias != record.alias:
            raise SessionError("Recover the pending batch before changing models.")
        projection = None if seed else manager.effective_projection(head)
        if seed and self.agent._compaction is not None:
            projection = (self.agent.state.messages, self.agent._compaction)
        if seed and not projection:
            history = self.agent.active_history()
        elif projection:
            history = projection[0]
        else:
            history = manager.projection(head)[0]
        state, config = self.agent._prepare_history(
            history, batch=batch, model=model, projected=bool(projection)
        )
        save_model = record is None or (
            override
            and (alias, model.id, model.provider)
            != (record.alias, record.model_id, record.provider_id)
        )
        if fork:
            manager = manager.fork(
                head, initial_model=(alias, model) if save_model else None
            )
        elif navigate:
            manager._navigate(
                head, initial_model=(alias, model) if save_model else None
            )
        else:
            if seed and history:
                manager.append(ImportStart())
                try:
                    for item in self.agent._history.import_records():
                        if isinstance(item, Compaction):
                            manager._commit_compaction(item, manager.head)
                        else:
                            manager.commit(item)
                    manager.model(alias, model)
                    manager.append(ImportReady())
                except BaseException:
                    manager.log.frozen = True
                    raise
            elif save_model:
                writer.model(alias, model)
        manager._bound = True
        self._writer = _BoundSink(manager) if fork else writer
        self.agent._install_history(state, config, self._writer)
        self.agent._history.length = manager.history_length
        self.agent._history.used_call_ids = set(manager.call_ids)
        if projection:
            self.agent._compaction = projection[1]
        self.alias = alias
        if fork:
            previous = self.manager
            self.manager = manager
            previous.close()

    def switch(self, manager, *, override=None):
        if manager._bound:
            raise SessionError("Session is already bound to an AgentSession.")
        try:
            self.ready()
            self._activate(manager, manager.head, override=override)
        except BaseException:
            manager.close()
            raise
        self.manager.close()
        self.manager = manager

    def change_model(self, alias):
        self.ready()
        model = self.select(alias)
        config = self.agent._config_for_model(model)
        previous = self.manager.model_at(self.manager.head)
        if previous is None or (alias, model.id, model.provider) != (
            previous.alias,
            previous.model_id,
            previous.provider_id,
        ):
            self._writer.model(alias, model)
        self.agent._config = config
        self.alias = alias

    def command(self, cmd, arg):
        m = self.manager
        if cmd == "/session":
            return f"Session {m.id} | {m.name or '(unnamed)'} | cwd={m.cwd} | head={m.head or 'root'} | model={self.alias} | entries={m.entry_count} | recovery={self.agent.requires_recovery}"
        if cmd == "/resume" and not arg:
            return "\n".join(m.catalog(m.home, m.cwd, current=m)) or "No sessions."
        if cmd == "/tree" and not arg:
            rows = ["root"]
            depths = {None: 0}
            for node in m.iter_index():
                depths[node.id] = depths[node.parent_id] + 1
                status = "safe" if node.safe else "partial"
                label = node.label
                depth = depths[node.id]
                prefix = "  " * min(depth, MAX_TREE_INDENT)
                if depth > MAX_TREE_INDENT:
                    prefix += f"[depth={depth}] "
                rows.append(
                    f"{prefix}{node.id} {label} [{status}] parent={node.parent_id or 'root'}"
                    + (" [active]" if node.id == m.head else "")
                )
            return "\n".join(rows)
        self.ready()
        if cmd == "/name":
            self._writer.append(Name(name=arg))
            return f"Session named {m.name}"
        if cmd in ("/new", "/reset"):
            self.switch(
                SessionManager(m.home, m.cwd, secrets=m.secrets), override=self.alias
            )
        elif cmd == "/resume":
            if arg != m.id:
                self.switch(
                    SessionManager(m.home, m.cwd, session_id=arg, secrets=m.secrets)
                )
        elif cmd in ("/fork", "/tree"):
            head = None if arg == "root" else (arg or m.head)
            node = m.entry_index(head) if head is not None else None
            preview = ""
            if node and node.type == "message" and node.label == "user":
                node = m.get_entry(head)
                preview = "\nEdit and resubmit: " + task_preview(node.message)
                head = node.parent_id
            m.safe(head)
            if cmd == "/fork":
                self._activate(m, head, fork=True)
            else:
                self._activate(m, head, navigate=True)
            return (
                self.command("/session", "")
                + preview
                + "\nWorkspace files may have changed; read them again."
            )
        else:
            raise SessionError("Unknown session command.")
        return (
            self.command("/session", "")
            + "\nWorkspace files may have changed; read them again."
        )

    def close(self):
        if self.scheduler:
            self.scheduler.close()
        if self._refusal_listener:
            self._refusal_listener()
        self.manager.close()

    async def aclose(self):
        self.close()
        if self.scheduler:
            await self.scheduler.wait_idle()
