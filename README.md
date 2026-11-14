# GifAgent

> 本地影视 GIF 自动标注与偏好挖掘 Agent —— 基于 Ollama + FAISS + RAG 的智能片段发现系统

## 代码状态与近期变更（2026-09-13）

新视频数据闭环 A 与曲线偏好学习 C 的整改代码已通过复核，状态为
**`A/C CODE_ACCEPTED_SHADOW_DISABLED`**。这不是生产启用或模型晋升结论：
capture、曲线学习及曲线排序仍默认关闭，模式缺省为 shadow，晋升保持人工操作。
连续性 B（主体跟踪、动作语义连续性硬门、人工复核续跑）**未实现、未上线**。
已有动作边界/转场保护和姿态特征提取不能等同于人物动作连续性的强保证。

### 已实现的学习链路

- **新视频证据捕获**：源文件 SHA-256、微秒窗口和锚点生成 preexport 身份；
  `rank_dedup` 先挂载源视频曲线特征，再共享评分，再冻结证据，最后截断导出。
  成功入库时在同一事务内建立 publication 关联并写入训练特征账本。
- **特征运行时**：原视频使用 `curve-source-v1`；历史 GIF 的 `curve-v1` 是不同输入域，
  不可混训。外置 ONNX worker 校验源哈希、窗口 input hash、模型包及后端实现身份；
  运行时或证据不可用会产生结构化缺失状态，不补零伪造特征。
- **向量分工**：`candidate_vectors.vector_type='clip'` 是可刷新的检索向量，
  也是画像质心与画像资格快照唯一消费的类型；`'preference'` 保存捕获时的评分向量，
  用于训练证据核验，不参与画像质心。常规检索向量刷新不得覆盖评分证据。
- **训练与评估**：有效反馈按撤销/correction/最新事件语义解析；训练、开发、最终
  holdout 按源视频隔离。NumPy L2 逻辑回归只拟合训练集，结果先为 DRAFT。
  资格评估重放共享评分器，绑定配置、画像、清单、实际向量和产物哈希；
  必须相对无曲线基线满足配对统计门禁，不能以“优于随机”代替发布资格。
- **后台学习**：`learning_jobs` 持久化 `SNAPSHOT → TRAIN → QUALIFY → COMPLETE`。
  每次领取使用独立 `lease_token`；被接管的 worker 返回 `LEASE_LOST` 并继续轮询，
  不修改新持有者状态。训练、资格、人工晋升、部署 CAS 与回滚相互分离。
- **影子排序**：记录 baseline / nominal / effective 三路分数，shadow 不改变生产顺序。
  active 还需合格模型、匹配的配置及画像内容；身份缺失、漂移或异常证据回退 BASELINE。

### 审核与评估工具更新

候选审核按规范化片段身份复用重复文件的评分状态，避免复制文件夹再次出现整批待评；
审核剩余集合缩小时从首页补充候选，加载失败或当前文件夹仍有候选时不会误跳下一目录。
相关实现为 `candidate_identity.py`、候选 API 和 `app/ui/tabs/review.py`。

画像 build/preview API 接受 `exclude_source_videos`，源排除列表参与画像版本与评估；
可用以下 CLI 生成源分组 holdout，或评估已构建的画像（请显式选择数据库）：

```powershell
uv run python scripts/preference_holdout_split.py --db <library-copy.db> --output-dir data/preference_holdout
uv run python scripts/evaluate_preference.py --db <library-copy.db> --profile-version <version> --holdout data/preference_holdout/holdout.jsonl --grouped
```

拆分后，必须将生成的 `exclude_source_videos.json` 内容传入画像 build/preview API 的
同名数组字段；只生成 holdout 文件不会自动排除训练来源。曲线资格脚本另支持
`--config` 绑定目标排序配置和 `--qualification-id` 指定运行包身份。

### 验收边界与开发入口

`d40ca4ef` 的隔离提交已复现指定 17 个 A/C 回归文件 **236 passed**，
`mypy app/services` 检查 63 个文件通过。测试证明代码契约，不证明真实媒体覆盖率、
模型优于生产基线或 EXE 可用；真实媒体全链路、连续性 B、完整打包及安全审计仍须独立验收。
后续提交的测试总数以重新执行结果为准，不沿用历史工作树计数。

本次仓库同步前全量回归（2026-09-13）：**2654 passed / 2 failed / 2 skipped**。
已知失败为 `test_active_review_api.py::TestProfilePreview::test_preview_does_not_publish`
（直接调用端点时的 `Body(None)` 默认参数）和
`token_sprint/test_snapshot_fts_rebuild.py::TestRebuildContract::test_rebuild_without_clear_skips_when_state_complete`
（FTS 重建/跳过契约）。本次仅同步代码与文档，不修订这两项行为，不能据此宣称全量发布门禁通过。

- [开发约束与模块地图](Agent.md)
- [新视频连续性与偏好学习实施计划](docs/superpowers/plans/2026-09-06-new-video-continuity-preference-learning.md)
- [A/C 闭环整改计划](docs/superpowers/plans/2026-09-11-new-video-learning-closure-remediation.md)
- [整改交付与逐轮验证记录](docs/reports/2026-09-new-video-learning-closure/README.md)
- [曲线资格评估记录](docs/reports/2026-09-curve-preference-qualification/README.md)

Git 仅保存源码、配置模板、测试、设计文档和精选报告。`data/`、`app/data/`、
`scratch/`、本地模型/虚拟环境、构建产物和 Mimosa 运行日志不纳管；
忽略不等于备份，源媒体、数据库、反馈及资格证据包须另行保存。

## 概述

GifAgent 是一个运行在本地的影视片段智能管理工具。它自动扫描 GIF/视频文件，调用本地 VLM 分析每一帧的审美特征和情感表达，通过质量门禁过滤低质量输出，建立 FAISS 向量索引支持相似检索，并在新视频中自动发现符合偏好的经典片段。

### 核心能力

- **自动打标**：VLM（默认 `huihui_ai/qwen3-vl-abliterated:8b-instruct-q8_0`，经 Ollama）逐帧分析 → LLM（`deepseek-v4-flash`）综合生成标签，所有输出经过质量门禁校验
- **质量门禁**：统一的 JSON 解析器 + placeholder 检测 + Pydantic 模型校验，placeholder 率从 89% 降至 <1%
- **向量索引**：基于 nomic-embed-text 的 FAISS 语义向量库，支持文本到 GIF 的跨模态检索（8109 向量 / 9221 媒体）
- **自适应提取**：两阶段 GIF 提取，per-frame VLM 严格评分 + 时域 clip 合并 + embedding/时域去重；库内 FAISS 检索不注入打分或合成
- **智能采样**：7s 粗采样 → 高分区域细采样（默认最多 120 帧）→ 区域 merge + embedding/时域去重 → Quality MoE 评估全量候选 → 再按 `output_ratio` / `max_output` 截断导出
- **断点恢复**：VLM 处理循环自动恢复、per-frame DB commit、每 50 batch 模型重启防降速
- **Preference Memory**：候选 GIF 物化 → 人工反馈收集 → 偏好画像构建 → 重排序，含 holdout 评估门禁
- **批量处理**：视频目录批量处理 + checkpoint 断点续跑，支持 200+ 视频无人值守处理
- **视频去重**：基于时长 + 关键帧 pHash 的内容指纹，即使文件名不同也能识别重复视频（抗重编码/换容器）
- **9 宫格缩略图**：按时间分成 9 桶各取最高分再 pHash 去重，避免同分时预览全挤在片头；生成 3x3 网格 + 9 张独立帧图

### 数据流

```
E:\data\originals\（8000+ GIF）
  → SHA256 + pHash 去重 → SQLite 入库
  → ffmpeg GIF 抽帧（6-12 帧/张）
  → 本地 VLM 逐帧审美分析（默认 Qwen3-VL 8B Q8 abliterated）
  → json_guard 统一解析 → quality 门禁校验
  → deepseek-v4-flash 综合标注（tags + emotional_core + aesthetic_notes）
  → nomic-embed-text 向量化 → FAISS 索引
  → 新视频（任务引擎 8 阶段）：
      discover → sample → vlm → refine → synthesize → rank_dedup → gif_clip → materialize
  → 导出候选 GIF（ffmpeg palette 二段式）
```

### 当前生产约定（2026-08）

以下默认值以源码 `configs/models.yaml` 为准，创建任务时冻结进 `task_jobs.config_json`。之后改 YAML **不会**改变已在跑或已失败待 Retry 的任务。

| 项 | 当前默认 |
|----|----------|
| VLM / Quality 视觉裁判 | `huihui_ai/qwen3-vl-abliterated:8b-instruct-q8_0`（约 9.2GB VRAM；16GB 卡上整模常驻） |
| VLM `base_url` | `auto`（运行时发现 WSL 地址，禁止写死 `172.x`） |
| LLM | `openai_compatible` / `deepseek-v4-flash`（`DEEPSEEK_API_KEY`） |
| 打分提示 | `adaptive.score_prompt_mode: adult`；`score_schema_mode: two_tier`；模型吐整数 `0–100`，解析层除以 100 |
| 粗采样 / 细采样 | `sample_interval=7`，`refine_interval=8`，`refine_radius=8`，`max_refine_frames=120` |
| 准入 | `worthiness_threshold=0.55`，`sex_act_threshold=0.40`，`refine_threshold=0.58` |
| Merge | `merge_score_threshold=0.50`，`max_merge_span_s=18`，`merge_peak_threshold=0.58` |
| 去重 | `embedding_dedup_threshold=0.88`，`embedding_dedup_max_gap_s=15`，`temporal_dedup_min_gap_s=15` |
| 导出 | `output_ratio=1.0`，`max_output=100`；`gif_fps=25`（须整除 100；24 会令 GIF 延时不均） |
| 并发 | `frame_extract_workers=6`，`vlm_score_workers=2`（需 `OLLAMA_NUM_PARALLEL=2`），`gpu_stage_workers=1`，`cpu_stage_workers=3` |
| 默认关闭 | `boundary_snap_enabled`、`score_calibration_enabled`（缺省即旧行为；未做盲测前不要打开） |
| Quality MoE | `enabled: true`，`report_only: false`；排序 80% adult（0.4×worthiness + 0.6×sex_act）+ 20% cinematic |
| Preference Memory | 若 `enabled: true`，共享评分器混合基础导出分与 caption 偏好分；权重取冻结配置，证据不足回退基础分 |
| 阶段超时 | 默认 1h；`vlm` 4h；`refine` 6h |
| 打包入口 | `dist/GifAgentUI/GifAgentUI.exe`（API `8000` + Gradio `7861`） |

