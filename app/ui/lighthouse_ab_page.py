"""Lighthouse A/B comparison page route."""
from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter()

_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Lighthouse 区间对比</title>
<style>
:root {
  color-scheme: dark;
  --bg: #101318;
  --panel: #191e26;
  --line: #2c3441;
  --muted: #9aa6b5;
  --text: #edf2f8;
  --accent: #a4e3c2;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: radial-gradient(ellipse at 80% 0, #24322f 0, transparent 38%), var(--bg);
  color: var(--text);
  font: 15px/1.5 Inter, "Microsoft YaHei", sans-serif;
}
main { max-width: 1160px; margin: auto; padding: 34px 22px 60px; }
header {
  display: flex;
  justify-content: space-between;
  align-items: end;
  gap: 20px;
  margin-bottom: 24px;
}
.eyebrow { color: var(--accent); font-size: 12px; letter-spacing: .15em; }
h1 { font-size: clamp(28px, 5vw, 42px); line-height: 1.1; margin: 8px 0; }
p { color: var(--muted); margin: 8px 0; }
.chip { border: 1px solid var(--line); border-radius: 99px; padding: 7px 12px; color: var(--muted); }
.panel {
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 16px;
  padding: 20px;
  margin-bottom: 16px;
  box-shadow: 0 12px 42px #0002;
}
form {
  display: grid;
  grid-template-columns: 2fr 2fr 130px 130px auto;
  gap: 12px;
  align-items: end;
}
label { display: grid; gap: 7px; color: #c4ceda; font-size: 13px; }
input, textarea, select, button {
  min-width: 0;
  padding: 11px 12px;
  border: 1px solid #374151;
  border-radius: 10px;
  background: #11161d;
  color: var(--text);
  font: inherit;
}
textarea { min-height: 44px; max-height: 120px; resize: vertical; }
button {
  cursor: pointer;
  border-color: transparent;
  background: #c5f1d8;
  color: #102017;
  font-weight: 700;
}
button:disabled { cursor: wait; opacity: .5; }
button.secondary { border-color: var(--line); background: #252d38; color: var(--text); }
button:focus-visible, input:focus-visible, textarea:focus-visible, select:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}
.toolbar { display: flex; align-items: end; gap: 10px; flex-wrap: wrap; }
.toolbar label { min-width: 170px; }
.status { margin-left: auto; color: var(--muted); }
.status.error, .error { color: #ff9e9e; }
progress { width: 100%; height: 8px; margin-top: 14px; accent-color: var(--accent); }
.pairhead { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 14px; }
.pairhead h2 { margin: 0; font-size: 18px; }
.hint { color: var(--muted); font-size: 12px; }
.cards { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
.card { overflow: hidden; border: 1px solid var(--line); border-radius: 14px; background: #11161d; }
.card h3 {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  margin: 0;
  padding: 12px 14px;
  border-bottom: 1px solid var(--line);
  font-size: 14px;
}
.card video, .video-placeholder {
  display: block;
  width: 100%;
  aspect-ratio: 16 / 9;
  background: #080a0d;
  object-fit: contain;
}
.video-placeholder { display: grid; place-items: center; color: var(--muted); }
.cardfoot { display: flex; justify-content: space-between; gap: 10px; align-items: center; padding: 10px 12px; }
.cardfoot button { padding: 7px 10px; font-size: 13px; }
.votes { display: flex; justify-content: center; gap: 9px; flex-wrap: wrap; margin-top: 16px; }
.votes button { min-width: 100px; }
.notice { margin-top: 12px; color: var(--muted); }
.dialog-backdrop {
  position: fixed;
  inset: 0;
  z-index: 5;
  display: grid;
  place-items: center;
  padding: 20px;
  background: #000b;
}
.dialog-backdrop[hidden] { display: none; }
.dialog {
  width: min(100%, 960px);
  padding: 16px;
  border: 1px solid var(--line);
  border-radius: 14px;
  background: var(--panel);
}
.dialog-head { display: flex; justify-content: space-between; align-items: center; gap: 16px; }
.dialog video { width: 100%; max-height: 72vh; margin-top: 12px; background: #080a0d; }
.summary { color: #d2dbe5; }
.summary-table { width: 100%; border-collapse: collapse; text-align: left; }
.summary-table th, .summary-table td { padding: 9px 10px; border-bottom: 1px solid var(--line); }
.summary-table th { color: var(--muted); font-weight: 500; }
[hidden] { display: none !important; }
@media (max-width: 760px) {
  main { padding: 24px 14px; }
  header { align-items: start; flex-direction: column; }
  form { grid-template-columns: 1fr 1fr; }
  .cards { grid-template-columns: 1fr; }
  .status { width: 100%; margin-left: 0; }
}
@media (max-width: 440px) {
  form { grid-template-columns: 1fr; }
  .pairhead { align-items: start; flex-direction: column; }
}
</style>
</head>
<body>
<main>
  <header>
    <div>

      <h1>Lighthouse 窗口对比</h1>
      <p>并排回放候选片段，选择你更愿意保留的一侧。</p>
    </div>
    <div class="chip">实验投票独立保存</div>
  </header>

  <section class="panel">
    <form id="session-form">
      <label>视频文件路径
        <input id="video-path" name="video_path" required placeholder="D:\Videos\source.mp4">
      </label>
      <label>比较问题（选填）
        <textarea id="query" name="query" maxlength="2000" placeholder="留空时寻找动作清晰、完整的精彩片段"></textarea>
      </label>
      <label>共同基础采样点
        <input id="budget" name="budget" type="number" min="2" max="128" value="24" required>
      </label>
      <label>每组额外点数
        <input id="extra-budget" name="extra_budget" type="number" min="1" max="128" value="6" required>
      </label>
      <button id="start-button" type="submit">开始实验</button>
    </form>
  </section>

  <section class="panel">
    <div class="toolbar">
      <label>继续已有实验
        <select id="session-id-input"><option value="">请选择实验</option></select>
      </label>
      <button id="resume-button" class="secondary" type="button">继续实验</button>
      <label>比较方式
        <select id="mode">
          <option value="action">同动作对比</option>
          <option value="rank">同排名对比</option>
        </select>
      </label>
      <button id="sync-button" class="secondary" type="button">同步重播</button>
      <span id="status" class="status" role="status">等待开始</span>
    </div>
    <div id="query-display" class="notice" hidden></div>
    <progress id="progress" value="0" max="1"></progress>
  </section>

  <section class="panel">
    <div class="pairhead">
      <h2 id="pair-title">准备好后将在此显示比较项</h2>
      <span id="session-label" class="hint"></span>
    </div>
    <div id="cards" class="cards"></div>
    <div id="media-retry" class="notice error" role="alert" hidden>
      有视频无法播放。请检查视频地址后重试。
      <button id="retry-button" class="secondary" type="button">重试加载</button>
    </div>
    <div id="vote-buttons" class="votes"></div>
  </section>

  <section id="summary-panel" class="panel" hidden>
    <h2>实验摘要</h2>
    <div id="summary" class="summary"></div>
  </section>
</main>

<div id="context-dialog" class="dialog-backdrop" role="presentation" hidden>
  <section class="dialog" role="dialog" aria-modal="true" aria-labelledby="dialog-title">
    <div class="dialog-head">
      <h2 id="dialog-title">片段上下文</h2>
      <button id="close-dialog" class="secondary" type="button">关闭</button>
    </div>
    <video id="context-video" controls playsinline loop muted></video>
  </section>
</div>

<script>
"use strict";

const API_BASE = "/api/lighthouse-ab/sessions";
const moviepyPage = location.pathname === "/moviepy-ab";
const favoriteRankPage = location.pathname === "/favorite-rank-ab";
const localMotionPage = location.pathname === "/local-motion-ab";
const elements = {
  form: document.querySelector("#session-form"),
  videoPath: document.querySelector("#video-path"),
  query: document.querySelector("#query"),
  budget: document.querySelector("#budget"),
  extraBudget: document.querySelector("#extra-budget"),
  startButton: document.querySelector("#start-button"),
  sessionInput: document.querySelector("#session-id-input"),
  resumeButton: document.querySelector("#resume-button"),
  mode: document.querySelector("#mode"),
  syncButton: document.querySelector("#sync-button"),
  status: document.querySelector("#status"),
  queryDisplay: document.querySelector("#query-display"),
  progress: document.querySelector("#progress"),
  pairTitle: document.querySelector("#pair-title"),
  sessionLabel: document.querySelector("#session-label"),
  cards: document.querySelector("#cards"),
  retryNotice: document.querySelector("#media-retry"),
  retryButton: document.querySelector("#retry-button"),
  voteButtons: document.querySelector("#vote-buttons"),
  summaryPanel: document.querySelector("#summary-panel"),
  summary: document.querySelector("#summary"),
  contextDialog: document.querySelector("#context-dialog"),
  contextVideo: document.querySelector("#context-video"),
  closeDialog: document.querySelector("#close-dialog")
};

const app = {
  sessionId: "",
  mode: elements.mode.value,
  state: null,
  generation: 0,
  pollTimer: null,
  busy: false,
  pendingVote: false,
  mediaError: false,
  currentPairId: "",
  replayKey: "",
  replayPromise: null,
  pairReady: false
};

function setStatus(message, isError = false) {
  elements.status.textContent = message;
  elements.status.classList.toggle("error", isError);
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, character => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;"
  })[character]);
}

async function requestJson(url, options = {}) {
  const response = await fetch(url, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {})
    }
  });

  let payload = {};
  try {
    payload = await response.json();
  } catch {
    payload = {};
  }

  if (!response.ok) {
    const detail = payload.detail || payload.message || `请求失败（${response.status}）`;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }

  return payload;
}

