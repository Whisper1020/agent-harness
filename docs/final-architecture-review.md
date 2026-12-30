# 最终架构审查 · Phase 21.1

基准 `60b7395`，运行时代码指纹 `db54486d7e71c8f9d2cce59c733371348a120942de219c3e5db2c853bef4a8a9`。指纹算法和证据见[最终验收](final-validation.md)。配套阅读包括[执行链路](core-execution-flows.md)、[设计取舍](design-decisions.md)和[已知限制](known-limitations.md)。

## 结论与阅读入口

Agent Harness 是面向可信宿主的 Python 3.12 异步执行框架。一次普通应用调用只需要一个模型客户端、一个 Agent 和受控工具集合。宿主可选持久会话、记忆、扩展、委派和协作。单进程、单层委派、宿主掌握授权与最终集成的定位与实现相符。整体关系见[首页架构图](../README.md#架构)。

理解代码时先问三个问题。当前动作由谁批准？外部写入在哪里发生？进程在下一行中断时，哪些记录仍然可信？例子是 `ToolCallStart` 已发布、审批仍在等待的时刻。UI 已可显示工具卡片，处理器尚未启动。判断恢复状态要看正式历史中的 `ToolStart` 和已提交结果。

## 控制流与数据流

实线表示调用、调度或授权，虚线表示事件、输入、结果或投影。此处展开一次调用，协作与集成另见[工作区图](architecture.md)和[链路 08–12](core-execution-flows.md)。没有启用委派时，普通工具批次按顺序执行。

```mermaid
flowchart TB
  A["Python SDK / CLI / Textual TUI"] -->|run / steer / follow_up / cancel| R["Agent.run"]
  R --> L["Agent Loop / Turn"]
  L -.->|Event| A
  L -->|提交消息| H["ActiveHistory / Session JSONL"]
  H -.->|有效历史| C["请求投影与预算"]
  D["RunExposure / SearchIndex"] -.->|本轮定义| C
  DB["Memory / SQLite"] -.->|可选引用| C
  C -.->|ModelContext| M["ModelClient / 协议适配器"]
  M <-->|流式请求与响应| P["LLM Provider"]
  M -.->|消息与 Usage| L
  L -->|工具调用| T["ToolExecutor / 权限策略"]
  T -->|需要确认| U["宿主审批"]
  U -.->|单次决定| T
  T -->|获准| B["内置工具 / 扩展 / MCP"]
  T -.->|工具结果| L
```

投影发生在 Loop 内。Skill 提供指令，扩展与 Hook 能过滤上下文、阻止调用或要求确认。工具授权还受请求快照和工作区范围限制。父任务提交委派工具结果后由 SubagentManager 调度独立子实例，子实例没有递归委派能力。WorkflowRunner 通过 `Agent.delegation()` 取得批次，不额外让父模型推理。模型也能在一个父 Run 内请求委派，两种入口共享调度器。审批回路只适用于装配了交互能力的宿主。

## 源码依赖与实现边界

下图仅列代表性的源码引用，箭头由引用者指向被引用者。虚线表示局部导入。Runtime 通过 `CommitSink` 接受外部持久化实现，写日志的调用方向与会话层装配 Agent 的方向不同。

```mermaid
flowchart LR
  CLI[cli/main.py] --> API[agent 包导出]
  TUI[tui/adapter.py] --> Disp[cli/dispatch.py]
  A[agent/agent.py] --> Loop[agent/loop.py]
  A --> Sub[subagents]
  Sub -.->|manager._run| F[subagents/factory.py]
  F -.->|build_child| API
  API --> A
  Loop --> C[agent/context.py]
  Loop --> Tools[tools]
  C --> Msg[core/messages.py]
  Tools -.->|executor 识别具体工具| Special[memory/tools.py 与 subagents/tools.py]
  W[orchestration/runner.py] -.-> Int[workspaces 集成]
  Eval[evals/drivers.py] --> API
```

对 `src` 下 149 个 Python 文件解析 AST，分别统计模块体直接 import 和包含函数体的静态引用。保守算法对 `from . import x` 同时记录所在包与子模块。直接图出现一组 MCP 环，涉及包导出、manager、access、connection。检查表明后两者实际分别取 capabilities 与 notifications 子模块，没有在初始化时读取尚未构造的 MCPManager。加入局部引用后共六组，另涉及 Agent 与子工厂、工具与 Hook、记忆与 Session、工作区集成及 evals 替身。该方法可能高估包回边，也不追踪动态加载。

- **复用情况**　应用只有一个主循环、一个子任务 FIFO 和一套协议适配器。`evals/minimal.py` 是刻意保留的实验对照。Workflow 的阶段预算和任务队列额度分别控制业务步骤与实际执行。
- **耦合**　核心执行路径未发现反向导入 CLI、TUI 或 evals。`build_child` 读取父实例私有配置，`ToolExecutor` 识别特定工具类型。精确对象校验能防止同名替换获得权限，代价是更换执行器、改变绑定协议时需要联动测试。没有证据要求本期抽象出第二套接口。
- **共享状态**　`workspaces/locks.py` 用进程级锁、范围表、写入集合和源目录表协调不同池及普通内置工具。Git 元数据另有锁。请求计量使用 ContextVar 并恢复前值。工作流数据与工具搜索缓存没有放入跨任务全局表。外部进程不参与这些锁。
- **可选能力**　基础 SDK 不要求 Textual、Anthropic SDK、MCP SDK 或 Git。相应功能在选择协议、连接、界面或开发模式时才需要依赖。可信 Python 扩展和宿主提供的回调本身能运行任意代码。

## 模块、调用者与状态

下表路径相对 [src/agent_harness](../src/agent_harness/)。上游表示调用或装配方，下游包含直接调用和注入的能力。`src/evals` 另列。

|模块|核心符号|职责|上游|下游|持有的状态|关键约束|
|---|---|---|---|---|---|---|
|[cli](../src/agent_harness/cli/main.py)、commands.py|main、Controller、Dispatch、parse_command|配置、命令和会话切换|终端入口|Agent、AgentSession|别名、控制器、工具套件|空闲期变更，配置来自宿主|
|[tui](../src/agent_harness/tui/adapter.py)|HarnessApp、AgentUIAdapter|订阅进度、接收输入与审批|Textual|Dispatch、ApprovalBroker|界面任务、缓存和当前 Run ID|显示延迟不改变运行状态|
|[core](../src/agent_harness/core/messages.py)|AssistantMessage、ToolCallBlock、ToolResultMessage、Usage|协议中立的数据形状|适配器、Loop、工具|Pydantic|消息数据，无调度权|解析失败保留原始参数|
|[agent](../src/agent_harness/agent/agent.py)|Agent、AgentState、AgentResult|实例互斥、启动、清理|SDK、CLI、子工厂|Loop、历史、工具、Hooks|有效历史、当前任务、最近结果|清理期间拒绝重入|
|[agent/loop.py](../src/agent_harness/agent/loop.py)、progress.py|_Record、_agent_loop、notify|轮次、输入与同步事件|Agent.run|client.stream、execute_tool_calls|单 Run 队列、待回填 ID、用量|草稿不入正式历史|
|[llm](../src/agent_harness/llm/client.py)|ModelClient、validate_options、replay|预检和三协议转换|主请求、摘要、提取|adapters、accounting|配置及请求级计量|私有推理项有回放条件|
|[tools](../src/agent_harness/tools/executor.py)|ToolRegistry、ActiveToolSet、ToolExecutor|注册、参数及权限校验|Loop|validator、policy、handler|注册表和单次工具上下文|外部工具必须有权限策略|
|[tools/exposure.py](../src/agent_harness/tools/exposure.py)、search.py|RunExposure、RequestSnapshot、SearchIndex|控制定义成本与实际可见集合|Agent、Loop|目录与估算器|已加载、待加载、索引|成功提交后下一轮生效|
|[tools/builtins](../src/agent_harness/tools/builtins/__init__.py)|Builtins、Workspace、apply_change|文件与 Shell 操作|ToolExecutor|文件系统、子进程、锁|根、读版本、审批状态|审批后复核目标|
|[mcp](../src/agent_harness/mcp/manager.py)|MCPManager、Connection、adapt|连接、目录、资源和 Prompt|宿主|MCP SDK、工具注册表|连接代次和启用选择|过期绑定拒发|
|[session](../src/agent_harness/session/manager.py)|AgentSession、SessionManager、Log、BranchIndex|分支与恢复|宿主、CommitSink 调用|JSONL、字节索引|节点、HEAD、pending、started|单写者，发布失败冻结|
|[agent/management.py](../src/agent_harness/agent/management.py)、planning.py|estimate、plan_cut、Compaction|估算与压缩|Agent._prepare_context|wire_cost、summarize、ActiveHistory|规划值由 Agent 持有，已采用摘要进入历史|保留任务与工具批次|
|[memory](../src/agent_harness/memory/manager.py)|MemoryManager、SQLiteStore、RunMemory|跨会话知识|SDK、工具、请求准备|检索与事务|作用域、版本、来源、墓碑|注入前复核修订|
|[memory/scheduling.py](../src/agent_harness/memory/scheduling.py)|MemoryScheduler、MemoryExtractor、MemoryConsolidator|筛选证据与整合候选|授权会话事件|Progress、SQLite、辅助模型|批次、epoch、ExtractionStats|提取与自动新增分别授权|
|[extensions](../src/agent_harness/extensions/manager.py)、hooks.py|ExtensionManager、ExtensionAPI、ExtensionContext、HookDispatcher|注册工具、命令及控制回调|可信宿主|Agent 与注册表|绑定、注销函数、处理器顺序|进程内信任，Hook 可收紧调用|
|[skills](../src/agent_harness/skills/runtime.py)|SkillRegistry、SkillRuntime、ActiveSkill|发现并按需提供指令|SDK、命令或工具|受信目录、请求投影|当前 Run 的有效快照|技能文本无授权能力|
|[subagents](../src/agent_harness/subagents/manager.py)|SubagentManager、build_child、TaskTree|单层 FIFO 调度|父工具或 SDK 批次|子 Agent、Lease、journal|队列、worker、结果、成本|退出后释放并发名额|
|[orchestration](../src/agent_harness/orchestration/runner.py)|WorkflowRunner、Execution、SharedState|角色分工与成果发布|SDK|delegation、dynamic、IntegrationManager|任务、消息、Artifact、预算|宿主单点写入|
|[workspaces](../src/agent_harness/workspaces/manager.py)|WorkspaceManager、Lease、FileChangeRecord|授权与资源生命周期|子任务管理器|Builtins、locks、git|占用、读取版本关联、变更清单|共享写入不自动回滚|
|[workspaces/integration.py](../src/agent_harness/workspaces/integration.py)|IntegrationManager、apply|有序集成与固定测试|SDK、Execution|git.validate、pool.test|尝试结果，池持有防重集合|独立工作树，保留成功前缀|

## 独立评测体系

`src/evals` 依赖 SDK。下面的 EvalRunner 职责由模块函数承担，仓库没有要求应用实例化名为 EvalRunner 的类。

```mermaid
flowchart TB
  P[schemas / dataset / freeze] --> T[Trial]
  T --> R[runner.run 或 reliable.run]
  R --> E[runner.execute]
  E --> D[Driver.run]
  D --> A[Agent.run]
  E -->|限定对照| M[minimal.run]
  A -.-> C[Collector]
  M -.-> C
  C -.-> J[Trace 与请求账本]
  E --> V[evaluators.evaluate]
  J -.-> V
  V -.-> Q[TrialResult]
  Q -.-> O[metrics / reporting]
  R -->|可靠模式| H[Attempt 提交与重建]
  H -.-> O
```

|模块|核心符号|职责|上游|下游|状态|边界|
|---|---|---|---|---|---|---|
|[schemas / dataset](../src/evals/dataset.py)|EvalCase、ExperimentConfig、prepare|构造试验|CLI、formal.plan|数据、配置、freeze|计划、顺序、划分|旧 Test 绑定源码与输入|
|[runner / drivers](../src/evals/runner.py)|run、execute、Driver.run|执行场景|命令行、reliable|隔离夹具、Agent 或 minimal.run|初末状态、截止时间|每次尝试新建环境|
|[collector](../src/evals/collector.py)|Collector、aggregate|采集事件与请求|模型客户端、Driver|轨迹及日志|阶段耗时、Usage|缺项保留未知|
|[evaluators](../src/evals/evaluators.py)|Evidence、evaluate、public.grade|按规则判分|execute|状态、答案、轨迹、外部评分|分项 Score|官方分与严格分独立|
|[reliable](../src/evals/reliable.py)|history、finish、project、rebuild|持久提交与恢复|可靠运行入口|Attempt 文件、runner|试验身份、重试、选中项|只重启隔离试验|
|[metrics / reporting](../src/evals/metrics.py)|compare、metrics、report|分组、配对与报告|运行和离线重建|已保存的结果|派生统计|无效、缺用量、双过分母分别保留|

## 处理结论

发现一项可复现的委派预检错误，最小修复后保留通用参数校验与整批拒绝语义。原架构文档误写了恢复的原子性，已按逐条提交修订。两项历史偶发现象均未在独立复测中重现。审查覆盖源文件索引和关键执行分支，未宣称逐行形式化证明。详细结果见[验收记录](final-validation.md)。
