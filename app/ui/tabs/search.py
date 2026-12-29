"""Search tab -- semantic and filtered search across candidates.

``build_search_tab()`` should be called from inside a ``gr.Blocks`` context
(usually within ``with gr.Tab("搜索"):``).

When a result is selected from the gallery the source-video timeline is
fetched and displayed below with an interactive SVG timeline, GIF preview,
and PotPlayer double-click handler.
"""

from __future__ import annotations

from base64 import b64encode
from pathlib import Path
from typing import Any

import gradio as gr
import httpx
from PIL import Image

from app.ui.api_client import API_BASE
from app.ui.components.agent_memory import build_memory_panel
from app.ui.components.timeline import TIMELINE_JS, build_timeline_html
from app.ui.preview_paths import candidate_thumbnail, preview_path

_PAGE_SIZE = 24
_SearchInputs = tuple[str, str, str, float, float, str, str, str]
_SearchResult = tuple[list[tuple[str | Image.Image, str]], str, dict[str, Any], int, list[dict[str, Any]]]


def _timeline(candidate_id: str, start_sec: float, end_sec: float) -> str:
    """Use the selected candidate, even when its original is not registered."""
    try:
        resp = httpx.get(
            f"{API_BASE}/api/workbench/candidates/{candidate_id}/timeline",
            params={"start_sec": start_sec, "end_sec": end_sec, "max_thumbnails": 60},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        return f"<div style='color:#888;'>Timeline unavailable: {exc}</div>"

    scenes = data.get("scenes", [])
    candidates = data.get("candidates", [])
    generated = data.get("generated_gifs", [])

    for span in scenes + candidates + generated:
        thumbnail = candidate_thumbnail(span["span_id"], span.get("thumbnail_path") or "",
                                        "data/thumbs/candidates")
        span["thumbnail_path"] = None
        if thumbnail:
            try:
                data_url = b64encode(Path(thumbnail).read_bytes()).decode("ascii")
                span["thumbnail_path"] = "data:image/jpeg;base64," + data_url
            except OSError:
                pass

    return build_timeline_html(
        video_id=data["video_id"],
        standalone=False,
        start_sec=data.get("start_sec", start_sec),
        end_sec=data.get("end_sec", end_sec),
        scenes=scenes,
        candidates=candidates,
        generated_gifs=generated,
    )


def _search(
    query_text: str,
    tags: str,
    folder: str,
    min_duration: float,
    max_duration: float,
    status_filter: str,
    created_after: str,
    created_before: str,
    page: int,
) -> _SearchResult:
    """Call POST /api/workbench/search and return gallery items + metadata."""
    params: dict[str, str | int | float] = {
        "query_text": query_text,
        "tags": tags,
        "folder": folder,
        "statuses": status_filter,
        "limit": _PAGE_SIZE,
        "offset": (page - 1) * _PAGE_SIZE,
    }
    if min_duration > 0:
        params["min_duration"] = min_duration
    if max_duration > 0:
        params["max_duration"] = max_duration
    if created_after:
        params["created_after"] = created_after
    if created_before:
        params["created_before"] = created_before

    try:
        resp = httpx.post(
            f"{API_BASE}/api/workbench/search",
            params=params,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        return [], f"Search failed: {exc}", gr.update(value=1, visible=False), 0, []

    items = data.get("items", [])
    total = data.get("total", 0)
    degraded = data.get("degraded", False)
    diagnosis = data.get("diagnosis", "")

    # Build gallery items (path, label)
    gallery_items: list[tuple[str | Image.Image, str]] = []
    for item in items:
        preview = item.get("preview_path")
        label = _build_label(item)
        if preview and Path(preview).is_file():
            gallery_items.append((preview_path(preview) or preview, label))
        else:
            # Keep gallery indices aligned without caching a whole source movie.
            gallery_items.append((Image.new("RGB", (160, 90), "#454954"), "No preview | " + label))

    total_pages = max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)
    parts = [f"{total} results"]
    if degraded and diagnosis:
        parts.append(f" (degraded: {diagnosis})")
    status_text = "".join(parts)

    page_slider_update = gr.update(
        value=min(page, total_pages),
        maximum=max(2, total_pages),
        visible=total_pages > 1,
    )

    return gallery_items, status_text, page_slider_update, total, items


def _build_label(item: dict[str, Any]) -> str:
    """Build a hover label for a gallery item."""
    parts = [
        item.get("candidate_id", ""),
        f"{item.get('duration', 0):.1f}s",
        item.get("status", ""),
    ]
    score = item.get("score")
    if score is not None:
        parts.append(f"score={score:.3f}")
    tags = item.get("tags", [])
    if tags:
        parts.append(" | ".join(tags[:3]))
    return " | ".join(p for p in parts if p)


def build_search_tab(context: object) -> None:
    """Build the Search tab with filters, text input, gallery, and timeline.

    All filter values are sent on every search invocation so pagination
    re-uses the same filter set without storing intermediate state.

    When a gallery item is selected the timeline for its source video is
    fetched and rendered below as an interactive SVG.
    """
    gr.Button("收藏找片段 · 在新原片中查找相似画面", link=f"{API_BASE}/favorite-search",
              variant="secondary")
    with gr.Row():
        with gr.Column(scale=3):
            query_text = gr.Textbox(
                label="Semantic Search",
                placeholder="Describe what you're looking for...",
            )
        with gr.Column(scale=1):
            with gr.Row():
                search_btn = gr.Button("Search", variant="primary", size="lg", scale=2)
                rebuild_btn = gr.Button("Rebuild Index", variant="secondary", size="lg", scale=1)

    with gr.Accordion("Filters", open=False):
        with gr.Row():
            tags = gr.Textbox(
                label="Tags (comma-separated)",
                placeholder="e.g. joy, action, closeup",
            )
            folder = gr.Textbox(
                label="Folder",
                placeholder="e.g. JUR-639",
            )
            status_filter = gr.Textbox(
                label="Statuses (comma-separated)",
                placeholder="e.g. candidate, liked",
                value="candidate",
            )
        with gr.Row():
            min_duration = gr.Number(label="Min Duration (s)", value=0, minimum=0)
            max_duration = gr.Number(label="Max Duration (s)", value=0, minimum=0)
        with gr.Row():
            created_after = gr.Textbox(
                label="Created After (ISO)",
                placeholder="e.g. 2026-07-01T00:00:00+00:00",
            )
            created_before = gr.Textbox(
                label="Created Before (ISO)",
                placeholder="e.g. 2026-07-31T00:00:00+00:00",
            )

    status_text = gr.Markdown("Enter a query and press Search.")

    page_slider = gr.Slider(
        minimum=1, maximum=2, step=1, value=1,
        label="Page", visible=False,
    )

    total_state = gr.State(0)
    result_state = gr.State([])  # Full search result items

    gallery = gr.Gallery(
        label="Results",
        columns=None,
        object_fit="contain",
        elem_classes=["ga-search-gallery"],
    )

    memory_slot = gr.Group()
    # Search and the optional same-film preview share one timeline.
    timeline_html = gr.HTML(
        value="<div style='color:#888; padding:8px;'>Select a result to view its timeline.</div>",
        visible=True, js_on_load=TIMELINE_JS,
    )
    with memory_slot:
        build_memory_panel(gallery, result_state, timeline_html, _timeline)

    # Shared input list for both search and pagination
    _search_inputs = [
        query_text, tags, folder, min_duration, max_duration,
        status_filter, created_after, created_before,
    ]

    def _do_search(*args: *_SearchInputs) -> _SearchResult:
        """Call _search with all filter values and page=1."""
        return _search(*args, page=1)

    def _do_page(page_val: int, *args: *_SearchInputs) -> _SearchResult:
        """Call _search with the new page and existing filter values."""
        return _search(*args, page=int(page_val))

    def _do_rebuild() -> str:
        """Trigger FTS index rebuild via workbench API."""
        try:
            resp = httpx.post(f"{API_BASE}/api/workbench/search/rebuild", timeout=120)
            resp.raise_for_status()
            data = resp.json()
            inserted = data.get("inserted", 0)
            errors = data.get("errors", 0)
            return f"Index rebuild complete: {inserted} candidates indexed (errors: {errors})."
        except Exception as exc:
            return f"Index rebuild failed: {exc}"

    def _on_select(evt: gr.SelectData, results: list[dict[str, Any]]) -> str:
        """When a gallery item is selected, fetch and render its timeline."""
        if not results:
            return "<div style='color:#888;'>No result data available.</div>"
        idx = evt.index
        if idx < 0 or idx >= len(results):
            return "<div style='color:#888;'>Invalid selection.</div>"
        item = results[idx]
        start_sec = max(item.get("start_sec", 0) - 10, 0)
        end_sec = item.get("end_sec", 0) + 10
        return _timeline(item["candidate_id"], start_sec, end_sec)

    search_btn.click(
        fn=_do_search,
        inputs=_search_inputs,
        outputs=[gallery, status_text, page_slider, total_state, result_state],
    )

    rebuild_btn.click(
        fn=_do_rebuild,
        inputs=[],
        outputs=[status_text],
    )

    query_text.submit(
        fn=_do_search,
        inputs=_search_inputs,
        outputs=[gallery, status_text, page_slider, total_state, result_state],
    )

    page_slider.input(
        fn=_do_page,
        inputs=[page_slider, *_search_inputs],
        outputs=[gallery, status_text, page_slider, total_state, result_state],
    )

    gallery.select(
        fn=_on_select,
        inputs=[result_state],
        outputs=[timeline_html],
    )

