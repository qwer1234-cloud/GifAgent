# GifAgent 任务级 LangChain 工具接入设计

- 日期：2026-11-14
- 更新日期：2026-11-15
- 版本：v0.3，实施与三轮审查修复后的文档收尾。
- 实现/复审基线：`714eb85e`；本次文档提交不改变该代码基线。
- 状态：任务级工具已实施，相关审查问题已关闭；生产迁移、EXE 发布及真实模型效果验收尚未进行。
- 验收证据：[实施验收报告](../../reports/2026-11-14-task-level-langchain-tools-validation.md)。全套仍有两项遗留失败，不宣称全套通过。
- 实施计划：[任务级工具实施计划](../plans/2026-11-14-task-level-langchain-tools.md)。
- 需求范围：先完成任务级工具接口，其他改造分阶段进行。
- 关联设计：[Desktop Agent 总体设计](2026-11-04-desktop-agent-design.md)。本文细化其第一阶段，未覆盖的总体能力不视为已经完成。

## 1. 设计结论

现有代码可以接入 LangChain。主要工作是提取任务应用服务、补齐 Agent 调用所需的契约，再添加薄的 LangChain 适配层。

本阶段提供三个工具：

1. `start_collection`：提交采集作业，返回已持久化的 job_id。
2. `get_job_status`：查询当前执行状态、阶段统计及错误。
3. `get_job_results`：查询已正式发布的 GIF 结果和结果完整性。

内部仍由现有 Task Engine 执行 discover → sample → vlm → refine → synthesize → rank_dedup → gif_clip → materialize。不将各阶段注册成独立 Agent 工具。

本阶段的成功标准是：同一套应用服务可被现有 HTTP API 和 LangChain 工具调用；通过工具提交的作业能进入现有 Worker，并查询到真实状态与最终产物。

## 2. 范围与非目标

### 本阶段包含

- 创建采集作业的业务逻辑从 FastAPI 路由提取到应用服务。
- 任务状态和正式结果的结构化查询。
- 类型化参数、统一错误、当前授权、稳定逻辑操作 ID、持久化提交去重。
- 严格初始化状态与重试闭环；materialize 结果版本、快照持久化和重试失效。
- 共享 Repository 的跨入口视频范围交集检查，保留不相交 Quality Lab 任务并发。
- 可安装的 LangChain 工具适配模块与最小调用示例。
- 临时数据库、实际工具调用、现有 API 回归及小规模媒体执行验证的设计。

### 后续阶段处理

- 完整聊天 Agent、LangGraph 会话检查点、自动等待恢复协调器。
- Electron 桌面和打包后的后台生命周期管理。
- 独立采样、局部分析、指定区间重导出等工具。
- 素材资产 ID 迁移、网盘取回、跨目录批次、文件移动后的旧任务恢复。
- 自然语言边界反馈、纠正数据采集及个性化学习。
- 模型可调用的取消/重试工具；已有 API 的取消/重试继续保留。

“任务级接口完成”不表示完整 Agent、Desktop 或反馈学习已经完成。

## 3. 当前代码依据与改造位置

以下事实来自当前工作区源码检查；工作区已有其他未提交改动，后续实施应保留这些改动。

| 代码 | 当前职责 | 本阶段处理 |
|---|---|---|
| `app/routers/tasks.py:create_job` | 路径检查、配置加载/合并/规范化、哈希、入库及 HTTP 错误 | 提取框架无关的提交服务；路由保留请求/响应兼容 |
| `app/task_engine/repository.py` | 作业/阶段事务与产物登记 | prepared 提交、去重与范围交集；初始化批量提交；结果快照原子提交和 generation 校验 |
| `app/task_engine/orchestrator.py` | 初始化、编排、状态聚合 | 严格初始化状态、retry 防穿透、受影响 materialize 失效及依赖就绪 |
| `app/task_engine/worker.py` | 领取、执行、完成/恢复 | 缺失目录进入严格校验；generation 工作目录；正常完成/恢复共用快照提交 |
| `app/task_engine/adaptive_adapter.py` | 冻结配置执行阶段子进程 | 保持子进程方式，按需传递 generation 上下文，不运行完整 pipeline |
| `app/task_engine/artifacts/` | 产物类型、依赖和 manifest 校验 | 用于识别当前已提交的有效产物 |
| `app/pipeline/stages/materialize.py` | 发布 GIF 和结果清单 | 新 result 格式显式版本化；保留 direct/staged 既有发布布局 |
| `app/task_engine/schema.py` | 任务库及版本化迁移 | v5 新表及初始化/generation 列；不改现有 job 状态枚举 |

