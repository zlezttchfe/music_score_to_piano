/* 乐谱识别播放器前端。
 *
 * 功能：上传识别、历史打开、OSMD 渲染、Tone.js 播放、运行环境展示。
 */

const form = document.getElementById('upload-form');
const filesInput = document.getElementById('files');
const statusEl = document.getElementById('status');
const submitBtn = document.getElementById('submit-btn');
const playerEl = document.getElementById('player');
const emptyWorkspaceEl = document.getElementById('empty-workspace');
const playBtn = document.getElementById('play-btn');
const pauseBtn = document.getElementById('pause-btn');
const stopBtn = document.getElementById('stop-btn');
const bpmRange = document.getElementById('bpm');
const bpmVal = document.getElementById('bpm-val');
const progressEl = document.getElementById('progress');
const dlMusicxml = document.getElementById('dl-musicxml');
const dlMidi = document.getElementById('dl-midi');
const recordBtn = document.getElementById('record-btn');
const historyListEl = document.getElementById('history-list');
const refreshHistoryBtn = document.getElementById('refresh-history-btn');
const clearHistoryBtn = document.getElementById('clear-history-btn');
const enginePill = document.getElementById('engine-pill');
const engineSummaryStatus = document.getElementById('engine-summary-status');
const engineCurrent = document.getElementById('engine-current');
const engineBrowseBtn = document.getElementById('engine-browse-btn');
const engineConfig = document.getElementById('engine-config');
const currentScoreEl = document.getElementById('current-score');
// 进度面板元素
const progressPanelEl = document.getElementById('progress-panel');
const progressLabelEl = document.getElementById('progress-label');
const progressTrackEl = document.getElementById('progress-track');
const progressFillEl = document.getElementById('progress-fill');

let osmd = null;
let partPlayEvents = [];
let cursorTimeline = [];
let scheduledIds = [];
let piano = null;
let totalSec = 0;
let isPaused = false;
let recorder = null;
let isRecording = false;
let currentCursorStep = 0;
let currentJobId = null;

// ---------------------------------------------------------- progress panel
// ---------------------------------------------------------- progress panel
// phase: 'idle' | 'running' | 'done' | 'error'
// UI 只显示 label + 进度条，不显示页数/百分比/STAGE 任何数字。
function setProgress(phase) {
  if (!progressPanelEl) return;
  progressPanelEl.classList.remove('idle', 'running', 'done', 'error');
  progressPanelEl.classList.add(phase);
  if (progressLabelEl) {
    if (phase === 'running') progressLabelEl.textContent = '识别中';
    else if (phase === 'done') progressLabelEl.textContent = '识别完成';
    else if (phase === 'error') progressLabelEl.textContent = '识别失败';
    else progressLabelEl.textContent = '准备就绪';
  }
  if (progressFillEl) {
    if (phase === 'running') {
      progressFillEl.classList.add('indeterminate');
    } else {
      progressFillEl.classList.remove('indeterminate');
      progressFillEl.style.width = phase === 'done' ? '100%' : '0%';
    }
  }
  if (progressTrackEl) {
    progressTrackEl.setAttribute('aria-valuenow', phase === 'done' ? '100' : '0');
  }
}

function countBackendEvents(events) {
  if (!Array.isArray(events)) return 0;
  if (Array.isArray(events[0])) {
    return events.reduce((s, p) => s + (Array.isArray(p) ? p.length : 0), 0);
  }
  return events.length;
}

function formatDate(value) {
  if (!value) return '未知时间';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return '未知时间';
  return d.toLocaleString('zh-CN', { hour12: false });
}

function showPlayer() {
  playerEl.hidden = false;
  if (emptyWorkspaceEl) emptyWorkspaceEl.hidden = true;
}

function setButtonsBusy(isBusy, progressText) {
  submitBtn.disabled = isBusy;
  if (isBusy) {
    submitBtn.textContent = progressText || '识别中，请不要进行其他操作';
  } else {
    submitBtn.textContent = '开始识别';
  }
}

