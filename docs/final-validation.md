# 最终工程验收 · Phase 21.1

**结论**　2026-12-29，当前单机 SDK、CLI、TUI 与受控多角色协作达到本轮本地交付条件。本节记录 Phase 21.1 当时的本地结论。保留两项未归因的历史偶发现象。本轮新增付费 API 调用为 **0**，未运行正式模型矩阵、BFCL 真实 Test、性能压测或历史消融。

[架构](final-architecture-review.md) · [执行链路与测试](core-execution-flows.md) · [设计依据](design-decisions.md) · [限制](known-limitations.md)

## 版本和环境

- 起点为 `main` 的 `60b7395faf3ed3a0bb1b7148f4f1cb2170604b2b`。本地 HEAD 和跟踪引用相同，初始无用户差异。本报告覆盖该提交加 21.1 工作区变更，该阶段未运行新 GitHub Actions。
- 运行时改动限定在 `src/agent_harness/subagents/manager.py`。按 [formal.hashes](../src/evals/formal.py) 将 149 个 src Python 文件和 pyproject.toml 的 CRLF 规范为 LF 后逐文件取 SHA-256，再用 [bfcl.fingerprint](../src/evals/bfcl.py) 对排序的路径哈希映射计算指纹。测试与文档不在该指纹中。
- Phase 19.5 为 `70a7a71d04030245c934ffdb09ddab16a61682ab4a9b195844e8ca561ff55307`。21.1 为 `db54486d7e71c8f9d2cce59c733371348a120942de219c3e5db2c853bef4a8a9`。历史计划及评分未改。
- Windows，Python 3.12.16，agent-harness 0.1.0，Git 2.47.1.windows.1，Pydantic 2.14.4，OpenAI 2.54.0，Anthropic 0.125.0，httpx 0.29.0，httpx2 2.18.1，MCP 2.3.0，独立 MCP v1 1.30.0，Textual 8.2.8，pytest 9.2.0，pytest-asyncio 1.5.0，Ruff 0.17.6。
- 使用已有可编辑安装。另建临时 venv 继承现有依赖，离线执行 `pip install --no-index --no-build-isolation --no-deps --ignore-installed -e` 指向本仓库。验证临时安装记录与 pip check，屏蔽 anthropic、mcp、httpx2、textual 导入后基础 SDK 与 CLI 模块可导入，子任务与工作区策略默认关闭。该检查没有模拟全新机器从联网镜像安装依赖。

## 发现与回归

|级别|结果|证据和处理|
|---|---|---|
|P0|0 项|在当前审查及测试范围内未发现必须阻止交付的权限、数据或副作用问题|
|P1|1 项，已修复|工作区开启时，spawn_agent 参数 JSON 解析失败会保留 arguments=None，批次预检在参数校验前直接调用 get，导致 AttributeError。单独错误及错误在前的混合批次均于修复前失败。预检只对已解析参数读取 workspace，错误仍由通用执行器回填。两个新用例及原有组校验共 3 项通过|
|P2|3 项|修订旧架构页对恢复原子性的描述。F6 与场景 C 各保留一项待定位记录，不改断言|
|Future|范围外|服务、Web、跨进程调度及系统隔离等见[已知限制](known-limitations.md)|

[修复点](../src/agent_harness/subagents/manager.py)及 [test_malformed_spawn](../tests/test_workspaces.py) 检查正常结束、无待恢复状态、原工具 ID 收到错误、返回数量正确、无活动租约和已启动的写入子实例。混合测试覆盖错误调用先出现的顺序。[指纹回归](../tests/test_eval_pilot.py) 独立保留 19.5 旧文件哈希和树指纹，再校验当前树，原正式执行入口在版本不匹配时继续拒绝运行。

## 自动化

正式回归命令为 `python -m pytest -q --tb=short -ra`。专项以相同选项指定测试路径。时间为 pytest 本机显示值，部分进程重叠执行，仅用于找回日志。专项包含在全量内，不能相加。下表各组均无失败或跳过。