function stopPolling() {
  if (app.pollTimer !== null) {
    clearTimeout(app.pollTimer);
    app.pollTimer = null;
  }
}

function currentToken() {
  return `${app.generation}:${app.sessionId}:${app.mode}`;
}

function invalidateRequests() {
  app.generation += 1;
  app.busy = false;
  app.pendingVote = false;
  app.mediaError = false;
  app.pairReady = false;
  app.currentPairId = "";
  app.replayKey = "";
  stopPolling();
  return currentToken();
}

function sessionUrl(sessionId, mode) {
  return `${API_BASE}/${encodeURIComponent(sessionId)}?mode=${encodeURIComponent(mode)}`;
}

function findQuery(payload) {
  const candidates = [payload, payload.session, payload.state];
  for (const candidate of candidates) {
    if (candidate && typeof candidate.query === "string") {
      return candidate.query;
    }
  }
  return "";
}

function protocolOf(state) {
  return state?.protocol || state?.session?.protocol || state?.summary?.protocol || "replacement_v1";
}

function sessionOptionLabel(session) {
  if (session.protocol === "local_motion_v1") return `第 ${session.video_index + 1} 部 · ${session.video_name} · ${session.done}/${session.total}`;
  if (session.protocol === "qwen_favorite_rank_v1") return session.video_name;
  if (session.protocol === "moviepy_loop_v2") {
    return `${session.video_name} · MoviePy · 共同 ${session.budget} 点 · ${session.id.slice(0, 8)}`;
  }
  const label = session.protocol === "additive_v2"
    ? `第二轮 · 基础 ${session.budget} + 每组额外 ${session.extra_budget}`
    : `旧版替换采样 · 每组预算 ${session.budget ?? "未知"}`;
  return `${session.video_name} · ${label} · ${session.id.slice(0, 8)}`;
}

