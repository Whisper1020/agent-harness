# Agent & Harness Evaluation Framework

Phase 16.1 提供离线开发评测。可用它检查 Agent 是否真的操作了工具、是否满足约束，以及失败时保留了什么证据。示例任务用于验证框架，不能充当模型能力分数、正式消融结论或简历中的性能收益。实测记录见 [Phase 16.1 验收](phase16.1.md)。

Phase 16.2 新增[五套评测集与复现步骤](evaluation-suites.md)。[Phase 16.2.1](phase16.2.1.md) 扩展了评分证据、计时和三个补充实验。库存示例仍可独立运行。公开任务另有受控工具和脱敏后的逐轮明细，仍由同一 Runner、Collector 和 Metrics 执行。

## 从零运行

在仓库根目录使用 Python 3.12。已有可编辑安装的用户可以从 validate 开始。无需配置密钥。

```powershell
conda activate agent-harness
python -m pip install -e ".[dev]"
python -X utf8 -m evals validate --config examples/eval_demo.json
python -X utf8 -m evals plan --config examples/eval_demo.json
python -X utf8 -m evals run --config examples/eval_demo.json --mock
```

最后一行会输出独立目录。在没有其他评测同时写入时，可按以下方式重建最近一次演示报告。也可以将 `--input` 指向指定的结果目录。

```powershell
$run = Get-ChildItem -Directory eval_results -Filter 'demo-*' |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
python -X utf8 -m evals report --input $run.FullName
Get-Content -Encoding utf8 (Join-Path $run.FullName 'report.md')
```

库存示例要求 `--mock`。仅[受限 Dev 配置](evaluation-live.md)可显式使用 `--live`。正常完成返回 0，包括评分失败的负例。基础设施异常返回 1，参数、配置或报告错误返回 2，取消返回 130。评测通过与否应读逐项结果，不能只看进程退出码。

## 任务和配置

[开发数据](../datasets/development/inventory.jsonl)支持 UTF-8 JSON 数组或 JSONL 每行一条。下面是一条可以单独保存为 JSONL 的任务。

```json
{"case_id":"check_stock","category":"inventory","steps":["查询商品 A 的库存。"],"checks":[{"kind":"answer","id":"answer","expected":10},{"kind":"trace","id":"one_lookup","check":"executed_once","tool":"inventory"}]}
```

- `case_id` 在整个数据集唯一。默认 `source=local`、`split=dev`、`scenario_id=single`、`environment_id=inventory`、`fixture_id=standard`。初始 A 有 10 件，B 有 6 件。seeded 只改变 A，transient 令首次查询失败，denied 拒绝预留。
- `steps` 是唯一传给 Driver 的任务文本。description、checks、expected、来源和评分器注册表不会传给模型或库存工具。用户输入本身可以包含后续需要回忆的事实。最后一个 Run 的最终文本供答案评分。
- `checks` 按 kind 分派。id 在同一任务中唯一，至少一个必选项。额外字段、重复 JSON 键、重复任务、空选择、未注册场景、未知状态字段或评分器均会被拒绝。
- [实验配置](../examples/eval_demo.json)中的 dataset、models_file 以配置所在目录为基准，output_dir 相对启动目录。case_ids、categories 和 split 取交集。seed 与任务 ID、重复编号一起派生环境种子，组间共享。order 为 listed 时依次展开 Case、从 1 开始的 repetition、Profile，为 shuffle 时使用固定种子打乱。
- 任务的可选 budget 只能收紧显式指定的限额。max_turns 对每次 Run 生效，max_requests 和 max_tokens 约束整个 Trial 的模拟提交与合成输入加输出，包含辅助调用。seconds 限制异步初始化、场景和评分区间，退出另有清理时限。同步 Python 回调须自行保证及时返回，协作式超时不能抢占阻塞的本地函数。
- 通过 Phase 15 的模型别名读取 ModelConfig 和 Provider。演示配置选取 [providers.toml](../examples/providers.toml) 中的 sol。协议是目标配置元数据。模拟流没有调用网络适配器、认证服务或真实模型。window 用于收紧上下文容量，模型原有窗口已知时禁止扩大。示例用 4,000 的窗口施加压力，不能用来推测线上窗口大小。

## 执行边界

