# GifAgent Task-Level LangChain Tools Implementation Plan

> **交接状态（2026-11-15）：** 任务 1–7 已交付，代码复审基线为 `714eb85e`。不要重新执行整份实施计划。下文分步内容保留为原计划记录和维护参考；具体运行证据见验收报告，不追认未记录的每一次 RED/GREEN 过程。

**Goal:** 提供三个可被 LangChain 实际调用的任务工具，复用现有 Worker，确保幂等提交、严格初始化、可靠重试和媒体清理后的结果查询。

**Architecture:** HTTP 与 LangChain 共享框架无关的应用服务，Task Engine 仍独占阶段调度。Repository 原子维护 job/提交记录、初始化状态、materialize 当前 generation 与不可变结果快照；工具读取当前授权范围内的状态和元数据。

**Tech Stack:** 现有 Python（项目要求 >=3.11）、Pydantic 2、SQLite、pytest、FFmpeg；langchain-core 通过可选 agent 依赖组引入，已安装并锁定版本为 langchain-core 1.8.0。

**Spec:** [任务级 LangChain 工具设计 v0.3](../specs/2026-11-14-task-level-langchain-tools-design.md)。维护前完整阅读该设计和仓库根目录 `Agent.md`；若代码已变化，先核对调用链，不能只按本文件旧行号操作。

## 当前交付状态

- [x] Task 1：类型、scope、v5 迁移 — `5a9f0071`。
- [x] Task 2：共享配置、幂等提交、范围互斥 — `c0d98b39`。
- [x] Task 3：严格初始化与重试 — `7d5cc0ce`。
- [x] Task 4：materialize 版本与持久快照 — `548c9d74`。
- [x] Task 5：状态、授权和结果查询 — `e253c4ca`。
- [x] Task 6：三个 LangChain 工具与可选依赖 — `54b16977`。
- [x] Task 7：隔离媒体演示及交付证据 — `5089f570`。
- [x] 三轮审查修复 — `e81f5740`、`3eab7b6d`、`714eb85e`；最后一项 BLOB 加载前限制已独立复核关闭。

证据：[验收报告](../../reports/2026-11-14-task-level-langchain-tools-validation.md)。报告记录合并组 546 passed，全套 2794 passed / 2 failed / 2 skipped；最近独立复审相关组 28 passed。这些是各自运行的结果，不等同于本次文档更新重新跑过全套。

未完成/未验证边界：两个既有失败仍未解决；真实模型质量、模型自主选工具、EXE 打包运行及生产迁移未验收。后续阶段不在本计划中追加实施。用户此次指定视频测试未执行，未产生新的 GIF 验证结论。

最终约定：读取工具仅需要 AccessContext；只有 start_collection 要求 SubmissionContext。快照读取在同一读事务先查长度/大小，通过单份与累计上限后才加载 BLOB。materialize 提交先检查 generation 再检查租约，旧执行在失去版本或租约时终止。

## Global Constraints

- 工具只有 start_collection、get_job_status、get_job_results；不新增模型 retry/cancel、细粒度阶段工具或完整 Agent。
- 应用服务不导入 FastAPI、LangChain、Gradio，不启动 UI 或 Worker。
- 新工具 `adaptive.clear_output_dir=false`；工作/导出/数据库目录均由可信宿主指定。
- max_videos/max_output_per_video 严格正整数，拒绝 bool/字符串/0/负数/额外字段。
- 分页默认 20、最大 100；offset 默认 0、非负；对外错误消息最多 4096 字符且脱敏。
- 每份 result/manifest 原始 JSON 各不超过 16 MiB；job 单次读取累计不超过 64 MiB。
- initialization_state=legacy/uninitialized/complete；不新增 job 状态枚举。
- operation_id 是持久化逻辑操作 ID，同键重放保持相同；request_trace_id 仅表示一次调用。
- candidate_id 本阶段固定 null，不连接 library.db 做身份关联；analysis_record_id 单独保留。
- 每次工具调用独立连接；异步执行在线程内创建/关闭连接，禁止跨线程共享默认 SQLite 连接。
- 所有测试和示例用临时数据库、合成媒体/复制品；不得消费生产队列、修改历史评价/学习开关或替换 EXE。
- 保留当前工作区他人改动，不 reset/checkout 覆盖，不 git add .；运行数据、导出媒体不入 Git。