每个新键在 `extract_config()` 里的默认值都复现改之前的行为。Retry **不会**改写已冻结的 `config_json`，因此历史任务继续按当时的快照跑。`vlm_score_workers` 和 `cpu_stage_workers` 依赖显存与磁盘，必须在本机量过再改，不要直接抄 16GB 机器上的数字。`clear_output_dir: true` 时基准测试要用拷贝或新目录，不要原地覆盖历史导出。

### 自适应流水线代码布局（2026-08-28）

实现位于 `app/pipeline/`。`scripts/test_video_adaptive.py` 只剩约 180 行 **facade**（再导出历史符号），打包 EXE 仍通过 `GifAgentUI.exe --run-script` 调用该脚本。测试必须 monkeypatch **实现模块**（`app.pipeline.direct`、`app.pipeline.stages.*`）；改 facade 上的名字不会生效。

八个 stage 与任务引擎一致：`discover → sample → vlm → refine → synthesize → rank_dedup → gif_clip → materialize`。

| 模式 | 行为 |
|------|------|
| Direct `run_pipeline` | 进程内按序调用同一套 `_stage_*`，manifest 写到 `{frames_dir}_stage_work` |
| Staged `run_stage_mode` | 子进程跑单 stage。`app.config.swap_config_override()` 包住 `init_db` / `extract_config` / 打开 `stage.log`；**任何失败**都会还原进程全局 `_config`，避免 job snapshot 泄漏 |
| synthesize | Staged 默认逐 clip 调 LLM 打 `summary`/`tags`；Direct 传 `clip_llm=False` **只 merge**，随后再做一次视频级 LLM（输入为 rank 截断后最多 20 条 clip） |
| Direct 卸 VLM | 仅当 `vlm_runtime` 存在、`manage_lifecycle` 为真、且 `launch_mode != "none"` 时停 **runtime.model**。不再无条件 `stop_model("llava")`，也不再额外 `sleep(10)`。`wait_for_llm` 只调用一次，失败则跳过视频级综合 |

制品身份 / 校验 / 解析在包 `app/task_engine/artifacts/`（`from app.task_engine.artifacts import X` 不变）。打包 `build_exe.spec` 显式列出全部 `app.pipeline.*` hiddenimports（含 `app.services.vector_math`）。

Direct 与 Staged 共用 stage 实现后，guard 窗口走 staged 的 action 归一化（例如 Direct fixture 断言 `(0.0, 15.9375, 10.0)`）。VLM scoring 遵守冻结快照里的 `manage_lifecycle`。

`configs/models.adult_candidate.yaml` 是独立 **preset**，不是 `models.yaml` 的镜像。当前主要分歧：`worthiness_threshold` 0.42 / 0.55，`sex_act_threshold` 缺省 0 / 0.40，`refine_threshold` 0.55 / 0.58，`merge_peak_threshold` 0.55 / 0.58，`max_merge_span_s` 24 / 18，`output_ratio` 0.45 / 1.0，`max_output` 35 / 100；adult preset 没有 `max_refine_frames`。不要用 35B IQ2_M / Q2_K_P 或 `llava:13b` 做成人打分与 Quality 裁判。

Ollama 侧与 `vlm_score_workers` 对齐：在 WSL 里设置 `OLLAMA_NUM_PARALLEL`（当前 YAML 为 2）。若单帧 p50 变长，把两者都降回 1。

---

## 快速开始

### 环境要求

| 组件 | 要求 | 说明 |
|------|------|------|
| Python | 3.11+ | uv 自动管理 |
| uv | 最新版 | `powershell -c "irm https://astral.sh/uv/install.ps1 \| iex"` |
| ffmpeg | 任意版本 | PATH 中可用 |
| Ollama | 最新版 | 推荐 WSL distro `Ubuntu-20.04`，Windows 经 WSL IP 访问 `11434` |
| GPU | 16GB VRAM（已验证） | 8B Q8 约 9.2GB；LLM 文本合成走云端 `deepseek-v4-flash` |

### 必需模型

```bash
# 视觉打分 / Quality 裁判（与 configs/models.yaml 一致）
ollama pull huihui_ai/qwen3-vl-abliterated:8b-instruct-q8_0
ollama pull nomic-embed-text:latest                      # Embedding 向量化
```

### 安装

```bash
git clone https://github.com/qwer1234-cloud/GifAgent.git
cd GifAgent

# 一键安装（自动下载 Python 3.11+，创建隔离 venv，安装依赖）
uv sync

# 验证
uv run python -c "from app.main import app; print('OK')"
```

### 配置

编辑 `configs/models.yaml`：

```yaml
media:
  source_dir: "E:/data/originals"     # GIF/视频源目录

vlm:
  provider: "ollama"
  model: "huihui_ai/qwen3-vl-abliterated:8b-instruct-q8_0"
  base_url: "auto"                    # auto = 运行时发现 WSL 地址；不要写死 172.x
  manage_lifecycle: true              # 启动/停止模型（true/false）
  launch_mode: "wsl"                  # none（不管理）| native（ollama）| wsl（wsl ollama）
  # 注意：launch_mode 不根据 URL 推断，必须显式设置。

llm:
  provider: "openai_compatible"
  model: "deepseek-v4-flash"          # 必须小写；DeepSeek-V4-Flash 会 400
  api_key_env: "DEEPSEEK_API_KEY"
  base_url: "https://api.deepseek.com/v1"
  temperature: 0.3
  max_tokens: 2048

embedding:
  provider: "ollama"
  text_model: "nomic-embed-text:latest"
  base_url: "auto"                    # auto = discover current WSL address at runtime
  manage_lifecycle: true              # keep WSL/Ollama resident with an owned keeper
  launch_mode: "wsl"                  # none | native | wsl
  wsl_distro: "Ubuntu-20.04"
  startup_timeout_s: 120              # wait for /api/version after launch
  request_timeout_s: 60
  retry_attempts: 3                   # total attempts for transient failures
  retry_backoff_s: 2
  keep_alive: "30m"

preference_memory:
  enabled: false                      # 偏好记忆功能开关

adaptive:
  score_prompt_mode: adult            # default = 影视向；adult = 成人向中性 GIF 潜力（写入任务快照）
  score_schema_mode: two_tier
  worthiness_threshold: 0.55
  sex_act_threshold: 0.40             # YAML-only；Settings 页没有这项
  refine_threshold: 0.58
  merge_score_threshold: 0.50
  merge_peak_threshold: 0.58
  embedding_dedup_max_gap_s: 15
  gif_fps: 25

database:
  path: "data/library.db"

paths:
  faiss_dir: "data/faiss"
  frames_dir: "data/frames"
  exports_dir: "data/exports"
```

---

## 使用流程

### 第一步：媒体入库 + 去重

```bash
# 扫描源目录，SHA256/pHash 自动去重
curl -X POST http://127.0.0.1:8000/api/scan
```

或命令行：
```bash
uv run python -c "
from app.db import init_db; init_db()
from app.services.scanner import scan_and_register
stats = scan_and_register('E:/data/originals')
print(stats)
"
```

### 第二步：构建 RAG 向量库

```bash
# Phase 1: pHash 聚类 + 代表帧选取
uv run python scripts/cluster_and_select.py

# Phase 2: VLM + LLM 标注（最长耗时，支持断点恢复）
uv run python scripts/process_representatives.py

# 或使用稳定的 VLM 处理循环（自动恢复 + 模型重启）
uv run python scripts/vlm_loop.py

# 查看进度
uv run python scripts/process_representatives.py --status

# Phase 3: 簇内标签继承 + FAISS 索引构建
uv run python scripts/inherit_and_index.py
```

### 第三步：自适应 GIF 提取

```bash
# 单视频处理（CLI facade → app/pipeline）：7s 粗采样 → VLM 评分 → 细采样 → 区域 merge → 去重导出
uv run python scripts/test_video_adaptive.py --video <path/to/video.mp4>

# 批量处理（带 checkpoint 断点续跑）
uv run python scripts/test_video_batch.py --dir "C:/path/to/videos" --limit 5

# 恢复中断的批量任务（自动跳过已完成视频）
uv run python scripts/test_video_batch.py --dir "C:/path/to/videos"
```

输出：
- `data/exports/adaptive_test/{video_name}/`：每个视频的候选 GIF 片段（区域 merge，主配置默认 `max_merge_span_s=18`）
- `data/exports/adaptive_test/{video_name}/Sample/`：9 宫格缩略图（`{video_name}_grid.jpg`）+ 9 张独立帧图（`{video_name}_sample_*.jpg`）
- GIF 命名格式：`{video_name}@@@{seq}_{start_ms}ms-{end_ms}ms.gif`（旧的秒格式仅用于兼容读取）
- `data/batch_checkpoint.json`：批量处理断点文件（含视频指纹，用于跨文件名去重）

**视频去重**：批量处理时自动计算每个视频的内容指纹（时长 + 5 个关键帧 pHash）。如果新视频与已处理视频指纹匹配（Hamming distance ≤ 5），自动跳过并记录 `duplicate_of`。抗重编码、换容器、改名，不抗裁剪/水印。

### 第四步：Stage 2 流水线（LLM 合成 + FAISS 重建）

VLM 处理完成后自动触发，也可手动运行：

```bash
# LLM 综合标注 + FAISS 索引重建
uv run python scripts/pipeline_stage2.py

# 查看日志
tail -f data/pipeline_stage2.log
```

### 第五步：候选 GIF 导入

```bash
# 将导出的候选 GIF 导入 preference memory 系统
uv run python scripts/import_adaptive_candidates.py

# 指定导出目录
uv run python scripts/import_adaptive_candidates.py --export-dir data/exports/adaptive_test
```

### 第六步：质量数据重置

```bash
# 预览（安全，不修改任何数据）
uv run python scripts/reset_derived_quality_data.py --dry-run

# 执行重置（自动备份数据库到 data/backups/）
uv run python scripts/reset_derived_quality_data.py --apply
```

### 启动服务

```bash
# FastAPI 服务
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload

# Gradio 审核界面（port 7860，原始 GIF 审核）
uv run python app/ui/review.py

# Gradio 候选审核界面（port 7861，候选 GIF 评分 + 批量控制面板）
uv run python app/ui/candidate_review.py
```

