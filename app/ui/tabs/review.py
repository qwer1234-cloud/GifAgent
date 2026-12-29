"""Review tab — candidate GIF review queue with gallery, ratings, and keyboard shortcuts.

``build_review_tab()`` should be called from inside a ``gr.Blocks`` context
(usually within ``with gr.Tab("审核"):``).  It creates all Gradio components
and wires their events internally, returning a dict of component references.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlencode

import gradio as gr
import httpx

from app.ui.api_client import API_BASE
from app.ui.components.common import _format_api_error
from app.ui.preview_paths import candidate_thumbnail, preview_path as safe_preview_path
from app.ui.review_actions import (
    REVIEW_SHORTCUTS_JS as REVIEW_SHORTCUTS_JS,
    REPLAYED_RATING,
    _gallery_stamp,
    bind_folder_loader,
    bind_gallery_selection,
    bind_note_drafts,
    bind_review_action,
    post_review,
    refresh_after_undo,
    retain_previous_folder,
    visible_rows,
    with_gallery_stamp,
)
from app.ui.review_order import FILTER_HINT, RECOMMENDED, TIME, TIME_HINT, ReviewOrder
from app.ui.review_display import (
    _folder_label,
    _safe_float,
    next_reviewable_folder as next_reviewable_folder,
)

PAGE_SIZE = 0  # Zero requests every matching GIF in the selected folder.
THUMB_DIR = "data/thumbs/candidates"
STATIC_IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
DEFAULT_SAMPLE_ROOT = os.path.abspath(os.path.join("data", "exports", "adaptive_test"))
RATING_STATUS = {
    "like": "liked",
    "neutral": "neutral",
    "dislike": "disliked",
    "quality_reject": "rejected",
    "favorite": "favorited",
}

# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


_SOURCE_LINKS = (
    "[原片精调与补标]({api}/clip-editor{query})　·　"
    "[用这条收藏找相似片段]({api}/favorite-search{query})"
)


def _source_review_links(candidate_id: str | None) -> str:
    query = "?" + urlencode({"candidate_id": candidate_id.strip()}) if candidate_id and candidate_id.strip() else ""
    return _SOURCE_LINKS.format(api=API_BASE, query=query)


# Resolve the current selection locally. A late HTTP response for an earlier
# selection must not overwrite the links shown with the new preview.
def _current_links_js() -> str:
    template = _SOURCE_LINKS.format(api=API_BASE, query="{query}")
    return """candidate => {
    const id = (candidate || '').trim();
    const query = id ? '?' + new URLSearchParams({candidate_id: id}) : '';
    return [""" + json.dumps(template) + """.replaceAll('{query}', query)];
}"""


def _recent_favorite_js() -> str:
    return """(event, previous) => {
    let reference = previous ? JSON.parse(previous) : null;
    if (event) {
        const [action, candidate_id, favorite_id] = JSON.parse(event);
        if (action === 'favorite' && favorite_id) reference = {candidate_id, favorite_id};
        if (action === 'undo' && reference?.candidate_id === candidate_id &&
                reference.favorite_id !== favorite_id) reference = null;
    }
    if (!reference) return ['', ''];
    const href = """ + json.dumps(API_BASE + "/favorite-search?") + """ + new URLSearchParams(reference);
    return [JSON.stringify(reference), '[用刚收藏的片段找相似](' + href + ')'];
}"""


def _ensure_candidate_thumbnail(candidate_id: str, artifact_path: str) -> str | None:
    return candidate_thumbnail(candidate_id, artifact_path, THUMB_DIR)


def _candidate_display_path(candidate: dict) -> str:
    preview_path = candidate.get("preview_path") or ""
    artifact_path = candidate.get("artifact_path") or ""

    for path in (preview_path, artifact_path):
        if path and Path(path).suffix.lower() in STATIC_IMAGE_EXTS and os.path.exists(path):
            return safe_preview_path(path)

    thumb_path = _ensure_candidate_thumbnail(
        candidate.get("candidate_id", ""),
        artifact_path,
    )
    return thumb_path or safe_preview_path(
        candidate.get("display_path") or preview_path or artifact_path
    )


def _candidate_gallery(candidates: list[dict]) -> list[tuple[str, str]]:
    """Render the review queue from already-loaded candidate rows.

    Rating normally removes or updates one row locally. Re-rendering this small
    in-memory queue avoids the expensive API round-trip that used to happen
    after every rating while retaining the existing thumbnail cache behavior.
    """
    gallery = []
    for candidate in candidates:
        path = _candidate_display_path(candidate)
        cid = candidate.get("candidate_id", "")
        status = candidate.get("status", "candidate")
        icon = RATING_ICON.get(status, "?")
        start_s = _safe_float(candidate.get("start_sec"), 0.0)
        end_s = _safe_float(candidate.get("end_sec"), 0.0)
        label = f"{icon} [{status}] {start_s:.0f}s-{end_s:.0f}s | {cid[:16]}"
        if path:
            gallery.append((path, label))
    return gallery


def load_folder_choices(root_dir: str, previous_folders: list[dict] | None = None):
    if not root_dir or not root_dir.strip():
        return gr.update(choices=[], value=None), "Select a data folder first.", [], 0

    try:
        resp = httpx.get(
            f"{API_BASE}/api/candidates/folders",
            params={"root": root_dir.strip(), "status": "all"},
            timeout=180,
        )
        if resp.status_code != 200:
            return (
                gr.update(),
                f"Folder error: {_format_api_error(resp)}",
                previous_folders or [],
                None,
            )

        data = resp.json()
        folders = data.get("folders", [])
        reviewable = [
            folder for folder in folders
            if not folder.get("missing_only")
            and (folder.get("status_counts", {}).get("candidate", 0) > 0
                 or folder.get("unmaterialized_count", 0) > 0)
        ]
        fully_rated = len(folders) - len(reviewable)
        local_rated = [
            folder for folder in folders
            if not folder.get("duplicate_of_rated") and not folder.get("missing_only")
        ]
        shown = reviewable or local_rated
        choices = [(_folder_label(folder), folder["folder"]) for folder in shown]
        selected = choices[0][1] if len(choices) == 1 else None
        if not choices:
            extra = f" ({fully_rated} folder(s) fully rated, hidden)" if fully_rated else ""
            return (
                gr.update(choices=[], value=None),
                f"No reviewable folders under {data.get('root', root_dir)}{extra}.",
                [],
                0,
            )
        if reviewable:
            extra = f" ({fully_rated} fully rated, hidden)" if fully_rated else ""
            message = (
                f"Found {len(choices)} reviewable folder(s){extra}. "
                f"Choose a folder to review."
            )
        else:
            message = (
                f"No unrated GIFs under {data.get('root', root_dir)} "
                f"({fully_rated} already rated). Showing the folder so you can "
                f"re-review with the status filter."
            )
        return (
            gr.update(choices=choices, value=selected),
            message,
            shown,
            len(reviewable),
        )
    except Exception as e:
        detail = str(e) or type(e).__name__
        return gr.update(), f"Folder error: {detail}. Retry Load Folders.", previous_folders or [], None


def load_candidates(
    page: int,
    page_size: int = PAGE_SIZE,
    filter_status: str = "candidate",
    folder: str | None = None,
):
    if not folder:
        return [], {"error": "Choose a folder before loading candidates."}

    try:
        params = {
            "limit": page_size,
            "offset": max(0, page) * page_size,
            "status": filter_status or "candidate",
            "folder": folder,
        }
        resp = httpx.get(f"{API_BASE}/api/candidates", params=params, timeout=60)
        if resp.status_code == 200:
            data = resp.json()
            return data.get("candidates", []), data
        return [], {"error": _format_api_error(resp)}
    except Exception:
        return [], {"error": "API unavailable"}


RATING_ICON = {
    "candidate": "todo",
    "favorited": "favorite",
    "liked": "like",
    "disliked": "dislike",
    "neutral": "neutral",
    "rejected": "reject",
    "promoted": "promoted",
    "archived": "archived",
}


def load_candidate_page(
    page: int,
    page_size: int = PAGE_SIZE,
    filter_status: str = "candidate",
    folder: str | None = None,
):
    if not folder:
        return [], "Choose a data folder to review.", gr.update(value=0, maximum=1), []

    if page_size == 0:
        page = 0
    candidates, meta = load_candidates(page, page_size, filter_status, folder)
    if meta.get("error"):
        return [], f"Error: {meta['error']}", gr.update(value=0, maximum=1), []

    total = int(meta.get("total", len(candidates)))
    total_pages = max(1, (total + page_size - 1) // page_size) if page_size else 1
    page = max(0, min(page, total_pages - 1))

    expected_offset = page * page_size
    if meta and meta.get("offset") != expected_offset:
        candidates, meta = load_candidates(page, page_size, filter_status, folder)

    status_counts = meta.get("status_counts", {})
    counts_str = (
        " | ".join(
            f"{RATING_ICON.get(k, k)} {v}" for k, v in sorted(status_counts.items())
        )
        or "no candidates"
    )

    page_items = list(candidates)
    gallery = _candidate_gallery(page_items)

    folder_name = os.path.basename(folder.rstrip("\\/")) or folder
    page_label = f"Page {page + 1}/{total_pages} | " if page_size else ""
    info = (
        f"Folder: {folder_name} | {page_label}"
        f"{counts_str} | Showing: {total}"
    )
    slider_update = gr.update(value=page, maximum=max(1, total_pages - 1))
    return gallery, info, slider_update, page_items


def selection_values(item: dict):
    """Return component values for one candidate, regardless of selection source."""
    cid = item.get("candidate_id", "")
    src = item.get("source_run_candidate_id", "?")
    artifact_path = item.get("artifact_path") or ""
    preview = safe_preview_path(artifact_path or item.get("display_path") or item.get("preview_path"))
    return cid, f"Selected: {src[:40]}", preview, artifact_path


def _next_preview_path(item: dict | None, page_items: list[dict]) -> str | None:
    if not item or not page_items:
        return None
    candidate_id = item.get("candidate_id")
    index = next(
        (i for i, row in enumerate(page_items) if row.get("candidate_id") == candidate_id),
        None,
    )
    if index is None or index + 1 >= len(page_items):
        return None
    next_item = page_items[index + 1]
    return safe_preview_path(next_item.get("artifact_path") or next_item.get("display_path"))


def selection_values_with_next(item: dict, page_items: list[dict]):
    """Return selection values plus the next GIF path for one-item preload."""
    return (*selection_values(item), _next_preview_path(item, page_items))


def select_first_candidate_with_next(page_items: list[dict]):
    if not page_items:
        return "", "", None, "", None
    return selection_values_with_next(page_items[0], page_items)


def select_candidate(evt: gr.SelectData, page_items: list[dict]):
    idx = evt.index
    if 0 <= idx < len(page_items):
        return selection_values_with_next(page_items[idx], page_items)
    return "", "Selection error", None, "", None


def select_first_candidate(page_items: list[dict]):
    """Select the first refreshed candidate so the next GIF preview is visible."""
    if page_items:
        return selection_values(page_items[0])
    return "", "", None, ""


def refresh_page(page, filtr, folder):
    gal, info, p, page_items = load_candidate_page(
        int(page), filter_status=filtr, folder=folder
    )
    return gal, info, p, page_items, *select_first_candidate_with_next(page_items)


def load_folder_page(folder: str | None, filter_status: str = "candidate"):
    """Load folder page zero and select its first GIF for immediate preview."""
    gallery, info, page_update, page_items = load_candidate_page(
        0, filter_status=filter_status, folder=folder
    )
    return gallery, info, page_update, page_items, *select_first_candidate_with_next(page_items)


def rate_candidate(
    candidate_id: str, rating: str, note: str = "", expected_artifact_path: str = "",
    *, idempotency_key: str | None = None,
):
    if not candidate_id or not candidate_id.strip():
        return "Error: No candidate selected"
    payload = {"rating": rating, "note": note}
    if expected_artifact_path:
        payload["expected_artifact_path"] = expected_artifact_path
    return post_review(
        f"{API_BASE}/api/candidates/{candidate_id.strip()}/feedback",
        payload, idempotency_key=idempotency_key,
    )


def favorite_candidate(
    candidate_id: str, expected_artifact_path: str = "", *, idempotency_key: str | None = None,
):
    if not candidate_id or not candidate_id.strip():
        return "Error: No candidate selected"
    payload = {"expected_artifact_path": expected_artifact_path} if expected_artifact_path else {}
    return post_review(
        f"{API_BASE}/api/candidates/{candidate_id.strip()}/favorite",
        payload, idempotency_key=idempotency_key, favorite_candidate_id=candidate_id.strip(),
    )


def undo_last_action(*, idempotency_key: str | None = None):
    return post_review(
        f"{API_BASE}/api/candidates/undo-last", {}, idempotency_key=idempotency_key, undo=True,
    )


def submit_review_action(
    candidate_id: str, action: str, note: str = "", expected_artifact_path: str = "",
    *, idempotency_key: str | None = None,
):
    # Older callbacks only accept positional arguments when there is no receipt.
    kwargs = {} if idempotency_key is None else {"idempotency_key": idempotency_key}
    if action == "favorite":
        return favorite_candidate(candidate_id, expected_artifact_path, **kwargs)
    return rate_candidate(candidate_id, action, note, expected_artifact_path, **kwargs)


def _keep_after_local_rating(rating: str, filter_status: str) -> bool:
    """Mirror the server's effective status filter for one local update."""
    if filter_status in (None, "", "all"):
        return True
    if filter_status == "candidate":
        return False
    return RATING_STATUS.get(rating) == filter_status


