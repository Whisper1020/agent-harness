# 离线 Memory SDK 示例

## Phase 14.3–14.4 自动提取

```powershell
python -X utf8 -m examples.memory_demo.extraction_demo
python -X utf8 -m examples.memory_demo.evaluate_extraction 1000 10000
```

第一个命令在隔离目录创建真实 Session A 和 B。模拟模型故意多提候选。5 个 Run 只触发一次提取和一次比较，检查两条新增、重复、冲突、跨会话注入、删除以及 Fork 后的防恢复。没有启用 write_memory。

第二个命令用 60 条中英文合成输入比较逐次、过滤后逐次、批量、批量加整合。前三种在内存模拟证据校验和精确去重后的新增，第四种走正式会话和 SQLite。24 条正例覆盖项目事实、稳定流程和纠正，36 条负例包含拒绝、临时要求、敏感信息、无关对话、重复和冲突。默认使用模拟模型，`estimated_*` 是估算值，耗时只包括模拟请求。

`candidates` 按提取返回的证据标识去重计分，重试中的重复候选只在 `raw_quote_count` 累加。无法核对的引用统一归为 `unsupported`。`writes` 按数据库最终记录计分。Precision 为正确命中数除以该层总数，Recall 为正确命中数除以 24。重复率按该层总数计算，错误候选率和错误写入率分别以 36 条负例为分母。`conflict_overwrite` 只检查冲突出现前已存在的原记录，须结合 `protected_records` 和误写清单判断。模拟结果只验证流程，真实模型需独立测量。

可选数字参数复用 Phase 10.3 数据生成器，对已压缩的历史测试普通 Run 回读次数、轻量引用大小、启动补偿时的 Python 增量峰值和记录读取次数。发出请求前和正式新增前分别核对用户消息及完成记录，总计四次定位读取。另一次启动验证已处理引用不会重发。耗时包括新建会话和调度，不含生成或完整恢复旧 Session 的时间。

Phase 14.2 增加两个独立命令。使用临时 SQLite，运行期示例会在临时目录创建真实 Session。模型由脚本模拟，确认和拒绝由测试 Broker 执行。

```powershell
python -X utf8 -m examples.memory_demo.runtime_demo
python -X utf8 -m examples.memory_demo.evaluate
```

runtime_demo 展示跨会话、工具调用、审批、失效过滤和禁用行为。evaluate 使用固定目标对照关键词选择结果，并对三档数据量分别测量五次中位数。first_ms 和 later_ms 仅衡量记忆请求准备，包含线程切换、版本复核及预算计算，不含模型调用和其余 Agent 开销。

## Phase 14.1 存储示例

在可编辑安装项目后，从仓库根目录执行。两个命令使用各自的临时目录，不访问正式记忆库或 Session，无需 MCP、网络或模型密钥。

```powershell
python -X utf8 -m examples.memory_demo.run_demo
python -X utf8 -m examples.memory_demo.benchmark
```

第一条命令演示用户与项目写入、跨实例重开、两个项目的可见范围、重复与过期更新、关键词检索、置顶、归档、删除和 Markdown 视图。输出 A–H 八个步骤，ID 和时间每次不同。原始 Session 保持不变另由 `tests/test_memory_integration.py` 使用真实本地会话和 Fork 验证。

第二条命令为 100、1,000、10,000 条短记录分别建库并输出 JSON 行。写入计入构造候选，每批 100 条。重开含读取首条，ID、唯一错误码检索和中间页 25 条的读取均取五次中位数。更新与删除计单次，同时检查记录数量、数据库完整性与外键。耗时受文件系统、缓存和负载影响。

运行时请保留 Python 断言。参见[数据模型、接口和删除边界](../../docs/memory.md)。
