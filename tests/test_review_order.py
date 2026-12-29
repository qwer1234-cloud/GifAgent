"""Folder order changes what is visible, never the stored feedback or candidate score."""
from copy import deepcopy

import gradio as gr
import httpx
import pytest

from app.ui.review_order import RECOMMENDED, TIME, ReviewOrder, recommend
from app.ui.tabs import review


def rows():
    return [
        dict(candidate_id=cid, status="candidate", final_score=score, start_sec=i, end_sec=i+1,
             artifact_path=f"folder/{cid}.gif", source_run_candidate_id=cid)
        for i, (cid, score) in enumerate(zip("ABCDEF", [0.71, 0.9, None, 0.8, 0.7, 0.8], strict=True))
    ]


def memory():
    return {"memory": {"preserved": 3, "history_size": 18, "suggestions": [
        {"candidate_id": x["candidate_id"], "score": x["final_score"],
         "channels": ["text"], "delta": 0.04 if x["candidate_id"] == "E" else 0.0}
        for x in reversed(rows())
    ]}}


def test_review_has_explicit_timeline_default_and_order_toggle():
    from app.ui.tabs.review import build_review_tab

    with gr.Blocks():
        ui = build_review_tab()
    assert ui["review_order"].value == "timeline"
    assert ui["review_order"].elem_id == "review-order"
    assert ui["review_order"].choices == [("时间顺序", "timeline"), ("推荐优先", "recommended")]


def ids(items):
    return "".join(t["candidate_id"] for t in items)


def test_only_apply_valid_folder_memory_to_scored_tail_without_changing_the_rows():
    page = rows()
    original = deepcopy(page)
    calls = []

    def read(cid):
        calls.append(cid)
        return memory()["memory"]

    order, detail = recommend(page, read)
    assert calls == ["B"]
    assert "".join(order) == "BDFEAC"  # D/F tie stays chronological, missing C stays last.
    assert "保留原分前三" in detail and "缺分" in detail
    assert page == original


@pytest.mark.parametrize("fault", [
    "timeout", "unavailable", "corrupt", "duplicate", "missing", "other-folder", "score",
    "unbounded", "nan", "truncated", "empty", "inactive", "wrong-lock",
])
def test_partial_foreign_or_unavailable_memory_keeps_stable_original_scores(fault):
    report = memory()["memory"]
    suggestions = report["suggestions"]
    if fault == "duplicate":
        suggestions.append(suggestions[0])
    elif fault == "missing":
        suggestions.pop()
    elif fault == "other-folder":
        suggestions[0]["candidate_id"] = "not-here"
    elif fault == "score":
        suggestions[0]["score"] = .1
    elif fault in ("unbounded", "nan"):
        suggestions[1]["delta"] = 1 if fault == "unbounded" else float("nan")
    elif fault == "truncated":
        report["truncated"] = True
    elif fault == "wrong-lock":
        report["preserved"] = 0
    elif fault == "empty":
        report["history_size"] = 0
    elif fault == "inactive":
        for entry in suggestions:
            entry["channels"] = []

    def fetch(cid):
        if fault == "timeout":
            raise httpx.ReadTimeout("offline")
        if fault == "unavailable":
            raise OSError("offline")
        return {} if fault == "corrupt" else report

    order, detail = recommend(rows(), fetch)
    assert "".join(order) == "BDFAEC"
    assert "按原分" in detail


def test_missing_scores_and_large_or_short_folders_never_drop_candidates():
    fail = lambda _: pytest.fail("no memory request needed")
    bad = [None, "0.9", float("nan"), float("-inf"), True, float("inf")]
    page = [dict(row, final_score=s) for row,s in zip(rows(), bad, strict=True)]
    assert recommend(page, fail)[0] == tuple("ABCDEF")
    assert recommend(rows()[:4], fail)[0] == tuple("BDAC")
    many = [dict(candidate_id=str(i), final_score=i/300) for i in range(300)]
    assert recommend(many, fail)[0] == tuple(str(i) for i in reversed(range(300)))