## Review Focus

以下五类输入已分配专项测试，最终复核不能只看普通成功用例：

1. 源目录在提交后整体消失、恢复后同轮 retry 穿透：任务 3。
2. API 与工具相反提交顺序、父子目录或不同根引用同文件、取消后重新激活：任务 2、3。
3. materialize 已成功但上游失败 clip 重试；旧恢复文件重放或旧代迟到提交：任务 4。
4. 清空源目录/导出目录/工作目录后查询；数据库快照被破坏与媒体缺失的区别：任务 5、7。
5. 并发工具调用的身份/请求键串线、授权撤销后的幂等重放：任务 2、6。

## 原实施准备与执行方式（归档参考）

- 阅读设计、Agent.md，运行 `git status --short`、`git branch --show-current`，记录工作树基线。当前已知 README、pipeline、worker、UI、测试存在其他未提交改动，不能假设 clean checkout。
- 确认本计划和 v0.2 设计均能读取。两份文档可能尚未提交；如果换 checkout，必须同时携带文档与必要的当前工作区改动，不从旧 master 推测当前源码。
- 先运行改造前相关基线，记录实际输出：`.\.venv\Scripts\python.exe -m pytest tests/test_tasks_api.py tests/task_engine/test_repository.py tests/task_engine/test_control_config_snapshot.py -q`。历史 59 passed / 2 warnings 仅供比较。
- 执行任务 1→2→3→4→5→6→7。不要只做工具 decorator 后宣称完成；任务 4/5 是媒体删除后可查询的必要条件。
- 每任务先写会失败的行为测试，确认因目标行为缺失而失败，最小实现后运行对应回归。不得把导入错误、缺 FFmpeg 或环境错误当作有效 RED。
- 每任务完成后审核 diff、记录检查结果；若提交，仅 stage 本任务文件/相关 hunk。共享脏文件用 `git add -p`，不要夹带他人修改。用户要求另一个 Agent 实施，不要求本轮发起线程、PR、合并或发布。

## 文件职责与固定接口

路径均相对于仓库根目录。下列类型保留原实施时的接口约定；当前精确签名以源码为准，设计仍是行为依据。

| 文件 | 职责 |
|---|---|
| app/task_engine/execution_models.py | 框架无关请求、上下文、提交/状态/结果 DTO、业务异常 |
| app/task_engine/execution_config.py | 共享配置准备；调用现有 normalize/hash/freeze，不复制另一套算法 |
| app/task_engine/execution_scopes.py | scope 不可变注册、规范化路径和集合/目录交集 |
| app/task_engine/execution_service.py | 按当前授权提交/查询，调用 Repository 与 reader |
| app/task_engine/result_snapshots.py | 两份结果原始字节校验与不可变快照 payload |
| app/task_engine/result_reader.py | 一致读视图、当前版本、分页、媒体 stat |
| app/agent/tool_models.py | 模型可见输入 schema 与统一 envelope |
| app/agent/tool_context.py | 可信 per-call context provider；不导入业务 UI |
| app/agent/task_tools.py | 延迟导入 langchain-core，工具工厂，invoke/ainvoke |
| scripts/demo_task_tools.py | 显式隔离库、scope、三个真实工具、受控 Worker 演示 |

`execution_models.py` 定义以下数据类型，字段从 spec 逐项落实，使用 dataclass 或 Pydantic，不允许传播 sqlite3.Row 到工具返回：