```mermaid
flowchart TD
    P[prepare 校验并展开计划] --> R[run 串行 Trial]
    R --> E[独立工作区与环境快照]
    E --> D[Driver 只接收用户步骤与运行配置]
    D --> A[AgentSession 与 Agent.run]
    A --> C[MockClient 流式模型事件]
    A --> T[ToolExecutor 与 ApprovalBroker]
    A --> S[Session 与可选项目记忆]
    C --> O[Collector]
    T --> O
    S --> O
    A --> O
    O --> G[Evaluator 结合最终回答和状态评分]
    P -->|规则与参考答案| G
    G --> J[清理并持久化 TrialResult]
    J --> M[Metrics 与报告]
```

| 场景 | Run 和 Session 边界 |
| --- | --- |
| single / fault | 单步。故障由 fixture 注入，审批仍走正常事件与 broker |
| multi | 同一个 AgentSession 顺序执行多步，每步一次 Run |
| resume | 每步关闭旧会话并按相同 Session ID 重开，恢复已提交历史 |
| cross | 每步创建新的 Agent 和独立 Session，保留本次 Trial 的环境，只在双重授权下共享项目记忆 |

每个 Trial 都重建临时目录、库存、代理、审批器、会话目录和可选 SQLite 库。所有组使用同一工具实现与权限策略。临时目录仅提供状态隔离，没有 OS 级沙箱。内置环境只注册 inventory、reserve 和由运行时按需提供的 search_tools。工具只能访问闭包中的库存状态，不能读文件或执行 Shell。禁止用不可信 Python 插件或真实私人数据运行示例。

### Profile 与生效条件

Baseline 默认 Direct，关闭自动压缩、读取和提取。Full 在示例中使用 Deferred 和自动压缩。只有 `allow_memory=true` 的任务才能按 Profile 开启读取或提取。自动新增另需 auto_add，关闭显式记忆工具和用户级作用域。模拟提取的 batch_size 为 1，每步成功后等待 scheduler.wait_idle，受 Trial 总时限约束。跨 Trial 不复用数据库。下面给出可替换 profiles 的独立策略示例。

```json
[
  {"name":"direct"},
  {"name":"deferred","exposure":"deferred","tool_budget":{"max_deferred_tools_per_run":4}},
  {"name":"compact","compression":true},
  {"name":"read_only","read_memory":true,"retrieval_tokens":800},
  {"name":"full_without_compression","exposure":"deferred","read_memory":true,"extract_memory":true,"auto_add":true}
]
```

只读策略从空库启动时不会凭空获得跨会话事实。应根据研究问题选择任务和对照组。检验配置生效时同时看 manifest.effective 和实际轨迹。只打开开关不能证明发生过压缩、注入或发现。Baseline 超过容量时保留失败，不自动开启压缩。

### 轨迹与评分

- 轨迹按文件归属 Trial，用 session、run、turn、call_id 和 request 关联。工具请求来自已提交的 AssistantMessage，batch 对应同一条正式消息。dispatches 表示收到 ToolCallStart，executions 表示校验与审批之后实际进入处理器。记录准入、审批、白名单参数、结果状态、耗时、搜索命中数及待激活名称。下一次请求的 tools 表明实际暴露情况。模型草稿和原始工具输出不落盘。
- state 检查 available、reserved、other、writes 或 memories，类型和值都须匹配。answer 默认精确文本，可选 normalize 合并空白并 casefold。数值按十进制绝对误差不超过 tolerance，拒绝非有限值。
- trace 支持 never_executed、executed_once、approved、denied、same_turn、recovered、injected、compressed、discovered。same_turn 要求一条正式消息内恰有 count 个不同 ID，默认 2，指定 tool 时这些调用必须同名。它验证模型发出的调用，执行事实另看 handler。recovered 检查同一 Run 同一工具出错后成功，discovered 检查搜索安排激活并在同一 Run 后续 Turn 实际执行。
- 只有 Run 正常完成、环境清理成功且必选项全过才算严格成功。可选项独立保留。未要求调用路径的任务允许不同执行顺序。一次暂时性工具错误可以由 Agent 在场景内恢复。Runner 不重跑失败 Trial，on_error=stop 在基础设施异常后停止。
- 无法完成初始化、运行系统异常、观察失败、评分器抛错和清理失败按 infrastructure 保存。任务约束或答案不符、预算用尽和运行超时保留在有效分母。取消记录后中止计划。已提交请求即使任务失败也保留。

### SDK 扩展

```python
import asyncio
from pathlib import Path
from evals.dataset import prepare
from evals.runner import run
from evals.reporting import report

plan = prepare(Path("examples/eval_demo.json"))
folder = asyncio.run(run(plan))
stats = report(
    folder,
    extensions={
        "fault": lambda rows: {"recovered": sum(r.counts["recoveries"] for r in rows)}
    },
)
```

