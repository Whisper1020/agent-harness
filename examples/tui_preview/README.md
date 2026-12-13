# Phase 12 Preview · Textual 离线交互原型

在项目根目录运行。仅使用 Python 3.12、Textual 8.2.8 和本目录的模拟数据。界面组件和样式直接复用源码树中的 src/agent_harness/tui/view.py 和 app.tcss。无需安装 agent-harness，不加载用户配置、凭据或项目文件，不执行真实命令，不建立正式会话。工作区、模型、工具、用量和测试结果均为演示值。

## 首次安装

```powershell
conda activate agent-harness
python -m venv .\examples\tui_preview\.venv
$py = ".\examples\tui_preview\.venv\Scripts\python.exe"
& $py -m pip install -r .\examples\tui_preview\requirements.txt
& $py -m examples.tui_preview.app
```

## 再次启动

```powershell
& .\examples\tui_preview\.venv\Scripts\python.exe -m examples.tui_preview.app
```

## 体验路径

首屏展示版本、模拟模型与工作目录。输入 /help 查看示例任务。输入框和状态栏紧跟对话，满屏后停在底部，仅上方历史滚动。输入框按实际折行从一行增高到六行，超过后在框内滚动。

| 输入 | 体验 |
| --- | --- |
| 如何验证一次工具调用？ | 流式中文、Markdown 表格和 Python 代码 |
| 审查项目 | 加载技能、三次读取、模拟 pytest 逐行输出和审查结论 |
| 修改文件 / 写入 | 查看 edit 或 write 请求，允许一次或拒绝 |
| 长输出 | 编辑下一条草稿、向上滚动、按 Esc 取消 |
| 长历史 | 25 轮对话、60 行代码与折叠日志 |
| 失败 / 阻止 | 命令出错或 Hook 阻止 |

这些关键词选择固定脚本，其他普通消息返回同一个 Markdown 示例。工具行可点击展开，或用 Tab 聚焦后按 Enter。连续 read 合并为一行，展开后可查看各次路径、结果和耗时。首次展开时才创建五行高的日志区，Shell 运行中也能展开查看增量输出。空闲时状态栏只显示模型、权限、命令入口与用量。

### 内联审批

输入“修改文件”或“写入”后，变更原因与差异追加在对话末尾。变更提案下方按上下两行显示审批选项。等待期间可用 PgUp / PgDn 翻阅历史，F5 回到“拒绝”。

- 每次默认选中“拒绝”。↑ / ↓ 选择，也可以按 Tab 切换。Enter 确认或直接点击选项。Esc 始终拒绝，即使已选中“允许本次操作”。正式 TUI 中 Esc 会取消整次运行，单独拒绝请选第二项。
- 仅在明确允许后执行本次模拟操作。决定后恢复输入框，工具行可展开查看提案和结果。拒绝不会执行工具。所有操作均不写入磁盘。

### 输入和命令

- Enter 发送，F2 换行。F3 / F4 上一条或下一条输入，向前浏览前暂存当前草稿。F5 返回输入框。
- PgUp / PgDn 翻阅历史，滚动到底部继续跟随。运行中 Enter 保留草稿，不排队。Esc 优先关闭菜单，然后取消运行。Ctrl+Q 退出。
- 输入 `/` 显示命令，继续键入按前缀筛选。↑ / ↓ 选择，Enter 确认，Esc 收起。
- `/model` 切换模型标签，`/context` 查看占用，`/compact` 将模拟用量减半，`/new` 新建会话，`/resume` 与上一个会话交换。只保留内存记录，退出后清空。
- `/tree` 显示最近十条记录的路径，`/extensions`、`/skills` 列举模拟项，`/help` 显示场景和按键。

## 自动验证与截图

```powershell
$py = ".\examples\tui_preview\.venv\Scripts\python.exe"
& $py -m unittest examples.tui_preview.test_preview -v
& $py -m examples.tui_preview.screenshots
```

测试独立运行，不纳入正式 pytest 的依赖。使用 [run_test 和 Pilot](https://textual.textualize.io/guide/testing/)、[MarkdownStream](https://textual.textualize.io/widgets/markdown/) 和 [TextArea](https://textual.textualize.io/widgets/text_area/)。截图由 App.export_screenshot 导出，移除外部字体引用，中文显示取决于本地字体。

[启动页](screenshots/start.svg) · [普通对话](screenshots/chat.svg) · [短对话](screenshots/conversation.svg) · [工具执行](screenshots/review.svg) · [命令菜单](screenshots/commands.svg) · [内联审批](screenshots/approval.svg) · [80×24 审批](screenshots/approval-compact.svg) · [拒绝后](screenshots/compact.svg)

## 刷新与滚动检查

历史区按内容自动增高，仅在窗口或底部控件尺寸变化时调整高度上限。连续两次输入“审查项目”，观察工具出现时输入框是否回跳、满屏后历史是否连续向上滚动。Pilot 用例对 120×30 下的 Textual 合成帧逐帧检查输入框和历史的移动方向，另检查 80×24 满屏时审批前后状态栏与历史区边界保持不动，差异与工具记录一次切换。多行输入收回时在新高度生效后再跟随对话底部，检查正文是否先上滚再退回。合成帧检查不能代表真实终端的显示帧率。

## Windows Terminal 待人工复核

自动化覆盖 80×24、120×36、160×48，模拟 Paste 事件、选择和编辑、流式滚动、取消及审批分支。尚需在真实终端分别验证以下项目。

1. 中文输入法候选确认是否误发，F2 和 Enter 是否独立生效，检查终端键位映射。
2. 用终端粘贴快捷键粘贴多行长文本，检查未被自动提交、没有重复输入。终端需传递 bracketed paste，逐键注入换行无法与手动 Enter 可靠区分。
3. 验证鼠标与键盘选择、复制到系统剪贴板。Textual 内部剪贴板和系统剪贴板的互通受终端设置影响。
4. 输出期间缩放、滚动历史、连续发送、取消，观察换行、光标、刷新和内存。当前历史组件不做虚拟化。

界面仅用于确定布局和交互。后续如确认接入，建议以事件驱动替换模拟脚本，将权限选择交回现有审批机制，并保持 CLI 入口独立可用。
