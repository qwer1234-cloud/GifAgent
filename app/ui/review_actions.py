"""Review requests shared by the workbench and the legacy Gradio layout."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import gradio as gr
import httpx

from app.ui.components.common import _format_api_error


REPLAYED_RATING = "Rated: previously saved. Reloading current status."
NO_CONFIRMATION = "Error: No confirmation"


def _gallery_stamp(items: list[dict[str, Any]]) -> str:
    """Check a browser index against the server queue without exposing the queue."""
    order = [(item.get("candidate_id"), item.get("artifact_path"),
              item.get("display_path"), item.get("preview_path")) for item in items]
    return hashlib.sha256(json.dumps(order).encode()).hexdigest()


def with_gallery_stamp(callback: Callable[..., tuple[Any, ...]]) -> Callable[..., tuple[Any, ...]]:
    """All page loaders return the gallery, info, page number and queue first."""
    @wraps(callback)
    def load(*args: Any) -> tuple[Any, ...]:
        result = callback(*args)
        return (*result, _gallery_stamp(result[3]) if isinstance(result[3], list) else gr.skip())

    return load


def bind_folder_loader(
    button: gr.Button, load_choices: Callable[..., tuple[Any, ...]],
    load_page: Callable[..., tuple[Any, ...]], inputs: list[Any],
    folder_outputs: list[Any], page_outputs: list[Any], *, page_inputs: tuple[Any, ...] = (),
) -> None:
    """Publish choices and the selected page together, including auto-selection."""
    def load(root: str, status: str, *previous: Any) -> tuple[Any, ...]:
        split = len(previous) - len(page_inputs)
        dropdown, message, folders, *count = load_choices(root, *previous[:split])
        if message.startswith("Folder error:"):
            # Keep the previous selection and queue intact on a failed rescan.
            page = [gr.skip() for _ in page_outputs]
            page[1] = message
            return (*(gr.skip() for _ in folder_outputs), *page)
        chosen = dropdown.get("value")
        page = list(with_gallery_stamp(load_page)(chosen, status, *previous[split:]))
        if not chosen:
            page[1] = message
        return dropdown, folders, *count, *page

    button.click(fn=load, inputs=[*inputs, *page_inputs], outputs=[*folder_outputs, *page_outputs],
                 concurrency_id="candidate-rating" if page_inputs else None, concurrency_limit=1)


def retain_previous_folder(choices: list[tuple[str, str]], folder: str | None) -> list[tuple[str, str]]:
    """A lost reply sends the old, validated dropdown value back to Gradio.

    Keep it selectable until the next scan. It is not an extra pending folder.
    """
    if folder and not any(value == folder for _, value in choices):
        return [*choices, (f"{Path(folder).name or folder} (previous)", folder)]
    return choices


def refresh_after_undo(
    result: str, page: int, status: str, folder: str | None, root_dir: str | None,
    *, load_choices: Callable[..., tuple[Any, ...]], load_page: Callable[..., tuple[Any, ...]],
    select_first: Callable[..., tuple[Any, ...]], workbench: bool,
) -> tuple[Any, ...]:
    """Include restored folders even when undo happens on the following page."""
    extra = (3 if workbench else 2) if root_dir is not None else 0
    if result != "Undo: undone":
        return result, *(gr.skip() for _ in range((9 if workbench else 8) + extra))
    folder_updates: tuple[Any, ...] = ()
    warning = ""
    if root_dir is not None:
        update, message, folders, *count = load_choices(root_dir)
        if "choices" not in update or message.startswith("Folder error:"):
            folder_updates = tuple(gr.skip() for _ in range(extra))
            warning = message
        else:
            choices = retain_previous_folder(update["choices"], folder)
            if not folder and len(choices) == 1:
                folder = choices[0][1]
                page = 0
            folder_updates = (gr.update(choices=choices, value=folder), folders)
            if workbench:
                folder_updates += (count[0] if count else len(folders),)
    gallery, info, slider, items = load_page(int(page), filter_status=status, folder=folder)
    if warning:
        info = f"{warning} {info}"
    return result, gallery, info, slider, items, *select_first(items), *folder_updates


def visible_rows(queue: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows without a media path consume no gallery tile."""
    return [item for item in queue if (
        item.get("artifact_path") or item.get("display_path") or item.get("preview_path")
    )]


