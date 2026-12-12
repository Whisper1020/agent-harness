# 技能系统（Phase 11.3）

Skill 用 Markdown 描述何时采用某个工作流、如何完成任务和组织输出。Tool 执行操作，Extension 装配可信 Python，Hook 在运行边界检查或转换数据。技能本身不执行代码，也不能授予权限。

## 编写一个技能

在 skills/project-review/SKILL.md 写入以下内容。完整示例见 [project-review](../examples/skill_demo/skills/project-review/SKILL.md) 和 [text-report](../examples/skill_demo/skills/text-report/SKILL.md)。

```markdown
---
name: project-review
description: 在用户提供项目代码并要求审查时使用，按风险和证据给出建议。
metadata:
  version: "1"
---

# 项目审查

只使用用户给出的材料。按严重程度列出问题，每项附证据和修改建议。
材料不足时写明无法判断的部分。最后列出待验证项。
```

采用 [Agent Skills 规范](https://agentskills.io/specification) 的受限子集。UTF-8 文件最大 64 KiB，允许 BOM，CRLF 统一为 LF。开头两行分隔符之间的 YAML 最多 8 KiB，后接非空正文。name 必须等于父目录名，长度 1–64，仅小写 ASCII 字母、数字和分隔单词的单个连字符。description 长度 1–1024，不能全为空白。可选 license、compatibility（最多 500 字符）、metadata（字符串键值）、allowed-tools（描述性字符串，不授权）。会被 YAML 解释成布尔值、日期或数字的字符串请加引号。PyYAML SafeLoader 配合严格字段检查，拒绝未知字段、重复键、显式标签、锚点、别名及过深或过复杂的结构。

## 发现与信任

默认不扫描。按需在可信 TOML 中增加下表。示例仅启用用户目录 ~/.agent-harness/skills，另两个数组可按需填写，相对路径以 TOML 所在目录为准。

```toml
[skills]
global_directory = true
directories = []
files = []
catalog_token_budget = 2000
```

CLI 顺序为全局目录、配置目录和单个技能、显式 --skill-dir 和 --skill、最后是 --trust-project-skills 授权的当前目录 .agent-harness/skills。项目技能信任与 Python 扩展信任相互独立。可选全局和项目目录允许不存在。目录只扫描一层子目录，按名称排序。不要重复指定来源。重名、文件身份重复、非法技能或显式路径错误会报错，单次目录发现失败不发布部分结果。

注册时有限读取并校验文件、计算原始字节 SHA-256，注册表只留不可变元数据和路径、文件身份、版本。拒绝路径穿越、链接或重解析别名、硬链接文件。加载时再检查文件身份和版本，变更后需重新发现并绑定。只从可信且受控的目录加载，文件检查不能替代操作系统隔离，也无法防止所有并发目录替换。

## 使用

从项目根目录试用，真实 CLI 需要先完成模型配置。第一条是纯离线示例。

```powershell
python -m examples.skill_demo.run_demo
agent-harness chat --skill-dir ./examples/skill_demo/skills
agent-harness run --no-session --skill ./examples/skill_demo/skills/project-review/SKILL.md "请用 project-review 审查这段逻辑：直接把用户提供的字符串转成整数，没有异常处理。"
```

交互时输入 /skills 查看来源、描述、是否列入目录和当前是否激活。直接描述任务由模型决定是否调用。空闲时输入以下命令可直接提供正文。

```text
/skill:project-review 审查以下代码并给出证据和建议：def parse(s): return int(s)
```

SDK 在已有 Agent 上选择技能，以下代码放在异步函数内。不同 Agent 可以选择不同集合。

```python
from pathlib import Path

from agent_harness.skills import SkillRegistry


async def review(agent):
    registry = SkillRegistry()
    registry.discover(Path("examples/skill_demo/skills"))
    agent.set_skills(registry.select(["project-review"]), catalog_token_budget=2000)
    print(agent.describe_skills())
    automatic = await agent.run("Review this function: def parse(s): return int(s)")
    explicit = await agent.run(
        "Review def parse(s): return int(s)", skill="project-review"
    )
    agent.set_skills([])
    return automatic, explicit
```

也可用 registry.register(Path("skills/project-review")) 注册单项。Available Skills 是应用已启用的集合。停用仅影响之后的发现和加载，旧消息不会被抹除。

## 目录与加载

- 系统提示中的目录仅含说明、名称、描述和省略数量。JSON 转义后按注册顺序尝试加入完整条目，使用 estimate_message 估算整个目录，预算不足则跳过该条，连说明也放不下时隐藏目录。目录省略不改变可用集合。禁用加载工具或 tool_choice 为 none 时不提示自动加载。
- 自动路径为模型调用 load_skill({"name":"project-review"})，经普通工具参数校验、Hook、权限检查和必要审批，后台线程读取。成功结果由身份头和完整正文两个文本块组成。头中记录名称、来源、base_dir 和 SHA-256。可靠提交后才由运行时激活，失败结果不激活。同一 Run 再请求已激活技能只返回简短提示。
- 显式路径先运行 before_run，再读取并检查取消。任务、身份头、正文作为同一条 UserMessage 提交，CLI 头中另存命令前缀以还原预览。不伪造工具调用。授权来自应用选择和用户显式指定，工具审批不适用于此读取。仅剩其他技能可加载时，模型仍可能错误请求已激活项，运行时会去重。模型输出格式仍需按业务需求验证。
- Active Skills 仅保留本次 Run 已提交的版本、消息及批次关联，结束清空。取消无法撤销已提交消息，后台只读线程可能稍后结束，但不能自行提交。加载无需通用 read。只读模式可用加载器，--no-tools 和 --demo-tools 不装配技能，显式启动技能选项与这两种模式冲突。
- references、scripts、assets 不被自动读取或执行。后续资源访问仍须走已启用工具、工作目录限制、Hook 和权限审批。目录描述和正文可能诱导模型，须先审查来源。路径与正文可能进入模型请求和明文会话，不要放入凭据。

## 上下文与会话

目录预算独立于总窗口。模型候选请求按现有估算器统计提示、消息、工具定义等，估算与服务商实际计费可能有差异。技能快照复用历史消息，无第二份常驻正文。当前 Run 压缩保留显式任务消息或自动加载所在的完整 Assistant 调用及全部同批结果。按消息标识保护，仍可压缩其他合格历史。多次压缩和溢出恢复遵循同一规则。如果受保护内容本身过大，可能没有压缩空间，返回 context_error，不截断指导。

每次正式请求，包括无需压缩的首轮，都检查当前任务文本、身份、次序和出现次数。当前任务被移除或改写时，返回 context_error，不向模型提交。模型候选和摘要输入仍经过现有过滤。允许脱敏，过滤后检查活动材料的结构、版本标识、非空正文及调用关联，丢失关键材料时停止，不补回未过滤原文。此检查无法证明改写后的语义等价。过滤模型输入不会改写本地原始记录。

Resume、Tree 和 Fork 按活动路径重用已提交消息及既有摘要，不从磁盘刷新历史技能，不恢复上一次 Run 的激活标记。中断恢复遵循原有批次规则，不重放工具。后续 Run 可正常压缩旧快照。没有热重载、远程安装、资源自动授权、脚本沙箱或跨 Run 常驻激活。

## 当前运行和历史快照

技能可靠提交后，目录按“已启用减去已激活”重新计算，空出的预算可以展示其他条目。当前技能名称、来源方式及工作流和格式要求的说明单独计入总窗口。所有技能都已激活时，仅从本次模型请求和工具提示中隐藏 load_skill。若请求中已没有工具，同时省略 tool_choice。注册表、权限、下一轮运行的配置均保持不变。

举例来说，启用 text-report 与 project-review 后显式使用前者，模型仍能发现并加载后者。Run 结束后，两者重新可用。旧技能正文仍在历史中，模型候选副本把旧身份头标记为历史参考。即使停用技能或恢复会话，也不会修改原始消息。当前活动头中的名称和 SHA-256 必须与可靠提交记录精确匹配。正文允许过滤，版本字段标识原文件，不证明过滤后的语义。

当前任务、系统消息、当前技能和对应完整工具批次属于硬保护。近期保留量只在预算宽裕时作为软目标。本地已超硬上限或模型报告溢出时，先放弃软目标再构造摘要输入，不为调整目标多发一次摘要请求。摘要输入自身过大、硬保护内容过大或无法释放足够空间时仍会停止。

## 授权与凭据

| 目的 | 控制入口 |
|---|---|
| 禁用某个技能 | 从 Agent 的可用集合中移除 |
| 限制模型自动调用 | before_tool_call 和工具权限策略 |
| 拒绝显式任务 | before_run 检查 skill 名称 |
| 两条路径都必须检查 | 可用集合、文件身份和版本、已知凭据 |
| 访问附属资源 | 对应工具及其独立权限 |

CLI 在发现阶段检查路径、文件和解析后的目录信息。含已知凭据时拒绝该来源。自动和显式加载共用正文与身份头检查，命中时不提交该材料。最终候选消息（含目录和历史）仍检查已知凭据。只读、无 Session 模式同样适用。SDK 可向 SkillRegistry 和 Agent 的 credentials 参数传入同一组非空凭据值，后续新解析的值可以追加到共享集合。仅匹配已知值，不能识别所有机密。不要在技能内保存凭据。Context Hook 处理历史投影，后装配的运行提示和目录由框架检查。