def _apply_local_rating(
    page_items: list[dict],
    candidate_id: str,
    rating: str,
    filter_status: str,
) -> tuple[list[dict], dict | None]:
    """Apply a successful rating to the current page and choose its successor.

    The returned page is deliberately limited to the rows already visible in
    the browser. The authoritative API page is refreshed only when this local
    queue becomes empty, which prevents a full-folder scan after every click.
    """
    selected_index = next(
        (
            index for index, item in enumerate(page_items)
            if isinstance(item, dict) and item.get("candidate_id") == candidate_id
        ),
        None,
    )
    if selected_index is None:
        return page_items, None

    updated_item = dict(page_items[selected_index])
    # Ordinary feedback does not remove a favorite. Match the effective status
    # from the folder endpoint until an undo or explicit removal reloads it.
    effective = "favorite" if updated_item.get("status") == "favorited" else rating
    updated_item["status"] = RATING_STATUS.get(effective, updated_item.get("status", "candidate"))

    if _keep_after_local_rating(effective, filter_status):
        remaining = list(page_items)
        remaining[selected_index] = updated_item
        next_index = selected_index + 1
        if next_index >= len(remaining):
            next_index = 0
    else:
        remaining = page_items[:selected_index] + page_items[selected_index + 1:]
        next_index = min(selected_index, len(remaining) - 1)

    next_item = remaining[next_index] if remaining else None
    return remaining, next_item


