# GifAgent 的 Agent 记忆

在当前源码工作台中可以直接比较同一原片的候选。LangChain 宿主另可选择记住最近使用的任务。两条路径都在本地运行，不需要新增模型、API 密钥或网络服务。既有偏好画像和提取任务的评分公式保持原样。

## 先看同片建议

1. 在“搜索”页点击 Search，选中一张动图，展开“Agent 记忆 · 同片建议”。
2. 点击“预览记忆排序”。初始选中“保留原前三名”，第 4 位开始按建议重排。取消勾选后重新预览，可以比较全部候选。
3. 点击建议缩略图，查看片段在原片中的位置、原名次、原分、建议调整、各特征影响方向和历史样本编号。清除预览只清除本次对照。切换搜索结果后重新选择原片。
4. 只有仍在待审且未收藏的同片候选参与预览。搜索结果用来定位原片，建议范围覆盖该片的待审列表，不沿用搜索页的文字和标签筛选。最多取原分最高的 256 张。相同分值沿用原顺序。

工作台通过 `GET /api/workbench/candidates/{candidate_id}/agent-memory?preserve_top3=true` 查询。[页面](../app/ui/components/agent_memory.py)会缓存展示用缩略图。[服务](../app/services/agent_memory/library.py)不改任务、反馈、候选状态、入库分、收藏、导出区间或发布画像。搜索页点击预览或审核页选择推荐时才需要同片建议。安装版需另行走[安全打包](safe-packaging.md)才能包含这些功能。

### 在审核页切换查看顺序

审核页默认按原片时间显示。选择「推荐优先」后，[工作台](../app/ui/review_order.py)只重排当前目录已有的待审列表，保留所有候选。

1. 有效原分从高到低排列，同分沿用原时间顺序。缺分项按时间放在后面。如果全部缺分就沿用完整的时间顺序。
2. 原分前三保持不动。至少有五张带分候选且整批不超过 256 张时，才尝试读取同片建议。只有待审 ID 集合、原分和前三保护都吻合，才对第四名以后的有分项使用有效调整量。目录混片、返回截断、历史不足或服务不可用时，按原分查看。界面会显示实际采用的方式。
3. 在同一批次内切换顺序不重复计算已有建议。评分后按当前列表前进，已评项从待审中移除。重新加载目录后可以取得新分数和建议。其他状态筛选按时间显示。

此处的原分来自入库时的 `candidate_gifs.final_score`。审核页只使用已有检索向量及可用的本地动作索引，不触发新模型推理。任务创建时的导出排序和导出序号保持不变。

### 怎么理解影响方向

- 原分来自 `candidate_gifs.final_score`。目录扫描导入且没有原分的候选保持原序，不填入虚构分数。
- 历史只读最近 4,096 条可用候选反馈。先排除撤销及被更正事件，然后按目标取最新一条。收藏需要仍有收藏链接，收藏附带的 Like 只计一次。中立提供对照，跳过、质量拒绝、已失效的收藏和原片身份不一致的记录不参与。备注不会成为模型指令。
- 同一原片摘要全部排除。受信宿主可提供 `groups` 把不同文件摘要映射到同一原片组，评估时强制按冻结分组排除。工作台没有这张映射表时，无法仅靠摘要识别重新编码的同源影片。
- [计算内核](../app/services/agent_memory/ranking.py)把收藏、喜欢、中立、不喜欢分别赋值 2、1、0、−1。在每部原片内减去均值，比较相对差异。各片总权重相同，单项至少需要三部在评分和特征上都有差异的其他原片。文本只使用与当前文本指纹及模型匹配的 768 维 `clip` 检索向量，兼容未引入指纹时的旧版向量。不会拿 `preference` 捕获证据补缺。
- 每项使用岭回归，正则化常数 10。可用项按文本 30%、运动 50%、剪辑 20% 归一化加权。加权倾向之和为 r，建议调整为 `0.06 × tanh(r / 0.35)`。单张调整受限于 ±0.06。固定前三时，前三仍可查看倾向，位置不变。
- 历史依据按对当前建议的贡献绝对值取最多三条，来自不同原片组。方向同时取决于相对评分与特征，因此曾喜欢的片段也可能让当前候选下调。倾向值不是概率。没有合适历史或有效特征时原分不变。

### 启用动图特征

