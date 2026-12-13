"""Deterministic fixtures only. Nothing here opens files, tools or network connections."""

from dataclasses import dataclass

COMMANDS = {
    "/model": "切换模拟模型",
    "/context": "查看上下文用量",
    "/compact": "模拟压缩历史",
    "/new": "开始新的模拟会话",
    "/resume": "恢复上次模拟会话",
    "/tree": "查看当前对话路径",
    "/extensions": "查看模拟扩展",
    "/skills": "查看可用技能",
    "/help": "场景与快捷键",
}

HELP = """**离线体验**　输入任意消息，或试试这些场景。

- `审查项目`　加载技能、读取文件、运行测试
- `修改文件`　审批一次模拟修改
- `长输出`　流式回复中按 Esc 取消
- `长历史`　滚动查看代码与日志
- `失败` / `阻止`　查看错误与 Hook 拦截

**快捷键**　Enter 发送 · F2 换行 · F3 / F4 历史 · F5 返回输入 · PgUp / PgDn 翻页 · Ctrl+Q 退出
"""

ANSWER = """## 如何验证一次工具调用

可以先把 **请求、执行、结果** 分开观察，确认每一步都只发生一次。

1. 检查输入参数和权限。
2. 记录工具结果，再生成下一轮回复。

| 阶段 | 记录 | 状态 |
| --- | --- | --- |
| Request | call_id | 已接收 |
| Result | output | 已提交 |

```python
async def preview(agent):
    result = await agent.run("Review changes")
    return result.final_text
```

以上是离线示例。输入 `审查项目` 可以查看模拟执行过程。"""

REPORT = """## 项目审查

**发现 1 项边界问题**　当输入列表为空时，平均值计算会触发除零异常。

- 位置　`src/stats.py:18`
- 建议　明确空输入的返回值，并补充单元测试。

已有的 24 项测试通过，但没有覆盖空输入。未修改文件。"""

DIFF = """@@ src/stats.py:18 @@
 def average(values):
+    if not values:
+        return 0.0
     return sum(values) / len(values)"""


@dataclass(frozen=True)
class Tool:
    name: str
    target: str
    summary: str
    detail: str
    state: str = "done"


SHELL = Tool(
    "shell",
    "python -m pytest -q",
    "24 passed",
    "\n".join(f"tests/test_stats.py::test_sample_{i:02d}  PASSED" for i in range(1, 25))
    + "\n24 passed",
)

REVIEW = (
    Tool(
        "load_skill",
        "project-review",
        "已加载",
        "检查正确性，标注位置，并说明测试覆盖范围。",
    ),
    Tool(
        "read",
        "src/stats.py",
        "42 行",
        "def average(values):\n    return sum(values) / len(values)",
    ),
    Tool(
        "read",
        "tests/test_stats.py",
        "58 行",
        "def test_average():\n    assert average([1, 3]) == 2",
    ),
    Tool(
        "read",
        "pyproject.toml",
        "36 行",
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]',
    ),
    SHELL,
)
EDIT = Tool("edit", "src/stats.py", "新增 2 行", DIFF)
WRITE = Tool("write", "notes.md", "写入 1 行", "Review complete.")
FAIL = Tool(
    "shell",
    "python -m pytest -q",
    "退出码 1",
    "FAILED test_empty\nZeroDivisionError: division by zero",
    "error",
)
BLOCK = Tool("write", "local.env", "Hook 阻止", "保护规则禁止修改此文件。", "blocked")


def scenario(prompt):
    text = prompt.lower().strip()
    for key, words in {
        "history": ("长历史", "history"),
        "long": ("长输出", "long"),
        "block": ("阻止", "hook"),
        "fail": ("失败", "fail"),
        "edit": ("修改", "edit", "write", "写入"),
        "review": ("审查", "review"),
    }.items():
        if any(word in text for word in words):
            return key
    return "chat"
