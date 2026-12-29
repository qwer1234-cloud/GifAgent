"""An acknowledged favorite is distinct from the auto-advanced review selection."""
import json
import sqlite3
from pathlib import Path
from urllib.parse import unquote

import gradio as gr
import httpx
import pytest

from app.services.favorites import FavoriteService
from app.ui.tabs import review as ui
from tests.test_candidate_review_retries import RATE, UNDO, review as library
from tests.test_clip_editor_context import _run_page
from tests.test_review_action_retries import _click, screen


FAVORITE = "/api/candidates/A/favorite"
HEADER = "X-GifAgent-Favorite-Id"


def test_favorite_headers_follow_the_actual_row_across_replay_and_recreation(library):
    client, db, restart, effects = library
    intent = {"idempotency_key": "first"}
    original = client.post(FAVORITE, json=intent)
    first = original.headers[HEADER]
    assert first == db.execute("SELECT favorite_id FROM favorite_gifs").fetchone()[0]
    assert set(original.json()) == {"candidate_id", "status", "full_path"}
    db = restart()
    assert client.post(FAVORITE, json=intent).headers[HEADER] == first
    assert client.post(FAVORITE, json={"idempotency_key": "duplicate"}).headers[HEADER] == first
    assert db.execute("SELECT count(*) FROM preference_events").fetchone()[0] == 1
    # A manual note can be identical to the marker. It never identifies the owner.
    client.post(RATE, json={"rating": "like", "note": "favorite"}).raise_for_status()
    same = client.post(UNDO, json={})
    assert same.headers[HEADER] == first and same.json()["candidate_id"] == "A"
    undo_key = {"idempotency_key": "undo"}
    undone = client.post(UNDO, json=undo_key)
    assert undone.headers[HEADER] == ""
    assert HEADER not in client.post(FAVORITE, json=intent).headers
    second = client.post(FAVORITE, json={"idempotency_key": "second"}).headers[HEADER]
    assert second != first
    before = effects.copy()
    replay = client.post(FAVORITE, json=intent)
    assert replay.json() == original.json()
    assert replay.headers["Idempotency-Replayed"] == "true" and HEADER not in replay.headers
    old_undo = client.post(UNDO, json=undo_key)
    assert old_undo.json() == undone.json() and old_undo.headers[HEADER] == second
    assert db.execute("SELECT favorite_id FROM favorite_gifs").fetchone()[0] == second
    assert effects == before


def test_legacy_ids_round_trip_but_a_receipt_without_an_id_cannot_pin_a_new_row(library, tmp_path):
    client, db, _, _ = library
    old = "旧 ID & 50%"
    db.execute("INSERT INTO favorite_gifs(favorite_id,candidate_id,full_path) VALUES (?, 'A', ?)",
               (old, str(tmp_path / "A.gif")))
    db.commit()
    intent = {"idempotency_key": "old-version"}
    original = client.post(FAVORITE, json=intent)
    assert unquote(original.headers[HEADER]) == old
    # Simulate the format written by the preceding release.
    db.execute("UPDATE preference_action_receipts SET response_json=?", (json.dumps(original.json()),))
    db.commit()
    replay = client.post(FAVORITE, json=intent)
    assert replay.json() == original.json() and replay.headers["Idempotency-Replayed"] == "true"
    assert HEADER not in replay.headers


def test_optional_lookup_failure_does_not_change_a_committed_write_or_replay(library, monkeypatch):
    client, db, _, effects = library

    def unavailable(self, candidate_id):
        raise sqlite3.OperationalError("temporary read failure")

    monkeypatch.setattr(FavoriteService, "current_id", unavailable)
    intent = {"idempotency_key": "save"}
    original = client.post(FAVORITE, json=intent)
    assert original.status_code == 200 and original.headers[HEADER]
    replay = client.post(FAVORITE, json=intent)
    assert replay.status_code == 200 and replay.json() == original.json()
    assert replay.headers["Idempotency-Replayed"] == "true" and HEADER not in replay.headers
    for _ in range(2):
        undo = client.post(UNDO, json={"idempotency_key": "undo"})
        assert undo.status_code == 200 and undo.json()["status"] == "undone"
        assert HEADER not in undo.headers
    assert effects == ["vector", "learning", "learning"]
    assert not db.execute("SELECT 1 FROM favorite_gifs").fetchone()
    assert db.execute("SELECT count(*) FROM preference_events WHERE undone_at IS NOT NULL").fetchone()[0] == 1


