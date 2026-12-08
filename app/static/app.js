/* 琴谱识别 · 钢琴伴学 前端应用（双引擎 + 可选 AI 视觉复查 + 无损导入） */

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));
const KEEP_KEY = "__KEEP_EXISTING_KEY__";

const state = {
  view: "history",
  songs: [],
  selectedFiles: [],
  importFile: null,
  activeSong: null,
  pollTimer: null,
  aiPollTimer: null,
  renameId: null,
  settings: null,
  keyCleared: false,

  // Player state
  sampler: null,
  samplerReady: false,
  playing: false,
  songTime: 0,        // current position in song-seconds (at 1.0x)
  speed: 1.0,
  handFilter: "both", // "both" | "1" (RH) | "2" (LH)
  rafId: null,
  lastFrameTs: 0,
  nextNoteIdx: 0,
  activeKeys: new Map(), // midi -> { rhUntil, lhUntil }
  lastScrollSys: "",
  keyEls: new Map(),     // midi -> DOM element
  pageOverlays: [],      // per page { wrap, svg, cursorEl, measureEls, width, height }
  selectedMeasure: null, // 0-based measure index selected by user
};

// ---------------- Toast ----------------
let toastTimer = null;
function showToast(msg) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 3000);
}

// ---------------- Navigation ----------------
function switchView(name) {
  state.view = name;
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${name}`));
  $$(".nav-btn[data-view]").forEach((b) => b.classList.toggle("active", b.dataset.view === name));
  if (name === "history") {
    pausePlayback();
    loadHistory($("#searchInput").value);
  }
}

$$(".nav-btn[data-view]").forEach((btn) => {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
});
$("#brandBtn").addEventListener("click", () => switchView("history"));
$("#goUploadBtn").addEventListener("click", () => switchView("upload"));
$("#emptyUploadBtn").addEventListener("click", () => switchView("upload"));
$("#backHistoryBtn").addEventListener("click", () => switchView("history"));

// ---------------- Settings & AI API Config ----------------
async function loadSettings() {
  try {
    const res = await fetch("/api/settings");
    state.settings = await res.json();
    updateSettingsIndicators();
  } catch (_) {}
}

function updateSettingsIndicators() {
  const s = state.settings;
  if (!s) return;
  const dot = $("#aiNavDot");
  dot.classList.remove("on", "ready");
  if (s.ai_enabled && s.has_api_key) {
    dot.classList.add("on");
    dot.title = `AI 复查已开启（${s.model}）`;
  } else if (s.has_api_key) {
    dot.classList.add("ready");
    dot.title = "已保存 API Key（自动复查暂停，可在播放页手动点复查）";
  } else {
    dot.title = "未配置 AI 复查（当前纯本地离线运行）";
  }

  const localTxt = s.use_homr ? "本地双引擎（Audiveris + homr）" : "本地单引擎（Audiveris）";
  if (s.ai_enabled && s.has_api_key) {
    $("#uploadEngineInfo").textContent = `当前引擎：${localTxt} + ✨ AI 视觉复查（${s.model}）`;
  } else {
    $("#uploadEngineInfo").textContent = `当前引擎：${localTxt}（纯本地免费离线）`;
  }
}

function openSettingsModal() {
  const s = state.settings || {};
  state.keyCleared = false;
  $("#cfgUseHomr").checked = s.use_homr !== false;
  $("#cfgAiEnabled").checked = Boolean(s.ai_enabled);
  $("#cfgProvider").value = s.provider || "openai";
  $("#cfgBaseUrl").value = s.base_url || "";
  $("#cfgModel").value = s.model || "";
  $("#cfgReviewMode").value = s.review_mode || "smart";
  $("#cfgApiKey").value = "";
  $("#testResultBox").style.display = "none";

  if (s.has_api_key) {
    $("#cfgKeyStatus").textContent = `已保存（${s.api_key_masked}）`;
    $("#cfgApiKey").placeholder = "已保存 Key，留空则保持不变；粘贴新 Key 可覆盖";
  } else {
    $("#cfgKeyStatus").textContent = "未填写";
    $("#cfgApiKey").placeholder = "在此粘贴你的 API Key（仅保存在本机）";
  }

  // Populate preset selector
  const sel = $("#cfgPreset");
  sel.innerHTML = `<option value="">-- 选择常用服务商一键填充 --</option>`;
  for (const p of s.presets || []) {
    const opt = document.createElement("option");
    opt.value = p.id;
    opt.textContent = p.label;
    sel.appendChild(opt);
  }
  $("#settingsModal").style.display = "flex";
}

function closeSettingsModal() {
  $("#settingsModal").style.display = "none";
}

$("#openSettingsBtn").addEventListener("click", openSettingsModal);
$("#uploadOpenAiBtn").addEventListener("click", openSettingsModal);
$("#settingsCloseX").addEventListener("click", closeSettingsModal);
$("#settingsCancel").addEventListener("click", closeSettingsModal);

$("#cfgPreset").addEventListener("change", () => {
  const id = $("#cfgPreset").value;
  if (!id || !state.settings) return;
  const p = (state.settings.presets || []).find((x) => x.id === id);
  if (!p) return;
  $("#cfgProvider").value = p.provider;
  $("#cfgBaseUrl").value = p.base_url;
  if (p.model) $("#cfgModel").value = p.model;
});

$("#clearKeyBtn").addEventListener("click", () => {
  state.keyCleared = true;
  $("#cfgApiKey").value = "";
  $("#cfgKeyStatus").textContent = "保存后将清空";
  $("#cfgApiKey").placeholder = "已标记清空，保存后生效";
});

function collectSettingsPayload() {
  const typedKey = $("#cfgApiKey").value.trim();
  let apiKey = KEEP_KEY;
  if (typedKey) apiKey = typedKey;
  else if (state.keyCleared) apiKey = "";
  return {
    use_homr: $("#cfgUseHomr").checked,
    ai_enabled: $("#cfgAiEnabled").checked,
    provider: $("#cfgProvider").value,
    base_url: $("#cfgBaseUrl").value.trim(),
    model: $("#cfgModel").value.trim(),
    review_mode: $("#cfgReviewMode").value,
    api_key: apiKey,
  };
}

$("#testApiBtn").addEventListener("click", async () => {
  const box = $("#testResultBox");
  const btn = $("#testApiBtn");
  btn.disabled = true;
  box.style.display = "block";
  box.className = "test-result";
  box.textContent = "正在发送一张极小测试图，验证接口与看图能力...";
  try {
    const res = await fetch("/api/settings/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(collectSettingsPayload()),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "连接失败");
    box.className = "test-result ok";
    box.textContent = `✅ 连接成功（耗时 ${data.latency_ms} ms），模型正常支持看图！模型回复：${data.reply}`;
  } catch (err) {
    box.className = "test-result err";
    box.textContent = `❌ 测试失败：${err.message}`;
  } finally {
    btn.disabled = false;
  }
});

$("#settingsSave").addEventListener("click", async () => {
  const payload = collectSettingsPayload();
  const res = await fetch("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    showToast("保存失败");
    return;
  }
  state.settings = await res.json();
  updateSettingsIndicators();
  closeSettingsModal();
  showToast("设置已保存到本机");
});

// ---------------- History ----------------
function fmtDuration(sec) {
  if (!sec || sec <= 0) return "00:00";
  const s = Math.floor(sec);
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
}

function fmtDate(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  return `${d.getMonth() + 1}月${d.getDate()}日 ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

async function loadHistory(query = "") {
  const res = await fetch(`/api/songs?q=${encodeURIComponent(query)}`);
  const data = await res.json();
  state.songs = data.songs || [];
  renderHistory();
}

function renderHistory() {
  const list = $("#historyList");
  const empty = $("#historyEmpty");
  list.innerHTML = "";
  if (!state.songs.length) {
    empty.style.display = "block";
    return;
  }
  empty.style.display = "none";

  for (const s of state.songs) {
    const card = document.createElement("div");
    card.className = "song-card";

    const statusLabel =
      s.status === "done" ? "已完成" :
      s.status === "error" ? "识别失败" :
      `处理中 ${Math.round((s.progress || 0) * 100)}%`;

    const badgeCls = s.status === "done" ? "done" : s.status === "error" ? "error" : "running";
    const flagTxt = s.status === "done" && s.flagged_count > 0 ? ` · ${s.flagged_count}处待核对` : "";

    card.innerHTML = `
      <div class="song-thumb" data-open="${s.id}">
        <img src="/api/songs/${s.id}/pages/0" alt="${escapeHtml(s.title)}" loading="lazy" />
        <span class="status-badge ${badgeCls}">${statusLabel}</span>
      </div>
      <div class="song-body">
        <h3 class="song-title" data-open="${s.id}" title="${escapeHtml(s.title)}">${escapeHtml(s.title)}</h3>
        <div class="song-meta">
          <span>${s.page_count} 页</span>
          ${s.status === "done" ? `<span>${s.measures} 小节</span><span>${fmtDuration(s.duration)}</span><span>♩=${Math.round(s.tempo || 90)}</span>` : ""}
          <span>${fmtDate(s.created_at)}${flagTxt}</span>
        </div>
        <div class="song-actions">
          <button class="btn primary small" data-open="${s.id}" ${s.status !== "done" ? "disabled" : ""}>▶ 播放</button>
          <div class="song-actions-right">
            <button class="btn ghost small" data-rename="${s.id}">改名</button>
            <button class="btn ghost small danger" data-del="${s.id}">删除</button>
          </div>
        </div>
      </div>
    `;
    list.appendChild(card);
  }

  list.querySelectorAll("[data-open]").forEach((el) => {
    el.addEventListener("click", () => {
      const id = el.dataset.open;
      const song = state.songs.find((x) => x.id === id);
      if (song && song.status === "done") openPlayer(id);
      else if (song && song.status !== "error") {
        showToast("该曲目正在处理中，请稍候...");
      } else if (song && song.status === "error") {
        showToast(`识别失败：${song.error || "请重试"}`);
      }
    });
  });

  list.querySelectorAll("[data-rename]").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      const s = state.songs.find((x) => x.id === el.dataset.rename);
      if (!s) return;
      state.renameId = s.id;
      $("#renameInput").value = s.title;
      $("#renameModal").style.display = "flex";
      $("#renameInput").focus();
      $("#renameInput").select();
    });
  });

  list.querySelectorAll("[data-del]").forEach((el) => {
    el.addEventListener("click", async (e) => {
      e.stopPropagation();
      const s = state.songs.find((x) => x.id === el.dataset.del);
      if (!s) return;
      if (!confirm(`确定要删除《${s.title}》吗？删除后无法恢复。`)) return;
      await fetch(`/api/songs/${s.id}`, { method: "DELETE" });
      if (state.activeSong && state.activeSong.id === s.id) {
        state.activeSong = null;
        $("#navPlayerBtn").style.display = "none";
      }
      showToast("已删除");
      loadHistory($("#searchInput").value);
    });
  });
}

