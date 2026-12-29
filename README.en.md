# Agent Harness

[![CI](https://github.com/Whisper1020/agent-harness/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Whisper1020/agent-harness/actions/workflows/ci.yml)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB)](pyproject.toml)
[![Apache License 2.0](https://img.shields.io/badge/License-Apache--2.0-26735D)](LICENSE)

[简体中文](README.md) · [Architecture](docs/architecture.md) · [Evaluation](docs/phase16.4.md)

A Python 3.12 agent runtime with a terminal UI, tool approvals, persistent sessions and an evaluation framework. The SDK, CLI and Textual UI share the same execution loop. Most detailed documentation is in Chinese.

![A terminal session checking a synthetic payment batch with MCP and running local tests](docs/assets/order-audit.gif)

The recording uses synthetic orders. Two merchants share an event ID, and one payment was retried. The agent inspects the batch, updates the deduplication logic and runs six tests. An approval script limits the changes to the demo workspace. Waiting time is shortened.

## Try it without an API key

Run these commands from a checkout in a Python 3.12 virtual environment. Installation downloads dependencies. The demo uses a simulated model and executes a local tool.

```sh
python -m pip install -e .
python -X utf8 -m examples.tool_discovery_demo.run_demo
```

Look for `Result 56088`. The multiplication tool becomes visible after discovery. Its temporary definition expires at the end of the run.

## Connect a model

Install the UI with `python -m pip install -e ".[tui]"`. Configure a supported model using the [configuration template](config.example.toml) and [provider examples](examples/providers.toml). Keep credentials outside the repository. Choose a model available to your account. Real requests may incur charges.

```sh
agent-harness chat --tui --permission-mode read-only
```

Start in an isolated project. Review any extensions, MCP servers and permissions before enabling them. See [security guidance](SECURITY.md).

- **Protocols** include Chat Completions, Responses and Anthropic Messages, with streaming and tool calls.
- **Execution** supports per-tool approvals, cancellation, recovery, session branches and forks.
- **Context** includes budget tracking, history compression, deferred tools and optional SQLite memory.
- **Evaluation** uses isolated trials, paired comparisons, bounded transport retries and usage records for each attempt.

## Read-only delegation

[Subagents](docs/subagents.md) are opt-in. Delegation is limited to one level. Each child reuses the Agent runtime with its own history and a restricted tool set. The parent can wait or cancel and inspect separate request and token counts. Try `python -X utf8 -m examples.subagents` offline. The [Phase 18 report](docs/phase18.md) separates fixed-delay scheduling measurements from live functional checks.

The [workflow SDK](docs/orchestration.md) supports ordered pipelines, parallel checks with aggregation, validated supervisor proposals and role handoffs with bounded review loops. Run `python -X utf8 -m examples.multi_agent` without an API key. Add `--cases E --trace` to inspect a simulated review and revision. The [Phase 19 report](docs/phase19.md) includes both unsuccessful and successful live attempts.

Subagents remain read-only by default. The opt-in [Workspace SDK](docs/workspaces.md) grants scoped writes in ordinary folders or isolates edits in Git worktrees. The host can test a separate integration branch and request one revision. Run `python -X utf8 -m examples.workspaces --cases A` offline without Git, or omit `--cases A` to include the Git scenarios. Worktrees provide no OS sandbox. See [validation](docs/phase19.5.md).

**Phase 19.5 concludes the current feature development cycle.** The [roadmap](docs/roadmap.md) defers Phase 20 (Agent Service & Web Application) as an optional extension. Phase 21 (Final Delivery & Technical Review) is next.

## What the experiments showed

The frozen study ran 444 GPT-6.2 Sol trials over the Responses API. Of these, 432 were valid. A separate set of 45 deterministic trials exercised engineering constraints. Repetitions and derived scenarios share source tasks.

| Study | Observation |
| --- | --- |
| BFCL V4 multi-turn subset | 30 tasks, 33/89 official passes and 28/89 strict passes. These are subset results. |
| Tool discovery, 100 tools | 64.75% fewer tokens across 43 matched pairs. Strict passes fell from 15/44 to 9/44. Mean latency increased by 4.64 s. |
| Context compression | 52.31% fewer tokens including summaries across 30 pairs. Mean latency increased by 43.82 s. |
| Cross-session memory | Complete task success went from 3/30 with memory off to 13/30 with automatic memory. Both started empty. |
| Fault injection | 45/45 passed across 15 controlled scenarios. |

[Phase 17](docs/phase17.md) adds local BM25F retrieval and projection-aware compaction planning. Across 36 live Dev trials, target visibility rose from 45/64 to 50/64 with 100 tools, while total tokens rose 20.6%. At a 15,000-token stress threshold, summary requests fell from 31 to 17 and total tokens fell 20.36% relative to the previous compression policy. Both arms passed 2/8 trials. Phase 16 used full history as its baseline, so the savings cannot be combined.

For an offline example, run `python -X utf8 -m evals run --config examples/eval_demo.json --mock`. See the [frozen study](docs/phase16.4.md) for sample sizes, scoring and limitations. The [BFCL setup](docs/evaluation-suites.md) requires a separate pinned checkout.

[Contributing](CONTRIBUTING.md) · [Apache-2.0](LICENSE) · [Third-party materials](THIRD_PARTY.md)
