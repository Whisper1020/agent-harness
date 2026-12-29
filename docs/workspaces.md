# 工作区与并发编辑

如果只需并行阅读，沿用[默认子任务](subagents.md)。需要写入时，先把目标拆成独立的文件或目录。只有确实需要隔离开发、修改同一文件或验证多份提交组合时才选择 Git。

| 模式 | 绑定与授权 | 成果与失败后果 |
| --- | --- | --- |
| 默认或 `readonly` | 共享根目录，不授予写入。不检查 Git | 读取时看到当前文件，不能保证多文件一致快照 |
| `shared` | 共享根目录，互斥的文件或目录授权。不检查 Git | 写入立即生效。失败和取消可能留下部分结果 |
| `worktree` | 干净 Git 仓库，每个任务独立的分支与工作树 | 宿主验证实际改动，提交到受管分支。可在单独工作树集成和测试 |

## 从示例开始

```powershell
python -X utf8 -m examples.workspaces --cases A
python -X utf8 -m examples.workspaces --cases B C
```

离线示例先执行普通只读委派。A 为两个目录写入库存数字，B 开发两个独立函数，C 修改同一个 JSON 行的两个字段，再保留第一项修改并返工第二项。B、C 需要 Git 和系统测试命令解释器。示例只在临时目录工作，退出时包括分支在内的合成仓库一起销毁。仅在明确授权付费时加 `--live`，使用 gpt-6.2-sol 与 OpenAI Responses。查看 `checks`、`developers`、`integrations` 和 `trace.requests`。离线脚本不提供真实 API 用量。

## SDK 接线

[可信配置样例](../examples/workspaces.toml) 由宿主显式读取。CLI/TUI 不读取这份示例。不要让项目文件、模型输出或会话恢复决定工作区权限。下面函数接收宿主已经配置的模型和客户端，root 下需要已有 east 和 west 目录，storage 是宿主专用且与 root 互不包含的目录。

```python
import tomllib
from pathlib import Path
from agent_harness.agent import Agent, AgentConfig
from agent_harness.subagents import SubagentConfig, SubagentPolicy
from agent_harness.tools import ToolContext, ToolExecutor
from agent_harness.tools.builtins import Builtins
from agent_harness.workspaces import WorkspacePolicy, WorkspaceManager


def managed_agent(root, storage, model, client, trusted_config):
    cfg = tomllib.loads(Path(trusted_config).read_text("utf8"))
    dev = SubagentConfig.model_validate(cfg["developer"])
    pool = WorkspaceManager(
        root, WorkspacePolicy.model_validate(cfg["workspaces"]), storage=storage
    )
    files = Builtins(pool.root, mode="auto-approve", file_search=True)
    roles = [dev, SubagentConfig(name="general", prompt="Summarize results.")]
    agent = Agent(
        AgentConfig(model=model),
        client,
        ToolExecutor(files),
        files.registry.select(dev.tools),
        ToolContext(pool.root),
        readonly_tools=(files.registry.get("read"),),
        subagents=SubagentPolicy(enabled=True, roles=roles),
        workspaces=pool,
    )
    return agent, pool


async def publish(agent, pool):
    async with agent.delegation() as batch:
        await batch.spawn_many(
            [
                ("Create east/stock.txt containing 17", "developer", "", "east"),
                ("Create west/stock.txt containing 23", "developer", "", "west"),
            ]
        )
        results = await batch.wait_all()
    return [pool.get(r.workspace_id) for r in results]
```

宿主必须同时授权父工具、角色和命名范围。示例只选择文件工具，没有选择 Shell。父级要求人工审批、Hook 强制审批、只读模式或非标准执行器不能用于无人审批写入。重建子工具时核对父级实际绑定、可用性和工具来源。受管任务只会取得所授权的内置 read、find_files、write、edit，不能通过同名扩展、MCP、Discovery、递归委派或记忆写入扩大授权。文件搜索按名称匹配，最多返回 100 项。写入范围不提供读隔离，角色可读根内未受保护的其他文件。请使用不含私密材料的根目录。

