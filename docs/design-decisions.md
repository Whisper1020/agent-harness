# 关键设计取舍 · Phase 21.1

审查基准 `60b7395` 加 [21.1 最小修复](final-validation.md)。下面按当前实现分析问题、替代方案和代价。除明确引用的实验外，解释是从代码推导的工程判断，不能视为当时作者的原话或已跑过的方案对比。阅读时可配合[执行链路](core-execution-flows.md)中的中断点。

## 一　从模型输出到正式状态

### 01　为什么统一消息模型

直接让各层收发供应商 SDK 对象，接入新协议就会牵动工具、会话和 UI。框架用标准消息和内容块表示可见内容，把私有回放信息放进 ProviderMessageData。这样同一个 Loop 能验证工具 ID 和顺序，切换模型时也能保留可见历史。代价是每个适配器都要处理专用字段、签名和不支持的内容，协议交集会限制能力。

[消息定义](../src/agent_harness/core/messages.py) · [回放条件](../src/agent_harness/llm/history.py) · [跨协议测试](../tests/test_phase15.py)

### 02　为什么拆开 Message、AgentState 和 Event

如果把每个增量都当成消息，截断的工具参数就可能进入下次请求。当前实现让 Message 表达正式历史内容，AgentState 保存运行占用、有效消息和草稿，Event 传递观察快照。观察者抛错不会把已提交消息撤销。成本是深拷贝和界面同步，显示进度可能落后于实际状态。

[状态](../src/agent_harness/agent/state.py) · [事件](../src/agent_harness/agent/progress.py) · [生命周期](../tests/test_agent_lifecycle.py)

### 03　为什么以流为主接口

只等待一次完整响应会延后显示、提交反馈和取消处理。ModelClient.stream 统一上报起始、增量和终态，complete 也消费该流。Loop 在终态取得 Usage，关闭流后才决定提交。代价是必须维护内容索引、停止原因和取消清理逻辑。收到终态就取消时，费用可能已经确认，消息却未提交。

[客户端](../src/agent_harness/llm/client.py) · [流处理](../src/agent_harness/agent/loop.py) · [终态取消测试](../tests/test_phase156.py)

### 04　工具副作用未知时为何不自动重试

直接从上个调用重新开始，可能重复写文件或发起外部操作。框架在执行前记录启动，随后提交结果。只见启动记录时要求核实外部状态并确认，再补交错误结果。只有目标系统支持可靠幂等键或可核实事务结果时，全自动重试才有更强依据。当前代价是人工判断和逐条补交，无法提供跨系统恰好一次执行。

[恢复算法](../src/agent_harness/agent/recovery.py) · [二次中断测试](../tests/test_session.py)

## 二　如何让长任务继续运行

### 05　为什么会话选 JSONL

本地会话的主要操作是按时间追加，再按父链读取。逐条日志支持保留不同分支、对照启动与提交顺序，并用偏移定位正文。数据库方案能提供更强的并发查询和多记录事务，但需要定义完整表结构与迁移。当前方案承担单写者、全文件启动扫描和索引发布失败后的重新打开成本。一次 fsync 只涉及已写日志，无法和外部工具组成事务。

[存储](../src/agent_harness/session/storage.py) · [字节索引](../src/agent_harness/session/index.py) · [长历史测试](../tests/test_history_storage.py)

### 06　为什么保留原始历史和有效历史

直接覆盖旧对话可以减少内存，却失去了核查调用关联、分支和原始用户证据的能力。当前把摘要和保留 ID 写成新的压缩记录，按分支投影工作列表。恢复读取原始路径位置，模型读取过滤后的有效内容。代价是必须维护父链、摘要前驱、身份和两种位置，不能再用工作列表下标恢复历史。

[ActiveHistory](../src/agent_harness/agent/context.py) · [有效投影](../src/agent_harness/session/manager.py) · [回归](../tests/test_effective_history.py)

### 07　为什么工具绑定到一次请求

若每次执行都查询最新注册表，工具搜索可能给同一条回复中的其他调用意外放权。RequestSnapshot 固定实际定义和允许对象，执行时继续检查连接、参数和策略。它能拒绝同名替换和过期绑定。代价是新工具通常要等下一轮，运行内需要保留快照和待激活表。

[暴露管理](../src/agent_harness/tools/exposure.py) · [协议投影](../src/agent_harness/llm/functions.py) · [请求测试](../tests/test_exposure_wire.py)

### 08　为什么支持动态工具发现

全量直接提供能缩短选择路径，但大目录每轮重复发送 Schema。Deferred 只声明搜索入口和已选工具，按预算加载。代价包括搜索往返、遗漏和误选。Phase 16 正式 100 工具条件下，43 对 Token 降 64.75%，严格通过却由 15/44 降至 9/44。对小而稳定的高频工具集，直接提供仍有优势。

[搜索入口](../src/agent_harness/tools/exposure.py) · [工具暴露测试](../tests/test_tool_exposure.py) · [正式对照](phase16.4.md)

### 09　为什么用 BM25F

工具名、参数和描述对意图匹配的重要性不同。现有实现先查精确名和服务限定，再按字段长度归一、权重、词频饱和与逆文档频率排序。相较引入嵌入服务和向量索引，词项方案可以在本地直接随可用目录重建，便于解释某个匹配。它依赖命名质量和别名，弱于部分语义改写。没有向量对照实验。Dev 中可见目标增多的同时，总 Token 增加了 20.60%。

[SearchIndex](../src/agent_harness/tools/search.py) · [范围检索回归](../tests/test_phase17_discovery.py) · [实验](phase17.md)

### 10　为什么区分高低水位并防抖

