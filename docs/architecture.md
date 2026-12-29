# GifAgent 架构与排查指南

从用户操作定位问题时，先分清任务执行、文件发布和资料库审核这三个状态。一次编码成功，只能证明生成了片段。判断能否在工作台看到它，还要核对发布结果和入库记录。

## 从现象找到入口

| 现象 | 先看哪里 | 再核对什么 |
| --- | --- | --- |
| 桌面窗口打开但连不上后端 | [桌面启动器](../app/ui/launcher.py)的 API 线程与就绪检查 | [应用装配](../app/main.py)的生命周期，以及 [状态接口](../app/routers/media.py)访问的库和索引 |
| 已提交任务但没有继续处理 | [任务 API](../app/routers/tasks.py)、[任务仓库](../app/task_engine/repository.py) | 阶段状态、租约、尝试次数、工作线程模式和最后一条任务事件 |
| 有临时文件却没看到成品 | [阶段清单](../app/pipeline/stage_manifests.py)、[发布阶段](../app/pipeline/stages/materialize.py) | 对应视频的上游产物、目录归属、发布清单、[入库结果](../app/services/library_ingest.py) |
| 目录里有文件但不在待审列表 | [候选路由](../app/routers/candidates.py)、[候选身份](../app/services/candidate_identity.py) | 目录和状态筛选、同片段的已有反馈、分页位置。主动审核队列另要求兼容的检索向量 |
| 点击评分后超时 | [页面回执](../app/ui/review_actions.py)、[反馈事件](../app/services/preference_events.py) | 原候选、原操作和幂等键。检查[重试与撤销用例](../tests/test_review_action_retries.py)和[反馈历史](inspect-review-history.md) |
| 排序和预期不同 | [队列与解释](../app/services/active_review.py)、[排序入口](../app/pipeline/ranking.py) | 先确认窗口在哪一步被保留，再看有效画像、向量类型、排序模式和导出上限 |
| 搜索只返回一页或时间线为空 | [搜索页面](../app/ui/tabs/search.py)、[工作台路由](../app/routers/workbench.py) | 按候选 ID 解析媒体 ID。仅从目录导入时，还用来源路径区分同目录的原片 |
| 恢复会话时没有上次的任务 | [受信工具](../app/agent/task_tools.py)、[任务记忆](../app/agent/memory.py) | 宿主的记忆文件、提交绑定、当前命名空间与范围、过期时间。翻页还要校验发布快照 |
| 预览记忆排序时位次不变 | [同片建议](../app/ui/components/agent_memory.py)、[有效反馈](../app/services/agent_memory/library.py)、[记忆排序](../app/services/agent_memory/ranking.py) | 默认锁住原前三。检查剩余待审数、原分、各项特征可用性和跨片历史量，详见[使用说明](agent-memory.md) |
| 合集结果不符合筛选条件 | [合集页面](../app/ui/tabs/collections.py)、[合集服务](../app/services/collections.py) | 查询、标签和多样性权重由查询参数传递。刷新发布时再次核对冻结标志和旧版本 |
| 设置页测试连接失败 | [共用设置读写](../app/ui/settings_io.py) | 先检查 `GET /api/status`，再用保存到磁盘的配置发一次模型请求。未保存的表单值不参与测试 |

## 一次桌面会话

[launcher.py](../app/ui/launcher.py)确定运行目录，持有运行锁，准备配置和数据，初始化数据库，执行桌面导出同步，随后启动 FastAPI、提取工作线程和 Gradio。API 使用本机 8000 端口，Gradio 优先使用 7861，端口选择见 [local_port.py](../app/ui/local_port.py)。单独运行 FastAPI 只执行应用自己的生命周期，排查任务时要另外确认是否有工作线程。

[main.py](../app/main.py)统一挂载路由。[media.py](../app/routers/media.py)负责原媒体库的扫描、标注、反馈和进度。[candidates.py](../app/routers/candidates.py)负责提取结果的目录、评分、收藏与解释。两套审核接口面向不同记录。

[candidate_review.py](../app/ui/candidate_review.py)默认构建 [工作台](../app/ui/workbench.py)。环境变量 `GIFAGENT_LEGACY_QUEUE_UI` 为非空字符串时，包括字符串 `0`，才加载旧版界面。两套界面共享 [API 地址](../app/ui/api_client.py)、[显示与目录选择](../app/ui/review_display.py)、[批处理进程识别](../app/ui/batch_process.py)和提交回执。各标签页负责把事件绑定到自己的组件。

### 从工作台到原片