|范围|通过|秒|选择方式，均在 tests 下，另注除外|
|---|---:|---:|---|
|正式全量|1,325|459.28|由 pyproject.toml 收集，较 1,323 增加两个参数分支|
|Runtime、消息、跨层|138|3.86|test_agent*、test_messages、test_cross_layer|
|模型与三协议|150|13.51|test_phase15*、test_model*、test_openai_responses|
|工具、MCP、权限、扩展|418|66.10|test_tool*、test_mcp*、test_exposure*、test_discovery*、test_coding_tools、test_extension*、test_hooks、test_skills|
|Session、Context、Memory|298|35.81|test_session、test_context*、test_memory*、test_history*、test_effective*|
|Subagent|36|10.74|test_subagents|
|Multi-Agent|63|2.63|test_orchestration|
|Workspace|44|56.58|test_workspaces，原 42 项加 2 项|
|Phase 17|14|1.77|test_phase17*|
|Eval 离线|88|31.81|test_eval*|
|独立 Preview|12|50.05|examples/tui_preview/test_preview.py，另计|

Ruff check、format --check（新增五份文档前 309 文件，完成后 314 文件）、依赖检查、CLI 帮助、Git 差异检查通过。固定 BFCL 检出 `6ea57973c7a6097fd7c5915698c54c17c5b1b6c8`。`python -m evals.freeze verify` 核对 110 个主案例、24 个补充案例、40 个参考回放和 60 项目录检查。正式计划专项单独 1 项通过。新增材料另做凭据模式、个人路径与链接核查，检测范围和清单保存在本地归档。

## 离线示例与跨模块核查

以下模块均以 `python -X utf8 -m` 启动，无 live 选项。模型使用脚本替身，文件、SQLite、回环服务与 Git 使用真实本机实现。

|入口|本轮观察|
|---|---|
|`examples.tool_discovery_demo.run_demo`|Loop 第 2 轮获得 multiply，结果 56088，结束时临时集合为空|
|`examples.mcp_demo.run_demo`|stdio、回环 HTTP 及 Agent 调用三次均得到 56088，两服务均断开|
|`tests/test_session.py -k "recover or crash"`（pytest）|没有调用真实模型专用的 session 示例。以 4 项已有隔离恢复用例替代，包括补交后子进程退出再重开|
|`examples.memory_demo.extraction_demo`|5 个 Run，新增 2、重复 2、冲突 1。第二会话收到引用，删除及 Fork 检查通过。模拟缺失 Usage 单列|
|`examples.subagents`|两个子任务均被收集，父请求未包含子工具长正文。示例使用估算用量|
|`examples.multi_agent`|A–E 全部 checks=True。E 经作者、审核、修订、复审，反馈一次|
|`examples.workspaces`|A 两份文件落盘且范围释放。B 两份独立提交集成测试退出 0。C 首次冲突保留一项，修订基于该 HEAD，V2 关联父产物，第二次只应用替换项，测试退出 0。失败集成树在样例返回前标为保留，临时外层目录结束后回收|

核心调用逐条见[执行指南](core-execution-flows.md)。重点验证了以下交界。

|调用边界|可核查不变量|专项依据|
|---|---|---|
|模型 → Loop → Executor|先提交合法批次，逐个回填，未知结果不重发|Runtime、协议、工具|
|发现 → 请求|本轮固定对象，搜索提交后下轮可见|exposure、Phase 17|
|压缩 → Session|摘要持久化成功后再替换投影，保留原始调用身份|context、effective_history|
|Session → 模型切换|新配置先预检，跨协议私有项隔离|phase15、model_history|
|Memory → Context|检索受作用域、修订、可见输入和最终预算共同约束|memory_runtime、memory_stabilization|
|扩展和 Hook → 执行器|策略仍检查，强制审批不能由后台自动批准|hooks、extensions、workspaces|
|父 Run → 子任务|结果提交后入队，关闭等待真实退出，父树分账|subagents|
|Workflow → 调度|建议经角色、引用和剩余额度检查，宿主发布状态|orchestration|
|子任务 → 工作区|按根重建，范围冲突保守比较，授权精确匹配，父子读版本独立|workspaces|
|工作区 → 集成 → 反馈|同池拒绝重复应用，取消时保留真实已落盘 HEAD，修订保留来源|workspaces 与案例 C|
|Runtime → 评测|按请求记账，评分用执行证据，尝试成本与逻辑题数分开|eval、冻结账本|