当前状态值为 pending、leased、running、succeeded、retry_wait、needs_attention、cancelled。查询接口沿用这些状态；不能凭空返回已支持 paused/resumed。

当前环境已安装 `langchain-core 1.8.0`，通过可选依赖组 agent 管理并写入 uv.lock；三个工具已接入。完整聊天 Agent 运行时仍留给下一阶段。

## 4. 分层与模块结构

```mermaid
flowchart TD
    API[现有 HTTP API] --> SVC[TaskExecutionService]
    LC[LangChain 三个任务工具] --> SVC
    Host[可信宿主上下文] --> LC
    SVC --> REPO[TaskRepository / 任务库]
    Worker[现有 Worker] --> REPO
    Worker --> Stages[既有处理阶段]
    Stages --> Results[正式发布结果与 manifest]
    Results --> Snapshot[Worker 校验并准备持久快照]
    Snapshot --> REPO
    REPO --> SVC
```

本阶段模块结构如下；当前函数签名以对应源码为准：

```text
app/task_engine/
  execution_models.py      # 应用服务请求、状态、结果、业务异常
  execution_config.py      # 共享配置规范化与事务外端点冻结
  execution_scopes.py      # scope 注册、路径规范化与范围交集
  execution_service.py     # 提交、状态、授权及结果查询入口
  result_snapshots.py      # 两份 JSON 校验与持久快照准备
  result_reader.py         # 当前 generation、完整性、分页和文件可用性
app/agent/
  __init__.py
  task_tools.py            # LangChain 适配和工具工厂
  tool_models.py           # 模型可见输入、统一返回结构
  tool_context.py          # 宿主注入的范围、身份、幂等信息
```

应用服务不导入 FastAPI、LangChain、Gradio，不启动 UI。现有 API 将 HTTPException 转换留在路由边缘；LangChain 适配层将同一业务异常转换为工具结果。

每次调用取得独立数据库连接，结束后关闭；异步执行在工作线程内创建连接。不能将默认 SQLite 连接捕获在工具闭包中再跨线程复用。StageRecord/StageContext 增加 generation 的兼容默认值，业务类型不依赖 LangChain。

## 5. 调用范围与配置管理

### 5.1 使用宿主登记的 scope_id

本阶段尚无完整资产注册表，因此采用过渡性 `scope_id`：可信宿主事先登记一个源目录及可选影片清单，工具只选择该范围。

每个范围包含：scope_id、scope_revision、绝对源目录、已选择的绝对 video_paths、允许的文件扩展名、冻结的基准配置、工作/输出目录及允许的参数范围。

- 范围注册属于程序接口或受控示例配置，不暴露为模型可写工具。
- 模型不直接传任意 SQL、Shell、数据库路径、模型服务地址或任意 config_json。
- 首版一个 scope 对应一个目录，所选视频必须在解析后的目录内且存在；不自动处理目录外的链接/别名文件。
- 注册时解析真实路径，按 Windows 大小写规范化绝对路径排序去重，拒绝空清单和目录外链接目标；清单及配置不可就地修改，变化时产生新 scope_revision。
- scope_id 是本阶段执行范围引用，不是永久素材身份；以后可以映射到 source_asset_ids。
- 示例程序必须显式选择数据库与测试目录，不能默认消费生产任务。

scope 必须持久化到任务库的 `task_execution_scopes`：主键为 namespace + scope_id + scope_revision，保存完整 snapshot_json、scope_digest 与创建时间。快照包含规范化文件清单、基准业务配置和限制；凭据使用环境变量/凭据存储引用，不写明文凭据。修订不可覆盖。宿主重启按原 ID 和修订加载快照，不能重扫目录或读取当前 YAML 来重建旧快照。新的目录扫描或配置变化只能创建新修订。

scope_revision 为正整数；首次请求未指定修订时使用该 scope 已登记的最大修订。已有请求重放优先使用提交记录中的原修订，不能因为出现新修订而改绑。

范围快照不等于永不过期的权限。每次调用由可信 provider 提供当前 AccessContext(namespace, allowed_scope_ids)，提交另带 SubmissionContext(request_key, scope_revision)。授权撤销依据宿主当前授权集合，不给不可变快照追加可变 revoked 状态。

查询通过 task_submission_requests.job_id 关联 namespace/scope。未知 job、其他 namespace、没有工具提交归属或已撤销范围统一返回 JOB_NOT_FOUND，避免泄露存在性；直接提交未授权 scope 返回 SCOPE_DENIED。模型不能覆盖隐藏上下文。旧 API 的访问控制不在本阶段替换。

快照丢失或摘要不符返回 STORAGE_INTEGRITY_ERROR，不用当前目录/YAML 重建。