单项用 `await batch.spawn(task, role="developer", workspace="east")`。可用多个小授权表达更窄范围。模型只能选择已授权的名称，不能传绝对根路径、自由路径列表或测试命令。未指定 workspace 时仍按原只读工具交集执行。SDK 的四元组依次为任务、角色、上下文和授权名称。独立的 spawn 调用分别申请范围，多项一起启动应调用 spawn_many。模型同轮申请可写任务时要单独组成委派工具批次，整批成功登记且结果提交后才启动。若后续授权失败，前面已返回的待调度 ID 会被取消，不代表已执行。Workflow 可在 `WorkflowStep` 设置 workspace，`Supervisor(workers=["developer"], workspaces=["east"])` 还需注册 supervisor 角色。模型只能在本次流程允许的子集内提出建议。

## 共享写入的一致性

1. [范围占用](../src/agent_harness/workspaces/locks.py)按路径组件区分精确文件和递归目录，目录和文件父目录必须存在。统一 Unicode NFC 与大小写折叠，在大小写敏感平台也可能保守拒绝。拒绝上跳、驱动器路径、绝对路径、链接、Junction、多硬链接、Git 元数据和常见敏感文件。宿主可增加自定义保护路径。批量检查失败不隐式改成串行或 Git。
2. 同进程多个管理器和内置文件写入共享占用表。父任务写入也要检查冲突。按文件加锁只覆盖受控读取、预审与实际提交，模型等待期间仅保留范围。运行中的工作树还对原目录设置写入屏障。
3. 托管读操作记下设备、文件身份、时间、权限和 SHA-256。已有文件先读再写，新建要求仍不存在。预审和持锁提交双重复核，临时文件同目录落盘，已有文件替换，新建走排他链接。出现 `version_conflict` 应重新读取后决定如何修改。超过 1 MiB 的文件不支持修改。版本属于当前工具实例，子任务的读取不能刷新父任务的版本。
4. `pool.get(id).changes` 记录执行到文件工具的尝试，含路径、身份、操作、时间、版本、结果与失败原因。仅 `confirmed` 和 `writes` 反映已核对写入，允许重复写同一文件。参数或 Hook 提前拒绝可查工具事件。工具失败后模型仍可正常回答，任务完成不证明文件目标正确。应用应检查内容和测试，不能依赖自然语言声明。不会以失败为由回滚已写文件。

## Worktree、集成与返工

```python
from agent_harness.orchestration import Parallel, WorkflowRunner, WorkflowStep


async def integrate_features(agent):
    flow = Parallel(
        workers=[
            WorkflowStep(
                role="developer", workspace="first", task="Implement east(x) = x - 3."
            ),
            WorkflowStep(
                role="developer", workspace="second", task="Implement west(x) = x + 3."
            ),
        ],
        aggregator=WorkflowStep(role="general", task="Summarize the worker reports."),
        integrate=True,
        rework=True,
    )
    return await WorkflowRunner(agent).run(flow, "Update the inventory project")
```

需另用干净仓库和受信任的 check.py。宿主以参数列表调用 Git，关闭交互、全局配置及 hooks，同进程串行修改 Git 元数据。要求仓库顶层目录，拒绝已暂存、未暂存及非忽略的未跟踪修改。不会 stash、切换原分支、复制私有未跟踪文件、合入主分支或推送。基准树中已跟踪的常见凭据文件、符号链接和子模块会被拒绝。每个批次固定 Base，每个开发任务创建 harness/ 加随机 ID 的分支。同一父批次再分派时若源 HEAD 已变化则拒绝。集成结果同时标记原 Base 和集成开始时观察到的 source_head。

[受管提交](../src/agent_harness/workspaces/git.py)校验仓库、工作树、分支、HEAD、实际路径、授权、工具确认摘要和暂存内容，生成 ChangeSet 并保留 diff 指纹。无有效差异时为 `no_change`，不生成空提交。启用集成要求每个开发者都有实际提交。手工使用 SDK 时，将同批次的 ChangeSet 按明确顺序传给 `await IntegrationManager(pool).integrate(changes, parent_run_id=parent_id, workflow_id=workflow_id)`。配置启用且有固定测试命令才允许集成。无效来源在创建工作树前拒绝。