### Candidate review performance fix (2026-07-04)

- `GET /api/candidates` now supports server-side pagination and filtering:
  `status`, `limit`, `offset`, and optional exact `folder`. The default status
  is `candidate`.
- When `folder` is set, the complete filtered candidate set is ordered by
  descending GIF file modification time (newest first), with equal-mtime ties
  broken by case-insensitive artifact path then candidate ID, before
  pagination. Calls without `folder` keep `candidate_gifs.created_at DESC`.
- `GET /api/candidates/folders` discovers recursive candidate folders below a
  selected root directory and returns per-folder counts/status counts. It also
  includes folders that contain `.gif` files not yet materialized into
  `candidate_gifs`; these are shown as new candidates.
- The Review tab no longer loads candidates at page open. Choose a data root,
  click `Load Folders`, then choose the specific folder to review from the
  recursive folder list.
- When a folder contains GIF files but no `candidate_gifs` rows yet, selecting
  that exact folder materializes only that folder's direct GIF files on demand.
- The candidate review UI loads only one small page at a time (`PAGE_SIZE=12`)
  instead of pulling every candidate GIF on each refresh.
- Gallery cells use cached static thumbnails in `data/thumbs/candidates/`.
  The full animated GIF is loaded only for the currently selected candidate.
- Selection is bound to the current page state, so `Like` / `Dislike` is sent
  to the exact candidate the user clicked, even after filtering or paging.
- Candidate display and feedback now validate that the GIF file still exists at
  the original `artifact_path`; moved or missing files return a path-integrity
  error instead of silently reviewing stale data.
- Load Folders (`GET /api/candidates/folders`) only scans the selected root
  (SQL path prefix + `*.gif` walk), with a 60s UI timeout. If every GIF under
  that root is already rated/favorited, the dropdown still lists the folder so
  you can re-review via the status filter (`all` / `liked` / `favorited`).
- The Windows GUI bundle is `dist/GifAgentUI/GifAgentUI.exe`. Rebuild in-place
  with Git Bash, not WSL bash:

```bash
"C:\Program Files\Git\bin\bash.exe" scripts/rebuild_exe.sh
```

The script preserves `dist/GifAgentUI/data/` and writable
`dist/GifAgentUI/configs/models.yaml`. Frozen startup reclaims port 8000 only
from leftover `GifAgentUI.exe` processes; it never kills a foreign holder
(for example Afterlow on 8000). WSL `sleep infinity` keepers whose CWD is
`dist/GifAgentUI` can block `rm -rf` during rebuild — stop those keepers
first (this also drops the WSL VM / Ollama). Do not replace only
`GifAgentUI.exe`; ship the matching `_internal/` tree. Smoke-test at least
one real queued video through `discover`/`sample`. After rebuild, the
writable `configs/models.yaml` is the pre-rebuild copy (Settings edits are
kept). To pick up repo defaults (8B Q8, `sex_act_threshold: 0.40`), copy
`configs/models.yaml` over `dist/GifAgentUI/configs/models.yaml`.

### Adaptive duplicate reduction tuning (2026-07-05 / 2026-07-25)

- Adaptive export now clears generated artifacts in the target video output
  folder before reprocessing, preventing stale GIFs from earlier runs from
  mixing with the new run.
- Current production defaults (`configs/models.yaml`, 2026-08):
  `sample_interval=7`, `worthiness_threshold=0.55`, `sex_act_threshold=0.40`,
  `refine_threshold=0.58`, `refine_interval=8`, `refine_radius=8`,
  `max_refine_frames=120`, `max_merge_span_s=18`, `merge_peak_threshold=0.58`,
  `merge_score_threshold=0.50`, `output_ratio=1.0`, `max_output=100`,
  `min_brightness=10`, `gif_fps=25`.
- Adult/cinematic prompts ask the VLM for integers `0–100`.
  `normalize_vlm_unit_score` maps them to `0.0–1.0` (`47` → `0.47`; JSON `1`
  is `0.01`; legacy unit floats `0.0–1.0` stay). `score_calibration` stays off.
- Region-aware merge lives in `app/services/clip_merge.py` (span cap + peak
  demotion) so dense high-score timelines do not collapse into one mega-clip.
- Embedding dedup uses `embedding_dedup_threshold=0.88` and only compares
  clips within `embedding_dedup_max_gap_s=15`. Temporal dedup then keeps the
  highest-scored clip within a 15s peak-time window.
- Optional adult VLM scoring prompt: set `adaptive.score_prompt_mode: adult` in `configs/models.yaml` or the Settings dropdown. The value is frozen into the job snapshot and result JSON; scoring does not read environment variables. Checkpoint identity is `vlm_model` + `score_prompt_mode` only — changing prompt text needs a new `frames_dir` (or a deleted checkpoint) to rescore. Changing only `sex_act_threshold` can resume.
- Result JSON records both `embedding_deduped_clips` and final `deduped_clips`
  so each run shows how much was removed.

### 转场保护（Transition Guard）

在设置页可配置 `adaptive.transition_guard_enabled`、
`adaptive.transition_min_duration_s`（切分后最短可导出时长）和
`adaptive.transition_boundary_margin_s`（转场边界安全间隔）；更细的扫描、
运动补偿和阈值仍保留在 YAML 与任务快照中。保护器会在去重和导出前检测硬切与
软转场：可安全的窗口会保留或修边，跨转场的窗口会切分。边界余量不足、锚点落在
安全区内、或切分后没有可导出片段时，**保留原始窗口**（`original_window`），
而不是整段丢弃——否则 POV / 手持镜头会被误杀。连贯的镜头运动（仿射残差低且
确有平移/缩放）会被识别为 `coherent_camera_motion`，不会判成 `hard_cut` /
`soft_change`。

结果 JSON 的 `transition_guard` 汇总 `input`、`split`、`trim`、`drop`、
`unverified`、`hard_cut`、`soft_transition` 和 `motion`，每个导出结果也记录
`transition_action`、风险和原因。验证命令：

```powershell
uv run pytest -q tests/test_config_help_annotations.py tests/test_adaptive_config.py tests/test_tasks_api.py
```

关闭保护只影响之后创建的新运行；已生成 GIF、历史任务和结果数据不会被删除。

### 待办：动作完整性深度模型增强

第一版动作完整性保护按
[`docs/superpowers/specs/2026-07-29-action-completeness-design.md`](docs/superpowers/specs/2026-07-29-action-completeness-design.md)
采用运动补偿、动作曲线和受限 VLM 时序复核。以下能力作为后续增强，不进入第一版范围：

- [ ] 引入姿态识别，辅助判断人物动作的准备、高潮和收势阶段。
- [ ] 引入目标跟踪，在镜头运动、遮挡和多人场景中持续锁定动作主体。
- [ ] 评估并引入深度动作识别模型，用于复杂、低运动或长时序动作的语义分段。

### PotPlayer bookmark export (2026-07-08)

- Adaptive GIF export now writes `{video_name}.pbf` beside the generated GIFs
  when `adaptive.potplayer_pbf_enabled=true`.
- The `.pbf` file contains one bookmark per successfully exported GIF, using
  the same screenshot interval used for GIF generation. Bookmark titles include
  rank, interval, score, merge type, and caption summary.
- Reprocessing the same video clears the previous generated `.pbf` together
  with old GIFs and palette files.

---

## API 参考

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/status` | 总览统计（media/frames/annotations/vectors） |
| POST | `/api/scan` | 扫描源目录，注册新文件 |
| POST | `/api/preprocess` | 对未处理的 GIF 抽帧 |
| POST | `/api/process-frames` | 启动 VLM+LLM 处理（后台线程） |
| GET | `/api/processing-progress` | VLM 处理进度 |
| POST | `/api/build-index` | 构建 FAISS 向量索引 |
| POST | `/api/score-all` | 批量偏好评分 |
| GET | `/api/media/{id}` | 获取媒体详情、标注、帧列表 |
| GET | `/api/media/{id}/score` | 获取媒体偏好评分详情 |
| GET | `/api/review/next` | 获取下一条待审核媒体 |
| GET | `/api/review/{id}` | 获取指定媒体审核数据 |
| POST | `/api/feedback` | 提交人工反馈（like/dislike/neutral） |
| GET | `/api/candidates/folders` | 只扫描所选 `root` 下的候选行与 `.gif`；返回数量、缺失数、未物化数和状态计数 |
| GET | `/api/candidates` | 分页列出候选 GIF，支持 `status` / `limit` / `offset` / `folder`，返回状态计数 |
| POST | `/api/candidates/{candidate_id}/feedback` | 提交候选 GIF 评分（like/neutral/dislike/skip） |
| GET | `/api/preference/profiles` | 获取偏好画像列表及当前生效版本 |
| POST | `/api/preference/profiles/build` | 构建新的偏好画像 |
| POST | `/api/preference/profiles/{version}/publish` | 发布指定版本的偏好画像 |
| POST | `/api/preference/evaluate` | 偏好画像发布门禁评估（holdout 评估） |
| POST | `/api/tasks/jobs` | (Phase 1) 创建目录处理任务 |
| POST | `/api/tasks/jobs/{job_id}/cancel` | (Phase 1) 请求取消任务 |
| POST | `/api/tasks/jobs/{job_id}/retry` | (Phase 1) 重试失败或 `needs_attention` 阶段；不改写冻结 `config_json` |
| GET | `/api/tasks/jobs` | (Phase 1) 列出所有任务及其状态统计 |
| GET | `/api/tasks/jobs/{job_id}` | (Phase 1) 查看任务详情、视频列表和阶段统计 |
| GET | `/api/tasks/events` | (Phase 1) 按事件 ID 增量读取任务事件 |
| GET | `/api/tasks/attention` | (Phase 1) 列出需要人工关注的任务 |

### 任务级 LangChain 工具（2026-11-14，可选依赖）

任务引擎暴露三个可被 LangChain 直接调用的任务工具（完整 Agent 留后续阶段）：

| 工具 | 作用 |
|------|------|
| `start_collection` | 通过宿主登记的 `scope_id` 提交采集作业，幂等返回已持久化 `job_id`/`operation_id` |
| `get_job_status` | 查询执行状态、阶段统计、初始化错误与进度（`job_initialized` 仅来自严格初始化 complete） |
| `get_job_results` | 查询正式发布的 GIF 结果元数据（快照校验、完整性、媒体可用性），媒体删除后仍可查询 |

使用方式：

```bash
uv sync --group agent            # 安装可选 langchain-core（API/Worker 导入路径不需要它）
uv run python scripts/demo_task_tools.py --synthetic   # 全隔离演示（临时库 + 合成视频 + 受控 stub）
```

```python
from app.agent.task_tools import build_task_tools