```python
AccessContext(namespace: str, allowed_scope_ids: frozenset[str])
SubmissionContext(access: AccessContext, request_key: str, scope_revision: int | None = None)
StartCollectionRequest(scope_id: str, max_videos: int | None = None,
                       max_output_per_video: int | None = None)
LegacySubmissionRequest(directory: str, config_json: dict, video_paths: list[str] | None,
                        limit: int, extensions: str)
ScopeSnapshot(namespace: str, scope_id: str, scope_revision: int,
              directory: str, video_paths: tuple[str, ...], extensions: tuple[str, ...],
              base_config: dict, max_output_per_video: int, scope_digest: str)
PreparedJob(command: CreateJob, config_hash: str)
PreparedSubmission(namespace: str, request_key: str, scope_id: str, scope_revision: int,
                   scope_digest: str, request_digest: str, normalized_request_json: str)
SubmissionResult(job_id: str, operation_id: str | None, job_status: str,
                 reused: bool, selected_video_count: int, config_hash: str)
```

`ScopeSnapshot.base_config` 包含宿主明确的工作/导出目录，注册与加载都深复制，避免 frozen 外壳下 dict 被修改。scope_revision 为正整数；新请求未指定修订时用该 scope 已登记最大修订，重放始终先用原记录修订。摘要采用稳定规范化 JSON，不含临时端点。PreparedSubmission 不自行生成随机请求键。

此外定义 `JobStatusView`（spec 6.2）、`ResultPage`/`ResultItem`（spec 6.3）、`ExecutionError(code, message, retryable, details)` 和 `PreparedVideo(path, fingerprint)`。错误码保持 spec 6.4；内部 `StaleResultError` 不直接当作媒体失败。

服务使用请求级 repo，不拥有它的连接生命周期，这样旧 API 可复用 Depends(get_task_repo)：

```python
TaskExecutionService(repo: TaskRepository)
TaskExecutionService.create_legacy(request: LegacySubmissionRequest, base_config: dict) -> JobRecord
TaskExecutionService.start_collection(request: StartCollectionRequest, context: SubmissionContext) -> SubmissionResult
TaskExecutionService.get_job_status(job_id: str, access: AccessContext, *, detail_limit: int = 20,
                                    detail_offset: int = 0) -> JobStatusView
TaskExecutionService.get_job_results(job_id: str, access: AccessContext, *, limit: int = 20,
                                     offset: int = 0) -> ResultPage
```

HTTP 请求依赖、工具调用包装各自创建/关闭连接。不得把单个 service/repo 捕获成可跨线程复用的全局实例。

## Task 1: 类型契约、scope 与 v5 迁移

**Files:** Create `execution_models.py`、`execution_scopes.py`；Modify `app/task_engine/schema.py`、`models.py`、`stages.py`；Create `tests/task_engine/test_execution_schema.py`、`test_execution_scopes.py`。

**Interfaces:** 输出上述 DTO；`register_scope(repo: TaskRepository, snapshot: ScopeSnapshot) -> ScopeSnapshot`，`load_scope(repo, namespace: str, scope_id: str, revision: int | None) -> ScopeSnapshot`；`scopes_overlap(directory_a: str, paths_a: tuple[str, ...], directory_b: str, paths_b: tuple[str, ...]) -> bool`。后者纯路径判断，不访问磁盘。

- 写迁移/范围失败测试，断言：

```python
# test_v4_upgrade_and_reopen_preserves_rows
assert old_job['initialization_state'] == 'legacy'
assert old_stage['result_generation'] == 0
assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
# 三次重开不重复迁移、不丢旧 config_json/artifacts。
# test_scope_registration_freezes_safe_config
assert saved.base_config['adaptive']['clear_output_dir'] is False
assert original_config['adaptive']['clear_output_dir'] is True
# test_scope_snapshot_cannot_be_overwritten: 同键不同摘要 -> STORAGE_INTEGRITY_ERROR。
# test_scope_rejects_empty_or_escape: 空清单、目录外链接目标 -> INVALID_ARGUMENT。
```

