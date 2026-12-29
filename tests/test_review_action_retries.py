"""Exercise the actual Gradio bindings, including the browser acknowledgement field."""
import asyncio

import gradio as gr
import httpx
import pytest
from gradio.helpers import special_args
from app.ui.review_order import ReviewOrder

from tests.test_candidate_review_retries import review as review_api


@pytest.fixture(scope="module", params=["workbench", "legacy"])
def screen(request):
    if request.param == "legacy":
        from app.ui import legacy_candidate_review as review
        blocks = review.app
    else:
        from app.ui.tabs import review
        with gr.Blocks() as blocks:
            review.build_review_tab()

    def handler(button_id):
        button, = [b for b in blocks.blocks.values() if b.elem_id == button_id]
        fn, = [f for f in blocks.fns.values() if (button._id, "click") in f.targets]
        return fn

    handler.blocks = blocks
    return review, handler


@pytest.fixture
def requests(monkeypatch, screen):
    module, _ = screen
    responses = []
    sent = []

    def post(url, json, timeout):
        sent.append((url, json.copy()))
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(module, "load_candidate_page",
                        lambda *a, **kw: ([], "Error: test reload", gr.update(), []))
    monkeypatch.setattr(module, "load_folder_choices",
                        lambda *a, **kw: (gr.update(), "no folders", []))
    return sent, responses


def _click(handler, button="like-btn", *, session="browser-a", receipt="", note="ok", candidate="A",
           artifact="A.webp", items=None, queue_receipt=None):
    fn = handler(button)
    if button == "undo-btn":
        args = [0, "candidate", "test", "root"]
    else:
        args = [candidate, note, artifact, 0, "candidate", "test", "root", []]
        if len(fn.inputs) == 12:  # Only the workbench carries its local queue.
            args.append(items or [])
    if len(fn.inputs) in (7, 12):
        assert isinstance(fn.inputs[-3].value, ReviewOrder)
        args.append(ReviewOrder(folder="test"))
    if len(fn.inputs) == len(args) + 2:
        assert isinstance(fn.inputs[-2], gr.State) and fn.inputs[-2] is fn.outputs[-3]
        args.append(receipt if queue_receipt is None else queue_receipt)
    args.append(receipt)
    assert len(args) == len(fn.inputs)
    full = special_args(fn.fn, args, request=gr.Request(session_hash=session))[0]
    out = fn.fn(*full)
    assert len(out) == len(fn.outputs)
    return out


def _ok(kind="liked", replay=False):
    return httpx.Response(200, json={"status": kind},
                          headers={"Idempotency-Replayed": "true"} if replay else {})


@pytest.mark.parametrize("button,status", [
    ("like-btn", "liked"), ("undo-btn", "undone"), ("favorite-btn", "favorited"),
])
def test_lost_api_and_browser_replies_reuse_the_same_action(screen, requests, button, status):
    _, handler = screen
    sent, replies = requests
    replies.extend([httpx.ReadTimeout("reply lost"), _ok(status, True), _ok(status, True), _ok(status)])
    failed = _click(handler, button)
    assert failed[0].startswith("Error")
    assert "idempotency_key" in sent[0][1]
    assert failed[-1] == gr.skip()
    assert "No confirmation for " in failed[0]
    _check_failure_outputs(handler(button), failed)
    confirmed = _click(handler, button)
    # Lost browser reply as well. The browser still sends the old receipt.
    again = _click(handler, button)
    assert sent[0] == sent[1] == sent[2]
    assert 1 <= len(sent[0][1]["idempotency_key"]) <= 128
    assert isinstance(confirmed[-1], str) and confirmed[-1] == again[-1] and confirmed[-1]
    _click(handler, button, receipt=confirmed[-1])
    assert sent[3][1]["idempotency_key"] != sent[0][1]["idempotency_key"]


def _check_failure_outputs(fn, failed):
    for component, value in zip(fn.outputs[1:], failed[1:], strict=True):
        if len(fn.inputs) in (7, 12) and component is fn.outputs[-3]:
            assert isinstance(component, gr.State)
            assert value is None  # Invalidate local advances without changing the visible queue.
        else:
            assert value == gr.skip()


