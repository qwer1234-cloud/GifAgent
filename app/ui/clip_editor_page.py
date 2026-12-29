"""Self-contained desktop clip editor served by the local FastAPI process."""

PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>原片精调与补标 · GifAgent</title>
<style>
:root{color-scheme:dark;--bg:#131619;--panel:#1c2025;--line:#353b40;--text:#f2f1ec;--muted:#aab3b8;--accent:#f4be77}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 "Segoe UI","Microsoft YaHei",sans-serif}
main{max-width:1340px;margin:auto;padding:26px clamp(14px,3vw,46px) 50px}h1,h2,p{margin:0}h1{font-size:clamp(24px,3vw,34px);letter-spacing:-.035em}h2{font-size:17px;margin-bottom:10px}
header{margin-bottom:16px}section,aside{min-width:0}.row,.pathbar,.actions{display:flex;align-items:center;flex-wrap:wrap;gap:8px}
.pathbar{margin-bottom:12px}.pathbar input{flex:1;min-width:200px}.grid{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(295px,1fr);gap:16px;align-items:start}
.panel{padding:16px;background:var(--panel);border:1px solid var(--line);border-radius:10px}video{width:100%;display:block;aspect-ratio:16/9;object-fit:contain;background:#08090a;border-radius:6px}
label,.muted{color:var(--muted)}button,.btn,input{font:inherit;border-radius:6px}button,.btn{border:1px solid #434a50;background:#2a3035;color:var(--text);padding:6px 12px;cursor:pointer;text-decoration:none;text-align:center}
button:hover,.btn:hover{border-color:var(--accent)}button:focus-visible,a:focus-visible,input:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
button.primary{background:var(--accent);color:#231a0f;border-color:var(--accent);font-weight:650}button:disabled,.btn[aria-disabled=true]{opacity:.45;pointer-events:none}
input:not([type=range]){border:1px solid var(--line);background:#15191c;color:var(--text);padding:7px 9px;min-width:0}input[type=range]{width:100%;accent-color:var(--accent)}
.source-info,.notice,.origin{overflow-wrap:anywhere}.source-info{margin-bottom:10px;color:var(--muted)}.notice{min-height:23px;margin:8px 0;color:var(--accent)}.error{color:#ffa8a2}
.timeline{margin:12px 0}.clock{display:flex;justify-content:space-between;font-variant-numeric:tabular-nums}
#contextRange{display:block;margin-top:8px;font-variant-numeric:tabular-nums}#useContext{margin-bottom:12px}
.bounds{display:grid;gap:14px;margin:15px 0}.bound{display:grid;grid-template-columns:2.5em minmax(72px,1fr) auto;gap:6px;align-items:center}
.bound input{text-align:right;font-variant-numeric:tabular-nums}.steps{grid-column:2 / 4;display:flex;gap:5px;flex-wrap:wrap}.steps button{font-size:13px;padding:4px 8px}
.labelinput{display:grid;gap:4px;margin-bottom:14px}.actions{margin-top:9px}.history{margin-top:16px}.historyhead{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}
ul{list-style:none;margin:10px 0 0;padding:0}li button{display:flex;gap:14px;align-items:baseline;width:100%;text-align:left;border:0;border-bottom:1px solid var(--line);border-radius:0;background:transparent;padding:9px 5px}
li button.active{background:#39322a}li .time{white-space:nowrap;font-variant-numeric:tabular-nums;color:var(--accent)}li .name{min-width:0;overflow-wrap:anywhere}
.result{overflow-wrap:anywhere}.result a{color:var(--accent)}.origin{font-size:14px;color:var(--muted)}[hidden]{display:none!important}
@media(max-width:850px){.grid{grid-template-columns:1fr}.pathbar input{flex-basis:100%}}
</style></head><body><main>
<header><h1>原片精调与补标</h1></header>
<div class="pathbar"><input id="path" aria-label="本地原片路径" placeholder="粘贴本地原片的完整路径"><button id="pick">选择文件</button><button id="open">打开原片</button><button id="relink" hidden>关联找回的原片</button></div>
<p id="notice" class="notice" role="status" aria-live="polite">从审核页选择候选，或在此打开原片。</p>
<div id="workspace" hidden><p id="sourceInfo" class="source-info"></p>
<div class="grid"><section class="panel">
<video id="video" controls playsinline preload="metadata" aria-label="原片播放器"></video>
<div class="timeline"><div class="clock"><label for="timeline">原片位置</label><output id="clock">0.000 s</output></div><input id="timeline" type="range" min="0" max="1" step="0.001" value="0"></div>
<div class="actions">
<button id="context">播放选区及前后各 3 秒</button><button id="playCut">播放所选区间</button><button id="newCut">从播放位置补标</button>
</div><output id="contextRange" class="muted"></output></section>
<aside class="panel"><h2 id="modeTitle">区间</h2><p class="origin" id="origin"></p>
<div class="bounds">
<div class="bound"><label for="start">入点</label><input id="start" type="number" min="0" step="0.001" aria-label="入点秒数"><button data-mark="start">取播放位置 I</button>
<div class="steps" data-bound="start"><button data-delta="-0.1">−0.1 s</button><button data-delta="-0.01">−0.01 s</button><button data-delta="0.01">+0.01 s</button><button data-delta="0.1">+0.1 s</button><button data-jump="start">跳至入点</button></div></div>
<div class="bound"><label for="end">出点</label><input id="end" type="number" min="0" step="0.001" aria-label="出点秒数"><button data-mark="end">取播放位置 O</button>
<div class="steps" data-bound="end"><button data-delta="-0.1">−0.1 s</button><button data-delta="-0.01">−0.01 s</button><button data-delta="0.01">+0.01 s</button><button data-delta="0.1">+0.1 s</button><button data-jump="end">跳至出点</button></div></div>
</div><button id="useContext">将预览范围设为选区</button>
<label class="labelinput">区间名称<input id="label" maxlength="500" placeholder="可选"></label>
<div class="actions"><button id="save" class="primary">保存区间</button><button id="gif">导出 GIF</button><button id="webp">导出动画 WebP</button></div><p id="result" class="result"></p>
</aside></div>
<section class="panel history"><div class="historyhead"><h2>本片已保存区间 <span id="count"></span></h2>
<div class="actions"><a id="csvOut" class="btn" download="segments.csv">导出 LosslessCut CSV</a><button id="csvIn">导入 CSV</button><input type="file" id="csvFile" accept=".csv,text/csv" hidden></div></div>
<p class="muted" id="empty">此原片还没有已保存的区间。</p><ul id="list"></ul></section></div>
</main><script>
const byId = id => document.getElementById(id);
const player = byId('video');
const api = '/api/clip-edits';
const contextSeconds = 3;
let source = null, candidate = null, segments = [], draft = null;
let mediaMode = 'native', offset = 0, proxyEnd = 0, pendingSeek = null, stopAt = null;
let mediaURL = '', lastTime = 0, sliderDrag = false, busy = false;
let previewRange = null;
const url = tail => api + '/sources/' + encodeURIComponent(source.source_id) + tail;
const fmt = n => Number(n).toFixed(3);
function notice(text, error=false) {byId('notice').textContent=text; byId('notice').classList.toggle('error',error);}
function field(id) {const raw=byId(id).value; return raw === '' ? NaN : Number(raw);}
function coord(t) {return Math.max(0, Math.min(source?.duration_sec ?? Infinity, Number(t)||0));}
function current() {return coord(pendingSeek?.time ?? (player.readyState ? offset+player.currentTime : lastTime));}
async function jsonRequest(path, data) {
  const response = await fetch(path, data===undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
  let body; try {body=await response.json();} catch {throw Error('本机服务未返回有效响应');}
  if(!response.ok) throw Error(Array.isArray(body.detail)?body.detail.map(e=>e.msg).join('，'):(body.detail || '请求失败'));
  return body;
}
function controls() {
  const online = Boolean(source?.online);
  for(const id of ['playCut','newCut','timeline']) byId(id).disabled=!online || busy;
  byId('context').disabled=busy || !previewRange;
  byId('useContext').disabled=busy || !previewRange ||
    (field('start')===previewRange.start_sec && field('end')===previewRange.end_sec);
  for(const el of document.querySelectorAll('[data-mark],[data-jump]')) el.disabled=!online || busy;
  for(const id of ['gif','webp']) byId(id).disabled=!online || busy;
  for(const id of ['open','pick','relink','save','csvIn','start','end','label']) byId(id).disabled=busy;
  for(const el of document.querySelectorAll('[data-delta],#list button')) el.disabled=busy;
}
async function action(fn) {
  if(busy) return;
  busy=true; controls();
  try {await fn();} catch(e) {notice(e.message,true);} finally {busy=false; controls();}
}
function drawClock(t) {
  byId('clock').textContent=fmt(t)+' s'+(source?.duration_sec?' / '+fmt(source.duration_sec)+' s':'');
  if(!sliderDrag) byId('timeline').value=t;
}
function loadMedia(path, time, play) {
  player.pause(); pendingSeek={time,play}; lastTime=time; drawClock(time);
  mediaURL=new URL(path, location.href).href;
  player.src=mediaURL; player.load();
}
function proxyAt(t, play) {
  mediaMode='proxy';
  offset=Math.max(0,Math.floor(t-8));
  proxyEnd=Math.min(source.duration_sec,offset+32);
  loadMedia(url('/preview?'+new URLSearchParams({start_sec:offset,end_sec:proxyEnd})),t,play);
}
function seek(t, play=false) {
  if(!source?.online) return;
  t=coord(t); lastTime=t; drawClock(t);
  if(mediaMode==='proxy' && (t<offset || t>proxyEnd ||
      (play && t>=proxyEnd-0.001 && proxyEnd<source.duration_sec))) {proxyAt(t,play); return;}
  if(player.readyState<1) {pendingSeek={time:t,play}; return;}
  pendingSeek=null; player.currentTime=Math.max(0,t-offset);
  if(play) player.play().catch(e=>{if(e.name!=='AbortError')notice('请点击播放器的播放按钮');}); else player.pause();
}
player.addEventListener('loadedmetadata',()=>{
  if(player.currentSrc!==mediaURL||!pendingSeek) return;
  const target=pendingSeek; pendingSeek=null;
  player.currentTime=Math.max(0,Math.min(player.duration||Infinity,target.time-offset)); drawClock(target.time);
  if(target.play) player.play().catch(e=>{if(e.name!=='AbortError')notice('请点击播放器的播放按钮');});
});
player.addEventListener('error',()=>{
  if(!source?.online||!mediaURL||player.currentSrc!==mediaURL) return;
  if(mediaMode==='native') {proxyAt(pendingSeek?.time??lastTime, pendingSeek?.play??false);return;}
  pendingSeek=null; notice('此处的预览无法播放。请检查原片与 FFmpeg，或拖动原片位置重试。',true);
});
player.addEventListener('timeupdate',()=>{
  if(!mediaURL||pendingSeek||player.currentSrc!==mediaURL) return;
  lastTime=coord(offset+player.currentTime); drawClock(lastTime);
  if(stopAt!==null && lastTime>=stopAt && !player.paused) seek(stopAt);
});
player.addEventListener('play',()=>{
  if(stopAt!==null && current()>=stopAt) stopAt=null;
});
player.addEventListener('ended',()=>{
  if(mediaMode==='proxy' && source?.online && proxyEnd<source.duration_sec-0.001 && (stopAt===null||proxyEnd<stopAt)) proxyAt(proxyEnd,true);
});
function startPlayer(t, end=null) {
  player.pause(); mediaURL=''; pendingSeek=null; stopAt=end; offset=0; proxyEnd=0; mediaMode='native'; lastTime=coord(t);
  player.removeAttribute('src'); player.load();
  byId('timeline').max=source.duration_sec||1; drawClock(lastTime);
  if(source.online) loadMedia(url('/media'),lastTime,false);
}
function rememberSegment(segment) {
  // A manual cut or a different history row may have been chosen from a candidate link.
  const owner=segment.candidate_id ? {candidate_id:segment.candidate_id} : {source_id:source.source_id};
  const params=new URLSearchParams({...owner,edit_id:segment.edit_id});
  history.replaceState(null,'',location.pathname+'?'+params);
}
function drawList() {
  const list=byId('list');list.replaceChildren();byId('empty').hidden=Boolean(segments.length);
  byId('count').textContent=segments.length?'('+segments.length+')':'';
  byId('csvOut').href=url('/segments.csv');byId('csvOut').setAttribute('aria-disabled',String(!segments.length));
  for(const s of segments){
    const li=document.createElement('li'),button=document.createElement('button');
    const time=document.createElement('span'),name=document.createElement('span');
    time.className='time';time.textContent=fmt(s.start_sec)+' – '+fmt(s.end_sec)+' s';
    name.className='name';name.textContent=s.label || (s.candidate_id?'候选精调':'人工补标');
    button.classList.toggle('active',s.edit_id===draft?.edit_id);button.append(time,name);li.append(button);list.append(li);
    button.onclick=()=>{choose(s);rememberSegment(s);stopAt=previewRange?.end_sec??null;seek(previewRange?.start_sec??s.start_sec);};
  }
}
function choose(s, keepPreview=false) {
  draft=s; byId('modeTitle').textContent=s.candidate_id?'候选精调':'人工补标';
  const validMachine=Number.isFinite(s.machine_start_sec) && Number.isFinite(s.machine_end_sec) && s.machine_end_sec>s.machine_start_sec;
  byId('origin').textContent=s.candidate_id?(validMachine?'机器原始区间 '+fmt(s.machine_start_sec)+' – '+fmt(s.machine_end_sec)+' s':'旧候选没有有效的机器切点'):'从原片标记漏选的区间';
  byId('start').value=s.start_sec;byId('end').value=s.end_sec;byId('label').value=s.label||'';
  if(!keepPreview) refreshContext();
  byId('result').replaceChildren();drawList();controls();
}
function manual(t, end) {
  t=coord(t);const max=source.duration_sec;
  if(max && t>=max) t=Math.max(0,max-2);
  const right=Number.isFinite(end)&&end>t ? end : t+2;
  return {edit_id:crypto.randomUUID().replaceAll('-',''),label:'',start_sec:Number(t.toFixed(6)),end_sec:Number(coord(right).toFixed(6))};
}
function display(snap, opts={}) {
  const linked=snap.segments.find(s=>s.edit_id===opts.edit_id);
  if(opts.edit_id!=null && (!linked || linked.source_id!==snap.source.source_id ||
      (snap.candidate && linked.candidate_id!==snap.candidate.candidate_id))) {
    byId('path').value=snap.source.video_path;
    throw Error('找不到与当前原片和候选匹配的已保存区间。请重新打开原片并选择区间。');
  }
  source=snap.source; candidate=snap.candidate||null; segments=snap.segments;
  byId('workspace').hidden=false;byId('relink').hidden=source.online;byId('path').value=source.video_path;
  byId('sourceInfo').textContent=source.video_path||'未记录原片路径';
  const old=linked||(candidate&&segments.find(s=>s.candidate_id===candidate.candidate_id));
  let next=old;
  if(!next && candidate) {
    next=manual(candidate.start_sec,candidate.end_sec);
    Object.assign(next,{edit_id:null,candidate_id:candidate.candidate_id,machine_start_sec:candidate.start_sec,machine_end_sec:candidate.end_sec});
  }
  if(!next) next=manual(opts.start_sec??opts.t??0, opts.end_sec);
  choose(next);
  const hasLinkedRange=Number.isFinite(opts.start_sec) && Number.isFinite(opts.end_sec);
  const preview=(old || candidate || hasLinkedRange) ? previewRange : null;
  // Older search links included t=start_sec. Only an independent bookmark overrides the lead-in.
  const bookmark=hasLinkedRange && opts.t===opts.start_sec ? undefined : opts.t;
  const at=bookmark ?? preview?.start_sec ?? next.start_sec;
  startPlayer(at, preview && at>=preview.start_sec && at<preview.end_sec ? preview.end_sec : null);
  controls();
  notice(source.online?'':source.issue+'。已保存的区间仍可查看和导出 CSV。',!source.online);
}
function windowInput() {
  const start_sec=field('start'),end_sec=field('end');
  if(!(Number.isFinite(start_sec)&&Number.isFinite(end_sec)&&start_sec>=0&&end_sec>start_sec))throw Error('请输入有效入点和出点，出点须大于入点');
  if(source.duration_sec!==null && end_sec>source.duration_sec+1e-6)throw Error('出点超过原片时长');
  return {start_sec,end_sec};
}
function refreshContext() {
  previewRange=null;
  if(source?.online) {
    try {
      const cut=windowInput();
      previewRange={start_sec:Number(coord(cut.start_sec-contextSeconds).toFixed(6)),
                    end_sec:Number(coord(cut.end_sec+contextSeconds).toFixed(6))};
    } catch { /* A partially edited cut has no playable context. */ }
  }
  byId('contextRange').textContent=previewRange?
    '实际预览范围 '+fmt(previewRange.start_sec)+' – '+fmt(previewRange.end_sec)+' s':'';
}
function boundsChanged(){stopAt=null;refreshContext();byId('result').replaceChildren();controls();}
for(const id of ['start','end']) byId(id).addEventListener('input',boundsChanged);
function storeSegments(newRows) {segments=newRows;drawList();}
function mark(id){if(source?.online){byId(id).value=Number(current().toFixed(3));boundsChanged();}}
document.querySelectorAll('[data-mark]').forEach(b=>b.onclick=()=>mark(b.dataset.mark));
document.querySelectorAll('[data-jump]').forEach(b=>b.onclick=()=>{stopAt=null;seek(field(b.dataset.jump));});
document.querySelectorAll('[data-delta]').forEach(b=>b.onclick=()=>{
  const id=b.parentElement.dataset.bound, n=Number(coord((field(id)||0)+Number(b.dataset.delta)).toFixed(3));
  byId(id).value=n;boundsChanged();seek(n);
});
document.addEventListener('keydown',e=>{
  if(!source?.online||busy||['INPUT','TEXTAREA'].includes(e.target.tagName)||e.ctrlKey||e.altKey||e.metaKey)return;
  const key=e.key.toLowerCase();
  if(key==='i'||key==='o'){e.preventDefault();mark(key==='i'?'start':'end');}
});
byId('timeline').oninput=()=>{sliderDrag=true;drawClock(Number(byId('timeline').value));};
byId('timeline').onchange=()=>{const t=Number(byId('timeline').value);sliderDrag=false;stopAt=null;seek(t);};
byId('context').onclick=()=>{if(previewRange){stopAt=previewRange.end_sec;seek(previewRange.start_sec,true);}};
byId('useContext').onclick=()=>{
  if(!previewRange) return;
  byId('start').value=previewRange.start_sec;byId('end').value=previewRange.end_sec;
  if(stopAt!==null) stopAt=previewRange.end_sec;
  byId('result').replaceChildren();controls();notice('已将预览范围设为选区，可继续微调、保存或导出。');
};
byId('playCut').onclick=()=>{try{const w=windowInput();stopAt=w.end_sec;seek(w.start_sec,true);}catch(e){notice(e.message,true);}};
byId('newCut').onclick=()=>{const t=current();player.pause();stopAt=null;choose(manual(t));notice('已在播放位置新建补标，调整出点后保存。');};
byId('save').onclick=()=>action(async()=>{
  const payload={...windowInput(),label:byId('label').value,edit_id:draft.edit_id||null,candidate_id:draft.candidate_id||null,revision:draft.revision||null};
  const saved=await jsonRequest(url('/segments'),payload);
  // The POST is authoritative even if the subsequent history refresh fails.
  rememberSegment(saved);
  choose(saved,true);
  try {
    const snap=await jsonRequest(url(''));storeSegments(snap.segments);notice('已保存区间。');
  } catch {
    storeSegments([...segments.filter(s=>s.edit_id!==saved.edit_id),saved]);
    notice('已保存区间。列表刷新失败，请刷新页面查看最新记录。',true);
  }
});
async function encode(format) {
  const data={...windowInput(),format};notice('正在从原片导出 '+format.toUpperCase()+'…');byId('result').replaceChildren();
  const result=await jsonRequest(url('/export'),data);
  const a=document.createElement('a');a.href=result.download_url;a.textContent='下载 '+format.toUpperCase();a.download='';
  byId('result').append(a,document.createElement('br'),document.createTextNode(result.file_path));
  notice('已导出 '+result.frames+' 帧。');
}
byId('gif').onclick=()=>action(()=>encode('gif'));byId('webp').onclick=()=>action(()=>encode('webp'));
byId('pick').onclick=()=>action(async()=>{
  const picked=await jsonRequest('/api/local-video/pick',{});if(picked.path)byId('path').value=picked.path;
});
byId('open').onclick=()=>action(async()=>{
  const video_path=byId('path').value.trim();if(!video_path)throw Error('请先选择或填写本地原片路径');
  notice('正在核对原片…');const snap=await jsonRequest(api+'/open',{video_path});display(snap);
  history.replaceState(null,'',location.pathname+'?'+new URLSearchParams({source_id:source.source_id}));
});
byId('relink').onclick=()=>action(async()=>{
  const video_path=byId('path').value.trim();if(!video_path)throw Error('请填写找回的原片路径');
  const snap=await jsonRequest(url('/relink'),{video_path});
  if(candidate?.candidate_id===draft?.candidate_id) snap.candidate=candidate;
  display(snap,{edit_id:draft?.revision ? draft.edit_id : null,t:lastTime});
  notice('已关联原片。');
});
byId('csvIn').onclick=()=>byId('csvFile').click();
byId('csvFile').onchange=()=>action(async()=>{
  const input=byId('csvFile'),file=input.files[0];input.value='';if(!file)return;
  const counts=await jsonRequest(url('/import'),{csv_text:await file.text()});
  const snap=await jsonRequest(url(''));storeSegments(snap.segments);
  const currentEdit=segments.find(s=>s.edit_id===draft?.edit_id);if(currentEdit)choose(currentEdit);
  notice('已导入 '+counts.imported+' 个区间，已有 '+counts.unchanged+' 个；跳过 '+counts.skipped_markers+' 个点标记。');
});
const q=new URLSearchParams(location.search);
if(q.has('candidate_id')||q.has('video_path')||q.has('source_id'))action(async()=>{
  notice('正在载入原片和区间…');
  const opts={edit_id:q.get('edit_id')};
  for(const k of ['start_sec','end_sec','t']){if(q.get(k)!==null&&q.get(k)!==''&&Number.isFinite(Number(q.get(k))))opts[k]=Number(q.get(k));}
  const snap=q.get('candidate_id')?await jsonRequest(api+'/open',{candidate_id:q.get('candidate_id')}):
    q.get('video_path')?await jsonRequest(api+'/open',{video_path:q.get('video_path'),video_sha256:q.get('video_sha256')}):
    await jsonRequest(api+'/sources/'+encodeURIComponent(q.get('source_id')));
  display(snap,opts);
});
</script></body></html>"""