function experimentLabels(state) {
  if (protocolOf(state) === "local_motion_v1") return ["A 时间补点", "B 局部帧差补点"];
  if (protocolOf(state) === "qwen_favorite_rank_v1") return ["A 基础排序", "B 基础排序 + 收藏相似度"];
  if (protocolOf(state) === "moviepy_loop_v2") return ["A 原窗口", "B MoviePy 首尾匹配"];
  if (protocolOf(state) === "additive_v2") {
    return ["A 共同基础点 + 确定性时间补点", "B 共同基础点 + Lighthouse 提案补点"];
  }
  return ["A 定时采样", "B 定时采样+Lighthouse"];
}

function samplingDescription(state) {
  const counts = state?.sampling || state?.summary?.sampling;
  if (protocolOf(state) === "local_motion_v1" && counts) {
    return `共同采样 ${counts.common_count} 点 · 每组 ${counts.slots} 个补点名额 · 每段 ${counts.window_s} 秒`;
  }
  if (protocolOf(state) === "qwen_favorite_rank_v1") {
    return `共用 ${counts.base_count} 个采样点、${counts.candidates} 个候选 · 对比前 ${counts.depth} 名 · ${counts.unchanged} 个位置相同`;
  }
  const budget = state?.budget ?? state?.session?.budget;
  const extra = state?.extra_budget ?? state?.session?.extra_budget;
  if (protocolOf(state) === "moviepy_loop_v2") {
    return state.status === "ready"
      ? `共用 ${counts.base_count} 点 · 窗口相同 ${counts.unchanged} 对（免投票）`
      : `共同基础采样 ${budget} 点`;
  }
  if (protocolOf(state) === "additive_v2") {
    const prefix = Number.isInteger(Number(budget)) && Number.isInteger(Number(extra))
      ? `共同基础预算 ${budget} 点，每组额外预算 ${extra} 点` : "共同基础采样点保留在两组中";
    if (counts && Number.isFinite(Number(counts.base_count)) && state?.status !== "running") {
      if (counts.extra_a_count === 0 && counts.extra_b_count === 0) {
        return `${prefix} · 实际共用 ${counts.base_count} 点，两组额外点均为 0，本次只能比较相同采样点生成的窗口`;
      }
      return `${prefix} · 实际基础 ${counts.base_count} 点，A 额外 ${counts.extra_a_count ?? "?"} 点，B 额外 ${counts.extra_b_count ?? "?"} 点`;
    }
    if (state?.status === "running") {
      return `${prefix} · 实际采样统计生成中`;
    }
    return `${prefix} · 实际采样数量未知`;
  }
  return Number.isFinite(Number(budget)) ? `旧版替换式方案 · 每组预算上限 ${budget} 点` : "旧版替换式方案 · 历史采样统计未知";
}

function setSession(payload, enteredId = "") {
  const id = payload.id || payload.session_id || payload.session?.id || enteredId;
  if (!id) {
    throw new Error("响应中没有实验 ID");
  }

  app.sessionId = String(id);
  const token = invalidateRequests();
  if (![...elements.sessionInput.options].some(option => option.value === app.sessionId)) {
    elements.sessionInput.add(new Option(sessionOptionLabel({
      id: app.sessionId, video_name: payload.video_name || elements.videoPath.value,
      protocol: payload.protocol, budget: payload.budget, extra_budget: payload.extra_budget
    }), app.sessionId));
  }
  elements.sessionInput.value = app.sessionId;
  app.state = null;
  app.pendingVote = false;
  elements.cards.replaceChildren();
  elements.voteButtons.replaceChildren();
  elements.summaryPanel.hidden = true;
  elements.queryDisplay.hidden = true;
  elements.sessionLabel.textContent = `实验 ID · ${app.sessionId}`;
  setStatus("正在连接实验…");

  const query = findQuery(payload);
  if (query) {
    showQuery(query);
  }

  if (payload.status || payload.progress || payload.pair || payload.summary) {
    acceptState(payload, token);
  } else {
    pollNow(token);
  }
}