function makeJobId() {
  const ts = Math.floor(Date.now() / 1000);
  // crypto.getRandomValues 在某些浏览器会拒纯 HTTP 页面，这里作 fallback。
  let rnd;
  try {
    if (typeof crypto !== 'undefined' && crypto.getRandomValues) {
      rnd = Array.from(crypto.getRandomValues(new Uint8Array(4)))
        .map((b) => b.toString(16).padStart(2, '0'))
        .join('');
    } else {
      throw new Error('crypto unavailable');
    }
  } catch (e) {
    rnd = Math.floor(Math.random() * 0xffffffff).toString(16).padStart(8, '0');
  }
  return `${ts}_${rnd}`;
}

// ---------------------------------------------------------- version marker
console.log('[app.js v=14] loaded at', new Date().toISOString());
// 初始化进度面板为空闲态
setProgress('idle');

// ---------------------------------------------------------- status helpers
function setStatus(msg, kind = 'info') {
  statusEl.className = 'status ' + kind;
  statusEl.textContent = msg;
}

// ---------------------------------------------------------- upload + transcribe
form.addEventListener('submit', async (e) => {
  e.preventDefault();
  const files = Array.from(filesInput.files);
  if (files.length === 0) {
    setStatus('请先选择图片', 'error');
    return;
  }

  const fd = new FormData();
  const clientJobId = makeJobId();
  fd.append('job_id', clientJobId);
  files.forEach(f => fd.append('files', f));

  setButtonsBusy(true);
  setStatus(`正在识别 ${files.length} 张图，每页约 1-3 分钟，请不要刷新页面、不要点其他按钮、不要重复上传。`, 'info');
  setProgress('running');
  console.log('[app.js v=14] form submit, files=', files.length, 'jobId=', clientJobId);

  // 轮询状态：默默走 setInterval 1.5s 一次，仅用于提前收到 done 事件。
  // UI 只显示「识别中」+ indeterminate 进度条。
  let pollStopped = false;
  let pollInterval = null;
  const stopPoll = () => {
    pollStopped = true;
    if (pollInterval) clearInterval(pollInterval);
    pollInterval = null;
  };
  const tickPoll = async () => {
    if (pollStopped) return;
    try {
      const url = `/api/transcribe/progress/${encodeURIComponent(clientJobId)}?_=${Date.now()}`;
      const r = await fetch(url, { cache: 'no-store' });
      if (r.ok) {
        const p = await r.json();
        console.log(`[progress poll] done=${p.completed_pages}/${p.total_pages} page=${p.current_page} stage=${p.stage} done_flag=${p.done}`);
        if (p.done) stopPoll();
      } else {
        console.warn(`[progress poll] HTTP ${r.status}`);
      }
    } catch (err) {
      console.warn(`[progress poll] failed:`, err);
    }
  };
  setTimeout(tickPoll, 0);
  pollInterval = setInterval(tickPoll, 1500);

  try {
    const resp = await fetch('/api/transcribe', { method: 'POST', body: fd });
    if (!resp.ok) {
      const txt = await resp.text();
      throw new Error(`HTTP ${resp.status}: ${txt}`);
    }
    const data = await resp.json();
    setStatus('识别完成，正在加载乐谱...', 'info');
    setProgress('done');
    await loadAndRender(data.musicxml_url, data.events, data.job_id, {
      title: files[0].name,
      pages: data.pages,
    });
    await loadHistory();
    const totalEvents = countBackendEvents(data.events);
    const eventMsg = totalEvents ? `事件：${totalEvents}` : '时间轴生成失败，已回退到谱面渲染播放';
    setStatus(`识别完成（页数：${data.pages}，${eventMsg}）`, 'success');
    // 保留 3s 让用户看清「识别完成」后再退为「准备就绪」
    setTimeout(() => setProgress('idle'), 3000);
  } catch (err) {
    console.error(err);
    setStatus('识别失败：' + (err.message || err), 'error');
    setProgress('error');
  } finally {
    stopPoll();
    setButtonsBusy(false);
  }
});