### 5.2 模型可调参数

首版 start_collection 只允许可选的 max_videos 与 max_output_per_video：严格正整数，拒绝 bool、字符串自动转换、0、负数和超上限，不提供 0=无限语义。

- `max_videos` 只能缩小范围清单，按上述固定排序取前 N 个；省略表示整个已授权清单。
- `max_output_per_video` 映射到现有 adaptive.max_output，必须在宿主登记上限内；省略表示冻结配置中的值。
- 注册 scope 时复制基准配置，强制 adaptive.clear_output_dir=false，再规范化并计算快照摘要；不修改磁盘 YAML。提交时复核 false。基准 max_output 必须为正数且在宿主上限内，否则注册失败。工作/输出目录由宿主明确选择。
- 字段额外输入直接拒绝；不默默忽略模型拼错的参数。

共享准备顺序：深合并 → 设置 video_paths/_task → normalize_task_config → action_config_hash → compute_business_config_hash → 事务外 freeze_quality_runtime_config → 最终 config_json。保留现有业务哈希语义：除 config_hash 外的非下划线顶层键参与，task_work_dir/export_base_dir 也参与；自动解析的临时端点不进入请求摘要，不重新定义 config_hash。

新增 submit_prepared_job 接收已冻结配置，不在 Repository 事务内解析端点。既有 create_job 保留兼容包装，准备后调用共享事务方法；应用服务直接走 prepared 路径，不重复冻结。当前端点解析本来就在 BEGIN IMMEDIATE 之前；本次要保证幂等命中短路，不能误述为修复现有持锁 I/O。

## 6. 三个工具契约

以下为任务级工具的接口契约；已实施，旧 HTTP API 兼容边界见第 9 节。

### 6.1 start_collection

模型可见参数：

| 字段 | 类型 | 规则 |
|---|---|---|
| scope_id | string | 可信宿主登记的源范围 |
| max_videos | integer / omitted | 正整数，不超过范围文件数 |
| max_output_per_video | integer / omitted | 正整数，不超过宿主上限 |

宿主隐藏注入：namespace、request_key、scope_revision、冻结基准配置、授权目录、连接工厂。请求键不能由 LLM 自由生成。

成功返回：job_id、operation_id、job_status、reused、selected_video_count、config_hash。operation_id 是持久化逻辑操作 ID，本阶段一对一对应 job；同键重放保持不变。单次调用追踪另用 request_trace_id。首次通常 pending；跨目录多 job 操作留后续。

只提交，不在工具调用中同步跑完影片。返回 pending 表示已入队，不能表述为“GIF 已生成”或“Worker 已开始执行”。

### 6.2 get_job_status

模型可见参数：job_id，detail_limit（默认 20，上限 100），detail_offset（默认 0）。

返回：

- 当前 job_status、创建/更新时间、视频数和已知阶段数。
- 各阶段状态计数、当前执行阶段、需要处理的问题。
- 分页视频/阶段摘要与可重试错误；错误文本限制长度并隐藏敏感配置。
- progress 只包含 job_initialized、known_stage_count、succeeded_stage_count。job_initialized 来自严格任务 initialization_state=complete，不从 job_status 或视频数量推断；首版省略 stages_fully_expanded。
- 初始化错误从 task_jobs.last_error_json 读取，阶段错误保留原来源。对外消息最多 4096 字符且脱敏，完整缺失清单持久化、返回详情分页。

阶段数会因按片段展开而增加，不能把“成功阶段数/当前阶段数”显示成可信的整体完成百分比。首版不承诺剩余时间。

needs_attention 和 cancelled 如实报告，不能改写为 succeeded；未知 job 返回 JOB_NOT_FOUND。只允许查询当前宿主授权的 job，不因知道 ID 就获得全部数据库内容。

### 6.3 get_job_results

模型可见参数：job_id，limit（默认 20，上限 100），offset（默认 0）。

返回：job_status、results_complete、total、items、issues、result_snapshot_id、next_offset。

每个 item 包含 video_id、clip_id、candidate_id=null、可选 analysis_record_id、start_ts/end_ts、正式文件引用、sha256、已知大小、file_available、integrity。本阶段不连接 library.db；analysis_record_id 不能当作 candidate_id，不从文件名推断身份。

结果规则：

