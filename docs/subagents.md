# 子 Agent 与受控并发

默认关闭。适合把互相独立的只读检查交给不同子任务，例如分别核对几份资料，再由父 Agent 整理结论。每个子任务都可能产生额外的模型请求和费用。先试不联网的示例。

```powershell
python -X utf8 -m examples.subagents
python -X utf8 -m examples.subagent_benchmark
```

## 在应用和终端中启用

将以下片段放入可信的用户 TOML 配置。模型参数、项目说明、历史工具输出都不能启用功能。没有此节时，普通 Run 不增加委派 Schema、子模型请求或子任务日志。

```toml
[subagents]
enabled = true
max_subagents_per_run = 6
max_concurrency = 3
child_max_turns = 10
child_timeout_seconds = 120
max_task_chars = 4000
max_context_chars = 4000
max_result_chars = 3000
```

终端使用内置工具集时，只授权内置 read 的当前绑定。--no-tools 或 --demo-tools 不加载委派工具。默认提供 general、researcher、reviewer，模型可在 spawn_agent 时选择。下面的可选配置**替换**默认角色列表，建议保留 general 作为省略 role 时的默认项。

```toml
[[subagents.roles]]
name = "general"
prompt = "依据可见资料独立核查，给出文件名和依据。"
tools = ["read"]
max_turns = 5
max_tokens = 1024
```

角色不接受任意端点、模型或工作目录。父子共享可信模型、请求参数和工作目录。角色仅能进一步限制输出及轮数。子 Agent 默认使用父级的摘要配置。策略限制为每批 1–32 个任务、并发 1–16、子任务 1–100 轮、运行时间大于 0 且最多 1800 秒。任务和返回正文各为 1–16000 字符，补充背景允许 0–16000 字符。单次模型输出上限取角色、父请求与模型已知额度中的最小值。并发总 Token 仅计量，不提供实时全局硬上限。

## Python SDK

以下示例假设 client、model、workspace 已由宿主构造。参见[完整可运行代码](../examples/subagents.py)。

```python
from agent_harness.agent import Agent, AgentConfig
from agent_harness.subagents import SubagentPolicy, SubagentConfig
from agent_harness.tools import ToolContext, ToolExecutor
from agent_harness.tools.builtins import Builtins

suite = Builtins(workspace, mode="read-only")
policy = SubagentPolicy(
    enabled=True,
    max_concurrency=2,
    roles=(
        SubagentConfig(name="general", prompt="按文件给出核查依据。", tools=("read",)),
    ),
)
agent = Agent(
    AgentConfig(model=model, application_prompt="只检查公开测试数据。"),
    client,
    ToolExecutor(suite),
    suite.active(),
    ToolContext(workspace),
    subagents=policy,
    readonly_tools=(suite.registry.get("read"),),
)

# 模型自行决定是否调用委派工具
result = await agent.run("分别委派检查 alpha.txt 和 beta.txt，等两份结果返回后汇总。")
print(result.tree.describe())

# 或由应用控制一个独立批次
async with agent.delegation() as manager:
    left = await manager.spawn("读取 alpha.txt")
    right = await manager.spawn("读取 beta.txt")
    current = await manager.wait(left.agent_id, timeout=1)
    print(current.status, manager.get(right.agent_id).status)
    rows = await manager.wait_all()
    print([row.answer for row in rows])
print(manager.summary().describe())
```

SDK 批次要求 Agent 空闲，分配独立父 ID，持有期间不能并行启动同一父实例的新 Run。批次没有父推理和正式会话记录，调用者用 await manager.cancel(id) 取消单项，或退出作用域统一关闭。spawn 的返回值是创建瞬间的快照，get 和 list 返回新快照。等待超时只结束等待。已结束的批次对象仍可查看自己的记录，旧 ID 不能用于新批次。

## 模型委派与可靠提交

```mermaid
sequenceDiagram
    participant P as 父 Agent Loop
    participant T as ToolExecutor
    participant H as 父历史
    participant M as SubagentManager
    participant C as 独立子 Agent.run
    P->>T: spawn_agent(task, role, context)
    T->>M: 登记 pending 与调用 ID
    T-->>P: 返回 agent_id
    P->>H: 可靠提交工具结果
    P->>M: 确认调用身份，进入队列
    M->>C: 有空位时启动
    P->>T: wait_agents(agent_ids, timeout)
    C-->>M: 有界结果与计量
    M-->>T: 快照或仍在运行的状态
    T-->>P: 普通工具结果
    P->>M: 停止调度，取消并清理剩余任务
    M-->>P: 任务树统计
```