let searchTimer = null;
$("#searchInput").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => loadHistory($("#searchInput").value), 200);
});

// Rename modal
$("#renameCancel").addEventListener("click", () => ($("#renameModal").style.display = "none"));
$("#renameSave").addEventListener("click", saveRename);
$("#renameInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") saveRename();
});
async function saveRename() {
  const title = $("#renameInput").value.trim();
  if (!title || !state.renameId) return;
  await fetch(`/api/songs/${state.renameId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title }),
  });
  $("#renameModal").style.display = "none";
  if (state.activeSong && state.activeSong.id === state.renameId) {
    state.activeSong.title = title;
    $("#playerTitle").textContent = title;
  }
  showToast("已修改曲名");
  loadHistory($("#searchInput").value);
}

// ---------------- Upload Tabs ----------------
$$(".upload-tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    $$(".upload-tab").forEach((t) => t.classList.remove("active"));
    $$(".tab-panel").forEach((p) => p.classList.remove("active"));
    tab.classList.add("active");
    $(`#tab-${tab.dataset.tab}`).classList.add("active");
  });
});

// ---------------- Image Upload ----------------
const dropZone = $("#dropZone");
const fileInput = $("#fileInput");

dropZone.addEventListener("click", () => fileInput.click());
$("#addMoreBtn").addEventListener("click", () => fileInput.click());
$("#clearFilesBtn").addEventListener("click", () => {
  state.selectedFiles = [];
  renderFileList();
});