1. 单次短读事务获取 job、视频、当前 materialize 状态/generation 与快照的一致视图；之后关闭事务再做媒体 stat。
2. 仅当前 materialize 状态为 succeeded/needs_attention 且存在对应 `(stage_id, result_generation)` 快照时展示。部分发布成功也可查询，不沿用通用 succeeded-only 依赖读取器。
3. 当前阶段 pending/leased/running/retry_wait/cancelled 或版本失效时隐藏该视频旧结果；其他视频已提交结果继续可见。不能回退“最新终态”旧版本。多个无法判定当前归属的 materialize 阶段报完整性错误，不靠时间排序猜测。
4. 只有 job=succeeded、严格初始化 complete、全部已选视频当前快照有效时 results_complete=true。真实零片段需有已提交零结果快照；输入缺失不算零结果成功。
5. result 提供明细，materialize_manifest 提供汇总，两份都验证。检查 gif_count/succeeded 长度、失败/取消计数、有限且合法的时间区间、clip_id 唯一、sha256 格式、受控正式路径和格式版本。
6. 新结果的原片、GIF、导出目录乃至工作目录删除后仍从任务库返回元数据；不存在则 file_available=false。存在时只做基础 stat/已知大小核对，不默认重哈希大媒体；可用性不等于重新证明内容完整性，权限错误单独列 issue。
7. 快照损坏报 RESULT_INTEGRITY_ERROR；应有快照却缺失报 RESULT_UNAVAILABLE。保留 job_status，可返回其他正常视频项但 results_complete=false。原 JSON/媒体删除本身不使持久快照查询失败。
8. 固定按 video_id、start_ts、clip_id 排序。result_snapshot_id 为已选视频当前 stage/generation/status/快照摘要和查询格式版本的规范化摘要，重试隐藏/新提交都会改变；客户端发现变化从首页重读。file_available 是当前观察，不进入不可变快照摘要。
9. 无工具提交记录的 legacy 作业没有快照时，内部 reader 可兼容读取当前有效阶段的登记文件；这不扩大工具对旧 job 的授权。元数据充分且校验通过标记 verified；不足则 legacy_unverified；文件丢失报 RESULT_UNAVAILABLE。严格工具作业缺少快照不得走此回退。迁移不扫描旧目录、不自动回填历史数据。

快照采用同一读事务内两段式读取：先取记录大小及两份 BLOB 的 length()，检查单份/累计上限和长度一致性，通过后才调用 _load_snapshot_blobs；不能先 SELECT BLOB 再检查。

每份 result/manifest 原始 JSON 上限各 16 MiB，整个 job 单次读取累计上限 64 MiB；超过返回 RESULT_TOO_LARGE，不截断后宣称完整。这是元数据限制，不是媒体大小限制。本阶段不提供历史版本浏览或全量 GIF 搜索索引。

### 6.4 统一返回格式

```json
{
  "schema_version": 1,
  "status": "pending",
  "operation_id": "op_example",
  "data": {
    "job_id": "job_example",
    "job_status": "pending",
    "reused": false
  },
  "error": null
}
```

status 为 ok/pending/error。start 对排队/执行中的作业返回 pending，对终态重放返回 ok；查询成功为 ok，媒体问题通过 data.job_status/issues 表达。operation_id 始终是逻辑操作 ID，未知/拒绝的操作返回 null。

业务错误至少包含 code、message、retryable、details。稳定错误码：INVALID_ARGUMENT、SCOPE_NOT_FOUND、SCOPE_DENIED、SOURCE_MISSING、JOB_NOT_FOUND、ACTIVE_JOB_CONFLICT、IDEMPOTENCY_CONFLICT、CONFIG_UNAVAILABLE、DATABASE_BUSY、STORAGE_INTEGRITY_ERROR、RESULT_UNAVAILABLE、RESULT_INTEGRITY_ERROR、RESULT_TOO_LARGE、INTERNAL_ERROR。

Schema 校验失败也转为可理解的工具错误，不能静默修正危险参数。非预期异常写入本地日志，返回通用错误与关联 ID，不将堆栈、凭据或完整配置发给模型。

## 7. 幂等与事务

### 7.1 为什么现有活动范围冲突还不够

当前 Repository 会阻止相同范围的活动 job，但 job 完成后同一调用可能再次创建新任务。因此需要持久化请求去重，覆盖超时重试和返回丢失。

### 7.2 提交去重记录

在 task_state.db 增加 task_submission_requests：namespace、request_key、operation_id、request_digest、scope_id、scope_revision、normalized_request_json、input_contract_version、job_id、created_at。namespace/request_key 为主键；operation_id 唯一且非空，job_id 唯一并外键关联 job；scope 三列复合外键关联不可变快照。normalized_request_json 保存规范化参数与已选文件清单，input_contract_version=1 表示严格初始化。operation_id 首次事务保存 op_ 加随机 UUID，并发失败方采用获胜记录的 ID。

