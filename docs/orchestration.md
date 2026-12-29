# Multi-Agent 协作 SDK

适用于一次请求内的分工、交接和审核。只要一条普通 Run 能处理，就无需启动多角色流程。每个决策、修正、工作和复审都有单独的模型成本。需要应用显式启用 SubagentPolicy，普通 Agent 默认行为不变。

## 有写入需求的流程

默认流程仍使用只读角色。应用可为 WorkflowStep 指定 `workspace`，为 Supervisor 限定 `workspaces` 名称集合。Parallel 的 `integrate=True` 要求每个 Worker 使用必选的 Worktree 授权，Aggregator 保持只读。配置 `rework=True` 且宿主允许时，冲突反馈计入同一流程预算。查看 `result.integrations` 中每次尝试的状态和实测记录。汇总角色没有自动切换到集成分支，最终文件依据是集成 Commit 与宿主测试。参见[示例和安全边界](workspaces.md)。

## 快速运行

```powershell
python -X utf8 -m examples.multi_agent
python -X utf8 -m examples.multi_agent --cases E --trace
python -m pytest -q tests/test_orchestration.py
```

默认使用临时目录和脚本模型，无需密钥。示例详情见 [multi_agent.py](../examples/multi_agent.py)。下例中的 model、client 和 workspace 由宿主提供。

```python
from agent_harness.agent import Agent, AgentConfig
from agent_harness.orchestration import (
    AgentRegistry,
    WorkflowPolicy,
    WorkflowRunner,
    WorkflowStep,
    Pipeline,
    Parallel,
    Supervisor,
    Handoff,
)
from agent_harness.subagents import SubagentPolicy
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor

roles = AgentRegistry.standard().roles
agent = Agent(
    AgentConfig(model=model),
    client,
    ToolExecutor(),
    ActiveToolSet([]),
    ToolContext(workspace),
    subagents=SubagentPolicy(enabled=True, roles=roles),
)
runner = WorkflowRunner(agent, policy=WorkflowPolicy(max_concurrency=2))


def step(role, task):
    return WorkflowStep(role=role, task=task)


checks = Parallel(
    workers=[step("researcher", "核对收入"), step("analyst", "核对退款")],
    aggregator=step("aggregator", "列出两个数值和各自依据"),
)
workflow = Pipeline(steps=[checks, step("writer", "写一行净额说明")])
result = await runner.run(
    workflow,
    "收入 100 元，退款 25 元。",
    on_event=lambda e: print(e.kind, e.role, e.status),
)
print(result.status, result.final_answer, result.task_tree.describe())
```

## 分层与状态

```mermaid
flowchart TD
    A[Application / SDK] --> R[WorkflowRunner]
    L[SharedState] -->|只读投影| R
    R -->|预检后的任务| M[Agent.delegation / SubagentManager]
    M --> C[独立 Agent.run 与既有 Agent Loop]
    C -->|结果或结构化建议| M
    M -->|有界结果| V[WorkflowRunner 校验来源、角色、引用与预算]
    V -->|通过| W[编排器统一提交]
    V -->|拒绝| X[记录拒绝原因并修正或结束]
    X -->|仅诊断| W
    M -->|子任务身份与生命周期| W
    W --> L
    L -->|关闭批次后关联 TaskTree| D[WorkflowResult]
```

- 一个 Workflow 使用一个空闲父实例、一个 SDK 批次。批次独占父实例，另一个 Workflow 请使用不同实例。父级没有额外的模型 Run。子任务经原有 FIFO 排队，所有子实例退出后才返回。
- 逻辑角色可以重复出现。一次派发对应 workflow_task_id 和 subagent_id，实际启动时才有 child_run_id。父批次 ID 与 workflow_id 独立。模型看不到其他角色的原始工具历史，也不继承同角色上次运行的 AgentState。
- [角色配置](../src/agent_harness/orchestration/specs.py)复用 SubagentConfig，标准七角色无工具。自行配置时使用 AgentRegistry(roles=...)，把其 roles 传入 SubagentPolicy。不要把模型生成的数据作为可信策略。工作目录、客户端、角色提示、轮数和工具由应用控制。只读授权依赖父级实际工具绑定与显式 readonly_tools 的交集，仍经 Hook 与权限检查。禁止递归委派、Shell、文件写入及 Memory 写入。共享工作目录不提供操作系统级隔离。
- [SharedState](../src/agent_harness/orchestration/state.py) 只在本次运行内存在。编排器写入任务、阶段、负责人、消息、决策、交接和产物，子实例只收到序列化投影。状态事件按实际时间记录，工作结果按配置顺序提交。每个成功任务最多新增一个 Artifact，保留来源、创建时间、版本、父版本和截断标志。未启动、失败或缺失结果不能参与汇总。
- 消息有独立 ID、真实发送方、接收者、任务 ID 和产物引用。@runner 是内部地址。task 分派工作，result 与 status 通知编排器或 Supervisor，handoff 与 feedback 定向送给下一负责人。投递只发生在 Run 边界。Handoff 仅能引用当前投影中的 ID。历史 ID 不构成访问凭证。引用约束不能阻止模型在答案中复述所见内容，宿主应只提供允许协作角色看到的资料。
- 上下文使用目标、当前任务、阶段及显式输入。不向每个角色广播全部历史。默认上限为任务、背景、消息各 4000 字符，结果和产物各 3000 字符。JSON 编码也占背景预算。必要投影装不下返回 context_budget。截断的普通产物保留标志，必要步骤失败，可选步骤跳过。截断的决策不能执行。没有额外的工作流摘要请求。