dropZone.addEventListener("dragover", (e) => {
  e.preventDefault();
  dropZone.classList.add("dragover");
});
dropZone.addEventListener("dragleave", () => dropZone.classList.remove("dragover"));
dropZone.addEventListener("drop", (e) => {
  e.preventDefault();
  dropZone.classList.remove("dragover");
  addFiles(Array.from(e.dataTransfer.files));
});
fileInput.addEventListener("change", () => {
  addFiles(Array.from(fileInput.files));
  fileInput.value = "";
});

function addFiles(files) {
  const imgs = files
    .filter((f) => f.type.startsWith("image/"))
    .sort((a, b) => a.name.localeCompare(b.name, "zh-CN", { numeric: true }));
  for (const f of imgs) {
    state.selectedFiles.push({ file: f, url: URL.createObjectURL(f) });
  }
  renderFileList();
}

function renderFileList() {
  const wrap = $("#filePreviewWrap");
  const list = $("#fileList");
  const btn = $("#startRecognizeBtn");
  list.innerHTML = "";
  if (!state.selectedFiles.length) {
    wrap.style.display = "none";
    btn.disabled = true;
    return;
  }
  wrap.style.display = "block";
  btn.disabled = false;
  $("#fileCountText").textContent = `已选 ${state.selectedFiles.length} 页（按从左到右顺序识别）`;

  state.selectedFiles.forEach((item, idx) => {
    const el = document.createElement("div");
    el.className = "file-item";
    el.innerHTML = `
      <img src="${item.url}" alt="${escapeHtml(item.file.name)}" />
      <div class="file-item-foot">
        <span>第 ${idx + 1} 页</span>
        <div class="file-item-btns">
          <button class="mini-btn" data-move="-1" ${idx === 0 ? "disabled" : ""} title="往前移">←</button>
          <button class="mini-btn" data-move="1" ${idx === state.selectedFiles.length - 1 ? "disabled" : ""} title="往后移">→</button>
          <button class="mini-btn" data-rm="1" title="移除">✕</button>
        </div>
      </div>
    `;
    el.querySelectorAll("[data-move]").forEach((b) => {
      b.addEventListener("click", () => {
        const dir = Number(b.dataset.move);
        const target = idx + dir;
        if (target < 0 || target >= state.selectedFiles.length) return;
        const tmp = state.selectedFiles[idx];
        state.selectedFiles[idx] = state.selectedFiles[target];
        state.selectedFiles[target] = tmp;
        renderFileList();
      });
    });
    el.querySelector("[data-rm]").addEventListener("click", () => {
      state.selectedFiles.splice(idx, 1);
      renderFileList();
    });
    list.appendChild(el);
  });
}

$("#startRecognizeBtn").addEventListener("click", async () => {
  if (!state.selectedFiles.length) return;
  const fd = new FormData();
  fd.append("title", $("#titleInput").value.trim());
  for (const item of state.selectedFiles) {
    fd.append("files", item.file, item.file.name);
  }
  $("#startRecognizeBtn").disabled = true;
  $("#progressBox").style.display = "block";
  $("#progressMsg").textContent = "正在上传图片...";
  $("#progressPct").textContent = "0%";
  $("#progressFill").style.width = "0%";

  try {
    const res = await fetch("/api/songs", { method: "POST", body: fd });
    if (!res.ok) throw new Error(await res.text());
    const song = await res.json();
    pollJob(song.id);
  } catch (err) {
    showToast("上传失败：" + err.message);
    $("#startRecognizeBtn").disabled = false;
  }
});