def test_retry_is_scoped_to_one_session_target_and_intent(screen, requests):
    _, handler = screen
    sent, replies = requests
    replies.extend([httpx.ReadTimeout("ambiguous")] * 7)
    _click(handler)
    _click(handler, session="browser-b")
    _click(handler, candidate="B")
    _click(handler, artifact="other.webp")
    _click(handler, note="new choice")
    _click(handler, "dislike-btn")
    _click(handler, "undo-btn")
    assert len({body["idempotency_key"] for _, body in sent}) == 7
    assert sent[0][1]["note"] == "ok"
    assert sent[0][1]["expected_artifact_path"] == "A.webp"


def test_all_buttons_share_one_browser_receipt_and_queue(screen):
    module, handler = screen
    like = handler("like-btn")
    receipt = like.inputs[-1]
    assert isinstance(receipt, gr.Textbox) and receipt.visible is False
    for name in ("neutral-btn", "dislike-btn", "favorite-btn", "like-btn", "undo-btn"):
        fn = handler(name)
        assert fn.inputs[-1] is receipt and fn.outputs[-1] is receipt
        if len(like.inputs) == 12:
            assert fn.inputs[-2] is like.inputs[-2] is fn.outputs[-3]
            # Order state follows the 13 review outputs, before the optional note receipt.
            assert fn.inputs[-3] is like.inputs[-3] is fn.outputs[13]
        assert fn.concurrency_limit == 1 and fn.concurrency_id == "candidate-rating"
        assert fn.trigger_mode == "once"
    assert "event.repeat" in module.REVIEW_SHORTCUTS_JS


def test_workbench_only_advances_locally_when_the_receipts_match(screen, requests, monkeypatch):
    module, handler = screen
    _, replies = requests
    replies.extend([_ok(), _ok(), _ok()])
    reloads = []
    rows = [{"candidate_id": cid, "artifact_path": ""} for cid in "ABC"]

    def load(*args, **kwargs):
        reloads.append(True)
        return [], "Refreshed", gr.update(), [rows[2]]

    monkeypatch.setattr(module, "load_candidate_page", load)
    monkeypatch.setattr(module, "safe_preview_path", lambda path: None)
    workbench = hasattr(module, "_apply_local_rating")
    first = _click(handler, items=rows)
    assert first[5] == ("B" if workbench else "C")
    if workbench:
        assert first[-3] == first[-1] and first[-1]
    second = _click(handler, items=rows, receipt=first[-1], candidate="B", artifact="B.webp")
    assert second[5] == "C"
    assert len(reloads) == (0 if workbench else 2)
    # A lost browser response leaves the server ahead of the displayed receipt.
    stale = _click(handler, items=rows, receipt=first[-1], queue_receipt=second[-1])
    assert stale[5] == "C" and stale[2] == "Refreshed"
    assert len(reloads) == (1 if workbench else 3)


def test_conflict_never_advances_or_retries_with_new_key(screen, requests, monkeypatch):
    module, handler = screen
    sent, replies = requests
    replies.append(httpx.Response(409, json={"detail": {"error": "idempotency_conflict"}}))
    monkeypatch.setattr(module, "safe_preview_path", lambda path: pytest.fail("unverified preview"))
    out = _click(handler, artifact="file#name.webp")
    assert "409" in out[0] and "idempotency_conflict" in out[0]
    assert out[7] == gr.skip()
    assert len(sent) == 1 and out[5] == gr.skip() and out[-1] == gr.skip()


def _page_loader(blocks, rate):
    page, = [f for f in blocks.fns.values() if any(i == rate.inputs[3]._id for i, _ in f.targets)]
    if len(rate.inputs) == 12:
        return page, ("folder", "candidate", ReviewOrder(), "", 0)
    return page, (0, "candidate", "folder")


