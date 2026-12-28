# 第三方材料

## Berkeley Function Calling Leaderboard

[BFCL V4 上游](https://github.com/ShishirPatil/gorilla/tree/6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/berkeley-function-call-leaderboard)由 Gorilla 项目维护。此处使用其指定多轮任务子集，保留原始任务 ID、来源映射、划分和文件指纹，另有项目自建场景与独立的严格评分。结果只对应本项目的冻结计划。

原始公开任务和官方 checker 通过固定版本的单独检出加载，沿用上游的 [Apache-2.0 许可证](https://github.com/ShishirPatil/gorilla/blob/6ea57973c7a6097fd7c5915698c54c17c5b1b6c8/LICENSE)及其适用通知。仓库未打包该检出。详见[评测集说明](docs/evaluation-suites.md)与[上游指纹](datasets/public/bfcl/upstream.json)。

## 依赖与示例

Python 依赖及可选组件由 [pyproject.toml](pyproject.toml) 声明，各自遵循上游许可。演示使用合成订单与独立工作区。供应商、协议和工具名称用于说明兼容范围。使用真实服务需自行配置账号、权限并遵守对应服务条款。
