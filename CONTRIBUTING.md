# 参与开发

欢迎提交可复现的缺陷报告、测试、文档和小范围改动。安全问题请按 [SECURITY.md](SECURITY.md) 私下报告。

## 本地开发

在 Python 3.12 虚拟环境和仓库根目录执行以下命令。首次安装依赖需要网络，测试使用本地替身，无需模型密钥。

```sh
python -m pip install -e ".[dev,tui,mcp,anthropic]"
python -m pip check
python -m ruff check .
python -m ruff format --check .
python -m pytest -q
python -m pytest -q examples/tui_preview/test_preview.py
```

完整评测检查还需要[固定的 BFCL 检出](docs/evaluation-suites.md#安装及可选上游)。用 `BFCL_ROOT` 指向上游仓库根目录。MCP v1 互操作测试使用另一虚拟环境的解释器，安装 `mcp>=1.12,<2` 后将 `LEGACY_MCP_PYTHON` 指向该环境的 Python 可执行文件。缺少可选环境时请记录跳过项。

## 提交前

1. 查看[架构](docs/architecture.md)和[开发约定](AGENTS.md)。SDK 与 CLI/TUI 保持分层，涉及写入或执行权限的变更应增加拒绝、取消和恢复测试。
2. 使用临时目录和合成数据。保持现有任务、评分器和原始评测基线可追溯。若改动影响冻结校验，请解释变化范围并保留旧版本。不要为了通过检查而直接刷新锁文件。
3. 检查 `git diff --cached --check`、暂存内容和 Git 作者邮箱。避免上传本地认证、用户路径、私有数据及生成物。需要隐藏邮箱时使用 GitHub 账户的 noreply 地址。
4. PR 请提供目的、影响范围、验证命令和结果，注明未覆盖的场景。请勿在 CI 中执行付费模型调用。提交内容须具备按 [Apache-2.0](LICENSE) 分发的授权，使用第三方材料时保留适用的归属和许可。

[CI 工作流](.github/workflows/ci.yml)面向 main 的推送及 PR，在 Windows 和 Python 3.12 上执行。工作流只申请仓库内容读取权限，不需要用户的模型密钥。
