# Phase 13.1 本机示例

从仓库根目录执行。无需模型密钥的演示会启动一个 stdio 子进程和一个随机端口的回环 HTTP 服务。

```powershell
conda activate agent-harness
python -m pip install -e ".[dev,tui,mcp]"
python -X utf8 examples/mcp_demo/run_demo.py
```

程序分别经 ToolExecutor 调用两个真实服务。脚本化模型再通过 Agent 请求一次 HTTP 乘法。三次均应得到 56088。退出时两个状态均为 Disconnected。

要试用真实对话，先审查 [配置样例](config.example.toml)。它默认只启动 stdio，使用环境变量 OPENAI_API_KEY 或同目录的私有 .env。需要 HTTP 时在另一个终端执行下列第一条命令，将样例中 web 的 enabled 改为 true，再用后两条命令之一启动。HTTP 默认监听 127.0.0.1:8765。若服务端设置 HARNESS_DEMO_BEARER，客户端也要设置同值并取消配置中对应行的注释。

```powershell
python -X utf8 examples/mcp_demo/http_server.py
agent-harness chat --config examples/mcp_demo/config.example.toml --no-session
agent-harness chat --tui --config examples/mcp_demo/config.example.toml --no-session
```

输入 `/mcp` 和 `/mcp calculator`，再发送“请使用可用工具计算 123 × 456。”。按提示批准或拒绝。本地服务支持 add、multiply、delay、failure 和 mark。mark 的只读声明故意不可信，默认未启用，仅供测试在专用临时目录验证写入次数。

明确接受 API 费用时可执行 `python -X utf8 -m examples.mcp_demo.verify_live`。它沿用仓库根目录 config.example.toml 的 sol 与 official 别名和根目录私有 .env，只向官方接口发送合成任务，通过 ApprovalBroker 脚本化应答。验收详情见 [MCP 使用说明](../../docs/mcp.md)。
