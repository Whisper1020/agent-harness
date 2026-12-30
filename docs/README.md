# Agent Harness 文档索引

[中文首页](../README.md) · [English overview](../README.en.md) · [离线示例](../README.md#离线示例) · [开发路线图](roadmap.md)

首次使用可先运行工具发现示例。读源码时，从一次请求、一次会话恢复或一次冲突返工中选择一条路径。

## 使用指南

- [安装与验证](usage.md#安装与验证) · [首次配置](usage.md#首次配置) · [模型别名示例](../examples/providers.toml) · [协议与真实验证范围](providers.md)
- [Python SDK](usage.md#运行-agent) · [CLI](usage.md#日常启动) · [Textual TUI](tui.md) · [恢复与分支](usage.md#恢复会话与分支)
- [贡献指南](../CONTRIBUTING.md) · [安全说明](../SECURITY.md)

## 架构与核心机制

| 阅读问题 | 机制及源码 |
| --- | --- |
| 一次请求如何返回工具结果？ | [运行架构](architecture.md) · [Agent Loop](../src/agent_harness/agent/loop.py) · [消息](../src/agent_harness/core/messages.py) · [事件](../src/agent_harness/agent/progress.py) · [工具执行](../src/agent_harness/tools/executor.py) |
| 更换模型后如何处理旧消息？ | [协议适配](phase15-final.md) · [模型层](../src/agent_harness/llm/) · [预算与模型窗口](phase15.5.md) |
| 长历史如何进入下一次请求？ | [Session](session-management.md) · [上下文管理](context-management.md) · [执行链路 05–07](core-execution-flows.md) |

## 高级功能

- 按需加载和授权工具，参阅 [MCP](mcp.md)、[Tool Discovery](tool-discovery.md)、[Skills](skills.md)、[Extensions](extensions.md) 和 [Hooks](hooks.md)。
- 跨会话知识的检索、注入和撤回，参阅 [Memory](memory.md) 与[离线示例](../examples/memory_demo/README.md)。
- 从独立委派到并行编辑，依次阅读 [Subagent](subagents.md)、[Multi-Agent](orchestration.md)、[Workspace](workspaces.md) 和[合成库存案例](../examples/workspaces.py)。

## 技术审查与评测

- Phase 21.1 的五份资料涵盖[架构审查](final-architecture-review.md)、[14 条执行链路](core-execution-flows.md)、[19 项设计取舍](design-decisions.md)、[已知限制](known-limitations.md)与[工程验收](final-validation.md)。
- 独立评测的入口为[框架](evaluation.md)、[任务套件](evaluation-suites.md)、[运行条件](evaluation-live.md)与[结果解读](evaluation-highlights.md)。真实试验可能产生费用。
- [Dev 预实验](phase16.3.md)和[重试与基线](phase16.3.1.md)用于准备[正式 Test 与消融](phase16.4.md)。[检索与压缩优化](phase17.md)使用独立 Dev 对照，不能叠加降幅。
- [并发](phase18.md)、[协作](phase19.md)和[工作区](phase19.5.md)分别记录模拟调度与真实功能案例。查看历史版本和验收口径时请同时阅读[外推限制](known-limitations.md)。