- request_digest 覆盖工具版本、scope_id/revision、规范化参数和不可变范围/基准配置指纹；排除自动探测得到的临时服务端点。
- 冻结后的实际执行配置保存在 job 中。对同请求的重放先查去重记录，再考虑新配置加载、源文件检查或模型端点解析；源文件已移动时仍能返回旧 job，查询接口另报当前可用性。
- 对重放先校验当前权限，再用记录中的原 scope 修订与规范化请求核对本次参数。工具参数相同且宿主未指定不同修订时，默认复用原修订；显式传入其他修订或不同参数报冲突。依赖持久化快照完成默认值展开，不能随当前配置变化。快照意外丢失/损坏时返回存储完整性错误，不重建新 job。
- 相同键且相同摘要：返回同一 job，包括已完成或取消的 job；用户明确要求重新采集时，宿主生成新的 request_key。
- 相同键但参数摘要不同：返回 IDEMPOTENCY_CONFLICT，不复用也不覆盖。
- 不同键按第 7.5 节共享范围交集规则检查；仅当 existing_job_id 对当前宿主也可见时返回该 ID，否则只报冲突。这不是幂等命中。

### 7.3 原子提交边界

去重检查、活动范围检查、job 插入、去重记录插入必须在 Repository 的同一个 BEGIN IMMEDIATE 事务内完成。现有 create_job 自己持有事务和 commit，不能在外层先写一张记录、调用它后再补 job_id。

服务先按当前权限快速查重；命中禁止加载 YAML、源文件检查和端点解析。未命中才准备配置，在写事务内再次查重；并发请求允许各自在事务外准备，但只能提交一个 job。事务内顺序为：同键二次查询 → scope 存在/摘要校验 → 范围交集检查 → INSERT job → INSERT request → 一次 commit。失败全部回滚，返回丢失用同键重查。

旧 API 未传幂等上下文时保留现有创建语义。新工具路径必须提供上下文，否则拒绝写入；不能悄悄生成随机键掩盖重复调用风险。

本阶段宿主示例负责保存并复用 namespace/request_key；对应 scope 快照、请求参数和 job 关联由任务库保存。未来完整 Agent 应把已持久化消息/tool_call 绑定到该键；本阶段不宣称已经解决 LangGraph 跨会话恢复。

### 7.4 v5 数据库迁移

已实现从 v4 到 v5 的迁移，并用隔离数据库验证升级与重复打开；未对生产数据库执行迁移。后续迁移使用下一个可用版本，不覆盖既有迁移。

| 表/列 | 约束 |
|---|---|
| task_execution_scopes | namespace/scope_id/scope_revision 主键，snapshot_json、scope_digest、created_at；不可覆盖 |
| task_submission_requests | 按 7.2 节；复合 scope 外键、job 外键，operation_id/job_id 唯一 |
| task_jobs.initialization_state | TEXT NOT NULL DEFAULT legacy；取 legacy/uninitialized/complete，新工具为 uninitialized，旧数据不推断补填 |
| task_jobs.last_error_json | 可空，保存初始化及任务级错误 |
| task_stages.result_generation | INTEGER NOT NULL DEFAULT 0，非负，仅 materialize 使用，显式失效递增，不随 attempt_count 清零 |
| task_result_snapshots | (stage_id, generation) 主键；job_id/video_id/stage_id 外键；result_bytes BLOB、result_sha256、result_size、manifest_bytes BLOB、manifest_sha256、manifest_size、format_version、outcome、created_at |

保存原始 UTF-8 字节，不能二次序列化后用原 hash 校验。历史快照不可覆盖，不设置级联删除历史结果，不新增快照清理策略。增加提交记录 namespace/scope_id 和快照 job_id/video_id 查询索引；不合并或迁移 library.db。迁移必须可重复打开，旧配置和状态保持。

### 7.5 跨入口活动范围交集

在共享 Repository 写事务内检查所有入口：工具、旧 API、Quality Lab、直接 create_job 调用。任务重新激活时同样检查、排除自身；失败不改变 job/stage/generation，retry 命令标记 failed 并持久化冲突事件，避免反复消费。

活动状态沿用 pending/leased/running/retry_wait/needs_attention。两个明确清单按规范化绝对路径集合相交判断，即使 directory_key 不同也检查。旧 video_paths 为空视为目录全范围：与目录内任意明确文件相交；两个全范围目录相同或父子嵌套则相交。旧 limit/extensions 不足以证明扫描范围，保守按全目录处理，不扫描磁盘确认交集。