外部评分使用 `prepare(path, external={"official": grade})`，对应规则为 `{"kind":"external","id":"score","evaluator_id":"official"}`。任务还要填写 benchmark 的 name、version、original_id、mode（official 或 extended）。可信回调 grade 接收 Benchmark 和 Evidence 副本，可用版本与原 ID 关联本地原始任务，返回严格布尔判定、原始数值得分和仅含数字或布尔值的明细字典。数据集不能指定动态导入路径。mode 由数据提供者声明，框架没有认证官方等价性。自定义分类汇总函数只接受该类别 TrialResult，重建时需再次提供。示例没有外部基准或模型裁判。

## 结果与指标

每次启动新建 `eval_results/<experiment_id>-<随机后缀>/`。manifest.json 保存版本、Git HEAD 和 dirty、数据与配置 SHA-256、模型元数据、实际配置和顺序。experiment.json 省略输入和输出路径，复跑需保留原数据与示例配置。results.jsonl 每次清理后追加一行并 flush 和 fsync，逐项轨迹在 traces/。metrics.json、summary.csv 和 report.md 可只用 manifest 与 results 重算。报告拒绝重复、不在计划内或配置不匹配的试验。突然断电时正在写入的行仍可能损坏，报告会报错，单次模式不支持恢复。真实 CLI 和显式 `--reliable` 模式采用[独立的尝试记录和断点恢复](phase16.3.1.md)，使用 `status` 和 `--resume`，见[操作指南](evaluation-live.md)。

| 指标 | 定义 |
| --- | --- |
| planned / executed / valid | 计划总数、已写结果行数、success + failed + budget + timeout。另列 interrupted、infrastructure、unstarted |
| success_rate / plan_success / plan_completion | 严格成功数除以有效数、严格成功数除以计划数、已执行数除以计划数。分母为零时未定义 |
| partial | 有效试验中必选项有通过也有失败的数量，不增加成功数 |
| repeats | 按任务与策略保留成功数、有效数和状态分布。恰好 k 次均有效才报告至少成功一次的 pass_at_k 和全部成功的 pass_power_k |
| comparisons | 按 case_id 和 repetition 取双方有效交集，复核初态与种子。右均值减左均值得差值，再除左均值得相对变化。零基线不计算相对值，缺失用量不参加该字段配对 |
| all / success_only | 所有已执行与仅严格成功两套请求、Token 和耗时。时长从 Trial 初始化到清理及轨迹写出，P50/P95 在升序位置 (n−1)p 线性插值 |
| violations / recoveries / duplicate_writes | 必选 trace 失败项数、通过的 recovered 项数、约束 reserve 仅一次时超出一次的实际库存写入数 |

请求按 main、summary、memory、judge 和 all 分组。输入采用现有估算器，输出按模拟内容估算，Usage 均为合成值。逐请求终态是汇总依据，AgentResult 已含摘要，记忆统计另列，成功运行时校核而不重复累加。缓存读取与创建只是输入明细，推理只是输出明细。字段有缺失时总量为 null，known_* 给出可得小计，missing_* 给出缺失请求数。coverage 为输入和输出都已知的请求占比，estimated_input 是独立估值。无请求与发生请求但用量未知不同。

时间、UUID 与环境可能变化。结果不含完整提示、标准答案、认证配置、私有推理或原始异常。仅用公开标识符填写名称、来源和扩展字段，不把私人信息编码进去。保留配置、代码、数据与扩展版本才能复核同一实验。未来真实模型即使配置相同也可能产生不同结果。

## 正式 Test 及可核查结果

[Phase 16.4](phase16.4.md)复用原场景、评分器与可靠执行器。普通 run 的真实模式仍限 Dev。正式评测使用[专用入口](evaluation-live.md#正式实验)，保留冻结顺序，并为每次独立尝试保存终态、用量和轨迹。逻辑任务由组、题目、策略与重复编号决定。网络重试计入成本，同题三次重复用于观察稳定性。公开任务、派生任务和确定性故障不合并计分。

统计时先核对每次尝试再选择唯一终态。有效的业务失败保留在分母中。无效项报告原因及缺对数量。正式耗用量包含所有阶段和废弃尝试。对照表只在双方有效、用量齐备的配对内汇总 Token，另列双方严格通过时的对照。[可引用指标和限制](evaluation-highlights.md)列出各项适用范围。
