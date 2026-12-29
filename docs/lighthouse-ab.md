# Lighthouse 窗口盲评

在工作台打开「实验室 → 打开 Lighthouse 窗口盲评」，输入本机原片的完整路径即可开始。新实验默认共用基础预算 24 点（范围 2 到 128）、每组额外预算 6 点（范围 1 到 128）。比较问题可以留空，Lighthouse 会使用通用描述寻找动作清晰、完整的精彩片段。要寻找特定动作时，可以填写简短英语，例如 `A person turns around and faces the camera`。会话会显示实际使用的查询和采样预算。也可以从项目根目录单独启动实验页面：

```powershell
.venv\Scripts\python.exe -m uvicorn app.quality_lab.lighthouse_app:app --host 127.0.0.1 --port 48631
```

浏览器访问 `http://127.0.0.1:48631/lighthouse-ab`。同一原片可以用不同描述创建多个实验。在“继续已有实验”中选择先前的会话，已投的票会保留。

## 比较方式

### 局部帧差补找短动作

`/local-motion-ab` 用来判断额外查看同样多的窗口时，局部帧差能否找到更多值得保留的短动作。准备脚本从指定目录顶层的 MP4 随机抽取 5 部，保存抽样名单和随机种子。两组共用 48 个基础定时点，以及按正式并集逻辑生成的时间补点和 Lighthouse 提案。实验只在这些点前后 8 秒以外选片。

