# Lighthouse 首次采样耗时诊断

想知道一条新片的时间花在哪里，先区分 **FFmpeg 分块转码、模型计算和最终取图**。本工具在独立进程里调用现有的发现与粗采样阶段，逐片记录第一次和后续运行。正常桌面任务没有新增计时或文件。

## 先用合成片检查

在仓库根目录的 PowerShell 中运行。使用已安装项目依赖的 Python、FFmpeg 与 ffprobe，需要 FFmpeg 支持 `libx264`。报告名每次生成一个新值，已有文件不会被覆盖。

```powershell
$py = '.\.venv\Scripts\python.exe'
$env:PYTHONUTF8 = '1'
New-Item -ItemType Directory -Path .\scratch -Force | Out-Null
$report = Join-Path .\scratch ("lighthouse-" + [guid]::NewGuid().ToString('N') + ".json")
& $py -B -m scripts.lighthouse_timing synthetic --seconds 12 132 232 --runs 2 --output $report
Get-Content -Raw -Encoding utf8 -LiteralPath $report | ConvertFrom-Json | Select-Object -ExpandProperty summary
```

`synthetic` 生成 160×90、4 fps 的测试图视频。FFmpeg 分块和取帧都实际执行，预测器只依据转码后文件的字节生成固定提案。**真实模型加载、特征编码和查询耗时在 JSON 中留空**。终端中标有 `CPU synthetic` 的三列对应模型替身，不能据此估算真实模型速度。

| 参数 | 含义 |
|---|---|
| `--seconds` | 每条合成片的秒数，默认 12 和 232。232 秒会走 3 块，分别从 0、110、220 秒开始。 |
| `--runs` | 默认 2。先顺序处理所有片的第 1 轮，再按相同顺序复跑。只跑 1 轮时，复跑汇总为空。 |
| `--retries` | 每片每轮允许的额外尝试次数，默认 0。失败时在新的临时目录重新执行发现与采样，保留之前的失败计时。 |
| `--sample-interval`、`--frame-workers` | 默认网格间隔 7 秒、取图并发 6。使用正式并集选点和默认查询，亮度门槛 10。诊断使用独立设置，不依赖桌面配置。 |
| `--output` | 指定已存在目录里的新 JSON 文件，拒绝已有文件和符号链接目标。 |

用 `& $py -m scripts.verify check lighthouse-timing` 可以核对隔离测试、分块边界、失败重试和计时加总。它只使用合成素材和模型替身。

## 怎样读报告

每片按输入顺序标为 `V01`、`V02` 等。终端先列片长、轮次、累计耗时、重试和状态，再按秒列出首跑与复跑的总计、最长片及去掉最长片后的结果。`-` 表示缺测，`0.000` 可能对应不足半毫秒的实测值。JSON 中耗时均为整数纳秒，`duration_s`、`start_s`、`length_s` 为视频时间，单位秒。

| 终端列与 JSON 字段 | 计量边界 |
|---|---|
| `total`、`elapsed_ns` | 发现和采样在父进程中的实际用时，包含失败尝试。 |
| `probe`、`stage_ns.discover` | 当前 [发现阶段](../app/pipeline/stages/discover.py) 的 ffprobe、元数据和清单。 |
| `start`、`sample_ns.worker_startup` | 从父进程开始调用子进程到子进程准备调用原 worker，包括启动、解释器、导入和诊断准备。 |
| `load`、`sample_ns.load` | 原 CPU 模型加载函数，包含其内部导入和权重初始化。合成组另记 `stub_load`。 |
| `ffmpeg`、`sample_ns.ffmpeg` | 各次切块转码的外部进程用时之和。原逻辑每块最多 120 秒，相邻块重叠 10 秒。 |
| `encode`、`predict` | 各块的 `encode_video` 与 `predict` 调用，合成组另记 `stub_encode`、`stub_predict`。单块明细在 `attempts[].chunks`。 |
| `merge` | [正式规划函数](../app/services/lighthouse.py) 建立基础网格、补点、筛选提案并返回两组时间点。 |
| `extract` | 复用 [采样清单](../app/pipeline/stages/sample.py) 的 `timings.totals_ms.extract`。并发取图统计整段实际等待时间，避免重复相加。 |
| `other` | `worker_other` 包含分块调度、清理、序列化、退出等待等残差。`sample_other` 包含读写清单、时间点并集、亮度过滤等剩余耗时。超时或没有完整子进程记录时，已等待时间计入 `worker_other`，没有观测到的细分留空。 |

