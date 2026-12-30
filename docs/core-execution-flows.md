# 核心执行链路与源码阅读指南

基准 `60b7395` 加 Phase 21.1 预检修复。完整指纹见[验收](final-validation.md)。除评测章节外，源码相对 [src/agent_harness](../src/agent_harness/)，测试相对 [tests](../tests/)。每节先沿图中箭头读成功路径，再在“中断点”暂停，预测哪些数据已经改变。图内的中文动作是解释，代码符号请看每节的源码入口。

## 01　一个 Agent Run 怎样结束

依次读 [Agent.run](../src/agent_harness/agent/agent.py)、[_agent_loop](../src/agent_harness/agent/loop.py)、[AgentContext.commit](../src/agent_harness/agent/context.py)、[AgentResult](../src/agent_harness/agent/state.py) 与 [notify](../src/agent_harness/agent/progress.py)。

```mermaid
sequenceDiagram
  participant H as 宿主
  participant A as Agent
  participant L as Loop
  participant S as ActiveHistory
  participant M as ModelClient
  participant T as ToolExecutor
  H->>A: run(prompt)
  A->>A: _ready 与 _preflight，固定配置和 Run ID
  A->>S: 可选 sink.start
  A-->>H: RunStart
  A->>A: before_run 与显式技能检查
  A->>S: commit 用户消息
  A->>L: _agent_loop
  loop 最多 max_turns
    L->>L: advance，TurnStart，准备有效上下文
    L->>M: stream
    M-->>L: StreamStartEvent，增量，StreamDoneEvent
    L-->>H: ModelProgress
    L->>L: 关闭流并 classify_response
    alt 合法工具批次
      L->>S: 提交 AssistantMessage，登记 pending
      loop 逐个调用
        L->>T: execute，校验参数与本轮授权快照
        opt 策略要求交互
          T->>H: 请求审批并等待
          H-->>T: 单次决定
        end
        opt 获准进入处理器
          T->>S: on_handler_start 记录启动
          T->>T: 执行 handler
        end
        T-->>L: ToolResult 或可回填的拒绝
        L->>S: 提交包装结果
        L->>L: 移出 pending，触发提交后回调
      end
    else 正常 stop
      L->>S: 提交完整回复
    else 非法或不完整
      L->>L: 标记原因，拒绝提交该回复
    end
    L-->>H: TurnEnd
    L->>L: 决定返回或提交排队输入
  end
  L-->>A: _Record.result
  A->>A: 关闭子任务，清理快照与占用
  A->>S: 正常持久化路径 sink.end
  A-->>H: RunEnd 与结果
```

Agent 跨 Run 保存历史。一次 Run 独占实例，`_Record` 维护本次提交、轮次、请求、待回填调用与输入队列。Turn 可以包含摘要请求和一次溢出重试。`emit` 先调用 `_observe`，再通知同步监听者。草稿只供显示，事件返回值不能替代提交。`steer` 的输入在安全边界优先消耗，准备期间追加的输入有循环上限。自然结束且没有 Steering 时，`commit_inputs` 取一项 Follow-up 并重置任务起点。未消费输入随结果返回。

**中断点**　运行前 Hook 阻止时不提交用户消息。取消会等内部任务收尾，已确定的最终回复优先于迟到的取消。已识别错误写入停止原因，原生取消和意外异常保存可用结果后向外传播。持久化失败要重开检查。`completed` 表示运行协议完成，业务结果另验。对应 [Runtime](../tests/test_agent_runtime.py)、[生命周期](../tests/test_agent_lifecycle.py)、[运行中交互](../tests/test_agent_interaction.py)。

## 02　同轮多工具与后续推理

读 [classify_response、execute_tool_calls](../src/agent_harness/agent/loop.py) → [ToolExecutor.execute](../src/agent_harness/tools/executor.py) → [validate_tool_history](../src/agent_harness/llm/history.py)。

```mermaid
sequenceDiagram
  participant M as 模型
  participant L as Loop
  participant E as Executor
  participant H as 历史
  M-->>L: AssistantMessage 内含 A、B
  L->>H: 整批身份校验后提交
  L->>E: A
  E-->>L: A 的结果
  L->>H: 提交 A，pending 剩 B
  L->>E: B
  E-->>L: B 的结果或拒绝
  L->>H: 提交 B
  L->>M: 下一轮带两条结果
```

