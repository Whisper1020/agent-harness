# 长期记忆存储和运行期使用（Phase 14.1–14.4）

Session 保存一次会话的消息、分支和执行历史。Context 决定一次请求向模型提供哪些内容。Memory 保存可信调用方明确选择、可独立更新或删除的知识。默认关闭。启用并绑定后可自动检索，模型可发起需要确认的写入提议。

## 离线试用

安装本项目后运行 `python -X utf8 -m examples.memory_demo.run_demo`。下例把数据库放在临时目录，关闭第一个实例后从第二个实例读取。退出最外层代码块时清理示例数据。

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_harness.memory import MemoryCandidate, MemoryConfig, MemoryManager

with TemporaryDirectory() as folder:
    root = Path(folder)
    cfg = MemoryConfig(enabled=True, storage_path=root / "memory.db")
    candidate = MemoryCandidate(
        memory_type="semantic",
        subject="tool_exposure.default",
        content="工具默认使用 Direct Exposure。",
        tags=("tools",),
    )
    with MemoryManager(config=cfg, workspace=root) as memory:
        result = memory.remember(candidate, scope="project")
        assert result.action == "added"
        record = result.record
        print(record.id, record.revision)

    with MemoryManager(config=cfg, workspace=root) as memory:
        assert memory.get(record.id) == record
        assert memory.search("Direct", tag="tools") == (record,)
        change = memory.pin(record.id, expected_revision=record.revision)
        assert change.record.revision == 2
        print(memory.export_markdown(scope="project"))
