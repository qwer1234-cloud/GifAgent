# 任务级 LangChain 工具实施验收报告

- 日期：2026-11-14
- 实施计划：[任务级工具实施计划](../plans/2026-11-14-task-level-langchain-tools.md)
- 设计：[任务级 LangChain 工具设计 v0.2](../specs/2026-11-14-task-level-langchain-tools-design.md)
- 状态：任务 1–7 已实施并逐任务提交；本文记录实际命令与结果，不作任何生产激活或 EXE 发布声明。

## 1. 交付概览

| 计划任务 | 提交 | 说明 |
|---|---|---|
| Task 1 类型契约、scope 与 v5 迁移 | `5a9f0071 feat: add task execution scope and snapshot schema` | v5 迁移（task_execution_scopes / task_submission_requests / task_result_snapshots + initialization_state / last_error_json / result_generation），scope 注册/加载/摘要，纯路径交集 |
| Task 2 幂等提交与跨入口交集 | `c0d98b39 feat: unify idempotent task submission and overlap checks` | TaskExecutionService.create_legacy/start_collection、submit_prepared_job 原子提交、assert_no_active_overlap、路由切换到服务 |
| Task 3 严格初始化与 retry 防穿透 | `7d5cc0ce fix: make strict task initialization retry safe` | commit_strict_initialization / record_initialization_error、SOURCE_MISSING 条件写回、retry 回 pending、重激活交集守卫 |
| Task 4 materialize generation 与持久快照 | `548c9d74 feat: persist generation-bound materialize results atomically` | 结果 v1 格式、gN 工作目录、快照原子提交、retry 失效、claim 门槛（含零片段证据）、StaleResultError 双路径 |
| Task 5 状态、授权和持久结果查询 | `e253c4ca feat: query authorized task status and durable GIF results` | JobResultReader 一致读视图、JOB_NOT_FOUND 授权前置、分页/快照摘要、16 MiB/64 MiB 上限、legacy 回退 |
| Task 6 LangChain 薄适配与可选依赖 | `54b16977 feat: expose three task tools through optional LangChain adapter` | app/agent 四模块、langchain-core 1.8.0（agent 可选组）、三个真实 StructuredTool（invoke/ainvoke） |
| Task 7 隔离媒体演示与交付证据 | 本报告 + `scripts/demo_task_tools.py` + `tests/agent/test_task_tools_media.py` | 真实 FFmpeg/Worker/阶段产物链路验收，见 §4 |

## 2. 依赖与工作树状态

- langchain-core **1.8.0**，通过 PEP 735 可选依赖组 `[dependency-groups] agent`（`langchain-core>=1.0,<2`）安装，命令 `uv sync --group agent`，已写入 `uv.lock`。
- 实施期间工作树始终带有他人未提交改动（README、pipeline/direct、gif_clip、rank_dedup、materialize 导出布局、candidate review、worker 的 `_export_source_root`、多个测试）。共享脏文件（`app/task_engine/worker.py`、`app/pipeline/stages/materialize.py`、`tests/task_engine/test_production_e2e.py`）使用手工 hunk 拆分补丁 `git apply --cached` 分批暂存，仅提交本任务相关 hunks，未夹带他人改动，未使用 `git add .`。
- 迁移验证只使用临时数据库；未运行生产 `data/task_state.db` 的迁移，未修改历史评价/学习开关，未替换 EXE。

## 3. 改造前基线与测试结果

改造前基线（计划要求，实施前已重跑）：

```
.\.venv\Scripts\python.exe -m pytest tests/test_tasks_api.py tests/task_engine/test_repository.py tests/task_engine/test_control_config_snapshot.py -q
59 passed, 2 warnings in 9.95s
```

实施过程中每任务先写行为测试确认 RED（schema 缺列/缺表、StaleInitializationError/ResultSnapshotPayload 缺失等目标行为缺失），再最小实现转 GREEN。关键回归命令与实际结果：

| 命令 | 结果 |
|---|---|
| `pytest tests/task_engine tests/agent tests/quality_lab tests/test_tasks_api.py -q`（各任务点跑合并） | 全部通过 |
| `pytest tests/task_engine -q`（Task 2 后） | 468 passed |
| `pytest tests/task_engine -q`（Task 4+5 后） | 517 passed |
| `pytest tests/agent tests/task_engine/test_execution_submission.py tests/task_engine/test_execution_queries.py -q`（Task 6） | 40 passed |
| `pytest tests/agent -q`（含媒体验收） | 13 passed（28.6s，真实 FFmpeg） |
| 全套 `pytest tests/ -q`、compileall、mypy、git diff --check | 见 §6 |

既有测试因新契约的必要更新（不关闭任何校验绕过测试）：

- `test_production_artifact_contract.py`：result 条目断言补 `size_bytes`（v1 格式新字段）。
- `test_e2e.py`：materialize 假适配器改为产出真实 v1 result/manifest 对（快照提交要求两者齐备）。
- `test_production_e2e.py`：零片段 materialize 的 `input_key` 由字面量 `from:rank_dedup:zero` 改为引用已验证的 rank_dedup artifact id（claim 门槛要求可验证证据）。

## 4. 真实媒体验收（Task 7）

`tests/agent/test_task_tools_media.py`（13 passed）覆盖两条链路，均使用：

- **真实 FFmpeg** 合成测试视频（`testsrc` libx264 128x128）；
- **真实生产适配器**（`AdaptivePipelineAdapter`）按 discover→sample→vlm→refine→synthesize→rank_dedup→gif_clip→materialize 执行；
- **真实 TaskWorker** 消费工具提交的 job（零延迟重试策略）；
- **受控模型边界**：VLM/LLM 为本地确定性 HTTP stub（与生产链路测试同模式），LLM stub 收到请求（`len(llm_stub.requests) >= 1` 断言）；这证明接线与执行链路，**不**证明真实 VLM/LLM 的产出质量，也不涉及模型自主选工具。