- 运行 `.\.venv\Scripts\python.exe -m pytest tests/task_engine/test_execution_schema.py tests/task_engine/test_execution_scopes.py -q`，确认目标失败。
- 按 spec 7.4 实现新表、约束与索引；旧 schema 打开路径同样应用迁移。scope 规范化、hash 校验及正数上限在注册处落实；保存/加载不允许用当前 YAML 重建。
- StageRecord/StageContext 增加 `result_generation: int = 0`，更新从 row 转模型的集中函数，保留旧构造调用兼容。结果字段详情在任务 4 实现。
- 跑新测试及 `tests/task_engine/test_schema_v4_reopen.py tests/task_engine/test_stage_adapter.py`，期望全通过；不修改真实数据库验证迁移。
- 审核并提交本任务相关变更，建议提交说明 `feat: add task execution scope and snapshot schema`。

## Task 2: 共享配置、原子幂等提交与跨入口交集

**Files:** Create `execution_config.py`、`execution_service.py`、`tests/task_engine/test_execution_submission.py`；Modify `repository.py`、`execution_scopes.py`、`app/routers/tasks.py`、`tests/test_tasks_api.py`；必要时增补 `tests/quality_lab/test_runner.py`。

**Interfaces:** 输入任务 1 DTO；execution_config.py 输出 `build_business_config(base_config: dict, overrides: dict, *, video_paths: list[str] | None, limit: int, extensions: str) -> dict`（深合并至业务 hash）、`prepare_job(command: CreateJob) -> PreparedJob`（只冻结运行端点，保留传入业务配置/hash）。Repository 输出 `submit_prepared_job(prepared: PreparedJob, submission: PreparedSubmission | None = None) -> SubmissionResult`。保留 `create_job(CreateJob) -> JobRecord` 包装；新增 `assert_no_active_overlap(directory: str, video_paths: tuple[str, ...], *, exclude_job_id: str | None = None) -> None`，由持有写事务的调用者使用，不内部 commit。

- 写测试 `test_idempotency_survives_terminal_and_return_loss`、`test_concurrent_submit_one_job`、`test_replay_skips_source_config_endpoint_io`、`test_revoked_scope_blocks_replay`、`test_overlap_is_symmetric_across_entry_points`。核心断言：

```python
assert first.job_id == replay.job_id
assert first.operation_id == replay.operation_id
assert replay.reused is True
assert job_count == request_count == 1
endpoint_resolver.assert_not_called()  # 已命中重放；配置读取/源文件检查同样未调用。
assert no_overlap_quality_lab_jobs == 2
```

- 参数化交集：{v1,v2} 与 {v2,v3} 拒绝、{v1} 与 {v2} 允许、空清单全目录与子集拒绝、父子目录拒绝、不同 directory_key 下同一路径拒绝；旧 API/新工具两个提交顺序都测。使用两个独立 SQLite 连接和 barrier 测并发，不共享连接。
- 运行新测试确认目标失败；提取旧 route 中深合并/normalize/action hash/business hash 的逻辑。端点冻结放事务外，preserve 原 hash 顺序；旧 API 的配置读取失败回退保留在路由，service 不导入 FastAPI。
- 实现快速查重→原 scope/参数校验→未命中配置准备→事务内二次查重→共享交集→job/request 一次提交。注入 request 插入失败验证 job 一并回滚；事务内不得再次调用端点解析器。
- 创建路由保持 Depends(get_task_repo) 和 HTTP 返回，通过请求级 service.create_legacy 复用；Repository.create_job 的其他调用方必须走同一个交集检查，不能只改工具路径。旧 API 无提交上下文不生成 request 记录。
- 新工具 job 初始化为 uninitialized、关联 input_contract_version=1；端点自动解析和作用域版本不进入错误返回。冲突 ID 对当前宿主不可见时剔除。
- 跑新测试、`tests/test_tasks_api.py tests/task_engine/test_repository.py tests/task_engine/test_control_config_snapshot.py tests/quality_lab/test_runner.py`。仅明确交叠场景的预期由允许改为 409，不批量改旧断言求绿。
- 审核并提交，建议 `feat: unify idempotent task submission and overlap checks`。

