"""Explicit read-only comparison of one film on the search tab."""
from __future__ import annotations

from collections.abc import Callable
from html import escape
from typing import Any
from urllib.parse import quote

import gradio as gr
import httpx
from PIL import Image

from app.ui.api_client import API_BASE
from app.ui.preview_paths import candidate_thumbnail

_LABEL = {"text": "文本", "motion": "运动", "edit": "剪辑"}
_RATING = {"like": "喜欢", "dislike": "不喜欢", "favorite": "收藏", "neutral": "中立"}
_HINT = "先在搜索结果中选择一张动图，再预览这部原片的待审候选。"
_Row = dict[str, Any]
_Gallery = list[tuple[str | Image.Image, str]]
_View = tuple[str, _Gallery, list[_Row], str]


def _summary(memory: _Row) -> str:
    items = memory["suggestions"]
    if not items:
        return "这部原片没有待审候选。已评分和收藏的片段不会加入建议。"
    count = sum(bool(s["channels"]) for s in items)
    moved = sum(i != s["original_rank"] for i, s in enumerate(items, 1))
    notes = [
        f'本片待审 {len(items)} 张 · 可比较 {count} 张 · 位次变化 {moved} 张',
        f'历史反馈 {memory["history_size"]} 条',
    ]
    if memory["preserved"]:
        notes.append("已保留原前三名")
    if not count:
        notes.append("保留原序。需要有效原分、本片可区分的特征，以及至少三部有评分差异的其他原片。")
    else:
        notes.append("参与比较的历史原片数按特征统计，" + "，".join(
            f"{label} {memory['channel_films'].get(key, 0)} 部" for key, label in _LABEL.items()))
    if memory["motion_cache"] != "ready":
        notes.append({"absent": "未建立动作索引，可用文本时仅比较文本。",
                      "partial": "部分动图缺少有效动作索引，按可用特征比较。",
                      "unavailable": "动作索引暂不可用。请检查索引文件。"}.get(memory["motion_cache"], ""))
    if memory["truncated"]:
        notes.append("只展示原分最高的 256 张。")
    if memory["history_limited"]:
        notes.append("只使用最近 4096 条有效历史反馈。")
    return "  \n".join(notes)


def _detail(item: _Row) -> str:
    names = "、".join(_LABEL[k] for k in item["channels"])
    score = item["score"]
    original = "缺少原分" if score is None else f"原分 {score:.3f}"
    state = "固定原位，未应用" if item["locked"] else "建议"
    heading = (f"第 {item['rank']} 名 · 原第 {item['original_rank']} 名 · {original}"
               f" · {state} · 记忆调整 {item['delta']:+.3f}")
    evidence = []
    for e in item["evidence"]:
        sign = "上调" if e["influence"] > 0 else "下调"
        cid = e["candidate_id"]
        evidence.append(f'<span title="{escape(cid)}" style="display:inline-block;margin:4px 15px 0 0">'
                        f'{_RATING[e["rating"]]} · {sign} <code>{escape(cid[-10:])}</code></span>')
    signals = "，".join(f"{_LABEL[k]} {v:+.3f}" for k, v in item["signals"].items())
    if signals:
        signals = f"各项倾向（正数向前，负数向后）　{signals}"
    explanation = "影响较大的历史样本（编号末十位）" if evidence else "暂无足够的跨片依据"
    return (f'<div style="padding:10px 0;line-height:1.75"><strong>{heading}</strong>'
            f'<div>{escape(item["candidate_id"])} · {names or "无可用特征"}</div>'
            f'<div>{signals}</div><div>{explanation}</div>{"".join(evidence)}</div>')


def fetch(anchor: str, preserve: bool) -> _View:
    if not anchor:
        return _HINT, [], [], ""
    try:
        response = httpx.get(
            f"{API_BASE}/api/workbench/candidates/{quote(anchor, safe='')}/agent-memory",
            params={"preserve_top3": preserve}, timeout=30,
        )
        response.raise_for_status()
        data = response.json()
        memory = data["memory"]
        rows = []
        gallery = []
        for rank, entry in enumerate(memory["suggestions"], 1):
            cid = entry["candidate_id"]
            media = data["media"][cid]
            rows.append({**entry, **media, "rank": rank, "locked": rank <= memory["preserved"]})
            thumb = candidate_thumbnail(cid, media["preview_path"] or "", "data/thumbs/candidates")
            caption = f"#{rank} · 原第 {entry['original_rank']} 名 · {media['start_sec']:.1f} 秒"
            gallery.append((thumb or Image.new("RGB", (160, 100), "#454954"), caption))
        return (_summary(memory), gallery, rows,
                _detail(rows[0]) if rows else "")
    except (httpx.HTTPError, KeyError, TypeError, ValueError, OSError):
        return "暂时无法读取偏好记忆。请刷新搜索结果后重试。", [], [], ""


def build_memory_panel(
    gallery: gr.Gallery, results: gr.State, timeline: gr.HTML,
    show_timeline: Callable[[str, float, float], str],
) -> None:
    anchor = gr.State("")
    suggestions = gr.State([])
    with gr.Accordion("Agent 记忆 · 同片建议", open=False):
        gr.Markdown("比较所选原片的待审片段。点击建议可查看依据和时间线。预览不会改评分或导出结果。")
        with gr.Row():
            preserve = gr.Checkbox(label="保留原前三名", value=True)
            run = gr.Button("预览记忆排序", variant="primary")
            clear = gr.Button("清除预览")
        summary = gr.Markdown(_HINT)
        cards = gr.Gallery(label="同片待审", columns=4, height=260,
                           allow_preview=False, object_fit="contain", elem_classes=["ga-memory-gallery"])
        detail = gr.HTML()

    outputs = [summary, cards, suggestions, detail]

    def reset() -> _View:
        return _HINT, [], [], ""

    def select(evt: gr.SelectData, items: list[_Row]) -> tuple[str, str, _Gallery, list[_Row], str]:
        if not isinstance(evt.index, int) or not 0 <= evt.index < len(items):
            return "", *reset()
        selected = items[evt.index]
        return (selected["candidate_id"], f"已选择原片 {selected['start_sec']:.1f} 秒处的片段。",
                [], [], "")

    def inspect(evt: gr.SelectData, items: list[_Row]) -> tuple[str, str]:
        if not isinstance(evt.index, int) or not 0 <= evt.index < len(items):
            return "请重新预览。", ""
        item = items[evt.index]
        return _detail(item), show_timeline(item["candidate_id"], max(0, item["start_sec"] - 10),
                                            item["end_sec"] + 10)

    # A slow preview must not paint its previous candidate over a newer selection.
    queue = "agent-memory-comparison"
    gallery.select(select, inputs=[results], outputs=[anchor, *outputs], concurrency_id=queue)
    results.change(lambda: ("", *reset()), outputs=[anchor, *outputs], concurrency_id=queue)
    run.click(fetch, inputs=[anchor, preserve], outputs=outputs, concurrency_id=queue, concurrency_limit=1)
    preserve.input(reset, outputs=outputs, concurrency_id=queue)
    clear.click(reset, outputs=outputs, concurrency_id=queue)
    cards.select(inspect, inputs=[suggestions], outputs=[detail, timeline], concurrency_id=queue)