- [委派工具](../src/agent_harness/subagents/tools.py)通过 ToolRegistry 构建，走本轮 RequestSnapshot、参数校验、Hook、权限和可靠开始标记。spawn 只有在调用身份与当前 Run、工具实例相符且历史提交成功后才排队。提交失败时只撤销登记。历史消息回放没有调度入口。
- wait_agents 接受本次 Run 的 ID 列表。等待默认 30 秒，最长 120 秒，并受父工具超时的 80% 限制。超时可继续等。返回 untrusted_result、truncated、状态、原因和统计，父模型不接收子历史、工具原文或推理流。模型仍可能在最终回答里引用资料，需自行控制可读数据。结果作为不可信数据处理。
- cancel_agent 可取消排队和执行中的任务。等待清理结束才确认终态。已提交的最终回答优先于迟到的取消。普通业务失败独立返回，不连带取消兄弟。
- [调度器](../src/agent_harness/subagents/manager.py)用 FIFO 队列和有上限的 asyncio Task 集合。仅实际运行的子任务占用执行额度，等待者不占额度。生命周期从 pending 转向 running，结束于 completed、failed、timeout 或 cancelled。未启动项也可直接取消或构造失败，此时 child_run_id 为空。执行计时不包含排队。
- 父 Run 的 finally 在 RunEnd 前关闭调度，取消剩余任务，等待清理，并保留未收集标记。`child_timeout_seconds` 从获得名额并启动子运行时计时。到期触发取消，但此时任务可能还在清理。Python 的 `asyncio.Task.cancel()` 无法强制终止在线程里执行的同步函数。通过框架包装的同步只读工具退出前，子任务仍占用并发名额，父 RunEnd 也会等待。应为阻塞 I/O 配置有限超时。无法退出的函数可能导致无限等待，外部服务已收到的请求不能撤回，异步处理器自行启动的后台工作需由处理器负责回收。

## 继承与权限

[工厂](../src/agent_harness/subagents/factory.py)新建独立 Agent 并调用原有 Agent.run。新实例独立持有状态、历史、压缩、防抖、临时工具暴露、流式状态及取消控制。保留可信 application_prompt、角色提示、显式任务与背景，不复制父系统消息、技能、历史、长期记忆或临时加载结果。具有约束力的应用规则应放在 application_prompt、权限策略和 Hook 中。自定义客户端、权限策略、工具及 Hook 回调由宿主保证并发安全，避免用闭包注入父历史。

以下约束适用于默认只读路径。宿主显式传入工作区管理器后，`await batch.spawn("更新清单", role="developer", workspace="east")` 可以选择与角色绑定的命名授权。多项写入请使用 `spawn_many`，同一批模型请求只发委派调用。子任务按自身根路径重建内置文件工具。未指定授权仍为只读。查看 `workspace_id`、`writes` 和 `changeset_id` 可追踪实际结果。详见[配置和失败语义](workspaces.md)。

可用工具需同时属于父有效范围、角色名称列表和 readonly_tools 中的**同一工具实例**。Hidden、不可用、写文件、Shell、记忆、Skill 加载及递归委派被排除。父级限制、Hook 和实时可用性继续生效。Deferred 工具须在子 Run 自己搜索并在下一轮激活。MCP 仅允许宿主核查后显式绑定的只读实例，仍需父 PermissionPolicy 允许。MCP 重连替换绑定后需要重新授权。工具名称、描述和只读提示不足以授予权限。

子执行不复用父审批，不连接后台交互审批。需人工确认时拒绝。自定义权限策略必须遵守无审批回调的约束。无法继承自定义执行器、历史投影控制或受限 tool_choice 时拒绝构建子实例。共享目录没有快照和操作系统沙箱，可信工具或服务自身仍能产生副作用。建议父 Agent 等待所有读取完成再统一修改。

## 事件、会话和计量

- 父监听器收到 SubagentEvent，携带父 Run、子任务、子 Run、角色、状态、阶段及轮次。仅转发启动、Turn、工具开始、模型终态等元信息。CLI 与 TUI 使用相同的生命周期事件，复用取消入口。
- 只有父会话写入原 JSONL。持久会话另有同目录 .subagents 文件，原子替换，最多保留最近 64 个涉及委派的 Run，大小上限 4 MiB。仅记录诊断字段，省略任务、原始对话及答案。运行时间点使用进程单调时钟，更新时间为 UTC。日志异常通过 tree.journal_error 报告。AgentSession.subagent_history() 在空闲时只读，未完成记录显示 interrupted。若写入终态失败，持久记录可能落后于内存结果，此时不能据此判断外部操作是否发生。Resume、Tree 和 Fork 不重启任务，不导入活动授权。
- AgentResult.usage 仍只统计父 Run。tree.parent 和每个 children[i].cost 提供主模型、摘要、轮次、工具数、请求耗时和 HTTP 次数。requests 按提交顺序保存明细。tree.total 的每个字段要求全部请求都有观测，tree.known 只合计有报告的部分，missing 记录输入或输出未知的请求。缓存读写、推理为明细，不能重复相加。自定义客户端未上报 HTTP 时该项未知。wall_seconds 是任务树运行跨度，cumulative_seconds 汇总各子任务执行时间。
- 详见[工程验证与限制](phase18.md)。单个批次不提供跨进程 Worker、崩溃续跑或嵌套委派。Phase 19 的[协作 SDK](orchestration.md)在批次上方维护独立状态。`agent.delegation(max_concurrency=n)` 可进一步收紧并发。`manager.policy` 提供实际策略，`manager.validate_spawn(task, role=..., context=...)` 可以预检一项输入，不创建任务或预留名额。静态预检不替代后续运行时的工具授权。Workflow 只能收窄这些边界，交接记录和模型建议都不能授予新权限。

### 写入权限复核

命名授权绑定到角色，批量申请在派发前统一检查。不同父 Run、Workflow 和 SDK 入口在同一进程共享写入占用。父级和普通只读子任务各自维护读取版本。取消或超时只发出停止请求，已经进入提交的操作可能完成，必须等执行线程退出再释放资源。请查询实际变更记录，避免依赖最终回答。
