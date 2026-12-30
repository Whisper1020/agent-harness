# 架构说明

## Phase 19.5 的受控写入

```mermaid
flowchart TD
    APP[可信应用 / SDK] --> WF[WorkflowRunner 协作编排]
    APP --> SM[SubagentManager 并发调度]
    WF --> SM
    SM --> RT[Agent Runtime 单个 Agent 执行]
    RT --> T[ToolExecutor 与文件工具]
    SM -->|按需分配和释放| WM[WorkspaceManager 工作区与写入资源]
    WM -->|工作目录和授权| T
    WM --> R[共享只读或受控写入 · 无需 Git]
    WM -->|显式选择| G[Git Worktree 与 ChangeSet]
    WF -->|可选集成| IM[IntegrationManager]
    G --> IM
    IM -->|独立分支与测试结果| WF
```

宿主为 Agent 注入 [WorkspaceManager](../src/agent_harness/workspaces/manager.py)。[SubagentManager](../src/agent_harness/subagents/manager.py) 申请并持有授权，仍负责队列、并发、取消和计量。子实例按根目录重建内置工具。普通工具批次仍串行，涉及工作区的模型委派批次先登记，在所有委派结果提交后一起调度。SDK 的 spawn_many 在入队前整批检查。默认只读路径保持独立。

[WorkflowRunner](../src/agent_harness/orchestration/runner.py) 将实际 Workspace 和 ChangeSet 身份绑定到 Artifact。受信任的 [IntegrationManager](../src/agent_harness/workspaces/integration.py) 在独立工作树按声明顺序集成并执行固定测试。冲突或测试失败可以触发一次有预算的反馈。详见[路径、版本及清理边界](workspaces.md)。

## Phase 19 的协作边界

[WorkflowRunner](../src/agent_harness/orchestration/runner.py) 在应用层获取一次 `Agent.delegation()` 独占批次。固定步骤或[模型建议](../src/agent_harness/orchestration/dynamic.py)经过预算与授权检查后才提交给同一个 FIFO。每次派发仍由 Phase 18 工厂创建独立 Agent，使用原来的上下文管理、工具检查和模型协议。编排器不发起父推理。

[SharedState](../src/agent_harness/orchestration/state.py) 由编排器单点写入。子实例只能看到序列化输入。编排器通过 SubagentEvent 更新当前批次的任务身份与状态，再按声明顺序从 wait_all 取回结果。普通产物校验来源、完整性与大小，模型决策另验角色、引用、路由和预算。被拒绝的建议留有决策诊断，不会作为交接或反馈发布。退出批次后从 TaskTree 生成最终快照。详见[投影、交接及取消](orchestration.md)和[验收](phase19.md)。

## Phase 18 的父子运行边界

[Agent.run](../src/agent_harness/agent/agent.py) 按可信策略为每次父运行建立一个 [SubagentManager](../src/agent_harness/subagents/manager.py)。普通工具批次保持串行。委派工具先登记 ID，工具结果提交到原始历史后才排队。工厂从父级有效绑定和只读授权的交集中选择工具，每个子实例使用同一 Runtime 和独立 RunExposure。结束时先停止调度，等待全部子任务退出，将子任务统计合并到独立的 AgentResult.tree，最后发布父 RunEnd。AgentResult.usage 只计算当前实例的主请求和摘要。

消息只进入各自历史。父会话保存委派工具结果，单独的诊断文件不提供执行权限。请求与 HTTP 回调按 asyncio 上下文计量，子任务以身份封装的事件转发状态。详见[配置、取消与计量](subagents.md)及[实测结果](phase18.md)。

## Phase 17 的两条请求路径

- 工具注册与激活 → RunExposure → 当前可用的 Deferred 元数据 → SearchIndex → 可靠提交搜索结果 → 下一轮 advance → RequestSnapshot → 原执行器和审批。缓存不跨 Run，索引只返回元数据。
- 正式请求投影 → ContextUsage → plan_cut 生成 CompactionPlan → 过滤材料复核 → 可选摘要 → 保护指令与容量检查 → 持久化并安装新投影。CompactionEnd 附带无正文的规划诊断。摘要计量继续走原请求作用域。跳过不占用溢出恢复额度。

参见[算法与实验](phase17.md)。Phase 16 正式入口仍强制原源码指纹，当前版本可运行 Dev 和离线核查。

## 项目定位与当前实现

agent-harness 面向多种 Agent 应用，参考 Pi、Claude Code、Codex 和 Nanobot 的设计思想。已实现统一消息协议、模型交互层、工具执行系统、Agent Runtime 和实例级事件与交互控制。默认测试均可离线完成。

## 离线评测（Phase 16.1）

独立包 [src/evals](../src/evals/) 作为 SDK 使用者，核心包不导入评测模块。prepare 展开任务、策略与重复编号。每个 Trial 独占临时工作区、Session 与可选项目记忆，场景驱动器只收到用户步骤和运行依赖。模拟模型在 ModelClient 的流式接口返回事件，主循环、审批、工具发现、上下文管理、持久化与记忆调度仍走已有实现。

Collector 区分正式工具请求、调度、处理器进入与工具结果。它按请求汇总用量，并用 Runtime 与记忆统计复核。评分器在场景结束后才组合答案、状态、轨迹和参考信息。跨试验统计依赖结构化结果，离线重建不启动 Agent。详见[评测架构与使用](evaluation.md)。

### 评测集适配（Phase 16.2–16.2.1）

[suites.py](../src/evals/suites.py) 绑定冻结数据和注册环境。公开题目在 bfcl、catalog 和 public 中按固定上游 ID 解析，原始交互与正式业务工具只提供给场景，标准调用只提供给评分器与独立审计。用户轮映射为同一 Session 的多个 Run。官方 checker 在独立环境回放，评分时使用完整原始调用批次。工具发现和上下文实验保持相同源题与分组。

[evidence.py](../src/evals/evidence.py) 用独立实例复核真正进入处理器的调用、原始输出和逐轮状态指纹。官方业务投影、严格任务结果和缺分覆盖率独立计算。发现诊断只用同一 Run 的下一次主请求确认激活。工具目录由两组共享的 Trial 种子打乱，参考位置仅供离线核查。

[controlled.py](../src/evals/controlled.py) 提供中途压缩和跨会话流程两个本地环境。前者按不同 Run 检查开启、读取、提交，后者检查切换会话和各次工具调用的先后关系。模拟模型只从当前可见输入选动作。Collector 记录嵌套阶段耗时，TrialResult 保留原总耗时，旧报告可以独立重建。

project 和 fault 分别提供项目生命周期和故障注入。受控事件发生在工具审批、持久化、流终态等明确节点。观测、故障触发和最终判定分开。freeze 和 audit 核对参考、目录、划分、输入及策略指纹。详见[评测集设计](evaluation-suites.md)。

### 同条件对照和恢复（Phase 16.3.1）

[可靠执行入口](../src/evals/reliable.py) 按计划依次调用 runner.execute，每次重新建立环境。进程锁保护单目录，Attempt 日志与原子提交记录独立，离线投影从每项首个有效结果或最后一个无效结果重建。CLI 真实模式默认启用，旧单次模式保留给历史脚本和离线测试。认证、模型与 Test 边界通过统一入口检查。

