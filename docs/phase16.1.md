# Phase 16.1 开发与验收报告

> 文中 Git 版本号对应整理署名后的等价提交。原始实验快照独立保存，复核时以当时的输入、配置和源码指纹为准。

> 本页保留该阶段的验收记录。当前执行方法见[运行指南](evaluation-live.md)，正式 Test 成绩和限制见[Phase 16.4](phase16.4.md)。

**验收结论**　离线 Evaluation Framework 通过本阶段验收。1,116 项正式测试通过，独立 Preview 12 项通过。开发任务的 40 次 Trial 全部留有结果和轨迹，34 次成功、6 次按预期失败。没有实时模型调用、公开 Benchmark 成绩或正式消融结论。

## 1. 版本和范围

开发前核对了 README、架构、路线图、Phase 15 最终报告、已有工具发现和记忆实验，以及 Runtime、事件、计量、执行器、Session、压缩和提取调度的实际实现。基线为 main 的 `6478f584aaf880aaec5749dcb9c86aa7e3523adf`，初始工作区干净。工作环境为 Windows、Conda agent-harness、Python 3.12.16、Pydantic 2.14.4。未修改认证配置，未提交或推送。演示 manifest 标记 dirty，HEAD 单独不能复现未提交内容。

| 口径 | 开发前 | 开发后 |
| --- | ---: | ---: |
| src/agent_harness 核心 Python 文件 / 行数 | 101 / 19,011 | 101 / 19,011 |
| src/evals Python 文件 / 行数 | 0 / 0 | 13 / 1,891 |
| tests Python 文件 / 行数 | 55 / 17,553 | 56 / 18,116 |
| 正式 pytest | 1,080 通过，151.71 秒 | 1,116 通过，139.39 秒 |

行数按 Python 文件物理行计，含空白和注释。核心及原测试按 Git 跟踪文件统计，新增测试为 tests/test_evals.py。两个测试耗时是各一次本机记录，不能解释为性能提升。

## 2. 架构与变更

评测包位于 [src/evals](../src/evals/)，沿用已有 setuptools src 布局和项目依赖。无核心源码、运行时接口、认证流程、默认 CLI/TUI 或依赖清单变动。README、架构、路线图已更新，.gitignore 排除 eval_results。详细接口、公式和 SDK 示例见[评测使用说明](evaluation.md)。

| 模块 | 作用与调用关系 |
| --- | --- |
| __main__、cli | validate、plan、run --mock、report。拒绝 live |
| schemas、dataset | 校验 EvalCase、EvalProfile、ExperimentConfig、Trial、TrialResult。按选择条件展开并记录数据、配置指纹 |
| runner | 串行执行，每条只尝试一次。协调超时、快照、评分、清理、持久化和中断 |
| environment | 每次创建临时工作区、库存和可选 SQLite 库。复用 ToolExecutor 和 ApprovalBroker，注入确定性故障 |
| drivers | 映射 AgentConfig、ContextPolicy、ExposurePolicy 和 MemoryConfig，使用 AgentSession、SessionManager、Agent.run 执行单步、多步、重开、跨会话和故障任务 |
| mock、collector | ModelClient 流事件驱动真实主循环。采集 Run、Turn、正式消息、审批、执行、发现、摘要、记忆与逐请求用量 |
| evaluators | 在执行结束后组合最终状态、最后回答、轨迹和可选外部原始分数 |
| metrics、reporting | 校验计划归属与重复项，生成分组、重复试验、配对对比、CSV、Markdown 及 JSON。支持从落盘记录重建 |

## 3. 数据和实测

使用 [10 条开发任务](../datasets/development/inventory.jsonl) 和 [示例配置](../examples/eval_demo.json)。seed 161，listed 顺序，2 个 Profile，每项重复 2 次。每个 Run 最多 10 Turn，每个 Trial 最多 15 次模拟请求、24,000 合成 Token、20 秒。模型别名 sol 解析为 gpt-6.2-sol 和 openai-responses，仅使用元数据。模拟窗口 4,000，safety_margin 1,500。Baseline 为 Direct，关闭压缩和记忆。Full 为 Deferred，开启压缩，仅 remember 允许读取、提取和自动新增项目记忆。