单一阈值下，略微压缩后新增一轮结果就可能再次越线。当前以高水位触发、按低水位估计保留空间，同时预测收益并识别几乎未变化的失败前缀。紧急溢出另有恢复路径。估算可能偏差，摘要仍可能丢信息。历史 Dev 的摘要请求从 31 次减至 17 次，两组严格通过都只有 2/8，不能把完整成本差归给一个条件。

[CompactionPlan](../src/agent_harness/agent/planning.py) · [规划回归](../tests/test_phase17_planning.py) · [对照](phase17.md)

### 11　为什么长期记忆选 SQLite

记忆需要按作用域查询、随时撤回、校验修订和阻止重复新增。只追加笔记会让冲突、版本和删除抑制都依赖应用扫描。SQLite 支持本机事务与唯一索引，来源、变更和墓碑可分开管理。代价是写竞争、迁移和作用域绑定，基础词项检索也不能保证语义完整。

[SQLiteStore](../src/agent_harness/memory/store.py) · [MemoryManager](../src/agent_harness/memory/manager.py) · [存储测试](../tests/test_memory_store.py)

### 12　为什么区分 Skill、Memory 和 Extension

把所有辅助内容常驻系统提示，会混淆事实、任务指导和可执行能力。Memory 以来源及修订管理知识，Skill 在当前任务加载指令，Extension 通过可信 Python 注册工具、命令和回调。Hook 可收紧行为，普通事件供观察。分离后可分别撤回、清理和控制预算，代价是多个生命周期要协调。导入可信 Python 自身已有系统权限。

[技能运行时](../src/agent_harness/skills/runtime.py) · [扩展绑定](../src/agent_harness/extensions/manager.py) · [Hook 测试](../tests/test_hooks.py) · [记忆测试](../tests/test_memory_extraction.py)

## 三　并发、协作和文件集成

### 13　为什么模型通过 Tool Calling 委派

从自然语言约定直接启动后台任务，难以可靠地关联参数、权限、委派结果和回收时机。spawn_agent 复用标准调用链，先登记 ID，正式结果提交后才调度。wait_agents 和 cancel_agent 绑定同一个父 Run。代价是额外推理轮次、只允许一层和有限的后台审批。可信 SDK 也可直接取得批次。

[委派工具](../src/agent_harness/subagents/tools.py) · [调度](../src/agent_harness/subagents/manager.py) · [提交失败测试](../tests/test_subagents.py)

### 14　为什么独立设置 WorkflowRunner

只给父模型一个委派工具，无法保证特定步骤、合法转交、汇总顺序和必需角色全部完成。WorkflowRunner 将固定流程和受校验建议映射到同一调度器，应用可单独约束流程轮数与任务预算。代价是多次角色运行和严格输入格式，动态角色也可能主动失败。

[编排器](../src/agent_harness/orchestration/runner.py) · [决策](../src/agent_harness/orchestration/dynamic.py) · [真实失败与复验](phase19.md)

### 15　为什么 SharedState 由宿主统一写入

让各个子任务同时写共享对话，角色容易读到兄弟任务的中间数据，引用关系也难以验证。宿主只发布校验后的 CollaborationMessage 和 Artifact，保留生产任务、来源、版本与父产物。这样能按声明顺序汇总并限制可见范围。代价是通信需要宿主转交，长正文还可能超过投影上限。

[状态写入](../src/agent_harness/orchestration/state.py) · [跨流程引用和修订测试](../tests/test_orchestration.py)

### 16　为什么共享写入不依赖 Git

普通目录也有独立生成两份文件的需求。为每个任务强制建仓库与分支会引入额外依赖，并改变用户目录。共享模式只申请范围、绑定工具和记录变更。代价是文件直接落盘，成功和失败写入无法整批撤销。需要隔离提交时才显式选 Worktree。

[资源申请](../src/agent_harness/workspaces/manager.py) · [test_no_git](../tests/test_workspaces.py)

### 17　为什么范围、锁和版本戳缺一不可

只锁写入瞬间仍允许两个任务基于同一旧内容编辑。只做版本校验也不能防止检查后发生并发修改。范围占用拒绝重叠任务，路径锁保护受管临界区，独立版本戳拒绝过期读取与审批。折叠键只用于保守查冲突。代价是可能拒绝本可共存的路径，外部进程也不受锁约束。

[范围和文件锁](../src/agent_harness/workspaces/locks.py) · [读写复核](../src/agent_harness/tools/builtins/__init__.py) · [Unicode、父子版本与取消回归](../tests/test_workspaces.py)

### 18　为什么集成使用独立工作树

若直接在用户分支串行合入，第二项冲突会把用户留在半完成状态。独立集成从受管基准开始，核对变更、按声明顺序挑选，失败时保留成功前缀，必要时只返工一次。固定测试检查合并后行为。代价是额外磁盘、Git 元数据操作与清理责任。语义冲突可能漏检，测试命令也可能产生副作用。

[提交核对](../src/agent_harness/workspaces/git.py) · [集成](../src/agent_harness/workspaces/integration.py) · [案例 C](../examples/workspaces.py)

## 四　如何验证上述选择

### 19　为什么独立建设评测框架

仅记录最终答案无法判断模型是否实际调用工具、状态是否正确、失败重试消耗多少。evals 作为 SDK 调用方独立管理任务、运行夹具、评分、请求证据与恢复。冻结计划使对照条件可核查，Minimal 对照可以单独研究运行时开销。代价是保持数据、评分器和源码身份一致需要维护，多次重复和派生题也不能当作独立样本。可靠试验只重启隔离夹具，真实用户文件操作继续使用第 04 节的恢复规则。

[执行器](../src/evals/runner.py) · [可靠执行](../src/evals/reliable.py) · [配对统计](../src/evals/metrics.py) · [正式评测测试](../tests/test_eval_formal.py)
