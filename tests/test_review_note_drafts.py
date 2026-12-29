"""The displayed note and its acknowledgement belong to the same candidate and file."""

import json

import gradio as gr
import httpx

from tests.test_clip_editor_context import _run_page
from tests.test_review_action_retries import _click, _ok, requests, screen


def test_only_confirmed_ordinary_votes_acknowledge_a_note(screen, requests):
    _, handler = screen
    sent, replies = requests
    like = handler("like-btn")
    bindings = list(handler.blocks.fns.values())
    edit, = [fn for fn in bindings if (like.inputs[1]._id, "change") in fn.targets]
    show, = [fn for fn in bindings if fn.outputs == [like.inputs[1]]]
    saved = show.inputs[2]
    assert edit.fn is None and show.fn is None
    assert edit.inputs == [like.inputs[0], like.inputs[2], like.inputs[1]]
    for name in ("like-btn", "neutral-btn", "dislike-btn"):
        assert saved in handler(name).outputs and handler(name).js
    assert saved not in handler("favorite-btn").outputs
    assert saved not in handler("undo-btn").outputs
    replies.extend([httpx.ReadTimeout("lost after commit"), _ok(replay=True), _ok("favorited")])
    index = like.outputs.index(saved)
    note = "一行\n或两行"
    assert _click(handler, note=note)[index] == gr.skip()
    retry = _click(handler, note=note)
    assert json.loads(retry[index]) == [retry[-1], "A", "A.webp", note]
    assert sent[0] == sent[1]
    _click(handler, "favorite-btn", note=note, receipt=retry[-1])
    assert "note" not in sent[-1][1]


def test_note_drafts_survive_switches_and_late_receipts(tmp_path):
    from app.ui.review_actions import _EDIT_NOTE_JS, _SHOW_NOTE_JS, _SUBMIT_NOTE_JS

    script = f"""
const edit = {_EDIT_NOTE_JS};
const show = {_SHOW_NOTE_JS};
const vote = {_SUBMIT_NOTE_JS};
""" + r"""
function check(actual,expected){
  if(JSON.stringify(actual)!==JSON.stringify(expected)) throw Error(JSON.stringify({actual,expected}));
}
try {
  edit('A','first','alpha');
  check(show('B','second',''),['']);
  check(vote('B','alpha','second',7),['B','','second',7]);
  check(show('A','replaced',''),['']);
  check(show('A','first',''),['alpha']);
  edit('B','second','beta');
  check(vote('A','beta','first'),['A','alpha','first']);
  // Rendering A's saved text again must not detach a pending acknowledgement.
  edit('A','first','alpha');
  const ack=JSON.stringify(['r1','A','first','alpha']);
  check(show('B','second',ack),['beta']);
  check(show('A','first',ack),['']);
  edit('A','first','new');
  check(vote('A','new','first'),['A','new','first']);
  edit('A','first','newer');
  const late=JSON.stringify(['r2','A','first','new']);
  check(show('B','second',late),['beta']);
  check(show('A','first',late),['newer']);
  edit('B','second','');
  check(show('B','second',late),['']);
  check(show('A','first',late),['newer']);
  document.querySelector('#checks').textContent=JSON.stringify({passed:true});
} catch(e) {document.querySelector('#checks').textContent=JSON.stringify({error:e.message});}
"""
    document = '<pre id="checks"></pre><script>' + script + '</script>'
    assert _run_page(tmp_path, document) == {"passed": True}