## 两项定向复测

事先固定每项三个独立 Python 进程。下列统计不含专项、全量和示例中自然执行的相同路径。两案例的断言和被测机制均未调整。

|用例|第 1 次|第 2 次|第 3 次|
|---|---|---|---|
|`test_controls_follow_runtime_close_window`|通过 2.48 s|通过 2.39 s|通过 2.61 s|
|`test_worktree_e2e[C]`|通过 16.68 s|通过 17.34 s|通过 18.67 s|

F6 等待的是模型启动信号，界面另经 call_soon 和异步渲染。时序差异是可能解释，缺少失败时的屏幕和回调时间线。历史 C 只留下不完整的布尔断言，无法定位 Git、测试或调度环节。两者都未确认根因，不认定已修复。

## 历史数据的版本和分母

本地只读复核 Phase 16.3.1 至 19.5 的 11 份校验清单，6,813 条记录一致，含初验与最终清单的重复覆盖。另从 Git 历史还原 16.4、17、18、19、19.5 的源码指纹。16.4 的 131 项源码与配置映射对应 `e8c70a9`，当前 150 项不能替换它。旧计划外部评分、数据与实验配置按快照核验。

|证据|可报告的观察|解释限制|
|---|---|---|
|[16.3.1 Dev](phase16.3.1.md)|68 个 Trial，83 次尝试，67 个最终有效|Minimal、Basic、增强组在指定 Dev 条件对照|
|[16.4 Test](phase16.4.md)|489 Trial，533 Attempt，4,548 HTTP。444 真实中 417 首次有效，有限重试后 432 有效，12 无效。另有 45 个模拟故障 Trial|有效即可评分，59 次请求用量有缺口。E5 的 45/45 是 15 类各三次|
|E1 指定多轮子集|30 题各三次，89/90 有效，官方 33/89、严格 28/89|不代表全榜|
|E2 100 工具|43 完整对，2,858,264 → 1,007,581 Token，减少 64.75%，平均多 4.64 秒。严格 15/44 → 9/44|成本按交集，质量按各组有效样本|
|E3 288 条历史、15,000 阈值|30 对 7,359,330 → 3,509,349 Token，减少 52.31%，平均多 43.82 秒，严格 7/32 → 8/31|对照完整历史，计入未采用摘要|
|E4 空库|关闭 3/30 → 自动 13/30，预置仅检索 24/30 另计|正向注入 21/21，答对 20/21，链路通过 10/21|
|[17 Dev](phase17.md)|100 工具可见 45/64 → 50/64，严格 3/10 → 4/10，Token 增 20.60%。压缩摘要 31 → 17，Token 降 20.36%，严格均为 2/8|36 次真实 Dev，压缩对照为旧策略，不能合并 16.4 降幅或归因于单项改动|
|[18](phase18.md)、[19](phase19.md)、[19.5](phase19.5.md)|历史小规模真实功能验收分别展示有限并发、角色反馈和集成返工|按阶段和样本版本解释，当前修复只有离线回归证据，详见[限制](known-limitations.md)|

Phase 21.1 的可验证范围止于本机回归和既有冻结材料。没有新增供应商验证、人工终端体验、生产部署或发布作业。

## Phase 21.2 交付复核

交付源码提交为 `922f15caadbe6764db711d8ed7854a1814174041`。后续文档提交沿用上列 21.1 源码指纹和冻结实验。中英文首页共用一张总图。按 Markdown 原文提取全部 Mermaid 块，在本地 Edge 中使用 Mermaid 11.12.0 渲染，复核箭头、分支和文字。GitHub 使用的渲染版本和主题可能不同。

从[文档索引](README.md)可进入安装说明和专题资料。[CI 工作流](../.github/workflows/ci.yml)在 main 推送后对相应提交执行 Windows 离线回归，正式套件与独立 Preview 分开运行。历史真实演示与本轮模拟示例分列，未追加付费调用。两项历史偶发现象仍见[限制](known-limitations.md)。
