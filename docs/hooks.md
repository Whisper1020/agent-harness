# 控制型 Hook（Phase 11.2）

## 选择入口

普通 Event 用于观察运行。监听器同步接收独立快照，返回值不影响决策。控制型 Hook 由 Runtime 串行等待，按类型解释返回值。需要拒绝操作时使用 Hook，记录结果仍用 Event。CLI 命令和 setup 继续采用同步协议。

从项目根目录运行 `python -m examples.hook_demo.run_demo`。可直接查看[完整离线程序](../examples/hook_demo/run_demo.py)和[示例扩展](../examples/hook_demo/demo_extension.py)。程序使用临时目录、内置文件工具、模拟模型和模拟审批输入。示例保护特定文件的 write/edit 调用，无法约束 Shell、其他工具或 Python 代码直接写文件。

## 编写扩展

保存为 guard.py，审阅后使用 `agent-harness chat --extension ./guard.py`。用 /extensions 查看绑定状态。该例只注册检查，不会自动启用任何工具。

```python
from agent_harness.hooks import (
    BeforeRunResult,
    BeforeToolCallResult,
    RunDecision,
    ToolCallDecision,
)


def check_run(event, ctx):
    if event.prompt == "reject":
        return BeforeRunResult(RunDecision.BLOCK, "Rejected demo task")


async def review(event, ctx):
    if event.tool_name in {"write", "edit"}:
        return BeforeToolCallResult(
            ToolCallDecision.REQUIRE_APPROVAL, "Review file changes"
        )


def setup(api):
    api.register_hook("before_run", check_run)
    api.register_hook("before_tool_call", review)
```

## SDK 注册

SDK 可直接在已有 Agent 上注册，无需加载文件、配置 ExtensionManager 或创建会话。以下示例复用前面的函数。

```python
from guard import check_run, review


async def run_checked(agent, prompt):
    remove_run = agent.register_hook("before_run", check_run)
    remove_tool = agent.register_hook("before_tool_call", review)
    try:
        return await agent.run(prompt)
    finally:
        remove_tool()
        remove_run()
```

每个 Agent 独立维护注册集合。先注册的 SDK 回调先执行，扩展在 bind 时按加载顺序和内部注册顺序加入，之后注册的 SDK 回调排在后面。注销函数在空闲时可重复调用。扩展注册失败、绑定回滚和 dispose 复用原有所有权机制。reset、会话切换和模型切换不会重新注册。运行或维护中禁止增删。

## 处理器协议

所有处理器接收 `(event, ctx)`，可以是普通同步函数或异步函数。ctx 为 ExtensionContext，包含 cwd、model、provider、active_tools。event 是具体操作的隔离副本。返回 None 表示不干预，修改传入对象再返回 None 不会发布变化。非空返回值必须为下表对应类的实例，决策必须使用枚举成员。所有类型从 agent_harness.hooks 导入。

| 名称 | 输入 | 返回及合并 | 普通错误、超时或非法结果 |
|---|---|---|---|
| before_run | BeforeRun(run_id, prompt, skill=None) | BeforeRunResult(RunDecision.PASS 或 BLOCK, reason)，拒绝短路 | 拒绝任务 |
| before_tool_call | BeforeToolCall(run_id, turn_index, tool_call_id, tool_name, arguments) | BeforeToolCallResult(ToolCallDecision.PASS、REQUIRE_APPROVAL 或 BLOCK, reason)，累积审批理由，拒绝短路 | 阻止本次工具 |
| transform_context | TransformContext(messages) | TransformContextResult(messages)，串行转换有效历史候选 | context_error，停止相关请求 |
| before_compaction | BeforeCompaction(reason, usage, older_count, instructions) | BeforeCompactionResult(instructions)，顺序合并 | 记录警告，跳过本条指导 |

reason 是可选的公开说明，最多展示每条前 300 个字符。工具拒绝理由可发给模型并保存到会话。不要在其中包含密钥、原始异常或私人信息。错误诊断使用 Hook 类型和 SDK 标识、扩展工厂名或文件名。扩展自身也是可信的进程内 Python 代码，接口不提供沙箱或外部副作用回滚。

### 运行与工具