`ToolCallBlock.id` 需同时避开可见上下文、当前原始父链和本批已见 ID。工具名、停止原因和内容必须相符。`ToolResult` 转为 `AgentToolResultMessage`，只把标准消息回填给模型，诊断 details 留在应用侧。两个调用参数都由同一条助手消息给出，B 若需读取 A 的返回值，应另起一轮。

**中断点**　参数或策略拒绝通常回填错误并继续。进入 handler 前才记启动，超时或未知副作用会保留未完成批次。最后一轮的合法工具仍执行，之后可能以 `max_turns` 结束。见 [工具执行测试](../tests/test_tool_executor.py) 与 [历史配对测试](../tests/test_model_history.py)。

## 03　搜索结果何时成为可调用工具

读 [ToolRegistry.select](../src/agent_harness/tools/registry.py) → [RunExposure](../src/agent_harness/tools/exposure.py) → [SearchIndex.rank](../src/agent_harness/tools/search.py) → [MCPManager](../src/agent_harness/mcp/manager.py) 与 [adapt](../src/agent_harness/mcp/adapter.py)。

```mermaid
sequenceDiagram
  participant L as Loop
  participant R as RunExposure
  participant I as SearchIndex
  participant E as Executor
  L->>R: snapshot 保存本轮定义和允许集合
  L->>E: search_tools
  E->>R: _search
  R->>I: rank
  I-->>R: 候选元数据
  L->>R: 结果提交后 committed
  L->>R: 下一轮 advance 和 snapshot
  L->>E: 新快照内才可尝试调用
```

Tool 可从函数、参数模型或 JSON Schema 建立，定义与实际处理器绑定。Direct 直接参加候选，Hidden 不进入模型搜索，Deferred 按需加载，指定函数选择有单独分支。索引只覆盖本 Run 可用子集，工具可用性变化会影响缓存。精确名称和服务范围先于 BM25F，后者对名称、描述、参数名、参数说明与别名加权。数量和 Schema 预算约束加载。请求还按实际协议发送定义收紧授权。

**中断点**　返回候选不修改同轮快照。未提交、错误或同名伪绑定的搜索结果不能加载工具。MCP 刷新和重连改变连接绑定，旧对象由 available 和连接检查拒绝，外部调用仍需策略。连接中断且结果不明时不可盲重发。见 [快照](../tests/test_exposure_wire.py)、[检索](../tests/test_phase17_discovery.py)、[MCP](../tests/test_mcp_stabilization.py) 与[离线示例](../examples/tool_discovery_demo/run_demo.py)。

## 04　切换协议后，哪些内容可以回放

读 [AgentSession.change_model](../src/agent_harness/session/agent_session.py) → [ModelClient.preflight、stream](../src/agent_harness/llm/client.py) → [history.replay](../src/agent_harness/llm/history.py) → [adapters](../src/agent_harness/llm/adapters/) 与 [accounting](../src/agent_harness/llm/accounting.py)。

```mermaid
sequenceDiagram
  participant S as AgentSession
  participant A as Agent
  participant C as ModelClient
  participant P as Adapter
  S->>A: _config_for_model
  A->>C: preflight 历史及工具能力
  S->>S: 必要时记录模型，再更新配置
  A->>C: 下一轮 stream
  C->>P: 根据 api_protocol 选择适配器
  P->>P: 投影前缀，决定私有项是否回放
  P-->>A: 统一流式事件和终态 Usage
```

|适配器|输入与增量|回放与用量|
|---|---|---|
|[OpenAICompletionsAdapter](../src/agent_harness/llm/adapters/openai_completions.py)|消息序列、按工具索引拼接参数|兼容的 reasoning_content，尾包 prompt/completion 计量|
|[OpenAIResponsesAdapter](../src/agent_harness/llm/adapters/openai_responses.py)|request_for 构造输入项，blocks 按 call_id 生成调用|兼容时保留推理项和调用结构，按终态计量|
|[AnthropicMessagesAdapter](../src/agent_harness/llm/adapters/anthropic_messages.py)|build_request 处理内容块、tool_use 与 tool_result|按配置检查思考签名，累计字段取最新值，输入区分未缓存、读取与创建|

