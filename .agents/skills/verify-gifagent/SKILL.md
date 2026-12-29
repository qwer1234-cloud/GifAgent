---
name: verify-gifagent
description: "验证 GifAgent 项目中的问题复现与改动。按用户操作选择离线测试，用真实浏览器驱动隔离工作台并核对数据库和媒体产物。适用于排错、回归与验收。"
---

# Verify GifAgent

## Launch

在 GifAgent 仓库根目录运行。先确定预期的页面变化、持久化数据或文件，保留用户的现有工作树。适合重现的故障先记录一次失败，再对同一输入运行修复版。

```powershell
$env:PYTHONUTF8 = '1'
$py = '.\.venv\Scripts\python.exe'
& $py -m scripts.verify list
& $py -m scripts.verify list review
```

[功能索引](../../../scripts/verify/features.py)将用户动作映射到源码、验收条件和测试。选择与本次任务有关的功能。改动路由、入口或测试位置时同步更新索引。

## Doctor

`& $py -m scripts.verify doctor` 检查当前解释器、验证依赖（包括 MoviePy 和 LangChain Core）、FFmpeg、ffprobe 和浏览器启动。首次准备环境见[架构与排查指南](../../../docs/architecture.md#改动后的验证)。浏览器验证使用 Node 的 `playwright-core` 与本机 Chromium 或 Edge/Chrome。缺少浏览器时仍可独立运行 `check`。不从安装版借用运行目录或复用已打开的个人会话。

## Drive

- `& $py -m scripts.verify check review editor` 执行公共约束及指定功能测试。只执行公共检查时省略功能名。单个失败可用 `& $py -m scripts.check_offline tests/文件名.py::测试名` 复查。
- `& $py -m scripts.verify ui` 启动独立端口的 FastAPI、Gradio 和本地模型替身，用新浏览器会话执行 [工作台操作](../../../scripts/verify/browser.cjs)。核对“今日”加载、候选点赞与撤销、队列提交与取消请求、搜索时间线预览、合集冻结与导出、实验室空状态和错误确认拦截、设置保存后测试连接、收藏空状态和原片精调。
- `& $py -m scripts.verify full` 依次运行全部离线测试、项目配置覆盖的 mypy 和浏览器验证。新增动作应使用实际按钮和可观察结果，补充必要的 [持久化检查](../../../scripts/verify/workbench.py)。
- `& $py -m scripts.verify check memory` 检查工具重建后找回任务、撤权与遗忘、最新有效评分、同源排除和动作索引。再用 `ui` 核对搜索页记忆预览，默认顺序为 1、2、3、5、4，解除保护后为 3、5、2、1、4。对照 `ui/memory-protected.png`、`ui/memory-open.png` 和 `ui/state.json` 中未改变的原分。[任务授权与动作索引](../../../docs/agent-memory.md)列出可选缓存及只读边界。

## Evidence

读取命令打印的 `scratch/verify_*/report.json`，核对源码摘要、范围、每一步与退出码。0 为 PASS，1 为 FAIL，2 为 BLOCKED。不要把失败重试、缺工具、跳过或过期证据算成通过。

界面检查比对 `ui/browser.json`、前后截图和 `ui/state.json`。确认实际评分为 `like` 且撤销后恢复 `candidate`。提前失败可能没有 `state.json`，先读 `ui/browser.json` 的 `failure` 和 `ui/failure.png`。精调夹具预览 1–9 秒，保存 4–6 秒，逐帧解码 `ui/selection.webp` 应为 20 帧、2000 毫秒。离线失败查看 `tests.log`、`tests.xml`、`blocked.log`，浏览器失败查看 `ui/ui.log` 和当次失败截图。区分请求已提交与执行完成。只报告本次实际覆盖的路径。

## Cleanup

命令负责关闭自己启动的服务、浏览器、临时源码副本和测试数据库，保留上述证据。验证退出后再检查证据文件。不要终止已有服务、改正式库或启用模型。发布验证沿用 [安全打包](../../../docs/safe-packaging.md)。