// ---------------------------------------------------------- history
async function loadHistory() {
  try {
    const resp = await fetch('/api/history');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    renderHistory(data.items || []);
  } catch (err) {
    historyListEl.innerHTML = `<div class="empty-state">历史加载失败：${escapeHtml(err.message || err)}</div>`;
  }
}

function renderHistory(items) {
  if (!items.length) {
    historyListEl.innerHTML = '<div class="empty-state">还没有历史。识别一次后会自动出现在这里。</div>';
    return;
  }
  historyListEl.innerHTML = items.slice(0, 80).map((item) => {
    const title = escapeHtml(item.title || item.job_id);
    const meta = `${formatDate(item.created_at)} · ${item.pages || 0} 页 · ${Math.round((item.size || 0) / 1024)} KB`;
    const safeJob = escapeHtml(item.job_id);
    return `
      <div class="history-item" data-job-id="${safeJob}">
        <button class="history-main" type="button" data-action="open">
          <strong>${title}</strong>
          <span class="history-meta">${escapeHtml(meta)}</span>
        </button>
        <div class="history-tools">
          <button class="icon-btn" type="button" data-action="rename" title="重命名" aria-label="重命名">✎</button>
          <button class="icon-btn danger" type="button" data-action="delete" title="删除" aria-label="删除">✕</button>
        </div>
      </div>
    `;
  }).join('');
}

historyListEl.addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-action]');
  if (!btn) return;
  const item = btn.closest('.history-item');
  if (!item) return;
  const jobId = item.dataset.jobId;
  const action = btn.dataset.action;
  if (action === 'open') {
    await openHistory(jobId);
  } else if (action === 'rename') {
    const current = item.querySelector('.history-main strong')?.textContent || '';
    const next = prompt('修改名称：', current);
    if (next == null) return;
    const title = next.trim();
    if (!title) {
      setStatus('名称不能为空', 'error');
      return;
    }
    if (title === current) return;
    try {
      const resp = await fetch(`/api/history/${encodeURIComponent(jobId)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title }),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${await resp.text()}`);
      setStatus('已重命名', 'success');
      await loadHistory();
    } catch (err) {
      setStatus('重命名失败：' + (err.message || err), 'error');
    }
  } else if (action === 'delete') {
    if (!confirm('确定删除这项历史吗？原始图片和识别结果会一起删除。')) return;
    try {
      const resp = await fetch(`/api/history/${encodeURIComponent(jobId)}`, { method: 'DELETE' });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${await resp.text()}`);
      setStatus('已删除', 'success');
      await loadHistory();
    } catch (err) {
      setStatus('删除失败：' + (err.message || err), 'error');
    }
  }
});

refreshHistoryBtn.addEventListener('click', loadHistory);

if (clearHistoryBtn) {
  clearHistoryBtn.addEventListener('click', async () => {
    if (!confirm('确定清除全部历史吗？所有原始图片和识别结果会被删除，不可恢复。')) return;
    clearHistoryBtn.disabled = true;
    try {
      const resp = await fetch('/api/history', { method: 'DELETE' });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${await resp.text()}`);
      const data = await resp.json();
      setStatus(`已清除历史（${data.removed || 0} 项）`, 'success');
      await loadHistory();
    } catch (err) {
      setStatus('清除失败：' + (err.message || err), 'error');
    } finally {
      clearHistoryBtn.disabled = false;
    }
  });
}

async function openHistory(jobId) {
  if (!jobId) return;
  setStatus('正在打开历史曲谱...', 'info');
  try {
    const resp = await fetch(`/api/history/${encodeURIComponent(jobId)}`);
    if (!resp.ok) {
      const txt = await resp.text();
      throw new Error(`HTTP ${resp.status}: ${txt}`);
    }
    const data = await resp.json();
    await loadAndRender(data.musicxml_url, data.events, data.job_id, data);
    const totalEvents = countBackendEvents(data.events);
    setStatus(`已打开历史曲谱（页数：${data.pages || 0}，事件：${totalEvents}）`, 'success');
  } catch (err) {
    console.error(err);
    setStatus('打开历史失败：' + (err.message || err), 'error');
  }
}