tools = build_task_tools(
    connection_factory=lambda: connect_task_db(db_path),
    context_provider=lambda tool_input: ToolContext(
        access=AccessContext(namespace=..., allowed_scope_ids=frozenset({...})),
        submission=SubmissionContext(access=..., request_key=...),
    ),
)
```

要点：scope 由可信宿主预先登记（源目录、冻结清单、`adaptive.clear_output_dir` 强制 false、冻结基准配置）；`namespace`/`request_key` 由宿主隐藏注入，模型参数永不是授权来源；同键重放返回同一 job（含终态），不同参数报 `IDEMPOTENCY_CONFLICT`；跨入口（HTTP API/工具/Quality Lab）按规范化路径做活动范围交集，部分交叠从允许变为 409/`ACTIVE_JOB_CONFLICT`；materialize 结果按 generation 持久快照，删除源/导出/工作目录后元数据仍可查询。验收证据见 `docs/reports/2026-11-14-task-level-langchain-tools-validation.md`。

---

## 架构概览

### 质量门禁系统（app/services/）

所有 VLM/LLM 输出必须通过三层验证才能写入数据库：

| 模块 | 职责 |
|------|------|
| `json_guard.py` | 统一 JSON 解析：处理 markdown fence、`<think>` 标签、平衡括号提取 |
| `quality.py` | Placeholder 检测（12 种模板短语）+ emotional_core 归一化 + 字段校验 |
| `schemas.py` | Pydantic 模型定义（FrameAnalysis、ClipScore、MediaAnnotation）及 15 种规范情感枚举 |

关键指标：**placeholder 率从 89% 降至 <1%**。每次 VLM 调用最多重试 3 次，quality 失败自动重新生成。

### RAG 两阶段流水线

自适应提取（`scripts/test_video_adaptive.py` facade，`app/pipeline/` 实现；Direct 与 Staged 共用 `_stage_*`）：
- 7s 间隔粗采样全片 → per-frame VLM 严格评分（可配置 `min_brightness` 暗场预过滤）
- 高分区域（≥ `refine_threshold`）±`refine_radius` 内按 `refine_interval` 细采样
- 区域 merge：双端门槛 + `max_merge_span_s` 硬封顶 + 弱峰值降级为单帧
- Embedding 去重 + 时域去重后评估 Quality MoE，再按 `output_ratio` / `max_output` 截断导出
- 当前**不**把 FAISS 相似收藏注入打分或 LLM 合成；库内 RAG 检索仍用于收藏索引与 Preference Memory

库内两阶段 RAG（`test_video_rag_v2.py` 等实验脚本）仍采用：

1. **Pass 1**：VLM 裸分析（无 RAG 上下文）→ 生成每帧的 caption + emotional_core
2. **Pass 2**：每帧 caption → nomic-embed-text 向量化 → FAISS 检索 top-5 相似收藏 → 作为 RAG 上下文注入 LLM 综合

### 断点恢复机制

`vlm_loop.py` 实现生产级 VLM 处理循环：

- 每批 200 帧，per-frame DB commit 保证进度不丢失
- 所有进度写入 `data/vlm_loop.log`（带时间戳）
- 每 50 batch 自动重启当前 VLM，防止推理速度衰减
- 连续 3 batch 零处理量自动终止
- 重启后从 `frames.vlm_status='pending'` 自动恢复

### 向量索引

- FAISS IndexFlatIP（内积）归一化为余弦相似度
- 8109 个向量索引，覆盖 9221 个 GIF 媒体
- `manifest.json` 记录 schema 版本、embedding 模型、维度
- `verify_index()` 交叉校验 FAISS 与 SQL vector_refs 记录一致性

---

## 项目结构

```
GifAgent/
├── app/
│   ├── main.py                       # FastAPI 应用（35+ 个端点）
│   ├── config.py                     # YAML 配置加载；`swap_config_override()` 供 in-process stage 还原
│   ├── db.py                         # SQLite 连接 + 迁移 + Checkpoint
│   ├── routers/
│   │   ├── candidates.py             # 候选 GIF API（list + feedback）
│   │   ├── preference.py             # 偏好画像 API（build + publish + evaluate）
│   │   ├── tasks.py                  # 任务引擎命令/状态 API（7 个端点）
│   │   └── quality_lab.py            # 质量实验室 API（9 个端点）
│   ├── services/
│   │   ├── scanner.py                # 文件扫描、SHA256/pHash 去重
│   │   ├── preprocess.py             # ffmpeg GIF 抽帧、缩略图
│   │   ├── scheduler.py              # Ollama 模型切换调度
│   │   ├── vision.py                 # VLM 逐帧审美分析
│   │   ├── llm.py                    # LLM 综合标注（含 think 标签处理）
│   │   ├── embedding.py              # Ollama Embedding API
│   │   ├── indexer.py                # FAISS 索引管理（余弦相似）
│   │   ├── scorer.py                 # 四因子偏好评分
│   │   ├── json_guard.py             # 统一 JSON 解析器
│   │   ├── quality.py                # Placeholder 检测 + 质量校验
│   │   ├── schemas.py                # Pydantic 模型（FrameAnalysis 等）
│   │   ├── llm_client.py             # LLM 客户端（Anthropic-compatible）
│   │   ├── scenario.py               # 场景标签管理
│   │   ├── video_fingerprint.py      # 视频指纹（时长+关键帧pHash，去重用）
│   │   ├── clip_merge.py             # 自适应区域 merge（span 封顶 + 峰值降级）
│   │   ├── clip_dedup.py             # embedding 去重（含 max_gap_s）
│   │   ├── grid_select.py            # 9 宫格时间分桶选帧
│   │   ├── transition_guard.py       # 硬切/软转场/POV 镜头保护
│   │   ├── export_ranking.py         # 导出排序 + 0–100 分数归一化
│   │   ├── score_prompt.py           # 冻结 VLM 打分提示词模式（default / adult）
│   │   ├── candidates.py             # 候选 GIF 物化服务
│   │   ├── preference_schema.py      # Preference Memory 数据库 DDL
│   │   ├── preference_events.py      # 反馈事件记录服务
│   │   ├── preference_memory.py      # 偏好画像构建 + 发布；`list_builds()` 承接 GET /profiles SQL
│   │   ├── preference_types.py       # 偏好系统类型定义
│   │   ├── preference_evaluation.py  # Holdout 评估服务
│   │   ├── provenance.py             # Provenance 数据类
│   │   ├── reranker.py               # 偏好加权重排序器
│   │   └── vector_math.py            # L2 / blob 编解码；读路径用 `blob_to_vector`（k=1 质心仍存原始加权平均字节）
│   ├── pipeline/                     # 自适应 GIF 流水线（Direct 与 Staged 共用 stage 函数）
│   │   ├── config.py                 # extract_config() — 冻结缺省不可改语义
│   │   ├── prompts.py                # SCORE_PROMPT* + scoring VLM options
│   │   ├── vlm_runtime.py            # VlmRuntimeConfig、Ollama stop/wait
│   │   ├── scoring.py                # _score_vlm_frame、keep gate、checkpoint
│   │   ├── ranking.py                # preference blend / adult MoE 导出排序
│   │   ├── export_gif.py             # 导出窗口、palette、fps 警告
│   │   ├── quality_bridge.py         # Quality MoE 胶水
│   │   ├── timing.py                 # stage timing collector
│   │   ├── stage_io.py               # run_stage_mode、manifest I/O、dispatch
│   │   ├── stages/                   # discover/sample/vlm/refine/synthesize/rank_dedup/gif_clip/materialize
│   │   ├── direct.py                 # run_pipeline / run_direct_mode
│   │   └── cli.py                    # parse_cli_args / main
│   ├── quality_lab/                  # Phase 2: 质量实验室（benchmark 评估系统）
│   │   ├── __init__.py               # 公共导出
│   │   ├── models.py                 # 数据类（ExperimentConfig, ABSession 等）
│   │   ├── schema.py                 # quality_lab.db DDL（10 张表）
│   │   ├── manifests.py             # 不可变 benchmark manifest 管理
│   │   ├── runner.py                 # ExperimentRunner 运行编排
│   │   ├── metrics.py                # NumPy 质量指标（4 种）
│   │   ├── calibration.py            # VLM 分数校准（PAV 等渗回归）
│   │   ├── ab_review.py              # 盲测 A/B 评审服务
│   │   └── promotion.py             # 冠军配置晋级/回滚
│   ├── task_engine/                  # Phase 1: 可靠任务引擎
│   │   ├── __init__.py               # 公共导出
│   │   ├── models.py                 # 数据类
│   │   ├── schema.py                 # DDL + 迁移
│   │   ├── repository.py             # TaskRepository CRUD
│   │   ├── fingerprints.py           # SHA-256 / 哈希工具
│   │   ├── artifacts/                # 制品包：identity / store / kinds / resolve / manifests / quality_schema
│   │   ├── legacy_import.py          # 旧版状态导入
│   │   ├── stages.py                 # 阶段适配器协议
│   │   ├── adaptive_adapter.py       # 自适应适配器
│   │   └── worker.py                 # 单写入者工作循环
│   └── ui/
│       ├── launcher.py               # 打包入口：FastAPI 8000 + Gradio 7861 + 任务 worker
│       ├── local_port.py             # 仅回收本进程名占用的 8000（不杀 Afterlow 等）
│       ├── review.py                 # Gradio 原始 GIF 审核界面（port 7860）
│       ├── candidate_review.py       # 候选审核入口（显式再导出；无 __getattr__ 魔术）
│       ├── legacy_candidate_review.py# 旧批量队列 UI（测试锁 legacy 分支）
│       └── quality_lab_tab.py        # 质量实验室标签页（盲测 A/B、晋级、回滚）
├── configs/
│   └── models.yaml                   # 主配置：模型、路径、阈值、偏好开关、任务引擎
├── scripts/
│   ├── setup.bat                     # Windows 一键安装脚本
│   ├── index_library.py              # 全量索引流水线（5 阶段）
│   ├── cluster_and_select.py         # pHash 聚类 + 代表选取
│   ├── process_representatives.py    # VLM+LLM 标注（带 checkpoint）
│   ├── vlm_loop.py                   # VLM 处理循环（自动恢复 + 模型重启）
│   ├── vlm_quick_200.py              # VLM 批量处理（200 帧/批）
│   ├── vlm_continuous.py             # VLM 持续处理（外部进程）
│   ├── vlm_continuous_inproc.py      # VLM 持续处理（进程内）
│   ├── llm_synth_resume.py           # LLM 合成断点恢复
│   ├── pipeline_stage2.py            # Stage 2 流水线（LLM 合成 + FAISS 重建）
│   ├── inherit_and_index.py          # 簇内标签继承 + FAISS 索引
│   ├── test_video_rag.py             # RAG v1 测试
│   ├── test_video_rag_v2.py          # RAG v2 测试（两阶段流水线）
│   ├── test_video_adaptive.py        # 自适应 GIF 提取 CLI facade（实现在 app/pipeline/）
│   ├── test_video_batch.py           # 批量视频处理（checkpoint 断点续跑）
│   ├── import_adaptive_candidates.py # 候选 GIF 导入 preference memory
│   ├── reset_derived_quality_data.py # 质量数据重置（--dry-run / --apply）
│   ├── rag_synth_recover.py          # RAG 合成恢复
│   ├── rag_100_batch.py              # RAG 批量处理（100 帧）
│   ├── test_jur639.py                # JUR-639 专用测试
│   ├── preference_memory.py          # 偏好记忆 CLI（status/build/publish）
│   ├── backfill_candidate_vectors.py # 候选向量补齐
│   ├── normalize_candidate_vectors.py# 候选向量归一化工具
│   ├── evaluate_preference.py        # 偏好画像发布门禁评估
│   ├── export_gifs.py               # GIF 批量导出
│   ├── task_worker.py                # 单写入者任务引擎工作进程
│   ├── import_legacy_task_state.py   # 旧版队列/检查点状态导入
│   ├── write_version_manifest.py     # 版本清单生成
│   ├── smoke_active_preference.py    # 偏好学习冒烟测试（6 种反馈 + 构建 + 发布 + 评估 + 回滚）
│   ├── smoke_task_engine.py          # 任务引擎冒烟测试
│   └── smoke_quality_lab.py          # 质量实验室冒烟测试
├── tests/
│   ├── test_json_guard.py            # JSON 解析测试
│   ├── test_quality.py               # 质量校验测试
│   ├── test_indexer_manifest.py      # FAISS manifest 验证
│   ├── test_reset_derived_quality_data.py  # Reset 安全性测试
│   ├── test_preference_preflight.py   # 偏好记忆迁移预检测试
│   ├── test_candidate_schema.py       # 候选表 schema 测试
│   ├── test_candidate_materialization.py  # 候选物化测试
│   ├── test_preference_events.py      # 反馈事件测试
│   ├── test_preference_profiles.py    # 偏好画像测试
│   ├── test_preference_evaluation.py  # Holdout 评估测试
│   ├── test_preference_reranker.py    # 重排序器测试
│   ├── test_version_manifest.py       # 版本清单和冒烟测试
│   ├── test_quality_lab_api.py        # 质量实验室 API 测试
│   ├── test_pipeline_facade.py        # facade 符号锁 + artifacts 公开名
│   ├── test_direct_staged_parity.py   # Direct vs Staged 决策锁
│   ├── test_stage_io.py               # run_stage_mode 配置还原
│   ├── test_direct_synthesis.py       # Direct clip_llm=False + VLM 卸载
│   └── task_engine/                   # 任务引擎测试套件
│       ├── test_repository.py
│       ├── test_artifacts.py
│       ├── test_legacy_import.py
│       ├── test_stage_adapter.py
│       ├── test_fault_injection.py
│       └── test_worker.py
├── data/                             # 运行时数据（gitignore）
│   ├── library.db                    # SQLite 数据库
│   ├── faiss/                        # FAISS 向量索引
│   ├── frames/                       # 抽帧 JPEG
│   ├── thumbs/                       # 缩略图
│   ├── exports/                      # GIF 导出
│   ├── backups/                      # 数据库备份
│   └── vlm_loop.log                  # VLM 处理日志
├── docs/
│   └── runbook-rag-workbench.md      # RAG 工作台运维手册
├── pyproject.toml                    # uv 项目配置
└── README.md
```

---

## 技术要点

### 统一 JSON 解析（json_guard.py）

替代了分散在 vision.py、llm.py、各个脚本中的 5 份 `_parse_json_response()` 副本。统一处理流程：

1. 剥离 `<think>...</think>` 和 `</think>` 后缀
2. 去除 markdown code fence（```` ```json ````）
3. 尝试 `json.loads` 严格解析
4. 失败时回退到平衡括号提取（提取第一个完整 `{...}` 对象）
5. 返回 `JsonParseResult(ok, data, raw, error)` 统一结构