[审核页](../app/ui/tabs/review.py)从候选接口读取目录的时间顺序。[审核顺序](../app/ui/review_order.py)只在工作台会话中保存两种查看顺序及各自的位置。切到推荐时沿用同一批候选和缩略图，按候选 ID 同步高亮、预览、下一张预加载和反馈目标。评分仍检查实际文件路径、画廊顺序和提交回执。重新载入目录时重新读取分数和区间，切目录时重建列表。

工作台与旧版候选审核页共用[备注草稿与操作回执](../app/ui/review_actions.py)。草稿保存在浏览器当前页面，按候选 ID 和文件路径区分。收到普通评分成功回执时，只清理该次提交的草稿。收藏沿用固定标记，不能消费普通评分的备注。

工作台的「用刚收藏的片段找相似」保留最近一次确认的候选 ID 和收藏 ID。当前候选的精调与检索链接继续跟随选中项。[收藏服务](../app/services/favorites.py)将收藏 ID 放进该次操作的幂等回执，[候选接口](../app/routers/candidates.py)通过可选响应头 `X-GifAgent-Favorite-Id` 传递标识，保留原有 JSON 响应。撤销时按实际剩余的收藏核对，旧回执缺少标识时跳过恢复。[检索页](../app/ui/static/favorite_search.html)同时拿到两种 ID 时会检查二者是否匹配。仅打开入口不会创建检索任务。

审核选中候选后，[原片精调](../app/routers/clip_edits.py)根据候选和来源记录确定文件。来源重关联、修订号检查与 CSV 交换由[区间服务](../app/services/clip_edits.py)处理。浏览器向前后各扩三秒时只改变播放范围。保存写 `clip_edit_segments`，导出则将当前选区交给[共用导出函数](../app/pipeline/clip_export.py)。两者独立，均保留候选的原始区间。

[编辑页](../app/ui/clip_editor_page.py)在保存成功或点选历史记录时，将当前地址更新为记录所属的 `candidate_id` 或 `source_id` 与 `edit_id`。刷新时核对来源和候选。带有明确编辑 ID 的链接失效时提示重新选择，避免用默认区间继续导出。仅调整尚未保存的输入值不会创建新记录。

[收藏检索](../app/routers/favorite_search.py)从已有收藏出发，在指定新原片中查找相似窗口。搜索结果可以送入质量检查或打开精调页面。队列里另有[收藏重排](../app/services/favorite_rank.py)，它只调整现有候选的先后。搜索页的[同片建议](agent-memory.md)只读原分、检索特征和有效反馈，三个入口各自触发。

## 从任务到可审核的片段

1. [任务执行服务](../app/task_engine/execution_service.py)接收任务请求。[任务仓库](../app/task_engine/repository.py)管理持久化状态、租约和事件。[Agent 工具](../app/agent/task_tools.py)复用任务服务。
2. [业务配置](../app/task_engine/business_config.py)统一合并覆盖项、归一化旧快照并计算业务哈希。实验室的 [config_builder.py](../app/quality_lab/config_builder.py)在此基础上构建实验配置。业务哈希、源视频指纹和完整文件摘要用途不同，详细规则见 [fingerprints.py](../app/task_engine/fingerprints.py)。
3. [worker.py](../app/task_engine/worker.py)领取阶段。[适配器](../app/task_engine/adaptive_adapter.py)将配置快照和输入清单传给 [脚本入口](../scripts/test_video_adaptive.py)。打包后启动器通过 `--run-script` 执行脚本，相关依赖列在 [build_exe.spec](../build_exe.spec)。
4. [命令行入口](../app/pipeline/cli.py)选择模式。直接模式由 [direct.py](../app/pipeline/direct.py)在进程内串联阶段。分阶段模式由 [stage_io.py](../app/pipeline/stage_io.py)管理日志、临时配置、调度和恢复。两者复用 [阶段实现](../app/pipeline/stages/)与清单读写。阶段从声明的上游产物读取输入，产物身份由 [identity.py](../app/task_engine/artifacts/identity.py)计算。
5. 发现视频 `discover`、采样 `sample`、视觉评分 `vlm`、精采样 `refine`、合成 `synthesize`、排序去重 `rank_dedup` 依次决定后续候选。按片段编码 `gif_clip` 后，`materialize` 汇总多个片段及阶段状态，在导出目录锁内处理发布、结果清单和书签。对照总数时应分别记录候选数、编码成功数、发布数和入库数。

排序阶段的[时序扫描](../app/services/temporal_evidence.py)在连续计算两对相邻帧时，复用共享帧的归一化 HSV 直方图和 Canny 边缘图。复用要求同一次扫描且为同一帧对象。遇到已有帧对缓存或本次扫描结束即释放，原有解码帧缓存和帧对缓存的生命周期不变。光流、运动补偿、窗口选择和编码继续走原路径。

