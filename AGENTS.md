# GifAgent

先用 `.\.venv\Scripts\python.exe -m scripts.verify list` 找到用户操作对应的入口，按需查阅 [架构与数据归属](docs/architecture.md) 和 [项目约定](Agent.md)。当前工作树可能包含尚未提交的功能，比较改动时保留这些文件。

- 修改前写下用户能观察到的结果。遇到问题先复现，修复后用同一路径核验。能由代码或测试约束的重复错误，优先修在共用入口。
- [verify-gifagent](.agents/skills/verify-gifagent/SKILL.md) 提供隔离验证。用 `python -m scripts.verify check review` 等命令选功能，界面交互用 `ui`，跨模块改动用 `full`。报告以本次输出的 `report.json` 为准。
- 测试使用临时数据。区分编码、发布、入库、审核可见性。保留评分证据与检索向量的分工，预览不应修改导出区间。
- 正式库、真实模型、保留验证集和安装版单独处理。发布入口与恢复步骤见 [安全打包](docs/safe-packaging.md)。
