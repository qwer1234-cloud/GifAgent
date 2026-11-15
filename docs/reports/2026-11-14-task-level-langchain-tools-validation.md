# 任务级 LangChain 工具实施验收报告

- 日期：2026-11-14
- 实施计划：[任务级工具实施计划](../superpowers/plans/2026-11-14-task-level-langchain-tools.md)
- 设计：[任务级 LangChain 工具设计 v0.3](../superpowers/specs/2026-11-14-task-level-langchain-tools-design.md)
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

## 8. Review 修复轮（2026-11-14，第二阶段）

外部 review 提出 7 项问题（1×P1 + 6×P2），全部修复并附专项回归测试：

1. **[P1] 真实 retry 后旧 materialize 仍可能再次执行** — 三处修复：
   - `repository.complete_stage_with_artifacts` 调整检查顺序：先取行做 generation 校验，再做租约校验——真实 retry（清租约+递增 generation）现在抛 `StaleResultError` 而非被误读为"无缓存"的 `LeaseOwnershipError`；
   - `worker._run_stage` 在运行 adapter 前新增 `_assert_claim_current`（重验 generation 与租约），运行中途到达的 retry 使旧执行在 adapter 之前终止；
   - `worker._try_recover` 不再吞掉 `StaleResultError`/`LeaseOwnershipError`（两者都终止旧执行，不重跑旧 context）。
   回归：`test_real_retry_terminates_inflight_execution`（真实 retry 注入后 adapter 调用次数为 0、无产物/快照/stage.failed）、`test_recovery_after_real_retry_runs_current_generation_once`（恢复路径恰好一次当前代执行并提交 g1）。
2. **[P2] 查询未验证 manifest 却返回 verified** — reader 现在加载两份 blob，分别校验大小/哈希/JSON，并用 `validate_materialize_result_pair` 做交叉校验；manifest 损坏或计数漂移报 `RESULT_INTEGRITY_ERROR`、total=0、绝不返回 verified。回归：`test_corrupt_manifest_snapshot_is_integrity_error`、`test_manifest_count_drift_reported_as_integrity_error`。
3. **[P2] 提交快照未做两份 JSON 计数一致性** — `_validate_manifest_structure` 增加非负约束并返回计数字典；新增 `validate_materialize_result_pair` 交叉核对 gif_count/failed_count/cancelled_count 与 result 对应列表。回归：`test_manifest_count_mismatch_with_result_rejected`、`test_negative_manifest_counts_rejected`、`test_manifest_failed_count_must_match_result_failed_list`、`test_consistent_pair_still_commits`。
4. **[P2] 前 25 个未就绪阶段挡住后续可执行任务** — materialize 就绪条件下沉到 `claim_stage` 的 SQL（gif_clip 全终态 或 已验证零片段证据），先筛选后 `LIMIT 1`；删除 Python 过滤辅助。回归：`test_blocked_materialize_does_not_hide_later_claimable_stage`（26 个未来 retry_wait clip 阻塞的 materialize 不挡最后的可执行 clip）。
5. **[P2] 工具异常转换未覆盖完整调用边界** — `_run_with_context` 重写：连接工厂/仓库构造/服务执行/close 全部包入边界；提交上下文缺失返回 `INVALID_ARGUMENT`；`start_collection` 的配置准备失败（RuntimeError/ValueError）映射 `CONFIG_UNAVAILABLE`；数据库错误映射 `DATABASE_BUSY`/`INTERNAL_ERROR`；兜底 `Exception` → `INTERNAL_ERROR`。回归：`test_connection_factory_failures_map_to_envelopes`、`test_missing_submission_context_rejected`、`test_config_preparation_failure_maps_to_config_unavailable`。
6. **[P2] 省略输出数量时误用宿主上限** — `_expand_params` 默认值改取冻结 `base_config.adaptive.max_output`，登记上限仅用于显式请求校验。回归：`test_omitted_max_output_uses_frozen_base_value`（省略→7，显式→100）。
7. **[P2] 冲突响应泄露已撤销授权范围的 job_id** — `_conflict_error` 现要求冲突 job 的 scope 仍在调用方当前 `allowed_scope_ids`。回归：`test_conflict_response_respects_current_scope_authorization`（撤销→details 无 ID，恢复授权→含 ID）。

Review 顺带指出的测试缺陷（`test_optional_dependency.py` 顺序依赖）也已修复：install-hint 测试改为隔离子进程（meta_path 屏蔽 langchain），消除 `langchain_core.tools` 缓存导致的假通过/假失败。

修复轮验证（实际命令与结果）：

| 命令 | 结果 |
|---|---|
| `pytest tests/task_engine/test_execution_submission.py tests/agent tests/task_engine/test_materialize_retry_generation.py tests/task_engine/test_result_snapshots.py tests/task_engine/test_execution_queries.py -q` | 83 passed |
| `pytest tests/task_engine -q` | 528 passed |
| `pytest tests/agent -q`（真实 FFmpeg 媒体验收重跑） | 16 passed（30.8s） |
| `pytest tests/ -q`（全套重跑） | 见 §8.1 |
| `mypy app/services` | Success: no issues found in 64 source files |

### 8.1 修复轮运行结果