def test_late_failure_cannot_pair_an_old_id_with_a_newer_preview(screen, monkeypatch):
    module, handler = screen
    blocks = handler.blocks
    rate = handler("like-btn")
    gallery = rate.outputs[1]
    select, = [f for f in blocks.fns.values() if (gallery._id, "select") in f.targets]
    page, page_args = _page_loader(blocks, rate)
    rows = [{"candidate_id": x, "artifact_path": x + ".gif"} for x in ("A", "B")]
    monkeypatch.setattr(module, "safe_preview_path", lambda path: path)
    monkeypatch.setattr(module, "load_candidate_page", lambda *a, **kw: ([], "ok", gr.update(), rows))
    stamp = page.fn(*page_args)[-1]
    visible = {}

    def render(outputs, payload):
        for field, value in zip(outputs, payload, strict=True):
            if value != gr.skip():
                visible[field._id] = value

    def select_b_before_timeout(*args, **kwargs):
        event = gr.SelectData(gallery, {"index": 1, "value": None})
        values = special_args(select.fn, [rows, stamp], event_data=event)[0]
        render(select.outputs, select.fn(*values))
        raise httpx.ReadTimeout("A failed after B was selected")

    monkeypatch.setattr(httpx, "post", select_b_before_timeout)
    failure = _click(handler, artifact="A.gif", items=rows)
    render(rate.outputs, failure)
    assert "No confirmation" in failure[0]
    assert [visible[rate.outputs[i]._id] for i in (5, 7, 8)] == ["B", "B.gif", "B.gif"]
    _check_failure_outputs(rate, failure)


@pytest.mark.parametrize("committed", [True, False])
def test_score_a_then_b_after_timeout_uses_the_actual_pending_queue(
    screen, review_api, monkeypatch, tmp_path, committed,
):
    """The first API request might have committed. A second vote must not guess."""
    from gradio.state_holder import SessionState

    module, handler = screen
    client, conn, _, _ = review_api
    state = SessionState(handler.blocks)
    request = gr.Request(session_hash="first-tab")
    like, neutral = handler("like-btn"), handler("neutral-btn")
    rows = [{"candidate_id": x, "artifact_path": str(tmp_path / f"{x}.gif")} for x in "AB"]
    state[like.outputs[4]._id] = rows
    reloads = []

    def post(url, json, timeout):
        path = httpx.URL(url).path
        if "/A/" in path:
            if committed:
                assert client.post(path, json=json).status_code == 200
            raise httpx.ReadTimeout("lost")
        return client.post(path, json=json)

    def load_pending(*args, **kwargs):
        reloads.append(True)
        pending = conn.execute("SELECT * FROM candidate_gifs WHERE status='candidate' ORDER BY candidate_id")
        return [], "ok", gr.update(), [dict(row) for row in pending]

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(module, "safe_preview_path", lambda path: None)
    monkeypatch.setattr(module, "load_candidate_page", load_pending)
    monkeypatch.setattr(module, "load_folder_choices", lambda *a, **kw: (gr.update(), "done", []))

    async def click(fn, row):
        args = [row["candidate_id"], "", row["artifact_path"], 0, "candidate", None, "root"]
        args += [None] * (len(fn.inputs) - len(args) - 1) + [""]
        raw = await handler.blocks.process_api(fn, args, state=state, request=request,
                                               session_hash=request.session_hash)
        return raw["data"]

    async def run():
        failed = await click(like, rows[0])
        assert "No confirmation" in failed[0]
        assert not reloads and state[like.outputs[4]._id] == rows
        success = await click(neutral, rows[1])
        assert success[0] == "Rated: neutral"
        assert success[5] == ("" if committed else "A")
        assert len(reloads) == 1
        assert "like" in failed[0] and "A" in failed[0]
        assert "A.gif" not in failed[0] and str(tmp_path) not in failed[0]

    asyncio.run(run())
    assert [tuple(r) for r in conn.execute("SELECT candidate_id,status FROM candidate_gifs ORDER BY candidate_id")] == [
        ("A", "liked" if committed else "candidate"), ("B", "neutral"),
    ]