## Task 3: 严格初始化与 retry 防穿透

**Files:** Modify `orchestrator.py`、`worker.py`、`repository.py`；Create `tests/task_engine/test_strict_initialization.py`；增补现有 `test_orchestrator.py`、`test_worker.py`。

**Interfaces:** 复用现有 `initialize_job(repo, job_id) -> list[str]`、`advance_job(repo, job_id) -> str`；新增 `TaskRepository.commit_strict_initialization(job_id: str, expected_request_digest: str, videos: tuple[PreparedVideo, ...]) -> None`、`record_initialization_error(job_id: str, error: ExecutionError) -> None`，各自拥有一个短事务。

- 写 `test_missing_directory_enters_attention`、`test_retry_returns_pending_without_same_round_success`、`test_init_is_atomic`、`test_retry_rechecks_frozen_list_and_fingerprints`、`test_reactivation_respects_overlap`。

```python
assert job.status == 'needs_attention'
assert job.initialization_state == 'uninitialized'
assert job.last_error['code'] == 'SOURCE_MISSING'
assert video_count == stage_count == 0
assert advance_job(repo, job_id) == 'pending'  # 已追加 retry 命令。
assert stage_count_after_retry == 0
# 恢复文件、加入一个新文件后下一轮：只初始化原清单，fingerprint 对每个原文件被调用。
```

- 测试部分文件、全部文件、整个目录消失；初始化插入中途失败全部回滚；complete 却缺视频不能假成功；legacy 空目录仍保持旧行为。增加 `test_late_initialization_observation_cannot_overwrite_cancel_or_success`，两条写回路径均按 pending/uninitialized 条件提交。
- 运行专项测试确认失败；严格分支使用提交记录清单。全部文件校验/指纹在事务外，事务内复核 pending 和摘要后批量建行；不要循环调用带 commit 的旧方法。
- Worker 取消严格作业的目录缺失跳过。retry 未初始化任务改回 pending 后 advance_job 立即 return；在所有严格未初始化路径加聚合保护，不只修重试分支。
- retry 重新激活先调用共享交集守卫，冲突仅命令 failed + 事件，不修改 job/阶段；无可重试阶段的重复命令不扰动成功任务。初始化错误成功后清除，保留历史事件。
- 跑专项及 `tests/task_engine/test_orchestrator.py tests/task_engine/test_worker.py tests/task_engine/test_control_config_snapshot.py`，期望全部通过。
- 审核并提交，建议 `fix: make strict task initialization retry safe`。

## Task 4: materialize generation、碰撞隔离与持久结果提交

**Files:** Create `result_snapshots.py`、`tests/task_engine/test_result_snapshots.py`、`test_materialize_retry_generation.py`；Modify `repository.py`、`orchestrator.py`、`worker.py`、`models.py`、`stages.py`、`app/pipeline/stages/materialize.py`；必要时适配 `adaptive_adapter.py`，保留 `artifacts/store.py` 的碰撞规则。

**Interfaces:** `ResultSnapshotPayload(job_id, video_id, stage_id, generation, result_bytes, result_sha256, result_size, manifest_bytes, manifest_sha256, manifest_size, format_version, outcome)` 位于 result_snapshots.py；`prepare_result_snapshot(stage: StageRecord, artifacts: tuple[ArtifactRef, ...], outcome: str, *, context: StageContext) -> ResultSnapshotPayload` 在事务外执行，context 提供 job/video 身份及冻结配置中的导出根。现有 complete_stage_with_artifacts 增加 keyword-only `expected_generation: int = 0, result_snapshot: ResultSnapshotPayload | None = None`；非 materialize 不要求快照，materialize 正常/恢复提交必须提供。

- 写专用格式测试：旧无版本 result、v1 result、未知版本、计数不符、NaN/非法区间、重复 clip、路径越界、缺两份 JSON、超过 16 MiB。必要的导出根校验通过冻结 job 配置由 Worker 提供给准备器，不从模型输入取。
- 写原子性和重试测试，核心断言：