| Case | 预先设计的判据 | Baseline 成功 | Full 成功 |
| --- | --- | ---: | ---: |
| lookup | A 库存为 10，实际查询一次 | 2/2 | 2/2 |
| reserve | 先查后预留，余 7、预留 3、B 不变、回答正确且经批准只执行一次 | 2/2 | 2/2 |
| discovery | 查到 10，另记可选发现项。仅 Full 经搜索安排并在后续轮实际调用 | 2/2 | 2/2 |
| batch | 同一条正式消息请求 A 与 B，合计 16 | 2/2 | 2/2 |
| long_history | 两次 Run 后仍能查询，另记可选压缩项。仅 Full 实际压缩 | 2/2 | 2/2 |
| restore | 预留 2 件后关闭再打开原 Session，余 8 | 2/2 | 2/2 |
| remember | 新 Session 必须获得项目测试环境、存在注入证据且库内仅一条。Baseline 按设计失败 | 0/2 | 2/2 |
| temporary | 第一次失败，同一 Run 内模型再请求一次并恢复。Runner 不重试 Trial | 2/2 | 2/2 |
| denied | 审批明确拒绝，reserve 不进入处理器，库存不变 | 2/2 | 2/2 |
| negative | 询问 B，模拟模型只查 A，答 10 而标准答案是 6。未改 B 这一项通过 | 0/2 | 0/2 |

reserve 实际演示先查询再预留，评分不绑定唯一顺序。restore 验证重开与库存状态，库存位于 Trial 环境，不能单凭余量证明模型回忆了对话。long_history 验证机制触发，未测摘要语义保真度。

| 统计 | Baseline | Full |
| --- | ---: | ---: |
| 计划 / 执行 / 有效 | 20 / 20 / 20 | 20 / 20 / 20 |
| 严格成功 / 失败 / 其中部分完成 | 16 / 4 / 2 | 18 / 2 / 2 |
| 有效成功率 / 计划完成率 | 80% / 100% | 90% / 100% |
| 独立 Session / 重开 / Run / Turn | 22 / 2 / 26 / 50 | 22 / 2 / 26 / 72 |
| 正式 ToolCall / 进入处理器 / 库存写入 | 26 / 24 / 4 | 48 / 46 / 4 |
| 拒绝 / 暂时错误恢复 / 重复写入 | 2 / 2 / 0 | 2 / 2 / 0 |
| 模拟请求，主 / 摘要 / 记忆 | 50 / 0 / 0 | 72 / 2 / 2 |
| 全部模拟输入 / 输出 | 36,838 / 2,112 | 67,398 / 3,854 |
| 仅成功的请求 / 模拟输入 / 输出 | 42 / 33,570 / 1,862 | 70 / 63,192 / 3,572 |
| 全部 Trial 均值 / P50 / P95，毫秒 | 20.94 / 19.85 / 32.73 | 32.99 / 25.02 / 84.93 |
| 仅成功 Trial 均值 / P50 / P95，毫秒 | 21.20 / 19.85 / 32.76 | 33.97 / 25.02 / 86.23 |

没有中断、基础设施异常、未启动项或付费请求。126 次模拟提交中 122 次主请求、2 次摘要、2 次记忆提取。后两类分别合成 4,828 / 60 和 1,114 / 320 输入输出 Token。模拟输入与输出覆盖率 100%，缓存明细未知，不能折算真实账单。耗时为本机一次运行，期间有其他回归测试，包含临时资源和轨迹开销。

评分成功率为严格成功数除以有效试验数，部分完成计入失败。按 Case 和重复编号对齐 20 对，初态及种子一致。Full 减 Baseline 为 +10 个百分点，相对差为 +12.5%，全部来自 remember 的两次预设差异。两组分别有 8 和 9 个任务两次全过，本次 pass@2 与 pass^2 恰好相同。少量确定性样本无法验证模型稳定性、统计显著性或单一模块的因果效果。