每部原片等分成 6 段，每段每组最多补一个 4 秒窗口。A 从最大的可用时间空隙取点，B 以每秒 6 帧扫描灰度画面，比较全局和 8×8 分区帧差，优先选附近有短暂、持续局部变化的时刻，并抑制明显切镜。当 B 未检测到合适变化时采用 A 的窗口。完全相同的窗口免评，净差计零。[上游分区帧差实现](https://github.com/ztough926/video-understanding/blob/f2a37f9097efe67f2a948c25e5ba61f598a3ec76/scripts/extract_keyframes.py#L196-L245)

每对来自同一时间段，可以是两个不同的动作。左右随机，可仅留一侧、两侧都留或两侧都跳过。5 部评完后，页面汇总两种方法各自被保留的片段数和净差。这个实验衡量补点的位置质量。正式动作评分、收藏、已评价 GIF 和导出流程均独立于实验投票。

在项目根目录运行以下命令即可准备和启动独立实例。再次使用同一批次目录会恢复原有选片和投票。

```powershell
$batch = Join-Path $env:LOCALAPPDATA 'GifAgent/local-motion/batch-01'
.venv\Scripts\python.exe -m scripts.local_motion_ab --batch $batch --source-dir 'D:\Videos\trial'
$env:GIFAGENT_LIGHTHOUSE_CACHE = Join-Path $batch 'lab'
.venv\Scripts\python.exe -m uvicorn app.quality_lab.lighthouse_app:app --host 127.0.0.1 --port 48635
```

### 收藏相似度排名盲评

`/favorite-rank-ab` 打开已准备好的排名实验。每部原片分成 48 个等长区间，各取中点，
两组共用视觉评分、动作窗口和候选池。A 使用基础导出评分，同分时按开始时间排。
B 对候选和历史收藏各取 6 帧，用同一份 Qwen3-VL-Embedding-2B 权重生成归一化视频向量。
每个收藏来源只取最高余弦相似度，再取最近的三个不同来源的均值作为偏好分。
在每部视频内将基础分和偏好分转成百分位，同分取平均名次。B 按 70% 基础分加 30% 偏好分排序。

最多比较前 10 名。相同位置免投，其余位置按真实名次随机安排左右。每部完成后显示前三名胜数
和按名次加权的净优势。第 r 名的权重为 `1 / log2(1 + r)`，B 胜记正、A 胜记负，
平局、都不选和未移动记零，分母是实际比较深度内全部名次的权重之和。汇总时每部视频等权。
模型和实验样本在本地处理。[官方模型说明](https://huggingface.co/Qwen/Qwen3-VL-Embedding-2B)

### 窗口盲评

MoviePy 循环实验使用同一服务的 `/moviepy-ab` 页面。源码环境可运行 `uv sync --locked --group dev --group agent` 安装循环窗口测试依赖。
默认将每部原片等分成 48 段，取各段中点，一次生成双方共用的候选。A 保留原窗口。
B 保留整个原窗口，在两端各向外最多搜索 1 秒，以 8 fps 比较首尾画面。
搜索范围通过转场检测且首尾距离改善时才调整，总长度遵守项目的动作窗口上限。
两组边界相同的窗口计入“免投票”。其余窗口逐一随机安排左右位置，由评审判断动作完整性和循环衔接。

- **同动作对比**按原片时间段的交并比配对，最低 0.30，每侧候选最多使用一次。时间重叠仅作为同一动作的近似。未配对片段单独询问是否值得留。
- **同排名对比**逐项比较 A、B 各自排序后的第 N 名。两种模式分别投票，可能出现不同的左右排列。
- 页面播放来自原片的静音循环预览，可同步重播或打开前后各八秒的上下文。投票只能针对当前项。结果按实际方案统计胜出、平局、都不选和单侧去留。
- 实验私有 SQLite 与按需生成的播放缓存默认位于 `%LOCALAPPDATA%\GifAgent\lighthouse\cache`，可以通过 `GIFAGENT_LIGHTHOUSE_CACHE` 指定独立目录。同一会话的投票在重启后保留。“值得留”只是一张实验票。原片、正式候选库、偏好训练和导出任务均无需写入。替换原片后应创建新的实验。

## 两个方案

新建实验使用 `additive_v2`。两组共享相同的基础定时点。A 在采样间隙内补点，B 按 Lighthouse 的相关性分数选择提案中点。两组实际补点数始终相等。比如额外预算为 6，但 Lighthouse 只提供 2 个可用的新时间点，两组就各补 2 点。两组都补 0 点时，这次实验无法判断两种补点方式的优劣。页面展示实际采样点数，投票时随机安排左右位置。

继续旧会话时会按会话协议显示原方案：旧会话默认为 `replacement_v1`，即 B 的 Lighthouse 语义点会替换部分网格点；其摘要也沿用旧名称，避免把历史票误标成新方案。新会话不会改动旧投票。

旧版方案说明：

A 从配置的粗采样网格按时间均匀取点，预算是上限。短于采样间隔的片段使用中点。B 使用相同的有效点数，优先用 Lighthouse 的高相关、不重复区间的中点替换最多约一半网格点，其余点保持时间覆盖。只有一个采样点时，B 可使用一个语义点。超过 120 秒的原片以十秒重叠分块推理，时间戳映射回原片。两组重合的采样点只解码和评分一次，暗帧过滤可能使实际模型调用数少于采样数。

两组使用相同的项目视觉模型、提示词、分数门槛、时间合并、CV 动作边界和窗口规则。组内排序使用内容分数。为控制比较条件，实验跳过额外的动作 VLM 复核、子窗口补分和生产偏好重排。因此排名对应本次受控实验。两组均无合格候选也是有效结果。

## 模型环境

实验复用项目配置里的 Ollama 视觉模型。Lighthouse 独立环境使用 Python 3.11，与桌面依赖分开。以下是本机验证过的依赖组合：

```powershell
$labDir = Join-Path $env:LOCALAPPDATA 'GifAgent/lighthouse'
uv venv --python 3.11 (Join-Path $labDir 'env')
uv pip install --python (Join-Path $labDir 'env/Scripts/python.exe') torch==2.5.1 torchvision==0.20.1 torchaudio==2.5.1 numpy==1.23.5 'git+https://github.com/line/lighthouse.git@9b04316efe436d0cd4082e565e22b75f5f8bdb98'
```

将 CG-DETR 的 `clip_slowfast_cg_detr_qvhighlight.ckpt` 和 `SLOWFAST_8x8_R50.pkl` 放到该目录下的 `weights` 子目录。首次运行需要 OpenAI CLIP 的 ViT-B/32 权重。环境与两个权重路径分别可用 `LIGHTHOUSE_PYTHON`、`LIGHTHOUSE_CHECKPOINT`、`LIGHTHOUSE_SLOWFAST` 覆盖。视频处理使用 PATH 上的 ffmpeg 和 ffprobe。[Lighthouse 官方说明](https://github.com/line/lighthouse) · [CG-DETR 权重与 CC BY 4.0 署名](https://zenodo.org/records/13960580) · [SlowFast 权重](https://dl.fbaipublicfiles.com/pyslowfast/model_zoo/kinetics400/SLOWFAST_8x8_R50.pkl)

正式并集采样和窗口实验默认在 CPU 上运行官方预测器，每次重新计算提案。显式启用 CUDA 后，每个 120 秒分块编码后立即保存 CLIP 与 SlowFast 特征，中断后可从已有分块继续。同一原片更换查询时复用特征，同一查询再次运行时直接读取提案。缓存默认保存在 `%LOCALAPPDATA%\GifAgent\lighthouse\inference-cache`。设置 `GIFAGENT_LIGHTHOUSE_INFERENCE_CACHE` 可为一轮实验指定独立目录。原片、时长、权重、设备、推理代码和环境版本参与缓存标识。运行日志中的 `features_encoded`、`features_read`、`proposal_hit` 分别表示本次新编码的分块数、复用的分块数和是否直接读到完整提案。

要在一次批处理中使用独立 CUDA 环境，并在相邻任务间复用已加载的模型，可在启动该批处理的 PowerShell 中设置以下变量。显式选择 GPU 可能改变提案及最终选片，可使用已有基线逐片核验。本机已验证 CUDA 12.4 对应的 PyTorch 2.5.1、torchvision 0.20.1 和 torchaudio 2.5.1。[PyTorch 官方版本对应表](https://pytorch.org/get-started/previous-versions/#v251)

```powershell
$env:LIGHTHOUSE_PYTHON = Join-Path $env:LOCALAPPDATA 'GifAgent/lighthouse/env-cu124/Scripts/python.exe'
$env:LIGHTHOUSE_DEVICE = 'cuda'
$env:LIGHTHOUSE_RESIDENT_IDLE_S = '90'
```

`LIGHTHOUSE_RESIDENT_IDLE_S` 为 `0` 时每次冷请求结束便释放模型，这是默认值。设置为大于 `0` 且不超过 `300` 的秒数后，一个本地进程串行处理同环境的请求，空闲到期即退出。`model_reused` 和 `model_load_s` 记录本次是否复用了常驻模型和实际加载耗时。CUDA 模式把 CLIP 图像和 SlowFast 片段的批大小分别设为 16 和 4，同一用户的 Lighthouse 推理进程共用一个 CUDA 锁。