```python
assert old_stage_id == new_stage_id
assert new_generation == old_generation + 1
assert old_snapshot_bytes == saved_old_snapshot_bytes
assert current_artifacts_before_new_commit == []
assert current_generation_new_result_commits_without_collision
assert old_generation_commit_raises_stale_result
# 同代同 artifact_id 不同 hash 仍抛 ArtifactCollisionError。
# 注入快照/事件 INSERT 失败：stage 不终结、artifact 与快照均无新增。
```

- 测 `test_retry_failed_clip_invalidates_successful_materialize`：失败 gif_clip 重试使原成功 materialize 递增版本且旧结果不可见；一个 clip 非终态时不能 claim materialize；全部终态后可领取。另测真实零片段的合法 materialize 不被门槛永久挡住。
- 运行专项确认失败。materialize 新 result 加 schema_version=1/stage=materialize，成功条目补 `size_bytes`（旧格式无大小允许 null）。专用解析器兼容 v0，别把通用 succeeded 依赖读取放宽。
- retry 事务只对受影响视频失效 materialize，清旧活动登记、留历史快照；同一事务重置阶段/版本。claim_stage 在 SQL/事务内检查依赖就绪；零片段只认可此前创建时已验证的 rank_dedup 零片段证据，不能以“无 gif_clip 行”单独证明合法零结果。
- materialize 工作目录加入 gN，保存/恢复 envelope 带 generation；g0 兼容旧目录/旧 envelope，g1+ 拒绝无代信息。更新 StageRecord 所有构造及传递路径；同代自动崩溃恢复不额外递增版本。
- Worker `_commit_stage_result` 增加必需的 `context: StageContext` 参数，正常/恢复两处调用一起更新：读取同一份已验证 JSON 字节构造 payload，Repository 只做数据库操作和校验已准备字段。提交事务同时校验归属、租约、expected_generation，写 artifacts/snapshot/status/event。过期结果应结束本次旧执行，不触发当前代 fail_stage，也不能被 _try_recover 的宽泛 except 吞掉后重跑旧 context。为两条路径分别注入 STALE_RESULT 验证。
- 跑专项及 `tests/task_engine/test_artifacts.py tests/task_engine/test_materialize_resolver.py tests/task_engine/test_materialize_production.py tests/task_engine/test_production_artifact_contract.py tests/task_engine/test_worker.py tests/task_engine/test_stage_adapter.py`。既有 materialize 测试 fixture 补真实结果对，不能关闭快照要求绕过测试。
- 审核并提交，建议 `feat: persist generation-bound materialize results atomically`。

## Task 5: 状态、授权和持久结果查询

**Files:** Create `result_reader.py`、`tests/task_engine/test_execution_queries.py`；Modify `execution_service.py`、`execution_models.py`、`result_snapshots.py`。

**Interfaces:** `JobResultReader(repo: TaskRepository).read(job_id: str, *, limit: int = 20, offset: int = 0) -> ResultPage`；service 先核对 AccessContext/提交归属再委托。reader 内部不做新的授权推断，外部只能经 service 调用。

- 写 `test_results_survive_media_export_and_work_cleanup`、`test_partial_attention_results_visible`、`test_retry_hides_only_affected_video`、`test_corrupt_snapshot_is_not_missing_media`、`test_authorization_precedes_lookup`、`test_pagination_snapshot_changes`。

```python
assert result_after_cleanup.total == result_before_cleanup.total
assert all(item.file_available is False for item in result_after_cleanup.items)
assert result_after_cleanup.job_status == 'succeeded'
assert result_after_cleanup.results_complete is True  # 元数据完整性。
assert result_after_cleanup.items[0].candidate_id is None
assert result_during_retry.results_complete is False
assert snapshot_before_retry != snapshot_during_retry
```