成功链路断言全部通过：三工具贯通（start→pending、status、results）、八阶段全部 succeeded、正式 GIF 用 PIL 解码成功且 sha256 与快照一致、`results_complete=true`、`integrity="verified"`。随后**在临时根内删除源目录、导出目录、工作目录**（真实整目录删除，非单文件），再次查询：total 不变、全部 `file_available=false`、`results_complete=true`（元数据完整性）、envelope `operation_id` 留存、result_snapshot_id 不变。

零片段链路：低分受控 VLM 响应 → 严格 `_assert_zero_clip_proven` 路径 → materialize 合法零片段 succeeded、提交零结果快照、查询 `total=0` 且 `results_complete=true`、issues 为空。

`scripts/demo_task_tools.py --synthetic` 实际输出（隔离 TemporaryDirectory，内置受控 stub，完成后删除临时根）：

```
[demo] start_collection: job_id=20d3... operation_id=op_3cd9...
[demo] status: succeeded progress={'job_initialized': True, 'known_stage_count': 8, 'succeeded_stage_count': 8}
[demo] stage counts: {'succeeded': 8}
[demo] results: total=1 complete=True
[demo]   clip=625f... file_available=True integrity=verified
[demo] after deleting source/export/work dirs: total=1 operation_id=op_3cd9... all_available=True
```

数据隔离：demo 与媒体测试均显式设置 `GIFAGENT_TASK_DB` / `GIFAGENT_LIBRARY_DB` 指向临时根，并 monkeypatch `app.task_engine.orchestrator.request_background_sync` 为 no-op，job succeeded 不触发真实桌面导出；不消费生产队列，不修改历史数据。

## 5. 迁移 / 重试 / 删除目录证据

- **v4→v5 迁移**：`tests/task_engine/test_execution_schema.py` 用手工构造的真实 v4 库（v3+v4 迁移记录 + 旧行）验证升级保留行、`initialization_state='legacy'`、`result_generation=0`、`foreign_key_check` 干净、三次重开不重复迁移不丢配置。
- **retry 防穿透**：`test_strict_initialization.py` 覆盖整个目录/全部文件/单文件消失 → `needs_attention` + `SOURCE_MISSING` 且无部分行；恢复后同轮 retry 只回到 pending 不建阶段；恢复文件+新增文件后下一轮只初始化原冻结清单且 fingerprint 逐文件复核；初始化中途插入失败全部回滚；迟到观察不能覆盖 cancel/success；重激活先过共享交集守卫（冲突仅命令 failed + 事件）。
- **materialize 重试失效**：`test_materialize_retry_generation.py`：needs_attention clip 重试使 succeeded materialize 递增 generation、清活动登记、留历史快照；重复 retry 不扰动；claim 门槛在事务内检查 gif_clip 全终态或已验证零片段证据；STALE_RESULT 在正常与恢复两条路径分别注入验证（过期执行安静结束，不计媒体失败）。
- **删除目录查询**：见 §4。

## 6. 静态检查与遗留故障

全套回归（实施完成后运行）：

```
.\.venv\Scripts\python.exe -m pytest tests/ -q
2 failed, 2778 passed, 2 skipped, 37 warnings in 367.81s
```

两个失败与 Agent.md 记录的既有基线故障完全一致（实施前即存在，非本次引入）：

1. `test_active_review_api.py::TestProfilePreview::test_preview_does_not_publish`（FastAPI `Body(None)` 直调问题）
2. `token_sprint/test_snapshot_fts_rebuild.py::TestRebuildContract::test_rebuild_without_clear_skips_when_state_complete`（FTS rebuild 契约）

**无新增故障**；本次新增/修改的测试组（tests/task_engine、tests/agent、tests/test_tasks_api.py、tests/quality_lab）全部通过。

## 7. 未验证事项与边界

1. 真实 VLM/LLM（Ollama/DeepSeek）质量与端到端效果未验证；受控 stub 只证明链路。
2. 未构建/替换 EXE，未运行 PyInstaller 打包后的工具路径，未启动生产任务。
3. 授权模型为本阶段过渡形态：scope_id 过渡引用、宿主保存 namespace/request_key；跨会话恢复（LangGraph checkpoint）、取消/重试工具、资产 ID 迁移等按设计留后续阶段。
4. fingerprint 仍为既有廉价指纹（size+mtime+首尾块），不宣传为内容哈希；文件替换/移动后的旧任务恢复不在本阶段。
5. 并发验证覆盖双连接/双线程提交与双命名空间隔离；SQLite 跨进程多写者行为未做压力验证。
6. 实施中发现并修复的既有问题（最小修正边界）：`connect_task_db` 的 `PRAGMA journal_mode=WAL` 在其它连接持写锁时会立即报 "database is locked"（该 PRAGMA 不走 busy handler）——现在先设 busy_timeout、已为 WAL 时跳过设置、必要时短暂重试。这是 Task 6 异步工具并发的必要前提。

## 检查记录

- 全套测试：`pytest tests/ -q` → `2 failed, 2778 passed, 2 skipped`（失败项=Agent.md 既有基线故障，无新增）。
- `compileall -q app scripts tests` → 通过。
- `mypy app/services` → `Success: no issues found in 64 source files`（实施引入的 8 个类型错误已全部修复）。
- `git diff --check` → 干净（仅有 CRLF 换行提示）。