`ProviderMessageData` 要匹配模型、供应商、协议、端点、实际前缀及完整性；旧 Responses 历史保留兼容分支。自动策略跳过不兼容的私有材料，required 缺失时拒绝，never 禁用。可见历史仍可能发给新服务。`count_request` 与 `count_http` 分开，缓存和推理子项不可重复相加。

**中断点**　可选 SDK 缺失、选项不合法在预检失败。服务错误、流缺终态、增量索引冲突和调用 ID 重复分别在模型层或 Loop 截断。终态事件后立即取消也可能已有 Usage。见 [跨协议切换](../tests/test_phase15.py) 的 `test_resume_fork_switch_all_protocols_and_compact`、[终态取消](../tests/test_phase156.py) 与[历史供应商矩阵](providers.md)。

## 05　日志写入、重开、恢复与分支

读 [ActiveHistory](../src/agent_harness/agent/context.py) → [_BoundSink、SessionManager](../src/agent_harness/session/manager.py) → [Log.append](../src/agent_harness/session/storage.py) → [BranchIndex](../src/agent_harness/session/index.py) → [recovery_messages](../src/agent_harness/agent/recovery.py)。

```mermaid
sequenceDiagram
  participant A as Agent
  participant S as SessionManager
  participant J as JSONL
  A->>S: start 和消息提交
  S->>J: append，flush，fsync
  S->>S: _publish 更新索引
  A->>S: tool_start(A)
  Note over A,J: 假定 A 已产生外部写入，此时退出
  S->>J: 重开并扫描记录
  S-->>A: interrupted，A 未知，B 未开始
  A->>A: 外部核实后生成缺失结果
  A->>S: 逐条补交 A、B
  A->>S: 安全节点导航或 fork
```

持久化由宿主显式绑定。初始头和模型配置允许延迟落盘，实际追加前核对已确认长度。`_apply` 先验证，落盘后发布索引，写入或发布异常冻结。`AgentContext.commit` 在权威历史成功后才更新有效列表和本次 Run 的消息集合。新打开要扫描所有分支，索引记录字节位置与身份，正文按需读取。无 Session 的 SDK 使用内存历史。

**中断点**　`InterruptedToolBatch` 按原始助手位置及已交结果重建。`recover_interrupted_run` 要求确认未知调用，校验 ID、顺序和名称后逐条写入错误消息。若补交 A 后再崩溃，重开只缺 B。不会调用原工具。`AgentSession._activate` 在切换前检查目标模型和投影，`_navigate` 选择当前文件中的路径，`fork` 逐条复制目标父链并以 ForkReady 标记完成。新分支按自身摘要链和模型记录继续。见 [test_crash_mid_recovery_keeps_only_remaining_calls](../tests/test_session.py)、[索引损坏与 Fork](../tests/test_history_storage.py)。

## 06　自动压缩如何改变有效历史

读 [Agent._prepare_context、_compact](../src/agent_harness/agent/agent.py) → [estimate、split_history、summarize](../src/agent_harness/agent/management.py) → [plan_cut、repeated](../src/agent_harness/agent/planning.py) → [SessionManager.effective_projection](../src/agent_harness/session/manager.py)。

```mermaid
sequenceDiagram
  participant A as Agent
  participant P as 规划
  participant C as 摘要模型
  participant H as ActiveHistory
  H-->>A: 从原始记录与压缩节点恢复有效历史
  A->>P: 模型投影、Token 预算、受保护 ID
  P-->>A: CompactionPlan 与保留批次
  alt 无足够收益或近期已尝试
    A->>A: 跳过普通摘要请求
  else 可压缩
    A->>C: 过滤材料与上次摘要
    C-->>A: 摘要与用量
    A->>A: 重新投影，验证任务、批次和容量
    A->>H: record_compaction，持久会话写入摘要与保留引用
    A->>A: 安装有效列表
  end
```

硬输入上限由模型输入限制与窗口扣除输出预留共同决定。系统指令、技能、消息、工具 Schema、协议开销和可选记忆都占预算。主动阈值依次考虑安全余量、模型比例或缺省余量。正常切分保护本任务输入、有效技能和工具问答批次。摘要组织目标、约束、进度、决策、未决问题和下一步。摘要的 retained 身份与 previous_id 随分支保存，原消息仍可回读。

