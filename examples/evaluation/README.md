# 评测示例

本目录是各套件的默认配置，优先使用 `--mock` 做离线演练。真实实验的[Dev 对照配置](../baseline/)另行冻结，避免更改默认 Profile 或正式 Test。运行方法和重试计费规则见[指南](../../docs/evaluation-live.md)。

```powershell
python -X utf8 -m evals plan --config examples/baseline/dev_e1.json
python -X utf8 -m evals run --config examples/evaluation/e1_bfcl.json --mock --reliable
```

第一条命令只展示计划。第二条需要本地固定版本的 BFCL 检出。