未建立索引时可用文本向量预览。需要运动和剪辑倾向时，在仓库根目录选择目标资料库单独建索引。命令会读取本地文件，在库文件旁新建或更新独立缓存。

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m scripts.agent_memory index --library .\data\library.db --workers 3
```

命令只读打开指定资料库。先核对工作目录与资料库路径，源码、实验目录和已安装程序可能各有一份。索引器按批保存，重新执行可复用已完成条目。它依据真实帧时长在时间轴上取 24 个位置，计算 [14 项运动和 8 项剪辑特征](../app/services/agent_memory/dynamics.py)。光流描述画面变化，可能受运镜干扰。

新建索引后重新预览即可。文件变动或缓存损坏时，预览会显示降级原因。静态图、帧时长不可用、超过 64 MiB、1,200 帧或单帧 800 万像素的动图不计入运动特征。快速复用检查路径、文件身份、大小和修改时间。若替换了文件但保留了这些属性，加 `--refresh` 强制重新解码。动态缓存没有评分，关闭预览即可停止使用。

## Agent 宿主接入

原来的四个工具默认不写任务记忆。安装原有 agent 依赖组后，向 [build_task_tools](../app/agent/task_tools.py) 提供一个独立的 [AgentMemory](../app/agent/memory.py) 文件。在已有的受信连接工厂与上下文提供器上即可启用。

```python
from pathlib import Path
from app.agent import AgentMemory
from app.agent.task_tools import build_task_tools

memory = AgentMemory(Path("data/agent-bookmarks.sqlite3"), ttl_days=30)
tools = {t.name: t for t in build_task_tools(connection_factory, context_provider, memory=memory)}
recent = tools["recall_jobs"].invoke({"limit": 1})
if recent["status"] == "ok" and recent["data"]["jobs"]:
    job = recent["data"]["jobs"][0]
    status = tools["get_job_status"].invoke({"job_id": job["job_id"]})
```

| 操作 | 用户可以观察到的结果 |
| --- | --- |
| 在可写上下文里成功调用 `start_collection`、`get_job_status`、`get_job_results` | 更新最近任务。失败调用、只读访问和独立截取不创建书签。记忆文件写入失败只附加 `memory_warning`，已提交操作仍按实际状态返回 |
| `recall_jobs` | 可指定 `scope_id`，默认 5 条，最多 20 条。只显示当前命名空间、有效范围、操作编号均匹配的任务。状态重新读取，结果分页还需要任务时间戳、完整性和结果快照仍匹配。过期页返回空的 `last_page` |
| `forget_job` | 参数为 `job_id`，需要匹配的可写上下文。重复遗忘返回 `forgotten=false`。不取消任务、不删除成品或评分。以后主动在可写上下文使用该任务会重新记录 |
| `recall_preferences` | 只在宿主提供候选授权回调时注册。传入 `candidate_id`，可选 `limit` 和 `preserve_top3`。查询对象及依据都受宿主授权限制。工具不返回媒体路径或文字备注 |

任务记忆文件保留每个命名空间最近 50 个任务引用。默认最后一次成功写入后 30 天失效，过期后查询不可见，下次写入时清理。仅保存命名空间、任务与操作编号、时间以及翻页提示。底层是普通本地 SQLite，请使用受信用户目录。命名空间必须对应可信的用户边界。两个会话若共享同一个命名空间和权限范围，会看到同一组最近任务。

偏好记忆由原反馈记录直接推导，不复制个人笔记或历史标签。需要给 Agent 使用时，宿主应按每次请求提供一份当前授权。下面的 `lookup_grant` 是宿主自己的访问控制查询。任务范围不会自动授予整座资料库的访问权限。

```python
from app.agent import AgentMemory, PreferenceGrant

def grant_for(access):
    grant = lookup_grant(access.namespace, access.allowed_scope_ids)
    if grant is None:
        return None
    return PreferenceGrant(
        connect=grant.open_readonly_library,
        namespace=access.namespace,
        scope_id=grant.scope_id,
        candidate_ids=frozenset(grant.candidate_ids),
    )

memory = AgentMemory(Path("data/agent-bookmarks.sqlite3"), preferences=grant_for)
tools = {t.name: t for t in build_task_tools(connection_factory, context_provider, memory=memory)}
```

授权函数必须由宿主提供。每次调用返回新连接，读取结束后由工具关闭。模型无法通过参数指定命名空间、请求键、连接、资料库路径或候选允许清单。通过 HTTP 或早期工具创建且没有可信提交绑定的任务保持不可见。

## 如何验证

`python -m scripts.verify check memory` 使用临时任务库、合成反馈和小型动画验证任务找回、撤权、遗忘、行为排序及特征缓存。`python -m scripts.verify ui` 在浏览器检查保留前三与允许重排两种情况，并在 `ui/state.json` 核对原分和候选状态。两项检查验证功能和读写边界，无法说明新影片的收藏命中率。