def test_favorite_key_ignores_unused_note_but_binds_the_path(screen, requests):
    _, handler = screen
    sent, replies = requests
    replies.extend([httpx.ReadTimeout("ambiguous")] * 3)
    _click(handler, "favorite-btn", note="first text")
    _click(handler, "favorite-btn", note="edited after timeout")
    _click(handler, "favorite-btn", artifact="B.webp")
    assert sent[0] == sent[1]
    assert sent[0][1]["idempotency_key"] != sent[2][1]["idempotency_key"]


def test_replayed_rating_does_not_overwrite_a_newer_server_state(screen, requests):
    _, handler = screen
    _, responses = requests
    responses.append(_ok(replay=True))
    items = [{"candidate_id": x, "status": "candidate", "artifact_path": ""} for x in ("A", "B")]
    result = _click(handler, items=items)
    assert result[0].startswith("Rated:")
    assert result[4] == []  # API reload, not the optimistic local queue.
    assert items[0]["status"] == "candidate"


@pytest.mark.parametrize("button,expected", [("like-btn", "liked"), ("favorite-btn", "candidate")])
def test_buttons_retry_committed_rating_and_undo_after_connection_reopen(
    screen, review_api, monkeypatch, tmp_path, button, expected,
):
    module, handler = screen
    client, conn, reopen, effects = review_api
    replies = []
    drop = True

    def send(url, json, timeout):
        nonlocal drop
        response = client.post(httpx.URL(url).path, json=json)
        replies.append((response.status_code, response.headers.get("Idempotency-Replayed")))
        if drop:
            drop = False
            raise httpx.ReadTimeout("server committed before the connection closed")
        return response

    def load_page(*args, **kwargs):
        rows = conn.execute(
            "SELECT candidate_id, status, artifact_path FROM candidate_gifs ORDER BY candidate_id"
        )
        return [], "Refreshed", gr.update(), [dict(row) for row in rows]

    monkeypatch.setattr(httpx, "post", send)
    monkeypatch.setattr(module, "load_candidate_page", load_page)
    monkeypatch.setattr(module, "load_folder_choices", lambda root: (gr.update(), "no folders", []))
    assert client.post("/api/candidates/B/feedback", json={"rating": "neutral"}).status_code == 200
    artifact = str(tmp_path / "A.gif")
    lost = _click(handler, button, artifact=artifact)
    assert "Error" in lost[0] and lost[5] == gr.skip()
    conn = reopen()
    assert conn.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] == 2
    saved = _click(handler, button, artifact=artifact)
    assert saved[0].startswith("Rated:") and saved[4][0]["status"] == expected
    assert conn.execute("SELECT COUNT(*) FROM favorite_gifs").fetchone()[0] == int(button == "favorite-btn")
    drop = True
    undo = _click(handler, "undo-btn", receipt=saved[-1])
    assert "Error" in undo[0]
    conn = reopen()
    restored = _click(handler, "undo-btn", receipt=saved[-1])
    assert restored[0] == "Undo: undone"
    assert [item["status"] for item in restored[4]] == ["candidate", "neutral"]
    assert replies == [(200, None), (200, "true")] * 2
    # A delayed duplicate from the previous page must not resurrect the vote.
    late = _click(handler, button, artifact=artifact)
    assert replies[-1] == (200, "true")
    assert late[4][0]["status"] == "candidate"
    assert not conn.execute("SELECT 1 FROM favorite_gifs").fetchone()
    assert effects == ["vector", "learning"] * 2 + ["learning"]
    rows = conn.execute("SELECT target_id, undone_at IS NOT NULL FROM preference_events")
    assert sorted(tuple(row) for row in rows) == [("A", 1), ("B", 0)]


