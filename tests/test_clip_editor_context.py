"""Exercise the clip editor's time controls in an installed Chromium browser."""
import html
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.ui.clip_editor_page import PAGE


def _run_page(tmp_path, document, query=""):
    browsers = [p for name in ("chromium", "google-chrome", "msedge") if (p := shutil.which(name))]
    if os.name == "nt":
        for folder, relative in (("ProgramFiles", "Google/Chrome/Application/chrome.exe"),
                                 ("ProgramFiles(x86)", "Microsoft/Edge/Application/msedge.exe")):
            if os.getenv(folder) and (path := Path(os.environ[folder]) / relative).is_file():
                browsers.append(str(path))
    if not browsers:
        pytest.skip("A Chromium browser is required for the editor UI test")
    tmp_path.mkdir(exist_ok=True)
    page = tmp_path / "context.html"
    page.write_text(document, encoding="utf-8")
    for i, browser in enumerate(dict.fromkeys(browsers)):
        result = subprocess.run(
            [browser, "--headless", "--disable-gpu", "--no-first-run", "--disable-extensions",
             f"--user-data-dir={tmp_path / f'browser-{i}'}", "--dump-dom", page.as_uri() + query],
            capture_output=True, timeout=45, check=True,
        )
        # Some Windows Edge versions exit successfully without dumping any DOM.
        if result.stdout.strip():
            break
    output = result.stdout.decode("utf-8", errors="replace")
    match = re.search(r'<pre id="checks">(.*?)</pre>', output, re.S)
    assert match, result.stderr.decode("utf-8", errors="replace")[-1000:] or output[:300] or "No DOM returned"
    return json.loads(html.unescape(match[1]))


def test_context_selection_in_browser(tmp_path):
    # The production page handles all interactions. A synthetic source supplies
    # timestamps so this test can inspect the playhead before the first frame loads.
    checks = """
<pre id="checks"></pre><script>
try {
  function equal(label, actual, expected) {
    if (JSON.stringify(actual) !== JSON.stringify(expected))
      throw Error(label + ': expected ' + JSON.stringify(expected) + ', got ' + JSON.stringify(actual));
  }
  function openTest(start, end, duration=20, options={}) {
    display({source:{source_id:'sample', online:true, duration_sec:duration, video_path:'sample.mp4'},
             candidate:{candidate_id:'c1', start_sec:start, end_sec:end}, segments:[]}, options);
  }
  const selected = () => ['start','end'].map(id => byId(id).valueAsNumber);
  const playhead = () => byId('timeline').valueAsNumber;
  function preview(label, left, right) {
    equal(label, byId('contextRange').textContent.includes(fmt(left)+' – '+fmt(right)+' s'), true);
  }
  openTest(8,12);
  equal('default playhead in original video', playhead(), 5);
  equal('original cut', selected(), [8,12]);
  preview('middle preview', 5,15);
  byId('context').click();
  equal('preview starts at padded in-point', playhead(), 5);
  equal('preview leaves the cut intact', selected(), [8,12]);
  byId('playCut').click();
  equal('selected-only playback', playhead(), 8);
  byId('useContext').click();
  equal('include both handles in the edit', selected(), [5,15]);
  byId('useContext').click();
  equal('same preview is included just once', selected(), [5,15]);
  byId('end').value=16; byId('end').dispatchEvent(new Event('input'));
  preview('working cut follows manual edits', 2,19);
  byId('end').value=''; byId('end').dispatchEvent(new Event('input'));
  equal('invalid temporary cut', [byId('context').disabled,byId('useContext').disabled], [true,true]);
  openTest(0.5,2);
  preview('source start', 0,5);
  byId('useContext').click();
  equal('clip at start', selected(), [0,5]);
  openTest(18,19.5);
  preview('source end', 15,20);
  byId('useContext').click();
  equal('clip at end', selected(), [15,20]);
  openTest(0.2,1.7,2);
  preview('short source', 0,2);
  byId('useContext').click();
  equal('short source edit', selected(), [0,2]);
  const sourceInfo={source_id:'hit',online:true,duration_sec:20,video_path:'hit.mp4'};
  display({source:sourceInfo,segments:[]},{start_sec:8,end_sec:12,t:8});
  equal('existing search deep link', playhead(), 5);
  display({source:sourceInfo,segments:[{edit_id:'row',label:'saved',start_sec:9,end_sec:11}]});
  document.querySelector('#list button').click();
  equal('saved segment opens with context', playhead(), 6);
  equal('saved cut', selected(), [9,11]);
  display({source:{...sourceInfo,online:false,issue:'offline'},segments:[]});
  equal('no source to extend', byId('useContext').disabled, true);
  byId('checks').textContent=JSON.stringify({passed:true});
} catch (error) {byId('checks').textContent=JSON.stringify({error:error.message});}
</script>"""
    assert _run_page(tmp_path, PAGE.replace("</body>", checks + "</body>")) == {"passed": True}