[Minimal Loop](../src/evals/minimal.py) 替代实验驱动中的决策循环，保留同一 OpenAI SDK 传输、工具实现、记录结构和评分器。直接输入用户步骤与可用工具，不接触参考轨迹。Basic 和增强组继续使用原 Runtime。详见[实施报告](phase16.3.1.md)。

### 冻结 Test（Phase 16.4）

[benchmark.py](../src/evals/benchmark.py) 在创建客户端前重建并比对全计划，再对唯一的组目录加锁。正式实验继续复用可靠执行器。每次尝试的独立日志、原子提交和最终轨迹可以离线核对。跨组配对按题号与重复编号，E5 故障注入独立计分。见[基线结果](phase16.4.md)。

### 真实模型评测（Phase 16.3）

[LiveClient](../src/evals/live.py) 继承 ModelClient，转发原有请求与 HTTP 计数回调，记录每个响应的允许字段。模型与凭据边界限定为 Sol 和官方 Responses。Agent、工具环境、用户轮驱动、压缩和记忆调度直接复用 SDK。业务评分与缺参空轮诊断分开。真实与模拟的运行记录不能混合重建。

[analysis](../src/evals/analysis.py) 从落盘轨迹核对分阶段计量，并按任务和重复序号生成配对差值。[正式计划生成器](../src/evals/formal.py) 只读 Test 输入和配置并生成指纹，不发起模型请求。首轮和网络复测保留独立目录，见[使用说明](evaluation-live.md)。

## 长期记忆（Phase 14.1–14.4）

可信应用通过 MemoryManager 显式提交 MemoryCandidate。管理器按 profile 和工作区绑定访问范围，校验来源和内容，在 SQLite 事务内检查重复、冲突及版本，提交后交付不可变 MemoryRecord。SQLite 是唯一权威数据源。关键词检索在授权范围内排序，Markdown 是单向导出视图。

Session 和 Memory 共享工作区身份算法。MemoryManager 由可信宿主绑定，Agent 按 Run 选取有效常驻与相关记录，按请求批量复核版本。在常规历史投影、Hook、Skill、压缩和工具选择后，按剩余输入预算设置 ModelContext.memory_reference。三种协议都在适配器内投影临时参考资料，回放时将其纳入前缀摘要。

search_memory 和 write_memory 经过已有执行器。搜索结果保留本地版本引用，摘要和跨 Run 投影隐藏其正文。写入必须经单次批准，SQLite 提交和 Session 结果提交彼此独立。默认关闭。详见[长期记忆](memory.md)。

