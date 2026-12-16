"""Phase 14.4 privacy and lifecycle regressions, using temporary sessions only."""

import asyncio
from pathlib import Path

import pytest

from agent_harness.cli import main as cli
from agent_harness.cli.memory import Management
from agent_harness.memory import ExtractionConfig
from agent_harness.memory.topics import assignment
from examples.memory_demo.evaluate_extraction import CASES, GOLD, quality
from examples.memory_demo.extraction_demo import FACT, PROCESS, Synthetic
from tests.test_memory import manager
from tests.test_memory_extraction import Auxiliary, answer, automatic, db, session
from tests.test_memory_runtime import saved, wire
from tests.test_model_config import TOML


def states(path):
    with db(path) as d:
        return [
            r[0] for r in d.execute("SELECT state FROM extraction_runs ORDER BY rowid")
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["dry", "no_read", "disabled", "no_write", "model"])
async def test_withdraw_across_partitions(tmp_path, change):
    m = automatic(tmp_path)
    original, _ = session(tmp_path, m)
    sid = original.manager.id
    await original.agent.run(FACT)
    await original.aclose()
    assert states(tmp_path) == ["pending"]
    other = {
        "dry": automatic(tmp_path, auto_add=False),
        "no_read": manager(
            tmp_path, use_memory=False, extraction=dict(enabled=True, auto_add=True)
        ),
        "disabled": manager(tmp_path),
        "no_write": manager(
            tmp_path,
            write_policy="disabled",
            extraction=dict(enabled=True, auto_add=True),
        ),
        "model": automatic(tmp_path, model="other"),
    }[change]
    resumed, c = session(tmp_path, other, sid=sid)
    if change == "model":
        select = resumed.select
        resumed.select = lambda alias: select(alias).model_copy(
            update={"id": "another"}
        )
    await resumed.agent.run("请不要记住刚才的内容。")
    await resumed.aclose()
    assert not c.aux and states(tmp_path) == ["revoked"]
    check, c = session(tmp_path, m)
    await check.scheduler.process_pending()
    assert not c.aux and not m.list_memories()
    await check.aclose()


@pytest.mark.asyncio
async def test_specific_withdrawal_does_not_suppress_unrelated_pending(tmp_path):
    m = automatic(tmp_path)
    a, c = session(tmp_path, m)
    await a.agent.run(FACT)
    await a.agent.run(PROCESS)
    await a.agent.run(FACT + "请不要记住。")
    await a.scheduler.process_pending()
    assert [r.content for r in m.list_memories()] == [PROCESS]
    assert FACT not in str(c.aux)
    await a.aclose()


@pytest.mark.asyncio
async def test_withdrawal_with_unavailable_extraction_alias(tmp_path):
    m = automatic(tmp_path)
    a, c = session(tmp_path, m)
    sid = a.manager.id
    await a.agent.run(FACT)
    await a.aclose()
    b, c = session(tmp_path, automatic(tmp_path, model="unavailable"), sid=sid)

    def unavailable(alias):
        raise ValueError("alias unavailable")

    b.select = unavailable
    await b.agent.run("请不要保存刚才的内容。")
    await b.scheduler.wait_idle()
    assert states(tmp_path) == ["revoked"] and not c.aux
    await b.aclose()


@pytest.mark.asyncio
async def test_refusal_only_targets_same_source(tmp_path):
    m = automatic(tmp_path)
    a, _ = session(tmp_path, m)
    b, _ = session(tmp_path, m)
    await asyncio.gather(a.scheduler.wait_idle(), b.scheduler.wait_idle())
    await a.agent.run(FACT)
    await b.agent.run(PROCESS)
    await a.agent.run("不要记住刚才的内容。")
    await a.aclose()
    await b.aclose()
    check, c = session(tmp_path, m)
    await check.scheduler.wait_idle()
    assert [r.content for r in m.list_memories()] == [PROCESS]
    assert FACT not in str(c.aux)
    await check.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("redact", [False, True])