Phase 17 以前主要按阈值及近期保留量触发。现在先按实际投影计算低水位目标（默认高水位的 80%），预留摘要空间，估算可释放量。无旧材料、低收益、近期已采用或失败前缀近似不变都可能跳过。手动压缩通过 `Agent.compact` 占用维护窗口。服务端溢出会尝试去掉可选记忆或紧急压缩，再重试一次主请求。普通本地跳过不占紧急请求名额。

**中断点**　摘要返回仍须满足未截断、任务保留、估算缩小且不超硬上限。普通阈值失败在仍可容纳时可沿用旧上下文。持久化失败不得直接安装新历史。未采用摘要仍计成本。见 [上下文回归](../tests/test_context_management.py)、[规划专项](../tests/test_phase17_planning.py)、[有效历史](../tests/test_effective_history.py)。

## 07　跨会话记忆如何进入下一次请求

读 [MemoryScheduler._batch](../src/agent_harness/memory/scheduling.py) → [MemoryExtractor](../src/agent_harness/memory/extraction.py) → [MemoryConsolidator](../src/agent_harness/memory/consolidation.py) → [SQLiteStore](../src/agent_harness/memory/store.py) → [RunMemory.apply](../src/agent_harness/memory/context.py)。

```mermaid
sequenceDiagram
  participant S as 已授权 Session
  participant Q as Scheduler
  participant D as MemoryManager 与 SQLite
  participant R as 新 Run
  S-->>Q: 合格 Run 与原始证据引用
  Q->>Q: 筛选、提取、去重、冲突检查
  Q->>S: 写前重读原话并复核授权
  Q->>D: 仅授权的项目新增
  R->>D: 按作用域查询和复核 revision
  D-->>R: 仍有效的记录
  R->>R: 预算裁剪后设置 memory_reference
```

`memories`、`memory_sources`、`memory_changes`、`memory_tombstones` 分开记录内容、来源、变更与删除抑制。用户与项目绑定限制检索。提取批次另外记录进度与 epoch。显式 SDK 管理可以按 expected_revision 更新或删除。模型的 `write_memory` 要单次确认。后台提取、读取和自动新增使用独立开关，自动路径不能覆盖冲突。辅助请求记在 `ExtractionStats`。

**中断点**　证据被撤回、版本过期或任务不可见时不能沿用旧快照。预算紧张时先裁检索项、再裁核心项，存储异常可无记忆继续。历史正文、长期知识和本 Run 技能各有生命周期。见 [跨会话示例](../examples/memory_demo/extraction_demo.py)、[撤回与冲突](../tests/test_memory_stabilization.py)、[运行时注入](../tests/test_memory_runtime.py)。

## 08　父模型如何委派两个独立任务

读 [bindings](../src/agent_harness/subagents/tools.py) → [SubagentManager](../src/agent_harness/subagents/manager.py) → [build_child](../src/agent_harness/subagents/factory.py) → [journal.save](../src/agent_harness/subagents/journal.py)。

```mermaid
sequenceDiagram
  participant P as 父 Run
  participant T as 委派工具
  participant S as SubagentManager
  participant A as 新 Agent
  P->>T: spawn_agent
  T->>S: model_spawn 登记 pending ID
  S-->>P: 委派结果
  P->>P: 提交工具结果
  P->>S: committed，_schedule，_pump
  S->>A: _run 创建实例并 child.run
  P->>T: wait_agents
  T->>S: _wait
  A-->>S: AgentResult 与成本
  S-->>P: 按 ID 返回状态和有界答案
  P->>P: 提交结果后继续模型汇总
  P->>S: close，等待 worker 退出，summary
```

`_Job` 持有 Future、子实例与可选租约。模型委派先登记再提交，带工作区的委派批次全部成功提交后一起调度。SDK 直接入口由可信应用调用。`build_child` 复制受限配置，限制轮数和输出，只传角色与任务投影。普通只读工具取真实绑定和角色白名单的交集。受管角色按根重建工具，无交互审批通道，不能递归委派。