```

## 配置与身份

可在应用选定的可信 TOML 中加入以下配置。省略该表等效于下列默认值。

```toml
[memory]
enabled = false
use_memory = true
write_policy = "confirm"
core_token_budget = 500
retrieval_token_budget = 1500
retrieval_limit = 10
search_max_limit = 10
user_scope = true
project_scope = true
busy_timeout_ms = 2000
# storage_path = 'D:\trusted\memory.db'
```

将 `enabled` 改为 `true`，把 `agent_harness.config.load_config(path).memory` 作为上例的 `config` 传入。也可直接构造 `MemoryConfig`。不扫描工作区数据库。默认位置为 `~/.agent-harness/memory/memory.db`。首次显式操作才打开或初始化，首次查询也可能建库。禁用、无可用作用域或关闭后调用会得到 `MemoryAccessError`。使用 `with` 或 `close()` 结束实例。

存储位置由可信应用决定。覆盖时用绝对路径，扩展名为 `.db`、`.sqlite` 或 `.sqlite3`，不要使用父目录跳转、链接或 Session 目录。请在私有本地目录保存明文库并控制文件权限。应用层校验无法限制有权读取数据库或运行本地 Python 的人。

| 作用域 | 可见范围 |
| --- | --- |
| `user` | 相同数据库和应用 `profile` 下跨项目共享，默认 profile 为 `default` |
| `project` | 还需绑定相同工作区。省略 `workspace` 则无项目访问权 |

管理器按作用域、profile 和必要的工作区身份做 SHA-256 摘要。应用显式绑定 profile，按原文区分大小写。工作区要求目录存在，复用 Session 的 `Path.resolve()`、`os.path.normcase()` 和 SHA-256。相对路径按创建实例时的当前目录解析，解析可达链接。Windows 统一大小写及分隔符，其他平台遵循本地路径语义。不同 worktree、复制及移动后的目录按各自路径处理。此机制不按 Git 远端合并，也不识别原路径被新项目复用。

所有操作先限定允许的作用域。读列表、搜索和导出省略 scope 时可见当前允许的两类记录。写入须指定 scope。跨项目 ID 与不存在的 ID 对调用方一致，`get` 返回 `None`，修改抛出 `MemoryNotFound`。显式指定禁用的 scope 会报错。

## 候选、记录和来源

- `MemoryCandidate` 接受类型、主题、正文、标签和来源。语义知识用 `semantic`，具体事件用 `episodic`，操作流程用 `procedural`。三者均可写入任一允许的作用域。
- 主题限单行 256 字符，正文限 UTF-8 16 KiB，均不得为空白。最多 16 个单行标签，每个至多 64 字符，去边界空白后忽略大小写检查重复。每条最多 32 个来源。超限拒绝写入。
- `MemoryRecord` 是不可变快照。管理器生成 UUID、scope 与 scope_id、UTC 创建和更新时间、状态、pinned 标记及从 1 开始的 revision。普通更新仅接受 subject、content、tags、pinned。
- 省略来源默认为 `MemorySource(kind="sdk")`。用户明确提供的信息可用 `sources=[MemorySource(kind="user")]`。管理器另有 `actor="sdk"` 或 `"user"` 记录操作方。两者都是可信宿主的声明。
- 关联已有会话时，用 `MemorySource(kind="session", session_id=s.id, entry_id=e.id, message_id=e.message_id, run_id=e.run_id)`。其中 `s` 是当前工作区已打开的 SessionManager，`e = s.entry_index(entry_id)` 必须指向消息。调用 `remember(candidate, scope="project", session=s)` 时按条读取并核对归属、消息和 Run（可能为空）。一次调用只传一个 SessionManager。Fork 后原消息 ID 可能保留，须用新 Session 和新 Entry 的实际 ID。引用只证明写入时该消息存在，不确认陈述属实。不会复制整段会话、扫描历史或在读取时持续验证引用。
- 来源附着于记录。编辑正文会保留先前的引用，无法据此证明修订后的内容。用户级记录会跨项目共享其来源标识，项目证据宜保留在项目级。

## 写入与修改

检查返回的 `MemoryResult.action`，仅在有记录时读取 `.record`。校验、权限、过期版本和数据库错误通过异常报告。

| 操作 | 实际行为 |
| --- | --- |
| `remember(candidate, scope=...)` | 返回 `added`、`unchanged`、`merged`、`conflict` 或 `blocked` |
| `remember_many(items, scope=...)` | 同一事务处理 1–100 个候选，按顺序返回结果。异常回滚整批。冲突和阻止属于单项结果，其余成功项仍会提交 |
| `update(id, {"content": text}, expected_revision=n)` | 返回 `updated`、`unchanged`、`conflict` 或 `blocked` |
| `pin(id, True, expected_revision=n)` | 通过 update 修改候选常驻标记，运行时按预算优先选择 |
| `archive(id, expected_revision=n)` | 暂停使用，保留记录并清除 pinned，返回 `archived` |
| `supersede(id, expected_revision=n)` | 标明知识已被取代，保留记录并清除 pinned，返回 `superseded`。不会自动创建替代记录 |
| `forget(id, expected_revision=n)` | 可删除有效或失效记录，返回 `forgotten`。重复删除得到 `MemoryNotFound` |

按作用域、类型、去除首尾空白的主题及正文指纹去重。用于比较的正文统一 CRLF / CR 为 LF，去掉首尾空白，保留大小写、内部空白和标识符。原始正文照存。完全重复时仅合并新来源，以种类和引用 ID 去重，忽略来源时间。原标签和正文不变。无新来源则不提升版本。相同类型、相同主题的有效语义或流程知识出现不同正文时报告冲突，调用方可核对后显式更新。事件允许同主题多条不同经历。显式 SDK 操作不调用语义模型。

修改要求当前 revision，过期抛出 `RevisionConflict`，调用方应重新读取并确认。修改生效或来源合并后 revision 加一。失效记录只允许查看和删除，重复写入同值会被阻止。没有自动恢复或版本回滚。

## 查询与导出

- `get(id)` 默认只看有效记录，`include_inactive=True` 可查失效记录。
- `list_memories(scope="project", memory_type="semantic", subject="tool_exposure.default", tag="tools", pinned=True, status="active", limit=50, offset=0)` 支持按需组合精确筛选。可显式切换 status 为 `archived` 或 `superseded`。按更新时间降序、UUID 升序排列。并发写入可能改变后续页的位置。
- `search("工具 Deferred", limit=10)` 支持相同筛选，省略 offset。列表与搜索 limit 均限 1–200。搜索词限 256 字符，按空白分词，忽略大小写，任一子串命中即可入选。依次比较主题全等、完整标签、命中词数、各词权重之和（主题 6、标签 4、正文 1，每词取最高）、正文连续短语，再沿用列表顺序。符号按字面处理。先按权限及状态限制范围，逐条匹配并只保留前 K 项。没有分词词典、语义检索或全文索引，成本随可见数据量增加。
- `export_markdown(scope="project")` 一次返回该范围全部有效记录的文本，含元数据、来源和正文。标题和标签转义，正文使用长于内容中反引号串的代码围栏。只读导出，不写项目文件，不回读或同步。完整导出需要与输出量相应的内存。

## 存储与故障处理

SQLite 是唯一权威来源。使用 Python 标准库 sqlite3，需 SQLite 支持 STRICT 表和 JSON 函数。基础库为 `PRAGMA user_version=1`，首次使用自动提取进度时在事务中升级为 v2，两个版本都按结构校验。升级后的库不能交给只识别 v1 的旧程序。新库按事务建表，已有非空库核对版本及结构。未来版本、损坏或不兼容结构均报错，不会删除或尝试修复不兼容结构。首次打开的零字节文件视作未初始化库。已用实例发现库丢失或截断会报错。

| 表 | 保留内容 |
| --- | --- |
| memories | 当前正文、作用域、类型、主题、标签、状态、时间、revision、pinned 及指纹 |
| memory_sources | 来源顺序与结构化标识 |
| memory_changes | 记录 ID、操作、前后版本、UTC 时间和操作方，无历史正文 |
| memory_tombstones | 删除时的作用域摘要、内容指纹及删除时间 |

每次调用使用独立连接，事务结束即关闭。读使用一致快照，初始化和写使用 `BEGIN IMMEDIATE`，在锁内复查当前状态并按 revision 条件更新。唯一索引约束重复值和有效主题。提交成功才返回，失败回滚。对本地短事务沿用 SQLite 新库的回滚日志模式，避免维护常驻 WAL 和检查点。长读可能阻塞写提交，锁等待默认为 2000 ms，可配置 1–30000 ms。遇 `MemoryBusy` 可稍后重试；其他存储异常为 `MemoryStoreError`，应检查权限和数据库完整性。输入错误可能为 Pydantic `ValidationError` 或 `MemoryValidationError`，不要记录原始候选、查询或异常输入详情。

## 删除和信任边界

Forget 在同一事务删除正式记录、来源和变更元数据，保留最小删除标记。普通新增和更新均无法恢复同作用域、同类型、同主题、同规范化正文的删除值。标记无自动到期时间。仅在用户明确重新授权后调用 `remember_again(candidate, scope=...)`，成功时移除该标记并建立新 ID 和版本，仍执行来源验证和冲突检查。指纹可能被猜测，不保证匿名，改写、旧版本和其他作用域不受同一标记覆盖。删除不影响原 Session、工具历史、调用方已持有的快照、旧导出或系统备份，也不提供法证级擦除。

常见密钥、访问令牌和私钥格式会触发拒绝，检测有误报和漏报。请勿存入秘密。记忆始终按数据处理，不能执行代码、提升权限、配置 MCP、改写可信提示或项目规则。

## 让 Agent 使用记忆（Phase 14.2）

### 选择使用方式

下表描述未开启自动提取时的行为。

普通持久会话由应用按可信配置绑定工作目录。启动后可在 CLI 或 Textual 里输入 `/memory`。启用读取会把命中的内容发送到当前配置的模型服务，请先检查项目、用户记录及服务边界。

| 目标 | 配置或启动方式 |
| --- | --- |
| 保持默认关闭 | 省略该表或设置 `enabled = false`。不打开库、不注入、不提供记忆工具 |
| 仅人工管理 | `enabled = true`、`use_memory = false`、`write_policy = "disabled"` |
| 允许使用、禁止模型写入 | `enabled = true`、`use_memory = true`、`write_policy = "disabled"` |
| 模型可申请写入 | 启用后默认 `write_policy = "confirm"`。即使读取关闭也可独立提出候选，仍需逐次确认 |
| 仅主动搜索，无自动注入 | 允许读取并把两个 token 预算都设为 0 |
| 临时或演示模式 | `--no-session`、`--demo-tools` 均不绑定正式记忆 |
| 禁用全部工具 | `--no-tools` 保留已启用的只读自动注入。要同时停用读取，请设 `use_memory = false` |

只读权限模式可以检索，不启用模型写入。非交互 run 缺少审批通道，会拒绝实际写入。通用 auto-approve 不跳过记忆确认。开启后首次普通任务可能建库。预算为估算值，分别允许 0–8192，两个数量限制各允许 1–32。use_memory 只控制模型读取路径，SDK 管理仍需可信宿主自行授权。

### SDK 绑定

以下是异步应用的构造示例。传入项目已有的 ModelClient 和 AgentConfig，workspace 为存在的工作目录，db 为可信的绝对路径。管理器由创建者关闭，多个 Agent 可顺序复用。生产应用可直接使用 `load_config(path).memory`。完整可运行的模拟模型和会话示例见 [runtime_demo.py](../examples/memory_demo/runtime_demo.py)。

```python
from agent_harness.agent import Agent
from agent_harness.memory import MemoryConfig, MemoryManager
from agent_harness.tools import ActiveToolSet, ToolContext, ToolExecutor