function pollJob(sid) {
  clearInterval(state.pollTimer);
  state.pollTimer = setInterval(async () => {
    try {
      const res = await fetch(`/api/songs/${sid}/status`);
      const st = await res.json();
      const pct = Math.round((st.progress || 0) * 100);
      $("#progressMsg").textContent = st.message || "识别中...";
      $("#progressPct").textContent = `${pct}%`;
      $("#progressFill").style.width = `${pct}%`;

      if (st.status === "done") {
        clearInterval(state.pollTimer);
        state.selectedFiles = [];
        $("#titleInput").value = "";
        renderFileList();
        $("#progressBox").style.display = "none";
        showToast("识别完成！");
        openPlayer(sid);
      } else if (st.status === "error") {
        clearInterval(state.pollTimer);
        $("#startRecognizeBtn").disabled = false;
        showToast("识别失败：" + (st.error || "未知错误"));
      }
    } catch (_) {}
  }, 1200);
}

// ---------------- Lossless Digital Score Import ----------------
const importDrop = $("#importDropZone");
const importInput = $("#importFileInput");
importDrop.addEventListener("click", () => importInput.click());
importDrop.addEventListener("dragover", (e) => {
  e.preventDefault();
  importDrop.classList.add("dragover");
});
importDrop.addEventListener("dragleave", () => importDrop.classList.remove("dragover"));
importDrop.addEventListener("drop", (e) => {
  e.preventDefault();
  importDrop.classList.remove("dragover");
  if (e.dataTransfer.files.length) setImportFile(e.dataTransfer.files[0]);
});
importInput.addEventListener("change", () => {
  if (importInput.files.length) setImportFile(importInput.files[0]);
  importInput.value = "";
});

function setImportFile(f) {
  state.importFile = f;
  $("#importFileName").textContent = `已选择：${f.name}`;
  $("#startImportBtn").disabled = false;
}

$("#startImportBtn").addEventListener("click", async () => {
  if (!state.importFile) return;
  const btn = $("#startImportBtn");
  btn.disabled = true;
  btn.textContent = "正在解析与排版...";
  try {
    const fd = new FormData();
    fd.append("title", $("#importTitleInput").value.trim());
    fd.append("file", state.importFile, state.importFile.name);
    const res = await fetch("/api/songs/import", { method: "POST", body: fd });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "导入失败");
    state.importFile = null;
    $("#importTitleInput").value = "";
    $("#importFileName").textContent = "点击选择 .mxl / .musicxml / .mid 文件";
    showToast("无损电子谱导入成功！");
    openPlayer(data.id);
  } catch (err) {
    showToast("导入失败：" + err.message);
  } finally {
    btn.disabled = !state.importFile;
    btn.textContent = "无损导入";
  }
});

// ---------------- Audio (Salamander Grand Piano via Tone.js) ----------------
function initPianoSampler() {
  if (state.sampler) return;
  const urls = {};
  const names = ["C", "D#", "F#", "A"];
  const fileNames = ["C", "Ds", "Fs", "A"];
  for (let oct = 0; oct <= 8; oct++) {
    for (let i = 0; i < names.length; i++) {
      const fn = `${fileNames[i]}${oct}`;
      if (["C0", "Ds0", "Fs0", "Ds8", "Fs8", "A8"].includes(fn)) continue;
      urls[`${names[i]}${oct}`] = `${fn}.mp3`;
    }
  }
  state.sampler = new Tone.Sampler({
    urls,
    release: 1.2,
    baseUrl: "/static/vendor/salamander/",
    onload: () => {
      state.samplerReady = true;
      $("#audioStatus").textContent = "真实钢琴音色就绪";
    },
    onerror: () => {
      $("#audioStatus").textContent = "音色加载失败";
    },
  }).toDestination();
}

function midiToNoteName(midi) {
  const names = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"];
  const oct = Math.floor(midi / 12) - 1;
  return names[midi % 12] + oct;
}

// ---------------- 88-Key Piano Keyboard ----------------
function buildPianoKeyboard() {
  const kb = $("#pianoKeyboard");
  kb.innerHTML = "";
  state.keyEls.clear();

  const whiteMidis = [];
  const blackMidis = [];
  const isBlack = (m) => [1, 3, 6, 8, 10].includes(m % 12);

  for (let m = 21; m <= 108; m++) {
    if (isBlack(m)) blackMidis.push(m);
    else whiteMidis.push(m);
  }

  const totalWhite = whiteMidis.length; // 52
  const whiteIndexOf = new Map();

  whiteMidis.forEach((m, idx) => {
    whiteIndexOf.set(m, idx);
    const el = document.createElement("div");
    el.className = "white-key" + (m === 60 ? " middle-c" : "");
    el.dataset.midi = m;
    if (m % 12 === 0) {
      const lbl = document.createElement("span");
      lbl.className = "key-label";
      lbl.textContent = m === 60 ? "C4" : `C${Math.floor(m / 12) - 1}`;
      el.appendChild(lbl);
    }
    el.addEventListener("mousedown", () => auditionKey(m));
    kb.appendChild(el);
    state.keyEls.set(m, el);
  });

  const whitePct = 100 / totalWhite;
  const blackW = whitePct * 0.64;

  blackMidis.forEach((m) => {
    const leftWhiteIdx = whiteIndexOf.get(m - 1);
    const el = document.createElement("div");
    el.className = "black-key";
    el.dataset.midi = m;
    el.style.width = `${blackW}%`;
    el.style.left = `calc(${(leftWhiteIdx + 1) * whitePct}% - ${blackW / 2}%)`;
    el.addEventListener("mousedown", (e) => {
      e.stopPropagation();
      auditionKey(m);
    });
    kb.appendChild(el);
    state.keyEls.set(m, el);
  });
}

