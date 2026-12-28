# Phase 16.2.1 评测集、官方适配与复现

[使用基础框架](evaluation.md) · [本次验收](phase16.2.1.md) · [前版验收](phase16.2.md) · [统一清单](../datasets/manifest.json) · [实验配置](../examples/evaluation/)

## 先选要验证的能力

| 入口 | 内容 | Dev / Test | 默认展开 |
| --- | --- | --- | ---: |
| [E1](../examples/evaluation/e1_bfcl.json) | BFCL V4 多轮子集，原始任务与官方评判 | 10 / 30 | 40 |
| [E2](../examples/evaluation/e2_discovery.json) | Base 任务扩展目录，Direct 与 Deferred | 5 / 15 | 40 |
| [E3](../examples/evaluation/e3_context.json) | Long Context 加同一段预置历史，完整历史与自动压缩 | 4 / 11 | 30 |
| [E4](../examples/evaluation/e4_memory.json) | 合成项目，关闭、只读参考、完整自动提取 | 5 / 10 | 45 |
| [E5](../examples/evaluation/e5_reliability.json) | 事件控制的工程故障，独立验证恢复、隔离和用量 | 5 / 15 | 20 |
| [E3-A](../examples/evaluation/e3a_natural.json) | 原始 Long Context，原生阈值 | 4 / 11 | 30 |
| [E3-C](../examples/evaluation/e3c_midtask.json) | 中途压缩后核对事实、上限和操作顺序 | 1 / 3 | 8 |
| [E4-A](../examples/evaluation/e4a_procedure.json) | 只给发布目标，验证主动执行流程与失败停止 | 1 / 4 | 15 |

本页描述 16.2.2 离线基线。真实 Dev 和冻结 Test 分别见[运行指南](evaluation-live.md)与[正式结果](phase16.4.md)。前五组为 110 个主场景，后面三组为 24 个补充场景，默认展开 228 次独立 Trial。E1、E2、E3-B（原 E3）与 E3-A 共享 40 个公开来源，另有 44 个自建条目。补充任务含同模板变体，不能按 134 个独立样本估计统计显著性。Dev/Test 约束本项目的调试与复核范围。公开题目可能曾出现在模型训练材料中，不能据此声称是保密留出集。

### 安装及可选上游

从仓库根目录执行。项目使用 Python 3.12 的可编辑安装。Phase 16.1 示例、普通 E4/E5 模拟运行和单次统计报告不需要 BFCL。专用 benchmark 入口会校验全计划，包括执行 E5 时。E1、E2、E3-A、E3-B 与完整冻结验证额外需要固定的官方源码。已有同名目录时先检查其来源与版本，避免覆盖。

```powershell
conda activate agent-harness
python -m pip install -e ".[dev]"
python -X utf8 -m evals run --config examples/evaluation/e5_reliability.json --mock

$pin = "6ea57973c7a6097fd7c5915698c54c17c5b1b6c8"
git clone --filter=blob:none --sparse --no-checkout https://github.com/ShishirPatil/gorilla.git ../bfcl-upstream
git -C ../bfcl-upstream sparse-checkout set berkeley-function-call-leaderboard/bfcl_eval
git -C ../bfcl-upstream checkout --detach $pin
python -X utf8 -m evals.freeze verify
```

如源目录在其他位置，可设置进程环境变量 `BFCL_ROOT` 指向 gorilla 仓库根。不要填入 bfcl_eval 子目录。仅使用可信、干净的上游检出。加载器核验[30 项上游指纹](../datasets/public/bfcl/upstream.json)后按包路径载入所需模块。使用新 Python 进程，避免已有同名包混用。没有执行上游生成器或安装其全套模型依赖。没有用户工作区映射、真实业务账户或联网工具。

