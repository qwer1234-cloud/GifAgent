# 离线核对收藏与反馈

用于核对收藏记录、候选记录和反馈历史。只返回汇总数字，不打印原始 ID、素材路径、字幕或备注，不打开素材，不启动程序或模型，不迁移和修复数据库。

在源码根目录运行，显式指定已关闭的本地素材库或可信的一致副本。请勿在程序运行时检查，也不要删除 WAL、SHM 或回滚日志来绕过保护。只拷走主库时，工具无法发现原处遗漏的提交。

```powershell
.venv\Scripts\python.exe -B -m scripts.inspect_review_history --db "D:\offline-copy\library.db" --json
```

去掉 `--json` 可查看文本报告。脚本复用任务诊断的只读文件保护。发现旁文件、写入占用、关键表或字段缺失、无法安全读取的结构时返回 `blocked`。缺少备注、原片摘要等相邻事件检查条件时返回 `partial`，对应的 `adjacent_hints` 为 `null`，含义是未知。只有 `complete` 返回退出码 0，其他情况返回 2。

## 旧库迁移风险

旧反馈表同时缺少 `event_kind` 和 `supersedes_event_id`，且具备迁移复制所需的列时，会额外返回 `migration.layout=legacy`。报告为 `partial`，退出码 2。工具仍核对现存收藏和候选路径，无法还原的更正、最新收藏及相邻事件分析保持 `null`。只出现一个更正字段或缺少迁移必需列时返回 `blocked`。

- `event_rows` 是全部历史事件数。`candidate_events` 只计候选反馈，包含已撤销事件，媒体反馈不参与候选引用核对。
- `missing_candidate_events` 是找不到对应候选的历史事件数。`missing_candidates` 是这些事件涉及的不同非空候选 ID 数。已撤销的缺失引用也会参与迁移核验，单列为 `undone_missing_candidate_events`。旧表没有 `undone_at` 时该项为 `null`。
- `null_candidate_ids`、`null_event_ids`、`null_favorite_ids` 分别统计三张表中主键为 SQL NULL 的行。逐项检查候选是否存在，空主键不会遮蔽其他缺失引用。以上数字可能重叠。

发现缺失候选引用时，升级前应保留一致副本，核对原始数据。数字全为零也无法保证整库迁移成功。工具不执行迁移，不会删除或补造历史记录。

## 收藏与新版反馈

- `complete` 表示检查执行完毕，仍需核对各项计数。命令行参数错误时退出码为 2，标准输出可能没有 JSON。
- `candidate_references` 核对全部候选反馈对候选记录的引用，包含被更正和已撤销的记录。三个字段 `missing_candidate_events`、`missing_candidates`、`undone_missing_candidate_events` 与旧库 `migration` 统计口径相同。这些计数与收藏行检查独立。即使没有任何收藏，仍可能存在找不到候选的评分。
- `favorites.rows` 为现存收藏行数。其余四项按行互斥，分别表示找不到候选、双方绝对路径文字一致、不同或无法比较。Windows 路径忽略大小写并统一分隔符。相对路径和空路径归为未知。未检查文件是否存在、内容或链接指向。
- `latest_favorite_without_row` 按候选 ID 计数。剔除已撤销或被取代的事件，按应用的 `created_at, event_id` 顺序取该候选最新一条有效反馈。只统计最终仍为 `favorite` 且缺收藏行的情况，区分直接反馈和更正。后续的跳过、中立等也会替代旧评分。新版界面收藏可以只产生一条 `like`。
- `adjacent_hints.adjacent` 按相邻事件对计数。要求连续两行来自同一候选和同一非空原片摘要，均为普通反馈，先有无备注的 `favorite`，后有备注为 `favorite` 的 `like`。能从当前收藏 ID 证明已关联到其中一条事件的记录会排除。新版共享收藏的更正保留原收藏 ID，更正本身不参与普通反馈配对。
- `one_undone` 是上述事件对中仅一侧已撤销的数量。依次归入已被更正取代、有更晚有效反馈、原收藏事件仍为最新但缺少收藏行、其他四类。第三类与上方按候选统计的结果可能重叠。

**相邻和备注只提供线索。** 独立操作也可能符合此模式，交错写入还可能使旧式双事件漏计。不能据此认定两条记录属于同一次操作、批量撤销或补写。各组计数不能相加，也不能用于估算训练样本数。