function showQuery(query) {
  elements.queryDisplay.textContent = `比较问题：${query}`;
  elements.queryDisplay.hidden = false;
}

function schedulePoll(token, delay = 1400) {
  stopPolling();
  if (!tokenIsCurrent(token) || !app.state || app.state.status !== "running") {
    return;
  }

  app.pollTimer = setTimeout(() => pollNow(token), delay);
}

function tokenIsCurrent(token) {
  return token === currentToken();
}

function acceptState(nextState, token) {
  if (!tokenIsCurrent(token) || !nextState || typeof nextState !== "object") {
    return;
  }

  app.state = nextState;
  elements.mode.disabled = ["moviepy_loop_v2", "local_motion_v1"].includes(protocolOf(nextState));
  if (elements.mode.disabled) elements.mode.value = app.mode = "action";
  if (protocolOf(nextState) === "qwen_favorite_rank_v1") {
    elements.mode.disabled = true;
    elements.mode.value = app.mode = "rank";
  }
  const query = findQuery(nextState);
  if (query) {
    showQuery(query);
  }

  renderState();
  if (nextState.status === "running") {
    schedulePoll(token);
  } else {
    stopPolling();
  }
}

async function pollNow(token = currentToken()) {
  if (!tokenIsCurrent(token) || app.busy || !app.sessionId) {
    return;
  }

  app.busy = true;
  try {
    const payload = await requestJson(sessionUrl(app.sessionId, app.mode));
    acceptState(payload, token);
  } catch (error) {
    if (tokenIsCurrent(token)) {
      setStatus(error.message || "读取实验失败", true);
      schedulePoll(token, 2400);
    }
  } finally {
    if (tokenIsCurrent(token)) {
      app.busy = false;
    }
  }
}

function progressValues(state) {
  const progress = state.progress || {};
  const done = Number(progress.done ?? state.done ?? 0);
  const total = Number(progress.total ?? state.total ?? 0);
  return {
    done: Number.isFinite(done) ? done : 0,
    total: Number.isFinite(total) ? total : 0
  };
}

function stateIsComplete(state) {
  if (state.status === "complete" || state.status === "completed" || state.status === "done") {
    return true;
  }

  const { done, total } = progressValues(state);
  return state.status === "ready" && done >= total && !state.pair;
}

function stateIsFailed(state) {
  return state.status === "failed" || state.status === "error";
}

function hasPair(pair) {
  return Boolean(pair && pair.id);
}

function renderState() {
  const state = app.state;
  if (!state) {
    return;
  }

  const { done, total } = progressValues(state);
  elements.progress.max = Math.max(total, 1);
  elements.progress.value = Math.min(done, elements.progress.max);

  const query = findQuery(state);
  if (query) {
    showQuery(query);
  }

  if (stateIsFailed(state)) {
    app.pairReady = false;
    elements.pairTitle.textContent = "实验未能完成";
    elements.cards.replaceChildren();
    elements.voteButtons.replaceChildren();
    elements.retryNotice.hidden = true;
    hideSummary();
    setStatus(state.error || state.message || "实验失败", true);
    return;
  }

  if (state.status === "running") {
    app.pairReady = false;
    elements.pairTitle.textContent = "正在准备候选片段";
    elements.cards.replaceChildren();
    elements.voteButtons.replaceChildren();
    elements.retryNotice.hidden = true;
    hideSummary();
    setStatus(state.message || "正在分析视频…");
    return;
  }

  if (stateIsComplete(state)) {
    app.pairReady = false;
    elements.pairTitle.textContent = total ? "全部比较完成" : "两组均没有通过筛选的候选";
    if (!total && state.sampling?.unchanged) elements.pairTitle.textContent = "所有候选的窗口均相同，无需投票";
    if (favoriteRankPage && !total && state.sampling?.depth) elements.pairTitle.textContent = "前列排名完全相同，无需投票";
    elements.cards.replaceChildren();
    elements.voteButtons.replaceChildren();
    elements.retryNotice.hidden = true;
    setStatus("实验已完成");
    renderSummary(state.summary);
    return;
  }

  if (hasPair(state.pair)) {
    renderPair(state.pair, done, total);
    return;
  }

  app.pairReady = false;
  elements.pairTitle.textContent = "等待下一项比较";
  elements.cards.replaceChildren();
  elements.voteButtons.replaceChildren();
  elements.retryNotice.hidden = true;
  hideSummary();
  setStatus(state.message || "实验就绪");
}

function hideSummary() {
  elements.summaryPanel.hidden = true;
  elements.summary.replaceChildren();
}