def _folder_paths_match(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    try:
        return Path(left).resolve(strict=False) == Path(right).resolve(strict=False)
    except OSError:
        return os.path.normcase(os.path.normpath(left)) == os.path.normcase(
            os.path.normpath(right)
        )


def _local_queue_info(folder: str | None, page: int, remaining: int) -> str:
    folder_name = os.path.basename((folder or "").rstrip("\\/")) or folder or "?"
    return f"Folder: {folder_name} | Local queue remaining: {remaining}"


def rate_and_advance(
    candidate_id: str,
    rating: str,
    note: str,
    expected_artifact_path: str,
    page: int,
    filter_status: str,
    folder: str | None,
    root_dir: str,
    previous_folders: list[dict],
    page_items: list[dict] | None = None,
    *,
    page_items_state: list[dict] | None = None,
    idempotency_key: str | None = None,
    refresh_queue: bool = False,
    _submit_action=None,
    _load_page=None,
    _load_folders=None,
):
    """Rate a GIF, select the next item, and advance folders when necessary.

    When ``page_items`` / ``page_items_state`` is a valid list containing the
    rated candidate, the current page is updated locally and the successor is
    selected without a server reload. Replay, uncertain writes and an empty
    queue require a fresh read.
    """
    load_page = _load_page or load_candidate_page
    load_folders = _load_folders or load_folder_choices

    if _submit_action is not None:
        result = _submit_action(candidate_id, rating, note, expected_artifact_path)
    else:
        result = submit_review_action(
            candidate_id, rating, note, expected_artifact_path, idempotency_key=idempotency_key,
        )
    if not result.startswith("Rated:"):
        if idempotency_key:
            # A newer selection may be visible by the time this POST fails.
            # Leave its ID, preview, expected path and queue together.
            return result, *(gr.skip() for _ in range(12))
        preview = safe_preview_path(expected_artifact_path) or None
        return (
            result, gr.update(), gr.update(), gr.update(), gr.update(),
            candidate_id, "Rating failed; selection kept", preview,
            expected_artifact_path, gr.update(), previous_folders, gr.update(), gr.update(),
        )

    # Keep the current page responsive. The rating has already been durably
    # written by ``submit_action``; only the in-memory queue is changed
    # here if its previous receipt is still current.
    items = page_items_state if page_items_state is not None else page_items
    # A replay confirms a past write. It may since have been corrected or undone.
    if not refresh_queue and result != REPLAYED_RATING and isinstance(items, list):
        remaining_items, next_item = _apply_local_rating(
            items, candidate_id, rating, filter_status
        )
        if next_item is not None:
            cid, label, preview, artifact_path = selection_values(next_item)
            return (
                result,
                _candidate_gallery(remaining_items),
                _local_queue_info(folder, int(page), len(remaining_items)),
                gr.update(value=page),
                remaining_items,
                cid,
                label,
                preview,
                artifact_path,
                gr.update(value=folder),
                previous_folders,
                _next_preview_path(next_item, remaining_items),
                gr.update(),
            )

    gallery, info, page_update, page_items = load_page(
        0 if filter_status in (None, "", "candidate") else int(page),
        filter_status=filter_status,
        folder=folder,
    )
    if page_items or (isinstance(info, str) and info.startswith("Error:")):
        cid, label, preview, artifact_path, next_preview = select_first_candidate_with_next(page_items)
        return (
            result, gallery, info, page_update, page_items,
            cid, label, preview, artifact_path,
            gr.update(value=folder), previous_folders, next_preview, gr.update(),
        )

    folder_result = load_folders(root_dir)
    if len(folder_result) >= 4:
        _folder_update, folder_info, refreshed_folders, remaining_folder_count = folder_result
    else:
        _folder_update, folder_info, refreshed_folders = folder_result
        remaining_folder_count = len(refreshed_folders)
    if isinstance(folder_info, str) and folder_info.startswith("Folder error:"):
        return (
            result, gallery, folder_info, page_update, page_items,
            "", "Reload this folder to continue.", None, "",
            gr.update(value=folder), previous_folders, None, None,
        )
    if remaining_folder_count == 0:
        # The workbench may still list fully reviewed folders for re-review.
        choices = [(_folder_label(row), row["folder"]) for row in refreshed_folders]
        selected = folder if any(value == folder for _, value in choices) else None
        return (
            result, [], folder_info, page_update, [],
            "", "All reviewable folders are complete.", None, "",
            gr.update(choices=retain_previous_folder(choices, folder), value=selected),
            refreshed_folders, None, 0,
        )
    current_still_reviewable = any(
        _folder_paths_match(item.get("folder"), folder) for item in refreshed_folders
    )
    if current_still_reviewable:
        gallery, info, page_update, page_items = load_page(
            0, filter_status=filter_status, folder=folder
        )
        if page_items:
            cid, label, preview, artifact_path = select_first_candidate(page_items)
            return (
                result, gallery, info, page_update, page_items,
                cid, label, preview, artifact_path,
                gr.update(value=folder), previous_folders,
                _next_preview_path(page_items[0], page_items),
                remaining_folder_count,
            )
        return (
            result, gallery,
            f"{info} Staying in the current folder; remaining GIFs did not load.",
            page_update, page_items,
            "", "Reload this folder to continue.", None, "",
            gr.update(value=folder), previous_folders, None,
            remaining_folder_count,
        )
    next_folder = next_reviewable_folder(previous_folders, refreshed_folders, folder)
    folder_choices = [(_folder_label(item), item["folder"]) for item in refreshed_folders]
    folder_choices = retain_previous_folder(folder_choices, folder)
    if next_folder:
        gallery, next_info, page_update, page_items = load_page(
            0, filter_status=filter_status, folder=next_folder
        )
        cid, label, preview, artifact_path, next_preview = select_first_candidate_with_next(page_items)
        return (
            result, gallery, f"Auto-advanced to next folder. {next_info}",
            page_update, page_items,
            cid, label, preview, artifact_path,
            gr.update(choices=folder_choices, value=next_folder), refreshed_folders,
            next_preview, remaining_folder_count,
        )

    return (
        result, [], folder_info, page_update, [],
        "", "All reviewable folders are complete.", None, "",
        gr.update(choices=folder_choices, value=None), refreshed_folders, None,
        remaining_folder_count,
    )


def undo_and_refresh(
    page: int, filter_status: str, folder: str | None, root_dir: str | None = None,
    *, idempotency_key: str | None = None,
):
    return refresh_after_undo(
        undo_last_action(idempotency_key=idempotency_key), page, filter_status, folder, root_dir,
        load_choices=load_folder_choices, load_page=load_candidate_page,
        select_first=select_first_candidate_with_next, workbench=True,
    )


def _ordered_view(
    state: ReviewOrder, rows: list[dict], cards, folder, status, **options,
):
    """Reorder existing thumbnails and update the displayed ID, path and preload together."""
    state, items, selected = state.display(rows, folder, status, **options)
    tiles = {row["candidate_id"]: card for row, card in zip(visible_rows(rows), cards)}
    arranged = [(r["candidate_id"], tiles[r["candidate_id"]]) for r in items if r["candidate_id"] in tiles]
    index = next((i for i, (cid, _) in enumerate(arranged) if cid == selected), None)
    state = replace(state, cards=tuple(card for _, card in arranged))
    gallery = gr.update(value=list(state.cards), selected_index=index)
    current = next((row for row in items if row["candidate_id"] == selected), None)
    selection = (selection_values_with_next(current, items) if current
                 else select_first_candidate_with_next(items))
    pending = state.status == "candidate"
    hint = state.hint if state.mode == RECOMMENDED and items else TIME_HINT
    control = gr.update(value=state.mode if pending else TIME, interactive=pending and bool(items),
                        info=hint if pending else FILTER_HINT)
    return gallery, items, selection, state, control


def _load_ordered_page(folder, status, state: ReviewOrder, selected, page=0):
    cards, info, slider, rows = load_candidate_page(int(page), filter_status=status, folder=folder)
    gallery, items, selection, state, control = _ordered_view(
        state.remember(selected), rows, cards, folder, status, reload=True,
    )
    return gallery, info, slider, items, *selection, state, control


def _switch_order(mode, rows, state: ReviewOrder, selected, folder, status, stamp):
    if (state.folder != folder or status != state.status or stamp != _gallery_stamp(rows)
            or status != "candidate" or mode not in (TIME, RECOMMENDED)):
        # A delayed event cannot apply a previous folder's browser index to a newer list.
        return (gr.skip(), "列表已变化，请确认当前目录后重试。", *(gr.skip() for _ in range(8)),
                gr.update(value=state.mode if state.status == "candidate" else TIME))
    gallery, items, selection, state, control = _ordered_view(
        state.remember(selected), rows, state.cards, folder, status, switch=mode,
    )
    return gallery, gr.skip(), gr.skip(), items, *selection, state, control


def _ordered_action(callback, *, undo=False):
    """Adapt the existing workbench action tuple without changing write/retry semantics."""
    def invoke(*args, **kwargs):
        *original, state = args
        result = list(callback(*original, **kwargs))
        if not isinstance(result[4], list):
            return *result, gr.skip(), gr.skip()
        if undo:
            status, folder = original[1:3]
            folder_update, preload = result[10], 9
            advance = ""
            refresh = False
        else:
            status, folder = original[5:7]
            folder_update, preload = result[9], 11
            state = state.remember(original[0])
            refresh = kwargs.get("refresh_queue") or result[0] == REPLAYED_RATING
            advance = "" if refresh else result[5]
        folder = folder_update.get("value", folder)
        gallery, items, selection, state, control = _ordered_view(
            state, result[4], result[1], folder, status, advance=advance, undo=undo, reload=refresh,
        )
        result[1], result[4] = gallery, items
        if items:
            result[5:9] = selection[:4]
            result[preload] = selection[4]
        return *result, state, control

    return invoke


# ---------------------------------------------------------------------------
# CSS / JS constants (used by workbench.launch_kwargs)
# ---------------------------------------------------------------------------

REVIEW_LAYOUT_CSS = """
#candidate-gallery .grid-wrap {
    display: flex;
    justify-content: center;
}
#candidate-gallery img {
    object-fit: contain;
    object-position: center;
    margin: auto;
}
#selected-gif-preview {
    display: flex !important;
    align-items: center;
    justify-content: center;
    width: 100%;
    min-height: 340px;
}
#selected-gif-preview .image-container {
    display: flex;
    align-items: center;
    justify-content: center;
    width: 100%;
    min-height: 300px;
}
#selected-gif-preview img {
    display: block;
    max-width: 100%;
    max-height: 300px;
    margin: auto;
    object-fit: contain;
    object-position: center;
}
#next-gif-preload {
    display: none !important;
    width: 1px !important;
    height: 1px !important;
    overflow: hidden !important;
}
"""


# ---------------------------------------------------------------------------
# Tab builder
# ---------------------------------------------------------------------------


def build_review_tab() -> dict:
    """Build the Gradio Review tab components inside the current Blocks context.

    Returns
    -------
    dict
        All Gradio components keyed by name so the caller can attach
        additional event handlers if needed.
    """
    with gr.Row(elem_classes=["ga-review-layout"]):
        with gr.Column(scale=2, elem_classes=["ga-review-preview"]):
            with gr.Row():
                review_root_input = gr.Textbox(
                    label="Data Folder",
                    value=DEFAULT_SAMPLE_ROOT,
                    placeholder="Folder containing exported candidate GIF folders...",
                )
                load_folders_btn = gr.Button("Load Folders", variant="primary")
            with gr.Row():
                folder_dropdown = gr.Dropdown(
                    choices=[],
                    value=None,
                    label="Folder to Review",
                    interactive=True,
                    scale=4,
                )
                remaining_folder_count = gr.Number(
                    value=None,
                    label="Remaining folders",
                    precision=0,
                    minimum=0,
                    interactive=False,
                    scale=1,
                )
            review_order = gr.Radio(
                choices=[("时间顺序", TIME), ("推荐优先", RECOMMENDED)], value=TIME,
                label="审核顺序", info=TIME_HINT, elem_id="review-order", interactive=False,
            )
            gallery = gr.Gallery(
                label="Candidate GIFs - liked | disliked | unrated - click to select",
                columns=None, object_fit="contain", allow_preview=False,
                elem_id="candidate-gallery",
                elem_classes=["ga-review-gallery"])
            with gr.Row():
                filter_dropdown = gr.Dropdown(
                    choices=["candidate", "favorited", "all", "liked", "disliked", "neutral", "rejected"],
                    value="candidate", label="Filter by status")
                page_slider = gr.Slider(minimum=0, maximum=1, value=0, step=1, label="Page", visible=False)

        with gr.Column(scale=3, elem_classes=["ga-review-controls"]):
            gr.Markdown("## Rate")
            selected_label = gr.Textbox(label="Selected", interactive=False)
            candidate_id_input = gr.Textbox(label="Candidate ID", placeholder="Click GIF to select...")
            with gr.Row(elem_id="review-links"):
                source_links = gr.Markdown(_source_review_links(None), elem_id="review-source-links",
                                           scale=2, min_width=290)
                recent_favorite = gr.Markdown("", elem_id="recent-favorite",
                                             scale=1, min_width=160, min_height="1lh")
            candidate_id_input.change(fn=None, inputs=candidate_id_input, outputs=source_links,
                                      js=_current_links_js(), queue=False, show_progress="hidden")
            selected_preview = gr.Image(
                label="Selected GIF",
                interactive=False,
                type="filepath",
                elem_id="selected-gif-preview",
                elem_classes=["ga-selected-preview"],
            )
            # One hidden full-GIF image keeps the next item in the browser's
            # cache while the current item is being reviewed. Only one item is
            # prefetched to avoid competing with the visible animation.
            next_preview_preload = gr.Image(
                label="Next GIF preload",
                interactive=False,
                type="filepath",
                visible=True,
                show_label=False,
                elem_id="next-gif-preload",
            )
            with gr.Row():
                like_btn = gr.Button("Like", variant="primary", elem_id="like-btn")
                neutral_btn = gr.Button("Neutral", elem_id="neutral-btn")
                dislike_btn = gr.Button("Dislike", variant="stop", elem_id="dislike-btn")
                skip_btn = gr.Button("Favorite", elem_id="favorite-btn")
            note_input = gr.Textbox(label="Note (optional)")
            feedback_output = gr.Textbox(label="Result")
            undo_btn = gr.Button("Undo Last (Ctrl+Z)", elem_id="undo-btn")

    info_text = gr.Markdown("")
    page_items_state = gr.State([])
    order_state = gr.State(ReviewOrder())
    folder_choices_state = gr.State([])
    # Return the displayed ID and expected path in the same browser response.
    # Server-side state alone can advance to the next file before the UI does.
    selected_artifact_path_state = gr.Textbox(value="", visible=False, interactive=False)
    status_timer = gr.Timer(10)

    # ---- Event wiring ----

    stamp = gr.Textbox(value="", visible=False, interactive=False)
    selection_outputs = [
        candidate_id_input, selected_label, selected_preview,
        selected_artifact_path_state, next_preview_preload,
    ]
    order_outputs = [order_state, review_order]
    page_outputs = [gallery, info_text, page_slider, page_items_state, *selection_outputs, *order_outputs, stamp]
    queue = {"concurrency_id": "candidate-rating", "concurrency_limit": 1}

    bind_folder_loader(
        load_folders_btn, load_folder_choices, _load_ordered_page,
        [review_root_input, filter_dropdown, folder_choices_state],
        [folder_dropdown, folder_choices_state, remaining_folder_count], page_outputs,
        page_inputs=(order_state, candidate_id_input),
    )

    page_inputs = [folder_dropdown, filter_dropdown, order_state, candidate_id_input]
    page_slider.input(
        fn=with_gallery_stamp(_load_ordered_page),
        inputs=[*page_inputs, page_slider], outputs=page_outputs, **queue,
    )
    filter_dropdown.change(
        fn=with_gallery_stamp(_load_ordered_page),
        inputs=page_inputs, outputs=page_outputs, **queue,
    )
    folder_dropdown.input(
        fn=with_gallery_stamp(_load_ordered_page),
        inputs=page_inputs, outputs=page_outputs, **queue,
    )
    review_order.input(
        fn=with_gallery_stamp(_switch_order),
        inputs=[review_order, page_items_state, order_state, candidate_id_input, folder_dropdown,
                filter_dropdown, stamp],
        outputs=page_outputs, **queue,
    )
    bind_gallery_selection(gallery, select_candidate, page_items_state, stamp, selection_outputs,
                           concurrency_id="candidate-rating")

    receipt = gr.Textbox(value="", visible=False, interactive=False)
    saved_note = bind_note_drafts(candidate_id_input, note_input, selected_artifact_path_state)
    favorite_event = gr.Textbox(value="", visible=False, interactive=False)
    recent_reference = gr.Textbox(value="", visible=False, interactive=False)
    favorite_event.change(
        fn=None, inputs=[favorite_event, recent_reference], outputs=[recent_reference, recent_favorite],
        js=_recent_favorite_js(), queue=False, show_progress="hidden",
    )
    queue_receipt = gr.State(value="")
    bind_review_action(
        undo_btn, "undo", _ordered_action(undo_and_refresh, undo=True), receipt, stamp,
        queue_receipt=queue_receipt, favorite_event=favorite_event,
        inputs=[page_slider, filter_dropdown, folder_dropdown, review_root_input, order_state],
        outputs=[
            feedback_output, gallery, info_text, page_slider,
            page_items_state, candidate_id_input, selected_label,
            selected_preview, selected_artifact_path_state, next_preview_preload,
            folder_dropdown, folder_choices_state, remaining_folder_count, *order_outputs,
        ],
    )
    for button, action in (
        (like_btn, "like"), (neutral_btn, "neutral"),
        (dislike_btn, "dislike"), (skip_btn, "favorite"),
    ):
        bind_review_action(
            button, action, _ordered_action(rate_and_advance), receipt, stamp,
            queue_receipt=queue_receipt, saved_note=saved_note, favorite_event=favorite_event,
            inputs=[
                candidate_id_input, note_input, selected_artifact_path_state,
                page_slider, filter_dropdown, folder_dropdown, review_root_input,
                folder_choices_state, page_items_state, order_state,
            ],
            outputs=[
                feedback_output, gallery, info_text, page_slider,
                page_items_state, candidate_id_input, selected_label,
                selected_preview, selected_artifact_path_state, folder_dropdown,
                folder_choices_state, next_preview_preload, remaining_folder_count, *order_outputs,
            ],
        )

    return {
        "review_order": review_order,
        "order_state": order_state,
        "gallery": gallery,
        "folder_dropdown": folder_dropdown,
        "remaining_folder_count": remaining_folder_count,
        "filter_dropdown": filter_dropdown,
        "page_slider": page_slider,
        "candidate_id_input": candidate_id_input,
        "recent_favorite": recent_favorite,
        "selected_label": selected_label,
        "selected_preview": selected_preview,
        "next_preview_preload": next_preview_preload,
        "note_input": note_input,
        "feedback_output": feedback_output,
        "like_btn": like_btn,
        "neutral_btn": neutral_btn,
        "dislike_btn": dislike_btn,
        "skip_btn": skip_btn,
        "undo_btn": undo_btn,
        "info_text": info_text,
        "review_root_input": review_root_input,
        "load_folders_btn": load_folders_btn,
        "page_items_state": page_items_state,
        "folder_choices_state": folder_choices_state,
        "selected_artifact_path_state": selected_artifact_path_state,
        "status_timer": status_timer,
    }