def test_switch_and_resume_reuse_cards_and_memory_with_undo_and_filter(monkeypatch):
    page = rows()
    original = deepcopy(page)
    cards = [(r["artifact_path"], r["candidate_id"]) for r in page]
    queries = []

    def get(url, params, timeout):
        queries.append(url)
        assert url.endswith("/api/workbench/candidates/B/agent-memory")
        assert params == {"preserve_top3": True}
        return httpx.Response(200, request=httpx.Request("GET", url), json=memory())

    monkeypatch.setattr(review.httpx, "get", get)
    monkeypatch.setattr(review.httpx, "post", lambda *a, **k: pytest.fail("unexpected write"))
    monkeypatch.setattr(review, "_candidate_gallery", lambda *_: pytest.fail("already cached"))
    state = ReviewOrder()
    _, items, selection, state, _ = review._ordered_view(state, page, cards, "folder", "candidate")
    assert ids(items) == "ABCDEF" and selection[0] == "A" and not queries

    def change(mode, visible, current, selected):
        result = review._switch_order(mode, visible, current, selected, "folder",
                                      "candidate", review._gallery_stamp(visible))
        gallery, _, _, ordered, cid, _, preview, artifact, preload, new, control = result
        assert control["value"] == mode and control["interactive"]
        assert gallery["value"][gallery["selected_index"]][1] == cid
        assert "".join(c[1] for c in gallery["value"]) == ids(ordered)
        assert preview == artifact == f"folder/{cid}.gif"
        return ordered, new, cid, preload

    ordered, state, cid, preload = change(RECOMMENDED, items, state, "D")
    assert (ids(ordered), cid, preload) == ("BDFEAC", "B", "folder/D.gif")
    timeline, state, cid, preload = change(TIME, ordered, state, "E")
    assert (ids(timeline), cid, preload) == ("ABCDEF", "D", "folder/E.gif")
    ordered, state, cid, _ = change(RECOMMENDED, timeline, state, "D")
    assert cid == "E"
    # Rate the suspended timeline bookmark in the recommendation view.
    pending, successor = review._apply_local_rating(ordered, "D", "like", "candidate")
    state, pending, cid = state.display(pending, "folder", "candidate", advance=successor["candidate_id"])
    assert (ids(pending),cid) == ("BFEAC", "F")
    state, visible, cid = state.display(pending, "folder", "candidate", switch=TIME)
    assert (ids(visible), cid) == ("ABCEF", "E")
    state, visible, cid = state.display(visible, "folder", "candidate", switch=RECOMMENDED)
    assert (ids(visible), cid) == ("BFEAC", "F")
    state, visible, cid = state.display(page, "folder", "candidate", undo=True)
    assert (ids(visible), cid) == ("BDFEAC", "D")
    rated = [dict(t, status="liked") for t in page]
    _, shown, _, state, control = review._ordered_view(state, rated, cards, "folder", "liked")
    assert shown == rated and control["value"] == TIME and control["interactive"] is False
    state, pending, cid = state.display(page, "folder", "candidate")
    assert (ids(pending), cid) == ("BDFEAC", "D")
    assert len(queries) == 1 and page == original


def test_folder_change_resets_both_bookmarks_and_stale_switch_cannot_replace_queue():
    other = [dict(candidate_id=c, artifact_path=c+".webp", final_score=i) for i,c in enumerate("GHI")]
    state, p, _ = ReviewOrder().display(rows()[:3], "a", "candidate")
    state, p, _ = state.remember("C").display(p, "a", "candidate", switch=RECOMMENDED)
    state, selected, cid = state.display(other, "b", "candidate", advance="G")
    assert ids(selected) == "IHG" and cid == "I"
    assert not state.time_cursor and set(state.recommended) == set("GHI")
    for folder, stamp in (("a",review._gallery_stamp(selected)), ("b",review._gallery_stamp(p))):
        stale = review.with_gallery_stamp(review._switch_order)(
            TIME, selected, state, "I", folder, "candidate", stamp,
        )
        assert stale[0] == stale[3] == stale[4] == stale[9] == stale[-1] == gr.skip()
        assert stale[10]["value"] == RECOMMENDED


def test_ordered_action_keeps_selected_path_local_advance_and_restores_undone_id(monkeypatch):
    page = rows()
    state, visible, _ = ReviewOrder().display(page[:4], "folder", "candidate", switch=RECOMMENDED)
    assert ids(visible) == "BDAC"
    submitted = []
    monkeypatch.setattr(review, "_candidate_display_path", lambda row: row["artifact_path"])
    monkeypatch.setattr(review, "submit_review_action",
                        lambda *args, **kwargs: submitted.append((args,kwargs)) or "Rated: liked")
    result = review._ordered_action(review.rate_and_advance)(
        "D", "like", "note", "folder/D.gif", 0, "candidate", "folder", "root", [], visible,
        state, idempotency_key="intent",
    )
    assert submitted == [(("D", "like", "note", "folder/D.gif"), {"idempotency_key": "intent"})]
    assert ids(result[4]) == "BAC" and result[5] == "A" and result[8] == "folder/A.gif"
    assert result[11] == "folder/C.gif" and result[1]["selected_index"] == 1
    monkeypatch.setattr(review, "undo_last_action", lambda **kw: "Undo: undone")
    monkeypatch.setattr(review, "load_folder_choices", lambda *_: (
        gr.update(choices=[("folder","folder")],value="folder"), "", [{"folder":"folder"}], 1))
    monkeypatch.setattr(review, "load_candidate_page", lambda *a,**kw: (
        review._candidate_gallery(page[:4]), "", gr.update(), page[:4]))
    undo = review._ordered_action(review.undo_and_refresh, undo=True)(
        0, "candidate", "folder", "root", result[-2], idempotency_key="undo",
    )
    assert ids(undo[4]) == "BDAC" and undo[5] == "D" and undo[8] == "folder/D.gif"
    assert undo[9] == "folder/A.gif" and undo[1]["selected_index"] == 1