**中断点**　等待超时可返回当前状态，子任务超时触发停止。父 Run 提前结束会关闭队列并等实际 worker 退出，`_retire` 后才有并发空位。父历史保留委派工具回填，旁路日志最多保存最近 64 个父 Run 的诊断，不含待恢复的推理现场。`AgentResult.usage` 已含本级摘要。`totals` 从父子请求汇总 `TaskTree.total` 和 `known`，重复 wait 不累加。见 [test_spawn_commit_failure_and_denied_call、test_cancel_waiter_and_sync_read_drain](../tests/test_subagents.py) 与[委派示例](../examples/subagents.py)。

## 09　Supervisor 建议怎样进入队列

读 [WorkflowRunner.run、Execution.prepare、dispatch](../src/agent_harness/orchestration/runner.py) → [supervise、decide、assignments](../src/agent_harness/orchestration/dynamic.py) → [SharedState.refs、draft、commit](../src/agent_harness/orchestration/state.py)。

```mermaid
sequenceDiagram
  participant W as WorkflowRunner
  participant S as SubagentManager
  participant D as supervisor 角色
  participant H as SharedState
  W->>S: agent.delegation，取得一次独占批次
  W->>S: dispatch 决策任务
  S->>D: 新 Run 收到目标、索引与近期证据
  D-->>W: JSON 建议经调度器返回
  W->>H: 核查角色、引用、额度，记 Decision
  W->>S: 合法任务 spawn 或 spawn_many
  S-->>W: wait_all
  W->>H: 发布消息与产物
  W->>S: 新决策 Run 检查是否满足 finish
```

Phase 18 负责把一个任务变成可等待、可取消、可计量的运行。Phase 19 在同一个调度器上增加“谁下一步处理什么”的规则。Supervisor 自己也是一个独立运行的角色，只提交建议，执行权在宿主。`SharedState` 按工作流创建，由编排代码和其事件接收函数更新。子实例只看到序列化数据。默认 Workflow 最多 12 个 Run、8 轮、并发 3，底层默认单批 6 个任务，取更严约束。

**中断点**　未知角色、跨流程 ID、不完整产物、越权工作区或未给结束预留额度会被拒绝。决策修复最多一次且占预算，合法 fail 也会终止。取消或超时退出委派作用域后再从 TaskTree 生成快照，保留已发生的请求。见 [test_no_cross_workflow_reference、test_correct_once_and_charge_rejected_runs](../tests/test_orchestration.py)。

## 10　Handoff、Feedback 与固定编排如何区分

读 [specs.py](../src/agent_harness/orchestration/specs.py) → [Execution.static](../src/agent_harness/orchestration/runner.py) 或 [handoff](../src/agent_harness/orchestration/dynamic.py) → [Artifact、CollaborationMessage、Transition](../src/agent_harness/orchestration/types.py)。

```mermaid
flowchart LR
  subgraph P[Pipeline]
    P1[研究] --> P2[分析] --> P3[写作]
  end
  subgraph B[Parallel]
    G[同一输入] --> B1[核查 A]
    G --> B2[核查 B]
    B1 --> BA[按声明顺序聚合]
    B2 --> BA
  end
  subgraph S[Supervisor]
    D[建议] --> V[宿主校验] --> J[工作角色]
    J -->|产物| D
    V -->|满足条件| F[结束]
  end
  subgraph H[Handoff]
    A[当前负责人] -->|授权边| R[审核者]
    R -->|反馈引用 V1| A2[原角色新 Run]
    A2 -->|V2| R2[复审]
  end
```

```mermaid
sequenceDiagram
  participant A as 作者
  participant W as 编排器
  participant R as 审核
  A-->>W: Transfer 与产物正文
  W->>R: 发布 V1，投影授权输入
  R-->>W: 反馈边，引用唯一 V1
  W->>A: 以新 Run 请求修订
  A-->>W: 提交完整修订并转回审核者
  W->>R: V2 保留来源与父产物 ID
  R-->>W: Finish
```

Pipeline 传递上一步产物，可内嵌 Parallel。Parallel 等待各项并按声明顺序聚合，必要任务失败或没有有效产物时停止。Supervisor 保留协调者，Handoff 改变逻辑 owner。交接只允许配置的有向边，默认最多 6 次交接、2 次普通反馈。引用须在可见投影中，修订必须回给提出反馈的审核角色。旧产物保留。工作区集成返工另有一次上限。

