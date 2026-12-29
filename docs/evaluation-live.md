# Phase 16.3–16.4 真实 Dev 与正式 Test 指南

> Phase 17 延用 Dev 配置。下文的 formal verify 和正式 Test 命令仅适用于原始冻结源码。当前工作树请运行 `python -m evals.freeze verify` 及 `python -m pytest -q tests/test_eval_pilot.py::test_formal_plan_and_fingerprint`，分别核对冻结数据和两版源码。正式 Test 的源码锁仍会拒绝当前版本。不要重建既有冻结文件。详见[Phase 17](phase17.md)。


[实施与验收](phase16.3.md) · [评分规则](evaluation-suites.md) · [Dev 和 Test 配置](../examples/pilot/) · [正式计划](../datasets/formal-plan.json)

## 运行边界

沿用 Phase 16.2.1 的 16.2.2 数据。16.3.0 增加空参考轮、记忆正向和安全分项，固定评分输入及对照条件不变。只选择 E1–E5 的主场景，E3 是有预置历史的 E3-B。E3-A、E3-C、E4-A 留作离线补充。真实 Dev 实验明确选择 dev、live、balanced，并在命令行使用 --live。普通示例继续使用 --mock，不能通过命令行将模拟配置静默改成真实请求。通用入口对正式 Test 只允许 validate、plan 和指纹核验。单独执行冻结 Test 见下文。

环境为已安装的 Python 3.12、固定版本上游检出以及与 [providers.toml](../examples/providers.toml) 对应的 OpenAI 授权。运行器只解析进程环境或用户级 .agent-harness/.env 中指定的密钥。官方 Responses 地址、请求模型、供应商和凭据变量名均受限。不会将本机其他供应商、工具目录或实际项目会话转交模型。以下命令在仓库根目录执行。

```powershell
python -X utf8 -m evals.freeze verify
python -X utf8 -m evals validate --config examples/pilot/dev_e2.json
python -X utf8 -m evals plan --config examples/pilot/dev_e2.json
python -X utf8 -m evals run --config examples/pilot/dev_e5.json --mock
python -X utf8 -m evals.formal verify
```

下列第一条命令会发出付费请求，后续命令只处理已完成的实验。新实验创建独立目录，report 会重写该目录的派生报告。不要将复跑当成对原始结果的覆盖。

```powershell
python -X utf8 -m evals run --config examples/pilot/dev_e2.json --live
$run = Get-ChildItem eval_results -Directory -Filter 'e2_discovery-*' | Sort-Object LastWriteTime -Descending | Select-Object -First 1
python -X utf8 -m evals report --input $run.FullName
python -X utf8 -m evals.analysis $run.FullName
```

其他入口为 dev_e1、dev_e3、dev_e4、dev_e2_20、dev_e2_500、dev_e2_500_rest、dev_e5_stream。500 档首题和余下四题不重叠。主实验每条两次，两个工具规模补充每条一次，真实取消一次。命令行单个实验串行。不同实验可以并发，均使用独立环境，分组内固定种子 162 轮换策略顺序，再按配对块打乱。

## 观测与恢复

- [LiveClient](../src/evals/live.py) 委托 SDK 完成真实调用。请求使用原有 Responses 转换和授权机制，记录 UTC、阶段、模型、工具顺序、序列化定义字节数、HTTP 发起次数以及终态返回的 Usage。request_end 是用量权威来源，不能再叠加 Run、摘要、调度器或 E4 的分阶段小计。收集原始数值与缺失状态，不保存完整 HTTP 请求、响应头、私有推理或认证值。对可能拒答使用语言模式提示，不能作为正式拒答判定。
- 16.3.1 起，CLI 的 `--live` 默认走[可恢复 Runner](../src/evals/reliable.py)，模拟实验可加 `--reliable`。手工启动新实验仍创建新目录。以下为状态与恢复示例，最后一行在尚有未完成项时可能产生付费调用。

```powershell
python -X utf8 -m evals status $run.Name
python -X utf8 -m evals report --input $run.FullName
python -X utf8 -m evals run --config examples/pilot/dev_e2.json --live --resume $run.Name
```