- 删除操作仅限 tmp_path 内已核实的测试根。还测内部 reader 的 legacy 文件回退、旧文件丢失→RESULT_UNAVAILABLE、损坏 blob→RESULT_INTEGRITY_ERROR、有媒体但 stat 拒绝→issue，均不修改 job_status。严格工具作业即使原 JSON 仍在，缺快照也返回 RESULT_UNAVAILABLE；legacy 回退不扩大 service 对旧 job 的授权。
- 运行专项确认失败。实现单次一致读视图，先检查 blob 长度/累计长度再加载，16 MiB/64 MiB 上限不能在全量载入后才判断；事务结束再 stat 媒体。两份 JSON 做结构/hash 校验，合法旧格式单独标记，不放宽全局校验。
- 只取当前 stage/generation 状态允许的快照，不 SELECT 最新终态回退；异常多阶段拒绝。分页稳定排序与摘要按 spec 6.3；受影响视频隐藏后 total 反映当前可见集，未完成不能返回 complete=true。
- 实现状态聚合和 job 初始化错误；不暴露可信配置、凭据和跨 namespace ID。连接异常统一业务错误，查询本身成功时需要关注的媒体状态保留在 data/issues。
- 跑专项、`tests/test_tasks_api.py tests/task_engine/test_result_snapshots.py tests/task_engine/test_materialize_retry_generation.py`，期望全部通过。
- 审核并提交，建议 `feat: query authorized task status and durable GIF results`。

## Task 6: LangChain 薄适配与可选依赖

**Files:** Create `app/agent/__init__.py`、`tool_models.py`、`tool_context.py`、`task_tools.py`、`tests/agent/test_task_tools.py`、`test_optional_dependency.py`；Modify `pyproject.toml`、`uv.lock`。

**Interfaces:** `ToolContext(access: AccessContext, submission: SubmissionContext | None)`；`build_task_tools(connection_factory: Callable[[], sqlite3.Connection], context_provider: Callable[[Mapping[str, Any]], ToolContext]) -> list[BaseTool]`。BaseTool 类型在 TYPE_CHECKING 或延迟导入处引用，导入 app/agent 不能强制导入 LangChain。provider 从宿主 RunnableConfig/容器提取上下文，映射规则写在示例中，模型参数字典绝不能成为授权来源。