[命令行工作线程](../scripts/task_worker.py)输出的 `Processed N stages` 按本轮实际领取的阶段次数统计，重试会再次计数。初始化、处理取消命令和补做任务推进都可以唤醒其他线程，但不增加这个数。排查疑似重复执行时，对照 `task_stages.attempt_count` 和 `stage.claimed` 事件。成品数量另看发布记录。

## 数据归属

相对路径以实际运行目录为准。源码目录、安装目录和独立实验目录可能各有同名数据库。

| 存储 | 主要内容 | 入口 |
| --- | --- | --- |
| `data/library.db` | 原媒体、候选、反馈、收藏、画像、向量及学习任务 | [数据库连接](../app/db.py)、[偏好表结构](../app/services/preference_schema.py) |
| `data/task_state.db` | 提取作业、视频、阶段、产物、命令及事件 | [任务表结构](../app/task_engine/schema.py)，支持 `GIFAGENT_TASK_DB` |
| `data/quality_lab.db` | 基准实验、比较与晋级记录 | [实验表结构](../app/quality_lab/schema.py)，支持 `GIFAGENT_QUALITY_DB` |
| 宿主显式指定的任务记忆文件 | 每个命名空间最近 50 项任务引用，默认 30 天可见。沿用当前授权复查任务 | [AgentMemory](../app/agent/memory.py)，与任务库分开 |
| 资料库文件名后加 `.agent-motion.sqlite3` | 可选的动图特征缓存，按候选、文件身份和特征版本读取，不含反馈 | [离线索引](../scripts/agent_memory.py)、[读取与降级](../app/services/agent_memory/motion_cache.py) |
| `lighthouse.sqlite3` | Lighthouse 会话和盲评记录 | [LighthouseStore](../app/quality_lab/lighthouse_store.py) 的独立目录，可指定根目录或使用 `GIFAGENT_LIGHTHOUSE_CACHE` |

**审核与画像。** 路由提供连接，读取服务复用 [向量选择](../app/services/review_vectors.py)和[队列算法](../app/services/review_queue.py)。[收藏记录操作](../app/services/favorite_records.py)沿用调用方事务。画像按[有效反馈查询](../app/services/scoring_events.py)处理撤销、更正与最新评分。检索用的 `clip` 向量可刷新，捕获时的 `preference` 向量属于评分证据。画像质心只消费前者。

**训练与实验。** [学习任务](../app/services/learning_jobs.py)有独立的工作进程和租约。[曲线模型](../app/services/curve_model.py)负责加载和评分，[资格评估](../app/services/curve_preference_qualification.py)重放证据，[发布服务](../app/services/curve_preference.py)负责验证与晋升。盲评实验的[判定协议](../app/quality_lab/favorite_verdict.py)同时供批次发布和会话存储使用。实验结论不会自行启用线上模型。

## 改动后的验证

[功能索引](../scripts/verify/features.py)同时供人和验证命令使用。入口取自用户可见动作，列出负责的模块、验收条件和测试选择。新增功能时把入口补在这里，索引自检会发现不存在的入口或没有匹配项的测试路径。

以下命令适用于新检出的 Windows 工作区。项目要求 Python 3.11 及以上。完整验收选用 Python 3.12 及以上，部分用例依赖 Windows junction、符号链接和 SQLite 的 `autocommit`。已使用 Python 3.14、Node 24 和 Edge 验证。准备路径上可执行的 FFmpeg（含 libx264）和 ffprobe。

```powershell
uv sync --locked --group dev --group agent
# 如果 Node 已能加载 playwright-core，可跳过安装
npm install --no-save --no-package-lock playwright-core
$py = '.\.venv\Scripts\python.exe'
& $py -m scripts.verify doctor
& $py -m scripts.verify list search
& $py -m scripts.verify check search collections
& $py -m scripts.verify ui
& $py -m scripts.verify full
```

`dev` 包含 MoviePy 循环窗口测试依赖，`agent` 提供可选的 LangChain 适配器。`doctor` 输出解释器与工具路径，并实际启动浏览器。工作台测试优先使用 Playwright 配套 Chromium，在 Windows 上可回退到系统 Edge。精调页面的独立测试还查找本机 Chrome、Edge 或 PATH 中的 Chromium。依赖不足、用例跳过或源码发生变化时，先读失败步骤和日志，再在准备好的新环境中复测。

当前锁文件为 MoviePy 2.2.1 选择了兼容的 Pillow 11.3.0。若已有独立打包环境，请在新的检出目录完成依赖同步和验证，保留原环境用于复查。