async def test_continuation_does_not_recover_hidden_query(tmp_path, redact):
    m = automatic(tmp_path)
    marker = "GALAXY42"
    saved(m, subject=marker, content=f"{marker} 对应的测试环境是青色。")

    async def transform(messages):
        if messages[-1].content[0].text == "继续":
            if not redact:
                return messages[-1:]
            messages[0].content[0].text = "已过滤"
        return messages

    s, c = session(tmp_path, m, transform_context=transform)
    assert (await s.agent.run(marker)).completed
    assert marker in c.requests[-1].memory_reference
    assert (await s.agent.run("继续")).completed
    assert marker not in str(c.requests[-1].messages)
    assert all(marker not in str(body) for body in wire(c.requests[-1]))
    await s.aclose()


@pytest.mark.asyncio
async def test_missing_or_corrupt_run_does_not_poison_healthy_row(tmp_path):
    m = automatic(tmp_path)
    s, _ = session(tmp_path, m)
    await s.agent.run(FACT)
    await s.agent.run(PROCESS)
    path = s.manager.log.path
    await s.aclose()
    path.write_bytes(path.read_bytes().replace(b"7429", b"0000"))
    other, c = session(tmp_path, m)
    stats = await other.scheduler.wait_idle()
    assert stats.failures == 1 and stats.added == 1 and len(c.aux) == 1
    assert states(tmp_path) == ["failed", "done"]
    assert [r.content for r in m.list_memories()] == [PROCESS]
    await other.aclose()


@pytest.mark.asyncio
async def test_source_changed_during_request_only_invalidates_its_run(tmp_path):
    m = automatic(tmp_path, batch_size=2)

    async def generate(data, opts):
        path = s.manager.log.path
        if "candidates" in data:
            path.write_bytes(path.read_bytes().replace(b"7429", b"0000"))
        return answer(data)

    s, c = session(tmp_path, m, Auxiliary(generate))
    await s.agent.run(FACT)
    await s.agent.run(PROCESS)
    stats = await s.scheduler.wait_idle()
    assert stats.failures == 1 and stats.added == 1
    assert states(tmp_path) == ["failed", "done"]
    assert [r.content for r in m.list_memories()] == [PROCESS]
    await s.aclose()


@pytest.mark.asyncio
async def test_unrelated_commit_during_extraction_can_recover(tmp_path):
    m = automatic(tmp_path, batch_size=1)

    async def generate(data, opts):
        if len(c.aux) == 1:
            saved(m, subject="unrelated", content="版面颜色为蓝色。")
        return answer(data)

    s, c = session(tmp_path, m, Auxiliary(generate))
    await s.agent.run(FACT)
    stats = await s.scheduler.wait_idle()
    assert stats.deferred == 1 and states(tmp_path) == ["pending"]
    assert (await s.scheduler.process_pending()).added == 1
    assert states(tmp_path) == ["done"] and len(m.list_memories()) == 2
    await s.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("related", [True, False])
async def test_recheck_relevant_versions_after_comparison(tmp_path, related):
    m = automatic(tmp_path, batch_size=1)
    old = saved(m, subject="维护规范", content="测试环境需定期维护。")

    async def generate(data, opts):
        if "decisions" in data:
            if related:
                m.pin(old.id, True, expected_revision=1)
            else:
                saved(m, subject="unrelated", content="无关事项。")
        return answer(data)

    s, c = session(tmp_path, m, Auxiliary(generate))
    await s.agent.run(FACT)
    stats = await s.scheduler.wait_idle()
    assert stats.consolidation_calls == 1
    assert stats.added == int(not related)
    assert states(tmp_path) == (["pending"] if related else ["done"])
    await s.aclose()