### Placeholder 检测（quality.py）

检测 12 种常见的 VLM 模板输出短语：
`"what you see"`, `"one reason"`, `"2-3 observations"`, `"3-5 keywords"`, `"describe what you actually see"` 等。

检测到 placeholder 时：
- `caption` 置空，标记 `quality_failed`
- `aesthetic_notes` 逐条检查，过滤含 placeholder 的条目
- `emotional_core` 多值（管道分隔）归一化为首个有效值
- `gif_worthiness` 范围校验（0.0-1.0）

### LLM 思考模式处理

`json_guard.parse_json_response()` 会自动剥离 `<think>...</think>` 标签，并提取实际 JSON 输出。

### 质量数据重置

`reset_derived_quality_data.py` 用于在模型升级或 prompt 改进后全量重跑标注：

- `--dry-run`：预览将要清除的数据，不做任何修改
- `--apply`：自动备份数据库到 `data/backups/`，清除 frame_annotations / annotations / vector_refs / checkpoints，重置 frame 状态为 pending，删除 FAISS 索引文件
- 保留 media、frames、feedback 数据不受影响

### 偏好记忆迁移安全预检

在修改生产数据库前运行：
```bash
uv run python scripts/preference_memory.py status --json
```
详见 `docs/runbook-rag-workbench.md` 和上方 Preference Memory 系统章节。

### 运行测试

```bash
uv run pytest tests/ -v
# 查看当前数量：uv run pytest tests/ --collect-only -q
# Covers: JSON 解析、placeholder 检测、emotional_core 归一化、
# FAISS manifest 验证、reset 安全性、候选物化、反馈事件、偏好画像、Holdout 评估、重排序、
# 质量实验室 API、盲测 A/B、晋级/回滚
```

---

## 模型栈

| 角色 | 模型 | 说明 |
|------|------|------|
| VLM | `huihui_ai/qwen3-vl-abliterated:8b-instruct-q8_0` | 逐帧视觉分析 + Quality 裁判；勿用 `llava:13b` 或 35B IQ2_M / Q2_K_P |
| LLM | `deepseek-v4-flash` | 云端 OpenAI-compatible 综合标注 + 标签生成 |
| Embedding | `nomic-embed-text:latest` | 文本/帧向量化（FAISS 索引） |

---

## Preference Memory 系统

Preference Memory 是 GifAgent 的偏好学习子系统，从候选 GIF 的人工反馈中学习用户偏好，构建可发布的偏好画像，并用于重排序候选结果。

### 架构

```
候选 GIF 物化 → 人工评分（like/dislike/neutral/skip/quality_reject/favorite）
     ↓
反馈事件记录（append-only，不可变事件日志，支持 correction 撤销）
     ↓
偏好画像构建（7 道门禁 → 质心向量计算 → 确定性版本号）
     │    ├─ 可配置 recency 衰减（指数半衰期，默认 90 天）
     │    ├─ 6 种反馈含义（favorite = 2x like weight）
     │    └─ scenario 级别子画像（按情感/标签分群）
     ↓
Holdout 评估门禁（Like@20 / Dislike@20 / NDCG@20）
     ↓
Source-grouped 评估（Phase 3）:
     ├─ base-vs-preference NDCG 对比
     ├─ pairwise win rate（preference 胜率）
     ├─ exploration diversity（源视频/场景多样性）
     ├─ vector coverage（向量覆盖率）
     └─ inactive fallback 分析
     ↓
画像发布（explicit publish，非自动覆盖）
     ↓
重排序（0.55×RAG + 0.25×global_like + 0.15×scenario_like - 0.20×global_dislike）
```

### 数据库表

| 表名 | 说明 |
|------|------|
| `candidate_gifs` | 候选 GIF（来源、时间、路径、状态、评分） |
| `candidate_vectors` | 候选向量索引 |
| `candidate_vector_exclusions` | 向量排除记录（格式不支持或空帧等原因无法向量化） |
| `favorite_gifs` | 收藏 GIF（绑定候选） |
| `preference_events` | 反馈事件日志（append-only，支持 correction 撤销） |
| `preference_profile_builds` | 画像构建历史记录 |
| `preference_profiles` | 偏好画像内容（global + scenario 级别） |
| `preference_profile_current` | 当前生效的画像版本 |
| `preference_profile_publications` | 发布历史（含回滚记录） |

### 反馈含义

| Rating | 含义 | 在 Profile 中的处理 |
|--------|------|---------------------|
| `like` | 正面：符合用户偏好 | 计入 liked centroid，weight = 1.0 |
| `dislike` | 负面：不符合用户偏好 | 计入 disliked centroid，weight = 1.0 |
| `neutral` | 中性：无明显偏好 | 不计入画像构建 |
| `skip` | 跳过：用户未评分 | 不计入画像构建 |
| `quality_reject` | 质量否决：视觉/技术缺陷 | 不计入画像构建 |
| `favorite` | 强烈正面：特别偏好 | 计入 liked centroid，weight = 2.0 |

### 功能开关

在 `configs/models.yaml` 中通过 `preference_memory.enabled` 控制。为 `true` 时，
自适应导出通过共享评分器将基础导出分与 caption 偏好分混合，权重由
`base_score_weight` / `preference_score_weight` 冻结决定；画像或向量不可用时保留基础分。
关闭 Preference Memory 则使用原有 adult MoE / VLM 排序。

```yaml
preference_memory:
  enabled: false   # 设为 true 启用重排序等功能
```

### CLI 工具