async function auditionKey(midi) {
  if (!state.samplerReady) return;
  await Tone.start();
  state.sampler.triggerAttackRelease(midiToNoteName(midi), 0.8, undefined, 0.7);
  const el = state.keyEls.get(midi);
  if (el) {
    el.classList.add("active-rh");
    setTimeout(() => el.classList.remove("active-rh"), 220);
  }
}

function clearPianoHighlights() {
  state.activeKeys.clear();
  for (const el of state.keyEls.values()) {
    el.classList.remove("active-rh", "active-lh", "active-both");
  }
}

function updatePianoHighlights(nowSongTime) {
  for (const [midi, info] of state.activeKeys.entries()) {
    const el = state.keyEls.get(midi);
    const rhOn = info.rhUntil > nowSongTime;
    const lhOn = info.lhUntil > nowSongTime;
    if (!rhOn && !lhOn) {
      state.activeKeys.delete(midi);
      if (el) el.classList.remove("active-rh", "active-lh", "active-both");
    } else if (el) {
      el.classList.toggle("active-both", rhOn && lhOn);
      el.classList.toggle("active-rh", rhOn && !lhOn);
      el.classList.toggle("active-lh", lhOn && !rhOn);
    }
  }
}

// ---------------- Player ----------------
async function openPlayer(sid) {
  pausePlayback();
  clearInterval(state.aiPollTimer);
  $("#aiProgressBanner").style.display = "none";

  const res = await fetch(`/api/songs/${sid}`);
  if (!res.ok) {
    showToast("加载曲目失败");
    return;
  }
  const song = await res.json();
  if (!song.result || !song.result.playback) {
    showToast("该曲目还没有识别结果");
    return;
  }
  state.activeSong = song;
  state.selectedMeasure = null;
  $("#measureBar").style.display = "none";
  $("#navPlayerBtn").style.display = "inline-block";
  switchView("player");
  renderPlayer();
}

function renderPlayer() {
  const song = state.activeSong;
  const pb = song.result.playback;
  const summary = song.result.summary || {};
  const pages = song.result.pages || [];

  $("#playerTitle").textContent = song.title;
  $("#playerMeta").textContent = `♩=${Math.round(pb.tempo)} · ${pb.measures.length} 小节 · ${fmtDuration(pb.duration)}`;
  $("#totTime").textContent = fmtDuration(pb.duration);

  // Accuracy / source badge
  const accEl = $("#playerAccMeta");
  const aiInfo = summary.ai_info;
  accEl.title = "";
  if (summary.import_lossless) {
    accEl.style.display = "inline-block";
    accEl.textContent = "无损电子谱 · 100%精准";
  } else if (aiInfo) {
    accEl.style.display = "inline-block";
    const errCnt = (aiInfo.errors || []).length;
    const errSuffix = errCnt ? `（${errCnt}批出错）` : "";
    accEl.textContent = `✨ AI已复查（核查${aiInfo.checked}处，修正${aiInfo.fixed}处）${errSuffix}`;
    accEl.title = (aiInfo.notes || []).join("\n") || "AI 复查已完成";
  } else if (summary.consensus != null) {
    accEl.style.display = "inline-block";
    accEl.textContent = `双引擎一致 ${summary.consensus}/${summary.measures}`;
  } else {
    accEl.style.display = "none";
  }

  // Show/hide AI review button
  const canAi = Boolean(song.can_ai_review && !summary.import_lossless);
  $("#aiReviewBtn").style.display = canAi ? "inline-block" : "none";

  // Flagged measures banner
  const flagged = pb.measures.filter((m) => m.flags && m.flags.length);
  const banner = $("#flagBanner");
  const chips = $("#flagChips");
  chips.innerHTML = "";
  if (flagged.length) {
    banner.style.display = "flex";
    $("#flagSummary").textContent = `共有 ${flagged.length} 个小节双引擎略有分歧或待核对（已标黄），点击可试听：`;
    for (const m of flagged.slice(0, 16)) {
      const chip = document.createElement("button");
      chip.className = "flag-chip";
      chip.textContent = `第 ${m.i + 1} 小节`;
      chip.addEventListener("click", () => {
        selectMeasure(m.i);
        seekTo(m.t, true);
      });
      chips.appendChild(chip);
    }
    $("#bannerAiBtn").style.display = canAi ? "inline-block" : "none";
  } else {
    banner.style.display = "none";
  }

  // Render pages + SVG overlays
  const container = $("#scorePages");
  container.innerHTML = "";
  state.pageOverlays = [];

  song.page_urls.forEach((url, pgIdx) => {
    const info = pages[pgIdx] || { width: 1200, height: 1600 };
    const wrap = document.createElement("div");
    wrap.className = "page-wrap";
    wrap.dataset.page = pgIdx;

    const img = document.createElement("img");
    img.src = url;
    img.alt = `第 ${pgIdx + 1} 页`;

    const svgNS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(svgNS, "svg");
    svg.setAttribute("class", "page-overlay");
    svg.setAttribute("viewBox", `0 0 ${info.width} ${info.height}`);
    svg.setAttribute("preserveAspectRatio", "none");

    const measureEls = new Map();
    for (const m of pb.measures) {
      if (m.pg !== pgIdx || !m.box) continue;
      const [l, t, r, b] = m.box;
      const rect = document.createElementNS(svgNS, "rect");
      rect.setAttribute("x", l);
      rect.setAttribute("y", t - 12);
      rect.setAttribute("width", Math.max(4, r - l));
      rect.setAttribute("height", Math.max(10, b - t + 24));
      rect.setAttribute("rx", 4);
      const isFlagged = m.flags && m.flags.length > 0;
      const isAiFixed = m.src === "ai-fixed";
      rect.setAttribute("class", isFlagged ? "measure-flagged" : isAiFixed ? "measure-ai-fixed" : "measure-hit");
      rect.dataset.mi = m.i;
      rect.dataset.flagged = isFlagged ? "1" : "0";
      rect.dataset.aifixed = isAiFixed ? "1" : "0";

      const srcLabel =
        isAiFixed ? "（AI 视觉已核查修正）" :
        m.src === "ai-ok" ? "（AI 已确认无误）" :
        m.src === "consensus" ? "（双引擎完全一致）" :
        isFlagged ? "（双引擎略有分歧，建议 AI 复查）" : "";

      const titleEl = document.createElementNS(svgNS, "title");
      titleEl.textContent = `第 ${m.i + 1} 小节${srcLabel} · 点击选中并播放（可单独 AI 复查）`;
      rect.appendChild(titleEl);
      rect.addEventListener("click", () => {
        selectMeasure(m.i);
        seekTo(m.t, true);
      });
      svg.appendChild(rect);
      measureEls.set(m.i, rect);
    }

    const cursorEl = document.createElementNS(svgNS, "line");
    cursorEl.setAttribute("class", "playback-cursor");
    cursorEl.setAttribute("x1", 0);
    cursorEl.setAttribute("x2", 0);
    cursorEl.setAttribute("y1", 0);
    cursorEl.setAttribute("y2", 0);
    cursorEl.style.display = "none";
    svg.appendChild(cursorEl);

    wrap.appendChild(img);
    wrap.appendChild(svg);
    container.appendChild(wrap);
    state.pageOverlays.push({ wrap, svg, cursorEl, measureEls, width: info.width, height: info.height });
  });

  applyFlagsVisibility();
  seekTo(0, false);
}