启用自动提取后，AgentSession 通过 RunStart / RunEnd 管理一个 MemoryScheduler。参考 [Pi 的生命周期事件](https://github.com/earendil-works/pi/blob/main/packages/agent/src/agent-loop.ts)和 [Codex 的限量领取与两阶段处理](https://github.com/openai/codex/blob/main/codex-rs/memories/README.md)，在同一 SQLite 中记录轻量引用。MemoryExtractor 从索引按需加载已授权消息，以无工具的 ModelClient 请求生成候选。MemoryConsolidator 先做确定性校验，必要时再批量比较相关记忆。MemoryManager 在同一事务内完成受控新增与进度提交。主循环、工具执行器、原始 JSONL 和 AgentResult 的协议不变。

Phase 14.4 将检索用的用户输入与最终请求中的可见文本核对。自动提取按授权分区领取任务，按原始来源处理撤回。调度器用有限的会话内指纹拦截前后不一致的明确取值，整合器对正式记录核对主题、候选目标和版本。证据损坏按 Run 隔离。单次 CLI 在主任务成功后为已调度工作提供有限等待时间，SDK 仍由宿主控制关闭时机。

## 通用工具发现与请求边界（Phase 13.3–13.4）

ToolRegistry 注册定义和处理函数，ActiveToolSet 表达配置启用范围。Agent 在每个 Run 上建立 RunExposure，按策略和实时来源状态生成候选。上下文转换、技能筛选、整体预算检查后，正式请求建立不可变声明和允许调用的执行映射。适配器在发出请求前用最终函数列表进一步收窄映射。Agent Loop 仅将该请求允许的集合交给原有 ToolExecutor，继续检查 Hook、权限、来源和可靠提交。

search_tools 是本地函数工具。处理函数仅产生受控申请，搜索结果可靠提交后预留配额，进入下一 Turn 时复核应用。状态跨普通压缩保留，Run 结束释放。没有新增会话格式、工具注册表、交互命令或前端控件。参见[工具发现](tool-discovery.md)。

强制工具要求在正式请求时生效。维护期间允许暂时缺失目标，但不改写 Agent 的请求选项。若必需函数不在正式请求中或适配器丢失强制选项，请求在发送前失败。服务名或来源作为检索范围，不单独给功能匹配加分。

## MCP 接入（Phase 13.1–13.4）

Manager 为每个服务复用一个 Client。catalog 统一分页，capabilities 保存元数据并生成限长文本，access 把模型资源调用交给原有 ToolExecutor，把用户主动请求交给 Builtins 和 ApprovalBroker。Prompt 不注册为技能。用户确认的正文随 UserMessage 进入预算与历史。CLI 和 TUI 共享 cli/mcp.py 的请求，TUI 只管理选择、参数、预览和编辑。

绑定 Agent 后，维护操作与运行、恢复及会话切换互斥。刷新构造临时目录，检查注册冲突和上下文预算，同步替换 ActiveToolSet，保留本地工具对象。连接对象、目录版本及通知序号共同隔离迟到事件。通知只撤销目录有效性，手动刷新才更新定义。

发布时从当前绑定分离本地工具，识别 SDK 对单个工具的暴露覆盖和选择子集，在新连接的有效绑定上重新应用限制。资源调用无法确认结果时中止当前批次，沿用原有恢复机制区分执行状态未知与尚未执行的调用。

应用的 launch_selected 先完成内置、技能和扩展组装，再用可信配置创建 MCPManager。每个 Connection 在单独任务中持有官方 SDK Client 和 Transport。目录分页、过滤与 Tool.from_schema 适配全部通过后才发布 ToolRegistry。权限切换从已注册工具重建 ActiveToolSet。模型请求构造时通过可用性投影排除已断开的来源，当前批次快照保持不变。

ToolExecutor 继续按参数、Hook、Permission、可靠开始记录、Handler 的顺序执行。外部工具声明审批来源和可用性。ToolUncertainError 触发通用 execution_unknown 中断，可靠结果缺失时必须确认后补齐历史。连接不属于 Session，应用退出时在前端任务和会话关闭后释放。协议与权限边界见 [MCP](mcp.md)。

## 消息协议（已实现）

`agent_harness.core.messages` 使用 Pydantic v2 定义单条消息。四个消息类共享 `BaseMessage` 的字符串 ID 和带时区的时间戳，默认值分别按实例生成 UUID4 和当前 UTC 时间。所有模型都拒绝额外字段。

| 消息类 | role | content 与附加字段 |
| --- | --- | --- |
| SystemMessage | system | 文本块列表 |
| UserMessage | user | 文本块列表 |
| AssistantMessage | assistant | 有序的文本块与工具调用块，可仅含工具调用，也可包含多个调用。可记录 model、provider、usage 和 stop_reason。 |
| ToolResultMessage | tool | 每次调用对应一条结果消息，包含文本块列表、tool_call_id、tool_name 和 is_error（默认 false）。 |

`Message` 按 `role` 判别消息子类，`AssistantContent` 按 `type` 判别内容块。模块提供共享的 `message_adapter`。使用 `validate_python` 校验字典，使用 `dump_json` 输出 JSON 字节，再用 `validate_json` 恢复具体消息与内容块。往返保留消息 ID、时间戳及内容块顺序。

`TextBlock` 保存文本。`ToolCallBlock` 保存调用 ID、工具名、已解析的 JSON 对象 `arguments` 及可选的 `raw_arguments`。`{}` 表示成功解析的空对象；解析失败时显式传入 `arguments=None` 并提供原始字符串，包括实际收到的空字符串。Provider Adapter 负责解析厂商参数并优先保留厂商调用 ID，工具系统负责校验具体工具的参数 Schema。

`Usage` 分别记录输入和输出 Token 数，允许非负整数或表示未知的 `None`。`stop_reason` 默认为 `unknown`，其余取值为 `stop`、`tool_calls`、`length` 和 `content_filter`。厂商停止原因的映射属于 Provider Adapter，网络异常与调用失败由模型层报告，Runtime 保存结束原因并传播取消。

调用方先组装完整的内容块和工具参数，再构造消息。构造成功后按只读快照使用，包括其中的内容列表、嵌套字典和列表。需要调整内容时，用更新后的数据重新构造并校验消息。只读是调用方约定，Python 容器本身仍可变。

工具参数中各层级的浮点数都必须是有限值。Python 输入和 JSON 输入遵循同一规则，包括拒绝解析后溢出为无穷大的 JSON 数值。Token 计数使用严格整数校验，布尔值、数字字符串和浮点数都会触发校验错误。

## 模型交互层（已实现）

### 请求兼容性与计数

ModelClient.preflight 复用通用额度和工具规则，并核对供应商、模型及协议。已知模型的 max_output_tokens 限制显式输出额度，已知 context_window 必须为输入留有空间。没有工具定义时不能设置 tool_choice。工具能力检查也覆盖历史工具调用和结果。官方 GPT-6.2 Sol 的工具交互要求 Responses，当前 Responses 适配不接受其 temperature 参数。

应用配置、切换工具与模型、恢复会话和开始 Run 前先检查可确定的条件。默认历史转换可以直接检查工具历史，自定义转换在请求构造后再检查实际投影。静态拒绝通过 ModelCompatibilityError 报告，兼容既有 ModelProtocolError 捕获。运行中的兼容性拒绝返回 configuration_error 和可操作提示，非法模型响应仍归 protocol_error。已提交的消息不回滚。旧程序读取带新增停止原因的日志时需升级。

每次进入模型客户端时增加 model_attempt_count。内置适配器在调用 SDK 的 create 前通知当前异步上下文，每次逻辑调用最多增加一次 model_call_count。认证缺失、请求构造或本地预检失败不会产生虚假的未知 Usage。HTTP 拒绝及提交后中断仍计数，未知 Usage 沿用原有规则。统计不能说明 HTTP 请求一定到达供应商，也不能推断计费。未提供提交通知的自定义客户端以调用入口计数。

应用读取 TOML，通过模型别名选择 `ModelConfig`。模型记录实际请求 ID 和可选能力，容量未知用 `None` 表示。Provider 表描述连接地址、认证变量名和 API 协议，同一服务可以配置多组连接。ModelClient 按协议选择适配器，目前实现 `openai-completions`、`openai-responses` 与 `anthropic-messages`。

`ModelContext` 包含本轮消息历史与工具定义。`core.tool_types.ToolDefinition` 描述名称、用途及对象参数 Schema，可以包含嵌套属性。LLM 层只生成工具请求。应用拥有历史，发送前由适配器检查工具 ID 唯一性、结果名称及邻接关系，所有挂起的调用均须有且仅有一个结果。

`ModelClient.stream()` 解析所选连接的凭证、检查能力与请求额度，然后转发适配器事件。`complete()` 消费同一条流并取出最终消息。调用的依赖方向为应用 → ModelClient → 协议适配器 → 异步 SDK，各层共享 core 消息。配置加载和认证均在显式入口执行。

一次模型生成依次产生开始、增量和完成事件。开始与完成共用消息 ID。文本连续分片合并为一块，工具分片按厂商索引关联；内部块索引按首次出现顺序分配。工具事件提供累计 ID、累计名称及本次参数分片。收到结束原因后继续接收 Usage，流结束时才解析完整参数对象。缺失结束原因会报错，缺失 Usage 保持未知。`length`、`content_filter` 和 `unknown` 需要上层处理。未来的 AgentEvent 面向整次 Agent 运行。

Chat Completions 分别传输文本与工具列表。发送历史时文本按原序直接拼接，工具调用之间也保持顺序，但两个字段无法保留任意文本与工具块的交错次序。工具错误结果以文本前缀标记。内部时间戳、Usage 等元数据留在本地。支持单候选、文本、function 调用与显式 reasoning_content 分片。其他已知推理格式、音频或旧式 function_call 增量会报协议错误。各厂商未声明的扩展字段需要单独验证。

原有兼容性开关包括连接级 `stream_usage`、模型级 `disable_thinking`（发送 `enable_thinking=false`）和 `output_token_field`（选择 `max_tokens` 或 `max_completion_tokens`）。可选采样参数默认省略。显式输出额度超过已知模型上限会报错。当前没有通用参数透传。

每次调用单独打开 SDK 客户端和响应流。SDK 网络超时默认为 120 秒、最大重试次数为 2，可分别通过 `timeout` 和 `max_retries` 覆盖；超时指网络 I/O，整次生成可由调用方控制。中途断流不会重放。认证缺失、请求失败、消费中断和协议不匹配分别报告 CredentialError、ModelRequestError、ModelStreamError 和 ModelProtocolError。原生 asyncio 取消向上传播。提前退出时使用 `contextlib.aclosing`，单独从 async for 中 break 不能保证立即释放连接。

凭证只用于明确配置的目标服务。远程连接要求 HTTPS，本地回环服务可用 HTTP；地址不得包含用户信息、查询参数或片段。HTTP 客户端关闭自动重定向与环境代理，适配器拒绝环境注入的 SDK 自定义请求头。示例地址与模型能力需用真实服务另行验证。配置与示例命令见[使用指南](usage.md#首次配置)。

## 工具系统（已实现）

工具包与 LLM 包独立依赖 core。应用把启用工具的 `ToolDefinition` 交给模型，把返回的 `ToolCallBlock` 交给执行器。运行时 `Tool` 组合声明、校验器和异步 Handler，另存运行时注入参数名。对外读取声明时从内部快照生成独立副本。

| 创建入口 | 声明和校验 | 原始函数收到的数据 |
| --- | --- | --- |
| `Tool.from_schema()` | 在创建时检查 Draft 2020-12 对象 Schema，使用固定的本地引用注册表。执行时检查必填项、额外属性和约束，再验证关键字绑定。Schema 的 default 仅为注解。 | 按关键字展开已校验字典 |
| `Tool.from_model()` | 同一个 Pydantic 类生成 Schema 并按 JSON 输入语义校验。显式模型保留开发者的校验配置。 | 完整模型实例，保留嵌套类型及默认值 |
| `@tool` | 读取可信函数签名、注解、Field 描述和默认值，通过 create_model 生成 ToolArgs 子类。默认严格校验、拒绝额外字段并验证默认值。 | 按字段属性展开，保留 Enum 和嵌套模型 |

构建时按类型识别一个可通过关键字传递的 `ToolContext` 参数，从模型输入中排除。执行时注入调用方提供的上下文。普通的 `context: str` 仍是模型参数。上下文只含 cwd，建议传绝对路径。它不能隔离文件访问，也不会改变进程工作目录。

注册表提供 register、unregister、get、contains、list_names、list_tools 和 select。启用快照保留所选顺序，通过 get、contains、list_names、get_definitions 查询。空快照不启用工具。注销或重新注册仅影响之后创建的快照。

单次执行按以下顺序进行：确认启用 → 检查参数已解析并拒绝注入字段 → 工具专属校验 → 可选异步权限检查 → 注入上下文、调用 Handler → 规范化结果。权限策略接收本次调用与已校验参数的隔离副本，可返回 `PermissionDecision(False)` 阻止执行。策略内部异常或非法决策会中止调用。启用只规定可见工具范围；使用无策略的 `ToolExecutor()` 时，调用方须把范围限定在可信本地工具与受控测试中。接入有副作用的工具须配置明确授权。可运行的允许与拒绝示例见 [执行器测试](../tests/test_tool_executor.py)。

字符串直接成为文本块，其余 JSON 值编码为文本，None 编码为 null。已构造的 ToolResult 保留 content、details 与 is_error。转换为 ToolResultMessage 时复制内容块、沿用原调用 ID 与工具名称，details 留在应用层。未启用、参数错误、拒绝授权和工具业务异常返回带稳定 error_code 的失败结果。工具定义、运行时组件和返回值契约错误走异常路径。

异步函数直接等待，同步函数用 asyncio.to_thread 执行。可选 timeout 仅限制等待 Handler 的时间。执行器截止时间到达时抛出 ToolTimeoutError；工具自身抛出的 TimeoutError 属于业务失败。原生取消可以触发异步工具的 finally 清理。已启动的同步线程在等待者超时或取消后仍可能继续，外部副作用无法自动撤销。系统不会自动重试。Runtime 在工具层之上组织串行循环；内置工具复用这一入口；并行调度和系统级隔离属于未来规划。

Phase 3 和 Phase 4 已用 OpenAI 官方接口分别验证文本生成、手动乘法，以及 ToolExecutor 执行乘法并回传结果的两轮交互。

## Agent Runtime（已实现）

应用向 Agent 注入 ModelClient、ToolExecutor、ActiveToolSet 和 ToolContext。Agent 持有跨 Run 状态，公开提供运行、取消和中断恢复入口。内部函数 `_agent_loop` 组织单次 Run 的推理和工具调度，可直接注入运行记录与进度回调进行单元测试。AgentState 是活动路径的进程内快照。

**取消的生效边界。** 没有排队输入时，正常回复写入历史后，MessageCommitted 和 TurnEnd 回调中直接调用 `agent.cancel()` 仍返回 False。如果监听者在接收窗口关闭前成功追加输入，该回复成为中间回复，Run 恢复可取消状态。此时取消等待 `agent.run()` 的调用方任务，调用方仍收到 CancelledError，RunEnd 与 last_result 均记录完成。工具调用批次写入历史后仍接受取消，缺失的工具结果通过 Agent 的恢复入口补齐。

首次取消触发内部任务清理。重复取消等待方或再次调用 `agent.cancel()` 时，Agent 会继续等待流和工具的异步清理结束，再释放运行状态并发送一次 RunEnd。清理期间新 Run 仍会收到 AgentBusyError。进度回调必须是普通同步函数或同步可调用对象，协程函数、生成器函数和异步生成器函数（含对应的 `__call__`）在 Run 启动前被拒绝。

`agent.state` 返回完整的隔离快照。只需判断运行或恢复状态时可直接读 `agent.is_running`、`agent.requires_recovery`；`agent.interrupted_batch` 提供不可变的恢复记录。`agent.status` 提供当前轮次、历史和队列计数、恢复标志、最近一次运行的停止原因与 Token 用量，供 CLI 的 `/status` 使用。读取摘要不会复制消息正文、草稿或工具输出。

`is_running` 表示 Agent 仍被本次运行占用，取消后的清理期也可能为真。只读属性 `agent.can_accept_input` 和 `agent.can_cancel` 分别复用入队与取消的判断条件，无需复制状态。手动维护操作可以取消，期间不接收追加输入。终止原因已确定、任务正在取消或已经结束时，`steer()` 和 `follow_up()` 会拒绝输入。`cancel()` 只有在本次请求成功发起取消时才返回 `True`；最终回复已经提交、结束原因已经确定或取消已在进行时会返回 `False`。调用方应以操作自身的结果判断本次请求是否被接受。运行结束后若 `requires_recovery` 为真，须先处理待恢复工具批次才能启动下一次运行。

**历史与上下文。** AgentState 与本次 Run 的 AgentContext 共享当前有效消息列表。系统提示只保存为列表开头的 SystemMessage。每一 Turn 都从有效历史的隔离副本重新构建 ModelContext：先异步执行 transform_context，再同步执行 convert_to_llm，校验标准消息及工具结果的关联后，加入本次启用快照的工具定义。默认转换去除 CustomAgentMessage，从 AgentToolResultMessage 提取原始 ToolResultMessage；包装层的 details 只留在应用侧。自定义转换器须明确选择要发送的内容。

**配置与状态。** AgentConfig 保存 model、request_options、max_turns（默认 20）和 tool_timeout。配置和请求选项在 Run 内固定。AgentState 对外提供深拷贝，包含 messages、current_run_id、turn_index、streaming_message、interrupted_batch 和 last_result。Agent 在首次 await 之前占用运行状态；同一事件循环内并发 run 立即被拒绝。空闲时可 set_config、set_model、set_active_tools、set_system_prompt。reset 保留系统提示和配置，待恢复时拒绝清空。此对象仅支持在单一事件循环内驱动。

**推理与提交。** Agent 提交本轮用户输入；Loop 每 Turn 消费一次 ModelClient.stream()。只在完整流关闭后使用唯一的 StreamDoneEvent，校验其消息 ID、内容块索引和停止原因。stop 且无工具调用时提交当前任务的回复，然后检查待处理输入。tool_calls 且含调用时先检查整批名称与 ID，包括历史 ID 冲突，再提交 AssistantMessage。length、content_filter、unknown 均结束 Run，响应不进入正式历史；矛盾的 stop 或 tool_calls 进入 protocol_error。

**调度与结束。** 逐项等待 ToolExecutor，每个 ToolResult 包装并提交后才开始下一项；普通参数、权限与业务失败作为真实错误结果回传。跨批次依赖通过模型读取上一轮结果产生。最后一轮若生成合法调用，整批处理后返回 max_turns。轮数只约束推理次数；同一响应可以含多个工具。completed 表示模型按协议给出最终回复，业务答案仍需按任务验证。

**进度。** 同步监听者接收 RunStart、MessageCommitted、TurnStart、ModelProgress、ToolCallStart、ToolCallEnd、TurnEnd 和 RunEnd。ModelProgress 直接包装 LLM 事件。流式草稿按 content_index 追加文本或原始参数，工具名称与 ID 使用累计值；最终消息采用模型层提交的完整对象。Runtime 先更新状态，再向回调发送隔离快照。普通回调异常记录固定诊断，RunEnd 可读到已释放运行占用的状态。

**统计与错误。** AgentResult 保存 run_id、stop_reason、仅本次提交的 new_messages、正常结束时的 final_message、turn_count、model_call_count、tool_call_count、usage、error_message 和 interrupted_batch。工具计数在交给 Executor 时增加，包含其拒绝的调用。已完整接收但因停止原因被拒绝的回复仍计 Usage；每一个 Token 字段单独累计，任一请求的该字段未知则总数未知。没有获得任何有效用量时返回 None。已识别的上下文、模型、协议和工具截止时间错误返回对应结果。意外内部错误及原生取消保存 last_result 后继续向调用者传播。

**中断与恢复。** cancel() 请求取消本次内部任务；取消等待并关闭流，已提交消息保留。模型请求使用 RequestOptions.timeout，单个工具的截止时间使用 tool_timeout。执行器通过 on_handler_start 标记 Handler 启动。参数校验、权限预检和审批等待阶段中断时，当前调用及同批剩余调用均记为 not_executed。Handler 启动后若没有已提交结果，当前调用记为 execution_unknown。普通 Run 与 reset 在待恢复时被拒绝。先核实外部操作状态，再调用 recover_interrupted_run(acknowledge_uncertain_execution=True)；若只有尚未提交执行的调用则无需该确认。恢复时先核对原始消息、调用和已有结果，校验整批待补结果后，逐条提交模型可见的错误消息。如果提交途中再次退出，重开日志后只补尚缺的部分，见 [恢复期间再次中断的测试](../tests/test_session.py)。恢复不会重跑工具、请求模型或改变旧 AgentResult。同步线程仍可能继续，历史恢复只保证消息关联完整。

## 事件与交互控制（已实现）

`AgentEvent` 复用八种既有事件，`AgentProgress` 是相同联合类型的兼容别名。Agent 和 Loop 在生命周期边界发出事件。Agent 更新状态后冻结本次监听者名单，先通知本次 Run 的 `on_progress`，随后按注册顺序通知持久订阅者。每个入口收到独立深拷贝。同一函数注册两次会接收两次，各自的取消订阅函数可重复调用，只解除对应注册。分发中的订阅变更从下一事件起生效。订阅归 Agent 实例所有，跨 Run 和 reset 保留。

监听者在同一事件循环内同步执行，耗时监听会阻塞推理与工具调度。普通异常仅记录固定诊断，原生取消继续传播。监听者返回值没有控制语义。CLI/TUI 可通过 `subscribe` 展示流式事件，通过 `steer`、`follow_up` 和 `cancel` 控制运行。扩展通过 ExtensionAPI.on_event 复用观察接口，需要改变工具权限或上下文时仍走对应的策略或转换入口。

Agent 为每次 Run 建立两条 FIFO 队列。入队返回 UserMessage ID，正式提交沿用同一 ID。RunStart 中收到的 Steering 可进入第一次模型请求。之后每个安全边界先检查取消，再选择队列并写入首条消息，这两步之间连续执行。首条提交前已收到的 Steering 全部按 FIFO 优先处理。提交回调中新到的输入留到下次边界，同一批消息逐条提交期间仍可取消。Steering 会等当前工具批次全部执行完毕。当前任务自然结束且没有 Steering 时，只提交最早的一条 Follow-up。后续推理共享原 run_id、计数、Usage 和轮数预算。

接收窗口开放时，MessageCommitted 与 TurnEnd 监听者均可在正常回复后追加输入。最后一轮若已执行完整工具批次，或正常回复提交后已有排队输入，会在 TurnEnd 之前确定 max_turns。若正常回复发出 TurnEnd 时仍无排队输入，监听者还可追加任务，Loop 在分发结束后决定 completed 或 max_turns。错误、超时或轮数耗尽一经确定，接收窗口随即关闭。清理及终止通知期间调用 cancel() 返回 False，RunEnd 和 last_result 保留首次确定的结束原因。

运行期间，同一事件上先入队再成功取消，已接收的消息保留在结果中。交换监听者注册顺序时，成功取消后的入队请求当场被拒绝。每个成功返回的消息 ID 在本次 new_messages、pending_steering 和 pending_follow_up 三处合计恰好出现一次。

`AgentState.pending_steering` 和 `pending_follow_up` 展示当前队列快照。同名 AgentResult 字段保存结束时各队列尚未提交的消息。已提交只表示写入正式历史，后续模型请求仍可能失败。取消后可通过 last_result 读取未处理输入，调用方决定是否重新提交。工具批次的显式恢复独立进行。所有控制接口仅支持同一事件循环，队列只保存在进程内。

## 终端应用（已实现）

命令入口位于 `agent_harness.cli.main`。argparse 负责解析运行模式和临时配置；启动层使用已有配置加载器、凭据解析器、ModelClient、ToolRegistry、ToolExecutor 和 ToolContext 创建 Agent。CLI 通过公开接口观察和控制运行。默认接入工作目录内置工具和 Ask 权限策略，乘法演示通过显式选项启用。

单次模式在当前事件循环内等待一次 Run，退出时解除事件订阅。交互模式使用 prompt_toolkit 的非全屏 PromptSession。Controller 在创建任务时即占用运行位置，收集任务结果与异常。输入循环在推理和工具等待期间继续工作，按照占用状态将普通文本路由到 run 或 steer，将显式的 /follow 路由到 follow_up。Core 决定是否接受输入。退出、EOF 或异常收尾时，Controller 请求取消、等待任务退出并解除订阅。

终端在 prompt_toolkit 确认输入的同步回调中完成路由，保留原有的输入验证与历史记录。即使旧 Run 在输入循环恢复前结束，被旧 Run 拒绝的文本也只回填到下一次编辑框。关闭控制器时，即使写取消提示失败，也会先等待运行任务退出，再解除订阅。

Renderer 监听运行、消息、工具和权限事件。交互草稿最多缓存最近 600 个字符，显示时将换行折叠为空格，根据终端列宽截取可见尾部。窗口不足三行时优先显示编辑框。正式提交后撤去草稿，并将完整消息写入终端历史。单次流式模式按轮记录已写入 stdout 的文本，在消息提交时与正式文本核对。工具展示调用标识、结果摘要或中断状态，结束统计来自 AgentResult。终端控制字符在输出前替换；工具内部 details 和底层异常堆栈不进入默认显示。输入区由 prompt_toolkit 管理，历史行经 patch_stdout 协调输出。

已在 Windows PowerShell 伪终端实测中文输入输出、草稿增量刷新、运行中保留输入行、Esc 和 Ctrl+C 取消、后续 Run 及正常退出。测试通过终端注入 Unicode 字符，实体键盘的中文输入法候选窗及不同 Windows Terminal 版本仍待人工验证。chat 需要交互终端；脚本和输出重定向使用 run。

## Textual 界面（Phase 12.1–12.2 已实现）

`chat --tui` 通过原 CLI 的 launch_selected 和 serve 复用已组装的 Agent、工具、扩展及会话。Textual 8.2.8 作为可选依赖，仅从新入口加载。原 CLI 与全屏界面分别负责终端输入和渲染，均调用同一个运行协议。核心包、工具、会话和扩展不导入界面模块。

`commands` 维护内置命令、参数、扩展保留名和输入解析，合并当前绑定的扩展命令。`cli.dispatch.Dispatch` 统一检查可用性，调用既有 Agent、AgentSession、ExtensionManager 和工具策略。原 CLI 负责逐行交互，TUI 负责菜单和渲染。运行创建、取消、输入调度和终端退出由各自前端协调，命令结果不参与模型消息历史。

`tui.pane.BottomPane` 使用选择器、输入快照和版本号管理临时交互。审批优先，结束后恢复输入焦点。路径查询沿用 Workspace 的受保护路径规则，技能选择使用 Agent.skill_options 返回的元数据，均不加载正文。SessionManager.listing 在后台按块查找名称和时间，不构造历史消息。分支视图按父子索引分页，打开时定位当前安全节点或最近安全祖先。导航传完整 ID，只有 AgentSession 可以切换绑定路径。重选当前会话或当前安全节点不会重建界面。成功后重新投影活动历史。运行中输入按真实消息 ID 对照提交和未处理记录。

`tui.adapter` 在当前事件循环订阅单次运行的同步观察事件，合并相邻增量并交给异步消费方。`tui.app` 根据 MessageCommitted 将临时 Markdown 转成正式展示，按调用 ID 匹配工具结果，并在 RunEnd 对账。会话恢复只从活动路径索引加载最近 60 条消息。审批复用权限策略已生成的请求，审批概览固定在底部，完整参数与差异保留在滚动区。每项请求独立创建确认控件，消费回调后无法再次使用，跨请求过滤鼠标连击。最终决定由 ApprovalBroker 校验，Esc 和退出走 Agent.cancel。TUI 的忙碌状态负责避免重入，运行控制提示读取 Agent 的实时能力，队列数量来自 agent.status。详细边界与测试步骤见 [TUI 说明](tui.md)。

## 内置工具与权限

CLI 为当前工作目录构造 `Builtins`，将同一组工具的启用快照提供给模型和执行器。执行顺序为参数校验 → 权限策略 → Handler → ToolResult → 工具结果消息。权限策略从可信的 ToolContext 取得工作目录。只读模式仅向模型公布 read，策略也拒绝修改及命令。Ask 模式对每项外部写操作单独请求批准，非交互式调用直接拒绝。Auto-approve 在当前用户权限下执行，仍经过路径和参数检查。

| 工具 | 输入 | 结果与限制 |
| --- | --- | --- |
| read | path，offset 从 1 开始，limit 默认 2000 | UTF-8 文本带行号。每次最多 2000 行、50 KiB，包含提示行。超长单行返回标记，可从下一行继续 |
| write | path，content | 创建或完整覆盖文件，父目录必须存在。返回操作、文件名及字节数，details 可含差异 |
| edit | path，old_text，new_text | 在已有文件中精确替换唯一匹配，空匹配、缺失或重复均失败。返回变更摘要 |
| powershell 或 bash | command，timeout 默认 60 秒，上限 120 秒 | 合并 stdout/stderr，返回尾部输出、退出码、耗时和截断状态。非零退出码产生错误结果 |

文件修改上限 1 MiB。修改已有 UTF-8 文件时保留 BOM 和换行风格，拒绝二进制和混合换行。审批展示目标、操作、参数和差异；较大文件以完整参数供检查，审批文本超过 50 KiB 时拒绝。执行前重新检查路径和文件快照，使用同目录临时文件，覆盖通过原子替换完成，新建通过硬链接发布以避免覆盖竞争创建的文件。失败时清理临时文件。

受保护名称按目标的完整路径逐级检查，包括工作目录本身和所有祖先。在受保护目录内部启动时，普通文件名同样受限。文件工具检查绝对路径归属、父目录穿越、符号链接、Windows 重解析点和多重硬链接。Agent Home、当前配置文件、配套 .env、常见凭据文件及 .git 等位置受保护。工作目录应由用户控制；并发恶意替换目录仍有竞争窗口，原子替换也不能保证保留所有系统 ACL 和扩展属性。

Windows 选择 PowerShell（优先 pwsh），关闭 profile，以非交互方式运行。进程加入 Job Object 后才放行命令。其他平台使用独立进程组运行 Bash。子进程只继承 PATH、系统目录、临时目录、区域及虚拟环境等允许的变量，并排除配置声明的认证变量。已加载的密钥从工具文本输出中替换。Shell 本身仍可读取用户可访问的磁盘文件、调用其他程序并联网。环境变量筛选和单次审批均不能提供操作系统隔离。

内置 write 和 edit 在工作线程中暂存内容并重新校验目标快照。发布前，工作线程向运行所在的事件循环请求提交许可。事件循环处理许可时若已有取消请求，工作线程放弃发布并删除临时文件。许可发出后进入提交阶段，取消不会撤销已开始的新建或替换。Agent 等待工作线程结束（含临时文件清理）再报告运行结束并接受新 Run，重复取消也遵循此规则。工具超时走同样的收尾流程，慢文件系统可能使收尾超过原截止时间。Handler 已启动时历史沿用保守的 execution_unknown。

Shell 分块读取输出，向 ToolContext.on_output 提交有界增量。Runtime 发送带运行和工具调用标识的 ToolExecutionUpdate，终端逐段展示。高吞吐时增量合并并截取尾部；最终结果独立保留最近 50 KiB、至多 2000 行（含状态行）。超时或取消时终止 Windows Job 或 POSIX 进程组，等待回收。已发生的写入及脱离控制范围的外部任务可能留存。

ApprovalBroker 为每个请求生成一次性 ID，持有等待决定的 Future。PermissionRequested 和 PermissionResolved 供界面观察；订阅事件本身不会批准操作。CLI 按 ID 提交决定，过期、错误或重复 ID 无效。准备审批预览或等待审批时取消均记为未执行，恢复无需确认外部状态。恢复仅修复消息历史。会话层保存正式消息、运行起止和工具执行开始记录；本阶段授权只保存在当前进程。

## Python 扩展（Phase 11.1 已实现）

应用持有一个 ExtensionManager。CLI 启动阶段解析可信配置与显式授权，独立 SDK 也可直接提供工厂。每个同步 setup 只拿到一次性的 ExtensionAPI，注册通过校验后才纳入管理器。绑定时，独立 ToolRegistry 中显式选中的工具和宿主工具合并为 ActiveToolSet，交给 Agent.set_active_tools 完成兼容性检查。实际请求、预算、工具执行和结果提交沿用原有路径。CLI 策略对启用的扩展工具逐项审批，未分类工具默认拒绝。详见[扩展开发说明](extensions.md)。

事件通过 Agent.subscribe 分发。命令由 CLI 在空闲时调度。两者接收当次生成的 ExtensionContext，只记录工作目录、模型及供应商标识、当前工具名。AgentSession 切换历史时维持同一个 Agent，扩展不会重新注册。恢复未完成批次只修复历史，不依赖原扩展仍然存在。会话日志不保存可执行扩展声明。应用退出时先结束运行，再解除绑定和清理资源。

## 控制型 Hook（Phase 11.2 已实现）

每个 Agent 持有一个 HookDispatcher。SDK 注册和 ExtensionManager 绑定共用有序注册表。Hook 基础协议位于 agent_harness.hooks，不加载扩展或访问会话。ExtensionContext 的原有公开导入路径继续可用。Runtime 等待检查完成并解释结果，普通事件继续由 subscribe 同步观察，返回值无控制语义。

运行检查位于 RunStart 和首条用户消息提交之间。工具检查位于参数校验和权限策略之间，原有 ToolExecutor 负责检查人工批准结果。候选消息在应用转换前串行处理。摘要请求先检查基础输入容量，再获取和估算可选指导。各入口复用运行互斥、取消和可靠提交机制，见[控制型 Hook](hooks.md)。

## 目标架构（规划）

下表描述后续阶段的职责边界。具体接口和目录随对应阶段的用例确定。

| 组成 | 职责与依赖关系 |
| --- | --- |
| 消息协议（已实现） | 为后续核心和适配器提供共同的数据格式，依赖方向从消费者指向消息模块。 |
| 模型接口与 Provider Adapter（已实现） | 应用通过 ModelClient 提交消息。适配器负责请求、响应转换和 SDK 调用。后续协议可以添加独立适配器。 |
| 工具系统（已实现） | 通过执行器完成启用检查、参数校验、权限策略与单次执行。应用负责为有副作用的工具配置授权策略。 |
| Agent Runtime 与 Agent Loop（已实现） | 通过模型流和启用工具快照完成多轮推理、串行执行、跨 Run 对话和显式恢复。 |
| 事件系统（已实现） | 将运行进度传给订阅者，使界面可以观察执行过程。 |
| CLI 与内置工具（已实现） | CLI 组装运行依赖并展示事件。执行有副作用的内置工具前，交互式 Ask 模式下 CLI 收集用户决定，调度入口执行权限校验。 |
| 会话与上下文 | 会话管理负责保留与恢复历史，上下文管理从历史中组织本次模型调用所需的消息。 |
| 扩展基础设施（已实现） | 应用层装配可信 Python 扩展，复用工具、事件和运行状态检查。控制型 Hook 与技能已实现。 |

## Phase 6 真实 API 验收记录

使用官方 gpt-4o-mini 和本地乘法工具执行三组独立验收。两个监听者分别记录完整事件，程序同时检查实际送入 ModelClient 的消息 ID、工具输出及最终答案。

| 验收项 | 模型调用 / 工具调用 | 观测结果 |
| --- | --- | --- |
| 事件订阅 | 2 / 1 | 两个监听者各收到相同的 38 个事件，工具返回 84，最终回复包含 84 |
| Steering | 3 / 2 | 首次工具输出 84，下一次请求包含新指令，第二次乘法使用 5，最终结果 420 |
| Follow-up | 4 / 2 | 首次任务回答 84 后提交追加输入，同一 Run 内得到 252，结束时队列为空 |

## Phase 5 真实 API 验收记录

2026-12-10 使用 OpenAI 官方端点，配置模型 gpt-4o-mini，响应模型 gpt-4o-mini-2024-07-18。每次 Run 最多 5 轮，每次请求最多 256 个输出 Token，SDK 重试为 0。下表各 Run 的结束原因均为 completed，每轮只调用一次模型，所有工具结果均按原 ID 与名称核对。复现程序见 [真实 API 验收](../examples/verify_agent_live.py)。

| 案例 | 实际 Turn | 工具执行与最终回复摘要 | Usage（输入 / 输出） |
| --- | ---: | --- | ---: |
| 普通对话 | 1 | 无工具，模型用一句话解释 Python 异步 I/O | 37 / 54 |
| 自主乘法 | 2 | multiply(123, 456) 返回 56088，模型确认 | 184 / 27 |
| 数据依赖 | 3 | get_number() 返回 6753，下一轮 multiply(6753, 7) 返回 47271，模型确认 | 388 / 36 |
| 单响应多调用 | 2 | 一批三个 multiply，依次得到 408、4368、2093，最终回复列出全部结果 | 274 / 103 |
| 跨 Run，第一次 | 2 | multiply(123, 456) 返回 56088，模型确认 | 184 / 27 |
| 同一 Agent，第二次 | 2 | 用户未重述被乘数，multiply(56088, 2) 返回 112176，模型确认 | 299 / 29 |

两个连续 Run 的 ID 不同，结束后累计 9 条正式消息（含初始系统提示），Agent 恢复空闲。本次数据反映所选端点与模型的一次运行；取消、超时、恢复等故障路径使用本地可控测试验证。

## 模型元数据与预算（Phase 15.5）

`llm/catalog.py` 按可信端点、协议和模型 ID 精确匹配。AppConfig 加载、Agent 配置与会话切换、ModelClient 预检复用这套规则。未知连接保留用户声明。目录不读取网络、会话或模型输出，也不修改用户文件。

`agent/management.estimate` 计算硬预算和主动阈值。`llm/estimation.wire_cost` 复用适配器投影检查允许回放的内容与实际工具包装，不提交请求。Run 通过 ContextUsageUpdated 发布估算，空闲 TUI 通过 Agent.preview_context_usage 获取当前视图。被动刷新跳过自定义转换、估算器和待恢复批次。独立摘要别名只改变经过过滤的摘要请求，重新安装摘要前仍以主模型校验。见[预算规则](context-management.md)。

## 三协议与推理数据（Phase 15）

正式请求在收到完整且通过校验的 StreamDoneEvent 时先登记用量，再通知进度监听器。若监听器立即取消，已知用量仍属于本次 Run，回复继续受历史提交边界约束。请求记账通过幂等通知避免重复计数。详见[跨模块及计量回归](phase15-final.md)。

`llm/client.py` 根据可信连接的协议选择一个适配器。能力和预算在选模及实际请求前检查。三种适配器都把最终工具定义交给 `llm/functions.py` 观察，执行权来自 `RequestSnapshot.restrict`。Messages 只允许客户端工具。工具结果按前一个助手消息的调用顺序组合为一条 user 消息，原始消息与调用 ID 保持不变。

`anthropic_messages.py` 在使用时才加载官方异步 SDK。状态机校验 message_start、连续且配对的内容块、累计用量和终态。thinking 和 redacted_thinking 不占可见块索引，签名分片按接收顺序组装。遇到服务端工具、身份冲突、非法 JSON、未知停止原因或断流，适配器不会发出完成事件。正常结束、取消和异常均通过异步上下文关闭流和连接。

`llm/history.py` 用增量前缀摘要绑定实际输入，新记录还校验可见投影与私有项的整体摘要。切换后只从统一历史构造新请求，只有来源、模型、协议、端点和前缀都一致时才可带上私有项。旧版 Responses 记录继续核对可见投影。严格模式下缺少需要的推理项会在本地返回兼容性错误。摘要材料通过 payload 排除 provider_data，记忆提取只使用授权用户证据。

`AgentResult.usage` 维持主请求和摘要的合计，新增 main_usage 与现有 summary_usage 分列。HTTP 请求钩子统计重试，后台提取保留独立统计。参见[字段口径与配置](providers.md)和[验收记录](phase15.md)。

## Responses 协议和本地历史

ModelClient 按 Provider Profile 选择适配器，两个 OpenAI 协议共享 SDK 客户端的认证、超时、重试和关闭逻辑。Responses 每轮从转换后的 ModelContext 构造 input，设置 store=false 并请求 reasoning.encrypted_content。该参数控制服务端响应存储，不能单独保证零数据保留。系统指令按原顺序作为 input 消息发送。每项本地工具通过扁平 function 定义、strict=false 暴露，参数检查和审批仍由现有调度入口负责。

流式文本和工具参数事件仅供进度展示。最终内容和 Usage 以终止事件为准，function_call.call_id 对应 ToolCallBlock.id 及 function_call_output.call_id。达到输出上限或过滤时沿用现有停止原因；连接提前结束、模型失败或未知输出类型进入错误处理。取消时释放 SDK 响应和 HTTP 客户端。推理项和临时增量不会作为终端文本显示。

工具参数和 ProviderMessageData.items 共用嵌套有限数值校验。Python 和 JSON 输入中的 NaN、Infinity、-Infinity 均会被拒绝。消息构造完成后继续按只读快照使用。

Responses 构建请求时用单次请求内的 SHA-256 状态逐项加入规范 JSON，数组左括号和分隔逗号参与计算。比较前缀时复制哈希状态并补右括号，键排序、ASCII 转义和紧凑分隔符与旧摘要一致。最终输入摘要直接沿用本次计算结果。前缀变化仍触发统一消息重建，未引入跨请求缓存。

AssistantMessage.provider_data 随正式消息保存，包含 provider、protocol、model、endpoint、prefix_digest 和有序 JSON items。适配器对实际 input 前缀计算 SHA-256，并核对模型、端点和原始输出投影与当前消息内容的一致性。兼容时直接回放完整输出，保留加密推理项、phase、item ID 和 call_id。删改历史或切换模型后使用统一消息重建，可失去原推理连续性。工具历史校验会拒绝缺失的调用或结果。SessionManager 一并保存 provider_data 并按会话敏感数据管理，旧消息缺少该字段仍可读取。

## 会话层

CLI 通过 AgentSession 协调 SessionManager 和 Agent，可靠提交接口独立于可选事件监听器。脱离会话层使用 Agent 时仍默认只在内存中运行。活动路径、恢复语义和存储边界见[本地会话管理](session-management.md)。

## Phase 10.1 的历史边界

| 概念 | 当前含义与读取入口 |
| --- | --- |
| Full History（完整历史） | 持久化模式的所有分支、原始消息及执行记录，由 SessionManager 和既有 JSONL 管理。 |
| Active History（活动历史） | 当前父链投影出的正式消息，反映该路径上的系统提示。SDK 用 `agent.active_history()` 获取隔离副本；历史节点可通过 `SessionManager.branch(head)` 检查。 |
| Effective History（有效历史） | `agent.state.messages`。常规运行中与活动消息等价，内部可以整体安装经过校验的工作消息列表。 |
| ModelContext（模型上下文） | 从有效历史的隔离副本经 `transform_context`、`convert_to_llm`、工具历史校验并加入当前工具定义，供本轮模型请求使用。 |

每次可靠提交先更新权威历史，再同步更新活动路径长度、工具调用 ID、有效消息和本次 Run 的提交列表，最后发布观察事件。拒绝重复调用 ID 时同时检查当前父链、模型实际见到的调用和本次响应同批调用。Run 结果直接取自本次正式提交，轮数、模型用量和工具统计继续独立累计。中断记录保存正式活动路径上的助手位置和消息 ID；恢复从权威历史校验已提交结果及未完成批次。

独立 SDK Agent 和 `--no-session` 使用内存列表保留当前对话的原始消息，消息按快照使用，读取时隔离。持久化 Agent 使用 SessionManager 读取活动历史；Runtime 的历史索引只保留位置和调用 ID。切换分支或恢复会话时重新从目标路径初始化。原有 `provider_data` 保存在原始助手消息中，Responses Adapter 继续根据实际请求前缀等条件决定回放或重建。

Phase 10.2 在每轮正式推理前引入异步 Context Preparation。Runtime 对经过转换的 ModelContext 估算预算，必要时生成摘要，再按当前分支的原始消息身份选择保留内容。可靠提交压缩记录后同步更新有效历史。普通事件监听器只观察状态。具体配置、故障策略和 SDK 入口见[上下文管理](context-management.md)。

## Phase 10.3 历史存储（已实现）

- `session/storage.py` 管理单写者锁、二进制追加、流式扫描及带校验的定位读取。JSONL 是唯一持久化历史来源。
- `session/index.py` 定义不可变 EntryIndex 和活动路径 BranchIndex。后者保存原始路径和有效路径的索引引用，以及当前模型及压缩节点。常规提交增量更新，切换路径从目标父链重建。活动路径的消息 ID 集合用于交叉校验压缩保留列表。写入前核对已确认的文件长度，写入或后续索引发布失败时冻结会话并要求重新打开。
- `session/manager.py` 校验日志和压缩链，负责读取、分支及逐条 Fork。打开时完整校验所有分支，投影阶段仅按需要读取正文。
- `session/agent_session.py` 在导航前验证模型及目标有效历史，将投影装入 Agent。Runtime 单独保留完整路径的消息总数和调用 ID 集合，压缩后的短列表位置不能代替原始恢复位置。中断恢复可从正式历史的助手消息位置读取尾部。
- Agent Core 不依赖文件格式。普通推理使用 AgentState，当前 Run、最近结果和显式快照仍可持有较大正文。无会话模式继续在内存保留原始历史。详细接口、完整性假设和测量边界见[会话管理](session-management.md)。

## 技能系统（已实现）

应用通过 skills.registry 发现和选择可信技能，Agent 持有 skills.runtime 的目录、专用加载工具和本次运行的轻量引用。自动调用复用 ToolExecutor，显式任务复用用户消息提交。Runtime 在提交成功后激活，Context 按消息标识保护，Session 和 Provider 继续使用原消息格式。详见[技能设计](skills.md)。

### 运行中的技能边界

Agent 按已提交的激活状态投影可加载目录、工具定义和当前指导。所有技能都已加载时，隐藏请求中的加载工具，保留运行时注册和重复调用处理。历史身份头仅在候选副本上转换为参考标记。每个候选请求校验当前任务与活动技能身份，CLI 将已解析的凭据集合共享给注册、加载和模型消息检查。压缩先满足硬保护，再考虑近期保留量。具体规则见[技能说明](skills.md)。