```bash
# 查看偏好记忆系统状态
uv run python scripts/preference_memory.py status --json

# 构建偏好画像
uv run python scripts/preference_memory.py build

# Backfill candidate vectors required by profile builds.
# Default scope is effective like/dislike feedback targets.
uv run python scripts/backfill_candidate_vectors.py --db dist/GifAgentUI/data/library.db
```

The backfill embeds missing rows in batches of 32 (`batch_size=32`), commits
each batch before starting the next, and reports progress as
`(completed, total)`. On the first batch-level HTTP/validation/insert failure
it rolls back only the in-flight batch and aborts (`aborted=true`) while
keeping previously committed batches durable. Rows that already have a
matching `candidate_vectors` entry are skipped, so rerunning resumes naturally.

The backfill is self-starting for the default `Ubuntu-20.04` WSL/Ollama setup.
`app/services/ollama_runtime.py` resolves `embedding.base_url` at call time
with this precedence: `GIFAGENT_OLLAMA_BASE` env override, explicit configured
URL, then automatic discovery. In automatic mode with
`embedding.manage_lifecycle: true`, it starts an owned hidden keeper
(`wsl.exe -d Ubuntu-20.04 --exec sleep infinity`), discovers the current WSL
address (`wsl.exe -d Ubuntu-20.04 -- hostname -I`) instead of using a
hard-coded IP, waits up to `embedding.startup_timeout_s` for `/api/version`,
and pre-warms `nomic-embed-text:latest` (768-dim) before the first request.
Transient failures (timeouts, network errors, HTTP 408/429/5xx) are retried
with exponential backoff; a failed batch rolls back and aborts with structured
`phase`/`attempts`/`base_url`/`retryable` fields, and rerunning resumes from
the first missing row. Endpoint failures are never recorded as candidate
exclusions. The desktop launcher shuts down the owned keeper idempotently on
window close.

Profile 页面中的 `Backfill Missing Vectors` 会在后台以单个任务运行，并每两秒刷新
`Vector Backfill` 状态。任务开始前会检查 Ollama 端点和配置的 embedding 模型；服务不可用时
会立即标记为 `paused`，不会对每个 GIF 逐个等待连接超时。每个向量独立提交，重启后只处理
仍缺失的向量，不会修改已有评分、数据库记录或导出目录。

```bash
# 发布画像
uv run python scripts/preference_memory.py publish --profile-version <version>
```

GUI 发布入口：Candidate Review 页面的 `Profile` 区域中，先点击
`Refresh Profiles`，选择已完成构建的 profile version，再点击
`Publish Selected Profile`。发布后会写入 `preference_profile_current`，
后续重排序只使用已发布版本。

发布接口会为每次请求使用独立数据库连接，并设置 30s SQLite
`busy_timeout`。如果 GUI 或后台任务正在占用数据库，接口会返回可重试的
503，而不是把锁表冒泡成 500。

构建画像前需要确保所有有效 like/dislike 反馈目标都有对应
`candidate_vectors`；如果向量覆盖不完整，Build Profile 会被门禁拦截。

### Holdout 评估

```bash
# 门禁评估（需要 30+ 标定判断，训练/holdout 源视频不重叠）
uv run python scripts/evaluate_preference.py --profile-version <version> --holdout data/holdout.jsonl
```

### Source-grouped 评估（Phase 3）

Phase 3 新增 `evaluate_source_grouped()` 方法，按 `source_video_sha256` 分组检查训练集和
holdout 集的源视频隔离，并报告多维度的学习质量指标：

| 指标 | 说明 |
|------|------|
| `source_video_integrity` | 训练/holdout 源视频重叠检测 |
| `base_ndcg_at_20` | 纯 RAG 基线（`base_rag_similarity`）的 NDCG@20 |
| `preference_ndcg_at_20` | 偏好增强后（`final_score`）的 NDCG@20 |
| `ndcg_delta` | preference NDCG - base NDCG（正值表示偏好提升了排序质量） |
| `pairwise_win_rate` | 偏好排名胜过基线排名的 liked 候选占比 |
| `exploration_diversity` | 源视频和场景标签的多样性统计 |
| `vector_coverage` | holdout 候选的向量覆盖率 |
| `inactive_fallbacks` | 因缺少偏好分数而回退到 RAG 基线的候选占比 |

### 配置文件参数

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `preference_memory.enabled` | `false` | 功能开关 |
| `preference_memory.recency_enabled` | `true` | 启用 recency 衰减 |
| `preference_memory.recency_half_life_days` | `90.0` | 半衰期（天） |
| `preference_memory.favorite_weight` | `2.0` | favorite 评级权重 |
| `preference_memory.like_weight` | `1.0` | like 评级权重 |
| `preference_memory.dislike_weight` | `1.0` | dislike 评级权重 |
| `preference_memory.scenario_min_feedback` | `8` | scenario 画像最低反馈数 |

### 冒烟测试

```bash
# 验证完整的偏好学习生命周期
uv run python scripts/smoke_active_preference.py
```

操作：创建候选数据集 → 记录全部 6 种反馈含义 → 构建并发布画像 → 展示解释 → 回滚。
所有操作在内存 SQLite 中完成，不修改生产数据。

---

## Phase 1: Reliable Task Engine

Phase 1 adds a production-grade task processing engine for adaptive GIF extraction and pipeline stages.

### Architecture

| Component | File | Role |
|-----------|------|------|
| Schema | `app/task_engine/schema.py` | 7 tables (task_jobs, task_videos, task_stages, task_artifacts, task_events, task_commands, task_migrations) |
| Repository | `app/task_engine/repository.py` | `TaskRepository` — transactional CRUD, stage leasing (90s lease with heartbeat), cancellation |
| Fingerprints | `app/task_engine/fingerprints.py` | `sha256_file()`, `canonical_hash()`, `canonical_json()` |
| Artifacts | `app/task_engine/artifacts/` | Package: identity, store, kinds, resolve, manifests, quality_schema. `from app.task_engine.artifacts import X` unchanged |
| Stages | `app/task_engine/stages.py` | `StageAdapter` protocol, `StageContext`, `StageResult` |
| Adapter | `app/task_engine/adaptive_adapter.py` | Wraps existing adaptive pipeline as a stage adapter |
| Worker | `app/task_engine/worker.py` | `TaskWorker` — single-writer lease loop with heartbeat, retry, cancellation |
| Legacy Import | `app/task_engine/legacy_import.py` | One-shot migration from batch_queue_state.json + checkpoint |
| Provenance | `app/services/provenance.py` | Captures git commit, config hash, model versions, prompt hashes |

### Production Eight-Stage Pipeline

Every video advances through real, independently leased stages:
`discover -> sample -> vlm -> refine -> synthesize -> rank_dedup -> gif_clip -> materialize`.
Each stage reads immutable upstream artifacts and atomically commits its own
versioned manifest. The worker claims globally FIFO by `created_at`, so a
directory job typically finishes all `vlm` stages before any `refine`, which
can look “stuck” for hours while later videos are still scoring. `gif_clip`
fans out to one stage per clip, so a failed GIF can be retried without
repeating successful GIFs or earlier video stages. `materialize` starts only
after all clip stages are terminal and reports partial output as
`needs_attention` instead of silently marking the video successful.
`source_file_sha256` sentinels `not_checked` / `unavailable` are accepted at
materialize so packaged publishes are not rejected solely for skipped hashing.

The full production-path release gate covers success, VLM outage, invalid VLM
payload, valid zero-clip execution, and the persistent serial folder queue. The
2026-08-28 working tree collects **1733** tests (`uv run pytest --collect-only -q`).
Re-run `uv run pytest -q` before a release.

### Packaged Startup Fix (2026-07-23)

The packaged Gradio 6 launcher now supplies `allowed_paths` as `list[str]`.
Passing the previous tuple caused `GifAgentUI.exe` to terminate after the API
started with ``allowed_paths` must be a list of directories``.

`init_db()` now applies the Workbench search and collections schemas before
routers accept requests. Existing library records are preserved; startup only
creates missing FTS5 state and collection tables. This prevents the Workbench
from returning `no such table: collections` on databases created by older
releases.

The rebuilt package was verified with isolated runtime data: both the API on
port 8000 and Gradio on port 7861 returned HTTP 200, with neither startup error.
The packaged EXE SHA-256 is
`D74BD753B8B57CD9E8ED149999059BCDAD5035D79E51552CDBE866F8E8373BED`.
Production `data/` and writable `configs/models.yaml` were restored byte-for-byte
after the build and were not used for the startup smoke test.

### Task API Endpoints (7)

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/api/tasks/jobs` | Create a directory-processing job |
| POST | `/api/tasks/jobs/{job_id}/cancel` | Request job cancellation |
| POST | `/api/tasks/jobs/{job_id}/retry` | Retry a failed or `needs_attention` job |
| GET | `/api/tasks/jobs` | List all jobs with status counts |
| GET | `/api/tasks/jobs/{job_id}` | Job detail, video list, and stage counts |
| GET | `/api/tasks/events` | Read task events using stable ID-based paging |
| GET | `/api/tasks/attention` | List jobs that require attention |

### New Scripts

```bash
# Run the task worker (single-writer loop)
uv run python scripts/task_worker.py [--once] [--poll 1.0] [--db data/task_state.db]

# Import legacy batch queue state into task engine
uv run python scripts/import_legacy_task_state.py \
    --queue data/batch_queue_state.json \
    --state data/batch_state.json \
    --checkpoint data/batch_checkpoint.json \
    --db data/task_state.db

# Generate version manifest for packaged builds
uv run python scripts/write_version_manifest.py --dist dist/GifAgentUI

# Smoke test the task engine (requires temp dir, rejects production data)
uv run python scripts/smoke_task_engine.py --data-dir /tmp/smoke-test
```

### Control Tab Cutover

The Gradio Control tab now uses the task API instead of the legacy batch queue.
Set `GIFAGENT_LEGACY_QUEUE_UI=1` to restore the old queue-based control panel.
The compatibility layer retains the remote persistent folder queue: appended
directories are canonicalized and deduplicated, processed serially under a
single-worker lease, and recovered across launch, handoff, cleanup, or PID
failures. Status output includes every video and every attempted GIF; failed or
empty GIF exports make the video fail instead of being counted as successful.

### Packaged Worker Recovery (2026-08-01)

- Frozen builds execute adaptive stage scripts through
  `GifAgentUI.exe --run-script <script>`; source runs continue to use the
  current Python interpreter directly. This prevents a stage subprocess from
  opening a second GUI instead of processing the claimed stage.
