# 工具发现与按需暴露 · Phase 17.1

默认保留原有行为。常用工具可继续 Direct。把大型目录中偶尔才会用到的工具设成 Deferred，可以减少首次请求开销，代价通常是多一次模型推理。没有可搜索的工具时不发送搜索定义或搜索提示。

## 四层边界

| 层次 | 判断 | 实现 |
| --- | --- | --- |
| Registration | 是否掌握定义和处理函数 | 原有 ToolRegistry |
| Activation | 本配置实例启用了哪些工具 | 原有 ActiveToolSet 和来源状态 |
| Exposure | 本次模型请求实际提供哪些函数 | RunExposure 和每次请求的 RequestSnapshot |
| Permission | 这次具体调用能否执行 | 原有 ToolExecutor、Hook、权限策略和审批 |

| 模式 | 首次可见 | 搜索 | 使用方式 |
| --- | --- | --- | --- |
| direct | 是 | 不参与 | 常用工具，默认值 |
| deferred | 否，可信的指定函数选项除外 | 是 | 搜索并在后续轮次获得完整定义 |
| hidden | 否 | 否 | 仅限制模型路径。彻底停用请从启用集合移除 |

`active.get_definitions()` 仍返回所有启用定义。可信 SDK 直接调用 ToolExecutor 的行为保持不变。需要模型调用边界时使用 Agent。独立调用 ModelClient 时调用方自行负责其 ModelContext 和调度权限。

## 配置和 SDK

没有全局模式开关。预算选项均可省略，在可信 TOML 顶层设置。数字为 Harness 默认策略，可将数量或定义预算设为零。每次搜索的上限必须在 1 到 10 之间，默认条数不得高于上限。

```toml
[tool_exposure]
search_default_limit = 5
search_max_limit = 10
max_deferred_tools_per_run = 20
max_deferred_schema_tokens = 8192

[mcp_servers.calculator]
transport = "stdio"
enabled = true
command = "python"
args = ["examples/mcp_demo/stdio_server.py"]
enabled_tools = ["multiply", "add"]
exposure = "deferred"
```

脚本路径相对可信 TOML 所在目录。先按 MCP 的 Server、白名单、黑名单、运行时开关、连接和权限模式过滤，再处理 Exposure。此配置只控制该 Server 的普通工具。三个共享资源入口仍遵守 resources_enabled 并默认 Direct，Prompt 仍由用户选择。断开或失效的服务不参与搜索。刷新新增或变更项保留 13.2 的待启用要求。不能靠搜索连接 Server、修改配置或授权。

```python
from agent_harness.tools import ExposurePolicy, ToolRegistry, tool


@tool(exposure="deferred")
def multiply(a: int, b: int) -> int:
    """Multiply integers."""
    return a * b


registry = ToolRegistry()
registry.register(multiply)
active = registry.select(["multiply"])
policy = ExposurePolicy(max_deferred_tools_per_run=4)
```

将 active 传入 Agent，policy 传入 `AgentConfig(tool_exposure=policy, ...)`。也可对已创建的工具调用 `t.with_exposure("hidden")` 得到新对象，或对本次选择使用 `registry.select(["multiply"], exposure={"multiply": "direct"})`。选择时的显式覆盖优先，未选中的名称会报错，不修改注册表。扩展可以在声明工具时使用同一装饰器，仍需通过扩展的启用流程。保留内部名称 search_tools，load_skill 保持原有直接加载与当前 Run 的隐藏规则。

`agent.tool_catalog()` 返回当前启用集合的不可变元数据视图，包括名称、原名、来源、Server、描述、模式、可用性和定义摘要。摘要用于诊断，同名重连后即便摘要相同，也必须匹配新连接的执行绑定。`agent.exposure_status` 给出预算策略、loaded、pending、已用及已预留的 schema_tokens、最近匹配名称 last_matches。request_count 表示最近请求的工具定义数量。结束时只保留该数量。完整搜索结果见正式工具消息和既有事件。

