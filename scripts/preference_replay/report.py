"""Compact Chinese report backed by the exported anonymous orders and counterexamples."""
from __future__ import annotations

from .replay import CHANNELS, Row


LABELS = {"chronological": "时间线", "score": "原分", "text": "文本", "motion": "动作",
          "edit": "剪辑", "memory": "完整组合"}


def _pair(entry: Row, field: str) -> str:
    f, l = entry["favorite"][field], entry["like"][field]
    return f"{f:+} / {l:+}" if field == "net" else f"{f} / {l}"


def _moves(entry: Row) -> str:
    return f"{entry['in']} 进 {entry['out']} 出（{entry['net']:+}）"


def _range(values: list[int]) -> str:
    return f"{values[0]:+} 至 {values[1]:+}"


def _position(summary: Row) -> str:
    rank = summary["mean_rank"]
    return "无可比片" if rank is None else f"{rank:.2f}"


def render(summary: Row, changes: list[Row], withdrawal: Row, *, demo: bool) -> str:
    arms = summary["arms"]
    kind = "合成示例，不能解释个人偏好" if demo else "历史优化集，已经多次分析"
    top = arms["memory"]["budgets"]["top10"]
    versus_text = summary["memory_vs_text"]["top10"]
    lines = [
        "# 同一批候选里，记忆能多找到哪些喜欢的片段", "",
        f"**{kind}。** 共 {summary['films']} 部影片、{summary['groups']} 个规范来源、"
        f"{summary['clips']} 张已评分候选。收藏与普通喜欢不重复计数。", "",
        f"每片前十张中，完整组合相对原分的收藏 {_moves(top['favorite'])}，"
        f"普通喜欢 {_moves(top['like'])}。相对纯文本，收藏 {_moves(versus_text['favorite'])}，"
        f"普通喜欢 {_moves(versus_text['like'])}。", "",
        "## 先看多少张", "",
        "斜线两侧分别是收藏张数和普通喜欢张数，每片不足预算时按实计数。"
        "四种记忆方案锁定原分前三，首位和前三的指标由此固定。", "",
        "| 方案 | 首位 | 前三 | 前十 | 前十含收藏的影片 | 首个正向平均名次 | 首个收藏平均名次 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for arm, title in LABELS.items():
        b = arms[arm]["budgets"]
        first = arms[arm]["first"]
        counts = " | ".join(_pair(b[k], "clips") for k in ("top1", "top3", "top10"))
        lines.append(f"| {title} | {counts} | {b['top10']['favorite']['films']} | "
                     f"{_position(first['positive'])} | {_position(first['favorite'])} |")
    first = arms["score"]["first"]
    lines += [
        "", f"正向含喜欢或收藏，首次命中仅统计至少有一张的 {first['positive']['films']} 部影片。"
        f"首个收藏只统计有收藏的 {first['favorite']['films']} 部。", "",
        "## 每片前十的进出与撤回", "",
        "所有进出都以原分前十为对照。每次从历史及评价对象同时移除一个规范来源，"
        "范围给出各次重新计算后相对剩余影片原分的净增。", "",
        "| 方案 | 收藏 | 普通喜欢 | 移除一组后收藏 | 移除一组后普通喜欢 | 无有效倾向的影片 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for arm in CHANNELS:
        b = arms[arm]["budgets"]["top10"]
        limits = withdrawal["net_ranges"]["joint"][arm]["top10"]
        lines.append(f"| {LABELS[arm]} | {_moves(b['favorite'])} | {_moves(b['like'])} | "
                     f"{_range(limits['favorite'])} | {_range(limits['like'])} | "
                     f"{arms[arm]['evidence']['no_signal_films']} |")
    missing = summary["missing"]
    spread = arms["memory"]["top10_source_sensitivity"]["paired_95"]
    lines += [
        "", "另按规范来源配对重采样 10,000 次，保留同源影片和原有预测。完整组合前十相对原分的"
        f"收藏净增中央 95% 范围为 {_range(spread['favorite'])} 张，普通喜欢为 {_range(spread['like'])} 张。"
        "它描述本批次来源构成变化的影响，未重新训练，不能当作新影片的预测区间。",
        "", f"没有原分 {missing['score']} 张，缺文本向量 {missing['text']} 张，"
        f"缺动作与剪辑缓存 {missing['motion_and_edit']} 张。即使候选本身特征齐备，"
        "可用历史过少或特征都相同时也可能无法调整。", "",
        "### 完整组合挤出哪些原前十收藏", "",
        "影片与候选均为本次匿名编号，候选从时间线第 1 张起计。", "",
    ]
    lost = [c for c in changes if c["arm"] == "memory" and c["label"] == "favorite"
            and c["score_rank"] <= 10 < c["new_rank"]]
    for c in lost:
        lines.append(f"- 影片 {c['film']} 的时间线第 {c['clip']+1} 张从第 {c['score_rank']} 名退到第 {c['new_rank']} 名。")
    if not lost:
        lines.append("本次未出现原前十收藏退出。")
    lines += [
        "", "## 给每部片 60 秒，或逐席固定片长", "",
        "60 秒只取能从头连续播完的前缀。逐席等长对照先固定原分或该记忆方案的每一席时长，"
        "再分别按原分和记忆顺序从同片等长候选中选取。表中净增仍按收藏 / 普通喜欢排列。", "",
        "| 方案 | 60 秒张数 | 60 秒净增 | 前十固定原分时长 | 前十固定方案时长 | 60 秒固定原分时长 | 60 秒固定方案时长 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in CHANNELS:
        timed = arms[arm]["budgets"]["seconds60"]
        fixed = arms[arm]["fixed_duration"]
        checks = " | ".join(_pair(fixed[t][b], "net") for b in ("top10", "seconds60") for t in ("score", arm))
        lines.append(f"| {LABELS[arm]} | {timed['seats']} | {_pair(timed,'net')} | {checks} |")
    lines += [
        "", "## 如何使用证据", "",
        "完整组合的文本、动作、剪辑相对权重为 30%、50%、20%，只在可用通道上归一。"
        "单通道方案对可用的该通道给足全部权重，未使用的通道不分摊。", "",
        "历史只纳入目标同源组首次反馈之前已经结束的其他来源，计入收藏、撤销和更正。"
        f"共复算 {withdrawal['refits']} 个目标与历史来源的配对，使用同一批影片，不能增加独立样本数。"
        "原分是已保存的 final_score，可能包含旧画像。上述秒数按每张播放一次计算。"
        "本次没有新片盲评，不能证明泛化、实际节时或未导出片段召回，不能据此自动调整默认排序。", "",
        "[摘要与来源敏感性](summary.json) · [匿名全序](orders.json) · [逐项进出](movements.json) · "
        "[逐组撤回](withdrawals.json) · [重算的名次](refits.json) · [摘要校验](manifest.json)", "",
    ]
    return "\n".join(lines)
