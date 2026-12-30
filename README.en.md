# Agent Harness

[![CI](https://github.com/Whisper1020/agent-harness/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Whisper1020/agent-harness/actions/workflows/ci.yml)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB)](pyproject.toml)
[![Apache License 2.0](https://img.shields.io/badge/License-Apache--2.0-26735D)](LICENSE)

[简体中文](README.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

**A general-purpose Python Agent Harness for multi-turn tool use, long-running tasks and multi-agent collaboration.** Embed the SDK or use the CLI or Textual TUI. All three share a custom asynchronous loop built independently of LangChain and LangGraph.

[Demo](#demo) · [Features](#features) · [Architecture](#architecture) · [Quick start](#quick-start) · [Offline examples](#offline-examples) · [Performance and evaluation](#performance-and-evaluation) · [Docs](docs/README.md) · [Limitations](#limitations)

## Demo

Two merchants share an event ID. One payment was retried. The agent reads batch `B-1042` via MCP, fixes deduplication to use both merchant and event ID, shows the diff for approval and runs the tests. The other merchant’s payment stays in the batch.

[![Order audit in Windows Terminal](docs/assets/order-audit.gif)](docs/assets/order-audit.gif)

The net amount changes from **CNY 310 to 181**. Four of six tests failed before the fix. **All six pass** afterwards.

The recording uses `gpt-6.2-sol`, local MCP and synthetic orders in a temporary project. The rules and task steps were preset. The model generated tool calls and edits. A script entered the task and approved allowlisted actions. Waits are shortened.

[Batch](docs/assets/orders-mcp-call.png) · [Diff](docs/assets/orders-diff.png) · [Tests](docs/assets/orders-result.png) · [Budget](docs/assets/orders-context.png) · [MCP tools](docs/assets/orders-mcp-tools.png) · [Seeded memory](docs/assets/orders-memory.png)

## Features

| Area | How it works |
| --- | --- |
| **Agent Runtime** | A streaming-first `asyncio` loop maps Chat Completions, Responses and Anthropic Messages to common messages and events. Tool results feed the next turn. Steering, follow-up and cancellation control active runs. |
| **Context Engineering** | Per-request token budgets, BM25F multi-field tool discovery and a fixed tool snapshot. High and low watermarks guide compaction. Debouncing limits repeat summaries. |
| **Reliable Execution** | A byte-indexed JSONL session tree supports lazy reads, branching, forks and recovery. Approval and start records guard side effects. SQLite memory separates user and project scopes. |
| **Multi-Agent** | Single-level concurrent delegation with isolated contexts and cancellation propagation. Pipeline, Parallel, Supervisor and Handoff use SharedState, CollaborationMessage and Artifact for handovers and feedback. |
| **Workspace Management** | Children default to read-only. Hosts can enable shared writes via the SDK with scope reservations, file locks and version checks, without Git. Optional Git worktrees produce ChangeSets for host integration, tests and at most one rework round. |
| **Evaluation Framework** | Independent BFCL V4 subset evaluation, ablations, attempt tracking, retries, traces, failure attribution and report recomputation. |

## Architecture

```mermaid
flowchart TB
  E["Evaluation Framework<br/>independent trials"] -.->|SDK driver| A["Python SDK<br/>CLI · Textual TUI"]
  A -->|run / steer / cancel| R["Agent Runtime<br/>Agent Loop · Message"]
  R -.->|Event| A
  R --> C["Context · Tool Discovery<br/>budget &amp; request snapshot"]
  C -.->|request| M["Model Adapter"]
  M <-->|stream| P["LLM Provider"]
  R --> T["ToolExecutor<br/>Permission &amp; validation"]
  T --> B["Local tools · MCP"]
  R --> H["Session · JSONL"]
  H -.->|history| C
  D["Memory · SQLite"] -.-> C
  X["Skills · Extensions · Hooks"] -.-> C
  A -->|optional SDK| W["WorkflowRunner"]
  W -->|delegation| S["SubagentManager"]
  R <-->|spawn / child run| S
  S -->|optional| Q["WorkspaceManager"]
  Q --> G["Shared directory<br/>or Git Worktree"]
  W -->|optional| I["IntegrationManager"]
  G -.->|Git ChangeSet| I
  classDef ext fill:#e8f4f2,stroke:#24796b,color:#163f39
  classDef focus fill:#203e68,stroke:#203e68,color:#fff
  class R focus
  class W,S,Q,I,G,D,X,E ext
```

Blue marks the loop in each Agent. Solid arrows show calls or control. Dashed arrows carry events, inputs or results. The SDK can enter the loop directly. Children reuse it in separate instances. Workflows, workspace management and Git are optional. Evaluation drives trials externally.

**What if the process exits during a tool call?** Persistent sessions write a start marker before entering the handler. Recovery flags a missing result as uncertain to avoid automatically repeating a side effect. See [session recovery](docs/session-management.md) and [execution flows](docs/core-execution-flows.md).

## Quick start

### A · No API key

Use a Python 3.12.x virtual environment at the checkout root. Installation may need network access. The offline demo runs a real local tool with a simulated model.

```sh
python -m pip install -e .
python -X utf8 -m examples.tool_discovery_demo.run_demo
```

```text
Turn 1 ['current_unit', 'search_tools']
Turn 2 ['current_unit', 'search_tools', 'multiply']
Turn 3 ['current_unit', 'search_tools', 'multiply']
Result 56088 · after Run ()
```

The first request omits `multiply`. Search makes it available from turn two. The final `()` shows that no temporary definitions remain. [See the three requests](docs/assets/tool-discovery.svg)

### B · Connect a model

Follow [first-time setup](docs/usage.md#首次配置) to set the provider, protocol, model alias and `api_key_env` in `.agent-harness/config.toml` under your home directory. For example, supply `OPENAI_API_KEY` through the environment for Responses. Keep credentials outside the repository. **Live calls may incur charges.**

The base install includes the CLI. Install only the extras you need for Textual, Anthropic Messages or MCP.

```sh
python -m pip install -e ".[tui]"
python -m pip install -e ".[anthropic]"
python -m pip install -e ".[mcp]"
```

Change to the target project and choose one entry point. Both commands explicitly select read-only mode.

```sh
agent-harness chat --permission-mode read-only
agent-harness chat --tui --permission-mode read-only
```

The default `ask` mode allows reads and prompts for writes and shell commands. While idle, switch [configured models](examples/providers.toml) with `/model alias` after confirming that the new service may receive visible history. Use `/context` for budget details, `/compact` for compaction, `/tree` for history and `/fork` for branching.

## Offline examples

Run these from the checkout root. All use simulated models and synthetic data without an API key. Tool discovery uses in-memory definitions. The others clean up temporary directories, databases or repositories on exit. Install Git for the full workspace demo.

| Example and command | Git | Expected outcome |
| --- | --- | --- |
| [Tool Discovery](examples/tool_discovery_demo/README.md) · `python -X utf8 -m examples.tool_discovery_demo.run_demo` | No | Turn two loads multiplication. Result `56088`. |
| [Memory](examples/memory_demo/README.md) · `python -X utf8 -m examples.memory_demo.extraction_demo` | No | Session B receives `HARNESS-7429` extracted from A. Duplicate, deletion and fork checks pass. |
| [Subagent](docs/subagents.md) · `python -X utf8 -m examples.subagents` | No | Two concurrent read-only tasks return `A17` and `B23` without the full files. |
| [Multi-Agent](docs/orchestration.md) · `python -X utf8 -m examples.multi_agent` | No | All five cases show `checks=True`. E returns `42` after one feedback round. |
| [Shared Writable](docs/workspaces.md) · `python -X utf8 -m examples.workspaces --cases A` | No | Two roles update east and west inventory and release their scopes. |
| [Git Worktree](examples/workspaces.py) · `python -X utf8 -m examples.workspaces` | Yes | Includes A. B integrates isolated commits. C hits a text conflict, reworks once and passes tests. |

## Performance and evaluation

These are historical measurements. Each report covers its own version, sample and baseline.

| Setting | Results and scope |
| --- | --- |
| [Long sessions](docs/session-management.md#长会话验收) | 10,002 synthetic messages with only 2 effective messages after compaction. Peak Python allocations on open fell from 127.65 to 6.87 MiB. Process RSS was outside the measurement. |
| [Discovery](docs/phase17.md) | 500 tools, 30 offline queries. Building the index took 22.12 ms. Median warm query time fell from 7.598 to 0.273 ms (about 27.8×), with Recall@5 at 40.35% in both. In a separate live 100-tool Dev comparison, target visibility rose from 45/64 to 50/64 and strict passes from 3/10 to 4/10. Tokens rose 20.60% and mean end-to-end latency rose 8.86%. |
| [Compaction](docs/phase17.md#e3-压缩) | Live Dev stress test at a 15,000-token trigger, 4 tasks and 8 trials per arm. Against the prior policy, summaries fell from 31 to 17 (45.16% fewer), repeats from 23 to 9 (60.87% fewer) and total tokens including summaries by 20.36%. Strict passes were 2/8 in both. Gains at normal load remain unknown. |
| [Formal Test](docs/phase16.4.md) | 432 valid trials out of 444 live trials, plus 45 deterministic fault trials. The selected BFCL V4 multi-turn subset scored 33/89 official and 28/89 strict. At 100 tools, deferred discovery reduced tokens by 64.75% on 43 pairs compared with direct exposure. Strict passes fell from 15/44 to 9/44. Later Dev comparisons use separate baselines. |

[Phase 18](docs/phase18.md) used simulated fixed waits to check concurrency. [Phase 19](docs/phase19.md) passed 2/5 live cases initially and retested only the other three successfully after prompt changes. [Phase 19.5](docs/phase19.5.md) used preset decomposition and partial ordering on three synthetic cases. A live model edited files across 7 developer runs with peak concurrency 2, 5 development commits, 1 text conflict and 1 successful rework. The live cases preceded final hardening. The delivery version has offline regression coverage. These samples cannot establish a general success rate.

## Documentation

Most detailed guides are in Chinese.

- [Index](docs/README.md) · [SDK and CLI](docs/usage.md) · [Textual](docs/tui.md) · [Protocol coverage](docs/providers.md)
- [Architecture review](docs/final-architecture-review.md) · [14 execution flows](docs/core-execution-flows.md) · [19 design decisions](docs/design-decisions.md)
- [Evaluation](docs/evaluation.md) · [Results](docs/evaluation-highlights.md) · [Validation](docs/final-validation.md) · [Roadmap](docs/roadmap.md)

## Limitations

- Official Anthropic, DeepSeek and MiniMax endpoints still lack live verification. Token estimates can drift, summaries can omit details and memory validation is limited.
- Subagents, MCP and long-term memory default to off. Scheduling is single-process and single-level. There is no real-time global token cap, unrestricted live messaging or automatic restart of interrupted child inference.
- Locks mainly coordinate managed operations in one process. Shared writes can leave partial changes. Git worktrees provide no OS sandbox. Semantic conflicts need tests and review. Shell and trusted extensions can use the current user's privileges. See [known limitations](docs/known-limitations.md).

Feature development ends at Phase 19.5 and engineering delivery at Phase 21.2. Phase 20 is deferred. Next come technical review (21.4), interview preparation (21.5) and résumé preparation (21.3).