RunStart 表示已经取得运行占用。运行检查在首条用户消息提交前进行。拒绝产生 RunEnd 和 hook_blocked 结果，推理轮数为零，已有排队输入由 pending_steering 和 pending_follow_up 返回。检查仅针对 run 的初始输入，不单独检查同一次运行内的追加输入。

调用先通过原有启用、JSON、注入字段和工具参数校验。Hook 看到包含默认值的已验证字段副本。拒绝产生 details.error_code 为 hook_blocked 的正式错误结果，沿用原来的调用 ID，不重写助手消息。同批其他调用仍按顺序处理。ToolCallStart 和 ToolCallEnd 表示逻辑调度，只有权限通过、即将进入 Handler 时才持久化 tool_start。

PASS 保持原策略。REQUIRE_APPROVAL 不能改变拒绝，在 ask 下合并为一次审批，在 auto-approve 下也必须人工确认。原本允许的 read 同样可以要求审批。无交互通道时拒绝。内置策略用现有 ApprovalBroker 关联具体调用、参数预览和请求 ID，文件变更沿用原有审批状态核对。SDK 自定义可信策略须读取 ToolContext.required_approval，在获得真实单次批准后返回 PermissionDecision(True, user_approved=True)。只返回允许或没有配置策略都无法满足强制审批。框架依赖可信策略如实报告结果。

### 上下文与压缩

```python
from agent_harness.core.messages import SystemMessage, TextBlock
from agent_harness.hooks import BeforeCompactionResult, TransformContextResult


def inject(event, ctx):
    hint = SystemMessage(content=[TextBlock(text="Report unresolved tests.")])
    return TransformContextResult([hint, *event.messages])


def guide(event, ctx):
    return BeforeCompactionResult("Preserve unresolved test failures.")
```

在 setup 中分别注册 transform_context 和 before_compaction。每个转换输出都重新校验消息、身份和工具配对。可注入临时系统、用户或自定义消息，可删除完整工具批次，可转换工具结果的可见文本。禁止新增或改写助手消息、provider_data 和历史摘要，禁止伪造工具结果或改变调用身份、错误标志。被过滤掉的 ID 在同一转换链中禁止复用。

候选转换后执行应用 transform_context 和 convert_to_llm，随后校验模型消息、添加应用提示并估算预算。应用的可信过滤器应覆盖自定义消息的转换路径。Responses 原始项继续按前缀摘要和内容一致性判断能否回放。查询、压缩和 Steering 复检可以重复执行转换。应避免不可重复的外部操作和嵌套查询。候选变化不会自动写入正式历史，也不需要加载完整原始历史。

手动、阈值和溢出恢复压缩共用摘要入口。仅从已经过滤的投影中按原始身份选取摘要材料。基础摘要通过容量检查后才调用指导 Hook。每条最多 2048 字符，空白或过长则忽略。按注册顺序作为 optional_extension_guidance 数组送入摘要输入，与核心要求和用户 summary_guidance 分开。整组指导超过已知容量则丢弃可选部分，保留必要内容。摘要保护、配对、缩减和可靠提交规则继续生效。改写的可见文本、临时指导或模型对这些信息的复述可能进入后续持久化摘要。

### 超时和取消

AgentConfig.hook_timeout 默认为每个处理器 10 秒，独立于模型请求超时、工具 Handler 超时和审批等待时间。没有新增全局 Run 期限。同步函数在事件循环线程执行，超时只能在其返回后判定。异步取消是协作式的，阻塞或拒绝退出的可信代码可能推迟整个 Agent 的释放。不要吞掉 CancelledError，不要启动脱离管理的任务。

取消沿用原有运行或维护任务。等待工具检查或审批期间取消的调用归入尚未执行，已启动但结果不确定的调用仍按 execution_unknown 处理。恢复不重放 Hook 或工具。支持的控制点仅限上表四项，未提供结果覆盖、无条件放行、外部命令 Hook 或并行优先级。显式技能可由 before_run 在读取正文前按 skill 名称拒绝。自动加载经普通工具 Hook 和审批。详见[技能说明](skills.md)。

当前任务的文本、身份和次序在每次模型请求前校验。可在历史和技能正文上脱敏，但删除或改写当前任务会使请求停止。若要拒绝任务，请使用 before_run。before_tool_call 只控制工具路径，显式技能任务由 before_run 检查。两种路径均受应用选择及已知凭据检查约束。