## 搜索与执行

`search_tools(query, limit)` 本地查询 1–256 个非空白字符，默认返回上限 5，最大 10。完整名、原名精确匹配优先。识别最长显式服务名或来源，范围内优先返回规范化后完全一致的操作。其他查询使用 BM25F，分词覆盖大小写、驼峰、分隔符、常见复数、有限动作近义词和中文双字。相关性下限为最高分的 44%，同分按名称稳定排序。优先给未加载候选留位。不保证填满上限。

通过 `tool.with_search_aliases("物流", "shipment")` 得到带搜索别名的新绑定，再交给原注册入口。别名及参数描述均仅用于检索，别名不进入模型工具定义。不要在公开元数据写私人信息。每个 Run 首次查询按需建索引，可用性变化时重建。详细权重、输入边界、测量方式见 [Phase 17](phase17.md)。

结果有 scheduled_tools、already_scheduled、already_loaded、not_loaded、matched 和 available_from。status 为 matched 或 no_match。没有匹配时列表为空。未能安排的原因有 count_limit 和 schema_budget。只处理本次命中的有限条目。不解析普通工具返回的 JSON 指令，不把外部工具描述放入系统指令。

1. 每次 Run 从当前启用集合建立临时视图。最终消息经过上下文转换、技能筛选、预算与压缩检查。模型请求只携带实际工具名称和定义。
2. 每个请求都有独立快照，记录 Run、Turn、尝试序号、不可变声明字节及允许的执行绑定。两种适配器共用函数投影，并在 SDK 提交前以最终请求再次收窄范围。修改声明或增加定义会中止请求。独立自定义客户端以收到的 ModelContext 为准，如自行做进一步筛选，应在适配层接入同样的提交前核验。
3. 同一响应的全部调用按该快照执行。未暴露的工具收到正常错误结果，不能在同批次先搜索后执行。搜索本身通过普通工具路径和 Hook。Builtins 按内部实现身份识别本地搜索，强制审批仍生效。外部操作独立审批并在调度前复查可用性。
4. 搜索处理函数只提出与调用 ID 相关的临时申请。成功结果可靠提交后才累计预留。进入下一 Turn 才生效，重新检查来源。同一批次共享数量和定义预算，重复项不重复扣费。其他工具的普通业务错误仍可进入下一轮，中断、取消或达到轮次上限都不会额外启动请求。
5. 新工具成本按现有公式估算，包含工具名、描述、参数和固定开销。即使模型窗口未知也检查该限制。完整请求仍检查消息、任务、工具、技能和输出预留，超限沿用现有压缩或 context_error。摘要生成不提供任何业务工具。普通压缩、Steering 和同一 Run 内的 Follow-up 保留临时状态。
6. Run 结束清理申请、加载集合与预算。会话只记录实际消息、搜索及业务结果。Resume、Tree 和 Fork 不重放调用或恢复临时资格。Responses 继续依照前缀与内容一致性回放历史，保留 call_id 和适用的推理项。

### 索引成本与召回边界

Phase 17 用 500 工具目录回放 30 条历史 Dev 查询。索引建立后的查询中位耗时从 7.598 ms 降到 0.273 ms，按表中数值约快 27.8 倍，另需约 22.12 ms 建索引。该指标不含元数据提取、权限检查和模型推理。单次搜索未必更快。500 工具档参考命中保持 23/57，100 工具档从 50/111 变为 49/111。详见[离线与真实对照](phase17.md)。

## tool_choice 与协议

继续使用普通 Function Calling。默认或 `"auto"` 走正常流程。`"none"` 不暴露搜索入口，已有 Direct 定义沿用协议行为，但不允许模型触发执行。为保持现有 RequestOptions 对裸字符串的校验，新增两种显式对象写法。

```python
from agent_harness.llm.types import RequestOptions

required = RequestOptions(tool_choice={"type": "required"})
specific = RequestOptions(tool_choice={"type": "function", "name": "multiply"})
```

