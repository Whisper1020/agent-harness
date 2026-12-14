# Tool Discovery 示例

在仓库根目录运行。前两条命令无需 MCP SDK、网络或模型密钥。

```powershell
python -X utf8 -m examples.tool_discovery_demo.run_demo
python -X utf8 -m examples.tool_discovery_demo.benchmark
python -X utf8 -m examples.tool_discovery_demo.run_demo --mcp
```

运行 `python -X utf8 -m examples.tool_discovery_demo.relevance` 可在无 MCP SDK、无模型的环境下评估多服务搜索。它对比固定查询的预期集合和实际返回集合，输出完全匹配数、命中数、多余候选数、遗漏数及每条结果。计时为 5 轮平均单次检索耗时的中位数，不含目录构建。

基础 Demo 在正式 Agent 中使用脚本模型，current_unit 直接可见，multiply、add 按需发现。hidden_multiply 已启用但隐藏，disabled_multiply 仅注册。三轮依次搜索、计算、根据工具结果回答 56088。MCP 版连接现有 calculator 的 stdio Server，使用隔离临时目录和自动允许策略。

基准在注册结束后预热一次，取三次测量中位数。请求大小按紧凑 Chat Completions tools 数组的 UTF-8 字节数统计。输入估算累加所有普通请求，搜索耗时从 ToolCallStart 到 ToolCallEnd，任务耗时是 Agent.run 的墙钟时间，不含注册和外部推理。模拟规模不代表实际 API 上限。

`python -X utf8 -m examples.tool_discovery_demo.verify_live` 是显式付费验收，需要官方模型凭据、示例配置和 MCP SDK。使用本地临时目录、合成数据与审批测试，分别打印实际工具调用、可见名称、Usage 和耗时。缓存字段为空表示服务未报告。