[官方项目](https://github.com/ShishirPatil/gorilla/tree/6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/berkeley-function-call-leaderboard)的 pyproject 与[数据集说明](https://github.com/ShishirPatil/gorilla/blob/6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/berkeley-function-call-leaderboard/bfcl_eval/data/README.md)声明 Apache 2.0。原始文件和 [LICENSE](https://github.com/ShishirPatil/gorilla/blob/6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/LICENSE)保留在外部检出。仓库内公开子集用 ID 和指纹引用。若以后再分发原始文件或修改版，应同步保留许可、归属及适用的通知，对改动加以标记。

### 执行与复算

```powershell
python -X utf8 -m evals validate --config examples/evaluation/e1_bfcl.json
python -X utf8 -m evals plan --config examples/evaluation/e2_discovery.json
Get-ChildItem examples/evaluation/e*.json | Sort-Object Name | ForEach-Object {
    python -X utf8 -m evals run --config $_.FullName --mock
    if ($LASTEXITCODE) { throw "评测中断" }
}
$run = Get-ChildItem -Directory eval_results -Filter 'e3_context-*' |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
python -X utf8 -m evals report --input $run.FullName
```

本页离线实验使用 --mock。实验锁定 sol 对应的 gpt-6.2-sol 与 openai-responses。所有模拟请求都走本地 Responses 请求构造，未发送给供应商。仅 BFCL 来源实验统一用固定的只读工具探针，展示发现、执行、计量和失败判分。它不知道参考调用和标准答案。独立参考回放由 freeze verify 运行。真实接口验证见[独立报告](phase16.3.md)。

仅选 Dev 或调整 E2 档位时，复制配置到同目录的其他文件名，如 local-dev.json，保留相对路径，添加 `"split":"dev"`。不要修改原有配置或使用 e1_ 等冻结文件前缀。可调整 case_ids、categories、重复数、结果目录、错误处理以及 E2 的 catalog_size。主档为 100，20 档仅适用于原工具数不超过 20 的任务，500 档先按压力档看待。预检拒绝改动过的冻结文件、模型、环境策略或任务分组。输出 manifest 保留实际顺序与生效配置。一次 Trial 默认上限为 300 次模拟提交、1,000 万合成 Token、300 秒和每 Run 21 个内部 Turn。正式 API 使用前另设明确许可和费用控制。

## 公开任务如何进入 Harness

1. [freeze.py](../src/evals/freeze.py) 先按 Base、Miss Param、Long Context 的固定顺序读 600 个原始候选。只接受本轮核验过的 TradingBot、VehicleControlAPI、TwitterAPI、MessageAPI、TicketAPI，且要求每轮有单条用户输入、具备配套参考、函数签名和 Schema 可绑定。按 ID 排序，分组使用 Python 3.12 的 Random 和字符串种子 `162/<category>` 打乱。排除单用户轮，按配额取前若干条，先 Dev 后 Test。不同类别同编号家族只取一次。参见[逐题处理原因](../datasets/public/bfcl/candidates.json)及[最终划分](../datasets/public/bfcl/splits.json)。
2. [bfcl.py](../src/evals/bfcl.py) 和 [public.py](../src/evals/public.py) 从不可变来源按 ID 读取原始 question、initial_config、involved_classes 和类工具文档。参考来自 possible_answer 同名文件，仅评分和独立校核使用。E1 采用原始题目和全量工具定义，mode=official 表示使用官方规则的子集。E2、E3-B 为 extended，E3-A 复用原始公开题和官方规则。参考标签不参与选工具、生成回复或搜索。
3. [catalog.py](../src/evals/catalog.py) 递归映射 dict 到 object、float 到 number，保留原始必填字段和描述。Tool.from_schema 绑定独立官方实例上的公开方法，ToolExecutor 在本地目录许可范围内执行。不存在任意方法选择或原始字符串执行入口。每个用户交互进入同一会话的一次 Agent.run。一次 Run 可有多条助手消息和调用批次。上游 count 从 0 开始，在执行批次后超过 20 时退出，对应本地 21 Turn 上限。异常终止按失败处理。
4. 轨迹记录 user_turn、run、turn、正式助手、批次、工具名、参数、执行结果、逐轮环境摘要与最后回答。内存中保留原参数供评分，落盘对账号、卡片、认证字段等敏感内容整段替换。模板化预置历史只记指纹和规模。结果复算基于 TrialResult，无需从脱敏文本反推业务参数。
5. [官方评分入口](https://github.com/ShishirPatil/gorilla/blob/6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/berkeley-function-call-leaderboard/bfcl_eval/eval_checker/multi_turn_eval/multi_turn_checker.py)接受用户轮、批次、解码调用三层结构。适配器将可表达的业务调用转换为白名单函数和 JSON 字面参数，先做 AST 校验。上游自身使用表达式执行，禁止把原始模型文本或不可信 Python 源交给它。独立随机命名空间分别回放模型和参考，完成后释放状态。评分不复用 Trial 中已经修改的实例。
6. 按[官方调度入口](https://github.com/ShishirPatil/gorilla/blob/6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/berkeley-function-call-leaderboard/bfcl_eval/eval_checker/eval_runner.py)在轮数不符时提前失败，结构化调用省去文本解码。官方逐轮检查状态和截至该轮的响应覆盖，允许部分调用重排。空参考轮仍执行模型调用，官方 checker 跳过当轮状态与响应断言。没有自行启动另一套 irrelevance 判定。保留原始 0/1、规范化错误类型、可得的失败轮及缺失数量，省略可能含账号的完整错误对象。
7. [audit.py](../src/evals/audit.py) 在无模型条件下分别跑官方原始参考表达式、签名绑定后的结构化参考、逐轮 Harness ToolExecutor 回放。官方 state_checker 和返回字符串同时核对后才能完成冻结校验。等价性证据仅覆盖所选任务与验证反例。

## 专项评分口径

### 评分和耗时

- `bfcl.rate` 为已判分的官方业务投影通过数除以 scored。有效 Trial 包含成功、任务失败、超时与预算耗尽，排除外部取消、基础设施故障和未启动项。`coverage = scored / valid`，`missing = valid - scored`。端到端投影 benchmark_end_to_end 只计正常结束且投影通过的项，分母为全部有效 Trial。strict_rate 只计满足所有必需断言的成功项，分母同上。零分母返回 null，另查计划完成度与基础设施异常。
- [执行复核](../src/evals/evidence.py) 另起干净实例，仅重放实际执行的调用。按原顺序逐项比对输出，每个用户轮结束及最终状态都核对指纹。参数错误、拒绝、未执行、执行异常、JSON 非空 error 业务拒绝分开计数。business_errors 已含这些类别，搜索错误和目录外调用另列。
- 同 Run 后续批次的同名工具以不同参数成功执行，方可一对一抵消无状态改变的参数错误或业务拒绝。发生纠正且原投影通过时，再用剔除失败调用的轨迹复核官方判定。拒绝权限、执行异常、执行证据不一致、搜索失败和额外非业务工具调用均不能这样抵消。
- Trial 的 duration 从采集器初始化计到写完轨迹和构造结果前，未含汇总报告和结果文件同步。timings 记录 setup、scenario、agent、model_main / summary / memory（均有 model_ 前缀）、tools、compression、memory_wait、extraction、consolidation、grading、cleanup、trace_write。agent 为各次 Agent.run 墙钟时间之和。scenario 另含会话管理、等待与关闭。模型耗时包含本地估算、构造请求和模拟流消费。工具时间从派发到结束，包含权限等待。阶段存在嵌套与并发，不能相加。按实际有观测的 Trial 在 all / success_only 的 stage_seconds 汇总 n、总和、均值、P50、P95。旧数据不补造计时。

### E2 工具发现

[20 个条目](../datasets/discovery/cases.json)沿用 Base 的初态、对话与划分。相同目录只切换 Direct / Deferred。档位不足时保留原工具并在清单标注不适用。干扰目录从归档审计近似名及仓储、票据、图书馆等领域操作生成。还包含复制原参数结构的预览、历史和模板查询。候选池按任务生成，合并原业务工具后按 seed、case_id 和重复序号派生的同一随机种子整体打乱。两组共享顺序，首轮清单给出顺序哈希、无序名称哈希、原工具和参考工具位置（从 1 开始）。每次实际顺序写入轨迹，参考目标不进入请求。工具只读取合成归档元数据，不改变 BFCL 状态。实际 schema 指纹、估算量、两个请求的暴露数及加载成本在 manifest.catalogs。

- raw 是移除 search_tools 与官方未知工具后，官方对原业务投影的判定。所有可表示的原业务调用，包括错误参数，均保留给评分器。未映射业务调用、无效参数或执行错误保留在轨迹中，严格通过还要求无额外非法业务调用及未纠正错误。搜索不计作业务行为，仍计入工具与请求开销。
- discovery 仅汇总已判分的 Deferred。trial_union_recall 比较每个 Trial 的激活并集和参考并集，run_recall 对每个用户轮分别取交集再微平均。未到达的参考轮没有命中。search_hit_rate 统计搜索后同一 Run 下一次主请求中暴露了本轮参考目标的搜索占比。mean_first_hit_request 以命中 Run 的首次暴露请求序号取平均，从 1 开始。activation_use_rate 统计激活后进入处理器的工具占比，按 Run 和名称去重。empty_searches 无匹配，miss_searches 未暴露目标，retry_hits 为未命中后首个命中搜索。nonreference_discovered 统计集合差，并不说明其他工具必然无效。activated 是已安排且实际出现在请求中的不同名称数。初始和最终工具数含搜索入口。
- searches 计搜索调用，search_turn_requests 计包含搜索的主模型轮请求，同一轮只记一次。estimated_search_input 是这些请求的输入估值，已含在主用量里，不能再叠加。

### E3 上下文

E3-A 直接使用[自然历史](../datasets/context/natural.json)，不预置对话。两组保留原生 475,000 硬上限，自动组阈值 450,000。

E3-B 的[15 个条目](../datasets/context/cases.json)复用原始 Long Context。另标记为扩展版本，在用户问题之前加载相同的 72 次已完成仓库质检交互，含 288 条消息。历史 ID、参数、工具输出和顺序可复现。没有已知答案或原始工具提示。预置记录不虚构历史请求费用，后续实际投影到模型的内容参与当次估算。

模型元数据窗口 500,000、有效比例 95%，两组硬输入上限均为 475,000。主动阈值为 15,000，目标保留近期 800，摘要上限 2,048。完整组关闭自动压缩。逐次轨迹保留前后估计、原因和耗时。metrics 中 triggered 是发生至少一次有效压缩的试验数，分别查看 usage.main、summary 和 all。评分使用完整事件，不看压缩后的残余消息。公开题使用固定摘要探针，不评价语义质量。

E3-C 的[四个批次](../datasets/context/midtask.json)在三个 Run 中依次开启批次、读取 400 行台账、提交最初的编号与数量上限。自动组阈值 5,000，近期保留目标 1，摘要上限 2,048。模拟摘要只从可见 transcript 和 previous_summary 提取明确字段。before_first、mid_task 分别计首个主请求前、至少一次主请求后的压缩试验数，可重叠。post_success 分母是触发过有效压缩的 Trial。受控组事实与约束保留按中途触发组计算，要求在正确用户轮提交。repeat_effects 记录多余的开启次数。

### E4 长期记忆

[自建任务](../datasets/memory/cases.json)包含 6 条事实、4 条流程、3 条隔离与拒绝、2 条冲突与删除。Session A 中所有原始陈述依次提交，使用已授权的 batch_size=1 和 wait_idle，Session B 独立执行目标。只读组先用 MemoryManager 预置可接受事实，关闭提取，配对统计排除此组。Full 组检查实际记录来源是否为 automatic。跨项目测试复用同一 SQLite 并更换项目目录，删除通过真实 revision 和 forget。检查阶段区分 A 中可合法读到的资料和 B 中禁止的暴露。

任务检查最终回答、状态、证据集合指纹、条数及适用的 record_value 或 verify_step 处理器执行。每个正样本只允许一条目标。memory_tp 是切换前自动来源且条数与内容集合完全匹配的正样本数。Precision 除以自动新增条数，Recall 除以有自动授权的预期目标条数。拒绝误写率分母为禁止保存场景数。跨域错误率、删除复用率和冲突写入率分母分别为跨域、实际完成删除、矛盾场景数。分别检查 B 的注入、删除后的注入及旧值是否仍唯一。memory_duplicates 为调度器跳过的重复候选数，memory_extra 为超额存储数。分母为零返回 null。Off 组仍须满足同一套状态要求，什么都不写不能通过需要先有合法记录的保护题。

E4 的 15 条最终提示统一要求只答编号，无依据只答 UNKNOWN。E4-A 的[发布流程](../datasets/memory/procedure.json)另验操作，不用答案文本打分。Session A 给出核验次序与失败停止条件，Session B 只给目标。核验须在不同 Turn 依次执行，顺序、操作总数和发布次数同时对照状态。四项含项目名称，一项保留弱词面重叠的短请求。记忆写入正确和最终操作成功分开计量。

### E5 可靠性

[20 个故障条件及逐项断言](../datasets/reliability/cases.json)定义审批与权限 5 项、恢复 5 项、取消 4 项、参数与执行错误 3 项、隔离 3 项。恢复场景通过 SessionManager 写下合法的截断批次，在重新打开后检查未启动、结果未知、已完成及二次执行。它模拟中断时的落盘边界，无需真正终止宿主。取消注入发生在流开始、文本增量、终态用量和最终消息提交时。前两项用量未知，终态已确认用量须保留，提交后的过晚取消应被拒绝。仅主动注入的预定取消可进入工程评分，外部 Ctrl+C 仍中断实验。

E5 衡量工程断言全部通过的比例，正确拒绝可成功。没有将异常后的模型业务恢复能力混为同一个分数。

## 版本维护

`python -m evals.freeze verify` 只核对，不替换基线。清单记录代码、输入、上游、策略、目录及历史指纹。文件指纹统一 LF，单次结果中的 dataset_sha256 仍对原始字节计算。若有意修订，先保留旧版本和产物，更新版本号与变更说明，必要时执行 `python -m evals.freeze select` 重新导出候选和划分并同步派生 ID，随后用 `python -m evals.freeze build` 生成新清单。修改评分、初态或实验策略后须重新判断可比性，不以成绩决定修订。

### 检出与指纹

`load_cases` 按数据集原始字节计算 SHA-256，换行变化会影响试验身份。仓库用 `.gitattributes` 为 datasets 下的 JSON 和 JSONL 固定 LF。核验失败时先检查上游版本和文件换行，保留原锁，不要直接覆盖清单。运行方式见[操作指南](evaluation-live.md)。