function summaryCounts(summary) {
  const { A, B } = summary.arms;
  return {
    aWins: A.wins, aKeep: A.single_keep, aSkip: A.single_skip,
    bWins: B.wins, bKeep: B.single_keep, bSkip: B.single_skip,
    tie: summary.tie, neither: summary.neither
  };
}

function renderSummary(summary) {
  if (!summary) {
    hideSummary();
    return;
  }

  const counts = summaryCounts(summary);
  const labels = experimentLabels(app.state || summary);
  if (localMotionPage) {
    const p = document.createElement("p");
    p.textContent = `不同窗口中值得保留：时间补点 ${counts.aWins + counts.tie} 段，局部帧差补点 ${counts.bWins + counts.tie} 段。两侧都保留 ${counts.tie} 组，都跳过 ${counts.neither} 组。相同窗口免评 ${app.state.sampling.unchanged} 组。`;
    elements.summary.replaceChildren(p);
    elements.summaryPanel.hidden = false;
    showLocalMotionBatch(app.sessionId, p);
    return;
  }
  const rows = [
    [labels[0], counts.aWins, counts.aKeep, counts.aSkip],
    [labels[1], counts.bWins, counts.bKeep, counts.bSkip]
  ];
  const table = document.createElement("table");
  table.className = "summary-table";
  table.innerHTML = `
    <thead><tr><th>方案</th><th>胜出</th><th>单侧保留</th><th>单侧跳过</th></tr></thead>
    <tbody>${rows.map(row => `
      <tr><th>${escapeHtml(row[0])}</th><td>${row[1]}</td><td>${row[2]}</td><td>${row[3]}</td></tr>
    `).join("")}</tbody>
  `;
  const footer = document.createElement("p");
  footer.textContent = `${samplingDescription(app.state || summary)} · 平局 ${counts.tie} 次 · 都不选 ${counts.neither} 次`;
  if (favoriteRankPage && summary.top3_wins) {
    footer.textContent += ` · 前三名 A 胜 ${summary.top3_wins.A}，B 胜 ${summary.top3_wins.B} · 按名次加权的 B 净优势 ${(100 * summary.discounted_net).toFixed(1)}%（正值偏向 B）`;
  }
  elements.summary.replaceChildren(table, footer);
  elements.summaryPanel.hidden = false;
  if (favoriteRankPage) showBatchResult(app.sessionId, footer);
}

async function showLocalMotionBatch(id, footer) {
  try {
    const result = await requestJson(`${API_BASE}/${encodeURIComponent(id)}/local-motion-result`);
    const sessions = await requestJson(API_BASE);
    if (id !== app.sessionId || !footer.isConnected) return;
    const line = document.createElement("p");
    line.textContent = `整批已评完 ${result.completed}/${result.videos} 部。`;
    if (result.net !== undefined) line.textContent += ` 共 ${result.judged} 组不同窗口，时间补点保留 ${result.kept_a} 段，局部帧差补点保留 ${result.kept_b} 段，净增 ${result.net} 段。`;
    footer.after(line);
    const pending = sessions.filter(s => s.protocol === "local_motion_v1" && s.done < s.total)
      .sort((a, b) => a.video_index - b.video_index);
    for (const s of sessions.filter(s => s.protocol === "local_motion_v1")) {
      const option = [...elements.sessionInput.options].find(o => o.value === s.id);
      if (option) option.textContent = sessionOptionLabel(s);
    }
    if (pending.length) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "评下一部视频";
      button.onclick = () => { elements.sessionInput.value = pending[0].id; resumeSession(); };
      line.after(button);
    }
  } catch {
    if (footer.isConnected) footer.append(" · 暂时无法读取整批进度。");
  }
}

async function showBatchResult(id, footer) {
  try {
    const result = await requestJson(`${API_BASE}/${encodeURIComponent(id)}/favorite-ranking-result`);
    if (id !== app.sessionId || !footer.isConnected) return;
    const p = document.createElement("p");
    p.textContent = `整批进度：${result.completed} / ${result.videos} 部已评完。`;
    if (result.net !== undefined) {
      p.textContent += ` 按视频等权的 B 净优势 ${(result.net * 100).toFixed(1)}%，${result.favor_b} 部偏向 B。前三名 A 胜 ${result.top3.A}，B 胜 ${result.top3.B}。`;
      p.textContent += result.trial ? " 本轮支持小范围试用收藏重排。" : " 本轮建议保留基础排序，收藏重排继续作为实验。";
    }
    footer.after(p);
  } catch {
    if (footer.isConnected) footer.append(" · 暂时无法读取整批汇总，请刷新重试。");
  }
}

function itemUrl(item, kind = "preview") {
  if (!item) {
    return "";
  }
  if (kind === "context") {
    return item.context_url || item.contextUrl || "";
  }
  return item.url || item.preview_url || item.previewUrl || "";
}

function rankForPair(pair) {
  return pair.rank ?? pair.rank_number ?? pair.position ?? "";
}