// ---------------------------------------------------------- engine config
async function loadEngineConfig({ openOnFailure = false } = {}) {
  try {
    const resp = await fetch('/api/audiveris/config');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    renderEngineConfig(data, { openOnFailure });
  } catch (err) {
    enginePill.className = 'pill bad';
    enginePill.textContent = '引擎检查失败';
    engineSummaryStatus.className = 'pill bad';
    engineSummaryStatus.textContent = '异常';
    engineCurrent.textContent = '检查失败：' + (err.message || err);
    if (openOnFailure && engineConfig) engineConfig.open = true;
  }
}

function renderEngineConfig(data, { openOnFailure = false } = {}) {
  const ok = Boolean(data && data.exists);
  enginePill.className = `pill ${ok ? 'ok' : 'bad'}`;
  enginePill.textContent = ok ? 'Audiveris 就绪' : 'Audiveris 未配置';
  engineSummaryStatus.className = `pill ${ok ? 'ok' : 'bad'}`;
  engineSummaryStatus.textContent = ok ? '已定位' : '未找到';
  engineCurrent.innerHTML =
    `当前路径：<code>${escapeHtml(data?.path || '（未设置）')}</code><br>` +
    `来源：${escapeHtml(data?.source || '未知')}` +
    (ok ? '' : '；请点击下方「浏览」选中 Audiveris.exe');
  if (!ok && openOnFailure && engineConfig) {
    engineConfig.open = true;
  }
}

async function browseAndSaveEngine() {
  engineBrowseBtn.disabled = true;
  const originalText = engineBrowseBtn.textContent;
  engineBrowseBtn.textContent = '选择中...';
  try {
    const browseResp = await fetch('/api/audiveris/browse', { method: 'POST' });
    if (!browseResp.ok) {
      const txt = await browseResp.text();
      throw new Error(`打开资源管理器失败：HTTP ${browseResp.status} ${txt}`);
    }
    const browseData = await browseResp.json();
    if (browseData.cancelled || !browseData.path) {
      setStatus('已取消选择', 'info');
      return;
    }
    if (!browseData.ok) {
      setStatus(`选中的路径不存在：${browseData.path}`, 'error');
      return;
    }
    engineBrowseBtn.textContent = '检测可用性（可能需 5-30s）...';
    const saveResp = await fetch('/api/audiveris/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: browseData.path }),
    });
    if (!saveResp.ok) {
      let detail = '';
      try {
        const errJson = await saveResp.json();
        detail = errJson.detail || JSON.stringify(errJson);
      } catch {
        detail = await saveResp.text();
      }
      throw new Error(detail || `HTTP ${saveResp.status}`);
    }
    setStatus('Audiveris 验证通过并加载，下次识别即生效', 'success');
    await loadEngineConfig();
  } catch (err) {
    setStatus(err.message || String(err), 'error');
  } finally {
    engineBrowseBtn.disabled = false;
    engineBrowseBtn.textContent = originalText;
  }
}

if (engineBrowseBtn) engineBrowseBtn.addEventListener('click', browseAndSaveEngine);

async function probeEngine() {
  try {
    const resp = await fetch('/api/audiveris/probe', { method: 'POST' });
    if (!resp.ok) {
      const txt = await resp.text();
      throw new Error(`HTTP ${resp.status}: ${txt}`);
    }
    const data = await resp.json();
    if (data.runnable) {
      setStatus(`Audiveris 可用、下次识别即生效（-help 返回码 ${data.return_code}）`, 'success');
    } else {
      const tail = data.output_excerpt ? `；输出首行：${data.output_excerpt.split('\n')[0]}` : '';
      setStatus(`Audiveris 路径已保存但运行检测未通过：${data.message || ''}${tail}`, 'error');
    }
  } catch (err) {
    setStatus('Audiveris 可用性检测失败：' + (err.message || err), 'error');
  }
}