- [基线配置](../examples/baseline/)与原 pilot 独立。恢复时使用创建目录的同一个配置和 Trial 计划。可靠模式按 Attempt 保存，`reliability.json` 同时提供首次有效数、重试数、所有尝试和最终有效样本的已知用量。常规 metrics 仅为最终投影。未提交尝试在恢复时确认中断。旧版 pilot.recover 和 pilot.summarize 只用于 16.3 的独立复测目录，不能叠加到本轮。详见[恢复协议](phase16.3.1.md)。
- 单轮 report 从 manifest 和 results 重建常规报告。analysis 还读取脱敏轨迹，逐项复核 request_end、HTTP、Usage、工具配对和运行次序，输出 study.json。旧版独立复测的多轮调用 `python -m examples.pilot.summarize <所有本轮运行目录> --output dev-study.json`，要求同时提供首次及对应的独立复测目录。组合视图 initial 保留全部首次记录，with_rechecks 仅补入首个可判分的同配置网络复测。所有尝试的实际投入另列 consumption。计费消耗不能只看补齐后的样本。
- E4 分别统计自动候选、正式记录、Session B 注入、操作及安全。候选匹配使用单条直接证据和目标内容指纹，每个目标至多记一次正确。安全约束与记忆建立独立，关闭记忆可以满足不泄漏约束，但缺少必要记录不能通过完整业务任务。M1 预置不计入自动提取，独立展示。
- 真实 Trial 耗时保留全流程与各阶段。缓存读取属于输入的子集，推理属于输出的子集，不重复加和。响应未给出的缓存创建值为未知。服务端缓存不受实验控制。总 Token 与平均值、每成功一次的总体消耗在输入或输出不全时置空，已知小计仍保留。完整重复任务才计算至少一次、全部通过与不一致。配对仅保留双方均有效且种子、初态相同的 case_id + repetition，右组减左组，零基线相对变化留空。禁止按成功率选择重跑项。

## 正式实验

[formal.py](../src/evals/formal.py) 只构造计划，校验 Test ID、策略、划分、重复、配对、运行参数和源码指纹。正式矩阵为 336 个真实主 Trial、18 个 20 工具补充、90 个 500 工具补充、45 个确定性 E5。未将 500 档混入 100 档主结果。任何改变文件、参数、评分或适用范围的修订都需先保留旧锁再审查，禁止用正式成绩反向选择实验。

16.4 运行与 [Test 报告](phase16.4.md)使用 [benchmark.py](../src/evals/benchmark.py)。formal-plan 的 plan_only 描述计划生成器。执行器另行重建完整计划并逐项比较配置、数据和执行顺序。下面前两条只读核验，第三条仅运行确定性 E5。核验需要与冻结时相同的源文件、BFCL 本地依赖及 Python 环境。

```powershell
python -B -X utf8 -m evals.freeze verify
python -B -X utf8 -m evals.formal verify
python -B -X utf8 -m evals.benchmark e5 --mock --root eval_results/new-study
```

真实组只接受 e1、e2、e2_20、e2_500、e3、e4。以下命令会发出付费请求，仅在独立复现实验时使用。给每次新研究分配新的根目录。禁止指向已经封存的目录。

```powershell
python -B -X utf8 -m evals.benchmark e2 --live --root eval_results/new-study
```

同组同目录再次执行会检查唯一子目录及清单，使用组锁恢复尚未完成的尝试。一个 Trial 最多尝试三次，已经判分的业务失败直接跳过。连续三次可重试异常暂停 60 秒，框架或评分异常停组复核。各组使用冻结的 balanced 顺序，同组串行。实际时间顺序可能因组间并发而不同。不要用恢复命令做离线复算。复核已存实验时使用归档里的 reports.py 和新的 EVAL_REPORT_DIR，在冻结版本环境离线读取 runs/，具体见验收说明。

### 从已保存结果离线复算

单个实验的 `python -m evals report --input <目录>` 和 `python -m evals.analysis <目录>` 用于工作副本。完整消融的原始数据与聚合程序只保存在独立验收包，Git 仓库只提供精简报告。持有基线包时先比对旁置 SHA-256，解压到新目录，使用与实验相同的 Python 3.12 环境和[固定 BFCL 检出](evaluation-suites.md)。以下命令从包含解压目录 Phase16.4 和 bfcl-upstream 的目录运行，使用单独的 PowerShell 会话。

```powershell
$base = (Resolve-Path './Phase16.4').Path
$env:BFCL_ROOT = (Resolve-Path './bfcl-upstream').Path
$env:PYTHONPATH = Join-Path $base 'snapshots/src'
$env:EVAL_REPORT_DIR = Join-Path (Get-Location) ('rebuild-' + [guid]::NewGuid())
python -B -X utf8 "$base/reports.py"
if ($LASTEXITCODE) { throw '离线重建失败' }
python -B -X utf8 "$base/audit.py"
if ($LASTEXITCODE) { throw '台账核对失败' }
Get-ChildItem "$base/derived" -File | ForEach-Object {
    $copy = Join-Path $env:EVAL_REPORT_DIR $_.Name
    if ((Get-FileHash $copy).Hash -ne (Get-FileHash $_.FullName).Hash) { throw $_.Name }
}
```

复算不需要密钥。保留 Python 断言，避免使用 -O。审计程序依据提交日志、分数和脱敏事件核对每次尝试。完整报告含逐题重复、配对和全部尝试成本，无法据此恢复已脱敏正文。实验时 HEAD 和具体源码指纹见[版本记录](phase16.4.md)。
