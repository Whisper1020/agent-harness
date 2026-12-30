# 开发路线图

Phase 1–19.5 已完成并冻结，当前不再扩展主要功能。Phase 20 暂缓。Phase 21.1 已完成架构审查，Phase 21.2 是当前工程交付的最后一个阶段。下一阶段为 Phase 21.4 技术复盘。

| 阶段 | 交付目标 | 状态 |
| --- | --- | --- |
| 1. Project Setup | 建立包结构、可编辑安装、开发配置及导入测试 | 已实现 |
| 2. Message System | 四类消息、内容块、单条消息校验与 JSON 往返 | 已实现 |
| 3. Model Provider | 异步流式模型接口、配置与认证、OpenAI Chat Completions 适配、工具交互示例 | 已实现，OpenAI 官方文本与两轮乘法已实测 |
| 4. Tool System | 三种定义入口、启用快照、参数校验、权限检查、单次执行与结果消息转换 | 已实现，官方接口乘法回传已实测 |
| 5. Agent Runtime 与 Agent Loop | 多轮流式推理、串行调度、跨 Run 状态、取消、中断恢复及同步进度反馈 | 已实现，五组 OpenAI 官方端到端验收通过 |
| 6. Event System 与交互控制 | 实例订阅、Steering 与 Follow-up、安全边界消费和未处理输入快照 | 已实现 |
| 7. CLI / TUI | 单次任务、非全屏终端对话、事件展示、交互控制及显式恢复 | 已实现，已验证 Windows 伪终端和 OpenAI 官方模型 |
| 8. Built-in Tools | 文件读取、写入和精确编辑，平台 Shell，单次审批、权限模式与实时输出 | 已实现，已用 Windows PowerShell 和 OpenAI 官方模型验证修复、测试、新建文件及拒绝路径 |
| 8.1 OpenAI Responses | 本地历史回放、流式函数调用与加密推理项保存 | 已实现，Sol 工具链、跨 Run 及修复临时项目已实测 |
| 9. Session Management | 本地 JSONL 单写者会话树、可靠提交、跨进程恢复及分支 | 已实现，Sol Responses 和 Chat Completions 已跨进程验证 |
| 10.1 History & Runtime Refactoring | 分离原始历史、有效历史、运行记录与恢复依据 | 已实现 |
| 10.2 Context Management | 候选上下文预算、结构化摘要、安全压缩与跨分支恢复 | 已实现 |
| 10.3 History Storage & Memory Optimization | JSONL 字节索引、可靠发布、按需投影、分支摘要链、流式 Fork 与长会话树展示验收 | 已实现 |
| Phase 1–10 跨模块稳定性修正 | 绑定写入限制、存储检查、模型兼容性与调用统计、JSON 有限数值及增量前缀摘要 | 已实现 |
| 11.1 Extension Infrastructure | 可信 Python 文件与 SDK 工厂、扩展工具、事件订阅、应用命令、绑定和清理 | 已实现，离线验收 |
| 11.2 Hook System | 运行检查、工具限制与强制审批、候选上下文转换、摘要指导 | 已实现，离线测试及官方 Responses 工具允许和拒绝路径已验证 |
| 11.3 Skill System | 可信发现、按需加载、显式任务、技能快照与批次压缩保护 | 已实现，动态目录与快照边界已复测。官方 Responses 四组对照通过，唯一技能组首次 model_error 后复测通过 |
| 12.1 TUI Integration | 可选 Textual 前端、事件驱动的流式对话、工具、内联审批、取消和会话恢复 | 已实现，离线与官方 Responses 验收通过，Windows Terminal 人工体验待验证 |
| 12.2 TUI 交互完善 | 共享命令、模型与会话选择、分支和 Fork 定位、逐项审批与 Diff、上下文、技能、扩展、独立队列计数和路径补全 | 已实现，离线与官方 Responses 场景已验证，Windows Terminal 人工体验待验证 |
| 13.1 MCP Core Integration | 官方 SDK v2、可信 stdio 和 Streamable HTTP、工具目录与适配、共享权限和会话恢复、/mcp | 已实现，详见 [MCP](mcp.md) |
| 13.2 MCP Capability & Management | 资源与模板、Prompt 预览、工具开关、动态连接、事务刷新、变更提醒 | 已实现，详见 [MCP](mcp.md) |
| 13.3 Tool Discovery & Exposure | 通用工具搜索、Run 级按需暴露、请求快照、预算与协议验证 | 已实现，详见 [工具发现](tool-discovery.md) |
| 13.4 MCP & Tool System Stabilization | 动态选择范围、重连与强制选项、资源故障恢复、多服务搜索精度 | 已实现，详见 [MCP](mcp.md) 和 [工具发现](tool-discovery.md) |
| 14.1 Memory Core & Storage | 显式 SDK、SQLite、用户与项目隔离、来源、版本、删除、基础关键词检索和 Markdown 导出 | 已实现，详见[长期记忆](memory.md) |
| 14.2 Memory Retrieval & Context Integration | 有界检索、运行快照、上下文预算、搜索与确认写入、/memory | 已实现，见[长期记忆](memory.md) |
| 14.3 Automatic Memory Extraction & Consolidation | 可选后台批处理、证据校验、语义去重、受控项目新增与独立统计 | 已实现，见[长期记忆](memory.md)和[评估示例](../examples/memory_demo/README.md) |
| 14.4 Memory Reliability, Privacy & Quality Stabilization | 可见性校验、跨配置撤回、限时退出、逐条故障隔离、冲突保护及分层评估 | 已实现，见[长期记忆](memory.md)和[评估示例](../examples/memory_demo/README.md) |
| 15.1 Anthropic Messages | 可选官方异步 SDK、流式块、工具回填与执行边界 | 已实现 |
| 15.2 推理与供应商配置 | 思考项回放、隔离、缓存与推理用量、HTTP 请求计数 | 已实现 |
| 15.3 会话与跨协议切换 | SDK、CLI、TUI 沿用共享切换边界，恢复、Fork、摘要及工具历史回归 | 已实现 |
| 15.4 兼容性矩阵 | [配置和矩阵](providers.md) · [复测报告](phase15.md) | OpenAI 与北京百炼已实测，其他供应商待实测 |
| 15.5 模型元数据与上下文可靠性 | Sol 默认预算、三协议回放估算、用量显示、摘要模型与错误分类 | 已实现，见[验收记录](phase15.5.md) |
| 15.6 多协议集成与可靠性收尾 | 跨模块回归、终态取消计量、27 项逐场景复测 | 已完成，[Phase 15 最终验收](phase15-final.md) |
| 16.1 Agent & Harness Evaluation Framework | 串行离线评测、独立环境、确定性评分、配对指标与报告重建 | 已实现，[使用说明](evaluation.md) · [验收记录](phase16.1.md) |
| 16.2 公开 Benchmark 接入与专项评测集 | BFCL V4 子集、工具目录、上下文、记忆、故障与数据冻结 | 已完成离线验收，[使用说明](evaluation-suites.md) · [验收记录](phase16.2.md) |
| 16.2.1 评分与实验复核 | 逐轮执行证据、缺分分母、工具顺序、自然历史与中途压缩、跨会话流程、阶段计时 | 已完成[离线验收](phase16.2.1.md)，冻结数据 16.2.2 |
| 16.3 Dev 预实验 | 在冻结数据上核对真实请求、成本与执行边界 | 已完成[预实验](phase16.3.md)，网络异常与有效样本分列 |
| 16.3.1 可靠评测与运行时基线 | 断点恢复、尝试级成本、Minimal / Basic / 增强组配对 | [Dev 对照与验收](phase16.3.1.md) |
| 16.4 正式评测 | [运行矩阵与冻结条件](evaluation-live.md) | 已完成[正式 Test 与消融分析](phase16.4.md)，[实测指标](evaluation-highlights.md)单列质量与成本 |
| 17. Harness Performance Optimization | [BM25F 检索、压缩规划与 36 次真实 Dev 对照](phase17.md) | 已完成并冻结 |
| 18. Subagent 与并发执行 | [独立运行、委派、取消、计量与 Session](subagents.md) | 已完成并冻结，见[验收记录](phase18.md) |
| 19. Multi-Agent 协作机制 | [四种编排策略与反馈修订](orchestration.md) | 已完成并冻结，见[验收报告](phase19.md) |
| 19.5. Workspace Management | [受控并行编辑、可选 Git Worktree、集成与一次返工](workspaces.md) | 已完成并冻结，见[阶段报告](phase19.5.md) |