**中断点**　转交前预检下一步输入长度和预算。拒绝非法引用或越界路径，不能把建议当成已送达的消息。见 [test_revision_lineage_and_mailbox、test_handoff_preflights_full_projection_before_commit](../tests/test_orchestration.py) 与 [A–E 示例](../examples/multi_agent.py)。

## 11　普通目录如何并发写入

读 [spawn_many](../src/agent_harness/subagents/manager.py) → [WorkspaceManager.allocate、Lease.bind、authorize](../src/agent_harness/workspaces/manager.py) → [reserve、access](../src/agent_harness/workspaces/locks.py) → [Builtins.check 与 change](../src/agent_harness/tools/builtins/__init__.py)。

```mermaid
sequenceDiagram
  participant S as 调度器
  participant W as 工作区池
  participant B as 角色内置工具
  participant F as 文件
  S->>W: 批量核对根、角色、工具和范围
  W->>W: reserve 成功后持有租约
  W-->>B: 绑定该根和独立版本表
  B->>F: read 前后核对版本
  B->>B: 精确授权和审批复核
  B->>F: 持锁写入并重读确认
  B-->>W: FileChangeRecord
  S->>W: 实际结束后释放
```

- Shared Read-only 和普通无授权子任务可共享读取根。Shared Writable 在指定目录或文件写入。这两条路径无需仓库，只有 Worktree 分支才检查 Git 基准。
- Write Scope 覆盖任务生命周期，解决两个任务同时被授予重叠目标。范围比较按 NFC 与大小写折叠保守拒绝，实际授权按精确路径组件复核。父级写入也受在用范围约束。
- 文件锁保护单次临界区，版本戳检查从读取到批准再到执行之间的变化。不同实例不共用读版本。受管既有文件需要先读，新建要防止竞争。
- 受管可写任务要求可信内置套件、父级明确自动批准模式、角色工具与工作区授权均满足。写权限不限制同根可读范围。

**中断点**　整批申请失败不能先启动一部分。外部写入可能早于错误返回，取消须等待在途写工作退出。普通目录没有事务回滚。见 [test_no_git、test_atomic_overlap、test_unscoped_read_cannot_refresh_parent、test_cancel_during_write](../tests/test_workspaces.py)。

## 12　两份同一行修改怎样集成

读 [scenario、run_case](../examples/workspaces.py) → [WorkspaceManager.finalize](../src/agent_harness/workspaces/manager.py) → [git.finish、validate](../src/agent_harness/workspaces/git.py) → [IntegrationManager.integrate、apply](../src/agent_harness/workspaces/integration.py) → [Execution.integrate](../src/agent_harness/orchestration/runner.py)。

```mermaid
sequenceDiagram
  participant W as Execution
  participant D as 开发角色
  participant I as IntegrationManager
  participant G as 独立 Git 工作树
  participant S as SubagentManager
  W->>S: 验证角色与写入授权，登记任务
  S->>D: 同一基准，两个独立 Worktree Run
  D-->>S: east 与 west 两份 ChangeSet
  S-->>W: 按声明顺序取回结果
  W->>I: 按声明顺序集成
  I->>G: 第一项成功，第二项出现未合并路径
  G-->>I: 中止当前挑选，保留第一项 HEAD
  I-->>W: ConflictReport
  W->>S: 引用 west 原产物，申请一次返工
  S->>D: 以保留的 HEAD 新建任务
  D-->>S: 新提交
  S-->>W: 返回替换结果，编排器发布 V2
  W->>I: continuation，仅替换项及未尝试尾部
  I->>G: 另建集成树，执行固定测试
  I-->>W: 测试退出 0，随后只读汇总
```

在场景 C 中，`east=17` 和 `west=23` 最终必须同时成立。开发树共用初始基准，源目录有受管写屏障，开发分支与实际差异须匹配。池在挑选前整批占用变更 ID，已尝试项不重放。同一文件在不同分支可以修改。文本冲突由 Git 标记，能合并的逻辑错误要靠测试发现。宿主可以显式允许一次冲突或测试失败返工，仍须为返工和汇总保留额度。