def test_explicit_rescan_reloads_order_and_cards_with_same_ids_and_resumes_selection(monkeypatch):
    pending = rows()[:4]
    state, _, _ = ReviewOrder().display(pending, "folder", "candidate", switch=RECOMMENDED)
    refreshed = [dict(r) for r in reversed(pending)]
    refreshed[-1].update(final_score=0.99, artifact_path="folder/new_A.webp")
    refreshed[0].update(start_sec=0., end_sec=0.5)
    cards = [(r["artifact_path"],r["candidate_id"]) for r in refreshed]
    monkeypatch.setattr(review, "load_candidate_page", lambda *a, **kw: (cards,"fresh",gr.update(),refreshed))
    result = review._load_ordered_page("folder", "candidate", state, "A")
    assert ids(result[3]) == "ABDC"
    assert result[4] == "A" and result[6] == result[7] == "folder/new_A.webp"
    assert result[0]["value"][0][0] == "folder/new_A.webp"
    assert "".join(result[9].timeline) == "DCBA"
    assert result[9].mode == RECOMMENDED


@pytest.mark.parametrize("field,value", [("final_score", 0.97), ("artifact_path", "folder/new_A.webp"),
                                          ("start_sec", -0.25)])
def test_changed_inputs_invalidate_stale_order_while_unchanged_undo_keeps_it(monkeypatch, field, value):
    history = []
    page = rows()

    def get(*args,**kwargs):
        history.append(True)
        return httpx.Response(200, request=httpx.Request("GET",args[0]), json=memory())

    monkeypatch.setattr(review.httpx, "get", get)
    state, visible, _ = ReviewOrder().display(page, "folder", "candidate", switch=RECOMMENDED)
    shortened, _ = review._apply_local_rating(visible, "E", "skip", "candidate")
    state, shortened, _ = state.display(shortened, "folder", "candidate")
    state, time, _ = state.display(shortened, "folder", "candidate", switch=TIME)
    assert ids(time) == "ABCDF"
    state, shown, _ = state.display(time,"folder","candidate",switch=RECOMMENDED)
    assert ids(shown) == "BDFAC"
    state, shown, cid = state.display(page, "folder", "candidate", undo=True)
    assert ids(shown) == "BDFEAC" and cid == "E" and len(history) == 1
    changed = deepcopy(page)
    changed[0][field] = value
    cards = [(r["artifact_path"], r["candidate_id"]) for r in changed]
    monkeypatch.setattr(review, "load_candidate_page", lambda *a, **kw: (cards, "", gr.update(), changed))
    shown = review._load_ordered_page("folder", "candidate", state, "E")[3]
    assert len(history) == 2
    assert ids(shown) == ("ABDFEC" if field == "final_score" else "BDFEAC")


def test_last_rating_advances_to_first_recommendation_of_next_folder(monkeypatch):
    one = rows()[:1]
    state, _, _ = ReviewOrder().display(one, "folder", "candidate", switch=RECOMMENDED)
    following = [dict(r, artifact_path="next/" + r["candidate_id"] + ".gif") for r in rows()[1:5]]
    folders = [{"folder": "folder"}, {"folder": "next"}]
    monkeypatch.setattr(review, "_candidate_display_path", lambda item: item["artifact_path"])
    monkeypatch.setattr(review, "submit_review_action", lambda *a, **kw: "Rated: liked")
    monkeypatch.setattr(review, "load_folder_choices", lambda *_: (gr.update(), "ok", folders[1:], 1))

    def load(*args, folder, **kwargs):
        pending = following if folder == "next" else []
        return review._candidate_gallery(pending), "", gr.update(), pending

    following[2]["final_score"] = 0.97
    monkeypatch.setattr(review, "load_candidate_page", load)
    result = review._ordered_action(review.rate_and_advance)(
        "A", "like", "", "folder/A.gif", 0, "candidate", "folder", "root", folders, one, state,
        idempotency_key="last",
    )
    assert result[9]["value"] == "next" and ids(result[4]) == "DBEC"
    assert result[5] == "D" and result[8] == "next/D.gif" and result[11] == "next/B.gif"
    assert result[1]["selected_index"] == 0 and result[-1]["value"] == RECOMMENDED
    assert result[-2].timeline == tuple("BCDE")