def test_search_hit_opens_exact_source_in_editor(tmp_path):
    search = (Path(__file__).parents[1] / "app/ui/static/favorite_search.html").read_text(encoding="utf-8")
    mock = """<script>
    window.fetch = (path, options) => {
      if (options?.body) window.sent = {path, body:JSON.parse(options.body)};
      return new Promise(() => {});
    };
    </script>"""
    checks = """<pre id="checks"></pre><script>
    showResults("job", {video_path:"my film & 1.mp4",video_sha256:"a".repeat(64),
      favorite:{name:"sample"},matches:[{hit_id:"hit",start_sec:1.5,end_sec:3.5,score:0.5}]});
    $("checks").textContent = JSON.stringify(new URL(document.querySelector("#hits a").href).search);
    </script>"""
    search = search.replace("</head>", mock + "</head>").replace("</body>", checks + "</body>")
    query = _run_page(tmp_path / "search", search)
    capture = """<pre id="checks"></pre><script>
    byId("checks").textContent = JSON.stringify(window.sent);
    </script>"""
    editor = PAGE.replace("</head>", mock + "</head>").replace("</body>", capture + "</body>")
    assert _run_page(tmp_path / "edit", editor, query) == {
        "path": "/api/clip-edits/open", "body": {"video_path": "my film & 1.mp4", "video_sha256": "a" * 64},
    }


def test_save_resume_and_reject_stale_selection_in_browser(tmp_path):
    checks = r"""
<pre id="checks"></pre><script>
(async()=>{
  const check = (ok,why) => {if(!ok) throw Error(why)};
  const params = () => new URLSearchParams(location.search);
  const bounds = () => [field('start'),field('end')].join(',');
  const src={source_id:'source',online:true,duration_sec:20,video_path:'a.mp4'};
  const c1={candidate_id:'c1',start_sec:4,end_sec:6};
  const c2={...c1,candidate_id:'c2',start_sec:8,end_sec:10};
  const saved={...c1,source_id:'source',edit_id:'a'.repeat(32),revision:1,label:'cut'};
  const other={...saved,...c2,edit_id:'b'.repeat(32)};
  const snap={source:src,candidate:c1,segments:[saved,other]};
  display(snap,{edit_id:saved.edit_id});
  check(bounds()==='4,6' && byId('list').querySelectorAll('.active').length===1,'candidate');
  for(const id of [other.edit_id,'not-found','']){
    let error;
    try {display(snap,{edit_id:id})} catch(e) {error=e}
    check(error && error.message.includes('已保存区间'),'reject wrong candidate or missing record');
  }
  document.querySelectorAll('#list button')[1].click();
  check(params().get('candidate_id')==='c2' && params().get('edit_id')===other.edit_id,'history owner');
  byId('newCut').click();
  byId('start').value=5;byId('end').value=7;boundsChanged();
  const clientID=draft.edit_id,oldQuery=location.search;
  const writes=[];
  window.fetch=async (path,opts)=>{
    if(!opts?.body) throw Error('history refresh offline');
    const request=JSON.parse(opts.body);
    writes.push(request);
    const data={...request,source_id:src.source_id,revision:1};
    return {ok:writes.length>1,json:async()=>writes.length===1 ? {detail:'save failed'} : data};
  };
  await byId('save').onclick();
  check(location.search===oldQuery && bounds()==='5,7' && draft.edit_id===clientID,'retry keeps form and URL');
  await byId('save').onclick();
  check(writes.length===2 && writes.every(x=>x.edit_id===clientID && !x.candidate_id),'retry identity');
  check(!params().has('candidate_id') && params().get('source_id')==='source' &&
        params().get('edit_id')===clientID,'manual cut replaces candidate link');
  check(draft.revision===1 && byId('notice').textContent.includes('已保存'),'POST worked despite failed GET');
  display({source:src,segments},{edit_id:params().get('edit_id')});
  check(bounds()==='5,7' && previewRange.start_sec===2 && previewRange.end_sec===10,'resume manual');
  await byId('save').onclick();
  check(writes[2].revision===1 && writes[2].edit_id===clientID && segments.length===3,'retry saved revision');
  byId('checks').textContent=JSON.stringify({passed:true});
})().catch(e=>byId('checks').textContent=JSON.stringify({error:e.message}));
</script>"""
    assert _run_page(tmp_path, PAGE.replace("</body>", checks + "</body>")) == {"passed": True}