function renderPair(pair, done, total) {
  const token = currentToken();
  const pairId = String(pair.id);
  const pairChanged = app.currentPairId !== pairId;
  app.currentPairId = pairId;
  app.pairReady = false;
  elements.retryNotice.hidden = true;
  hideSummary();

  const rank = rankForPair(pair);
  const rankMode = app.mode === "rank";
  const rankText = rankMode && rank !== "" ? ` · 排名 ${rank}` : "";
  const labels = experimentLabels(app.state);
  elements.pairTitle.textContent = `比较项 ${Math.min(done + 1, total || done + 1)} / ${total || "?"}${rankText} · ${labels[0]}；${labels[1]} · ${samplingDescription(app.state)}`;
  if (localMotionPage) elements.pairTitle.textContent = `第 ${done + 1} / ${total} 组 · ${samplingDescription(app.state)}`;
  setStatus("等待两段视频就绪…");

  const sides = [
    { key: "左侧", item: pair.left },
    { key: "右侧", item: pair.right }
  ];
  elements.cards.replaceChildren();

  if (pairChanged) {
    app.replayKey = "";
  }

  const mediaElements = [];
  for (const side of sides) {
    const card = document.createElement("article");
    card.className = "card";

    const heading = document.createElement("h3");
    const label = document.createElement("span");
    label.textContent = side.key;
    heading.appendChild(label);

    const rankLabel = document.createElement("span");
    rankLabel.className = "hint";
    rankLabel.textContent = rankMode && rank !== "" ? `排名 ${rank}` : "";
    heading.appendChild(rankLabel);
    card.appendChild(heading);

    const src = itemUrl(side.item);
    if (!src) {
      const placeholder = document.createElement("div");
      placeholder.className = "video-placeholder";
      placeholder.textContent = "此侧没有候选片段";
      card.appendChild(placeholder);
    } else {
      const video = document.createElement("video");
      video.src = src;
      video.muted = true;
      video.loop = true;
      video.playsInline = true;
      video.preload = "auto";
      video.controls = true;
      video.dataset.side = side.key;
      video.addEventListener("loadeddata", () => onMediaReady(token, pairId));
      video.addEventListener("canplay", () => onMediaReady(token, pairId));
      video.addEventListener("error", () => onMediaError(token, pairId));
      card.appendChild(video);
      mediaElements.push(video);

      const footer = document.createElement("div");
      footer.className = "cardfoot";
      const contextUrl = itemUrl(side.item, "context");
      const contextButton = document.createElement("button");
      contextButton.type = "button";
      contextButton.className = "secondary";
      contextButton.textContent = "查看上下文";
      contextButton.disabled = !contextUrl;
      contextButton.addEventListener("click", () => openContext(contextUrl));
      footer.appendChild(contextButton);
      card.appendChild(footer);
    }

    elements.cards.appendChild(card);
  }

  const votes = document.createElement("div");
  votes.className = "votes";
  const bothPresent = Boolean(sides[0].item && sides[1].item);
  const choices = localMotionPage
    ? [["left", "仅保留左侧"], ["right", "仅保留右侧"], ["tie", "两侧都保留"], ["neither", "两侧都跳过"]]
    : bothPresent
    ? [["left", "左边更好"], ["right", "右边更好"], ["tie", "平局"], ["neither", "都不选"]]
    : [["single_keep", "值得留"], ["single_skip", "不值得留"]];

  for (const [choice, label] of choices) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.disabled = true;
    button.dataset.choice = choice;
    button.addEventListener("click", () => submitVote(pair, choice, token));
    votes.appendChild(button);
  }

  elements.voteButtons.replaceChildren(votes);
  app.mediaError = false;

  if (mediaElements.length === 0) {
    app.pairReady = true;
    enableVotes();
    setStatus("比较项已就绪");
  } else {
    for (const video of mediaElements) {
      video.load();
    }
    if (mediaElements.length === 1) {
      const onlyVideo = mediaElements[0];
      onlyVideo.addEventListener("canplay", () => {
        if (tokenIsCurrent(token) && app.currentPairId === pairId) {
          app.pairReady = true;
          enableVotes();
          playPair(mediaElements, `${token}:${pairId}`);
          setStatus("比较项已就绪");
        }
      }, { once: true });
    }
  }
}

function onMediaReady(token, pairId) {
  if (!tokenIsCurrent(token) || app.currentPairId !== pairId || app.mediaError) {
    return;
  }

  const videos = [...elements.cards.querySelectorAll("video")];
  if (!videos.length) {
    return;
  }

  const allReady = videos.every(video => video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA);
  if (!allReady) {
    return;
  }

  app.pairReady = true;
  enableVotes();
  playPair(videos, `${token}:${pairId}`);
  setStatus("两段视频已就绪");
}

function onMediaError(token, pairId) {
  if (!tokenIsCurrent(token) || app.currentPairId !== pairId) {
    return;
  }

  app.mediaError = true;
  app.pairReady = false;
  elements.retryNotice.hidden = false;
  disableVotes();
  setStatus("视频加载失败，可重试", true);
}

function enableVotes() {
  if (!app.pairReady || app.mediaError || app.pendingVote) {
    return;
  }
  for (const button of elements.voteButtons.querySelectorAll("button")) {
    button.disabled = false;
  }
}