[集成管理器](../src/agent_harness/workspaces/integration.py)在独立分支上按声明顺序 cherry-pick -x。冲突报告记录失败变更、提交、路径和已应用项。文本冲突会中止当前挑选并保留成功前缀，不采用 ours/theirs。正常合并仍须通过测试并检查工作树干净。测试失败视作潜在语义冲突，不能推断根因一定属于最后一项，也不能发现所有语义错误。查看 status、partial、applied、conflict、test、commit 和 reason。CancelledError 继续传播，已经创建的集成任务可从管理器 results 查询。创建前的非法请求可能直接抛出异常。

Parallel 仅在宿主 max_rework=1、流程 rework=True、反馈与轮数预算足够时允许全流程一次返工。文本冲突重派对应开发者，测试失败则尝试最后一项。宿主通过反馈消息提供失败类型及路径，原 Artifact 保留。新工作树基于成功前缀或测试失败时的集成提交，修订后继续应用剩余项并重测。任务额度必须容纳修订和汇总。再次失败或预算不足即停止，检查两次集成记录。只有应用或用户可以决定之后是否采用集成分支。

## 生命周期与边界

- WorkspacePolicy 默认关闭。max_workspaces 默认 6，约束每个管理器在用数量，包含集成工作树。队列和运行仍受 SubagentPolicy 和 WorkflowPolicy 双重限制。固定测试通过现有 shell 执行器运行，工作目录绑定到当前工作区，默认 30 秒，报告只保留输出末尾最多 4096 字符。开发者单独测试还需 grant.run_tests。模型不能增加测试参数。
- 通过 pool.events 或 on_event 跟踪分配、开工、变更、冲突、测试、结束和清理。按 workspace_id 关联 Workflow Artifact 与 TaskTree。模型请求按既有主请求和辅助请求计量，文件记录、Git、测试单列耗时，包含等待且可能重叠，不应累加推算墙钟。
- 取消时停止调度并等待实际执行退出。同步文件和 Git 子进程可能延迟返回，单条 Git 超时 60 秒。共享范围退出后释放，Worktree 默认保留。cleanup_success 仅尝试清理成功任务。也可 `await pool.cleanup(id)`，要求当前进程有身份记录、已结束且分支、目录身份、HEAD 正确，包含未保存或忽略文件时拒绝清理。保留分支以便人工复核，调用方负责后续归档。
- 专用目录内原子替换 JSON 清单。重启后 `pool.leftovers()` 可发现未释放或保留项，可能包含其他活跃进程，需人工核实。磁盘记录不授予删除权限，不恢复推理、不重放写入。清单写入失败会导致任务失败，异常中断仍可能留有未登记资源。长驻应用应按任务管理池和存储的生命周期。
- 文件锁只协调同进程的 Harness 文件工具。外部程序、跨进程改写、任意代码和恶意文件系统竞态不受保证。目录隔离和 Git Worktree 都不提供操作系统级沙箱。仓库、本地 Git 配置、测试脚本和工具链均需可信。运行模型生成的代码可能读取环境、联网或产生其他副作用，建议在独立受限环境中测试。清单含路径与摘要，测试输出也可能敏感，发布前另行脱敏。

## 复核写入与集成结果

范围占用通过大小写折叠和 NFC 规范化保守拒绝可能重叠的路径。实际写入按配置中的路径组件精确匹配，包括大小写与 Unicode 拼写，避免把不同文件误作同一授权。目录内文件名由任务选择。用授权中的原始拼写访问文件。过期版本或未读取的已存在文件报告 `version_conflict`，已有版本正确但 edit 找不到唯一片段时记录 `text_mismatch`。

同一管理器在创建集成工作树前原子登记本批身份。已经尝试的变更即使冲突、失败或结果未知也不会自动重放，未尝试的后续项可随修订继续。若取消与 Git 提交完成同时发生，记录实际提交并保留工作树，取消任务的 ChangeSet 不允许集成。进程重启后不根据磁盘记录继续执行。

建议把受管数据放在工程外的专用目录，例如工程同级的 .agent-workspaces。宿主自选的存储目录应独立设置版本控制排除规则。