- `build_exe.spec` explicitly includes the service modules imported by the
  bundled stage script, because PyInstaller does not statically analyze scripts
  stored as package data.
- A failed child process records a bounded tail of stderr (stdout fallback) in
  the stage error. `ModuleNotFoundError`, ffmpeg output, and other real child
  failures are therefore visible instead of only a generic exit code.
- When no stage is currently claimable, the worker still consumes pending
  `retry` and `cancel` commands. Retrying a `needs_attention` job resets its
  failed stages through the orchestrator; the next worker iteration can claim
  and resume them without restarting the application.

Regression tests:

```powershell
uv run pytest -q tests/task_engine/test_packaged_stage_imports.py tests/task_engine/test_stage_adapter.py tests/task_engine/test_worker.py
```

### Config

```yaml
task_engine:
  enabled: true
  db_path: "data/task_state.db"
  poll_seconds: 1.0
  lease_seconds: 90
  max_attempts: 3
  base_delay_seconds: 5
  max_delay_seconds: 300
```

### Backup & Rollback

Legacy import creates timestamped backups before any write transaction.
Migration tracking via `task_migrations` table with SHA-256 migration IDs
ensures idempotent re-import.

Historical queues do not need to be force-rerun for a release. Preserve their
databases and checkpoints, then use a small new-video smoke run when validating
a rebuilt package.

---

## Phase 2: Quality Lab

Phase 2 adds a systematic quality evaluation framework (`app/quality_lab/`) for
comparing experiment configurations through frozen benchmark manifests, automated
metric scorecards, blind A/B review, and champion promotion with rollback.

### Architecture

```
app/quality_lab/
├── __init__.py       # Public exports
├── models.py         # Dataclasses (ExperimentConfig, ExperimentRun, BenchmarkItem, etc.)
├── schema.py         # quality_lab.db DDL (10 tables) + connect_quality_db()
├── manifests.py      # Immutable JSON manifest creation + loading
├── runner.py         # ExperimentRunner — submits items as task jobs
├── metrics.py        # NumPy metrics: ndcg_at_k, temporal_coverage, diversity_score, export_integrity
├── calibration.py    # VLM score calibration: reliability diagram bins + PAV isotonic regression
├── ab_review.py      # BlindReviewService — blind A/B session lifecycle
└── promotion.py      # Champion promotion (6 gates) + rollback + history
```

### 24-Video Manifest Procedure

To create a frozen benchmark manifest from a set of source videos:

```bash
# 1. Collect a diverse set of videos (e.g., 24) covering different
#    duration buckets, resolutions, and content paces.
# 2. For each video, compute its content fingerprint using
#    app.services.video_fingerprint.
# 3. Create BenchmarkItem objects with assigned splits.
# 4. Freeze the manifest to an immutable JSON file.

uv run python -c "
import json, uuid
from pathlib import Path
from app.quality_lab.manifests import freeze_manifest, assign_splits
from app.quality_lab.models import BenchmarkItem

items = [
    BenchmarkItem(
        item_id=uuid.uuid4().hex,
        source_path=str(Path('videos') / f'{name}.mp4'),
        video_fingerprint=fingerprint,
        duration_bucket=duration,
        resolution_bucket=resolution,
        pace_bucket=pace,
        difficulty_tags=('action', 'dialog'),
        split='tune',  # will be reassigned by assign_splits
    )
    for name, fingerprint, duration, resolution, pace in [
        ('clip01', 'fp001', 'short', '720p', 'medium'),
        # ... add all 24 clips
    ]
]

# Deterministic tune/holdout split (70/30, seeded by content)
split_items = assign_splits(items)

# Freeze to immutable JSON (manifest_id = SHA-256 of content)
manifest_id = freeze_manifest(split_items, Path('manifest.json'), version=1)
print(f'Created manifest {manifest_id} with {len(split_items)} items')
"
```

### Tune/Holdout Boundary

- Items are assigned splits deterministically using a seed derived from all
  items' content (fingerprint + buckets). Items sharing the same fingerprint
  always receive the same split.
- Default ratio: **70% tune / 30% holdout**.
- Tune runs drive champion promotion; holdout runs guard against overfitting.
- Both splits must have completed runs before promotion gates pass.
- Holdout results appear in the scorecard but never influence promotion decisions.

### Scorecard Definitions

| Metric | Range | Description |
|--------|-------|-------------|
| `export_integrity` | [0, 1] | `succeeded / max(1, attempted)` — fraction of successful exports |
| `temporal_coverage` | [0, 1] | Fraction of video timeline covered by union of exported clip intervals |
| `ndcg_at_k` | [0, 1] | NDCG at position k for ranked relevance scores |
| `diversity_score` | [0, 1] | Average pairwise cosine distance of exported clip vectors |

### Calibration Command

VLM score calibration produces reliability-diagram bins and fits a monotonic
calibrator using the pool-adjacent-violators (PAV) algorithm:

```bash
uv run python -c "
from app.quality_lab.calibration import calibration_curve, fit_monotonic_calibrator

# Example: raw VLM scores vs binary ground-truth labels
scores = [0.1, 0.3, 0.5, 0.7, 0.9]
labels = [0, 0, 1, 1, 1]

# Reliability curve
bins = calibration_curve(scores, labels, bins=5)
for b in bins:
    print(f'  [{b.lower:.1f}, {b.upper:.1f}): mean_score={b.mean_score:.3f}, pos_rate={b.positive_rate:.3f}, count={b.count}')

# PAV isotonic regression
cal = fit_monotonic_calibrator(scores, labels)
print(f'Thresholds: {cal.thresholds}')
print(f'Values:     {cal.values}')
"
```

### Blind A/B Review

The `BlindReviewService` creates blind review sessions between two experiment
runs. Clips are paired by source-video fingerprint and temporal proximity.
Each reviewer sees opaque side tokens instead of config IDs.

```bash
uv run python -c "
from app.quality_lab import connect_quality_db, BlindReviewService

db = connect_quality_db()  # uses data/quality_lab.db
service = BlindReviewService(db)

# Create a session between two runs
session = service.create_session(
    run_a='<tune-run-id-a>', run_b='<tune-run-id-b>', seed=42
)

# Walk through unjudged pairs
pair = service.next_pair(session.session_id)
while pair:
    print(f'Pair {pair.pair_index}: left={pair.left_token[:8]}... right={pair.right_token[:8]}...')
    choice = input('Your choice (left/right/tie/both_bad): ')
    service.record(session.session_id, str(pair.pair_index), choice)
    pair = service.next_pair(session.session_id)

# Reveal which config won
result = service.reveal(session.session_id)
print(f'Config A wins: {result.run_a_wins}, Config B wins: {result.run_b_wins}')
"
```

### Champion Promotion

Promotion gates a config through 6 checks before it becomes the champion:

1. Config exists in `experiment_configs`
2. Confirmation string matches config ID
3. At least one completed tune run
4. At least one completed holdout run
5. At least one completed blind A/B session involving any of the config's runs
6. Average `export_integrity` >= 0.9

CLI promotion:

```bash
uv run python -c "
from app.quality_lab import connect_quality_db
from app.quality_lab.promotion import promote_config, list_champion_history

db = connect_quality_db()
result = promote_config('<config-id>', db_conn=db, confirmation='<config-id>')
print(result['message'])
print(f'Scorecard: {result[\"scorecard\"]}')
"
```

### Rollback

Rollback reverts to the previous champion config by finding the most recent
promote event in `champion_history`:

```bash
uv run python -c "
from app.quality_lab import connect_quality_db
from app.quality_lab.promotion import rollback, list_champion_history

db = connect_quality_db()
result = rollback(db_conn=db)
print(result['message'])

# Verify history
history = list_champion_history(db_conn=db)
for event in history:
    print(f'  {event[\"action\"]}: {event[\"config_id\"]} ({event[\"created_at\"]})')
"
```

### Provenance Lookup

Every experiment config records its provenance — git commit, config hash, model
versions, and prompt hashes — enabling full reproducibility:

```bash
uv run python -c "
import json
from app.quality_lab import connect_quality_db

db = connect_quality_db()
rows = db.execute(
    'SELECT config_id, provenance_json, created_at FROM experiment_configs ORDER BY created_at'
).fetchall()
for r in rows:
    prov = json.loads(r['provenance_json'])
    print(f'Config {r[\"config_id\"]}:')
    print(f'  Git commit: {prov.get(\"git_commit\", \"unknown\")}')
    print(f'  Config hash: {prov.get(\"config_hash\", \"unknown\")}')
    print(f'  Created: {r[\"created_at\"]}')
"
```

### Smoke Test

A standalone smoke test validates the full quality-lab lifecycle without
running VLM or creating real GIFs:

```bash
uv run python scripts/smoke_quality_lab.py --data-dir /tmp/quality-smoke
```

Operations: create two configs, create a 4-item manifest, complete runs with
injected fake results, create a blind A/B session, record judgments, promote
one config, roll back, and verify no source files changed.

### Quality Lab API Endpoints (9 new)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/quality/runs` | List all experiment runs |
| GET | `/api/quality/runs/{run_id}` | Get a single run |
| GET | `/api/quality/runs/{run_id}/scorecard` | Run metric scorecard |
| POST | `/api/quality/ab-sessions` | Create blind A/B session |
| POST | `/api/quality/ab-sessions/{session_id}/judgments` | Record judgment |
| POST | `/api/quality/champions/{config_id}/promote` | Promote config to champion |
| POST | `/api/quality/champions/rollback` | Rollback to previous champion |
| GET | `/api/quality/champions/history` | Champion history events |
| GET | `/api/quality/champions/current` | Current champion config |

---

## Phase 4: Library Workbench

Phase 4 adds the **Library Workbench** (`app/ui/workbench.py`), a comprehensive Gradio-based
management UI with 7 tabs for browsing, searching, reviewing, and curating the GIF library.
The workbench replaces the separate candidate-review and control-panel UIs with a unified
interface backed by a suite of new services.

### Architecture