第一种序列化为 required。若运行时所有候选均失效，required 返回配置错误，auto 和 none 可在无工具的情况下继续。第二种在 Chat Completions 使用嵌套 function.name，在 Responses 使用平铺的 name。指定 Deferred 函数会在请求前按预算加载，仍拒绝 Hidden、未启用或不可用的目标。选择限制持续应用于普通请求，强制调用可能持续到 max_turns。摘要不继承该选项。无工具模型继续接受已有兼容性检查，不自动扩权。

## 离线验证与开销（以下保留 Phase 13 历史结果）

仓库根目录的运行方式见 [Demo](../examples/tool_discovery_demo/README.md)。本地基准固定同一任务与目录，目标为 multiply，另有不同长度描述和参数的库存工具。模拟模型实际调用一个业务工具，Deferred 另搜索一次，目标首位命中，无重复搜索。下面是全部普通请求输入估算之和，不代表 API 账单。

| 目录规模 | Direct 输入估算 | Deferred 输入估算 | Direct / Deferred 模型调用 |
| ---: | ---: | ---: | ---: |
| 100 | 42045 | 2129 | 2 / 3 |
| 500 | 208845 | 2129 | 2 / 3 |
| 1000 | 417345 | 2129 | 2 / 3 |

估算器按序列化工具和消息计数。此处未设置模型窗口，未向真实服务发送千工具请求。真实模型可能选错关键词、多次搜索或直接作答。目录较小时额外一轮的输入、输出和延迟可能抵消收益。当前不自动淘汰、跨 Run 缓存或替用户切换模式。

## Phase 13.4 多服务回归

运行 `python -X utf8 -m examples.tool_discovery_demo.relevance`。以 6 个模拟服务和扩展的 52 条元数据运行 17 个固定查询，单次上限 5 条。包含同名操作、共享前缀、描述匹配、无匹配和中英文混合查询。以下统计直接比较 rank 返回集合与手工列出的预期集合，未执行模型或外部工具。

| 版本 | 完全符合的查询 | 命中的预期项 | 额外候选 | 漏掉的预期项 |
| --- | ---: | ---: | ---: | ---: |
| 13.3 | 0 / 17 | 17 / 18 | 63 | 1 |
| 13.4 | 16 / 17 | 17 / 18 | 0 | 1 |

两版均未命中 `github 查询工单` 对应的英文工具。样本有意集中在易误匹配的查询，结果不代表实际任务成功率。检索依赖模型给出的关键词，使用单个英文服务名加动作词通常更明确。

## Phase 13.3 真实 API 小样本

2026-12-14 使用 [验收脚本](../examples/tool_discovery_demo/verify_live.py) 运行 A–G 七组场景，共 9 次 Run 通过。Chat Completions 使用 gpt-4o-mini，Responses 使用 gpt-6.2-sol。中文乘法任务中，模型主动用 `calculator calculate multiply arithmetic` 查询，再调用 `multiply` 得到 56088。同一会话的下一次任务重新搜索。测试写入工具在拒绝审批时留下 0 条记录，批准后留下 1 条。

混合任务的首次请求包含 `read` 和 `search_tools`，第二次增加 `mcp__calculator__multiply` 和扩展工具 `add_bonus`。模型从文件读到 273，调用外部乘法和加成工具，最终得到 4648。

相同 20 个工具和同一乘法任务，以下为各跑一次的实际 Usage 和端到端耗时。缓存输入已计入输入总数。

| 策略 | 输入 tokens | 其中缓存命中 | 输出 tokens | 请求数 | 秒 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Direct | 2301 | 1131 | 35 | 2 | 3.037 |
| Deferred | 717 | 0 | 55 | 3 | 8.310 |

本次减少 1584 个输入 tokens，多一次请求，耗时增加 5.273 秒。模型、缓存和网络会影响耗时和账单，单次对照不代表平均收益。