function escapeHtml(value) {
  return String(value)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#039;');
}

// ---------------------------------------------------------- OSMD render
async function loadAndRender(musicxmlUrl, backendEvents, jobId, meta = {}) {
  stopPlayback();
  currentJobId = jobId;
  const container = document.getElementById('osmd-container');
  container.innerHTML = '';

  if (!osmd) {
    osmd = new opensheetmusicdisplay.OpenSheetMusicDisplay(container, {
      autoResize: true,
      followCursor: false,
      drawTitle: true,
      drawSubtitle: true,
      drawComposer: true,
    });
  }
  // 先显示播放器再加载，避免容器隐藏时宽度为 0 导致谱面不出。
  showPlayer();
  await osmd.load(musicxmlUrl);
  await osmd.render();
  osmd.cursor.show();
  osmd.cursor.reset();

  const cursorEvents = extractCursorEvents(osmd);
  const partsRaw = normalizeBackendEvents(backendEvents);

  if (partsRaw) {
    partPlayEvents = partsRaw.map((partEvs) => buildPlayEventsFromBackend(partEvs, cursorEvents));
  } else {
    const fb = cursorEvents.map((e) => ({ tQ: e.tQ, dQ: e.dQ, midis: e.midis, stepIdx: e.stepIdx }));
    partPlayEvents = [fb];
  }

  const merged = [];
  partPlayEvents.forEach((partEvs) => {
    partEvs.forEach((ev) => merged.push({ tQ: ev.tQ, stepIdx: ev.stepIdx }));
  });
  merged.sort((a, b) => a.tQ - b.tQ);
  cursorTimeline = [];
  let lastStep = -2;
  for (const e of merged) {
    if (e.stepIdx !== lastStep) {
      cursorTimeline.push(e);
      lastStep = e.stepIdx;
    }
  }

  console.log(
    `parts=${partPlayEvents.length} cursor steps=${cursorEvents.length} ` +
    `cursor timeline=${cursorTimeline.length} ` +
    `play events total=${partPlayEvents.reduce((s, p) => s + p.length, 0)}`
  );

  updateTiming();

  currentScoreEl.textContent = `${meta.title || '历史曲谱'} · ${meta.pages || 0} 页 · job ${jobId}`;
  dlMusicxml.href = musicxmlUrl;
  dlMusicxml.download = `score_${jobId}.musicxml`;
  dlMusicxml.hidden = false;

  dlMidi.href = `/api/download/midi/${jobId}`;
  dlMidi.download = `score_${jobId}.mid`;
  dlMidi.hidden = false;

  recordBtn.disabled = false;
}

function normalizeBackendEvents(backendEvents) {
  if (!Array.isArray(backendEvents) || backendEvents.length === 0) return null;
  if (Array.isArray(backendEvents[0])) {
    return backendEvents.filter((p) => Array.isArray(p) && p.length > 0);
  }
  if (backendEvents[0] && Array.isArray(backendEvents[0].midis)) {
    return [backendEvents];
  }
  return null;
}