### 提交与异常边界

Workflow 目标由参与角色共享。定向消息只投给接收方，宿主持有完整结果。Supervisor 可以引用本次已交付的成功结果索引，普通 Worker 只能读取当前任务显式携带的内容。未提供面向角色的任意历史读取接口。

交接先构造临时产物，按目标角色实际收到的消息、任务、版本和剩余预算检查整个投影。预检失败仅保留本次决策 Run、任务消息与拒绝诊断，不发布这次建议的产物、反馈或新负责人。整批委派的预检也在首项派发前完成。

真实派发中途失败时，已登记任务仍会消耗名额。编排器关闭批次并核对已登记、已启动、已结束和取消的任务，返回 dispatch_failed。状态处理发生意外异常时返回 workflow_error。已执行的工作不会回滚或重放，完整业务结果以外部检查为准。

## 固定协作

Pipeline 顺序执行，只传上一步成功产物，可以嵌入 Parallel。Parallel 的全部工作先预检再提交，按配置顺序等待全部终态，汇总器只看有效结果。必要项失败则整体失败，已排队的同批任务可完成。WorkflowStep(optional=True) 明确允许跳过失败项。串行时保留上次有效输入；并行时至少需要一份有效产物。汇总器不可选。工具超时或执行状态未知时终止，不自动重放。没有任意 DAG 调度。

## 动态协作

```python
plan = Supervisor(workers=["analyst", "reviewer"], required=["analyst"])
audit = Handoff(
    start="analyst",
    edges=[("analyst", "reviewer"), ("reviewer", "analyst")],
    feedback_edges=[("reviewer", "analyst")],
    finishers=["reviewer"],
)
```

- Supervisor 收到目标、本批工作产物、既往任务结果索引、必需角色缺口和剩余预算。delegate 提交一项或多项 role、task、artifact_ids。每项必须在授权名单内，整批满足额度并预留最后一个决策 Run。Worker 失败会进入结果索引，允许模型调整方案。finish 要求至少一个有效结果，每个 required 角色至少一次成功，回答非空且引用本流程内的完整证据。required 按角色判定，不识别同一角色内部的多个业务子目标。
- Handoff 的当前负责人可以提交 next_role、task、message、artifact_ids 和可选的新文本 artifact。只允许可信边，禁止自交接。自动将新增产物交给下一角色。只有 finishers 可以结束。交接只传显式引用和当前消息。
- feedback_edges 必须有普通返回边。审核者要求修改时，只能引用对方生产的一份可见原稿，并用 message 说明问题。下一次修订必须生成新产物并送回审核者。新版记录 parent_artifact_id，版本递增，旧版保留。审核者可按合法边继续交接、批准完成或再次反馈。是否有实际改进需由业务检查判断。
- 决策以 JSON 文本返回。两种模式均有 finish 和 fail。严格校验动作、重复键、字段、角色、引用、长度、路由和剩余额度。默认整个 Workflow 至多一次纠错，使用新 Run，不能修改授权。fail 直接结束。运行失败与预算不足不自动修正。模型只能提出建议，不能自行创建或调度子 Agent。completed 表示流程合法结束，业务正确性由应用另验。

## 限制与观测

| WorkflowPolicy | 默认值 | 计数方法 |
|---|---:|---|
| max_agent_runs | 12 | 与父级默认 6 取小值。排队也占名额，实际启动数另计 |
| max_collaboration_rounds | 8 | 顺序步骤每步一轮，并行扇出和汇总各一轮，动态模式每次决策一轮，含修正 |
| max_concurrency | 3 | 只能进一步降低父级并发 |
| max_handoffs | 6 | 含反馈与返回 |
| max_feedback_rounds | 2 | 每次请求修订计一轮 |
| workflow_timeout_seconds | 300 | 触发整批清理，子任务独立超时沿用父策略 |

超出额度为 budget_exhausted。其他终态有 completed、failed、timeout、cancelled。较长流程需要应用显式扩大父策略 max_subagents_per_run，硬上界 32。没有全局 Token 预留。

同一事件循环调用 runner.cancel() 返回取消请求是否受理。外部取消运行协程会在清理后重新抛出 CancelledError，可读取 runner.last_result。同步工具线程需要自行退出，超时后清理可能延长墙钟时间。父级忙、未授权和错误 SDK 参数在批次开始前抛异常。

on_event 接收同步 WorkflowEvent，记录阶段、任务、子实例、Run 及相关引用。result.task_tree 沿用请求级主模型与摘要明细，role_costs 按角色汇总。usage 只汇总所有请求均已报告的字段，known 是已知小计，missing 统计输入或输出缺失。缓存及推理已包含在对应总量内。wall_seconds 是实际跨度，cumulative_seconds 是子任务累计时间。

result.trace() 返回可 JSON 序列化的元数据，省略任务、消息、产物和模型回复正文。角色名、ID 和时间仍可识别业务，导出前按需进一步脱敏。原始 result 包含正文，勿直接写公共日志。内存结果和诊断轨迹不会写入父 Session 或自动续跑。详见[验收记录](phase19.md)。

### 冲突证据链

在集成流程中，按工作区和 ChangeSet 引用核对实际修改。冲突后由 `@runner` 向对应开发者发送引用原产物的反馈，修订 Artifact 保留 `parent_artifact_id`、递增版本及首次集成引用。宿主以已集成前缀为基准，只应用修订项和未尝试的后续项。一个 WorkspaceManager 内，不同集成调用也不能重复挑选同一已尝试的 ChangeSet。未能确定实际结果时保留工作树人工复核。