首版以已解析规范化路径为身份，不承诺识别所有硬链接/网络别名。新工具拒绝越界链接。部分交叠任务从允许变为既有 ACTIVE_JOB_CONFLICT/HTTP 409 是明确兼容变化；同目录不相交任务仍可并发，不用 namespace 单活动限制冒充跨入口保护。

## 8. Worker 与调用上下文

### 8.1 谁实际执行任务

- 三个工具都不隐式启动任意 Worker，不直接执行外部 Shell，不运行独立于队列的 run_pipeline。
- 宿主/现有应用负责在同一个 task_state.db 上运行 Worker；没有 Worker 时 job 保持 pending，工具仍可正确查询。
- 提供最小宿主示例时，必须明确展示数据库、scope 注册、工具构造以及 Worker 的启动步骤。示例 Worker 只处理临时数据库，不默认指向真实队列。
- 自动启动、单实例锁、关闭时进程树管理留给 Desktop 生命周期阶段；本阶段文档不得声称安装后已自动完成这些行为。

input_contract_version=1 从持久化提交记录读取，不接受模型 config 标记。严格任务只有 initialization_state=complete 才能推进阶段：

- Worker 对严格任务不走“目录缺失直接 continue”，统一进入 initialize_job。
- 按冻结清单检查全部文件可读并计算现有 fingerprint，不重新扫描；文件 I/O 在事务外完成。
- 任一缺失/不可读：job=needs_attention、initialization_state=uninitialized、last_error_json={code: SOURCE_MISSING, missing_paths: ...}，写事件，不留下部分 task_videos/discover。
- 成功和错误写回都复核当前仍 pending/uninitialized；并发初始化、取消或其他状态变化后，迟到的初始化观察不得覆盖新状态。
- 全部通过后，在单个短事务内复核任务仍 pending、清单摘要未变，批量插入全部 video/discover，设置 initialization_state=complete、job=running、清除初始化错误。不得使用逐条 commit 的 add_video/ensure_stage 实现这项原子性。
- retry 未初始化任务：重置 job=pending、完成命令，advance_job 同轮立即返回，不向下聚合也不补建部分 discover。下一轮重新核对同一清单，不吸收新文件。
- advance_job 对严格未初始化任务禁止空列表成功；complete 却缺少预期视频行报存储完整性问题，不能当作零结果。
- legacy 作业保留原扫描/空目录语义。初始化后文件替换、移动和永久内容身份不在本阶段全面解决，现有便宜 fingerprint 不能宣传为内容哈希。

### 8.2 LangChain 适配方式

- 应用服务保持普通 Python 接口；适配层用 `langchain-core` 的 StructuredTool / BaseTool 接口暴露名称、用途和 Pydantic schema。
- 工具工厂接收 trusted context provider；上下文从 RunnableConfig 或宿主容器取得，不出现在发给模型的 JSON schema 中。
- start_collection 需要稳定请求键；读取工具仅需要授权命名空间与可访问 job 范围。一个请求的上下文必须按调用隔离，不能使用全局可变变量。
- 工具支持 invoke；ainvoke 可通过每次调用独立连接在线程执行同步服务。并发隔离与去重必须有测试。
- 未来传给 LangChain create_agent 的是这些工具对象，不需要将业务函数改写成图节点。
- LangChain 作为可选依赖组 `agent` 引入；原有 API 和 Worker 导入路径不依赖它。未安装时，只有主动构造 LangChain 工具才给出清晰安装提示。

langchain-core 1.8.0 已锁定至 uv.lock，并通过真实工具对象 invoke/ainvoke 的相关测试；完整 Agent/模型自主选择工具不属于本轮验证结论。

### 8.3 materialize 版本与重试失效

本阶段只补齐 materialize 的最小结果失效闭环，不泛化为任意上游重算。

在已有 retry 事务中找出实际含 failed/needs_attention 待重试阶段的视频。若这些视频已有 materialize（包括上次 succeeded），一起失效：result_generation 加一、状态 pending、清空 output_key/lease/错误/attempt_count，移除该 stage 旧 task_artifacts 活动登记，保留 task_result_snapshots 历史字节和版本。不删除媒体、不全局清空 artifacts、不关闭 ArtifactCollisionError。

失败 gif_clip 重试会让上次 succeeded 的 materialize 结果过时，不能遗漏；没有可重试阶段的重复 retry 不递增版本、不隐藏成功结果。领取重置 materialize 时必须在 claim 事务内检查当前 gif_clip 全部终态，或已验证 rank_dedup 零片段；不能只依赖首次创建阶段的门槛。