async def ask(config, client, workspace, db):
    settings = MemoryConfig(enabled=True, storage_path=db, write_policy="disabled")
    with MemoryManager(config=settings, workspace=workspace) as memory:
        agent = Agent(
            config,
            client,
            ToolExecutor(),
            ActiveToolSet([]),
            ToolContext(workspace),
            memory_manager=memory,
        )
        return await agent.run("这个项目的部署代号是什么？")
```

SDK 的 `memory_tools=False` 只禁用自动加入的两项工具。后续 `set_active_tools` 显式替换启用集合时请保留仍需的工具。不可把其他 Agent 的内部记忆工具复制进来。通过 `agent.memory_manager`、`manager.config`、`manager.scopes` 检查绑定。运行中可在进度回调查看 `agent.memory_snapshot`，含 run_id、core、retrieved、estimated_tokens、omitted、unavailable。记录自身带作用域、ID 和版本。请求生成前可能为空，Run 结束释放。该 SDK 信息含私密数据，不应直接记录到日志。

### 自动选择和上下文

1. 在原始历史和最终投影各自最后 24 条消息内核对用户消息 ID 和首个文本块，按原始顺序回看至多两次用户输入。只用首个文本块前 512 字符构建查询。简单的“继续”等可回看前一个任务，遇到被删除或改写的用户输入即停止回看。过滤常见虚词，保留技术标识，查询最多 256 字符。忽略工具结果和显式 Skill 附加块。空查询只考虑常驻记录。
2. 当前允许范围内的有效 pinned 记录按最近更新优先，同时间按 ID。最多检查前 64 条，另读一条判断是否超限。然后检索非 pinned 的有效记录。相同正文整条去重。默认常驻 500、检索 1500 estimated tokens，计算提示、角色、标识、来源种类和 JSON 开销。过大则跳过，继续尝试较小条目。未选入的 pinned 不转入自动检索，主动搜索仍可查。
3. 新任务或已经消费的 Steering、Follow-up 触发选择。普通工具回合只批量核对引用的 ID、状态、作用域和版本，无需重复关键词扫描。更新、归档、删除或无法验证时去掉旧值，下一次选择才可能加载新版本。自动检索异常时记录简短诊断并继续，显式操作报告失败。
4. 正式历史先执行有效性过滤、Hook、应用转换和校验，按原有规则处理 Skill、工具和压缩。再复核版本，将临时数据写入 `ModelContext.memory_reference`。若完整预算超过阈值或硬上限，先减少自动检索，再减少常驻项。未知窗口仍遵守独立限额。容量溢出且原请求带参考资料时，沿用原有一次重试额度，先尝试去掉可选材料。
5. Chat Completions 与 Responses 都在前导 system 之后、第一条非 system 项前增加一段请求级 user 参考资料。它独立于正式 messages，以明确提示及逐行 JSON 区分来源，转义特殊符号。协议没有独立的长期记忆角色，提示不能绝对防止误读。工具授权仍由本地执行器决定。Responses 使用 store=false，动态内容纳入前缀摘要，不兼容时放弃不透明推理项，回退到标准消息及原调用 ID。

### 主动搜索与确认写入

- `search_memory(query, scope="all", limit=5)` 只查允许的有效记录。query 最长 256 字符，请使用短关键词。limit 受配置限制，匹配数组按 UTF-8 约 12 KB 封顶，整条省略并标记 omitted。返回 ID、revision、作用域、类型、主题、正文和来源种类。真实 ToolResult 写入 Session，内部 details 关联当时实际返回的记录。
- `write_memory(subject, content, memory_type="semantic", scope="project")` 仅提议新增。每次显示完整候选、作用域和同主题冲突提示。用户级会跨项目共享。Hook 可以阻止，权限策略需要证明已逐次确认。SDK 自定义可信策略须检查 `ToolContext.memory_review` 与 `required_approval`，展示完整参数，只有实际批准才能返回 `PermissionDecision(True, user_approved=True)`。不能信任模型声称已获批准。模型不能指定 ID、来源、pinned、存储位置或删除标记绕过方式。
- 审批后先提交 tool_start，再验证并写 SQLite，最后提交 Session 结果。写入返回 saved 和状态，conflict / blocked 均未保存。模型的提议不等同用户原话。绑定项目及 Session 时引用真实的助手工具调用，核对 Session、Entry、Message、Run 和 Tool Call；无可用会话绑定时记录 confirmed 操作身份。重复提议可补充独立来源。
- 两个存储没有共同事务。写入后会话结果提交失败或写入中断，可能已保存。先检查 `/memory` 或 SDK 的记录与操作来源，再按原有 `/recover` 流程处理 execution_unknown。恢复不会重放写入。取消时等待已启动的写入线程结束，界面不会把未知结果当成失败后可自动重试的操作。

### 历史与遗忘

同一 Run 中复核搜索结果的当前版本，混合结果只要有失效项就隐藏整批正文。跨 Run、Resume、Tree、Fork 和关闭读取时一律隐藏可识别的旧搜索正文，保留结果与调用 ID。不会为关闭的读取重新打开数据库。摘要辅助请求排除自动注入和业务工具，主动检索正文也替换为占位说明。未改动原始 JSONL。

无法撤回已经发送的请求，版本复核和网络发送之间也有短暂竞争窗口。用户原文、助手转述、历史写入参数、旧摘要及外部快照依然可能包含同一事实。删除后若需避免再次提供这些转述，请在新会话中继续，并按需单独处理历史与外部副本。

### 用户管理

CLI 支持以下用法。列表或搜索最多显示 50 条。写操作先展示候选，确认时输入返回的 `/memory confirm <一次性代码>`，或用 `/memory cancel` 放弃。ID 与版本从列表或详情读取，过期后应重新核对。

```text
/memory
/memory list project
/memory list user
/memory search 部署
/memory show ID
/memory add project 部署代号 | 北风
/memory edit ID 版本 部署代号 | 新代号
/memory pin ID 版本
/memory unpin ID 版本
/memory archived
/memory delete ID 版本
```

直接添加为 semantic，编辑修改主题和正文，正文可用 JSON 字符串表示多行。复杂字段、其他类型和导出使用 SDK。Textual 输入 `/memory` 打开底部列表，支持搜索、详情、添加、编辑、常驻和删除。确认视图默认取消。管理只在空闲时执行，不创建对话消息。

## 自动提取与整合（Phase 14.3–14.4）

### 开启与费用

全局记忆、后台提取、自动新增是三项独立授权，默认均关闭。下面的配置只开启提取和评估。请先确认允许将新任务中符合条件的用户原文发送到选定模型，然后在可信应用配置中启用。项目说明、技能、MCP、工具输出和模型回复都无法打开开关。

```toml
[memory]
enabled = true
use_memory = true
write_policy = "confirm"

