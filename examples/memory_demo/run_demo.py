"""Demonstrate explicit local memory operations without models or network."""

from pathlib import Path
from tempfile import TemporaryDirectory

from agent_harness.memory import (
    MemoryCandidate,
    MemoryConfig,
    MemoryManager,
    MemorySource,
    RevisionConflict,
)


def main():
    with TemporaryDirectory(prefix="harness-memory-") as folder:
        root = Path(folder)
        a, b = root / "A", root / "B"
        a.mkdir()
        b.mkdir()
        config = MemoryConfig(enabled=True, storage_path=root / "memory.db")
        preference = MemoryCandidate(
            memory_type="semantic",
            subject="interface",
            content="用户偏好简洁的交互界面。",
            sources=[MemorySource(kind="user")],
        )
        decision = MemoryCandidate(
            memory_type="semantic",
            subject="tool_exposure.default",
            content="工具默认使用 Direct Exposure。",
            tags=["tools"],
        )
        with MemoryManager(config=config, workspace=a) as first:
            user = first.remember(preference, scope="user").record
            project = first.remember(decision, scope="project").record
            print("A", [(str(r.id), r.revision) for r in (user, project)])

        with (
            MemoryManager(config=config, workspace=a) as memory,
            MemoryManager(config=config, workspace=b) as other,
        ):
            assert memory.get(project.id) == project
            print("B Reopened", project.id)
            item = other.remember(
                MemoryCandidate(
                    memory_type="semantic",
                    subject="deployment",
                    content="Project B only",
                ),
                scope="project",
            ).record
            assert other.get(user.id) == user and other.get(project.id) is None
            assert memory.get(item.id) is None and not memory.search("deployment")
            print("C Shared user, isolated projects")
            duplicate = memory.remember(decision, scope="project")
            assert duplicate.action == "unchanged"
            edited = memory.update(
                project.id,
                {"content": "工具默认使用 Direct Exposure。低频工具可选 Deferred。"},
                expected_revision=1,
            ).record
            try:
                memory.update(project.id, {"content": "stale"}, expected_revision=1)
            except RevisionConflict:
                print(
                    "D",
                    duplicate.action,
                    "revision",
                    edited.revision,
                    "stale update rejected",
                )
            else:
                raise AssertionError("Lost update")
            episode = MemoryCandidate(
                memory_type="episodic",
                subject="evaluation",
                content="回归检查发现 E104，已修正。",
            )
            old = memory.remember(episode, scope="project").record
            procedure = MemoryCandidate(
                memory_type="procedural",
                subject="release",
                content="执行 python -m pytest，再核对 git diff。",
            )
            memory.remember(procedure, scope="project")
            assert (
                memory.search("tool_exposure.default")[0] == edited
                and memory.search("界面")[0] == user
            )
            assert (
                memory.search("Deferred 工具")[0] == edited
                and memory.search("E104")[0] == old
            )
            print("E Keywords, Chinese and identifiers matched")
            pinned = memory.pin(user.id, expected_revision=1)
            memory.archive(old.id, expected_revision=1)
            assert (
                memory.list_memories(pinned=True) == (pinned.record,)
                and memory.get(old.id) is None
            )
            print("F User pinned, evaluation archived")
            note = MemoryCandidate(
                memory_type="semantic", subject="obsolete", content="retired-flag"
            )
            tmp = memory.remember(note, scope="project").record
            memory.forget(tmp.id, expected_revision=1)
            assert not memory.get(tmp.id) and not memory.search(note.content)
            assert memory.remember(note, scope="project").action == "blocked"
            md = memory.export_markdown()
            assert (
                note.content not in md
                and item.content not in md
                and old.content not in md
            )
            print("G Forgotten, duplicate blocked")
            print("H", md, sep="\n")


if __name__ == "__main__":
    main()