```
app/ui/
├── workbench.py              # Shell: gr.Blocks with all 7 tabs
├── api_client.py             # GifAgentApiClient (HTTP to FastAPI)
├── components/
│   ├── __init__.py
│   ├── common.py             # Shared Gradio components
│   └── timeline.py           # Timeline renderer (PotPlayer targets)
└── tabs/
    ├── __init__.py
    ├── today.py              # Today / Attention Inbox
    ├── control.py            # Queue / task control
    ├── review.py             # Candidate review
    ├── search.py             # Semantic + filtered search
    ├── collections.py        # Smart collections + exports
    ├── lab.py                # Quality Lab
    ├── settings.py           # Config editor
    └── profile.py            # Profile management

app/services/
├── workbench_schema.py       # FTS5 DDL, SearchQuery / SearchPage / CollectionSpec models
├── library_search.py         # LibrarySearchService — FTS5 + vector search
├── timeline.py               # load_timeline_window + potplayer_target
├── media_relink.py           # propose_relinks / apply_relink by fingerprint
├── collections.py            # CollectionService — create / refresh / freeze / export
├── taste_map.py              # project_taste_map — 2D SVD projection
├── narrative_curation.py     # curate_narrative — beat-based selection
└── attention.py              # list_attention_items — cross-DB inbox
```

### 7 Tabs

| Tab | Module | Purpose |
|-----|--------|---------|
| 今日 (Today) | `tabs/today.py` | Attention inbox: task failures, migration conflicts, profile publishes, high-value reviews, champion promotions |
| 队列 (Queue) | `tabs/control.py` | Task engine job control: start/pause/resume/cancel batch processing |
| 审核 (Review) | `tabs/review.py` | Candidate GIF review: paginated gallery, like/dislike/skip/favorite/quality_reject feedback |
| 搜索 (Search) | `tabs/search.py` | Semantic + filtered search: full-text, tags, folder, duration, status, date ranges |
| 合集 (Collections) | `tabs/collections.py` | Smart collections: generate, refresh, freeze, export (JSON manifest + PBF) |
| 实验室 (Lab) | `tabs/lab.py` | Quality Lab: benchmark runs, blind A/B, champion promotion/rollback |
| 设置 (Settings) | `tabs/settings.py` | Config editor（含 `score_prompt_mode` 下拉框）+ profile management + publish controls |

### New Services

#### LibrarySearchService (`library_search.py`)

FTS5 + vector similarity search over `candidate_gifs`. Supports:
- **Exact filters**: tags (JSON array), folder (substring), duration range, status list, date range
- **Text search**: FTS5 BM25 ranking combined with cosine similarity against nomic-embed-text embeddings
- **Pagination**: stable offset/limit, max 24 items per page
- **Index rebuild**: resumable, per-batch commit, state tracked in `search_index_state`

```python
from app.services.library_search import LibrarySearchService, SearchQuery

page = search_service.search(
    SearchQuery(text="explosion", tags=("action",), min_duration=1.0),
    limit=24, offset=0,
)
```

#### Timeline (`timeline.py`)

Loads scenes, candidates, and generated GIFs overlapping a viewport window.
Thumbnail cap of 60 prevents memory blowout. Each `TimelineSpan` carries
`base_score`, `preference_score`, and `thumbnail_path`.

```python
from app.services.timeline import load_timeline_window, potplayer_target

window = load_timeline_window(conn, video_id="vid-001", start_sec=0, end_sec=120)
url = potplayer_target("C:/videos/clip.mp4", 30.5)  # → potplayer://...?seek=30.5
```

#### Media Relink (`media_relink.py`)

Detects candidates whose source video moved (fingerprint match, path mismatch).
`propose_relinks()` returns `RelinkProposal` objects; `apply_relink()` updates
paths atomically.

#### CollectionService (`collections.py`)

Create, refresh (search + farthest-first diversity selection), freeze (lock version),
and export (JSON manifest + PBF binary) smart collections.

```python
from app.services.workbench_schema import CollectionSpec
from app.services.collections import CollectionService

service = CollectionService(conn, search_service)
spec = CollectionSpec(name="Best Action", query=SearchQuery(tags=("action",)), target_count=20)
collection = service.create(spec)
version = service.refresh(collection.collection_id)
report = service.export(collection.collection_id, Path("data/exports"))
```

#### Taste Map (`taste_map.py`)

2D projection of candidate embedding vectors via centred SVD (no scikit-learn
dependency). Returns `TastePoint(candidate_id, x, y)` list.

```python
from app.services.taste_map import project_taste_map

points = project_taste_map(vectors_np, candidate_ids)
```

#### Narrative Curation (`narrative_curation.py`)

Greedy beat-based candidate selection: assigns the best-fitting candidate to
each narrative beat (opening, development, climax, ending) with diversity bonus
for unused source videos.

```python
from app.services.narrative_curation import curate_narrative, CurationCandidate

beats = curate_narrative(candidates, beats=("opening", "development", "climax", "ending"))
```

#### Attention Inbox (`attention.py`)

Cross-DB aggregation of actionable items: task failures, SHA256 conflicts,
profile publishes, high-value review candidates, champion promotions.
Read-only; catches per-source connection errors so one locked DB never fails
the whole inbox.

```python
from app.services.attention import list_attention_items

items = list_attention_items(task_repo=repo, library_conn=lib, quality_conn=qual)
```

### Workbench Service Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/api/workbench/search` | Search candidates (text, tags, folder, duration, status, dates) |
| GET | `/api/workbench/timeline` | Load timeline window (scenes + candidates + generated GIFs) |
| GET | `/api/workbench/attention` | Attention inbox items |
| POST | `/api/workbench/relinks/scan` | Scan for media relink opportunities |
| POST | `/api/workbench/relinks/apply` | Apply a relink proposal |
| POST | `/api/workbench/collections` | Create a new collection |
| POST | `/api/workbench/collections/{id}/refresh` | Refresh collection (search + diversity) |
| POST | `/api/workbench/collections/{id}/freeze` | Freeze collection version |
| POST | `/api/workbench/collections/{id}/export` | Export collection (JSON + PBF) |

### Performance Characteristics

- Search handles 10,000+ candidate rows in under 5 seconds per page.
- Timeline caps thumbnails at 60 per viewport window.
- Search results return at most 24 items per page (stable pagination).
- Result payloads use static `preview_path` strings; full GIF bytes are never
  embedded in API responses.
- The search → select → create-collection workflow requires 3 primary UI actions.

### Smoke Test

```bash
uv run python scripts/smoke_library_workbench.py
```

Validates: search, timeline, relink, collections (create/refresh/freeze/export),
taste map projection, narrative curation, and attention inbox. Runs entirely
in an in-memory SQLite database with synthetic vectors.

### New Test File

```
tests/test_workbench_performance.py   # 10k-row performance, 60-thumbnail cap, UI action count
```

### Phase 4 Tasks (1-8) Output Summary

| Task | Output |
|------|--------|
| 1: Workbench Shell | `workbench.py`, `api_client.py`, 7-tab `gr.Blocks`, modular UI boundary |
| 2: Attention Inbox | `attention.py` — cross-DB aggregation, per-source error isolation |
| 3: Semantic Search | `library_search.py`, `workbench_schema.py`, FTS5 + vector search |
| 4: Moment Timeline | `timeline.py` — viewport window, 60-thumbnail cap, PotPlayer URLs |
| 5: Media Relink | `media_relink.py` — fingerprint-based path correction |
| 6: Collections | `collections.py` — create/refresh/freeze/export (JSON + PBF) |
| 7: Taste Map + Narrative | `taste_map.py` (SVD projection), `narrative_curation.py` (beat selection) |
| 8: Performance + Smoke | Performance tests (10k rows, 5s), smoke test, final docs |

---

## License

MIT

## Desktop Export Synchronization (Favorite GIFs + PBF)

The desktop sync service keeps flat desktop copies of your Favorite GIFs and
PotPlayer PBF bookmark files in sync with the adaptive export directory.

### Defaults

| Item | Default path |
|------|--------------|
| Adaptive source root | `data/exports/adaptive_test` (CWD-relative; resolves under the packaged EXE directory at runtime) |
| Favorite GIF destination | `~/Desktop/entertainment/favorite_gifs` |
| PBF destination | `~/Desktop/entertainment/bookmarks/PBF` |
| Library database | `data/library.db` |

All four roots can be overridden with environment variables:

- `GIFAGENT_LIBRARY_DB`
- `GIFAGENT_ADAPTIVE_SOURCE_ROOT`
- `GIFAGENT_FAVORITE_GIF_DEST`
- `GIFAGENT_PBF_DEST`

### Behavior

- Favorite GIF rows in `library.db` are exported only when the stored `.gif`
  actually exists under the adaptive source root. Files are copied into the
  Favorite destination as a flat directory using their original basename.
  If a packaged database still contains an absolute path from an older
  checkout, the service safely relocates the suffix below `adaptive_test`
  into the configured adaptive source root.
- Every `.pbf` under the adaptive source root (recursive) is copied into the
  PBF destination as a flat directory using its original basename.
- Synchronization is copy-only: source and destination files are never
  deleted.
- Unchanged destinations are skipped (size + mtime fast path); changed
  sources are updated with `shutil.copy2` plus an atomic `os.replace`.
- Case-insensitive basename collisions are reported and never silently
  overwrite each other; unrelated files still sync.
- Missing sources and per-file copy errors are collected in a structured
  report and do not abort the rest of the run.
- The per-video PBF files stay in their adaptive output directories for
  pipeline manifests/recovery; the flat PBF directory is the synchronized copy.

### Startup and completion triggers

- On UI startup, one full reconciliation runs after database/schema
  initialization and before the task worker starts. A sync failure logs a
  warning and startup continues.
- After every successfully completed folder/job (serial legacy queue or
  task-engine job first transitioning to `succeeded`), a full incremental
  reconciliation is scheduled in the background. Runs are serialized and
  triggers are coalesced; sync failures never change a successful processing
  result. The legacy queue worker runs its own scheduler thread, so later
  folders continue while the reconciliation runs, and queue shutdown waits
  for the final requested run to finish cleanly. Direct one-folder
  `--dir` processing honors `--sync-on-success` the same way.

### One-time / manual sync

```bash
uv run python scripts/sync_desktop_exports.py
uv run python scripts/sync_desktop_exports.py --json
```

The CLI accepts `--library-db`, `--source-root`, `--favorite-dest`,
`--pbf-dest`, and `--json`. It exits nonzero only for top-level fatal
failures; per-file missing/conflict entries are printed in the report.

### Tests

```bash
uv run pytest -q tests/test_desktop_export_sync.py
```

All sync tests use temporary directories and temporary SQLite databases.

## Links

- GitHub: [https://github.com/qwer1234-cloud/GifAgent](https://github.com/qwer1234-cloud/GifAgent)