**中断点**　普通 Git 故障不自动归为文本冲突。取消碰上开发提交时，工作线程记录真实 HEAD，已取消任务不能凭该记录继续集成。清理检查根身份、受管分支、HEAD 与脏状态，失败集成可保留供诊断。原始用户分支不被自动合并。见 [test_worktree_e2e、test_verified_changes_and_same_file、test_cancel_while_commit_is_draining](../tests/test_workspaces.py)。

## 13　一次试验如何变成可复算证据

读 [dataset.prepare](../src/evals/dataset.py) → [reliable._execute_plan](../src/evals/reliable.py) → [runner.execute](../src/evals/runner.py) → [Driver.run](../src/evals/drivers.py) → [Collector](../src/evals/collector.py) → [evaluate](../src/evals/evaluators.py) → [metrics](../src/evals/metrics.py) 与 [report](../src/evals/reporting.py)。

```mermaid
sequenceDiagram
  participant P as Plan
  participant R as reliable
  participant E as execute
  participant A as Driver 与 Agent
  participant V as 评分
  P->>R: Trial 与身份
  R->>E: 新 Attempt 和 journal
  E->>A: 隔离夹具、初始快照、用户步骤
  A-->>E: 请求、工具轨迹与终态
  E->>V: Evidence、状态、答案
  V-->>E: 分项 Score
  E-->>R: TrialResult 与用量
  R->>R: finish 提交，按条件重试或生成报告
```

`Trial` 标识题目、配置和重复序号，Attempt 记录一次执行。独立基线 [minimal.run](../src/evals/minimal.py) 仅在指定 study 对照启用，限制在 E1–E3、Direct 和关闭自动压缩。BFCL 子集由 [public.grade](../src/evals/public.py) 接入，官方结果与严格执行证据分列。普通运行可直接走 `runner.run`。可靠路径加运行锁、身份比对、日志和提交记录。提交后的派生文件可从已保存结果重建。

**中断点**　只允许隔离夹具从中断或可重试服务异常重启，最多三次尝试。业务失败正常计分，工具超时不能冒充网络故障。以历史 E1 的 `e1_multi_turn_base_102` 第一次重复为例，第一次传输失败有 6 次 HTTP，第二次成功有 10 次。评分取后者，实际提交次数两次都算。配对分析另要求同题同次且用量完整。见 [正式计划测试](../tests/test_eval_pilot.py)、[可靠执行](../tests/test_eval_formal.py) 与[实验口径](final-validation.md)。

## 14　扩展、技能和审批的交叉点

读 [ExtensionManager](../src/agent_harness/extensions/manager.py) → [ExtensionAPI](../src/agent_harness/extensions/api.py) → [HookDispatcher](../src/agent_harness/hooks.py) → [SkillRuntime](../src/agent_harness/skills/runtime.py) → [ToolExecutor](../src/agent_harness/tools/executor.py)。

```mermaid
sequenceDiagram
  participant H as 宿主
  participant A as Agent
  participant X as HookDispatcher
  participant T as ToolExecutor
  H->>A: 绑定注册结果与受信技能目录
  A->>X: before_run 与 transform
  A->>T: 提交调用和快照
  T->>X: 参数校验后 before_tool_call
  X-->>T: 继续、阻止或要求确认
  T->>H: policy.check，必要时单次审批
  T-->>A: 正式工具结果
  A->>A: 成功提交后激活有效技能
```

`load_factory` 或 `load_file` 装载可信 Python，`bind` 接入现有实例，`dispose` 撤销注册。ExtensionAPI 提供注册入口，ExtensionContext 给回调当前上下文。CLI 与 TUI 共享命令分派和 Agent，SDK 也可直接绑定。Skill 可显式加载，或通过 load_skill 工具结果激活。`verify` 检查指令快照，压缩保护关联批次，结束时清空。压缩前另可通过 guidance 加入摘要指导。

**中断点**　控制 Hook 串行等待，失败和无效投影不能作为成功结果继续使用。强制确认没有用户批准时拒绝，包括没有交互路径的子实例。工具审批约束受管执行，不能约束任意受信 Python 的进程外行为。见 [Hooks](../tests/test_hooks.py)、[Extensions](../tests/test_extensions.py)、[Skills](../tests/test_skills.py)、[子任务权限](../tests/test_workspaces.py) 的 `test_forced_approval_and_external_tool`。