@pytest.mark.parametrize("next_exists", [True, False])
def test_gradio_lost_page_response_retries_the_original_displayed_file(
    screen, review_api, monkeypatch, tmp_path, next_exists,
):
    """Gradio's server-side state has advanced, but the browser still shows A."""
    from gradio.state_holder import SessionState
    module, handler = screen
    client, conn, _, _ = review_api
    calls = []

    def post(url, json, timeout):
        response = client.post(httpx.URL(url).path, json=json)
        calls.append((json, response.status_code, response.headers.get("Idempotency-Replayed")))
        return response

    displayed = str(tmp_path / "A.gif")
    following = {"candidate_id": "B", "artifact_path": str(tmp_path / "B.gif")}
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(module, "safe_preview_path", lambda path: None)
    monkeypatch.setattr(module, "load_candidate_page",
                        lambda *a, **kw: ([], "Next", gr.update(), [following] if next_exists else []))
    monkeypatch.setattr(module, "load_folder_choices", lambda *a, **kw: (gr.update(), "done", []))
    fn = handler("like-btn")
    state = SessionState(handler.blocks)
    assert isinstance(fn.inputs[2], gr.Textbox)
    request = gr.Request(session_hash="first-tab")

    async def click():
        inputs = ["A", "ok", displayed, 0, "candidate", None, "root", None]
        inputs += [None] * (len(fn.inputs) - len(inputs) - 1)
        return await handler.blocks.process_api(
            fn, [*inputs, ""], state=state, request=request, session_hash=request.session_hash,
        )

    async def lose_then_replay():
        first = await click()
        assert first["data"][5] == ("B" if next_exists else "")
        return await click()

    reply = asyncio.run(lose_then_replay())
    assert calls[0][0] == calls[1][0]
    assert calls[0][1:] == (200, None) and calls[1][1:] == (200, "true")
    assert reply["data"][5] == ("B" if next_exists else "")
    assert conn.execute("SELECT COUNT(*) FROM preference_events").fetchone()[0] == 1


def test_gallery_never_selects_new_item_at_old_browser_index(screen, monkeypatch):
    module, handler = screen
    blocks = handler.blocks
    rate = handler("like-btn")
    gallery = rate.outputs[1]
    select, = [f for f in blocks.fns.values() if (gallery._id, "select") in f.targets]
    before = [{"candidate_id": k, "artifact_path": k + ".gif"} for k in ("A", "B")]
    after = before[1:]
    monkeypatch.setattr(module, "load_candidate_page",
                        lambda *a, **kw: ([], "loaded", gr.update(), before))
    page, page_args = _page_loader(blocks, rate)
    loaded = page.fn(*page_args)
    assert loaded[3] == before
    event = gr.SelectData(gallery, {"index": 0, "value": None})

    def choose(state):
        assert select.inputs[1] is page.outputs[-1] is rate.outputs[-2]
        inputs = [state, loaded[-1]]
        return select.fn(*special_args(select.fn, inputs, event_data=event)[0])

    assert choose(before)[0] == "A"
    for changed in (after, before[::-1], [{**before[0], "artifact_path": "other.gif"}, *after]):
        selection = choose(changed)
        assert not selection[0] and not selection[3] and "reload" in selection[1].lower()
    # Rows without a file don't render a gallery tile and cannot consume its index.
    before.insert(0, {"candidate_id": "no-file"})
    loaded = page.fn(*page_args)
    assert choose(before)[0] == "A"