// ---------------------------------------------------------- extract cursor steps
function extractCursorEvents(osmdInstance) {
  const cursor = osmdInstance.cursor;
  cursor.reset();
  const result = [];
  let stepIdx = 0;
  let safety = 100000;
  while (!cursor.iterator.EndReached && safety-- > 0) {
    const stamp = cursor.iterator.currentTimeStamp.RealValue;
    const notes = cursor.NotesUnderCursor();
    const midis = new Set();
    let maxLen = 0;
    for (const n of notes) {
      if (!n || n.isRest()) continue;
      if (n.Length && n.Length.RealValue > maxLen) maxLen = n.Length.RealValue;
      let midi = null;
      if (typeof n.halfTone === 'number') midi = n.halfTone + 12;
      else if (n.Pitch && typeof n.Pitch.getHalfTone === 'function') midi = n.Pitch.getHalfTone() + 12;
      else if (n.Pitch && typeof n.Pitch.halfTone === 'number') midi = n.Pitch.halfTone + 12;
      if (midi !== null && midi >= 0 && midi <= 127) midis.add(midi);
    }
    if (midis.size > 0) {
      result.push({ stepIdx, tQ: stamp * 4, midis: [...midis], dQ: (maxLen || 0.25) * 4 });
    }
    cursor.next();
    stepIdx++;
  }
  cursor.reset();
  return result;
}

function buildPlayEventsFromBackend(partEvents, cursorEvents) {
  if (!partEvents || !partEvents.length) return [];
  const out = [];
  let j = 0;
  for (const e of partEvents) {
    while (j + 1 < cursorEvents.length &&
           Math.abs(cursorEvents[j + 1].tQ - e.t) <= Math.abs(cursorEvents[j].tQ - e.t)) {
      j++;
    }
    out.push({
      tQ: e.t,
      dQ: e.d,
      midis: e.midis,
      stepIdx: cursorEvents.length ? cursorEvents[j].stepIdx : 0,
    });
  }
  return out;
}

// ---------------------------------------------------------- piano sampler
async function ensurePiano() {
  if (piano) return piano;
  setStatus('加载钢琴音色，首次需要联网下载样本...', 'info');
  try {
    piano = new Tone.Sampler({
      urls: {
        A1: 'A1.mp3', A2: 'A2.mp3', A3: 'A3.mp3', A4: 'A4.mp3',
        A5: 'A5.mp3', A6: 'A6.mp3', A7: 'A7.mp3',
        C2: 'C2.mp3', C3: 'C3.mp3', C4: 'C4.mp3',
        C5: 'C5.mp3', C6: 'C6.mp3', C7: 'C7.mp3',
      },
      release: 1,
      baseUrl: 'https://tonejs.github.io/audio/salamander/',
    }).toDestination();
    await Tone.loaded();
    setStatus('音色加载完成', 'success');
  } catch (e) {
    console.warn('Sampler load failed, fallback to PolySynth', e);
    piano = new Tone.PolySynth(Tone.Synth).toDestination();
  }
  return piano;
}

// ---------------------------------------------------------- timing
function quarterToSec(q, bpm) {
  return q * (60 / bpm);
}

function midiToNoteName(m) {
  const names = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B'];
  const o = Math.floor(m / 12) - 1;
  return names[m % 12] + o;
}

function updateTiming() {
  const bpm = parseInt(bpmRange.value, 10);
  bpmVal.textContent = bpm;
  let lastEnd = 0;
  for (const partEvs of partPlayEvents) {
    if (!partEvs.length) continue;
    const last = partEvs[partEvs.length - 1];
    const end = last.tQ + last.dQ;
    if (end > lastEnd) lastEnd = end;
  }
  totalSec = quarterToSec(lastEnd, bpm);
  progressEl.textContent = `0.0s / ${totalSec.toFixed(1)}s`;
}

bpmRange.addEventListener('input', () => {
  bpmVal.textContent = bpmRange.value;
  if (Tone.Transport.state === 'started') setStatus('已修改 BPM，请停止后重新播放生效', 'info');
  else updateTiming();
});