materialize 工作目录为 task_work_dir/materialize/<stage_id>/g<generation>。StageRecord、StageContext 和 Worker 恢复文件传递 generation。旧版本恢复文件不能完成新版本；自动重试仍可恢复同代未提交结果。无 generation 的旧恢复文件只兼容 g0，g1 以后拒绝；g0 可尝试旧工作目录的恢复文件以保留升级兼容。

正常/恢复提交均在事务内先检查 expected_generation，再校验租约与阶段状态。运行 adapter 前也复核版本和租约；StaleResultError/LeaseOwnershipError 都终止旧执行。版本过期返回内部 STALE_RESULT 并回滚，Worker 丢弃该次执行，既不能改写当前代失败，也不能把恢复异常吞成“无缓存”后继续执行旧 context。新代路径相同的产物可重新登记，是因为旧活动登记已在失效事务中移除；同代不同内容碰撞仍报错。

### 8.4 结果快照的原子提交

新 materialize result 增加 schema_version=1、stage=materialize，成功条目增加 size_bytes；保持现有字段、GIF/PBF 布局及 direct/staged 行为。专用解析器兼容旧无版本结构（format_version=0，缺大小时为 null），未知版本拒绝，不放宽通用 manifest 校验器。

Worker 正常完成与 _try_recover 共用以下流程：

1. 事务外读取本阶段 result 和 materialize_manifest，验证所属、大小/hash、格式和计数一致性。原始字节只读一次，快照保存这份验证过的字节；每份不得超过 16 MiB。
2. complete_stage_with_artifacts 同一事务内检查租约/generation，登记产物、插入快照、更新阶段终态和写事件，一次 commit，失败全部回滚。
3. needs_attention 但部分发布成功也走该提交；未提交磁盘文件不能成为工具结果。
4. 升级后所有 Worker 完成的 materialize 都生成快照，包括旧 API 作业；工具的查询权限仍限定有提交归属的 job。

数据库只保存结果元数据，不保存 GIF/视频二进制，不替代评价库。查询优先快照并验证原始字节 hash/结构；原 JSON 删除不降级为不可用。旧登记缺少快照仅按 6.3 节兼容，不自动回填，不宣称恢复升级前已删除的数据。

## 9. 与现有 API 的兼容

- POST /api/tasks/jobs 保留字段、201 响应以及既有错误码；创建逻辑改为调用应用服务。
- 路由中的配置加载异常目前会退回空配置。重构必须明确处理兼容：旧 API 保留原行为作为兼容入口，新 Agent 入口严格返回 CONFIG_UNAVAILABLE，避免错误配置静默入队。
- 配置冻结顺序、深合并与哈希语义不变；应用服务接受已加载的基准配置，使两种入口可以选择不同加载策略。
- GET /api/tasks/jobs/{job_id} 保留原响应结构。新工具增加的状态摘要可以通过独立服务方法提供，不强制修改旧响应。
- API 的取消/重试、全局事件和注意事项查询留在原入口，不在本次工具表中新增。
- 明确兼容变化：部分交叠范围原来允许、现在按第 7.5 节返回既有 HTTP 409。不同目录键但选中同文件也互斥；不相交 Quality Lab 任务继续允许。不额外限制 namespace 总并发。

## 10. 已交付单元与验收要求

以下单元已交付。具体提交和各轮实际验证结果见关联实施计划与验收报告；测试条目保留为后续回归要求，不表示本次文档更新重新执行了全部测试。

| 交付单元 | 主要产出 | 验收依据 |
|---|---|---|
| A：服务抽取 | TaskExecutionService 和请求/错误模型；API 复用 | 原 API 配置快照、201/400/409、状态响应回归通过 |
| B：可靠提交 | v5 迁移、scope/去重、共享交集、严格初始化 | 并发/重启、双入口交集、目录消失、retry 防穿透 |
| C：持久结果 | generation、materialize 失效、原子快照、专用查询 | 同阶段重试无旧登记碰撞；清理媒体和目录后仍可读元数据 |
| D：LangChain 接入 | 三个真实工具对象、可选依赖、宿主示例 | invoke/ainvoke 调用真实服务，schema 不暴露隐藏上下文 |
| E：执行验证 | 现有 Worker 处理工具提交的测试 job | 真媒体与正式 manifest 串通，运行状态与文件相符 |

必须覆盖的测试：