function applyFlagsVisibility() {
  const show = $("#showFlagsChk").checked;
  for (const ov of state.pageOverlays) {
    for (const rect of ov.measureEls.values()) {
      const isSel = Number(rect.dataset.mi) === state.selectedMeasure;
      let cls = "measure-hit";
      if (rect.dataset.flagged === "1" && show) cls = "measure-flagged";
      else if (rect.dataset.aifixed === "1" && show) cls = "measure-ai-fixed";
      if (isSel) cls += " measure-selected";
      rect.setAttribute("class", cls);
    }
  }
}
$("#showFlagsChk").addEventListener("change", applyFlagsVisibility);

// ---------------- Selected-Measure Single AI Review ----------------
function selectMeasure(mi, keepFeedback = false) {
  const prev = state.selectedMeasure;
  state.selectedMeasure = mi;
  applyFlagsVisibility();

  const bar = $("#measureBar");
  if (mi === null || !state.activeSong) {
    bar.style.display = "none";
    return;
  }
  const canAi = Boolean(state.activeSong.can_ai_review && !(state.activeSong.result.summary || {}).import_lossless);
  bar.style.display = "flex";
  $("#selMeasureBadge").textContent = `📍 已选中 第 ${mi + 1} 小节`;
  $("#selMeasureAiBtn").style.display = canAi ? "inline-block" : "none";
  $("#selMeasureHint").style.display = canAi ? "inline-block" : "none";
  if (!keepFeedback && prev !== mi) {
    $("#selMeasureHint").value = "";
    $("#selMeasureFeedback").style.display = "none";
  }
}

$("#selMeasureCloseBtn").addEventListener("click", () => selectMeasure(null));

$("#selMeasurePlayBtn").addEventListener("click", () => {
  if (state.selectedMeasure === null || !state.activeSong) return;
  const m = state.activeSong.result.playback.measures.find((x) => x.i === state.selectedMeasure);
  if (m) seekTo(m.t, true);
});