// ---------------------------------------------------------- playback control
async function startPlayback(fromSec = 0) {
  await Tone.start();
  await ensurePiano();

  const bpm = parseInt(bpmRange.value, 10);
  Tone.Transport.bpm.value = bpm;
  Tone.Transport.cancel();
  scheduledIds = [];

  osmd.cursor.reset();
  osmd.cursor.show();
  currentCursorStep = 0;

  partPlayEvents.forEach((partEvs) => {
    partEvs.forEach((ev) => {
      const t = quarterToSec(ev.tQ, bpm);
      const dur = Math.max(0.05, quarterToSec(ev.dQ, bpm));
      if (t < fromSec) return;
      const id = Tone.Transport.schedule((time) => {
        const noteNames = ev.midis.map(midiToNoteName);
        piano.triggerAttackRelease(noteNames, dur, time);
      }, t);
      scheduledIds.push(id);
    });
  });

  cursorTimeline.forEach((ct) => {
    const t = quarterToSec(ct.tQ, bpm);
    if (t < fromSec) return;
    const id = Tone.Transport.schedule((time) => {
      Tone.Draw.schedule(() => {
        advanceCursorTo(ct.stepIdx);
        progressEl.textContent = `${t.toFixed(1)}s / ${totalSec.toFixed(1)}s`;
      }, time);
    }, t);
    scheduledIds.push(id);
  });

  Tone.Transport.schedule((time) => {
    Tone.Draw.schedule(() => stopPlayback(), time);
  }, totalSec + 0.2);

  Tone.Transport.start('+0.05', fromSec);
}

function advanceCursorTo(targetStep) {
  if (targetStep < currentCursorStep) {
    osmd.cursor.reset();
    currentCursorStep = 0;
  }
  while (currentCursorStep < targetStep && !osmd.cursor.iterator.EndReached) {
    osmd.cursor.next();
    currentCursorStep++;
  }
  const cursorEl = document.querySelector('#osmd-container .cursor');
  if (cursorEl) cursorEl.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'auto' });
}

function stopPlayback() {
  if (typeof Tone !== 'undefined' && Tone.Transport) {
    Tone.Transport.stop();
    Tone.Transport.cancel();
  }
  scheduledIds = [];
  isPaused = false;
  currentCursorStep = 0;
  if (osmd) {
    osmd.cursor.reset();
    osmd.cursor.show();
  }
  progressEl.textContent = `0.0s / ${totalSec.toFixed(1)}s`;
}

playBtn.addEventListener('click', async () => {
  const hasEvents = partPlayEvents.some((p) => p.length > 0);
  if (!hasEvents) {
    setStatus('还没有可播放的乐谱', 'error');
    return;
  }
  if (isPaused) {
    Tone.Transport.start();
    isPaused = false;
  } else {
    await startPlayback(0);
  }
});

pauseBtn.addEventListener('click', () => {
  if (Tone.Transport.state === 'started') {
    Tone.Transport.pause();
    isPaused = true;
  }
});

stopBtn.addEventListener('click', stopPlayback);

// ---------------------------------------------------------- record and download WAV
recordBtn.addEventListener('click', async () => {
  if (isRecording) {
    setStatus('正在录制中...', 'info');
    return;
  }

  try {
    await recordAndDownloadWav();
  } catch (err) {
    console.error(err);
    setStatus('录制失败：' + (err.message || err), 'error');
    isRecording = false;
    recordBtn.disabled = false;
  }
});

async function recordAndDownloadWav() {
  if (!partPlayEvents.some(p => p.length > 0)) {
    setStatus('还没有可播放的乐谱', 'error');
    return;
  }

  isRecording = true;
  recordBtn.disabled = true;
  setStatus('正在录制音频，请等待播放结束...', 'info');

  if (!recorder) {
    recorder = new Tone.Recorder();
    await ensurePiano();
    piano.connect(recorder);
  }

  recorder.start();
  await startPlayback(0);
  await new Promise(resolve => setTimeout(resolve, (totalSec + 0.5) * 1000));

  const recording = await recorder.stop();
  const blob = await recording;

  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = currentJobId ? `score_${currentJobId}.wav` : 'score_recording.wav';
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);

  isRecording = false;
  recordBtn.disabled = false;
  setStatus('录制完成，已下载 WAV 文件', 'success');
}

// ---------------------------------------------------------- init
loadHistory();
loadEngineConfig({ openOnFailure: true });