@pytest.mark.parametrize("cross_folder", [True, False])
def test_folder_boundary_retries_are_valid_and_undo_restores_choices(
    screen, review_api, monkeypatch, tmp_path, cross_folder,
):
    """Use real Gradio preprocessing, folder discovery, status queries and writes."""
    from gradio.state_holder import SessionState
    from PIL import Image
    from app.services.gif_naming import parse_clip_filename

    module, handler = screen
    client, conn, _, _ = review_api
    root = tmp_path / "exports"
    alpha, beta = (str(root / name) for name in ("alpha", "beta"))
    for cid, folder in [("A", alpha)] + ([("B", beta)] if cross_folder else []):
        path = root / folder / (cid + ".gif")
        path.parent.mkdir(parents=True)
        Image.new("RGB", (18, 18), "lime").save(path)
        start, end = parse_clip_filename(path)
        conn.execute("UPDATE candidate_gifs SET artifact_path=?, start_sec=?, end_sec=? WHERE candidate_id=?",
                     (str(path), start, end, cid))
    conn.commit()
    calls = []

    def post(url, json, timeout):
        response = client.post(httpx.URL(url).path, json=json)
        calls.append((response.status_code, response.headers.get("Idempotency-Replayed")))
        return response

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "get", lambda url, params, timeout: client.get(httpx.URL(url).path, params=params))
    blocks = handler.blocks
    state = SessionState(blocks)
    request = gr.Request(session_hash="tab-1")
    rate, undo = handler("like-btn"), handler("undo-btn")
    dropdown = rate.inputs[5]
    loader, = [f for f in blocks.fns.values() if f.outputs and f.outputs[0] is dropdown]
    select, = [f for f in blocks.fns.values() if any(i == dropdown._id for i, _ in f.targets)]

    async def call(fn, args):
        reply = await blocks.process_api(fn, args.copy(), state=state, request=request,
                                         session_hash=request.session_hash)
        return reply["data"]

    async def run():
        inputs = [str(root), "candidate"] if len(loader.outputs) > 4 else [str(root)]
        loaded = await call(loader, inputs + [None] * (len(loader.inputs) - len(inputs)))
        select_inputs = [alpha, "candidate"] + [None] * (len(select.inputs) - 2)
        if loaded[0]["value"] is None:
            await call(select, select_inputs)
        else:
            assert state[rate.outputs[4]._id][0]["candidate_id"] == "A"
        args = ["A", "", str(root / "alpha/A.gif"), 0, "candidate", alpha, str(root), None]
        args += [None] * (len(rate.inputs) - len(args) - 1) + [""]
        first = await call(rate, args)
        assert "Reload this folder" not in first[6]
        assert first[5] == ("B" if cross_folder else "")
        retry = await call(rate, args)
        assert "previously saved" in retry[0]
        assert retry[5] == first[5]
        assert dropdown.allow_custom_value is False
        undo_args = [0, "candidate", retry[9]["value"], str(root)]
        undo_args += [None] * (len(undo.inputs) - len(undo_args) - 1) + [retry[-1]]
        await call(undo, undo_args)
        after = await call(undo, undo_args)
        assert after[0] == "Undo: undone"
        assert {value for _, value in state[dropdown._id].choices} == ({alpha, beta} if cross_folder else {alpha})
        if cross_folder:
            assert (await call(select, select_inputs))[4] == "A"
        else:
            assert after[5] == "A"
        if len(rate.inputs) == 12:
            assert after[12] == (2 if cross_folder else 1)

    asyncio.run(run())
    assert calls == [(200, None), (200, "true")] * 2
    assert conn.execute("SELECT COUNT(*) FROM preference_events WHERE undone_at IS NOT NULL").fetchone()[0] == 1


def test_gallery_does_not_keep_an_independent_enlarged_selection(screen):
    _, handler = screen
    assert not handler("like-btn").outputs[1].allow_preview


@pytest.mark.parametrize("status", ["all", "favorited"])
def test_rerating_a_favorite_uses_the_server_effective_status(status, monkeypatch):
    from app.ui.tabs import review

    favorites = [{"candidate_id": x, "status": "favorited", "artifact_path": x + ".gif"} for x in ("A", "B")]
    monkeypatch.setattr(review, "safe_preview_path", lambda path: None)
    result = review.rate_and_advance(
        "A", "dislike", "", "A.gif", 0, status, "folder", "root", [], favorites,
        _submit_action=lambda *_: "Rated: disliked",
        _load_page=lambda *a, **kw: pytest.fail("rating should keep the local queue"),
    )
    assert result[4] == favorites
    assert result[5] == "B"


def test_ordinary_rerating_removes_an_item_from_the_previous_filter():
    from app.ui.tabs import review

    items = [{"candidate_id": x, "status": "neutral"} for x in ("A", "B")]
    remaining, selected = review._apply_local_rating(items, "A", "like", "neutral")
    assert remaining == items[1:]
    assert selected == items[1]