1. 同一请求键在成功提交后重复调用，job 完成后重复调用，以及两个连接并发调用，都只有一个 job。
2. 同键不同参数报冲突；跨入口交叠、全目录与子集、不同根同文件、父子目录均互斥；相反提交顺序及重新激活也检查，不相交 Quality Lab 任务允许。
3. 作业创建成功但返回丢失后能够查回；配置更改或源文件删除不导致旧请求重复创建。
4. 非法范围、目录外文件、额外参数、越界数量和缺失上下文不会创建任务。
5. API 与工具入口共享配置冻结逻辑；旧快照不因重试而重写。
6. 查询 pending、running、retry_wait、needs_attention、cancelled、成功零结果时没有状态误报。
7. materialize 未提交、旧代失效、快照损坏、媒体/导出目录/工作目录删除各有明确结果；needs_attention 下部分成功可读。
8. 工具正常返回可 JSON 序列化结果，分页受限；异步调用没有 SQLite 跨线程连接错误。
9. 最小执行验证使用临时库和测试媒体。模型外部请求可替换为受控响应，但必须说明这只能证明接线与执行链路；真实 VLM 质量与模型自主选工具另行验证。
10. 未安装 LangChain 时现有 API/Worker 仍可导入运行；安装可选依赖后真实工具对象可以被调用。
11. 宿主重启且当前 YAML/目录内容改变后，同一请求仍使用旧 scope 快照查回旧 job；授权撤销时拒绝读取/重放，显式不同修订报冲突。
12. 工具提交后、Worker 初始化前删除部分或全部选定测试影片，任务进入 needs_attention/SOURCE_MISSING，不把部分处理或输入全缺失当成成功；原文件恢复后重试仍使用同一清单。

13. v4→v5、重复打开、旧行/配置保留，所有迁移测试只使用临时库。
14. 初始化原子性；retry 返回 pending 后同轮不聚合、不绕过 fingerprint，恢复同一清单后才能推进。
15. 同 stage_id 新代结果内容变化不碰撞；同代冲突仍拒绝；过期 generation 和旧恢复文件不能完成新代。
16. succeeded materialize + 失败 gif_clip 重试使旧结果隐藏，clip 全终态前不领取 materialize；完成后 result_snapshot_id 改变。
17. stage/产物/快照/事件故障注入全部回滚，正常提交与崩溃恢复一致。
18. operation_id 重放稳定；授权撤销先于重放；跨 namespace 拒绝且错误不泄露他人 job_id。
19. JSON 上限、分页变化、敏感数据脱敏、bool/字符串数量拒绝、并发工具上下文不串。

此前改造前基线（实施 Agent 必须重跑，不作为本修订测试成绩）：`tests/test_tasks_api.py`、`tests/task_engine/test_repository.py`、`tests/task_engine/test_control_config_snapshot.py` 共 59 项通过，2 个第三方警告。这是改造前基线，不是拟议工具实现的验证结果。

## 11. 风险和后续衔接

- 当前有未提交的处理/导出/审核改动。实施时以当前有效行为建立回归，不能用重构覆盖其他工作。
- JSON 快照增加任务库体积，首版有写入/读取上限，不自动删除历史快照、不建立全量 GIF 搜索索引；后续大批量实测再考虑行级索引。
- 升级后提交的结果快照可在源媒体、GIF、导出/工作目录删除后继续查询；不保证恢复已删除媒体，也不自动恢复升级前已丢失的结果清单。
- 数据库含路径和模型配置，工具返回只保留必要摘要；宿主控制模型可访问的范围。
- 过渡 scope_id、隐藏 request_key 与持久化 job_id 为后续完整 Agent 留接口；暂不承诺文件跨目录恢复、自动反馈学习或完整会话续跑。

## 12. 参考与设计状态

- [LangChain Tools](https://docs.langchain.com/oss/python/langchain/tools)：工具 schema、调用上下文与结构化结果。
- [LangChain Core](https://pypi.org/project/langchain-core/)：LangChain 生态的基础工具抽象包。
- [总体设计](2026-11-04-desktop-agent-design.md)：完整 Desktop、资产身份与 Agent 恢复方向。

交接实施顺序、具体接口、测试命令见[实施计划](../plans/2026-11-14-task-level-langchain-tools.md)。不得运行生产队列、改变历史评价/学习开关或替换 EXE；相关回归、全套、媒体和打包验证分别报告。

本方案的三个工具、服务结构、v5 迁移和结果快照已实施。代码与隔离验证完成不等于生产迁移或 EXE 发布验收。真实 VLM/LLM 质量、打包后的运行路径和生产迁移仍未验证。

评审记录：本修订补齐初始化状态和 retry 防穿透、result 格式/部分结果、generation 与产物碰撞、持久快照、事务外配置准备、跨入口交集、当前授权、稳定 operation_id 和进度定义。实现及修复基线为 714eb85e；最近一次独立复审相关测试 28 passed，SQLite 行读取观测为 4 份 BLOB、58,723,875 字节，拒绝的第五份未加载。本次仅同步文档，未重跑全套测试。