同一轮次中，父进程会复用。每次需要推理时均新建 CPU 子进程、重新加载模型和编码，没有共享 CUDA 特征、提案缓存或常驻模型。首跑表示本批输入第一次进入工具，操作系统文件缓存和后台负载没有被重置。模型调用及启动时间包含诊断环境的开销。

### 按层对账

取 `runs[]` 中的一片一轮，从 `attempts[]` 查看每次尝试。每个等式只在本层求和，忽略 `null`。

1. 每次尝试的 `elapsed_ns` 等于 `stage_ns.discover + stage_ns.sample`。排队、视觉评分、细采样、合成、排序、逐段编码和发布没有执行，字段留空。
2. `stage_ns.sample` 等于 `sample_ns` 下各实际观测项之和。分块明细已经计入对应分项，不再与总计相加。
3. `summary.all.all.elapsed_ns` 等于所有成功尝试和失败尝试耗时之和。`retry_attempts_ns` 是其中首试以后各次尝试的用时，可能与失败时间重合。
4. `batch_wall_ns` 等于上述全部尝试耗时加 `batch_other_ns`。后者包括首次导入业务模块、创建和清理尝试目录、读回证据与核对输出等。生成合成视频、准备本地权重副本和写最终报告在批次计时外。

`summary.first` 和 `summary.repeat` 分开统计。各自包含 `all`、`longest`、`without_longest`。最长片按探测到的原片时长选，发生并列时取输入顺序第一条。去长片会移除该片全部轮次及重试。当某片没有有效时长或同片时长发生变化，最长片分组留空。单片批次没有可用的去长片结果。

### 失败和输出核对

- 开始测量前请确认输入文件存在。测量已经开始后，如果原片在两个轮次之间移走，工具保留已经完成的结果，将本次尝试记为 `discover` 失败，按指定次数重试。上一轮的采样结果不会代替本轮结果。
- `sampled` 表示取得有效帧。`too_short` 表示片长不足 2 秒，原流程不调用 Lighthouse，`all_dark` 表示画面均被亮度过滤，`no_points` 表示没有可用时间点。不能用这些空结果判断推理效率。计划点既没有保留也没有被判为暗帧时，诊断记为 `incomplete_frames` 并按失败处理。
- `matches_first` 对比同片第 1 轮成功结果和后续轮次的提案、两组时间点、保留时间点、JPEG 字节与暗帧数。没有可比较图像或未运行预测时，相关项为 `null`。核对依据只在内存保留。`fallback` 与 `fallback_count` 为 `null`，本工具没有执行发布回退。
- 退出码 0 表示已有运行检查通过，恢复成功的失败尝试仍保留。退出码 1 表示至少一轮最终失败或复跑输出有差异。退出码 2 表示参数、前置条件、报告写入或计时对账错误。只跑一轮时没有复跑等价性证据。
- 这份报告不能确认排序、成品、发布、入库或审核可见性，也不衡量任务排队。优化方案仍需逐片核对这些环节。遇到任一未解释差异就停止等质量提速判断。

## 另行选择本机 CPU 实测

`measure` 与 `synthetic` 是独立入口。仅在已经获准使用本机原片和模型时运行。使用 `& $py -B -m scripts.lighthouse_timing measure --help` 查看参数。

必须逐条用 `--video` 指定本地视频，并显式提供 `--python` 对应的 Lighthouse Python、`--checkpoint` 对应的 CG-DETR 权重、`--slowfast` 对应的 SlowFast 权重、`--clip-weights` 对应的 ViT-B/32 权重和一个新的 `--output` 文件名。每条原片传一次，重复次数用 `--runs` 指定。这里只支持 CPU，在 CUDA、auto 或离线回归环境里会拒绝本机模型模式。

诊断不扫描媒体目录或资料库，不自动安装依赖。CLIP 文件复制到本批私有临时主目录，子进程的 Python 审计钩子拒绝常规网络访问和下载。此钩子只覆盖 Python 可审计事件，请使用已准备好的受信任本地解释器、权重和自包含视频。退出后清理临时视频、切块、采样清单和图像。最终报告保留匿名序号、片长、分块范围、时长、计数和一致性判定，不包含原始路径、查询内容、画面或权重名称。

[诊断入口](../scripts/lighthouse_timing.py) · [独立计时进程](../scripts/_lighthouse_timing_worker.py) · [隔离测试](../tests/test_lighthouse_timing.py) · [原有 Lighthouse 说明](lighthouse-ab.md)