- `pytest tests/task_engine -q` → **528 passed**（全部通过，无新增故障）。
- `pytest tests/agent -q` → **16 passed**（含两条真实媒体链路；`scripts/demo_task_tools.py --synthetic` 亦复验通过）。
- 全套 `pytest tests/ -q` → **`2 failed, 2792 passed, 2 skipped`**（失败项仍为 Agent.md 既有基线故障：`test_preview_does_not_publish`、FTS rebuild 契约；无新增故障）。
- `compileall -q app scripts tests` 与 `git diff --check` → 通过。

## 9. Review 第二轮修复（2026-11-14）

复审发现 2 个 P2 回归，均已修复并附专项回归测试：

1. **[P2] 查询工具错误地强制要求提交上下文** — 上一轮把 `context.submission` 校验放进了公共边界 `_run_with_context`，导致合法的只读 `ToolContext(access, submission=None)` 无法使用两个查询工具。修复：校验移回 `start_collection` 的动作内（提交需要持久化请求键绑定；读取只需当前授权）。回归：`test_read_only_context_can_query_without_submission`（只读上下文查询 status/results 正常、未知 job 报 JOB_NOT_FOUND、start_collection 仍拒绝）。
2. **[P2] 整个任务的 64 MiB 累计读取上限失效** — 上一轮重写时遗漏了 `running_total[0]`，只检查当前视频的 `result_size + manifest_size`。修复：恢复 `running_total[0] + combined > MAX_JOB_SNAPSHOT_BYTES` 检查（当时仅恢复累计返回限制；真正加载前检查在第三轮修复完成）；legacy 文件回退路径也补上 stat 前置的累计检查。回归：`test_cumulative_64mib_limit_enforced_across_videos`（5 份单份合规、累计约 73 MiB 的快照 → 前 4 份加载、第 5 份以 `RESULT_TOO_LARGE` 跳过且 total=4、results_complete=false）。

### 9.1 第二轮修复运行结果

- `pytest tests/task_engine tests/agent -q` → **546 passed**（含全部专项与真实媒体链路）。
- `mypy app/services` → **Success: no issues found in 64 source files**。
- 全套 `pytest tests/ -q` → **`2 failed, 2794 passed, 2 skipped`**（失败项仍为 Agent.md 既有基线故障：`test_preview_does_not_publish`、FTS rebuild 契约；无新增故障）。

## 10. Review 第三轮修复（2026-11-14）

复审指出上一轮的"加载前检查"不成立：快照 `SELECT` 本身携带两份 BLOB，`fetchone()` 时已全部进入 Python 内存，大小检查发生在加载之后。修复：

- 快照读取改为**同一读事务内两段式**：先以 `length(result_bytes)` / `length(manifest_bytes)` 查询记录大小与实际存储字节长度（不加载 BLOB），依次检查单份 16 MiB（记录值与实际值都查）、累计 64 MiB、记录值与实际值一致性；全部通过后才经 `_load_snapshot_blobs`（独立加载点）取 BLOB。
- 回归测试升级为直接观测加载点：`test_cumulative_64mib_limit_enforced_across_videos` 现在断言 `loaded["blobs"] == 4` 且累计加载字节 ≤ 64 MiB——被拒绝的第五份 BLOB 确认从未进入内存（此前实现下该断言会得到 5 次加载而失败）。

### 10.1 第三轮修复运行结果

- `pytest tests/task_engine tests/agent -q` → 见 §10.2 回填。
- `mypy app/services` → Success: no issues found in 64 source files。
- 全套 `pytest tests/ -q` → 见 §10.2 回填。

### 10.2 第三轮修复运行结果（回填）

- `pytest tests/task_engine tests/agent -q` → **546 passed**（含真实 FFmpeg 媒体链路）。
- `mypy app/services` → **Success: no issues found in 64 source files**。
- 全套 `pytest tests/ -q` → **`2 failed, 2794 passed, 2 skipped`**（失败项仍为 Agent.md 既有基线故障：`test_preview_does_not_publish`、FTS rebuild 契约；无新增故障）。


## 11. 文档收尾与复审关闭（2026-11-15）

- 代码基线：714eb85e；设计更新为 v0.3，实施计划标记七个交付任务及三轮修复完成。原逐步实施内容归档，不将未记录的每一步 RED/GREEN 自动认定为已经验证。
- 最近独立复审实际运行：task_tools、optional_dependency、execution_queries 三组共 28 passed / 1 warning。在 SQLite row_factory 层观察累计上限回归：实际加载 4 份 BLOB，共 58,723,875 字节，低于 67,108,864 字节；第五份未进入 Python 行对象。上一轮加载前限制问题关闭。
- 本次仅更新文档并核对已安装 langchain-core=1.8.0；没有重跑全套、启动生产 Worker、执行生产迁移或替换 EXE。
- 用户本次指定视频测试未执行，未生成该视频的 GIF，也未用合成视频替代后宣称该指定视频通过。此前非露骨合成媒体 + 受控 VLM/LLM 的验证记录继续有效，其结论范围不扩展。
- 全套两项遗留失败仍未解决；真实模型质量、模型自主选工具、打包运行与生产迁移仍未验收。实现完成与生产发布验收分别记录。