$("#selMeasureAiBtn").addEventListener("click", async () => {
  if (state.selectedMeasure === null || !state.activeSong) return;
  if (!state.settings || !state.settings.has_api_key) {
    showToast("请先填写你的 API Key 和视觉模型");
    openSettingsModal();
    return;
  }
  pausePlayback();
  const sid = state.activeSong.id;
  const mi = state.selectedMeasure;
  const hint = $("#selMeasureHint").value.trim();
  const btn = $("#selMeasureAiBtn");
  const fb = $("#selMeasureFeedback");

  btn.disabled = true;
  btn.textContent = `⏳ AI 精查第 ${mi + 1} 小节中...`;
  fb.style.display = "none";

  try {
    const res = await fetch(`/api/songs/${sid}/measures/${mi}/ai-review`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ hint }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "单小节 AI 复查失败");

    const prevScroll = $("#scoreScroll").scrollTop;
    state.activeSong = data.song;
    renderPlayer();
    $("#scoreScroll").scrollTop = prevScroll;
    selectMeasure(mi, true);

    const m = state.activeSong.result.playback.measures.find((x) => x.i === mi);
    if (m) seekTo(m.t, false);

    const rev = data.review || {};
    fb.className = "measure-feedback";
    fb.style.display = "inline-block";
    fb.textContent = (rev.changed ? `✅ 已修正（${(rev.changed_hands || []).join("、")}）：` : "✓ AI 核对无误：") + (rev.reason || "");
    showToast(rev.changed ? `第 ${mi + 1} 小节已修正，点「重听此小节」听听看！` : `第 ${mi + 1} 小节 AI 核对无误`);
  } catch (err) {
    fb.className = "measure-feedback err";
    fb.style.display = "inline-block";
    fb.textContent = `❌ 复查失败：${err.message}`;
    showToast("复查失败：" + err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "🔍 AI 复查此小节";
  }
});