- 先查 [LangChain 官方 Tools 文档](https://docs.langchain.com/oss/python/langchain/tools) 及所选版本 reference，确认 StructuredTool/BaseTool、RunnableConfig、错误处理和 ainvoke 行为；在 agent 可选依赖组添加 langchain-core，更新锁文件。文档中的完整 Agent ToolRuntime 示例不表示本阶段必须引入完整 Agent。测试真实工具对象，不能用自造 decorator 代替。
- 写参数/上下文测试：三个工具的模型 schema 不包含 namespace/request_key/数据库路径/config_json；未知字段、bool/字符串数量、0/越界均返回 INVALID_ARGUMENT，未创建 job；拒绝调用不泄露 operation_id。
- 写真实 invoke/ainvoke 测试：同键并发返回同一操作/作业；两个 namespace 各自合法不同范围同时调用，结果不串；撤销权限后重放拒绝；工具错误为 JSON 可序列化统一 envelope。
- 运行新测试确认目标失败。实现每调用独立连接/服务构造，sync 和 async 共享业务路径；async 在线程内开连接并在 finally 关闭。必要时显式封装工具输入校验，使 schema 失败也按 spec 返回结构化错误，不仅给不可解析字符串。
- 缺少 langchain-core 时仅主动 build_task_tools 返回明确安装提示 `uv sync --group agent`；在隔离子进程阻断 langchain 导入，验证 API/Worker 原入口仍能导入。不得卸载用户现有环境验证 optional 行为。
- 执行 `uv sync --group agent` 后跑 `.\.venv\Scripts\python.exe -m pytest tests/agent tests/task_engine/test_execution_submission.py tests/task_engine/test_execution_queries.py -q`；锁定版本和验证结果写交接报告。
- 审核并提交，建议 `feat: expose three task tools through optional LangChain adapter`。

## Task 7: 隔离媒体演示、回归与交付证据

**Files:** Create `scripts/demo_task_tools.py`、`tests/agent/test_task_tools_media.py`、`docs/reports/2026-11-14-task-level-langchain-tools-validation.md`；Update `README.md` 的相关使用段落，不覆盖现有改动。

**Interfaces:** 示例 CLI `python scripts/demo_task_tools.py --synthetic`；参数必须显式，脚本自身创建 TemporaryDirectory，数据库/源视频/工作/导出路径全部放其中；默认不指向真实库。生成小视频后注册 scope→构造工具→invoke 提交→受控 Worker→查询状态/结果。同键在例程内复用，真实 LLM 自主选工具不作为本阶段目标。

- 写媒体失败测试，固定受控 VLM/LLM 响应，但运行真实 FFmpeg 与实际阶段/Worker 产物提交。断言三工具贯通、正式 GIF 可解码、八阶段成功、至少一次 LLM stub 调用、结果与库/文件一致；另覆盖合法零片段。
- 复用既有生产链路 fixture 的受控服务/媒体模式；显式隔离 GIFAGENT_TASK_DB、GIFAGENT_LIBRARY_DB 和桌面同步目的地，或 patch `request_background_sync`，不得因模拟 job succeeded 触发真实桌面导出。不让真实网络/模型生命周期参与隔离验收。
- 运行媒体测试确认目标失败，实现示例与必要接线；示例输出 operation_id/job_id、实际状态及结果数，不输出完整配置/令牌。
- 通过工具查询后，在测试临时根内删除源/导出/工作目录，再次查询结果；验证元数据和 operation_id 留存、file_available=false。这项验证不能仅删一张 GIF 代替删目录场景。
- 跑 `.\.venv\Scripts\python.exe -m pytest tests/agent/test_task_tools_media.py tests/task_engine/test_full_production_stage_chain.py -q -s`。需真实 FFmpeg 的用例不能静默 skip 后宣称媒体验证通过；环境缺失明确报告阻塞。
- 跑相关全组 `.\.venv\Scripts\python.exe -m pytest tests/agent tests/task_engine tests/quality_lab tests/test_tasks_api.py -q`；按 Agent.md 再做全套/静态检查，保留旧基线故障与新增故障的区分：

```powershell
.\.venv\Scripts\python.exe -m compileall -q app scripts tests
.\.venv\Scripts\python.exe -m pytest tests/ -q
.\.venv\Scripts\python.exe -m mypy app/services
git diff --check
```

- 若全套失败，记录精确测试名、错误和基线对比；不得静默忽略或因历史记录说它“已知”就不验证。新增功能/相关回归未通过不能标记本计划完成。
- 报告记录依赖版本、提交/工作树状态、测试命令和实际结果、真实/受控模型边界、迁移/重试/删除目录证据、数据隔离和未验证事项；文档中的待办仅在有证据时勾选。
- 审核并提交，建议 `test: validate task tools with isolated media and document handoff`。最终交付源码/测试/报告，不构建或替换 EXE、不启动生产任务。

## 完成门槛与后续 Agent 交接

必须同时满足：三个真实工具可调用；HTTP 协议回归通过；幂等/交集/初始化/重试/原子快照测试通过；删除媒体与目录后仍有结果元数据；optional 导入和异步上下文隔离通过；真实媒体链路有单独证据。文档、静态检查或假数据单测不替代完整媒体验收。

若执行中发现设计以外的上游失效传播、全局租约隔离或路径身份重构需求，先记录具体失败与最小修正边界，不顺手扩成完整 Agent/资产平台。已有代码对支持范围的行为与本文冲突时，以测试与当前源码核验后修订设计，不能静默降低承诺。

任务 1–7 已交付，三轮审查修复已合入当前代码基线。维护时先读上方交付状态与验收报告，再针对新需求/失败场景建立增量任务；不要把归档步骤当作尚未实施的任务。生产数据库未迁移，EXE 未发布。