@pytest.mark.asyncio
async def test_cli_bounded_exit(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "resolve_api_key", lambda *args: "fixture-only-key")
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class Slow(Synthetic):
        async def complete(self, *args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    async def once(text, client, size, grace):
        config.write_text(
            TOML
            + f'\n[memory]\nenabled=true\nstorage_path="{tmp_path.as_posix()}/memory.db"\n[memory.extraction]\nenabled=true\nauto_add=true\nbatch_size={size}\nexit_timeout={grace}\n',
            encoding="utf8",
        )
        monkeypatch.setattr(cli, "ModelClient", lambda *a, **kw: client)
        args = cli.parse_args(["run", "--config", str(config), "--no-tools", text])
        assert await asyncio.wait_for(cli.launch(args), 4) == 0

    await once(FACT, Synthetic(), 5, 1)
    assert states(tmp_path) == ["pending"]
    await once("你好", Slow(), 1, 0.5)
    assert started.is_set() and cancelled.is_set() and states(tmp_path) == ["pending"]
    await once("你好", Synthetic(), 1, 2)
    assert states(tmp_path) == ["done"]
    await once(PROCESS, Synthetic(), 1, 2)
    assert states(tmp_path) == ["done", "done"]


@pytest.mark.asyncio
async def test_topic_hints_and_detail(tmp_path):
    m = automatic(tmp_path, batch_size=1)
    s, c = session(tmp_path, m)
    for text in (
        "当前项目只在这一轮使用蓝色封面。",
        "当前项目使用 Python 3.12。",
        "当前项目使用 Python 3.13。",
        "每次交接前必须先核对清单。",
    ):
        await s.agent.run(text)
        await s.scheduler.wait_idle()
    assert assignment("当前项目使用 Python 3.12。") == ("python 版本", "3.12")
    assert s.scheduler.stats.conflicts == 1 and len(m.list_memories()) == 2
    assert m.search("3.12") and not m.search("3.13")
    record = m.search("3.12")[0]
    detail = Management(s.agent).command(f"show {record.id}")
    assert (
        "自动提取" in detail
        and s.manager.id in detail
        and record.sources[0].message_id in detail
    )
    assert not m.created_automatically(saved(m).id)
    await s.aclose()


@pytest.mark.asyncio
async def test_opposing_new_facts_cannot_both_be_added(tmp_path):
    m = automatic(tmp_path, batch_size=2)
    s, c = session(tmp_path, m)
    for code in ["AA-01", "AA-02"]:
        await s.agent.run(f"当前项目的活动编号固定为 {code}。")
    stats = await s.scheduler.wait_idle()
    assert stats.conflicts == 2 and not m.list_memories()
    await s.aclose()


@pytest.mark.asyncio
async def test_missing_first_value_is_not_a_license_to_add_a_conflict(tmp_path):
    m = automatic(tmp_path, batch_size=1)

    async def omit_first(data, opts):
        return answer({"candidates": []} if len(c.aux) == 1 else data)

    s, c = session(tmp_path, m, Auxiliary(omit_first))
    for value in ("毫米", "厘米"):
        await s.agent.run(f"本工程的长度单位为{value}。")
        stats = await s.scheduler.wait_idle()
    assert stats.conflicts == 1 and stats.extraction_calls == 1
    assert not m.list_memories() and states(tmp_path) == ["done", "done"]
    assert "毫米" not in str(s.scheduler.recent_values)
    await s.agent.run("本工程的时间单位为秒。")
    assert (await s.scheduler.wait_idle()).added == 1
    await s.aclose()
    assert not s.scheduler.recent_values


@pytest.mark.asyncio
async def test_separate_candidate_and_final_scoring(tmp_path):
    assert len(CASES) == 60 and len(GOLD) == 24
    report = await quality(tmp_path)
    assert report["candidates"]["count"] > report["writes"]["count"]
    assert report["writes"]["hits"] == len(GOLD)
    assert not report["writes"]["unexpected"] and report["conflict_overwrite"] == 0
    with pytest.raises(ValueError):
        ExtractionConfig(exit_timeout=-1)