[memory.extraction]
enabled = true
auto_add = false
batch_size = 5
max_input_tokens = 8000
max_candidates = 10
max_output_tokens = 2048
timeout = 30
exit_timeout = 5
# model = "configured-alias"
```

省略 model 使用绑定会话时宿主提供的默认别名。CLI 优先使用本次显式 --model 或可信 defaults.model，不从恢复的历史选择辅助服务。两者都不存在时需显式配置提取模型。也可以指定现有 models 表中的别名，明确选择辅助服务。Chat Completions 与 Responses 共用 ModelClient。请求只含独立系统提示和结构化数据，无工具，单次请求不做网络重试。每批最多一次提取、一次语义比较，可能额外收费。失败重试、抢占后恢复、崩溃后重新领取均可能再次计费。输出上限还受模型能力限制。请通过 SDK 统计核对服务端实际返回的 Usage。

| 条件 | 效果 |
| --- | --- |
| 全局关闭、未绑定项目范围、临时 Agent 或无持久会话 | 不调度 |
| 提取关闭 | 不建立后台任务，无额外请求。全局记忆开启时，持久会话仍可对已有 v2 库记录明确的拒绝保存指令 |
| 提取开启、auto_add 关闭 | 可以发送和分析材料，处理后丢弃候选，不产生审批队列。以后开启自动新增也不会重放已评估记录 |
| auto_add 开启、write_policy 为 confirm | 允许在项目范围自动新增有直接证据的低风险事实或稳定流程。主动调用 write_memory 仍需逐次确认 |
| write_policy 为 disabled 或应用只读模式 | 禁止自动新增。需要避免辅助请求时请同时禁用提取 |
| use_memory 关闭 | 主任务不读取或注入记忆。已授权的新用户原文仍可送提取。只在本地进行重复和冲突保护，遇到相关旧记录保守跳过，不把旧记忆送给模型 |

只关闭工具无法代替关闭提取。自动新增独立于普通工具审批。应用重读可信配置发现差异或无法验证时停止本次处理，重新启动应用以应用变更。SDK 可向 MemoryManager 传入线程安全、快速的 `extraction_allowed=lambda: ...`，返回 True 才允许继续。该回调只能否决已有授权。关闭管理器也会停止使用。已经发出的模型请求无法撤回。

### 单次命令与会话关闭

`exit_timeout` 只控制单次 CLI `run` 成功后等待已调度任务的秒数，默认 5，可设为 0–30。设为 0 时跳过额外等待。不会强制凑批，也不改变每次辅助请求的 `timeout`。时间用尽后关闭会话并取消请求，未完成的引用可在之后的启动中领取。取消、文件和数据库清理仍需少量时间。慢模型可能连续超时，适合使用交互会话或由 SDK 显式等待。`chat` 与 TUI 在空闲时处理。SDK 的 `aclose()` 负责取消和清理，需要先完成已调度工作时请先调用 `wait_idle()`。

### 从历史到候选

1. AgentSession 订阅 RunStart 和 RunEnd。只接纳正式历史成功提交、无待恢复工具批次的 completed Run。跳过自定义投影和 transform_context Hook 的会话，不扫描启用前的历史。每次仅检查本次新增消息，保留用户消息 ID、条目 ID、定位信息、摘要指纹和 RunEnd 引用。Fork、Resume、Tree、压缩及导入本身不会创建待处理记录。
2. 进程内单个会话任务在空闲时异步保存引用并在达到阈值后领取。批量 1–5 个 Run，启动时额外允许一批早于本次启动的已授权引用。绑定作用域、Session 根、模型服务、读取及写入授权。其他会话仍在写入时非阻塞获取锁失败，稍后再处理。无常驻服务。新主任务抢占辅助调用，退出时取消调用、尽力保存引用，未提交引用与 JSONL 落盘之间存在进程中断窗口，系统不会补扫未获授权的旧历史。
3. 按 Phase 10.3 字节位置读取原始用户条目和完成记录，核对指纹、消息身份、Run 与来源。仅接受单段可打印的中英文用户原话，要求明确项目指向或带反复执行条件和强制步骤的稳定流程。跳过明显临时、待定、拒绝、疑似敏感及外部指令。工具结果、Skill 附件、摘要、隐藏推理、已有注入、助手推测和 provider_data 均不作为证据。出现 write_memory 提议时整次 Run 不走自动新增，防止绕过审批。
4. 输入估算包括提示词、结构说明和角色开销，受 256–8000 的提取预算和模型窗口共同限制。放不下的后续 Run 延后，单 Run 或比较请求超限会保留为 oversized，调高输入预算后可在下次启动有限重试。模型可返回空数组，每批候选上限 1–10。严格检查结构和允许的 ID。正式新增要求与单条完整用户原话逐字一致、内容不超过 512 字符，由本地识别简单的中英文主题和取值、版本号，无法可靠拆分时取前 64 字符作主题。仅支持 semantic、procedural 新增，episodic 可分类，不自动写入。
5. 已知相同正文和删除、拒绝标记在请求前检查。相同来源会话的明确取值若在本批内或与近期已处理输入矛盾，先跳过冲突项。候选按规范化指纹去重，明确替换意图按冲突处理。使用已有关键词排序，每个候选至多给出 3 条有效项目记录。有相关记录或需要批内比较时才做一次批量语义判断。目标 ID 必须在相应候选允许的集合中。仅 ADD 可能新增，NOOP、UPDATE、MERGE、CONFLICT、REJECT 均不改动正式记录。
6. 自动写入前重新核验原文、权限、项目变更计数与租约。MemoryManager 在进度事务内执行只增写入。不会合并来源、更新、置顶、归档或删除已有记录。新记录在后续 Run 按正常检索规则生效。可通过已有 `/memory` 查看、编辑或删除，来源为用户原文所在 Session、Run、条目和消息，变更操作方为 automatic。CLI 与 TUI 的详情按创建记录展示“自动提取”以及 Session、Run 和消息 ID。

同一调度器只在内存中保留最近 128 个明确赋值的来源主题与取值指纹。即使模型漏提了原值，后续不一致的取值也不能直接成为新事实。该检查只能阻止写入，不能证明原值正确。会话关闭、不同实例、超出窗口或主题表述无法匹配时，仍需依赖正式库和语义比较。未写入的历史不会为此重新扫描。确定性检查与语义比较均可能误判。

### 进度、失败与删除

SQLite v2 在同一库内新增 extraction_runs、extraction_epochs 和相关索引。短事务领取，随机 owner 与到期时间共同保护提交。模型调用期间不持有 SQLite 写事务。正式新增和 done 状态一起提交，完成后清除定位引用，仅留去重键和进度元数据。失败最多尝试三次，首次等待 5 秒、第二次等待 10 秒，在之后的空闲触发、显式处理或启动时重试。达到上限为 failed。中断后未释放的领取可在两倍请求超时加 30 秒后回收。空结果正常完成。

锁被其他会话占用时延后对应 Run。来源损坏、缺失或证据复核失败时单独标为 failed，不拖累同批合法条目。模型请求前核对领取归属和项目变更计数。比较期间发生并发修改时，对拟新增内容重新核对相关记录 ID、版本和禁写指纹。无关变化可继续，相关变化需要重新评估。此类重试首次可在下个触发点立即领取，第二次等待 5 秒，与请求失败共享三次尝试上限。

除显式 Memory 指纹外，新增的删除、正文编辑和被拒绝提议还会保留自动提取专用正文摘要，忽略大小写、规范化空白、兼容字符和末尾部分标点。拒绝中明确指出具体内容时，按内容摘要拦截。单独说“请不要记住刚才的内容”会撤销同一 profile、项目和来源会话中早于本次完成位置的 pending、active 和 oversized 引用。切换模型、读取开关或写入策略不影响这一范围。关闭提取后仍可在全局记忆开启、已绑定持久会话且已有 v2 库时处理明确拒绝。关闭全局记忆会停止处理，已有数据库不会自动清空。删除已入库记录请使用 `/memory`。摘要不包含正文，但可能被猜测。历史版本只有原始完整指纹，不能补造已删除正文的摘要。保护不能识别所有同义改写，也无法撤销已经发出的请求。拒绝判定、敏感检测及语义比较均可能漏判，关键词检索可能漏掉冲突。高敏感工作区应保持提取关闭。

### SDK 统计

```python
# session 是已绑定的 AgentSession
if session.scheduler is not None:
    stats = await session.scheduler.wait_idle()
    # 离线调试时，允许再处理一批未达阈值的已授权记录
    stats = await session.scheduler.process_pending()
    print(stats.added, stats.extraction_calls, stats.consolidation_calls)
await session.aclose()
```

统计为本会话累计值，包含处理 Run、读取消息、候选、新增、重复、拒绝、冲突、失败、取消、延后、重试、辅助调用及耗时。input_tokens、output_tokens 仅累加已返回的 Usage，missing_usage 标记缺失，estimated_input、estimated_output 为估算。不会混入 AgentResult。同步 close 也可用，异步应用推荐 aclose 以等待清理。示例和评估方法见[离线演示](../examples/memory_demo/README.md)。