function disableVotes() {
  for (const button of elements.voteButtons.querySelectorAll("button")) {
    button.disabled = true;
  }
}

async function playPair(videos, key) {
  if (app.replayKey === key || app.replayPromise) {
    return;
  }

  app.replayKey = key;
  app.replayPromise = (async () => {
    const first = videos[0];
    if (!first) {
      return;
    }
    try {
      await first.play();
    } catch {
      return;
    }
    for (const video of videos.slice(1)) {
      try {
        video.currentTime = first.currentTime;
        await video.play();
      } catch {
        // A visible retry and manual controls remain available if playback is blocked.
      }
    }
  })();

  await app.replayPromise;
  app.replayPromise = null;
}

async function replayInSync() {
  const videos = [...elements.cards.querySelectorAll("video")];
  if (videos.length === 0 || !app.pairReady || app.mediaError) {
    return;
  }

  app.replayKey = "";
  const first = videos[0];
  for (const video of videos) {
    try {
      video.currentTime = 0;
      video.pause();
    } catch {
      // Ignore media elements that are still changing sources.
    }
  }
  await playPair(videos, `${currentToken()}:${app.currentPairId}:manual`);
}

async function retryMedia() {
  const token = currentToken();
  const pairId = app.currentPairId;
  const videos = [...elements.cards.querySelectorAll("video")];
  if (!videos.length) {
    await pollNow(token);
    return;
  }

  app.mediaError = false;
  app.pairReady = false;
  elements.retryNotice.hidden = true;
  setStatus("正在重试视频…");
  for (const video of videos) {
    video.dataset.retrying = "true";
    video.load();
  }

  const ready = videos.map(video => new Promise(resolve => {
    if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) {
      resolve(true);
      return;
    }

    const onReady = () => finish(true);
    const onError = () => finish(false);
    const finish = value => {
      video.removeEventListener("loadeddata", onReady);
      video.removeEventListener("canplay", onReady);
      video.removeEventListener("error", onError);
      resolve(value);
    };

    video.addEventListener("loadeddata", onReady);
    video.addEventListener("canplay", onReady);
    video.addEventListener("error", onError);
  }));

  const results = await Promise.all(ready);
  if (!tokenIsCurrent(token) || app.currentPairId !== pairId) {
    return;
  }
  if (results.some(result => !result)) {
    app.mediaError = true;
    elements.retryNotice.hidden = false;
    setStatus("视频仍无法播放，请检查媒体地址", true);
    return;
  }

  app.pairReady = true;
  enableVotes();
  await playPair(videos, `${token}:${pairId}:retry`);
  setStatus("两段视频已就绪");
}

function openContext(url) {
  if (!url) {
    return;
  }

  elements.contextVideo.pause();
  elements.contextVideo.removeAttribute("src");
  elements.contextVideo.src = url;
  elements.contextVideo.currentTime = 0;
  elements.contextDialog.hidden = false;
  elements.contextVideo.load();
  elements.contextVideo.play().catch(() => {});
}

function closeContext() {
  elements.contextVideo.pause();
  elements.contextVideo.removeAttribute("src");
  elements.contextVideo.load();
  elements.contextDialog.hidden = true;
}

async function submitVote(pair, choice, token) {
  if (!tokenIsCurrent(token) || app.pendingVote || !app.pairReady || app.mediaError) {
    return;
  }

  app.pendingVote = true;
  disableVotes();
  const mode = app.mode;
  const sessionId = app.sessionId;
  const pairId = pair.id;

  try {
    const payload = await requestJson(`${API_BASE}/${encodeURIComponent(sessionId)}/votes`, {
      method: "POST",
      body: JSON.stringify({ mode, pair_id: pairId, choice })
    });

    if (!tokenIsCurrent(token)) {
      return;
    }

    app.pendingVote = false;
    app.pairReady = false;
    app.replayKey = "";
    app.currentPairId = "";
    acceptState(payload, token);
  } catch (error) {
    if (tokenIsCurrent(token)) {
      app.pendingVote = false;
      enableVotes();
      setStatus(error.message || "提交选择失败", true);
    }
  }
}

async function startSession(event) {
  event.preventDefault();
  if (app.pendingVote) {
    return;
  }

  const videoPath = elements.videoPath.value.trim();
  const query = elements.query.value.trim();
  const budget = Number(elements.budget.value);
  const extraBudget = Number(elements.extraBudget.value);

  if (!videoPath) {
    setStatus("请输入视频文件路径", true);
    elements.videoPath.focus();
    return;
  }
  if (!Number.isInteger(budget) || budget < 2 || budget > 128) {
    setStatus("共同基础预算必须是 2 到 128 之间的整数", true);
    elements.budget.focus();
    return;
  }
  if (!Number.isInteger(extraBudget) || extraBudget < 1 || extraBudget > 128) {
    setStatus("每组额外预算必须是 1 到 128 之间的整数", true);
    elements.extraBudget.focus();
    return;
  }

  app.sessionId = "";
  const token = invalidateRequests();
  app.state = null;
  elements.startButton.disabled = true;
  setStatus("正在创建实验…");
  hideSummary();
  elements.cards.replaceChildren();
  elements.voteButtons.replaceChildren();

  try {
    const payload = await requestJson(API_BASE, {
      method: "POST",
      body: JSON.stringify({ video_path: videoPath, query, protocol: moviepyPage ? "moviepy_loop_v2" : "additive_v2", budget, extra_budget: extraBudget })
    });

    if (!tokenIsCurrent(token)) {
      return;
    }

    setSession({ ...payload, protocol: payload.protocol || (moviepyPage ? "moviepy_loop_v2" : "additive_v2"), budget, extra_budget: extraBudget });
  } catch (error) {
    if (tokenIsCurrent(token)) {
      setStatus(error.message || "创建实验失败", true);
    }
  } finally {
    elements.startButton.disabled = false;
  }
}