def bind_gallery_selection(
    gallery: gr.Gallery, callback: Callable[..., tuple[Any, ...]],
    items: gr.State, stamp: gr.Textbox, outputs: list[Any], *, concurrency_id: str | None = None,
) -> None:
    def select(event: gr.SelectData, queue: list[dict[str, Any]], displayed: str) -> tuple[Any, ...]:
        if displayed != _gallery_stamp(queue):
            # An index from a lost reply can refer to a different candidate.
            empty = ("", "Gallery changed. Reload this folder to select a GIF.", None, "")
            return (*empty, *([None] * (len(outputs) - len(empty))))
        # A legacy row can have no displayable path. Both galleries omit its
        # tile, while the server still needs the row for counts and paging.
        return callback(event, visible_rows(queue))

    gallery.select(fn=select, inputs=[items, stamp], outputs=outputs,
                   concurrency_id=concurrency_id, concurrency_limit=1)


class _FavoriteReceipt(str):
    """Pass the confirmed identity through the existing text-status callbacks."""

    candidate_id: str
    favorite_id: str


def post_review(
    url: str, body: dict[str, str], *, idempotency_key: str | None, undo: bool = False,
    favorite_candidate_id: str | None = None,
) -> str:
    """One HTTP attempt. Never retry an uncertain write with a different key."""
    if idempotency_key:
        body = {**body, "idempotency_key": idempotency_key}
    try:
        response = httpx.post(url, json=body, timeout=10)
        if response.status_code != 200:
            return f"Error: {response.status_code} - {_format_api_error(response)}"
        data = response.json()
        status = data["status"]
        headers = getattr(response, "headers", {})
        if favorite_candidate_id is not None and (
            status != "favorited" or data.get("candidate_id", favorite_candidate_id) != favorite_candidate_id
        ):
            return "Error: 收藏回执与候选不匹配，请核对后重试。"
        if undo:
            if status not in ("undone", "nothing_to_undo"):
                return "Error: Unexpected undo response"
            message = f"Undo: {status}"
        else:
            message = REPLAYED_RATING if headers.get("Idempotency-Replayed") == "true" else f"Rated: {status}"
        favorite_id = headers.get("X-GifAgent-Favorite-Id")
        candidate = data.get("candidate_id")
        if not candidate or status not in ("favorited", "undone") or (not undo and not favorite_id):
            return message
        receipt = _FavoriteReceipt(message)
        receipt.candidate_id = candidate
        # An undo without a verifiable surviving ID can retire its own shortcut
        # but must not disturb another candidate's reference.
        receipt.favorite_id = unquote(favorite_id or "")
        return receipt
    except httpx.TransportError:
        return NO_CONFIRMATION
    except Exception as exc:
        return f"Error: {exc}"


# Drafts live only in this browser tab. A separate file under a reused candidate ID
# must never inherit its predecessor's note. Only actual typing changes the map.
_DRAFTS_JS = """
    const state = globalThis.__gifAgentReviewDrafts ??= {notes: new Map()};
    const key = JSON.stringify([(candidate || '').trim(), path || '']);
"""
_EDIT_NOTE_JS = "(candidate, path, text) => {" + _DRAFTS_JS + """
    if (text === state.notes.get(key)?.text) return;  // Rendering an existing draft.
    if (text) state.notes.set(key, {text});
    else state.notes.delete(key);
}"""
_SHOW_NOTE_JS = "(candidate, path, saved) => {" + _DRAFTS_JS + """
    if (saved) {
        const [receipt, id, file, text] = JSON.parse(saved);
        if (state.receipt !== receipt) {
            state.receipt = receipt;
            const submitted = JSON.stringify([id, file]);
            const draft = state.notes.get(submitted);
            if (draft?.pending && draft.text === text) state.notes.delete(submitted);
        }
    }
    return [state.notes.get(key)?.text || ''];
}"""
_SUBMIT_NOTE_JS = "(candidate, text, path, ...rest) => {" + _DRAFTS_JS + """
    // A click may precede the textbox repaint. Read only this selection's draft.
    const draft = state.notes.get(key);
    if (draft) draft.pending = true;
    return [candidate, draft?.text || '', path, ...rest];
}"""


def bind_note_drafts(candidate: gr.Textbox, note: gr.Textbox, path: gr.Textbox) -> gr.Textbox:
    """Observe every selection source without adding inputs to page/undo callbacks."""
    saved = gr.Textbox(value="", visible=False, interactive=False)
    # Textbox.input misses paste and IME in the bundled frontend.
    note.change(fn=None, inputs=[candidate, path, note], js=_EDIT_NOTE_JS,
                queue=False, show_progress="hidden")
    gr.on(
        triggers=[candidate.change, path.change, saved.change], fn=None,
        inputs=[candidate, path, saved], outputs=note, js=_SHOW_NOTE_JS,
        queue=False, show_progress="hidden",
    )
    return saved