def test_workbench_only_sends_the_confirmed_identity_to_the_shortcut(screen, library, monkeypatch, tmp_path):
    module, handler = screen
    client, db, _, _ = library
    bindings = list(handler.blocks.fns.values())
    links = [c for c in handler.blocks.blocks.values() if c.elem_id == "recent-favorite"]
    if module is not ui:
        assert links == []  # Legacy has no source links or workbench ordering.
        return
    link, = links
    render, = [fn for fn in bindings if link in fn.outputs]
    assert render.fn is None  # No follow-up request to resolve the shortcut.
    event = render.inputs[0]
    fav = handler("favorite-btn")
    assert event in fav.outputs and event in handler("undo-btn").outputs
    assert all(event not in handler(btn).outputs for btn in ("like-btn", "dislike-btn", "neutral-btn"))
    index = fav.outputs.index(event)
    attempts = []

    def post(url, json, timeout):
        attempts.append(json.copy())
        reply = client.post(httpx.URL(url).path, json=json)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("lost after commit")
        return reply

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: pytest.fail("unexpected lookup"))
    monkeypatch.setattr(ui, "load_candidate_page", lambda *a, **kw: ([], "Error: test page", gr.update(), []))
    monkeypatch.setattr(ui, "load_folder_choices", lambda *a: (gr.update(), "none", []))
    kwargs = {"artifact": str(tmp_path / "A.gif"), "candidate": "A", "note": "not for the next clip"}
    lost = _click(handler, "favorite-btn", **kwargs)
    assert lost[index] == gr.skip() and "No confirmation" in lost[0]
    saved = _click(handler, "favorite-btn", **kwargs)
    fid = db.execute("SELECT favorite_id FROM favorite_gifs").fetchone()[0]
    assert json.loads(saved[index]) == ["favorite", "A", fid, saved[-1]]
    assert attempts[0] == attempts[1] and "note" not in attempts[0]
    undo = _click(handler, "undo-btn", receipt=saved[-1])
    index_undo = handler("undo-btn").outputs.index(event)
    assert json.loads(undo[index_undo]) == ["undo", "A", "", undo[-1]]
    assert _click(handler, "favorite-btn", **kwargs)[index] == gr.skip()


def test_browser_links_follow_runtime_origin_and_separate_identities(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "API_BASE", "http://127.0.0.1:19017")
    script = f"""
const current = {ui._current_links_js()};
const recent = {ui._recent_favorite_js()};
""" + r"""
try {
    function check(ok, label) {if (!ok) throw Error(label)}
    const query = s => new URL(s.match(/\((http[^)]+)\)$/)[1]);
    const owner='C & (中) / 50%', fid='收藏 & 25%';
    let token='', link='';
    function update(action,id,ref) {
        [token,link] = recent(JSON.stringify([action,id,ref,'nonce']),token);
    }
    update('favorite',owner,fid);
    const url=query(link);
    check(url.origin==='http://127.0.0.1:19017' && url.pathname==='/favorite-search','runtime origin');
    check(url.searchParams.get('candidate_id')===owner && url.searchParams.get('favorite_id')===fid,'identity');
    for (const id of ['D','E',owner,'D']) {
        const text=current(id)[0];
        check(text.includes('clip-editor?') && query(text).searchParams.get('candidate_id')===id,'current link');
        check(query(link).href===url.href,'selection changed the recent link');
    }
    update('undo','D','');
    update('undo',owner,fid);
    check(query(link).href===url.href,'unrelated undo');
    update('favorite','E','new');
    update('undo',owner,'');
    check(query(link).searchParams.get('favorite_id')==='new','newest favorite');
    update('undo','E','');
    check(!link && !token,'undo target');
    document.querySelector('#checks').textContent=JSON.stringify({passed:true});
} catch(e) {document.querySelector('#checks').textContent=JSON.stringify({error:e.message});}
"""
    assert _run_page(tmp_path, '<pre id="checks"></pre><script>' + script + '</script>') == {"passed": True}


def test_unrelated_success_cannot_acknowledge_a_different_candidate(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: httpx.Response(
        200, json={"status": "favorited", "candidate_id": "other"}, headers={HEADER: "wrong-id"},
    ))
    assert ui.favorite_candidate("A").startswith("Error:")


def test_search_page_checks_both_ids_and_respects_a_later_manual_choice(tmp_path):
    page = (Path(ui.__file__).parents[1] / "static/favorite_search.html").read_text(encoding="utf8")
    # Run initialize explicitly so its asynchronous lookup can finish in each order.
    page = page.replace("\ninitialize();", "\n")
    checks = r"""
<pre id="checks"></pre><script>
(async()=>{
  const check = (ok,label) => {if(!ok) throw Error(label)};
  const row={favorite_id:'original',candidate_id:'C',name:'C.webp',path:'C.webp'};
  let answer=row, pending, fetched=[];
  window.fetch=async path=>{
    if(path.startsWith(api+'/favorites?')) return {ok:true,json:async()=>({items:[]})};
    fetched.push(path);
    return {ok:true,json:async()=>answer};
  };
  params.set('candidate_id','wrong');
  params.set('favorite_id','original');
  await initialize();
  check(!reference && $('run').disabled && !$('selection-status').hidden,'candidate mismatch');
  params.set('candidate_id','C');params.set('favorite_id','new');
  await initialize();
  check(!reference && $('reference-preview').hidden,'favorite mismatch');
  params.set('favorite_id','');
  await initialize();
  check(!reference && fetched.length===2,'empty favorite ID must not fall back to candidate');
  params.set('favorite_id','original');
  answer = new Promise(resolve=>pending=resolve);
  const request=initialize();
  selectFavorite({...row,candidate_id:'D',favorite_id:'manual'});
  pending(row);await request;
  check(reference.favorite_id==='manual','delayed lookup replaced manual selection');
  $('reference-preview').onerror();
  check(!reference && $('run').disabled && $('reference-preview').hidden,'missing preview');
  answer=row;params.delete('favorite_id');
  await initialize();
  check(fetched.at(-1).endsWith('/by-candidate/C') && reference.favorite_id==='original','legacy link');
  $('checks').textContent=JSON.stringify({passed:true});
})().catch(e=>$('checks').textContent=JSON.stringify({error:e.message}));
</script>"""
    assert _run_page(tmp_path, page.replace("</body>", checks + "</body>")) == {"passed": True}