async function resumeSession() {
  const id = elements.sessionInput.value.trim();
  if (!id) {
    setStatus("请输入实验 ID", true);
    elements.sessionInput.focus();
    return;
  }

  app.sessionId = id;
  const token = invalidateRequests();
  app.state = null;
  elements.sessionLabel.textContent = `实验 ID · ${id}`;
  elements.cards.replaceChildren();
  elements.voteButtons.replaceChildren();
  hideSummary();
  setStatus("正在读取实验…");

  try {
    const payload = await requestJson(sessionUrl(id, app.mode));
    if (!tokenIsCurrent(token)) {
      return;
    }
    setSession(payload, id);
  } catch (error) {
    if (tokenIsCurrent(token)) {
      setStatus(error.message || "无法继续该实验", true);
    }
  }
}

elements.form.addEventListener("submit", startSession);
elements.resumeButton.addEventListener("click", resumeSession);
elements.sessionInput.addEventListener("keydown", event => {
  if (event.key === "Enter") {
    event.preventDefault();
    resumeSession();
  }
});
elements.mode.addEventListener("change", () => {
  app.mode = elements.mode.value;
  if (app.sessionId) {
    const token = invalidateRequests();
    app.state = null;
    elements.cards.replaceChildren();
    elements.voteButtons.replaceChildren();
    hideSummary();
    setStatus("正在读取所选比较方式…");
    pollNow(token);
  }
});
elements.syncButton.addEventListener("click", replayInSync);
elements.retryButton.addEventListener("click", retryMedia);
elements.closeDialog.addEventListener("click", closeContext);
elements.contextDialog.addEventListener("click", event => {
  if (event.target === elements.contextDialog) {
    closeContext();
  }
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !elements.contextDialog.hidden) {
    closeContext();
  }
});

async function beginInitialSession() {
  let firstPending;
  try {
    const sessions = await requestJson(API_BASE);
    if (localMotionPage) sessions.sort((a, b) => a.video_index - b.video_index);
    for (const session of sessions) {
      if ((session.protocol === "local_motion_v1") !== localMotionPage) continue;
      if ((session.protocol === "qwen_favorite_rank_v1") !== favoriteRankPage) continue;
      if (session.protocol === "moviepy_loop_v1" || (session.protocol === "moviepy_loop_v2") !== moviepyPage) continue;
      elements.sessionInput.add(new Option(sessionOptionLabel(session), session.id));
      if (localMotionPage && !firstPending && session.done < session.total) firstPending = session.id;
    }
  } catch (error) {
    setStatus(error.message, true);
  }
  const initialId = new URLSearchParams(window.location.search).get("session_id") ||
    (localMotionPage && (firstPending || elements.sessionInput.options[1]?.value)) ||
    (favoriteRankPage && elements.sessionInput.options[1]?.value);
  if (initialId && (!localMotionPage || [...elements.sessionInput.options].some(o => o.value === initialId))) {
    elements.sessionInput.value = initialId;
    resumeSession();
  }
}

if (localMotionPage) {
  document.title = document.querySelector("h1").textContent = "短动作补点盲评";
  document.querySelector("header p").textContent = "同一时间段的两个候选，各播放 4 秒。左右位置随机，分别判断是否值得保留。";
  elements.form.closest("section").hidden = true;
  elements.mode.closest("label").hidden = true;
  elements.mode.value = app.mode = "action";
}
if (favoriteRankPage) {
  document.title = document.querySelector("h1").textContent = "收藏相似度排名盲评";
  elements.form.closest("section").hidden = true;
  elements.mode.value = app.mode = "rank";
  elements.mode.disabled = true;
}
if (moviepyPage) {
  document.title = document.querySelector("h1").textContent = "MoviePy 循环窗口对比";
  elements.budget.value = 48;
  elements.extraBudget.closest("label").hidden = true;
  elements.query.closest("label").hidden = true;
  elements.mode.disabled = true;
}
beginInitialSession();
</script>
</body>
</html>"""


@router.get("/lighthouse-ab", response_class=HTMLResponse)
@router.get("/moviepy-ab", response_class=HTMLResponse)
@router.get("/favorite-rank-ab", response_class=HTMLResponse)
@router.get("/local-motion-ab", response_class=HTMLResponse)
async def lighthouse_ab_page() -> HTMLResponse:
    return HTMLResponse(_PAGE)