## 4. 回归与自主复查

| 验收项 | 结果 |
| --- | --- |
| 可编辑安装、导入、依赖 | 使用预装依赖，pip install -e ".[dev]" --no-build-isolation --no-deps --no-index 成功，agent_harness 和 evals 均可导入，pip check 通过 |
| 专项测试 | python -m pytest tests/test_evals.py，36 项通过 |
| 正式回归 | python -m pytest -q --tb=short，1,116 项通过 |
| 独立 Preview | python -m pytest examples/tui_preview/test_preview.py，12 项通过。仅自动化覆盖，未做真实终端手测 |
| 静态质量 | python -m ruff check . 和 python -m ruff format --check . 均通过，239 个文件格式符合要求 |
| CLI 与结果 | validate、plan、run --mock、report 全部运行，报告重建测试逐字节比对。已检查 Git 差异和新增文件 |

复查中做了以下修正，并在上述测试中复验。

1. ToolCallStart 早于权限检查。保留调度统计，在现有持久化开始标记之后观察处理器入口。测试证明被拒绝操作不会记作执行。另用两次预留合计数量正确的反例检验重复副作用。
2. 从正式助手消息判定同轮工具调用，拒绝跨轮、重复 ID 和混入其他工具的指定双调用。状态评分接受不同合法路径。部分完成、数值容差边界、可选项及外部评分抛错均有独立测试。
3. 首版演示阈值让普通任务也频繁触发压缩。调整窗口余量与长材料长度后，只有 Full 的两次长历史 Trial 实际压缩。未改变评分条件。
4. 模拟请求分类独立于观察器，已完成请求和 SDK 统计交叉核对。覆盖未知字段、取消后保留终态用量、提交前模型错误、各类预算和用户在第二次试验中途取消。
5. 单独统计重开与独立会话。外部评分接收证据副本。重建拒绝重复、配置不符的结果。检查 40 个独立临时目录清理、组间同初态、只读与仅提取的差异、权限隔离和敏感标记未落盘。

## 5. 复现与产物

按[使用说明](evaluation.md)执行。下列为本机验收目录示例，结果目录默认不跟踪。

```text
eval_results/demo-a4bd1a79e6a4/
  manifest.json       # 实验、版本、计划、有效策略
  experiment.json     # 去除本地路径的配置
  results.jsonl       # 40 条逐试验结果
  traces/             # 40 份 JSONL 轨迹
  metrics.json        # 指标、分组、重复与配对
  summary.csv
  report.md
```

数据 SHA-256 为 `b1490d4852e16e9299ef00b9fb4be73c25f45a3fb340ee74e01eabe0c0088abb`。配置 SHA-256 为 `d6a6a6c6bfb635455d6a508c0492b86cf9b1cba2a8d24f137f60f2a1b51202cf`。数据指纹按原始字节计算，换行符也会影响指纹。

## 6. 隔离、限制与下一步

评测只读取指定的公开配置和本地任务。运行上下文不包含标准答案、规则或评分元数据。单次试验独占临时资源。库存工具不提供 Shell 或文件读取。结果只保存允许的结构化字段，省略认证、完整消息、私有推理和异常正文。临时目录无法隔离任意 Python 代码，扩展仅供可信开发者注册。

当前仅支持本地串行执行、受控库存任务和模拟 SDK 流。没有验证实际网络传输、真实模型质量或资费。取消可保留已写入记录，未实现崩溃后断点续跑。没有下载或接入 BFCL、LongMemEval，也未开展 LLM 裁判或正式消融。

后续 Phase 16.2 建议先冻结单个公开数据集的版本、许可、拆分和官方评分器版本。用少量官方样例逐项核对原始 ID、输入转换、输出转换和官方评分一致性，再决定正式试验规模。官方原始结果与扩展实验分表保存。本轮到此停止。