如果 Windows 分配的临时端口与本机服务端口重合，[测试监听器](../scripts/verify/loopback.py)会关闭该监听并重新申请。模型替身在成功选定端口后持有原监听，不会先释放再重绑。若 `blocked.log` 仍报告模型端口或工作台端口，请检查失败用例的配置快照和请求目标，保留[离线保护](../scripts/offline_test_guard.py)。

| 要判断什么 | 入口 | 需要看的证据 |
| --- | --- | --- |
| 依赖边界、UI 请求与 API 路由是否一致 | `check` | 出错的文件、行号、实际方法和已注册方法 |
| 这次操作是否按预期改变了数据 | `check review editor` 等 | `tests.xml`、`tests.log` 和 `blocked.log`。按功能选择只覆盖所列测试 |
| 页面是否真的可操作 | `ui` | `ui/browser.json`、截图、`ui/state.json`、`ui/selection.webp`。中途失败先查 `ui/ui.log` 和 `ui/failure.png` |
| 首跑采样时间如何分摊 | `check lighthouse-timing` | [诊断说明](lighthouse-timing.md)与合成视频的分块、取帧、重试及首跑对照 |
| 推荐对收藏与普通喜欢的影响是否不同 | `check preference-replay` | [离线对照](preference-evaluation.md)的合成夹具、同源与时间隔离、逐项进出和等时长比较 |
| 当前工作树整体是否通过 | `full` | 同一源码副本上的全量测试、`mypy.log`、页面证据与完整性检查 |

`check`、`ui` 和 `full` 从 Git 列出的已跟踪及未忽略新增文件中复制应用、脚本、测试、配置和验证入口。副本不带运行数据、安装版、模型或备份。程序退出时清理本次临时副本，证据保留在命令打印的 `scratch/verify_*`。报告的 `head` 是参考提交，`source_sha256` 对应 `files.json` 列出的实际文件。退出码 0 表示已选检查通过，1 表示检查失败，2 表示环境不满足、存在跳过或源码变化等情况。

浏览器检查使用独立端口、临时 SQLite、合成媒体和本地模型替身。对照 `review-timeline.png` 与 `review-recommended.png` 和 `ui/state.json` 可以核对返回位置、备注、键盘评分目标与撤销。`review-favorite.png` 显示自动前进后的当前候选，`favorite-reference.png` 显示上一张已收藏的参考图。撤销普通评分后入口应保留，撤销该收藏后入口和关联记录都应移除。

精调会在刷新前后分别导出 WebP，比对字节并检查同值保存只有一条记录。队列页检查创建与取消请求，任务执行由独立测试覆盖。离线审计针对加载了钩子的 Python 进程，不能代替系统级网络隔离。真实模型质量、保留验证集、外部播放器、安装版及发布仍须单独验收。

### 单项排错

在项目根目录的 PowerShell 中，第一条命令快速核对显式导入方向、脚本打包清单和接口兼容性。第二条运行项目配置覆盖的类型检查。第三条执行离线回归，结果写入独立的 `scratch/offline_*` 目录。

```powershell
.\.venv\Scripts\python.exe -m scripts.check_offline tests/test_application_boundaries.py tests/task_engine/test_packaged_stage_imports.py tests/test_media_route_contracts.py
.\.venv\Scripts\python.exe -m mypy
.\.venv\Scripts\python.exe -m scripts.check_offline
```

导入检查包含函数内部的显式导入，跳过常见的 `TYPE_CHECKING` 分支。动态装载、启动顺序、真实设备推理和冻结后的 EXE 需要分别验证。涉及旧模块兼容时，测试替换依赖应定位到实际调用它的模块。

首次复制资料库时保留 WAL 中已提交数据、并行任务继续领取下游阶段、设置页以实际请求测试连接，分别由[建库测试](../tests/test_library_seed.py)、[任务链测试](../tests/task_engine/test_e2e.py)和[设置测试](../tests/test_settings_runtime.py)覆盖。

## 已有数据的只读排查

先核实程序使用的目录。对已关闭的一致副本选择下面的工具。不要为绕过拦截删除 WAL、SHM 或日志文件。

| 问题 | 核对内容 |
| --- | --- |
| [任务为何没有继续](inspect-task-recovery.md) | 阶段、重试、租约、产物与结果快照 |
| [收藏与反馈能否对应](inspect-review-history.md) | 缺失引用、有效事件、更正和撤销记录 |
| [重建前能否复用索引](inspect-search-index.md) | FAISS 文件、编号映射、清单与校验和 |

源码检查、安装版构建和正式库迁移分开进行。需要更新安装版时，遵循[打包与恢复步骤](safe-packaging.md)。