## 后续安排

**Phase 19.5 是当前项目主要功能开发的最后一个阶段。** Phase 1–14 的运行时、上下文、扩展与记忆，Phase 15 的多模型协议兼容，Phase 16 的评测框架和 Phase 17–19.5 的性能优化、委派、协作与工作区能力均已完成。保留 Phase 16.4 正式基线与 Phase 17 的 Dev 实验口径。

| 阶段 | 方向 | 状态 |
| --- | --- | --- |
| 20 | Agent Service & Web Application（原服务与 Web 应用规划） | 暂缓，未来可选扩展 |
| 21 | Final Delivery & Technical Review（最终交付与技术复盘） | 工程交付完成，技术复盘待开展 |

### Phase 21 执行顺序

保留原阶段编号。完成仓库交付、源码复盘和面试准备后再定稿简历。21.4、21.5、21.3 尚未开展。

| 子阶段 | 计划内容 |
| --- | --- |
| 21.1 Final Architecture Review & Validation | 已完成本地[架构审查](final-architecture-review.md)、[执行链路](core-execution-flows.md)、[设计取舍](design-decisions.md)、[限制](known-limitations.md)与[工程验收](final-validation.md)。 |
| 21.2 Repository & Documentation Delivery | 已完成[双语首页](../README.md)、[文档导航](README.md)、架构图渲染、安装与离线示例核验、工程回归与仓库交付。 |
| 21.4 Technical Review | 下一阶段，复盘运行时与消息、模型协议、工具与 MCP 权限、Session 恢复、上下文与长期记忆、Skills 和 Extensions、评测框架、工具发现和压缩优化、异步委派、多智能体编排及工作区与 Git 集成。 |
| 21.5 Interview Preparation | 待开展，准备项目介绍、设计取舍、关键源码、系统设计题、实验解释与模拟面试。 |
| 21.3 Resume Preparation | 最后开展，面向 AI Agent 研发实习，核实个人贡献、量化证据和适用范围，最后定稿简历项目描述。 |

服务与 Web 应用、分布式或多进程调度、操作系统级沙箱、更大规模的 Harness Benchmark、Skill Evolution、Self-Evolving Agent 和 RSI 仅列为未来可选方向，不纳入本次交付。