// Trigger AI review on currently open song
async function triggerAiReview() {
  if (!state.activeSong) return;
  if (!state.settings || !state.settings.has_api_key) {
    showToast("请先填写你的 API Key 和视觉模型");
    openSettingsModal();
    return;
  }
  pausePlayback();
  const sid = state.activeSong.id;
  $("#aiReviewBtn").disabled = true;
  $("#bannerAiBtn").disabled = true;
  $("#aiProgressBanner").style.display = "block";
  $("#aiProgressMsg").textContent = "正在启动 AI 视觉复查...";
  $("#aiProgressPct").textContent = "2%";
  $("#aiProgressFill").style.width = "2%";

  try {
    const res = await fetch(`/api/songs/${sid}/ai-review`, { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "启动失败");
    pollAiReview(sid);
  } catch (err) {
    showToast("AI 复查失败：" + err.message);
    $("#aiProgressBanner").style.display = "none";
    $("#aiReviewBtn").disabled = false;
    $("#bannerAiBtn").disabled = false;
  }
}

function pollAiReview(sid) {
  clearInterval(state.aiPollTimer);
  state.aiPollTimer = setInterval(async () => {
    try {
      const res = await fetch(`/api/songs/${sid}/status`);
      const st = await res.json();
      const pct = Math.round((st.progress || 0) * 100);
      $("#aiProgressMsg").textContent = st.message || "AI 复查中...";
      $("#aiProgressPct").textContent = `${pct}%`;
      $("#aiProgressFill").style.width = `${pct}%`;

      if (st.status === "done" || st.status === "error") {
        clearInterval(state.aiPollTimer);
        $("#aiReviewBtn").disabled = false;
        $("#bannerAiBtn").disabled = false;
        $("#aiProgressBanner").style.display = "none";
        if (st.error) {
          showToast("AI 复查出错：" + st.error);
        } else {
          showToast(st.message || "AI 复查完成！");
          openPlayer(sid);
        }
      }
    } catch (_) {}
  }, 1000);
}

$("#aiReviewBtn").addEventListener("click", triggerAiReview);
$("#bannerAiBtn").addEventListener("click", triggerAiReview);

$("#reprocessBtn").addEventListener("click", async () => {
  if (!state.activeSong) return;
  if (!confirm("确定要重新运行完整的双引擎识别吗？（约需 1-3 分钟）")) return;
  pausePlayback();
  const sid = state.activeSong.id;
  await fetch(`/api/songs/${sid}/reprocess`, { method: "POST" });
  switchView("upload");
  $("#progressBox").style.display = "block";
  $("#progressMsg").textContent = "正在重新识别...";
  $("#progressPct").textContent = "0%";
  $("#progressFill").style.width = "0%";
  pollJob(sid);
});

// ---------------- Playback Engine ----------------
function findNextNoteIndex(t) {
  const notes = state.activeSong.result.playback.notes;
  let lo = 0, hi = notes.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (notes[mid].t < t - 0.001) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

function seekTo(t, autoPlay = false) {
  if (!state.activeSong) return;
  const pb = state.activeSong.result.playback;
  const clamped = Math.max(0, Math.min(pb.duration, t));
  const wasPlaying = state.playing;
  if (wasPlaying) pausePlayback();
  state.songTime = clamped;
  state.nextNoteIdx = findNextNoteIndex(clamped);
  state.lastScrollSys = "";
  updateTimeUI();
  updateCursor(clamped, true);
  clearPianoHighlights();
  if (autoPlay || wasPlaying) startPlayback();
}

async function startPlayback() {
  if (!state.activeSong) return;
  if (!state.samplerReady) {
    showToast("钢琴音色还在加载，请稍等 1 秒...");
    return;
  }
  await Tone.start();
  const pb = state.activeSong.result.playback;
  if (state.songTime >= pb.duration - 0.05) {
    state.songTime = 0;
    state.nextNoteIdx = 0;
  } else {
    state.nextNoteIdx = findNextNoteIndex(state.songTime);
  }
  state.playing = true;
  state.lastFrameTs = performance.now();
  $("#playPauseBtn").textContent = "⏸ 暂停";
  state.rafId = requestAnimationFrame(tick);
}

function pausePlayback() {
  state.playing = false;
  cancelAnimationFrame(state.rafId);
  if (state.sampler) {
    try { state.sampler.releaseAll(); } catch (_) {}
  }
  clearPianoHighlights();
  $("#playPauseBtn").textContent = "▶ 播放";
}

function tick(now) {
  if (!state.playing || !state.activeSong) return;
  const pb = state.activeSong.result.playback;
  const dtReal = Math.min(0.1, (now - state.lastFrameTs) / 1000);
  state.lastFrameTs = now;
  const prevT = state.songTime;
  state.songTime += dtReal * state.speed;

  const notes = pb.notes;
  const audioNow = Tone.now();
  while (state.nextNoteIdx < notes.length && notes[state.nextNoteIdx].t <= state.songTime) {
    const n = notes[state.nextNoteIdx++];
    if (n.t < prevT - 0.15) continue;
    if (state.handFilter !== "both" && String(n.h) !== state.handFilter) continue;

    const soundDur = Math.max(0.06, (n.s || n.d) / state.speed);
    const vel = Math.max(0.12, Math.min(1.0, n.v || 0.65));
    try {
      state.sampler.triggerAttackRelease(midiToNoteName(n.m), soundDur, audioNow + 0.01, vel);
    } catch (_) {}

    const heldUntil = n.t + Math.max(0.08, n.d);
    const cur = state.activeKeys.get(n.m) || { rhUntil: 0, lhUntil: 0 };
    if (n.h === 1) cur.rhUntil = Math.max(cur.rhUntil, heldUntil);
    else cur.lhUntil = Math.max(cur.lhUntil, heldUntil);
    state.activeKeys.set(n.m, cur);
  }

  updatePianoHighlights(state.songTime);
  updateCursor(state.songTime, false);
  updateTimeUI();

  if (state.songTime >= pb.duration) {
    state.songTime = pb.duration;
    updateTimeUI();
    pausePlayback();
    return;
  }
  state.rafId = requestAnimationFrame(tick);
}

function updateTimeUI() {
  if (!state.activeSong) return;
  const pb = state.activeSong.result.playback;
  $("#curTime").textContent = fmtDuration(state.songTime);
  const ratio = pb.duration > 0 ? state.songTime / pb.duration : 0;
  $("#seekBar").value = Math.round(ratio * 1000);
}

function updateCursor(t, forceScroll) {
  if (!state.activeSong) return;
  const cursor = state.activeSong.result.playback.cursor || [];
  for (const ov of state.pageOverlays) ov.cursorEl.style.display = "none";
  if (!cursor.length) return;

  let lo = 0, hi = cursor.length - 1, idx = 0;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (cursor[mid].t <= t) {
      idx = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  const a = cursor[idx];
  const b = cursor[idx + 1];
  let x = a.x;
  if (b && b.pg === a.pg && b.pi === a.pi && b.t > a.t) {
    const frac = Math.max(0, Math.min(1, (t - a.t) / (b.t - a.t)));
    x = a.x + (b.x - a.x) * frac;
  }

  const ov = state.pageOverlays[a.pg];
  if (!ov) return;
  ov.cursorEl.style.display = "block";
  ov.cursorEl.setAttribute("x1", x);
  ov.cursorEl.setAttribute("x2", x);
  ov.cursorEl.setAttribute("y1", a.top - 16);
  ov.cursorEl.setAttribute("y2", a.bot + 16);

  if ($("#autoScrollChk").checked) {
    const sysKey = `${a.pg}:${Math.round(a.top / 40)}`;
    if (forceScroll || sysKey !== state.lastScrollSys) {
      state.lastScrollSys = sysKey;
      const scrollBox = $("#scoreScroll");
      const wrapRect = ov.wrap.getBoundingClientRect();
      const boxRect = scrollBox.getBoundingClientRect();
      const scaleY = wrapRect.height / ov.height;
      const targetY = scrollBox.scrollTop + (wrapRect.top - boxRect.top) + a.top * scaleY - boxRect.height * 0.28;
      scrollBox.scrollTo({ top: Math.max(0, targetY), behavior: forceScroll ? "auto" : "smooth" });
    }
  }
}

// Controls
$("#playPauseBtn").addEventListener("click", () => {
  if (state.playing) pausePlayback();
  else startPlayback();
});
$("#stopBtn").addEventListener("click", () => seekTo(0, false));
$("#seekBar").addEventListener("input", (e) => {
  if (!state.activeSong) return;
  const dur = state.activeSong.result.playback.duration;
  seekTo((Number(e.target.value) / 1000) * dur, false);
});
$("#speedSlider").addEventListener("input", (e) => {
  state.speed = Number(e.target.value);
  $("#speedVal").textContent = `${state.speed.toFixed(2)}x`;
});
$$(".hand-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    $$(".hand-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    state.handFilter = btn.dataset.hand;
  });
});

document.addEventListener("keydown", (e) => {
  if (state.view !== "player") return;
  if (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA" || e.target.tagName === "SELECT") return;
  if (e.code === "Space") {
    e.preventDefault();
    if (state.playing) pausePlayback();
    else startPlayback();
  }
});

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ---------------- Init ----------------
buildPianoKeyboard();
initPianoSampler();
loadSettings();
loadHistory();