def bind_review_action(
    button: gr.Button,
    action: str,
    callback: Callable[..., tuple[Any, ...]],
    receipt: gr.Textbox,
    stamp: gr.Textbox,
    inputs: list[Any],
    outputs: list[Any],
    *,
    queue_receipt: gr.State | None = None,
    saved_note: gr.Textbox | None = None,
    favorite_event: gr.Textbox | None = None,
) -> None:
    """Rotate a client-held receipt only when the browser receives a success.

    Gradio State alone can advance on the server even when the browser never
    sees the result. The receipt and session together distinguish a retry from
    the next intentional click. View filters do not change a write's identity.

    The workbench can advance locally when the browser and server agree on
    the last acknowledged action. The legacy view always reads the API.
    """
    state = [queue_receipt] if queue_receipt is not None else []
    # Favorite stores a fixed marker. It must not acknowledge free text.
    note_outputs = [saved_note] if saved_note is not None and action not in ("favorite", "undo") else []
    favorite_outputs = [favorite_event] if favorite_event is not None and action in ("favorite", "undo") else []

    def submit(request: gr.Request, *values: Any) -> tuple[Any, ...]:
        *args, previous = values
        refresh = False
        if queue_receipt is not None:
            expected_receipt = args.pop()
            refresh = expected_receipt != (previous or "")
        # Browser events always have a session. Don't share a fallback identity
        # among independent calls made without a Gradio session.
        session = getattr(request, "session_hash", None) or uuid.uuid4().hex
        target = []
        if action != "undo":
            candidate, note, path = args[:3]
            target = [(candidate or "").strip(), path or ""]
            if action != "favorite":  # The favorite endpoint doesn't accept a note.
                target.append(note)
        encoded = json.dumps([session, previous or "", action, target]).encode()
        key = hashlib.sha256(encoded).hexdigest()
        if action == "undo":
            result = callback(*args, idempotency_key=key)
        elif refresh:
            result = callback(args[0], action, *args[1:], idempotency_key=key, refresh_queue=True)
        else:
            result = callback(args[0], action, *args[1:], idempotency_key=key)
        if result[0] == NO_CONFIRMATION:
            operation = "undo" if action == "undo" else f"{action} on {target[0]}"
            message = (f"{NO_CONFIRMATION} for {operation}. Retry only the same action on this page "
                       "before another change. Otherwise reload and check the saved status.")
            result = (message, *result[1:])
        confirmed = result[0].startswith(("Rated:", "Undo:"))
        queue = result[4]
        updated = _gallery_stamp(queue) if isinstance(queue, list) else gr.skip()
        # The client only needs a new nonce, not the stored request key.
        nonce = hashlib.sha256(key.encode()).hexdigest() if confirmed else gr.skip()
        if note_outputs:
            result = (*result, json.dumps([nonce, *target]) if confirmed else gr.skip())
        if favorite_outputs:
            message = result[0]
            event = gr.skip()
            if isinstance(message, _FavoriteReceipt) and (
                action == "undo" or message.candidate_id == target[0]
            ):
                event = json.dumps([action, message.candidate_id, message.favorite_id, nonce])
            result = (str(message), *result[1:], event)
        if queue_receipt is not None:
            # A timed-out POST may have committed. Leave the displayed selection
            # alone but require a fresh queue on the next successful vote.
            result = (*result, nonce if confirmed and isinstance(queue, list) else None)
        return (*result, updated, nonce)

    button.click(
        fn=submit, inputs=[*inputs, *state, receipt],
        outputs=[*outputs, *note_outputs, *favorite_outputs, *state, stamp, receipt],
        js=_SUBMIT_NOTE_JS if note_outputs else None,
        concurrency_limit=1, concurrency_id="candidate-rating", trigger_mode="once",
    )


REVIEW_SHORTCUTS_JS = """
(() => {
    const buttonByKey = {
        '1': 'like-btn',
        '2': 'neutral-btn',
        '3': 'dislike-btn',
        '4': 'favorite-btn',
    };
    document.addEventListener('keydown', (event) => {
        if (event.repeat || event.defaultPrevented || event.isComposing) return;
        if (event.altKey || event.metaKey || event.shiftKey) return;
        const undo = event.ctrlKey && event.key.toLowerCase() === 'z';
        if (event.ctrlKey && !undo) return;
        const active = document.activeElement;
        if (!active?.closest('#review-order') &&
            (['INPUT', 'TEXTAREA', 'SELECT'].includes(active?.tagName) || active?.isContentEditable)) return;
        const elemId = undo ? 'undo-btn' : buttonByKey[event.key];
        if (!elemId) return;
        const button = document.querySelector(`#${elemId} button`) || document.getElementById(elemId);
        // Gradio keeps inactive tabs in the DOM. Ignore shortcuts there.
        if (!button || button.disabled || !button.getClientRects().length) return;
        if (getComputedStyle(button).visibility !== 'visible') return;
        event.preventDefault();
        button.click();
    });
})();
"""
