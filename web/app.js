/* BiliWave V2.0 — Bit-Perfect Direct Audio + Seamless Apple Music UI */

const state = {
  tracks: [],
  playlists: [],
  settings: {
    volume: 0.85,
    playMode: "sequence",
    autoSkip: false,
    rememberProgress: true,
    groupParts: true,
    visualizer: false, // Off by default for bit-perfect direct audio output
    vinylMode: false,
    autoCache: true,
    maxCacheMB: 500,
    hasCookie: false,
    user: null,
    preferredQn: 0,
    enableHiRes: true,
    volumeNorm: "off", // off | standard | dynamic
    priorityUps: [],
  },
  cache: { cachedCount: 0, cachedBytes: 0 },
  view: "all",
  sheetOpen: false,
  search: "",
  searchOrigin: "all",
  queue: [],
  originalQueue: [],
  currentIndex: -1,
  currentTrackId: null,
  currentQualities: [],
  currentActiveQn: 112,
  currentHasFlac: false,
  renamingTrackId: null,
  sheetTab: "lyrics", // lyrics | queue | trim
  mvMode: false,
  mvTheater: false,
  lyrics: [],
  lyricSource: "",
  lyricOffset: 0.0,
  activeLyricIdx: -1,
  isPlaying: false,
  isLoading: false,
  resolvedBatch: null,
  recMode: "ups",
  recUpMid: "all",
  recUpOrder: "click",
  recPage: 1,
  recItems: [],
  recLoading: false,
  searchLoading: false,
  searchQueryRemote: "",
  searchRemoteOrder: "totalrank",
  searchRemoteItems: [],
  searchPage: 0,
  searchHasMore: false,
  searchError: "",
};

const $ = (id) => document.getElementById(id);
const audio = $("audioEl");
const mvVideo = $("mvVideoEl");

// Optional Web Audio Graph (Visualizer & Volume Normalization — zero-resample bypass when both off)
let audioCtx = null;
let analyser = null;
let mediaSource = null;
let normComp = null;
let normGain = null;
let freqData = null;
let smoothBars = new Float32Array(44);
let rafId = null;

function syncAudioProcessing() {
  const mode = state.settings.volumeNorm || "off";
  const needWebAudio = !!state.settings.visualizer || mode !== "off";
  updateLufsUI();
  if (!needWebAudio && !audioCtx) return;

  if (!audioCtx) {
    try {
      audio.crossOrigin = "anonymous";
      const AC = window.AudioContext || window.webkitAudioContext;
      audioCtx = new AC();
      mediaSource = audioCtx.createMediaElementSource(audio);
      normComp = audioCtx.createDynamicsCompressor();
      normGain = audioCtx.createGain();
      analyser = audioCtx.createAnalyser();
      analyser.fftSize = 256;
      analyser.smoothingTimeConstant = 0.82;
      mediaSource.connect(normComp);
      normComp.connect(normGain);
      normGain.connect(analyser);
      analyser.connect(audioCtx.destination);
      freqData = new Uint8Array(analyser.frequencyBinCount);
    } catch (_) {
      return;
    }
  } else if (audioCtx.state === "suspended") {
    audioCtx.resume().catch(() => {});
  }

  const now = audioCtx.currentTime;
  if (mode === "standard") {
    normComp.threshold.setTargetAtTime(-16, now, 0.04);
    normComp.knee.setTargetAtTime(12, now, 0.04);
    normComp.ratio.setTargetAtTime(4.0, now, 0.04);
    normComp.attack.setTargetAtTime(0.012, now, 0.04);
    normComp.release.setTargetAtTime(0.22, now, 0.04);
    normGain.gain.setTargetAtTime(1.32, now, 0.04);
  } else if (mode === "dynamic") {
    normComp.threshold.setTargetAtTime(-7, now, 0.04);
    normComp.knee.setTargetAtTime(8, now, 0.04);
    normComp.ratio.setTargetAtTime(2.0, now, 0.04);
    normComp.attack.setTargetAtTime(0.025, now, 0.04);
    normComp.release.setTargetAtTime(0.32, now, 0.04);
    normGain.gain.setTargetAtTime(1.08, now, 0.04);
  } else {
    normComp.threshold.setTargetAtTime(0, now, 0.04);
    normComp.ratio.setTargetAtTime(1.0, now, 0.04);
    normGain.gain.setTargetAtTime(1.0, now, 0.04);
  }
}

function updateLufsUI() {
  const mode = state.settings.volumeNorm || "off";
  const btn = $("lufsTriggerBtn");
  const lbl = $("lufsBtnLabel");
  const desc = $("lufsDesc");
  btn.classList.toggle("active", mode !== "off");
  if (mode === "standard") {
    lbl.textContent = "均衡:标准";
    desc.textContent = "标准均衡：自动拉齐不同 UP 主音量落差，连续听歌不炸耳";
  } else if (mode === "dynamic") {
    lbl.textContent = "均衡:高动态";
    desc.textContent = "高动态：仅做轻柔峰值保护，完整保留录音棚大动态冲击感";
  } else {
    lbl.textContent = "音量均衡";
    desc.textContent = "关闭均衡：100% 原盘直通输出，不做任何动态处理";
  }
  document.querySelectorAll(".seg-btn[data-lufs]").forEach((b) => {
    b.classList.toggle("active", b.dataset.lufs === mode);
  });
}

function mountVisualizerIfEnabled() {
  syncAudioProcessing();
}

function syncAnimations() {
  const playing = !document.hidden && !audio.paused && state.isPlaying;
  document.body.classList.toggle("motion-active", playing);
  if (!playing || !state.settings.visualizer || !state.sheetOpen) {
    cancelAnimationFrame(rafId);
    rafId = null;
    return;
  }
  if (rafId !== null) return;
  const canvas = $("visCanvas");
  const ctx = canvas.getContext("2d");

  function draw() {
    rafId = requestAnimationFrame(draw);
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth;
    const h = canvas.clientHeight;
    if (!w || !h) return;
    if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const bars = smoothBars.length;
    if (analyser && freqData && state.isPlaying) {
      analyser.getByteFrequencyData(freqData);
      for (let i = 0; i < bars; i++) {
        const bin = Math.min(freqData.length - 1, Math.floor(Math.pow(i / bars, 1.35) * (freqData.length * 0.72)));
        smoothBars[i] += (freqData[bin] / 255 - smoothBars[i]) * 0.24;
      }
    } else {
      const t = performance.now() * 0.0018;
      for (let i = 0; i < bars; i++) {
        smoothBars[i] += (0.06 + 0.03 * Math.sin(t + i * 0.35) - smoothBars[i]) * 0.12;
      }
    }
    const gap = 4;
    const barW = Math.max(3, (w - gap * (bars - 1)) / bars);
    const grad = ctx.createLinearGradient(0, h, 0, 0);
    grad.addColorStop(0, "rgba(255,255,255,0.25)");
    grad.addColorStop(0.55, "rgba(255,255,255,0.78)");
    grad.addColorStop(1, "#ff4d6d");
    ctx.fillStyle = grad;
    for (let i = 0; i < bars; i++) {
      const bh = Math.max(0.06, smoothBars[i]) * (h - 12);
      const x = i * (barW + gap);
      const y = (h - bh) * 0.5;
      ctx.beginPath();
      ctx.roundRect(x, y, barW, bh, barW / 2);
      ctx.fill();
    }
  }
  draw();
}

document.addEventListener("visibilitychange", syncAnimations);

function fmtTime(sec) {
  if (!isFinite(sec) || sec < 0) return "0:00";
  const s = Math.floor(sec);
  return `${Math.floor(s / 60)}:${(s % 60).toString().padStart(2, "0")}`;
}

function fmtBytes(bytes) {
  if (!bytes) return "0 MB";
  const mb = bytes / (1024 * 1024);
  if (mb < 1) return `${(bytes / 1024).toFixed(0)} KB`;
  return mb >= 1024 ? `${(mb / 1024).toFixed(2)} GB` : `${mb.toFixed(1)} MB`;
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function looksLikeVideoInput(text) {
  return /(BV1[0-9A-Za-z]{9}|b23\.tv\/|bilibili\.com\/video\/|youtu\.be\/|youtube\.com\/watch)/i.test(text);
}

function showToast(msg) {
  const stack = $("toastStack");
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  stack.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity 0.25s ease";
    setTimeout(() => el.remove(), 260);
  }, 2400);
}

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `请求失败 (${res.status})`);
  return data;
}

// ===================== Dynamic Ambient Color Extractor =====================

function updateAmbientFromImage(imgEl) {
  if (!imgEl || !imgEl.naturalWidth) return;
  try {
    const canvas = $("colorCanvas");
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    ctx.drawImage(imgEl, 0, 0, 32, 32);
    const data = ctx.getImageData(0, 0, 32, 32).data;
    const buckets = [
      { r: 0, g: 0, b: 0, n: 0 },
      { r: 0, g: 0, b: 0, n: 0 },
      { r: 0, g: 0, b: 0, n: 0 },
    ];
    for (let y = 0; y < 32; y++) {
      for (let x = 0; x < 32; x++) {
        const idx = (y * 32 + x) * 4;
        const r = data[idx], g = data[idx + 1], b = data[idx + 2];
        const max = Math.max(r, g, b), min = Math.min(r, g, b);
        const sat = max === 0 ? 0 : (max - min) / max;
        if (max < 28 || (max > 235 && sat < 0.1)) continue;
        const bi = x < 16 && y < 16 ? 0 : x >= 16 ? 1 : 2;
        const w = 0.4 + sat * 1.8;
        buckets[bi].r += r * w;
        buckets[bi].g += g * w;
        buckets[bi].b += b * w;
        buckets[bi].n += w;
      }
    }
    const defaults = ["#5a38ff", "#e82754", "#146ef5"];
    buckets.forEach((b, i) => {
      let color = defaults[i];
      if (b.n > 2) {
        color = `rgb(${Math.min(255, Math.round(b.r / b.n))}, ${Math.min(255, Math.round(b.g / b.n))}, ${Math.min(255, Math.round(b.b / b.n))})`;
      }
      document.documentElement.style.setProperty(`--orb-${i + 1}`, color);
    });
  } catch (_) {}
}

// Spectrum loop & DSP routing are managed by dsp.js at top of file.

// ===================== Data & Rendering =====================

async function loadLibrary() {
  const data = await api("/api/library");
  state.tracks = data.tracks || [];
  indexCollections();
  state.playlists = data.playlists || [];
  if (data.settings) Object.assign(state.settings, data.settings);
  if (data.cache) state.cache = data.cache;
  if (data.notice && data.notice !== state.libraryNotice) showToast(data.notice);
  state.libraryNotice = data.notice;

  audio.volume = state.settings.volume;
  $("volumeSlider").value = state.settings.volume;
  updatePlayModeUI();
  updateAudioModeUI();
  syncAudioProcessing();
  renderAll();
}

function fmtViews(n) {
  if (!n) return "";
  if (n >= 10000) return `${(n / 10000).toFixed(1)}万播放`;
  return `${n}播放`;
}

function updateAudioModeUI() {
  const hasCookie = !!state.settings.hasCookie;
  const user = state.settings.user;
  const isVip = !!(user && user.vipStatus === 1);
  $("hiresDot").classList.toggle("hires", isVip || hasCookie);
  $("audioModeLabel").textContent = isVip ? "大会员 · Hi-Res" : hasCookie ? "已登录 · 原盘直通" : "原盘直通";
  $("toggleVinylBtn").classList.toggle("active", !!state.settings.vinylMode);
  $("toggleVisBtn").classList.toggle("active", !!state.settings.visualizer);
  $("visualizerCard").style.display = state.settings.visualizer ? "block" : "none";
  $("artworkCard").classList.toggle("vinyl", !!state.settings.vinylMode);
  updateQnButtonUI();
  renderAccountCard();
}

const QN_NAMES = {
  0: "自动(最高)",
  127: "8K 超高清",
  126: "杜比视界",
  125: "HDR 真彩",
  120: "超清 4K",
  116: "1080P 60帧",
  112: "1080P 高码率",
  80: "1080P 高清",
  64: "720P 准高清",
  32: "480P 标清",
  16: "360P 流畅",
};

function updateQnButtonUI() {
  const qn = Number(state.settings.preferredQn || 0);
  const btn = $("qnTriggerBtn");
  const lbl = $("qnBtnLabel");
  if (qn === 0) {
    const topMatch = state.currentQualities.find((q) => q.qn === state.currentActiveQn);
    lbl.textContent = topMatch ? `${topMatch.label}` : "自动(最高)";
    btn.classList.remove("degraded");
  } else {
    lbl.textContent = QN_NAMES[qn] || `${qn}P`;
    btn.classList.toggle("degraded", qn <= 80);
  }

  // Symmetrical Hi-Res button: visible only when current track actually has Hi-Res FLAC
  const hrAnchor = $("hiResAnchor");
  const hrBtn = $("hiResToggleBtn");
  const hrTip = $("hiResTooltipText");
  if (state.currentHasFlac) {
    hrAnchor.style.display = "inline-flex";
    const enabled = state.settings.enableHiRes !== false;
    hrBtn.classList.toggle("active", enabled);
    hrTip.textContent = enabled ? "关闭Hi-Res无损音质" : "开启Hi-Res无损音质";
  } else {
    hrAnchor.style.display = "none";
  }
}

async function fetchCurrentTrackQualities(tid) {
  if (!tid || tid.startsWith("preview_")) return;
  const fallback = aacFallback;
  try {
    const res = await api(`/api/tracks/${tid}/qualities${fallback ? "?aac=1" : ""}`);
    if (state.currentTrackId !== tid || fallback !== aacFallback) return;
    state.currentQualities = res.qualities || [];
    state.currentActiveQn = res.activeQn || 112;
    state.currentHasFlac = !!res.hasFlac;
    if (res.audioQuality) {
      const tr = state.tracks.find((t) => t.id === tid);
      if (tr) tr.quality = (res.limited ? "试看 · " : "") + res.audioQuality;
      renderDock();
    }
    updateQnButtonUI();
    renderQnMenu();
  } catch (_) {}
}

function renderQnMenu() {
  const listEl = $("qnList");
  const pref = Number(state.settings.preferredQn || 0);
  const items = state.currentQualities.length
    ? state.currentQualities
    : [
        { qn: 120, label: "超清 4K", vip: true },
        { qn: 116, label: "1080P 60帧", vip: true },
        { qn: 112, label: "1080P 高码率", vip: true },
        { qn: 80, label: "1080P 高清", vip: false },
        { qn: 64, label: "720P 准高清", vip: false },
        { qn: 32, label: "480P 标清", vip: false },
        { qn: 16, label: "360P 流畅", vip: false },
      ];

  listEl.innerHTML = "";
  items.forEach((q) => {
    const btn = document.createElement("button");
    btn.className = `qn-item${pref === q.qn ? " active" : ""}`;
    let rightTag = "";
    if (q.vip) rightTag = `<span class="qn-vip-pill">大会员</span>`;
    else if (q.qn <= 80) rightTag = `<span class="qn-sub-hint">可能压音质</span>`;
    btn.innerHTML = `<span>${escapeHtml(q.label)}</span>${rightTag}`;
    btn.onclick = (e) => {
      e.stopPropagation();
      selectVideoQualityQn(q.qn, q.label);
    };
    listEl.appendChild(btn);
  });

  const autoBtn = document.createElement("button");
  autoBtn.className = `qn-item${pref === 0 ? " active" : ""}`;
  autoBtn.innerHTML = `<span>自动</span><span class="qn-sub-hint">优先无损 / 最高</span>`;
  autoBtn.onclick = (e) => {
    e.stopPropagation();
    selectVideoQualityQn(0, "自动(最高)");
  };
  listEl.appendChild(autoBtn);
}

async function selectVideoQualityQn(qn, label) {
  $("qnPopover").style.display = "none";
  $("qnTriggerBtn").classList.remove("open");
  if (!await saveSettings({ preferredQn: qn })) return;
  updateQnButtonUI();

  if (qn > 0 && qn <= 80) {
    showToast(`已切至 ${label}（未开高码率/60帧，B站可能压缩音质）`);
  } else {
    showToast(`已切至 ${label}（最高音质直通）`);
  }

  // Hot-swap currently playing audio stream while preserving exact timestamp!
  if (state.currentTrackId) {
    hotReloadCurrentStream();
    if (state.mvMode && state.sheetOpen) ensureMvVideoSynced(currentTrack());
  }
}

let resumePosition = 0;
let recoveryAttempts = 0;
let lastPosition = 0;
let lastProgressAt = 0;
let recoveryTimer = null;
let aacFallback = false;

function cancelRecovery() {
  clearTimeout(recoveryTimer);
  recoveryTimer = null;
}

function hotReloadCurrentStream(recovering = false) {
  if (!recovering) aacFallback = false;
  cancelRecovery();
  const tid = state.currentTrackId;
  if (!tid || restoredQueue) return;
  resumePosition = resumePosition || audio.currentTime || 0;
  const shouldPlay = recovering || !audio.paused;
  lastProgressAt = performance.now();
  lastPosition = resumePosition;
  audio.src = streamUrl(tid) + `&t=${Date.now()}`;
  audio.load();
  if (shouldPlay) audio.play().catch(() => {});
  if (!recovering) setTimeout(() => fetchCurrentTrackQualities(tid), 400);
}

$("hiResToggleBtn").onclick = async (e) => {
  e.stopPropagation();
  const next = !(state.settings.enableHiRes !== false);
  if (!await saveSettings({ enableHiRes: next })) return;
  updateQnButtonUI();
  showToast(next ? "已开启 Hi-Res 无损音质" : "已关闭 Hi-Res 无损（切换为标准音质对比）");
  if (state.currentTrackId) hotReloadCurrentStream();
};

function renderAccountCard() {
  const user = state.settings.user;
  const avatarEl = $("accountAvatar");
  const nameEl = $("accountName");
  const subEl = $("accountSub");
  if (user && state.settings.hasCookie) {
    avatarEl.innerHTML = user.face
      ? `<img src="/api/img_proxy?url=${encodeURIComponent(user.face)}" alt="" />`
      : `<span>${escapeHtml((user.uname || "B")[0])}</span>`;
    nameEl.textContent = user.uname || "B站用户";
    if (user.vipStatus === 1) {
      subEl.textContent = user.vipLabel || "大会员 · Hi-Res 无损已就绪";
      subEl.className = "account-sub vip";
    } else {
      subEl.textContent = `LV.${user.level || 0} · 个性化推荐已接通`;
      subEl.className = "account-sub";
    }
  } else {
    avatarEl.innerHTML = `<svg viewBox="0 0 20 20" fill="none"><circle cx="10" cy="7.5" r="3.2" stroke="currentColor" stroke-width="1.55"/><path d="M4.2 16.2c.8-2.8 3-4.2 5.8-4.2s5 1.4 5.8 4.2" stroke="currentColor" stroke-width="1.55" stroke-linecap="round"/></svg>`;
    nameEl.textContent = "登录 B 站账号";
    subEl.textContent = "解锁个性化推荐与 Hi-Res";
    subEl.className = "account-sub";
  }
}

function getPlaylistTracks(pl) {
  const map = new Map(state.tracks.map((t) => [t.id, t]));
  return pl.trackIds.map((id) => map.get(id)).filter(Boolean);
}

const collections = new Map();
const trackGroups = new Map();
const expandedGroups = new Set();
let lastBookmarkTime = 0;
let finishedTrackId = null;
let collectionMode = false;

function readPreference(key) {
  try { return JSON.parse(localStorage.getItem(`biliwave:${key}`)); }
  catch { return null; }
}

function writePreference(key, value) {
  try {
    if (value === null) localStorage.removeItem(`biliwave:${key}`);
    else localStorage.setItem(`biliwave:${key}`, JSON.stringify(value));
  } catch {
    showToast("保存失败，请检查浏览器本地存储设置");
  }
}

function indexCollections() {
  collections.clear();
  trackGroups.clear();
  for (const track of state.tracks) {
    if (!track.bvid) continue;
    const key = track.isChapter ? `chapters:${track.bvid}:${track.cid}` : `parts:${track.bvid}`;
    if (!collections.has(key)) collections.set(key, []);
    collections.get(key).push(track);
  }
  for (const [key, members] of collections) {
    if (members.length < 2 || (!members[0].isChapter && !members.some(track => track.page > 1))) {
      collections.delete(key);
      continue;
    }
    members.sort((left, right) => left.isChapter ? left.trimStart - right.trimStart : left.page - right.page);
    if (readPreference(`reverse:${key}`)) members.reverse();
    for (const track of members) trackGroups.set(track.id, key);
  }
}

function bookmarkKey(track) {
  if (!state.settings.rememberProgress || !track || track.preview) return null;
  return trackGroups.get(track.id) || (track.duration >= 600 ? `long:${track.id}` : null);
}

function bookmarkFor(track) {
  const key = bookmarkKey(track);
  const saved = key && readPreference(key);
  return saved?.id === track.id && Number.isFinite(saved.seconds) ? saved.seconds : 0;
}

function saveBookmark(force = false) {
  if (!force && performance.now() - lastBookmarkTime < 5000) return;
  const track = currentTrack();
  const key = bookmarkKey(track);
  if (!key || track.id === finishedTrackId || resumePosition || audio.error || !audio.readyState) return;
  const seconds = audio.currentTime;
  const end = track.trimEnd || audio.duration;
  if (!Number.isFinite(seconds) || seconds < (track.trimStart || 0) || seconds >= end - 1) return;
  lastBookmarkTime = performance.now();
  writePreference(key, { id: track.id, seconds });
}

function finishTrack() {
  const track = currentTrack();
  if (!track || finishedTrackId === track.id) return;
  finishedTrackId = track.id;
  const key = bookmarkKey(track);
  if (key) {
    const members = collections.get(key);
    const next = members?.[members.indexOf(track) + 1];
    writePreference(key, next ? { id: next.id, seconds: next.trimStart || 0 } : null);
  }
  if ((playbackMode() === "once" || track.preview) && state.currentIndex === state.queue.length - 1) {
    audio.pause();
    audio.currentTime = track.trimStart || 0;
    renderAll();
    return;
  }
  playNext(false);
}

let restoredQueue = false;
let lastQueueSave = 0;

function saveQueue() {
  const track = currentTrack();
  if (!track || track.preview || state.queue[state.currentIndex]?.id !== track.id) return;
  const original = state.originalQueue.filter(item => !item.preview);
  const indices = new Map(original.map((item, index) => [item, index]));
  const queue = state.queue.filter(item => indices.has(item));
  const index = queue.indexOf(state.queue[state.currentIndex]);
  if (index < 0) return;
  const seconds = state.settings.rememberProgress && track.id !== finishedTrackId
    ? resumePosition || audio.currentTime : 0;
  writePreference("queue", {
    ids: original.map(item => item.id), order: queue.map(item => indices.get(item)), index,
    seconds, mode: state.settings.playMode, collection: collectionMode,
  });
  lastQueueSave = performance.now();
}

function restoreQueue() {
  const saved = readPreference("queue");
  if (!Array.isArray(saved?.ids) || !Array.isArray(saved.order) ||
      saved.ids.length !== saved.order.length || !Number.isInteger(saved.index) ||
      !Number.isFinite(saved.seconds) || !["sequence", "single", "shuffle", "once"].includes(saved.mode) ||
      new Set(saved.order).size !== saved.ids.length ||
      saved.order.some(index => !Number.isInteger(index) || index < 0 || index >= saved.ids.length)) return;
  const library = new Map(state.tracks.map(track => [track.id, track]));
  const entries = saved.ids.map(id => {
    const track = library.get(id);
    return track && !track.preview && !id.startsWith("preview_") ? { ...track } : null;
  });
  const active = entries[saved.order[saved.index]];
  if (!active) return;
  state.originalQueue = entries.filter(Boolean);
  state.queue = saved.order.map(index => entries[index]).filter(Boolean);
  state.currentIndex = state.queue.indexOf(active);
  state.currentTrackId = active.id;
  state.settings.playMode = saved.mode;
  collectionMode = saved.collection === true;
  const start = active.trimStart || 0;
  const end = active.trimEnd || (active.isChapter ? start : 0) + (active.duration || 0);
  resumePosition = state.settings.rememberProgress && saved.seconds >= start && (!end || saved.seconds < end)
    ? saved.seconds : start;
  restoredQueue = true;
  state.lyricOffset = active.lyricOffset || 0;
  renderLyricsDOM("点击播放继续收听并加载歌词");
  updateSystemMediaSession(active);
  updatePlayModeUI();
  renderAll();
  renderProgress();
  $("durTimeText").textContent = fmtTime(active.duration);
}

function saveSession() {
  saveBookmark(true);
  saveQueue();
}

window.addEventListener("pagehide", saveSession);
document.addEventListener("visibilitychange", () => { if (document.hidden) saveSession(); });

function groupingEnabled() {
  return state.view === "all" && !state.search && state.settings.groupParts;
}

function playCollection(members, index) {
  playTrackFromList(members, index, true);
}

function collectionHeader(key, members) {
  const header = document.createElement("div");
  header.className = "collection-row";
  const first = members[0];
  const saved = state.settings.rememberProgress && readPreference(key);
  const index = members.findIndex(track => track.id === saved?.id);
  const part = members[index];
  const title = first.album || first.bvid;
  const detail = part ? ` · ${part.isChapter ? part.title : `P${part.page}`} ${fmtTime(saved.seconds - (part.trimStart || 0))}` : "";
  header.innerHTML = `
    <button class="collection-toggle" aria-expanded="${expandedGroups.has(key)}">
      <span>${expandedGroups.has(key) ? "▾" : "▸"} ${escapeHtml(title)}</span>
      <small>${members.length} ${first.isChapter ? "章" : "集"}${escapeHtml(detail)}</small>
    </button>
    <button class="link-btn">${readPreference(`reverse:${key}`) ? "倒序 ↓" : "正序 ↑"}</button>
    <button class="pill-action glass pill-sm">${part ? "继续播放" : "播放合集"}</button>`;
  header.children[0].onclick = () => {
    if (expandedGroups.has(key)) expandedGroups.delete(key);
    else expandedGroups.add(key);
    renderStage();
  };
  header.children[1].onclick = () => {
    writePreference(`reverse:${key}`, !readPreference(`reverse:${key}`));
    members.reverse();
    renderStage();
  };
  header.children[2].onclick = () => playCollection(members, Math.max(0, index));
  return header;
}

function getVisibleTracks() {
  if (state.view === "local_search") {
    const q = state.search.toLowerCase();
    return state.tracks.filter(t =>
      [t.title, t.artist, t.album, t.bvid].some(value => (value || "").toLowerCase().includes(q))
    );
  }
  let list = [];
  if (state.view === "all") list = state.tracks;
  else if (state.view === "favorites") list = state.tracks.filter((t) => t.favorite);
  else if (state.view === "cached") list = state.tracks.filter((t) => t.cached);
  else if (state.view.startsWith("pl_")) {
    const pl = state.playlists.find((p) => p.id === state.view);
    if (pl) list = getPlaylistTracks(pl);
  }

  if (!groupingEnabled()) return list;
  const seen = new Set();
  return list.flatMap(track => {
    const key = trackGroups.get(track.id);
    if (!key) return [track];
    if (seen.has(key)) return [];
    seen.add(key);
    return collections.get(key);
  });
}

function renderSidebar() {
  $("countAll").textContent = state.tracks.length;
  $("countFav").textContent = state.tracks.filter((t) => t.favorite).length;
  $("countCached").textContent = state.tracks.filter((t) => t.cached).length;
  $("cachePill").title = `清理离线缓存（当前 ${fmtBytes(state.cache.cachedBytes)}）`;

  document.querySelectorAll(".nav-btn[data-view]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === state.view);
  });

  const plBox = $("playlistList");
  plBox.innerHTML = "";
  state.playlists.forEach((pl) => {
    const btn = document.createElement("button");
    btn.className = `nav-btn${state.view === pl.id ? " active" : ""}`;
    btn.innerHTML = `
      <svg viewBox="0 0 20 20" fill="none"><path d="M4 6h12M4 10h9M4 14h7" stroke="currentColor" stroke-width="1.55" stroke-linecap="round"/></svg>
      <span>${escapeHtml(pl.name)}</span>
      <em>${pl.trackIds.length}</em>
    `;
    btn.title = pl.name;
    btn.onclick = (e) => {
      e.stopPropagation();
      openPlaylistMenu(btn, pl);
    };
    plBox.appendChild(btn);
  });
}

function renderLocalSearch(count) {
  const q = state.search.toLowerCase();
  const matches = state.playlists.filter(pl => pl.name.toLowerCase().includes(q));
  $("heroKicker").textContent = "LIBRARY SEARCH";
  $("heroTitle").textContent = `搜曲库：${state.search}`;
  $("heroSub").textContent = `${count} 首曲目 · ${matches.length} 个歌单`;
  $("headerControls").style.display = count ? "flex" : "none";
  $("localSearchHint").textContent = count ? "" : "曲库中没有匹配的歌曲";
  const node = $("searchPlaylists");
  node.replaceChildren();
  for (const pl of matches) {
    const btn = document.createElement("button");
    btn.className = "pill-action glass pill-sm";
    btn.title = pl.name;
    btn.innerHTML = `<span>${escapeHtml(pl.name)}</span><small>歌单 · ${pl.trackIds.length} 首</small>`;
    btn.onclick = () => {
      rememberSearch(state.search, "local");
      switchView(pl.id);
    };
    node.appendChild(btn);
  }
}

function renderStage() {
  if (state.view !== "bili_search") {
    stopHoverPreview();
    renderedSearchItems = null;
  }
  const isRec = state.view === "recommend";
  const isRemoteSearch = state.view === "bili_search";
  const isLocalSearch = state.view === "local_search";
  $("localSearch").hidden = !isLocalSearch;
  $("tracksSectionLabel").textContent = isLocalSearch ? "匹配的歌曲" : "全部曲目";
  $("searchFooter").hidden = !isRemoteSearch;
  $("headerControls").style.display = (isRec || isRemoteSearch) ? "none" : "flex";
  $("recommendControls").style.display = isRec ? "flex" : "none";
  $("searchSortControls").style.display = isRemoteSearch ? "flex" : "none";
  $("upStrip").style.display = (isRec && state.recMode === "ups") ? "flex" : "none";
  $("recommendSection").style.display = (isRec || isRemoteSearch) ? "block" : "none";

  if (isRemoteSearch) {
    $("heroKicker").textContent = "BILIBILI MUSIC SEARCH";
    $("heroTitle").textContent = `搜 B 站：${state.searchQueryRemote}`;
    renderSearchStatus();
    $("emptyState").style.display = "none";
    $("featuredShelf").style.display = "none";
    $("tracksSection").style.display = "none";
    renderCardsIntoRecommendGrid(state.searchRemoteItems, "正在优先检索精选 UP 与全站音乐…");
    return;
  }

  if (isRec) {
    const modeNames = {
      ups: "精选 UP 音乐聚合",
      for_you: "为你推荐",
      hires: "Hi-Res 无损单曲",
      vocal: "神仙翻唱 · ACG",
      mix: "循环长歌单",
    };
    $("heroKicker").textContent = state.recMode === "ups" ? "CURATED CREATORS" : "DISCOVER MUSIC";
    $("heroTitle").textContent = modeNames[state.recMode] || "精选 UP 音乐聚合";
    $("heroSub").textContent = state.recMode === "ups"
      ? "已聚合 VV音乐局、JLRS-jayfm 等精选 UP · 搜歌时也会自动置顶优先展示"
      : state.recMode === "mix"
        ? "适合挂机循环的精选长歌单 · 导入后可在右键菜单尝试按简介时间轴拆成单曲"
        : "已自动过滤 1 分钟内整活短视频与盘点大杂烩 · 只留纯正音乐";
    $("emptyState").style.display = "none";
    $("featuredShelf").style.display = "none";
    $("tracksSection").style.display = "none";
    if (state.recMode === "ups") renderUpPills();
    renderCardsIntoRecommendGrid(state.recItems, "正在拉取音乐流…");
    return;
  }

  const list = getVisibleTracks();
  const isPlaylist = state.view.startsWith("pl_");
  const pl = isPlaylist ? state.playlists.find((p) => p.id === state.view) : null;

  let kicker = "LIBRARY";
  let title = "全部音乐";
  if (state.view === "favorites") { kicker = "COLLECTION"; title = "我喜欢"; }
  else if (state.view === "cached") { kicker = "OFFLINE READY"; title = "离线已缓存"; }
  else if (pl) { kicker = "PLAYLIST"; title = pl.name; }

  $("heroKicker").textContent = kicker;
  $("heroTitle").textContent = title;
  const totalMins = Math.round(list.reduce((a, t) => a + (t.duration || 0), 0) / 60);
  $("heroSub").textContent = `${list.length} 首曲目${totalMins ? ` · ${totalMins} 分钟` : ""} · 离线缓存 ${fmtBytes(state.cache.cachedBytes)}`;
  $("heroDeletePlaylistBtn").style.display = isPlaylist ? "inline-flex" : "none";
  if (isLocalSearch) renderLocalSearch(list.length);

  const emptyEl = $("emptyState");
  const shelfEl = $("featuredShelf");
  const tracksSec = $("tracksSection");

  if (list.length === 0 && !state.search) {
    emptyEl.style.display = "flex";
    shelfEl.style.display = "none";
    tracksSec.style.display = "none";
    return;
  }

  emptyEl.style.display = "none";
  tracksSec.style.display = list.length ? "block" : "none";

  // Show 16:9 Featured Art Cards Shelf for visual warmth & zero cropping
  const featured = list.filter(track => !groupingEnabled() || !trackGroups.has(track.id)).slice(0, 4);
  if (featured.length > 0 && !state.search) {
    shelfEl.style.display = "block";
    $("tracksSectionLabel").style.display = "block";
    const grid = $("featuredGrid");
    grid.innerHTML = "";
    featured.forEach((t, idx) => {
      const isCur = t.id === state.currentTrackId;
      const card = document.createElement("div");
      card.className = `art-card${isCur ? " playing" : ""}`;
      card.innerHTML = `
        <div class="art-card-img-wrap">
          ${t.coverProxy ? `<img src="${t.coverProxy}" loading="lazy" alt="" />` : ""}
          <div class="art-card-play">
            <svg viewBox="0 0 20 20" fill="currentColor"><path d="M6.4 4.3a1 1 0 0 1 1.5-.86l8.5 5.2a1 1 0 0 1 0 1.72l-8.5 5.2a1 1 0 0 1-1.5-.86V4.3Z"/></svg>
          </div>
        </div>
        <div class="art-card-meta">
          <div class="art-card-title">${escapeHtml(t.title)}</div>
          <div class="art-card-sub">
            <span>${escapeHtml(t.artist)}</span>
            <span>${t.duration ? fmtTime(t.duration) : ""}</span>
          </div>
        </div>
      `;
      card.onclick = () => playTrackFromList(list, list.indexOf(t));
      card.oncontextmenu = (e) => { e.preventDefault(); openTrackContextMenu(e, t); };
      grid.appendChild(card);
    });
  } else {
    shelfEl.style.display = "none";
    $("tracksSectionLabel").style.display = isLocalSearch ? "block" : "none";
  }

  // Borderless Track Rows (never wipe DOM while user is inline-renaming a track)
  if (state.renamingTrackId) return;
  const listEl = $("trackList");
  listEl.innerHTML = "";
  list.forEach((t, idx) => {
    const key = groupingEnabled() && trackGroups.get(t.id);
    const members = key && collections.get(key);
    if (members) {
      if (members[0] === t) listEl.appendChild(collectionHeader(key, members));
      if (!expandedGroups.has(key)) return;
    }
    const savedAt = bookmarkFor(t) - (t.trimStart || 0);
    const isCur = t.id === state.currentTrackId;
    const hasTrim = (t.trimStart || 0) > 0 || (t.trimEnd || 0) > 0;
    const isHiRes = (t.quality || "").toLowerCase().includes("flac");
    const row = document.createElement("div");
    row.className = `track-row${isCur ? " playing" : ""}`;
    row.innerHTML = `
      <div class="tr-idx">
        ${isCur ? `<span class="eq-bars${state.isPlaying ? "" : " paused"}"><i></i><i></i><i></i></span>` : idx + 1}
      </div>
      <div class="tr-main">
        ${t.coverProxy ? `<img class="tr-thumb" src="${t.coverProxy}" loading="lazy" alt="" />` : `<div class="tr-thumb"></div>`}
        <div class="tr-text">
          <div class="tr-title-row">
            <span class="tr-title" title="双击或点右侧铅笔重命名">${escapeHtml(t.title)}</span>
            <button class="inline-edit-btn" data-act="rename" title="修改歌名">
              <svg viewBox="0 0 20 20" fill="none"><path d="M13.8 3.6a1.8 1.8 0 0 1 2.6 2.6L7.2 15.4l-3.4.8.8-3.4 9.2-9.2Z" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/></svg>
            </button>
          </div>
          <div class="tr-artist">${escapeHtml(t.artist)}${t.bvid ? ` · ${t.bvid}${t.page > 1 ? ` P${t.page}` : ""}` : ""}</div>
        </div>
      </div>
      <div class="tr-badges">
        ${savedAt > 0 ? `<span class="q-tag">续播 ${fmtTime(savedAt)}</span>` : ""}
        ${t.quality ? `<span class="q-tag${isHiRes ? " hires" : ""}">${escapeHtml(t.quality)}</span>` : ""}
        ${t.cached ? `<span class="q-tag offline">离线</span>` : ""}
        ${hasTrim ? `<span class="q-tag trim">掐头去尾</span>` : ""}
      </div>
      <div class="tr-dur">${t.duration ? fmtTime(t.duration) : "--:--"}</div>
      <div class="tr-ops">
        <button class="tiny-icon-btn fav-btn${t.favorite ? " active" : ""}" data-act="fav" title="喜欢">
          <svg viewBox="0 0 20 20" fill="none"><path d="M10 16.4s-5.8-3.8-5.8-8.2A3.4 3.4 0 0 1 10 5.8a3.4 3.4 0 0 1 5.8 2.4c0 4.4-5.8 8.2-5.8 8.2Z" stroke="currentColor" stroke-width="1.55" stroke-linejoin="round"/></svg>
        </button>
        <button class="tiny-icon-btn" data-act="more" title="更多">
          <svg viewBox="0 0 20 20" fill="currentColor"><circle cx="5" cy="10" r="1.4"/><circle cx="10" cy="10" r="1.4"/><circle cx="15" cy="10" r="1.4"/></svg>
        </button>
      </div>
    `;
    const titleEl = row.querySelector(".tr-title");
    titleEl.ondblclick = (e) => {
      e.stopPropagation();
      startInlineRename(row, t);
    };
    row.onclick = (e) => {
      if (e.target.closest(".inline-title-input")) {
        e.stopPropagation();
        return;
      }
      const act = e.target.closest("[data-act]");
      if (act) {
        e.stopPropagation();
        if (act.dataset.act === "fav") toggleFavorite(t.id);
        if (act.dataset.act === "more") openTrackContextMenu(e, t);
        if (act.dataset.act === "rename") startInlineRename(row, t);
        return;
      }
      if (members) playCollection(members, members.indexOf(t));
      else playTrackFromList(list, idx);
    };
    row.oncontextmenu = (e) => { e.preventDefault(); openTrackContextMenu(e, t); };
    listEl.appendChild(row);
  });
}

function renderSheet() {
  syncAnimations();
  if (state.sheetOpen) stopHoverPreview();
  const sheet = $("immersiveSheet");
  const opening = state.sheetOpen && !sheet.classList.contains("open");
  sheet.classList.toggle("open", state.sheetOpen);
  document.body.classList.toggle("sheet-open", state.sheetOpen);
  sheet.setAttribute("aria-hidden", String(!state.sheetOpen));

  const card = $("artworkCard");
  const track = currentTrack();
  const canMv = state.sheetOpen && track?.source === "bilibili" && state.mvMode;
  card.classList.toggle("playing", state.isPlaying);
  card.classList.toggle("vinyl", !!state.settings.vinylMode && !canMv);
  card.classList.toggle("mv-mode", canMv);
  document.querySelector(".sheet-body").classList.toggle("mv-theater", canMv && state.mvTheater);
  $("toggleMvBtn").classList.toggle("active", !!state.mvMode);
  $("toggleMvBtn").textContent = canMv ? "切回封面" : "播放 MV";
  $("toggleMvBtn").style.display = track?.source === "bilibili" ? "inline-flex" : "none";
  document.querySelector('[data-sheettab="trim"]').style.display = track?.preview ? "none" : "";

  if (!canMv) {
    $("npCover").style.display = "block";
    mvVideo.style.display = "none";
    $("mvOverlayBar").style.display = "none";
    stopMvVideoStream();
  } else {
    $("npCover").style.display = "none";
    mvVideo.style.display = "block";
    $("mvOverlayBar").style.display = "flex";
    if (state.sheetOpen) ensureMvVideoSynced(track);
  }

  if (!track) {
    $("npTitle").textContent = "尚未播放音乐";
    $("npArtist").textContent = "粘贴任意 B 站链接开启聆听";
    $("sheetEditTitleBtn").style.display = "none";
    $("npCover").src = "";
    $("npQualityBadge").textContent = "原盘直通";
    $("npQualityBadge").classList.remove("hires");
    $("npCacheBadge").style.display = "none";
    $("npTrimBadge").style.display = "none";
    $("openOriginLink").style.display = "none";
    $("trimStartLabel").textContent = "0:00";
    $("trimEndLabel").textContent = "完整结尾";
  } else {
    $("npTitle").textContent = track.title;
    $("npArtist").textContent = track.artist;
    $("sheetEditTitleBtn").style.display = track.preview ? "none" : "grid";
    const q = track.quality || (track.source === "local" ? "LOCAL AUDIO" : "原盘直通");
    $("npQualityBadge").textContent = q;
    $("npQualityBadge").classList.toggle("hires", q.toLowerCase().includes("flac"));
    $("npCacheBadge").style.display = track.cached ? "inline-flex" : "none";
    const hasTrim = (track.trimStart || 0) > 0 || (track.trimEnd || 0) > 0;
    $("npTrimBadge").style.display = hasTrim ? "inline-flex" : "none";
    $("trimStartLabel").textContent = fmtTime(track.trimStart || 0);
    $("trimEndLabel").textContent = track.trimEnd > 0 ? fmtTime(track.trimEnd) : "完整结尾";
    if (track.sourceUrl) {
      $("openOriginLink").dataset.url = track.sourceUrl;
      $("openOriginLink").style.display = "inline-flex";
    } else {
      $("openOriginLink").dataset.url = "";
      $("openOriginLink").style.display = "none";
    }
    if (track.coverProxy && $("npCover").dataset.tid !== track.id) {
      $("npCover").dataset.tid = track.id;
      $("npCover").src = track.coverProxy;
    } else if (!track.coverProxy) {
      $("npCover").removeAttribute("src");
      delete $("npCover").dataset.tid;
    }
  }

  const qList = $("npQueueList");
  qList.innerHTML = "";
  $("npQueueCount").textContent = `${state.queue.length} 首 · 拖动排序`;
  if (state.sheetOpen && state.sheetTab === "queue") state.queue.forEach((qt, index) => {
    const item = document.createElement("div");
    item.className = `sq-item${index === state.currentIndex ? " current" : ""}`;
    item.draggable = true;
    item.ondragstart = event => event.dataTransfer.setData("application/x-biliwave-index", String(index));
    item.ondragover = event => {
      if (!event.dataTransfer.types.includes("application/x-biliwave-index")) return;
      event.preventDefault();
      item.classList.add("drop-target");
    };
    item.ondragleave = () => item.classList.remove("drop-target");
    item.ondrop = event => {
      const from = event.dataTransfer.getData("application/x-biliwave-index");
      if (!from) return;
      event.preventDefault();
      event.stopPropagation();
      moveQueueItem(Number(from), index);
    };
    item.innerHTML = `
      ${qt.coverProxy ? `<img src="${qt.coverProxy}" alt="" />` : `<div style="width:42px;height:28px;border-radius:6px;background:rgba(255,255,255,0.08)"></div>`}
      <div class="sq-meta">
        <div class="sq-t">${escapeHtml(qt.title)}</div>
        <div class="sq-a">${escapeHtml(qt.artist)}</div>
      </div>
    `;
    item.querySelector("img")?.setAttribute("draggable", "false");
    item.onclick = () => playQueueIndex(index);
    qList.appendChild(item);
  });

  // Switch sheet right tab
  document.querySelectorAll(".seg-btn[data-sheettab]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.sheettab === state.sheetTab);
  });
  $("sheetLyricsPane").style.display = state.sheetTab === "lyrics" ? "flex" : "none";
  $("sheetQueuePane").style.display = state.sheetTab === "queue" ? "flex" : "none";
  $("sheetTrimPane").style.display = state.sheetTab === "trim" ? "flex" : "none";
  $("lyricTools").style.display = state.sheetTab === "lyrics" && !track?.preview ? "flex" : "none";
  if (opening) syncLyricsProgress(audio.currentTime, true);
  $("lyricOffsetVal").textContent = `${state.lyricOffset >= 0 ? "+" : ""}${state.lyricOffset.toFixed(1)}s`;
}

function renderDock() {
  const track = currentTrack();
  $("dockFavBtn").title = track?.preview ? "加入曲库并喜欢" : "喜欢";
  const box = $("dockCoverBtn");
  const img = $("dockCoverImg");
  if (track) {
    $("dockTitle").textContent = track.title;
    $("dockArtist").textContent = (track.preview ? "试听 · " : "") + track.artist;
    $("dockFavBtn").classList.toggle("active", !!track.favorite);
    if (track.quality) {
      $("dockQualityChip").textContent = track.quality;
      $("dockQualityChip").style.display = "inline-flex";
    } else {
      $("dockQualityChip").style.display = "none";
    }
    if (track.coverProxy) {
      box.classList.add("has-img");
      if (img.dataset.tid !== track.id) {
        img.dataset.tid = track.id;
        img.src = track.coverProxy;
      }
    } else {
      box.classList.remove("has-img");
    }
  } else {
    $("dockTitle").textContent = "BiliWave";
    $("dockArtist").textContent = "粘贴 B 站链接开始聆听";
    $("dockQualityChip").style.display = "none";
    $("dockFavBtn").classList.remove("active");
    box.classList.remove("has-img");
  }

  $("playSpinner").style.display = state.isLoading ? "block" : "none";
  document.querySelector(".icon-play").style.display = !state.isLoading && !state.isPlaying ? "block" : "none";
  document.querySelector(".icon-pause").style.display = !state.isLoading && state.isPlaying ? "block" : "none";
  updateTrimProgressMarkers();
}

function renderAll() {
  renderSidebar();
  renderStage();
  renderSheet();
  renderDock();
}

let renderedSearchItems = null;

function renderCardsIntoRecommendGrid(items, loadingText) {
  const grid = $("recommendGrid");
  const remote = state.view === "bili_search";
  if (remote && items === renderedSearchItems && items.length) return;
  stopHoverPreview();
  renderedSearchItems = remote && items.length ? items : null;
  const loading = remote ? state.searchLoading : state.recLoading;
  grid.replaceChildren();
  if (loading && !items.length) {
    grid.innerHTML = `<div style="color:var(--text-2);font-size:13.5px;padding:18px 0;">${escapeHtml(loadingText)}</div>`;
    return;
  }
  if (!items.length) {
    if (!remote) grid.innerHTML = `<div style="color:var(--text-2);font-size:13.5px;padding:18px 0;">暂未找到合适曲目，点击「换一批」或换个关键词试试</div>`;
    return;
  }
  appendCards(grid, items);
}

let hoverTimer = null;
let hoverVideo = null;

function stopHoverPreview() {
  clearTimeout(hoverTimer);
  if (!hoverVideo) return;
  const video = hoverVideo;
  hoverVideo = null;
  video.pause();
  video.removeAttribute("src");
  video.load();
  video.remove();
}

function previewId(item) {
  return `preview_${item.bvid}_${item.cid || 0}`;
}

function bindSearchVideo(card, item) {
  const thumb = card.querySelector(".rec-thumb-wrap");
  const button = document.createElement("button");
  button.className = "rec-mv-btn";
  button.textContent = "MV";
  button.title = "直接观看 MV，无需加入曲库";
  button.onclick = event => {
    event.stopPropagation();
    previewItem(item, true);
  };
  thumb.appendChild(button);
  card.onpointerenter = event => {
    if (event.pointerType !== "mouse" || state.sheetOpen) return;
    stopHoverPreview();
    hoverTimer = setTimeout(() => {
      if (!card.isConnected || !card.matches(":hover") || document.hidden || state.sheetOpen) return;
      const video = document.createElement("video");
      hoverVideo = video;
      video.className = "rec-preview";
      video.muted = true;
      video.playsInline = true;
      video.disablePictureInPicture = true;
      const finish = () => {
        if (hoverVideo === video) stopHoverPreview();
      };
      video.onplaying = () => video.classList.add("visible");
      video.onerror = video.onended = finish;
      video.ontimeupdate = () => {
        if (video.currentTime >= 10) finish();
      };
      thumb.insertBefore(video, thumb.querySelector(".rec-priority-badge, .rec-dur"));
      video.src = `/api/video_stream/${previewId(item)}?qn=16`;
      video.play().catch(finish);
    }, 600);
  };
  card.onpointerleave = stopHoverPreview;
  card.onpointerdown = stopHoverPreview;
}

window.addEventListener("blur", stopHoverPreview);
window.addEventListener("pagehide", stopHoverPreview);
document.addEventListener("visibilitychange", stopHoverPreview);
$("stageScroll").addEventListener("scroll", stopHoverPreview, {passive: true});

function appendCards(grid, items) {
  items.forEach((item) => {
    const card = document.createElement("div");
    card.className = "rec-card";
    const imgSrc = item.cover ? `/api/img_proxy?url=${encodeURIComponent(item.cover)}` : "";
    card.innerHTML = `
      <div class="rec-thumb-wrap">
        ${imgSrc ? `<img src="${imgSrc}" loading="lazy" alt="" />` : ""}
        ${item.isPriority ? `<span class="rec-priority-badge">★ 优先 UP</span>` : ""}
        <span class="rec-dur">${fmtTime(item.duration)}</span>
        <button class="rec-add-btn rec-origin-btn" title="在 B 站打开原视频">↗</button>
        <button class="rec-add-btn rec-import-btn" title="加入曲库，多分 P 自动建歌单；Shift + 点击可选曲">
          <svg viewBox="0 0 16 16" fill="none"><path d="M8 3.2v9.6M3.2 8h9.6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>
        </button>
        <div class="rec-play-btn" title="试听，不加入曲库">
          <svg viewBox="0 0 20 20" fill="currentColor"><path d="M6.4 4.3a1 1 0 0 1 1.5-.86l8.5 5.2a1 1 0 0 1 0 1.72l-8.5 5.2a1 1 0 0 1-1.5-.86V4.3Z"/></svg>
        </div>
      </div>
      <div class="rec-body">
        <div class="rec-title">${escapeHtml(item.title)}</div>
        <div class="rec-foot">
          <span>${escapeHtml(item.artist)}</span>
          <span>${fmtViews(item.views)}</span>
        </div>
      </div>
    `;
    if (state.view === "bili_search" && /^BV[a-zA-Z0-9]{10}$/.test(item.bvid)) bindSearchVideo(card, item);
    card.querySelector(".rec-origin-btn").onclick = (e) => {
      e.stopPropagation();
      openInUserBrowser(`https://www.bilibili.com/video/${encodeURIComponent(item.bvid)}`);
    };
    card.querySelector(".rec-import-btn").onclick = async (e) => {
      e.stopPropagation();
      const button = e.currentTarget;
      button.disabled = true;
      try {
        await importRecommendItem(item, false, e.shiftKey);
      } finally {
        button.disabled = false;
      }
    };
    card.onclick = async () => {
      previewItem(item);
    };
    grid.appendChild(card);
  });
}

let searchRequest = 0;
function renderSearchStatus() {
  const count = state.searchRemoteItems.length;
  const order = document.querySelector(".seg-btn[data-searchorder].active")?.textContent || "综合排序";
  $("heroSub").textContent = `精选 UP 与全站音乐 · ${order} · 已加载 ${count} 首`;
  const more = $("searchMore");
  more.hidden = !state.searchError && !state.searchHasMore;
  more.disabled = state.searchLoading;
  more.textContent = state.searchLoading ? "加载中…" : state.searchError ? "重试" : "加载更多";
  $("searchStatus").textContent = state.searchError || (state.searchLoading || state.searchHasMore
    ? "" : count ? "已显示全部结果" : "没有找到相关音乐，换个关键词试试");
}

function enterSearch(view, q) {
  if (state.view !== "local_search" && state.view !== "bili_search") state.searchOrigin = state.view;
  state.view = view;
  state.search = q;
  $("searchHistory").hidden = true;
  $("clearSearch").hidden = false;
  $("stageScroll").scrollTop = 0;
}

function cancelSearchRequest() {
  searchRequest++;
  state.searchLoading = false;
}

function searchBilibiliMusic(q, order = state.searchRemoteOrder) {
  enterSearch("bili_search", q);
  $("quickInput").value = q;
  rememberSearch(q, "bili");
  state.searchQueryRemote = q;
  state.searchRemoteOrder = order;
  state.searchRemoteItems = [];
  state.searchPage = 0;
  state.searchHasMore = false;
  state.sheetOpen = false;
  document.querySelectorAll(".seg-btn[data-searchorder]").forEach((b) => {
    b.classList.toggle("active", b.dataset.searchorder === order);
  });
  return fetchSearchPage();
}

async function fetchSearchPage() {
  const request = ++searchRequest;
  const page = state.searchPage + 1;
  const params = new URLSearchParams({q: state.searchQueryRemote, page, order: state.searchRemoteOrder});
  state.searchLoading = true;
  state.searchError = "";
  if (page === 1) renderAll();
  else renderSearchStatus();
  try {
    const data = await api(`/api/search?${params}`);
    if (request !== searchRequest) return;
    if (!Array.isArray(data.items)) throw new Error("搜索结果格式异常");
    const seen = new Set(state.searchRemoteItems.map(item => item.bvid));
    const added = data.items.filter(item => {
      if (item.bvid && seen.has(item.bvid)) return false;
      seen.add(item.bvid);
      return true;
    });
    state.searchRemoteItems.push(...added);
    if (data.warning) state.searchError = `本页仅显示精选 UP。${data.warning}`;
    else state.searchPage = page;
    state.searchHasMore = data.hasMore ?? (added.length > 0);
    if (page > 1) appendCards($("recommendGrid"), added);
  } catch (err) {
    if (request === searchRequest) state.searchError = err.message;
  } finally {
    if (request === searchRequest) {
      state.searchLoading = false;
      if (page === 1) renderStage();
      else renderSearchStatus();
    }
  }
}

async function fetchRecommendations(nextPage = false) {
  if (nextPage) state.recPage += 1;
  state.recLoading = true;
  if (state.view === "recommend" && !state.recItems.length) renderStage();
  try {
    const q = new URLSearchParams({
      mode: state.recMode,
      page: String(state.recPage),
      mid: String(state.recUpMid),
      order: state.recUpOrder,
    });
    const data = await api(`/api/recommend?${q.toString()}`);
    state.recItems = data.items || [];
  } catch (err) {
    showToast(err.message);
  } finally {
    state.recLoading = false;
    if (state.view === "recommend") renderStage();
  }
}

function renderUpPills() {
  const ups = state.settings.priorityUps || [];
  const box = $("upPills");
  box.innerHTML = "";
  const allBtn = document.createElement("button");
  allBtn.className = `up-pill${state.recUpMid === "all" ? " active" : ""}`;
  allBtn.textContent = `全部聚合 (${ups.length})`;
  allBtn.onclick = () => {
    state.recUpMid = "all";
    state.recPage = 1;
    state.recItems = [];
    fetchRecommendations(false);
  };
  box.appendChild(allBtn);

  ups.forEach((u) => {
    const btn = document.createElement("button");
    btn.className = `up-pill${String(state.recUpMid) === String(u.mid) ? " active" : ""}`;
    btn.innerHTML = `<span>${escapeHtml(u.name || u.mid)}</span><span class="up-del" title="移出聚合">×</span>`;
    btn.onclick = async (e) => {
      if (e.target.closest(".up-del")) {
        e.stopPropagation();
        const res = await api(`/api/ups/${u.mid}`, { method: "DELETE" });
        state.settings.priorityUps = res.priorityUps || [];
        if (String(state.recUpMid) === String(u.mid)) state.recUpMid = "all";
        state.recPage = 1;
        state.recItems = [];
        fetchRecommendations(false);
        return;
      }
      state.recUpMid = String(u.mid);
      state.recPage = 1;
      state.recItems = [];
      fetchRecommendations(false);
    };
    box.appendChild(btn);
  });
}

function getLibraryTrack(tid) {
  return state.tracks.find(track => track.id === tid);
}

function currentTrack() {
  const queued = state.queue[state.currentIndex];
  return getLibraryTrack(state.currentTrackId) ||
    (queued?.preview && queued.id === state.currentTrackId ? queued : null);
}

function previewItem(item, watchMv = false) {
  if (!/^BV[a-zA-Z0-9]{10}$/.test(item.bvid)) return showToast("缺少有效的 BV 号");
  stopHoverPreview();
  const existing = state.tracks.find(track => !track.isChapter && track.bvid === item.bvid &&
    (item.cid ? track.cid === item.cid : (track.page || 1) === 1));
  const track = existing || {
    ...item, id: previewId(item), preview: true, source: "bilibili",
    coverProxy: item.cover ? `/api/img_proxy?url=${encodeURIComponent(item.cover)}` : "",
  };
  state.sheetTab = "lyrics";
  if (watchMv) {
    state.mvMode = state.sheetOpen = true;
    state.mvTheater = false;
    if (state.currentTrackId === track.id) {
      renderSheet();
      if (audio.paused) togglePlayPause();
      return;
    }
  }
  playTrackFromList([track], 0);
}

async function importRecommendItem(item, favorite = false, selectParts = false) {
  try {
    const batch = favorite ? null : await resolveVideo(item.bvid);
    if (batch?.isMultiPart) {
      if (selectParts) return openImportModal(item.bvid, batch, false);
      const existing = state.playlists.find(playlist => {
        if (playlist.trackIds.length !== batch.items.length) return false;
        const tracks = getPlaylistTracks(playlist);
        return batch.items.every((part, index) => {
          const track = tracks[index];
          return track && !track.isChapter && track.bvid === part.bvid && track.cid === part.cid;
        });
      });
      if (existing) {
        switchView(existing.id);
        return showToast(`该合集已在歌单「${existing.name}」中`);
      }
    }
    const data = await api("/api/tracks/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: batch ? batch.items : [item],
        newPlaylistName: batch?.isMultiPart ? batch.title : null,
      }),
    });
    const added = data.added[0];
    await loadLibrary();
    const preview = currentTrack();
    if (preview?.preview && preview.bvid === added.bvid &&
        (preview.cid ? preview.cid === added.cid : (added.page || 1) === 1)) {
      state.queue[state.currentIndex] = added;
      state.originalQueue[state.originalQueue.indexOf(preview)] = added;
      state.currentTrackId = added.id;
      loadTrackLyrics(added.id);
      fetchCurrentTrackQualities(added.id);
      renderAll();
    }
    if (favorite && !added.favorite && !await toggleFavorite(added.id)) return;
    if (data.playlist) {
      switchView(data.playlist.id);
      return showToast(`已创建歌单，按分 P 顺序导入 ${data.added.length} 首`);
    }
    showToast(`已加入曲库：${added.title}`);
  } catch (err) {
    showToast(err.message);
  }
}

async function openInUserBrowser(url) {
  if (!url) return;
  if (!/^https?:\/\//i.test(url)) return showToast("无效的原视频链接");
  if (!/^https?:\/\/(?:[a-z0-9-]+\.)*(?:bilibili\.com|b23\.tv)(?:[/?#]|$)/i.test(url)) {
    return window.open(url, "_blank", "noopener,noreferrer");
  }
  try {
    await api("/api/open_external", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
  } catch (_) {
    showToast("无法打开原视频链接");
  }
}

$("openOriginLink").onclick = () => openInUserBrowser($("openOriginLink").dataset.url);
function switchView(view) {
  if (state.view === "local_search" || state.view === "bili_search") {
    cancelSearchRequest();
    $("stageScroll").scrollTop = 0;
  }
  state.search = "";
  $("quickInput").value = "";
  $("clearSearch").hidden = true;
  $("searchHistory").hidden = true;
  state.view = view;
  state.sheetOpen = false;
  if (view === "recommend" && !state.recItems.length) {
    fetchRecommendations(false);
  }
  renderAll();
}

// ===================== Bit-Perfect Playback Engine =====================

function shuffleQueue(items, firstIndex = -1, previousId = null) {
  const queue = items.slice();
  if (firstIndex < 0 && previousId) {
    const eligible = queue.map((track, index) => track.id !== previousId ? index : -1).filter(index => index >= 0);
    if (eligible.length) firstIndex = eligible[Math.floor(Math.random() * eligible.length)];
  }
  const first = firstIndex >= 0 ? queue.splice(firstIndex, 1)[0] : null;
  for (let end = queue.length - 1; end > 0; end--) {
    const pick = Math.floor(Math.random() * (end + 1));
    [queue[end], queue[pick]] = [queue[pick], queue[end]];
  }
  if (first) queue.unshift(first);
  return queue;
}

function playbackMode() {
  return collectionMode ? "once" : state.settings.playMode;
}

function changeQueueMode(mode) {
  const previous = playbackMode();
  collectionMode = false;
  if (!state.queue.length || mode === previous) return;
  const active = state.queue[state.currentIndex];
  if (mode === "shuffle") {
    state.queue = shuffleQueue(state.originalQueue, state.originalQueue.indexOf(active));
  } else if (previous === "shuffle") {
    state.queue = state.originalQueue.slice();
  }
  state.currentIndex = state.queue.indexOf(active);
  renderSheet();
}

function moveQueueItem(from, to) {
  if (!state.queue[from] || !state.queue[to]) return;
  const active = state.queue[state.currentIndex];
  const [moved] = state.queue.splice(from, 1);
  state.queue.splice(to, 0, moved);
  state.currentIndex = state.queue.indexOf(active);
  if (playbackMode() !== "shuffle") state.originalQueue = state.queue.slice();
  saveQueue();
  renderSheet();
}

function appendQueue(tracks, next = false) {
  const entries = tracks.map(track => ({ ...track }));
  const active = state.queue[state.currentIndex];
  state.originalQueue.splice(next ? state.originalQueue.indexOf(active) + 1 : state.originalQueue.length, 0, ...entries);
  state.queue.splice(next ? state.currentIndex + 1 : state.queue.length, 0, ...entries);
  saveQueue();
  renderSheet();
}

function playTrackFromList(list, idx, ordered = false) {
  if (!list.length) return;
  if (list[idx]?.preview) saveQueue();
  if (state.view === "local_search") rememberSearch(state.search, "local");
  collectionMode = ordered;
  updatePlayModeUI();
  state.originalQueue = list.map(track => ({ ...track }));
  const shuffle = playbackMode() === "shuffle";
  state.queue = shuffle ? shuffleQueue(state.originalQueue, idx) : state.originalQueue.slice();
  playQueueIndex(shuffle ? 0 : idx);
}

function playImportedTracks(added) {
  if (!added.length) return;
  const visible = getVisibleTracks();
  const idx = visible.findIndex((t) => t.id === added[0].id);
  if (idx >= 0) return playTrackFromList(visible, idx);
  const ids = new Set(added.map((t) => t.id));
  playTrackFromList([...added, ...visible.filter((t) => !ids.has(t.id))], 0);
}

function removeFromQueue(tid) {
  const deleted = state.tracks.find(track => track.id === tid);
  if (deleted) {
    const key = trackGroups.get(tid) || `long:${tid}`;
    if (readPreference(key)?.id === tid) writePreference(key, null);
  }
  state.originalQueue = state.originalQueue.filter(track => track.id !== tid);
  const before = state.queue.slice(0, state.currentIndex).filter((t) => t.id !== tid).length;
  state.queue = state.queue.filter((t) => t.id !== tid);
  if (state.currentTrackId !== tid) {
    if (state.currentIndex >= 0) state.currentIndex = before;
    saveQueue();
    return;
  }
  const playing = !audio.paused;
  clearCurrentTrack();
  state.currentIndex = before - 1;
  if (playing && state.queue.length) playQueueIndex(before);
}

function clearCurrentTrack() {
  cancelRecovery();
  restoredQueue = false;
  resumePosition = 0;
  writePreference("queue", null);
  state.currentTrackId = null;
  state.currentIndex = -1;
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
  stopMvVideoStream();
  state.isPlaying = state.isLoading = false;
  $("curTimeText").textContent = $("durTimeText").textContent = "0:00";
  $("progressFill").style.width = $("progressThumb").style.left = "0%";
  state.lyrics = [];
  $("lyricsScroll").innerHTML = "";
  if ("mediaSession" in navigator) navigator.mediaSession.metadata = null;
}

function streamUrl(tid) {
  const qn = Number(state.settings.preferredQn || 0);
  const hr = state.settings.enableHiRes !== false ? 1 : 0;
  return `/api/stream/${tid}?qn=${qn}&hires=${hr}${aacFallback ? "&aac=1" : ""}${navigator.onLine === false ? "&offline=1" : ""}`;
}

let consecutiveFailures = 0;
async function playQueueIndex(idx, skipping = false) {
  if (!state.queue.length) return;
  saveBookmark(true);
  finishedTrackId = null;
  if (!skipping) consecutiveFailures = 0;
  if (idx < 0) idx = state.queue.length - 1;
  if (idx >= state.queue.length) idx = 0;

  state.currentIndex = idx;
  const track = state.queue[idx];
  const resumeAt = restoredQueue && track.id === state.currentTrackId ? resumePosition : bookmarkFor(track);
  state.currentTrackId = track.id;
  restoredQueue = false;
  aacFallback = false;
  cancelRecovery();
  recoveryAttempts = lastPosition = 0;
  resumePosition = resumeAt;
  lastProgressAt = performance.now();
  state.isLoading = true;
  renderAll();

  if (state.settings.visualizer || (state.settings.volumeNorm && state.settings.volumeNorm !== "off")) {
    syncAudioProcessing();
  }
  audio.src = streamUrl(track.id);
  audio.load();
  saveQueue();
  fetchCurrentTrackQualities(track.id);
  loadTrackLyrics(track.id);
  updateSystemMediaSession(track);

  try {
    await audio.play();
    if (track.id !== state.currentTrackId) return;
    state.isPlaying = true;
    state.isLoading = false;
    if (track.trimStart > 0 && audio.currentTime < track.trimStart) {
      audio.currentTime = track.trimStart;
    }
    renderAll();
    if (!track.preview) setTimeout(refreshLibraryMeta, 3500);
  } catch (err) {
    if (err.name === "AbortError" || track.id !== state.currentTrackId) return;
    if (audio.error || recoveryTimer !== null) return;
    state.isLoading = false;
    state.isPlaying = false;
    renderAll();
    showToast(`播放失败：${err.message || "音频流暂不可用"}`);
  }
}

async function refreshLibraryMeta() {
  try {
    const data = await api("/api/library");
    const map = new Map(state.tracks.map((t) => [t.id, t]));
    (data.tracks || []).forEach((nt) => {
      const cur = map.get(nt.id);
      if (cur) {
        cur.cached = nt.cached;
        if (nt.quality) cur.quality = nt.quality;
      }
    });
    if (data.cache) state.cache = data.cache;
    renderAll();
  } catch (_) {}
}

function togglePlayPause() {
  if (restoredQueue) return playQueueIndex(state.currentIndex);
  if (!state.currentTrackId) {
    if (state.queue.length) return playQueueIndex(state.currentIndex + 1);
    const list = getVisibleTracks();
    if (list.length) playTrackFromList(list, 0);
    return;
  }
  if (state.settings.visualizer || (state.settings.volumeNorm && state.settings.volumeNorm !== "off")) {
    syncAudioProcessing();
  }
  if (recoveryTimer !== null) {
    cancelRecovery();
    state.isLoading = state.isPlaying = false;
    renderDock();
  } else if (audio.error || recoveryAttempts >= 2 && audio.paused) {
    recoveryAttempts = 0;
    hotReloadCurrentStream(true);
  } else if (audio.paused) audio.play().catch(() => {});
  else audio.pause();
}

function playNext(manual = false) {
  if (!state.queue.length) return;
  if (!manual && playbackMode() === "single") {
    finishedTrackId = null;
    const track = currentTrack();
    audio.currentTime = track?.trimStart || 0;
    audio.play().catch(() => {});
    return;
  }
  if (playbackMode() === "shuffle" && state.currentIndex === state.queue.length - 1) {
    state.queue = shuffleQueue(state.originalQueue, -1, state.currentTrackId);
    return playQueueIndex(0);
  }
  playQueueIndex(state.currentIndex + 1);
}

function playPrev() {
  if (!state.queue.length) return;
  const track = currentTrack();
  const start = track?.trimStart || 0;
  if (audio.currentTime - start > 4) {
    audio.currentTime = start;
    return;
  }
  playQueueIndex(state.currentIndex - 1);
}

// The media element and MV use absolute times. A chapter's controls start at zero.
function playbackWindow() {
  const track = currentTrack();
  const start = track?.isChapter ? track.trimStart || 0 : 0;
  if (restoredQueue) {
    return { start, duration: track.duration || 0, position: Math.max(0, resumePosition - start) };
  }
  const end = track?.isChapter && track.trimEnd > start ? track.trimEnd : audio.duration;
  const duration = Math.max(0, Math.min(end, audio.duration) - start) || 0;
  const position = Math.min(duration, Math.max(0, audio.currentTime - start));
  return { start, duration, position };
}

function seekWithinTrack(seconds) {
  const { start, duration } = playbackWindow();
  if (!duration) return;
  const target = start + Math.min(duration, Math.max(0, seconds));
  if (restoredQueue) {
    resumePosition = target;
    renderProgress();
  } else audio.currentTime = target;
}

function updateTrimProgressMarkers() {
  const track = currentTrack();
  const dur = audio.duration || track?.duration || 0;
  if (!track || !dur || track.isChapter) {
    $("progressTrimLeft").style.width = "0%";
    $("progressTrimRight").style.width = "0%";
    return;
  }
  const l = Math.min(95, Math.max(0, ((track.trimStart || 0) / dur) * 100));
  const r = track.trimEnd > 0 && track.trimEnd < dur
    ? Math.min(95, Math.max(0, ((dur - track.trimEnd) / dur) * 100))
    : 0;
  $("progressTrimLeft").style.width = `${l}%`;
  $("progressTrimRight").style.width = `${r}%`;
}

audio.addEventListener("play", () => {
  if (watchdog === null) watchdog = setInterval(checkPlayback, 1000);
  finishedTrackId = null;
  lastProgressAt = performance.now();
  state.isPlaying = true;
  state.isLoading = false;
  if (state.mvMode && state.sheetOpen && mvVideo.src) {
    if (Math.abs((mvVideo.currentTime || 0) - (audio.currentTime || 0)) > 0.25) {
      mvVideo.currentTime = audio.currentTime || 0;
    }
    mvVideo.play().catch(() => {});
  }
  renderAll();
});
audio.addEventListener("pause", () => {
  clearInterval(watchdog);
  watchdog = null;
  saveSession();
  state.isLoading = recoveryTimer !== null;
  state.isPlaying = false;
  if (!mvVideo.paused) mvVideo.pause();
  renderAll();
});
audio.addEventListener("seeked", () => {
  saveSession();
  if (state.mvMode && state.sheetOpen && mvVideo.src && mvVideo.readyState >= 1) {
    mvVideo.currentTime = audio.currentTime || 0;
  }
});
function playbackFailed(message) {
  cancelRecovery();
  state.isPlaying = state.isLoading = false;
  syncAnimations();
  const atEnd = playbackMode() === "once" && state.currentIndex === state.queue.length - 1;
  if (state.settings.autoSkip && !atEnd && ++consecutiveFailures < Math.min(3, state.queue.length)) {
    showToast("播放失败，稍后跳到下一首");
    recoveryTimer = setTimeout(() => playQueueIndex(state.currentIndex + 1, true), 1500);
  } else {
    showToast(message);
  }
  renderDock();
}

function recoverPlayback() {
  if (recoveryAttempts >= 2) {
    audio.pause();
    return playbackFailed("播放中断，请检查网络后点击播放重试");
  }
  recoveryAttempts++;
  hotReloadCurrentStream(true);
}

// A stalled download can still have buffered audio. Only reload if playback stops advancing.
let watchdog = null;
function checkPlayback() {
  if (!state.currentTrackId || audio.paused || audio.ended || audio.error || isDraggingProgress) return;
  const now = performance.now();
  if (audio.currentTime !== lastPosition && !resumePosition) {
    if (audio.currentTime > lastPosition && !audio.seeking) recoveryAttempts = consecutiveFailures = 0;
    lastPosition = audio.currentTime;
    lastProgressAt = now;
  } else if (now - lastProgressAt >= 15000) {
    recoverPlayback();
  }
}

audio.addEventListener("error", () => {
  if (!audio.error || !state.currentTrackId) return;
  // Edge can set paused before dispatching a network error. A failed reload
  // may then report SRC_NOT_SUPPORTED when the proxy returns HTTP 502.
  const networkError = audio.error.code === MediaError.MEDIA_ERR_NETWORK;
  const failedReload = recoveryAttempts > 0 && audio.error.code === MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED;
  const codecError = [MediaError.MEDIA_ERR_DECODE, MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED].includes(audio.error.code);
  if (codecError && !failedReload && !aacFallback && currentTrack()?.source === "bilibili" && navigator.onLine) {
    aacFallback = true;
    hotReloadCurrentStream(true);
    fetchCurrentTrackQualities(state.currentTrackId);
    showToast("音轨无法播放，正在尝试 AAC 兼容音轨");
    return;
  }
  if ((networkError && state.isPlaying) || failedReload) {
    if (recoveryAttempts >= 2) return recoverPlayback();
    resumePosition = resumePosition || audio.currentTime;
    state.isLoading = true;
    renderDock();
    cancelRecovery();
    recoveryTimer = setTimeout(recoverPlayback, recoveryAttempts ? 7000 : 2000);
  } else {
    playbackFailed("音频加载失败，点击播放重试");
  }
});
audio.addEventListener("waiting", () => { state.isLoading = !audio.paused; renderDock(); });
audio.addEventListener("playing", () => { state.isLoading = false; state.isPlaying = true; syncAnimations(); renderDock(); });
audio.addEventListener("loadedmetadata", () => {
  const track = currentTrack();
  const { duration } = playbackWindow();
  $("durTimeText").textContent = fmtTime(duration);
  const preserveDuration = track?.source === "bilibili" && (duration < track.duration || track.quality?.startsWith("试看"));
  if (track && !track.preview && !preserveDuration && duration > 0 && Number.isFinite(duration) && (!track.duration || Math.abs(track.duration - duration) > 2)) {
    track.duration = Math.round(duration);
    api(`/api/tracks/${track.id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ duration: track.duration }),
    }).catch(() => {});
  }
  const start = Math.max(track?.trimStart || 0, resumePosition);
  resumePosition = 0;
  if (start > audio.currentTime && start < (audio.duration || Infinity)) audio.currentTime = start;
  lastPosition = audio.currentTime;
  lastProgressAt = performance.now();
  updateTrimProgressMarkers();
});

let isDraggingProgress = false;
function renderProgress() {
  const { position, duration } = playbackWindow();
  const pct = duration ? (position / duration) * 100 : 0;
  $("progressFill").style.width = `${pct}%`;
  $("progressThumb").style.left = `${pct}%`;
  $("curTimeText").textContent = fmtTime(position);
}

audio.addEventListener("timeupdate", () => {
  if (!audio.duration) return;
  const track = currentTrack();
  if (track && track.trimEnd < audio.duration && track.trimEnd > (track.trimStart || 0) + 2) {
    if (audio.currentTime >= track.trimEnd) { finishTrack(); return; }
  }
  saveBookmark();
  if (performance.now() - lastQueueSave >= 5000) saveQueue();
  if (!isDraggingProgress) renderProgress();
  syncLyricsProgress(audio.currentTime);
  updateMediaSessionPosition();
  if (state.mvMode && state.sheetOpen && mvVideo.readyState >= 2 && !audio.paused) {
    if (mvVideo.paused) mvVideo.play().catch(() => {});
    const drift = Math.abs(mvVideo.currentTime - audio.currentTime);
    if (drift > 0.35) mvVideo.currentTime = audio.currentTime;
  }
});
audio.addEventListener("ended", finishTrack);

document.addEventListener("error", event => {
  const img = event.target;
  if (!(img instanceof HTMLImageElement) || !img.getAttribute("src")) return;
  const url = new URL(img.src);
  if (url.origin !== location.origin || !/^\/api\/(cover\/|img_proxy$)/.test(url.pathname)) return;
  if (url.searchParams.has("retry")) {
    img.src = "/icon.png";
    return;
  }
  const original = img.src;
  url.searchParams.set("retry", "1");
  setTimeout(() => {
    if (img.isConnected && img.src === original) img.src = url.href;
  }, 600);
}, true);

$("dockCoverImg").addEventListener("load", () => updateAmbientFromImage($("dockCoverImg")));
$("npCover").addEventListener("load", () => updateAmbientFromImage($("npCover")));

// Progress Bar Dragging
const progressTrack = $("progressTrack");
function seekByClientX(clientX, apply = true) {
  const rect = progressTrack.getBoundingClientRect();
  const ratio = Math.min(1, Math.max(0, (clientX - rect.left) / rect.width));
  const { duration: dur } = playbackWindow();
  const target = ratio * dur;
  $("progressTooltip").style.left = `${ratio * 100}%`;
  $("progressTooltip").textContent = fmtTime(target);
  if (apply && dur) {
    $("progressFill").style.width = `${ratio * 100}%`;
    $("progressThumb").style.left = `${ratio * 100}%`;
    $("curTimeText").textContent = fmtTime(target);
    seekWithinTrack(target);
  }
}
progressTrack.addEventListener("mousemove", (e) => seekByClientX(e.clientX, isDraggingProgress));
progressTrack.addEventListener("mousedown", (e) => {
  isDraggingProgress = true;
  progressTrack.classList.add("dragging");
  seekByClientX(e.clientX, true);
});
window.addEventListener("mousemove", (e) => { if (isDraggingProgress) seekByClientX(e.clientX, true); });
window.addEventListener("mouseup", () => {
  if (isDraggingProgress) {
    isDraggingProgress = false;
    progressTrack.classList.remove("dragging");
  }
});

// ===================== Inline MV Master-Slave Sync Engine =====================

function stopMvVideoStream() {
  mvVideo.onloadedmetadata = null;
  if (mvVideo.dataset.tid || mvVideo.getAttribute("src")) {
    mvVideo.pause();
    mvVideo.removeAttribute("src");
    mvVideo.dataset.tid = "";
    mvVideo.dataset.qn = "";
    mvVideo.load();
  }
}

function ensureMvVideoSynced(track) {
  if (!track || track.source !== "bilibili" || !state.mvMode || !state.sheetOpen) return;
  const qn = Number(state.settings.preferredQn || 0);
  if (mvVideo.dataset.tid !== track.id || mvVideo.dataset.qn !== String(qn)) {
    mvVideo.dataset.tid = track.id;
    mvVideo.dataset.qn = String(qn);
    mvVideo.muted = true;
    mvVideo.src = `/api/video_stream/${track.id}?qn=${qn}`;
    mvVideo.load();
    mvVideo.onloadedmetadata = () => {
      mvVideo.onloadedmetadata = null;
      if (!state.sheetOpen || !state.mvMode || state.currentTrackId !== track.id) return;
      if (audio.currentTime > 0 && audio.currentTime < (mvVideo.duration || 99999)) {
        mvVideo.currentTime = audio.currentTime;
      }
      if (!audio.paused) mvVideo.play().catch(() => {});
    };
  } else if (!audio.paused && mvVideo.paused && mvVideo.readyState >= 2) {
    if (Math.abs(mvVideo.currentTime - audio.currentTime) > 0.3) {
      mvVideo.currentTime = audio.currentTime;
    }
    mvVideo.play().catch(() => {});
  }
}

mvVideo.addEventListener("error", () => {
  if (!mvVideo.error || !mvVideo.getAttribute("src") || mvVideo.dataset.tid !== state.currentTrackId) return;
  state.mvMode = state.mvTheater = false;
  renderSheet();
  showToast("MV 加载失败，已切回封面。可点击「播放 MV」重试");
});

$("toggleMvBtn").onclick = () => {
  const track = currentTrack();
  if (!state.mvMode && track && track.source !== "bilibili") {
    return showToast("本地音频暂无配套 MV");
  }
  state.mvMode = !state.mvMode;
  if (!state.mvMode) {
    state.mvTheater = false;
    stopMvVideoStream();
  }
  renderSheet();
  showToast(state.mvMode ? "已开启内置 MV 同步播放" : "已切回封面模式");
};

$("mvExpandBtn").onclick = (e) => {
  e.stopPropagation();
  state.mvTheater = !state.mvTheater;
  renderSheet();
};
mvVideo.ondblclick = () => {
  if (state.mvMode) {
    state.mvTheater = !state.mvTheater;
    renderSheet();
  }
};

// ===================== Synced Lyrics & System MediaSession =====================

let lyricRequest = 0;
let candidateRequest = 0;
let followTimer = 0;
let wordFrame = 0;
const lyricFollowButton = $("lyricFollowBtn");

async function loadTrackLyrics(tid, customQ = "") {
  if (!tid) return;
  const request = ++lyricRequest;
  candidateRequest++;
  $("lyricPasteInput").value = "";
  if ($("lyricSearchBar")) $("lyricSearchBar").style.display = "none";
  if ($("lyricPasteBar")) $("lyricPasteBar").style.display = "none";
  state.lyrics = [];
  state.activeLyricIdx = -1;
  state.lyricSource = "";
  const tr = state.tracks.find((t) => t.id === tid);
  state.lyricOffset = Number(tr?.lyricOffset || 0);
  if (tid.startsWith("preview_")) return renderLyricsDOM("试听中，加入曲库后可查看歌词");
  renderLyricsDOM("正在匹配滚动歌词…");

  try {
    const url = customQ
      ? `/api/tracks/${tid}/lyrics?q=${encodeURIComponent(customQ)}`
      : `/api/tracks/${tid}/lyrics`;
    const res = await api(url);
    if (state.currentTrackId !== tid || request !== lyricRequest) return;
    state.lyrics = res.lines || [];
    state.lyricSource = res.source || "";
    state.lyricOffset = Number(currentTrack()?.lyricOffset ?? res.offset ?? 0);
    renderLyricsDOM(state.lyrics.length ? "" : "暂未找到现成歌词（原创/纯音/冷门翻唱可点下方工具一键补齐）");
    syncLyricsProgress(audio.currentTime || 0, true);
  } catch (_) {
    if (state.currentTrackId === tid && request === lyricRequest) renderLyricsDOM("暂未匹配到时间轴歌词");
  }
}

function renderLyricsDOM(emptyMsg = "") {
  const box = $("lyricsScroll");
  clearTimeout(followTimer);
  followTimer = 0;
  if (lyricFollowButton) lyricFollowButton.hidden = true;
  box.scrollTop = 0;
  const srcEl = $("lyricsSource");
  $("lyricOffsetVal").textContent = `${state.lyricOffset >= 0 ? "+" : ""}${state.lyricOffset.toFixed(1)}s`;

  if (!state.lyrics.length) {
    const tr = state.tracks.find((t) => t.id === state.currentTrackId);
    const showActions = !emptyMsg.startsWith("正在");
    box.innerHTML = `
      <div class="lyrics-empty">
        <div>${escapeHtml(emptyMsg || "暂无歌词")}</div>
        ${showActions && tr ? `
          <div class="lyrics-empty-actions">
            <button class="tiny-pill-btn" id="emptyAiTranscribeBtn">✨ 本地 AI 听写歌词</button>
            <button class="tiny-pill-btn" id="emptyPasteLyricBtn">📋 粘贴 / 导入歌词</button>
            <button class="tiny-pill-btn" id="emptySearchLyricBtn">🔍 换词搜原曲</button>
            ${state.mvMode ? `<button class="tiny-pill-btn" id="emptyTheaterMvBtn">🎬 切大屏纯享 MV</button>` : ""}
          </div>
        ` : ""}
      </div>
    `;
    srcEl.textContent = "";
    if (showActions && tr) {
      const aiBtn = $("emptyAiTranscribeBtn");
      const pasteBtn = $("emptyPasteLyricBtn");
      const searchBtn = $("emptySearchLyricBtn");
      const theaterBtn = $("emptyTheaterMvBtn");
      if (aiBtn) aiBtn.onclick = () => transcribeTrackLyrics(tr.id);
      if (pasteBtn) pasteBtn.onclick = () => $("lyricPasteToggleBtn").click();
      if (searchBtn) searchBtn.onclick = () => $("lyricSearchToggleBtn").click();
      if (theaterBtn) theaterBtn.onclick = () => { state.mvTheater = true; renderSheet(); };
    }
    return;
  }

  box.innerHTML = "";
  state.lyrics.forEach((line, idx) => {
    const div = document.createElement("div");
    div.className = "lyric-line";
    div.dataset.idx = idx;
    div.title = "点击跳到这一句";
    const main = line.words?.length
      ? line.words.map(word => `<span class="lyric-word">${escapeHtml(word.text)}</span>`).join("")
      : escapeHtml(line.text);
    div.innerHTML = `
      <div class="lyric-main">${main}</div>
      ${line.trans ? `<div class="lyric-trans">${escapeHtml(line.trans)}</div>` : ""}
      <span class="lyric-line-ts">${fmtTime(Math.max(0, line.time))}</span>
    `;
    div.onclick = () => {
      if (audio.duration) {
        const { duration } = playbackWindow();
        seekWithinTrack(Math.min(line.time - state.lyricOffset, duration - 0.05));
        resumeLyricFollow();
        if (audio.paused) togglePlayPause();
      }
    };
    box.appendChild(div);
  });
  srcEl.textContent = state.lyricSource ? `词源：${state.lyricSource}` : "";
}

async function searchLyricCandidates(tid, q = "") {
  const request = ++candidateRequest;
  const list = $("lyricCandidates");
  if (!tid || !list) return;
  list.innerHTML = `<div class="lyric-paste-hint">正在同时搜索网易云 / LRCLIB / B站字幕…</div>`;
  try {
    const url = q
      ? `/api/tracks/${tid}/lyrics/search?q=${encodeURIComponent(q)}`
      : `/api/tracks/${tid}/lyrics/search`;
    const res = await api(url);
    if (state.currentTrackId !== tid || request !== candidateRequest) return;
    const cands = res.candidates || [];
    if (!cands.length) {
      list.innerHTML = `<div class="lyric-paste-hint">没有搜到匹配歌词，试试换个关键词或点右上角「自贴」</div>`;
      return;
    }
    list.innerHTML = "";
    cands.forEach((c) => {
      const item = document.createElement("div");
      item.className = "lyric-cand-item";
      item.title = "仅切换右侧歌词版本，不影响当前视频/音频播放";
      item.innerHTML = `
        <div class="lyric-cand-main">
          <div class="lyric-cand-title">${escapeHtml(c.title || c.source)} · ${escapeHtml(c.artist || "")}</div>
          <div class="lyric-cand-sub">${escapeHtml(({netease:"网易云", lrclib:"LRCLIB"})[c.provider] || c.source)} · ${c.duration ? fmtTime(c.duration) + " · " : ""}${escapeHtml(c.preview || "")}</div>
        </div>
        <span class="lyric-cand-tag">${c.hasTrans ? "双语 " : ""}${c.lineCount} 句</span>
      `;
      item.onclick = async () => {
        await saveLyrics(tid, { lines: c.lines, source: c.source, custom: true });
      };
      list.appendChild(item);
    });
  } catch (err) {
    if (request === candidateRequest && state.currentTrackId === tid)
      list.innerHTML = `<div class="lyric-paste-hint">搜索失败：${escapeHtml(err.message || "网络异常")}</div>`;
  }
}

async function transcribeTrackLyrics(tid) {
  if (!tid) return;
  const request = ++lyricRequest;
  renderLyricsDOM("正在用本地 Whisper AI 听写音频生成时间轴歌词，请稍候…");
  try {
    const res = await api(`/api/tracks/${tid}/lyrics/transcribe`, { method: "POST" });
    if (state.currentTrackId !== tid || request !== lyricRequest) return;
    state.lyrics = res.lines || [];
    state.lyricSource = res.source || "本地 Whisper AI 听写";
    state.activeLyricIdx = -1;
    renderLyricsDOM(state.lyrics.length ? "" : "未识别到人声歌词");
    syncLyricsProgress(audio.currentTime || 0, true);
    showToast(`AI 听写完成，共 ${state.lyrics.length} 句歌词`);
  } catch (err) {
    if (state.currentTrackId === tid && request === lyricRequest) {
      renderLyricsDOM(`AI 听写失败：${err.message || "请重试或手动自贴歌词"}`);
    }
  }
}

function resumeLyricFollow() {
  clearTimeout(followTimer);
  followTimer = 0;
  if (lyricFollowButton) lyricFollowButton.hidden = true;
  syncLyricsProgress(audio.currentTime, true);
}

lyricFollowButton?.addEventListener("click", resumeLyricFollow);
for (const eventName of ["wheel", "touchmove"]) {
  $("lyricsScroll").addEventListener(eventName, () => {
    if (!state.lyrics.length) return;
    clearTimeout(followTimer);
    followTimer = setTimeout(resumeLyricFollow, 4500);
    if (lyricFollowButton) lyricFollowButton.hidden = false;
  }, { passive: true });
}

function lyricTime(seconds) {
  const track = currentTrack();
  return seconds - (track?.isChapter ? track.trimStart || 0 : 0) + state.lyricOffset;
}

function paintWords() {
  cancelAnimationFrame(wordFrame);
  const words = state.lyrics[state.activeLyricIdx]?.words;
  if (!words?.length || !state.sheetOpen || state.sheetTab !== "lyrics") return;
  const position = lyricTime(audio.currentTime);
  $("lyricsScroll").querySelectorAll(".active .lyric-word").forEach((node, index) => {
    node.classList.toggle("sung", words[index].time <= position);
  });
  if (!audio.paused && position < words[words.length - 1].time) wordFrame = requestAnimationFrame(paintWords);
}

function syncLyricsProgress(curSec, forceScroll = false) {
  if (!state.lyrics.length || !state.sheetOpen || state.sheetTab !== "lyrics") return;
  const t = lyricTime(curSec);
  let active = -1;
  for (let i = 0; i < state.lyrics.length; i++) {
    if (state.lyrics[i].time <= t) active = i;
    else break;
  }
  if (active === state.activeLyricIdx && !forceScroll) return paintWords();
  const box = $("lyricsScroll");
  box.children[state.activeLyricIdx]?.classList.remove("active");
  state.activeLyricIdx = active;
  const node = box.children[active];
  node?.classList.add("active");
  paintWords();
  if (!followTimer) {
    const top = node ? node.offsetTop - (box.clientHeight - node.offsetHeight) / 2 : 0;
    box.scrollTo({ top, behavior: forceScroll || matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
  }
}

function updateSystemMediaSession(track) {
  if (!("mediaSession" in navigator) || !track) return;
  try {
    const artUrl = track.coverProxy
      ? new URL(track.coverProxy, window.location.origin).href
      : new URL("/icon.png", window.location.origin).href;
    navigator.mediaSession.metadata = new MediaMetadata({
      title: track.title || "BiliWave",
      artist: track.artist || "Bilibili Audio",
      album: track.album || "BiliWave",
      artwork: [{ src: artUrl, sizes: "512x512", type: "image/jpeg" }],
    });
    navigator.mediaSession.setActionHandler("play", () => { if (audio.paused) togglePlayPause(); });
    navigator.mediaSession.setActionHandler("pause", () => {
      if (recoveryTimer !== null) togglePlayPause();
      else audio.pause();
    });
    navigator.mediaSession.setActionHandler("previoustrack", () => playPrev());
    navigator.mediaSession.setActionHandler("nexttrack", () => playNext(true));
    navigator.mediaSession.setActionHandler("seekto", (d) => {
      if (d.seekTime != null && isFinite(d.seekTime)) seekWithinTrack(d.seekTime);
    });
    navigator.mediaSession.setActionHandler("seekbackward", (d) => {
      seekWithinTrack(playbackWindow().position - (d.seekOffset || 5));
    });
    navigator.mediaSession.setActionHandler("seekforward", (d) => {
      seekWithinTrack(playbackWindow().position + (d.seekOffset || 5));
    });
  } catch (_) {}
}

function updateMediaSessionPosition() {
  if (!("mediaSession" in navigator) || !audio.duration || !isFinite(audio.duration)) return;
  const { duration, position } = playbackWindow();
  try {
    navigator.mediaSession.playbackState = audio.paused ? "paused" : "playing";
    navigator.mediaSession.setPositionState({
      duration,
      playbackRate: audio.playbackRate || 1,
      position,
    });
  } catch (_) {}
}

// ===================== Bilibili Favorites Importer & Smart Clean =====================

let favImportItems = [];
let favCurrentFolderId = null;
let favCurrentFolderName = "";
let favCurrentPage = 1;
let favRequest = 0;

function updateFavSelectAll() {
  const count = document.querySelectorAll(".fav-cb:checked").length;
  $("favSelectAll").checked = count > 0 && count === favImportItems.length;
  $("favSelectAll").indeterminate = count > 0 && count < favImportItems.length;
}
$("favItemsList").addEventListener("change", updateFavSelectAll);

async function openFavImportModal() {
  const request = ++favRequest;
  $("favImportModal").style.display = "grid";
  $("favFolderBar").innerHTML = `<span class="sb-desc">正在读取你的 B 站收藏夹…</span>`;
  $("favItemsList").innerHTML = "";
  $("favItemsHead").style.display = "none";
  $("favConfirmBtn").style.display = "none";
  $("favLoadMoreBtn").style.display = "none";
  try {
    const res = await api("/api/fav/folders");
    if (request !== favRequest) return;
    const folders = res.folders || [];
    if (!folders.length) {
      $("favFolderBar").innerHTML = `<span class="sb-desc">当前账号下暂无收藏夹</span>`;
      return;
    }
    const bar = $("favFolderBar");
    bar.innerHTML = "";
    folders.forEach((f, idx) => {
      const btn = document.createElement("button");
      btn.className = `fav-folder-pill${idx === 0 ? " active" : ""}`;
      btn.textContent = `${f.title} (${f.count})`;
      btn.onclick = () => {
        bar.querySelectorAll(".fav-folder-pill").forEach((b) => b.classList.toggle("active", b === btn));
        loadFavFolderItems(f.id, f.title, 1, false);
      };
      bar.appendChild(btn);
    });
    loadFavFolderItems(folders[0].id, folders[0].title, 1, false);
  } catch (err) {
    if (request !== favRequest) return;
    $("favFolderBar").innerHTML = `<span class="sb-desc" style="color:#ff697a;">${escapeHtml(err.message)}</span>`;
  }
}

async function loadFavFolderItems(fid, name, page = 1, append = false) {
  const request = ++favRequest;
  favCurrentFolderId = fid;
  favCurrentFolderName = name;
  const listEl = $("favItemsList");
  $("favLoadMoreBtn").disabled = true;
  if (!append) {
    favImportItems = [];
    listEl.innerHTML = "";
    $("favItemsHead").style.display = $("favConfirmBtn").style.display = $("favLoadMoreBtn").style.display = "none";
  }
  try {
    const res = await api(`/api/fav/items?media_id=${fid}&page=${page}`);
    if (request !== favRequest) return;
    favCurrentPage = page;
    const newItems = res.items || [];
    const offset = favImportItems.length;
    favImportItems.push(...newItems);
    $("favItemsHead").style.display = favImportItems.length ? "flex" : "none";
    $("favConfirmBtn").style.display = favImportItems.length ? "inline-flex" : "none";
    $("favLoadMoreBtn").style.display = res.hasMore ? "inline-flex" : "none";
    $("favItemsCount").textContent = favImportItems.length;
    newItems.forEach((it, i) => {
      const row = document.createElement("label");
      row.className = "rp-part-item";
      row.innerHTML = `
        <input type="checkbox" class="fav-cb" data-idx="${offset + i}" checked />
        <span class="p-title">${escapeHtml(it.title)}</span>
        <span class="p-dur">${fmtTime(it.duration)}</span>
      `;
      listEl.appendChild(row);
    });
    updateFavSelectAll();
  } catch (err) {
    if (request === favRequest) showToast(err.message);
  } finally {
    if (request === favRequest) $("favLoadMoreBtn").disabled = false;
  }
}

// ===================== Actions & Modals =====================

function applyTrackPatch(tid, patch) {
  for (const track of [getLibraryTrack(tid), ...state.queue, ...state.originalQueue]) {
    if (track?.id === tid) Object.assign(track, patch);
  }
  if ("lyricOffset" in patch && state.currentTrackId === tid) {
    state.lyricOffset = patch.lyricOffset;
    $("lyricOffsetVal").textContent = `${patch.lyricOffset >= 0 ? "+" : ""}${patch.lyricOffset.toFixed(1)}s`;
    syncLyricsProgress(audio.currentTime || 0, true);
  }
  renderAll();
}

function patchTrack(tid, patch) {
  return api(`/api/tracks/${tid}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
}

const pendingFields = new Map();

async function saveLiveField(tid, field, value, previous) {
  const key = `${tid}:${field}`;
  const entry = pendingFields.get(key) || { saved: previous, tail: Promise.resolve() };
  const request = entry.tail.then(() => patchTrack(tid, { [field]: value }));
  entry.tail = request.catch(() => {});
  pendingFields.set(key, entry);
  const tail = entry.tail;
  applyTrackPatch(tid, { [field]: value });
  try {
    await request;
    entry.saved = value;
    return true;
  } catch (_) {
    if (entry.tail === tail) {
      applyTrackPatch(tid, { [field]: entry.saved });
      showToast("保存失败，已恢复上次保存的状态");
    }
    return false;
  } finally {
    if (entry.tail === tail) pendingFields.delete(key);
  }
}

function toggleFavorite(tid) {
  const track = getLibraryTrack(tid);
  if (!track) return false;
  return saveLiveField(tid, "favorite", !track.favorite, !!track.favorite);
}

async function updateTrackMeta(tid, patch) {
  if (!getLibraryTrack(tid)) return false;
  try {
    await patchTrack(tid, patch);
  } catch (_) {
    showToast("曲目信息保存失败，请重试");
    return false;
  }
  applyTrackPatch(tid, patch);
  return true;
}

function startInlineRename(row, track) {
  const titleRow = row.querySelector(".tr-title-row");
  if (!titleRow || titleRow.querySelector(".inline-title-input")) return;
  state.renamingTrackId = track.id;

  const wrap = document.createElement("div");
  wrap.className = "inline-edit-wrap";

  const input = document.createElement("input");
  input.type = "text";
  input.className = "inline-title-input";
  input.value = track.title || "";

  const okBtn = document.createElement("button");
  okBtn.type = "button";
  okBtn.className = "inline-act-btn ok";
  okBtn.title = "保存 (Enter)";
  okBtn.innerHTML = `<svg viewBox="0 0 16 16" fill="none"><path d="m3.5 8.5 3 3 6-6.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

  const cancelBtn = document.createElement("button");
  cancelBtn.type = "button";
  cancelBtn.className = "inline-act-btn";
  cancelBtn.title = "取消 (Esc)";
  cancelBtn.innerHTML = `<svg viewBox="0 0 16 16" fill="none"><path d="m4.5 4.5 7 7m0-7-7 7" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>`;

  wrap.append(input, okBtn, cancelBtn);
  titleRow.innerHTML = "";
  titleRow.appendChild(wrap);
  input.focus();
  input.select();

  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    state.renamingTrackId = null;
    const nextTitle = input.value.trim();
    if (save && nextTitle && nextTitle !== track.title) {
      if (!await updateTrackMeta(track.id, { title: nextTitle })) {
        done = false;
        state.renamingTrackId = track.id;
        input.focus();
        return;
      }
      showToast("已修改曲目名称");
    } else {
      renderAll();
    }
  };

  wrap.onclick = (e) => e.stopPropagation();
  wrap.ondblclick = (e) => e.stopPropagation();
  okBtn.onclick = (e) => { e.stopPropagation(); finish(true); };
  cancelBtn.onclick = (e) => { e.stopPropagation(); finish(false); };
  input.onkeydown = (e) => {
    e.stopPropagation();
    if (e.key === "Enter") finish(true);
    if (e.key === "Escape") finish(false);
  };
  // Do NOT cancel on mouseleave or blur; keep editing rock-solid until Enter / ✓ / Esc / ✕
}

let editingTrackId = null;
function openEditTrackModal(track) {
  if (!track) return;
  editingTrackId = track.id;
  $("editTrackTitleInput").value = track.title || "";
  $("editTrackArtistInput").value = track.artist || "";
  $("editTrackModal").style.display = "grid";
  setTimeout(() => {
    $("editTrackTitleInput").focus();
    $("editTrackTitleInput").select();
  }, 40);
}

async function saveTrackTrim(startSec, endSec) {
  const track = state.tracks.find((t) => t.id === state.currentTrackId);
  if (!track) return showToast("请先播放一首曲目");
  track.trimStart = Math.max(0, Number(startSec.toFixed(1)));
  track.trimEnd = Math.max(0, Number(endSec.toFixed(1)));
  const result = await api(`/api/tracks/${track.id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ trimStart: track.trimStart, trimEnd: track.trimEnd,
      ...(track.isChapter && audio.duration ? { duration: Math.round(playbackWindow().duration) } : {}) }),
  });
  track.duration = result.track.duration;
  state.queue.forEach((t) => { if (t.id === track.id) Object.assign(t, track); });
  if (state.currentTrackId === track.id) $("durTimeText").textContent = fmtTime(playbackWindow().duration);
  renderAll();
  showToast("已保存掐头去尾区间");
}

$("setTrimStartNowBtn").onclick = () => {
  const t = state.tracks.find((x) => x.id === state.currentTrackId);
  if (t) saveTrackTrim(audio.currentTime, t.trimEnd || 0);
};
$("setTrimEndNowBtn").onclick = () => {
  const t = state.tracks.find((x) => x.id === state.currentTrackId);
  if (!t) return;
  if (audio.currentTime <= (t.trimStart || 0) + 2) return showToast("片尾终点需大于片头起点");
  saveTrackTrim(t.trimStart || 0, audio.currentTime);
};
$("trimResetBtn").onclick = () => saveTrackTrim(0, 0);

// Import Flow
function openImportModal(prefill = "", batch = null, autoplay = true) {
  state.autoplayImport = autoplay;
  $("importModal").style.display = "grid";
  $("resolvePreview").style.display = "none";
  $("resolveStatus").style.display = "none";
  $("modalUrlInput").value = prefill;
  state.resolvedBatch = null;
  const sel = $("rpTargetPlaylist");
  sel.innerHTML = `<option value="">仅加入全部音乐</option>`;
  state.playlists.forEach((p) => {
    const opt = document.createElement("option");
    opt.value = p.id;
    opt.textContent = `加入歌单：${p.name}`;
    sel.appendChild(opt);
  });
  setTimeout(() => $("modalUrlInput").focus(), 40);
  if (prefill) resolveInputUrl(prefill, batch);
}

function resolveVideo(input) {
  return api("/api/resolve", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ input }),
  });
}

async function resolveInputUrl(raw, batch = null) {
  const text = (raw || $("modalUrlInput").value).trim();
  if (!text) return;
  const st = $("resolveStatus");
  st.className = "resolve-status";
  st.style.display = "block";
  st.textContent = "正在解析 B 站最高音质音频流…";
  $("resolvePreview").style.display = "none";
  try {
    const res = batch || await resolveVideo(text);
    state.resolvedBatch = res;
    st.style.display = "none";
    $("rpTitle").textContent = res.title;
    $("rpArtist").textContent = `${res.artist} · ${res.items.length} 首`;
    $("rpCover").src = res.cover || "";
    $("rpPartsHead").style.display = res.isMultiPart ? "flex" : "none";
    $("rpPartsCount").textContent = res.items.length;
    $("rpCreatePlaylist").checked = res.isMultiPart && !$("rpTargetPlaylist").value;
    const listEl = $("rpPartsList");
    listEl.innerHTML = "";
    res.items.forEach((item, i) => {
      const checked = !res.requestedPage || item.page === res.requestedPage || !res.isMultiPart;
      const row = document.createElement("label");
      row.className = "rp-part-item";
      row.innerHTML = `
        <input type="checkbox" class="rp-part-cb" data-idx="${i}" ${checked ? "checked" : ""} />
        <span class="p-title">${res.isMultiPart ? `P${item.page} · ` : ""}${escapeHtml(item.title)}</span>
        <span class="p-dur">${fmtTime(item.duration)}</span>
      `;
      listEl.appendChild(row);
    });
    syncPartSelection();
    $("resolvePreview").style.display = "flex";
  } catch (err) {
    st.className = "resolve-status error";
    st.textContent = err.message;
  }
}

async function confirmImportResolved() {
  if (!state.resolvedBatch) return;
  const cbs = [...document.querySelectorAll(".rp-part-cb:checked")];
  if (!cbs.length) return showToast("请至少勾选 1 首曲目");
  const selected = cbs.map((cb) => state.resolvedBatch.items[Number(cb.dataset.idx)]);
  const createPl = state.resolvedBatch.isMultiPart && $("rpCreatePlaylist").checked;
  const targetPl = $("rpTargetPlaylist").value || null;
  const data = await api("/api/tracks/import", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      items: selected,
      playlistId: createPl ? null : targetPl,
      newPlaylistName: createPl ? state.resolvedBatch.title.slice(0, 32) : null,
    }),
  });
  $("importModal").style.display = "none";
  await loadLibrary();
  showToast(`已导入 ${data.added.length} 首曲目`);
  if (data.added.length) {
    if (data.playlist) switchView(data.playlist.id);
    if (state.autoplayImport) playImportedTracks(data.added);
  }
}

async function quickResolveAndPlay(raw) {
  try {
    showToast("正在解析 B 站链接…");
    const res = await resolveVideo(raw);
    if (res.isMultiPart && !res.requestedPage) return openImportModal(raw, res);
    const items = res.requestedPage ? res.items.filter((x) => x.page === res.requestedPage) : [res.items[0]];
    const data = await api("/api/tracks/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ items: items.length ? items : [res.items[0]] }),
    });
    await loadLibrary();
    showToast(`已添加：${data.added[0].title}`);
    playImportedTracks(data.added);
  } catch (err) {
    showToast(err.message);
  }
}

// Context Menu
function openPlaylistMenu(anchor, pl) {
  const menu = $("ctxMenu");
  if (menu.style.display !== "none" && menu.dataset.playlist === pl.id) {
    menu.style.display = "none";
    return;
  }
  menu.dataset.playlist = pl.id;
  const tracks = getPlaylistTracks(pl);
  const disabled = tracks.length ? "" : "disabled";
  menu.innerHTML = `
    <button class="ctx-item" data-cmd="open">打开歌单</button>
    <div class="ctx-sep"></div>
    <button class="ctx-item" data-cmd="sequence" ${disabled}>顺序播放</button>
    <button class="ctx-item" data-cmd="shuffle" ${disabled}>随机播放</button>
    <button class="ctx-item" data-cmd="enqueue" ${disabled}>加入播放队列</button>
    <div class="ctx-sep"></div>
    <button class="ctx-item" data-cmd="rename">重命名</button>
    <button class="ctx-item danger" data-cmd="delete">删除歌单</button>
  `;
  const rect = anchor.getBoundingClientRect();
  menu.style.display = "flex";
  menu.style.left = `${Math.min(rect.right + 6, innerWidth - menu.offsetWidth - 8)}px`;
  menu.style.top = `${Math.min(rect.top, innerHeight - menu.offsetHeight - 8)}px`;
  menu.onclick = (e) => {
    const cmd = e.target.closest("button")?.dataset.cmd;
    if (!cmd) return;
    menu.style.display = "none";
    if (cmd === "open") return switchView(pl.id);
    if (cmd === "rename") return openPlaylistEditor(pl);
    if (cmd === "delete") return deletePlaylist(pl);
    if (!tracks.length) return;
    if (cmd === "enqueue") {
      if (!state.queue.length) return playTrackFromList(tracks, 0);
      appendQueue(tracks);
      return showToast(`已将 ${tracks.length} 首歌曲加入队列末尾`);
    }
    if (cmd === "sequence" || cmd === "shuffle") {
      saveSettings({ playMode: cmd });
      updatePlayModeUI();
      playTrackFromList(tracks, cmd === "shuffle" ? Math.floor(Math.random() * tracks.length) : 0);
    }
  };
  menu.querySelector("button").focus({ preventScroll: true });
}
$("playlistList").addEventListener("scroll", () => {
  if ($("ctxMenu").dataset.playlist) $("ctxMenu").style.display = "none";
});

function openTrackContextMenu(e, track) {
  const menu = $("ctxMenu");
  delete menu.dataset.playlist;
  const plItems = state.playlists.map((p) => `<button class="ctx-item" data-addpl="${p.id}">加入歌单：${escapeHtml(p.name)}</button>`).join("");
  const inPl = state.view.startsWith("pl_") ? state.view : null;
  menu.innerHTML = `
    <button class="ctx-item" data-cmd="playNext">下一首播放</button>
    <button class="ctx-item" data-cmd="rename">编辑歌名 / 歌手</button>
    <button class="ctx-item" data-cmd="trim">设置掐头去尾</button>
    ${track.bvid && !track.isChapter && (track.page > 1 || track.album && track.album !== track.title) ? `<button class="ctx-item" data-cmd="parts">从原视频补选分 P</button>` : ""}
    ${track.source === "bilibili" && track.duration > 360 ? `<button class="ctx-item" data-cmd="split">按章节 / 简介拆成多首歌</button>` : ""}
    ${track.sourceUrl ? `<button class="ctx-item" data-cmd="openUrl">浏览器打开原视频</button>` : ""}
    ${plItems ? `<div class="ctx-sep"></div>${plItems}` : ""}
    ${inPl ? `<div class="ctx-sep"></div><button class="ctx-item" data-cmd="removePl">从歌单移出</button>` : ""}
    <div class="ctx-sep"></div>
    <button class="ctx-item danger" data-cmd="delete">从曲库删除</button>
  `;
  menu.style.display = "flex";
  menu.style.left = `${Math.min(window.innerWidth - 206, e.clientX)}px`;
  menu.style.top = `${Math.min(window.innerHeight - menu.offsetHeight - 16, e.clientY)}px`;

  menu.onclick = async (ev) => {
    const btn = ev.target.closest("button");
    if (!btn) return;
    menu.style.display = "none";
    if (btn.dataset.addpl) {
      await api(`/api/playlists/${btn.dataset.addpl}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ addTrackId: track.id }),
      });
      await loadLibrary();
      return showToast("已加入歌单");
    }
    const cmd = btn.dataset.cmd;
    if (cmd === "playNext") {
      if (!state.queue.length) playTrackFromList([track], 0);
      else { appendQueue([track], true); showToast("已加入下一首"); }
    } else if (cmd === "rename") {
      openEditTrackModal(track);
    } else if (cmd === "trim") {
      if (state.currentTrackId !== track.id) {
        const list = getVisibleTracks();
        const idx = list.findIndex((x) => x.id === track.id);
        await playTrackFromList(list, idx >= 0 ? idx : 0);
      }
      state.sheetTab = "trim";
      state.sheetOpen = true;
      renderSheet();
    } else if (cmd === "parts") {
      openImportModal(track.bvid, null, false);
      if (inPl) $("rpTargetPlaylist").value = inPl;
    } else if (cmd === "split") {
      try {
        showToast("正在识别章节与简介时间轴…");
        const res = await api(`/api/tracks/${track.id}/split_chapters`, { method: "POST" });
        await loadLibrary();
        switchView(res.playlist.id);
        showToast(`已成功拆分为 ${res.count} 首独立单曲并建为歌单！`);
      } catch (err) {
        showToast(err.message);
      }
    } else if (cmd === "openUrl") {
      openInUserBrowser(track.sourceUrl);
    } else if (cmd === "removePl" && inPl) {
      await api(`/api/playlists/${inPl}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ removeTrackId: track.id }),
      });
      await loadLibrary();
      showToast("已从歌单移出");
    } else if (cmd === "delete") {
      await api(`/api/tracks/${track.id}`, { method: "DELETE" });
      removeFromQueue(track.id);
      await loadLibrary();
      showToast("已删除曲目");
    }
  };
}
window.addEventListener("click", (e) => {
  if (!e.target.closest("#ctxMenu")) $("ctxMenu").style.display = "none";
  if (!e.target.closest("#qnAnchor")) {
    $("qnPopover").style.display = "none";
    $("qnTriggerBtn").classList.remove("open");
  }
  if (!e.target.closest("#lufsAnchor")) {
    $("lufsPopover").style.display = "none";
  }
});

$("qnPopover").onclick = (e) => e.stopPropagation();
$("lufsPopover").onclick = (e) => e.stopPropagation();
$("lufsTriggerBtn").onclick = (e) => {
  e.stopPropagation();
  const pop = $("lufsPopover");
  pop.style.display = pop.style.display === "none" ? "block" : "none";
};
document.querySelectorAll(".seg-btn[data-lufs]").forEach((btn) => {
  btn.onclick = () => {
    const mode = btn.dataset.lufs;
    saveSettings({ volumeNorm: mode });
    syncAudioProcessing();
    showToast(mode === "off" ? "已关闭音量均衡（原盘直通）" : `音量均衡：${btn.textContent}`);
  };
});

$("qnTriggerBtn").onclick = (e) => {
  e.stopPropagation();
  const pop = $("qnPopover");
  const isOpen = pop.style.display === "block";
  if (isOpen) {
    pop.style.display = "none";
    $("qnTriggerBtn").classList.remove("open");
  } else {
    renderQnMenu();
    pop.style.display = "block";
    $("qnTriggerBtn").classList.add("open");
    if (state.currentTrackId) fetchCurrentTrackQualities(state.currentTrackId);
  }
};

// Local File Upload & Drag-Drop
async function uploadLocalFiles(fileList) {
  const fd = new FormData();
  let count = 0;
  for (const f of fileList) {
    if (/\.(mp3|wav|flac|m4a|ogg|aac)$/i.test(f.name)) { fd.append("files", f); count++; }
  }
  if (!count) return showToast("请拖入 FLAC / WAV / MP3 / M4A 音频文件");
  showToast(`正在导入 ${count} 个本地音频…`);
  const data = await api("/api/tracks/upload_local", { method: "POST", body: fd });
  await loadLibrary();
  showToast(`已导入 ${data.added.length} 首本地音乐`);
}
$("localFileInput").addEventListener("change", (e) => { if (e.target.files.length) uploadLocalFiles(e.target.files); e.target.value = ""; });

let dragCounter = 0;
window.addEventListener("dragenter", (e) => { if (e.dataTransfer?.types?.includes("Files")) { dragCounter++; $("dropOverlay").style.display = "grid"; } });
window.addEventListener("dragleave", () => { dragCounter = Math.max(0, dragCounter - 1); if (dragCounter === 0) $("dropOverlay").style.display = "none"; });
window.addEventListener("dragover", (e) => e.preventDefault());
window.addEventListener("drop", (e) => {
  e.preventDefault(); dragCounter = 0; $("dropOverlay").style.display = "none";
  if (e.dataTransfer?.files?.length) uploadLocalFiles(e.dataTransfer.files);
});

// Settings Modal
const playbackOptions = ["autoSkip", "rememberProgress", "groupParts"].filter(option => $(option));
function openSettingsModal() {
  resetBackup();
  for (const option of playbackOptions) $(option).checked = state.settings[option];
  $("settingsModal").style.display = "grid";
  $("sessdataInput").value = "";
  $("sessdataInput").placeholder = state.settings.hasCookie
    ? "当前已通过扫码或 Cookie 登录（留空保持不变）"
    : "粘贴 SESSDATA（或直接用左下角扫码登录）";
  $("maxCacheSelect").value = String(state.settings.maxCacheMB ?? 500);
  $("settingsCacheDesc").textContent = `当前已缓存 ${state.cache.cachedCount} 首（${fmtBytes(state.cache.cachedBytes)}）`;
}
$("openSettingsBtn").onclick = openSettingsModal;
function closeSettings() {
  resetBackup();
  $("settingsModal").style.display = "none";
}
$("closeSettingsModalBtn").onclick = closeSettings;
$("cancelSettingsBtn").onclick = closeSettings;
$("saveSettingsBtn").onclick = async () => {
  const sessdata = $("sessdataInput").value.trim();
  const maxCacheMB = Number($("maxCacheSelect").value);
  const patch = { maxCacheMB };
  for (const option of playbackOptions) patch[option] = $(option).checked;
  if (sessdata) patch.sessdata = sessdata;
  const res = await api("/api/settings", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  }).catch(() => null);
  if (!res) return showToast("设置保存失败，请重试");
  for (const option of playbackOptions) state.settings[option] = patch[option];
  if (!state.settings.rememberProgress && restoredQueue) {
    resumePosition = currentTrack().trimStart || 0;
    renderProgress();
  }
  saveQueue();
  state.settings.maxCacheMB = maxCacheMB;
  renderStage();
  state.settings.autoCache = maxCacheMB !== 0;
  if (res?.cache) state.cache = res.cache;
  if (sessdata) {
    await api("/api/auth/status?refresh=1").then((r) => {
      state.settings.hasCookie = r.hasCookie;
      state.settings.user = r.user;
    }).catch(() => {});
    updateAudioModeUI();
  }
  await loadLibrary();
  closeSettings();
  showToast("已保存播放与曲库设置");
};

function downloadText(name, contents, type = "text/plain") {
  const link = document.createElement("a");
  const url = URL.createObjectURL(new Blob([contents], { type: `${type};charset=utf-8` }));
  link.href = url;
  link.download = name.replace(/[\\/:*?"<>|]/g, "_");
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

for (const [button, folder] of [["openDataBtn", "data"], ["openCacheBtn", "cache"]]) {
  $(button)?.addEventListener("click", () => {
    api(`/api/folder/${folder}`, { method: "POST" }).catch(error => showToast(error.message));
  });
}

$("exportLibraryBtn")?.addEventListener("click", async () => {
  try {
    const backup = await api("/api/library/export");
    if (!backup.tracks?.length) return showToast("曲库为空，暂无歌曲可导出");
    const date = new Date().toISOString().slice(0, 10);
    downloadText(`BiliWave-${date}.json`, JSON.stringify(backup), "application/json");
  } catch (error) {
    showToast(error.message);
  }
});

let backupRequest = 0;
let pendingBackup = null;

function resetBackup() {
  backupRequest++;
  pendingBackup = null;
  if (!$("restoreTools")) return;
  $("backupFile").value = "";
  $("restoreTools").hidden = true;
  $("replaceLibrary").checked = false;
}

function sendBackup(action, payload) {
  return api(`/api/library/${action}`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
  });
}

async function previewBackup() {
  const request = ++backupRequest;
  const file = $("backupFile").files[0];
  const mode = $("replaceLibrary").checked ? "replace" : "merge";
  const button = $("restoreLibraryBtn");
  pendingBackup = null;
  $("restoreTools").hidden = !file;
  if (!file) return;
  button.disabled = true;
  button.textContent = mode === "merge" ? "确认合并" : "覆盖恢复…";
  $("backupSummary").textContent = "正在检查备份…";
  try {
    if (file.size > 10 * 1024 * 1024) throw new Error("备份不能超过 10 MB");
    const backup = JSON.parse(await file.text());
    const preview = await sendBackup("preview", { backup, mode });
    if (request !== backupRequest) return;
    pendingBackup = { backup, mode, revision: preview.revision };
    $("backupSummary").textContent = `${file.name}：${backup.tracks.length} 首、${backup.playlists.length} 个歌单。` +
      `导入后共 ${preview.tracks} 首、${preview.playlists} 个歌单，复用 ${preview.reused} 首。导入前会自动保存恢复点。`;
    button.disabled = false;
  } catch (error) {
    if (request === backupRequest) $("backupSummary").textContent = error instanceof SyntaxError ? "JSON 格式错误" : error.message;
  }
}

$("importLibraryBtn")?.addEventListener("click", () => {
  resetBackup();
  $("backupFile").click();
});
$("backupFile")?.addEventListener("change", previewBackup);
$("replaceLibrary")?.addEventListener("change", previewBackup);
$("restoreLibraryBtn")?.addEventListener("click", async () => {
  if (!pendingBackup) return;
  const replace = pendingBackup.mode === "replace";
  if (replace && !confirm("确定覆盖当前曲库和歌单吗？当前播放队列将清空，登录和设置保留。")) return;
  $("restoreLibraryBtn").disabled = $("replaceLibrary").disabled = $("importLibraryBtn").disabled = true;
  try {
    const result = await sendBackup("restore", { ...pendingBackup, confirmReplace: replace });
    if (replace) {
      saveBookmark(true);
      clearCurrentTrack();
      state.queue = [];
      state.originalQueue = [];
      collectionMode = false;
      switchView("all");
    }
    closeSettings();
    await loadLibrary();
    showToast(`已导入，恢复点：data/${result.recovery}`);
  } catch (error) {
    showToast(error.message);
  } finally {
    $("replaceLibrary").disabled = $("importLibraryBtn").disabled = false;
  }
});

// QR Login Modal Flow
let qrPollTimer = null;
function stopQrPoll() {
  if (qrPollTimer) { clearInterval(qrPollTimer); qrPollTimer = null; }
}

let loginActiveTab = "qr";
function switchLoginTab(tab) {
  loginActiveTab = tab;
  document.querySelectorAll(".seg-btn[data-logintab]").forEach((b) => b.classList.toggle("active", b.dataset.logintab === tab));
  $("loginTabQr").style.display = tab === "qr" ? "block" : "none";
  $("loginTabCookie").style.display = tab === "cookie" ? "block" : "none";
  if (tab === "qr") {
    startQrLogin();
  } else {
    stopQrPoll();
    $("cookieLoginStatus").className = "qr-status-text";
    $("cookieLoginStatus").textContent = "";
    setTimeout(() => $("cookieLoginInput")?.focus(), 40);
  }
}

function openLoginModal(forceQr = false) {
  $("loginModal").style.display = "grid";
  const user = state.settings.user;
  if (!forceQr && user && state.settings.hasCookie) {
    $("loginLoggedPanel").style.display = "block";
    $("loginQrPanel").style.display = "none";
    $("loginProfileAvatar").src = user.face ? `/api/img_proxy?url=${encodeURIComponent(user.face)}` : "";
    $("loginProfileName").textContent = user.uname || "B站用户";
    $("loginProfileTag").textContent = user.vipStatus === 1 ? (user.vipLabel || "大会员 · Hi-Res 无损已解锁") : `LV.${user.level || 0} · 已登录`;
  } else {
    $("loginLoggedPanel").style.display = "none";
    $("loginQrPanel").style.display = "block";
    switchLoginTab(loginActiveTab || "qr");
  }
}

document.querySelectorAll(".seg-btn[data-logintab]").forEach((btn) => {
  btn.onclick = () => switchLoginTab(btn.dataset.logintab);
});
$("openBiliWebBtn").onclick = () => openInUserBrowser("https://www.bilibili.com");
$("cookieLoginSubmitBtn").onclick = async () => {
  const raw = $("cookieLoginInput").value.trim();
  const st = $("cookieLoginStatus");
  if (!raw) {
    st.className = "qr-status-text warn";
    st.textContent = "请先粘贴 SESSDATA 或整段 Cookie";
    return;
  }
  st.className = "qr-status-text";
  st.textContent = "正在验证 B 站登录态…";
  try {
    const res = await api("/api/auth/cookie", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cookie: raw }),
    });
    st.className = "qr-status-text ok";
    st.textContent = `登录成功：${res.user?.uname || "B站用户"}`;
    $("cookieLoginInput").value = "";
    await loadLibrary();
    setTimeout(() => {
      $("loginModal").style.display = "none";
      showToast(`欢迎回来，${res.user?.uname || "B站用户"}`);
      if (state.view === "recommend") {
        state.recPage = 1;
        fetchRecommendations(false);
      }
    }, 450);
  } catch (err) {
    st.className = "qr-status-text warn";
    st.textContent = err.message || "Cookie 验证失败";
  }
};
$("cookieLoginInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    $("cookieLoginSubmitBtn").click();
  }
});

async function startQrLogin() {
  stopQrPoll();
  $("qrBox").innerHTML = `<div class="qr-loading">正在生成二维码…</div>`;
  $("qrStatusText").className = "qr-status-text";
  $("qrStatusText").textContent = "请打开手机 Bilibili App 扫一扫";
  try {
    const res = await api("/api/auth/qr/create", { method: "POST" });
    $("qrBox").innerHTML = res.svg;
    const qrKey = res.qrcodeKey;
    qrPollTimer = setInterval(async () => {
      if ($("loginModal").style.display === "none") { stopQrPoll(); return; }
      try {
        const p = await api(`/api/auth/qr/poll?key=${encodeURIComponent(qrKey)}`);
        const st = $("qrStatusText");
        st.textContent = p.message;
        if (p.status === "scanned") {
          st.className = "qr-status-text warn";
        } else if (p.status === "expired" || p.status === "error") {
          st.className = "qr-status-text";
          stopQrPoll();
        } else if (p.status === "success") {
          st.className = "qr-status-text ok";
          stopQrPoll();
          await loadLibrary();
          setTimeout(() => {
            $("loginModal").style.display = "none";
            showToast(`欢迎回来，${p.user?.uname || "B站用户"}`);
            if (state.view === "recommend") {
              state.recPage = 1;
              fetchRecommendations(false);
            }
          }, 600);
        }
      } catch (_) {}
    }, 1800);
  } catch (err) {
    $("qrStatusText").textContent = err.message;
  }
}

$("accountCardBtn").onclick = () => openLoginModal(false);
$("closeLoginModalBtn").onclick = () => { stopQrPoll(); $("loginModal").style.display = "none"; };
$("loginModal").onclick = (e) => { if (e.target === $("loginModal")) { stopQrPoll(); $("loginModal").style.display = "none"; } };
$("refreshQrBtn").onclick = startQrLogin;
$("switchQrLoginBtn").onclick = () => openLoginModal(true);
$("logoutBtn").onclick = async () => {
  await api("/api/auth/logout", { method: "POST" });
  $("loginModal").style.display = "none";
  await loadLibrary();
  showToast("已退出 B 站账号");
};

// Recommend controls
document.querySelectorAll(".seg-btn[data-recmode]").forEach((btn) => {
  btn.onclick = () => {
    document.querySelectorAll(".seg-btn[data-recmode]").forEach((b) => b.classList.toggle("active", b === btn));
    state.recMode = btn.dataset.recmode;
    state.recPage = 1;
    state.recItems = [];
    fetchRecommendations(false);
  };
});
$("refreshRecommendBtn").onclick = () => fetchRecommendations(true);

document.querySelectorAll(".seg-btn[data-uporder]").forEach((btn) => {
  btn.onclick = () => {
    document.querySelectorAll(".seg-btn[data-uporder]").forEach((b) => b.classList.toggle("active", b === btn));
    state.recUpOrder = btn.dataset.uporder;
    state.recPage = 1;
    state.recItems = [];
    fetchRecommendations(false);
  };
});

document.querySelectorAll(".seg-btn[data-searchorder]").forEach((btn) => {
  btn.onclick = () => {
    if (!state.searchQueryRemote) return;
    searchBilibiliMusic(state.searchQueryRemote, btn.dataset.searchorder);
  };
});

// Add Priority UP Modal
const closeAddUp = () => ($("addUpModal").style.display = "none");
$("addUpBtn").onclick = () => {
  $("addUpModal").style.display = "grid";
  $("addUpInput").value = "";
  setTimeout(() => $("addUpInput").focus(), 40);
};
$("closeAddUpModalBtn").onclick = closeAddUp;
$("cancelAddUpBtn").onclick = closeAddUp;
$("addUpModal").onclick = (e) => { if (e.target === $("addUpModal")) closeAddUp(); };
$("confirmAddUpBtn").onclick = async () => {
  const input = $("addUpInput").value.trim();
  if (!input) return;
  try {
    const res = await api("/api/ups", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ input }),
    });
    state.settings.priorityUps = res.priorityUps || [];
    closeAddUp();
    state.recPage = 1;
    state.recItems = [];
    fetchRecommendations(false);
    showToast(res.message || "已加入精选 UP 聚合");
  } catch (err) {
    showToast(err.message);
  }
};
$("addUpInput").addEventListener("keydown", (e) => { if (e.key === "Enter") $("confirmAddUpBtn").click(); });
$("settingsClearCacheBtn").onclick = async () => {
  await clearAllCache();
  $("settingsCacheDesc").textContent = `当前已缓存 ${state.cache.cachedCount} 首（${fmtBytes(state.cache.cachedBytes)}）`;
};

async function clearAllCache() {
  const data = await api("/api/cache/clear", { method: "POST" });
  state.cache = data.cache;
  await loadLibrary();
  showToast(state.cache.cachedCount ? "部分缓存正在使用，暂时无法清理" : "已清理全部离线音频缓存");
}

function updatePlayModeUI() {
  const btn = $("playModeBtn");
  const mode = playbackMode();
  if (mode === "once") {
    btn.title = "顺序播放，末首停止";
    btn.classList.add("active");
    btn.textContent = "→|";
  } else if (mode === "sequence") {
    btn.title = "顺序循环"; btn.classList.remove("active");
    btn.innerHTML = `<svg viewBox="0 0 20 20" fill="none"><path d="M4 7h10a3 3 0 0 1 3 3v0a3 3 0 0 1-3 3H5m0 0 2.4-2.4M5 13l2.4 2.4" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  } else if (mode === "single") {
    btn.title = "单曲循环"; btn.classList.add("active");
    btn.innerHTML = `<svg viewBox="0 0 20 20" fill="none"><path d="M4 7h10a3 3 0 0 1 3 3v0a3 3 0 0 1-3 3H5m0 0 2.4-2.4M5 13l2.4 2.4" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/><text x="9.5" y="11.5" font-size="6.5" fill="currentColor" text-anchor="middle" font-weight="700">1</text></svg>`;
  } else {
    btn.title = "随机播放"; btn.classList.add("active");
    btn.innerHTML = `<svg viewBox="0 0 20 20" fill="none"><path d="M3 6h2.8c1.5 0 2.6.9 3.6 2.5l1.2 2c1 1.6 2.1 2.5 3.6 2.5H17m0 0-2.4-2.4M17 13l-2.4 2.4M3 14h2.8c1 0 1.9-.4 2.6-1.2M17 6h-2.8c-1 0-1.9.4-2.6 1.2M17 6l-2.4-2.4M17 6l-2.4 2.4" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
  }
}

async function saveSettings(patch) {
  if (patch.playMode) changeQueueMode(patch.playMode);
  Object.assign(state.settings, patch);
  if (patch.playMode) saveQueue();
  return api("/api/settings", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  }).then(() => true).catch(() => {
    showToast("设置仅在本次生效，未能保存");
    return false;
  });
}

// Bindings
document.querySelectorAll(".nav-btn[data-view]").forEach((btn) => { btn.onclick = () => switchView(btn.dataset.view); });
$("openImportBtn").onclick = () => openImportModal();
$("closeImportModalBtn").onclick = () => ($("importModal").style.display = "none");
$("importModal").onclick = (e) => { if (e.target === $("importModal")) $("importModal").style.display = "none"; };
$("modalResolveBtn").onclick = () => resolveInputUrl();
$("modalUrlInput").addEventListener("keydown", (e) => { if (e.key === "Enter") resolveInputUrl(); });
function syncPartSelection() {
  const count = document.querySelectorAll(".rp-part-cb:checked").length;
  const total = $("rpPartsList").children.length;
  $("rpSelectAll").checked = count === total;
  $("rpSelectAll").indeterminate = count > 0 && count < total;
}
$("rpPartsList").onchange = syncPartSelection;
$("rpSelectAll").addEventListener("change", (e) => document.querySelectorAll(".rp-part-cb").forEach((cb) => (cb.checked = e.target.checked)));
$("rpTargetPlaylist").onchange = () => { $("rpCreatePlaylist").checked = false; };
$("rpCreatePlaylist").onchange = () => {
  if ($("rpCreatePlaylist").checked) $("rpTargetPlaylist").value = "";
};
$("rpConfirmImportBtn").onclick = confirmImportResolved;

const quickInput = $("quickInput");
function recentSearches() {
  const history = readPreference("searchHistory");
  return Array.isArray(history) ? history.filter(item =>
    typeof item?.q === "string" && item.q.trim() && ["local", "bili"].includes(item.source)
  ).slice(0, 20) : [];
}

function rememberSearch(q, source) {
  if (!q || looksLikeVideoInput(q) || /https?:\/\//i.test(q)) return;
  const others = recentSearches().filter(item => item.q.toLowerCase() !== q.toLowerCase());
  writePreference("searchHistory", [{q, source}, ...others].slice(0, 20));
}

function showHistory() {
  const list = $("historyList");
  const entries = recentSearches();
  $("searchHistory").hidden = !!quickInput.value.trim() || !entries.length;
  if ($("searchHistory").hidden) return;
  list.replaceChildren();
  entries.forEach(({q, source}, index) => {
    const row = document.createElement("div");
    row.className = "history-row";
    row.innerHTML = `<button class="history-query"><small>${source === "local" ? "曲库" : "B 站"}</small><span>${escapeHtml(q)}</span></button>
      <button class="link-btn" title="删除这条记录">×</button>`;
    row.firstElementChild.title = q;
    row.firstElementChild.onclick = () => {
      quickInput.value = q;
      if (source === "bili") searchBilibiliMusic(q);
      else {
        rememberSearch(q, source);
        updateLocalSearch();
      }
    };
    row.lastElementChild.onclick = () => {
      entries.splice(index, 1);
      writePreference("searchHistory", entries);
      quickInput.focus();
      showHistory();
    };
    list.appendChild(row);
  });
}

function updateLocalSearch() {
  const q = quickInput.value.trim();
  if (!q) {
    if (state.view === "local_search" || state.view === "bili_search") switchView(state.searchOrigin);
    showHistory();
    return;
  }
  if (state.view === "bili_search") cancelSearchRequest();
  enterSearch("local_search", q);
  $("searchOnline").textContent = looksLikeVideoInput(q) ? "解析并播放 ↵" : "去 B 站搜索 ↵";
  renderSidebar();
  renderStage();
}

function submitSearch() {
  const raw = quickInput.value.trim();
  if (!raw) return;
  if (looksLikeVideoInput(raw)) {
    switchView(state.searchOrigin);
    quickResolveAndPlay(raw);
  } else {
    searchBilibiliMusic(raw);
  }
}

$("searchOnline").onclick = submitSearch;
$("searchMore").onclick = () => {
  if (!state.searchLoading && (state.searchHasMore || state.searchError)) fetchSearchPage();
};
$("clearSearch").onclick = () => {
  quickInput.value = "";
  quickInput.focus();
  updateLocalSearch();
};
$("clearHistory").onclick = () => {
  writePreference("searchHistory", null);
  $("searchHistory").hidden = true;
  quickInput.focus();
};
$("sideSearch").addEventListener("focusout", e => {
  if (!$("sideSearch").contains(e.relatedTarget)) $("searchHistory").hidden = true;
});
quickInput.addEventListener("focus", showHistory);
quickInput.addEventListener("click", showHistory);
quickInput.addEventListener("input", updateLocalSearch);
quickInput.addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Enter") submitSearch();
  if (e.key === "Escape") {
    quickInput.value = "";
    updateLocalSearch();
    $("searchHistory").hidden = true;
  }
});

$("emptyImportBtn").onclick = () => {
  const val = $("emptyUrlInput").value.trim();
  if (!val) return showToast("请先粘贴一个 B 站链接或 BV 号");
  $("emptyUrlInput").value = "";
  quickResolveAndPlay(val);
};
$("emptyUrlInput").addEventListener("keydown", (e) => { if (e.key === "Enter") $("emptyImportBtn").click(); });

const toggleSheet = () => { state.sheetOpen = !state.sheetOpen; renderSheet(); };
$("toggleNowPlayingBtn").onclick = toggleSheet;
$("dockExpandBtn").onclick = toggleSheet;
$("closeSheetBtn").onclick = () => { state.sheetOpen = false; renderSheet(); };

$("dockFavBtn").onclick = () => {
  const track = currentTrack();
  if (track?.preview) return importRecommendItem(track, true);
  if (track) toggleFavorite(track.id);
};
$("playPauseBtn").onclick = togglePlayPause;
$("prevBtn").onclick = playPrev;
$("nextBtn").onclick = () => playNext(true);

$("playModeBtn").onclick = () => {
  const order = ["sequence", "single", "shuffle", "once"];
  saveSettings({ playMode: order[(order.indexOf(playbackMode()) + 1) % order.length] });
  updatePlayModeUI();
};

$("toggleVinylBtn").onclick = () => { saveSettings({ vinylMode: !state.settings.vinylMode }); updateAudioModeUI(); };
$("toggleVisBtn").onclick = () => {
  const next = !state.settings.visualizer;
  saveSettings({ visualizer: next });
  if (next) mountVisualizerIfEnabled();
  updateAudioModeUI();
  syncAnimations();
  showToast(next ? "已开启 60fps 声波频谱" : "已关闭频谱（下次切歌恢复纯原盘直通）");
};

$("volumeSlider").addEventListener("input", (e) => {
  const v = parseFloat(e.target.value);
  audio.volume = v;
  audio.muted = v === 0;
  saveSettings({ volume: v });
});
$("muteBtn").onclick = () => { audio.muted = !audio.muted; $("muteBtn").classList.toggle("active", audio.muted); };

$("heroPlayAllBtn").onclick = () => { const l = getVisibleTracks(); if (l.length) playTrackFromList(l, 0); };
$("heroShuffleBtn").onclick = () => {
  const l = getVisibleTracks();
  if (!l.length) return;
  saveSettings({ playMode: "shuffle" });
  updatePlayModeUI();
  playTrackFromList(l, Math.floor(Math.random() * l.length));
};
async function deletePlaylist(pl) {
  if (!pl || !window.confirm(`确定删除歌单「${pl.name}」（${pl.trackIds.length} 首）吗？\n曲库中的歌曲会保留。`)) return;
  try {
    await api(`/api/playlists/${pl.id}`, { method: "DELETE" });
  } catch (err) {
    return showToast(`删除失败：${err.message}`);
  }
  state.playlists = state.playlists.filter((p) => p.id !== pl.id);
  if (state.view === pl.id) state.view = "all";
  if (state.searchOrigin === pl.id) state.searchOrigin = "all";
  renderAll();
  showToast("已删除歌单");
}
$("heroDeletePlaylistBtn").onclick = () => deletePlaylist(state.playlists.find((p) => p.id === state.view));

let editingPlaylistId = null;
function openPlaylistEditor(pl = null) {
  editingPlaylistId = pl?.id ?? null;
  $("playlistModal").querySelector("h3").textContent = pl ? "重命名歌单" : "新建歌单";
  $("confirmPlaylistBtn").textContent = pl ? "保存" : "创建";
  $("playlistModal").style.display = "grid";
  const input = $("newPlaylistNameInput");
  input.value = pl?.name ?? "";
  input.focus();
  input.select();
}
$("newPlaylistBtn").onclick = () => openPlaylistEditor();
const closePl = () => ($("playlistModal").style.display = "none");
$("closePlaylistModalBtn").onclick = closePl;
$("cancelPlaylistBtn").onclick = closePl;
$("confirmPlaylistBtn").onclick = async () => {
  const name = $("newPlaylistNameInput").value.trim();
  if (!name) return showToast("歌单名不能为空");
  const id = editingPlaylistId;
  $("confirmPlaylistBtn").disabled = true;
  try {
    const data = await api(id ? `/api/playlists/${id}` : "/api/playlists", {
      method: id ? "PATCH" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    closePl();
    if (id) {
      state.playlists = state.playlists.map((p) => p.id === id ? data.playlist : p);
      renderAll();
      return showToast("已重命名歌单");
    }
    await loadLibrary();
    switchView(data.playlist.id);
    showToast(`已创建歌单：${name}`);
  } catch (err) {
    showToast(err.message);
  } finally {
    $("confirmPlaylistBtn").disabled = false;
  }
};
$("newPlaylistNameInput").addEventListener("keydown", (e) => {
  if (e.isComposing) return;
  if (e.key === "Enter") $("confirmPlaylistBtn").click();
  if (e.key === "Escape") closePl();
});
$("cachePill").onclick = clearAllCache;

// Edit Track Modal Bindings
const closeEditTrackModal = () => { $("editTrackModal").style.display = "none"; editingTrackId = null; };
$("closeEditTrackModalBtn").onclick = closeEditTrackModal;
$("cancelEditTrackBtn").onclick = closeEditTrackModal;
$("editTrackModal").onclick = (e) => { if (e.target === $("editTrackModal")) closeEditTrackModal(); };
$("confirmEditTrackBtn").onclick = async () => {
  if (!editingTrackId) return;
  const title = $("editTrackTitleInput").value.trim();
  const artist = $("editTrackArtistInput").value.trim();
  if (!title) return showToast("歌名不能为空");
  if (!await updateTrackMeta(editingTrackId, { title, artist: artist || "Unknown" })) return;
  closeEditTrackModal();
  showToast("已保存曲目信息");
};
$("smartExtractTrackBtn").onclick = () => {
  const raw = $("editTrackTitleInput").value;
  const m = raw.match(/《([^》]{1,48})》/);
  const cleanTitle = m ? m[1].trim() : raw.replace(/【[^】]*】|\[[^\]]*\]/g, "").trim();
  const mSinger = raw.match(/》\s*[\-–—|｜]\s*([^\s\-–—|｜‘'"【(（]{1,28})/);
  if (cleanTitle) $("editTrackTitleInput").value = cleanTitle;
  if (mSinger && mSinger[1]) $("editTrackArtistInput").value = mSinger[1].trim();
};

// Sheet Right Tabs & Lyrics Controls
document.querySelectorAll(".seg-btn[data-sheettab]").forEach((btn) => {
  btn.onclick = () => {
    state.sheetTab = btn.dataset.sheettab;
    renderSheet();
    if (state.sheetTab === "lyrics") syncLyricsProgress(audio.currentTime || 0, true);
  };
});

async function shiftLyricOffset(delta) {
  if (!getLibraryTrack(state.currentTrackId)) return;
  const next = Number((state.lyricOffset + delta).toFixed(1));
  return saveLiveField(state.currentTrackId, "lyricOffset", next, state.lyricOffset);
}
$("lyricMinusBtn").onclick = () => shiftLyricOffset(-0.5);
$("lyricPlusBtn").onclick = () => shiftLyricOffset(0.5);
$("lyricSearchToggleBtn").onclick = () => {
  const bar = $("lyricSearchBar");
  $("lyricPasteBar").style.display = "none";
  const open = bar.style.display === "none";
  bar.style.display = open ? "flex" : "none";
  if (open && state.currentTrackId) {
    $("lyricCustomInput").value = "";
    $("lyricCustomInput").focus();
    searchLyricCandidates(state.currentTrackId, "");
  }
};
$("lyricCustomSearchBtn").onclick = () => {
  const q = $("lyricCustomInput").value.trim();
  if (state.currentTrackId) {
    searchLyricCandidates(state.currentTrackId, q);
  }
};
$("lyricCustomInput").addEventListener("keydown", (e) => { if (e.key === "Enter") $("lyricCustomSearchBtn").click(); });

$("lyricPasteToggleBtn").onclick = () => {
  const p = $("lyricPasteBar");
  $("lyricSearchBar").style.display = "none";
  const open = p.style.display === "none";
  p.style.display = open ? "flex" : "none";
  if (open) {
    $("lyricPasteInput").focus();
  }
};
$("lyricPasteCancelBtn").onclick = () => { $("lyricPasteBar").style.display = "none"; };
$("lyricImportBtn")?.addEventListener("click", () => {
  if (!currentTrack() || currentTrack().preview) return showToast("请先选择曲库中的歌曲");
  $("lyricFile").dataset.track = state.currentTrackId;
  $("lyricFile").click();
});
$("lyricFile")?.addEventListener("change", async event => {
  const input = event.target;
  const file = input.files[0];
  const tid = input.dataset.track;
  input.value = "";
  if (!file) return;
  const format = file.name.match(/\.(lrc|srt)$/i)?.[1].toLowerCase();
  if (!format || file.size > 2 * 1024 * 1024) return showToast("请选择不超过 2 MB 的 LRC 或 SRT 文件");
  try {
    const rawText = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
    if (state.currentTrackId !== tid) return showToast("歌曲已切换，请重新导入");
    if (state.lyrics.length && !confirm("用本地文件替换当前歌词吗？")) return;
    await saveLyrics(tid, { rawText, format });
  } catch {
    showToast("无法读取，请使用 UTF-8 编码的歌词文件");
  }
});

function lyricStamp(seconds, format) {
  const millis = Math.max(0, Math.round(seconds * 1000));
  const pad = value => String(value).padStart(2, "0");
  const minutes = Math.floor(millis / 60000);
  const stamp = `${pad(format === "srt" ? minutes % 60 : minutes)}:${pad(Math.floor(millis / 1000) % 60)}`;
  const fraction = String(millis % 1000).padStart(3, "0");
  return format === "srt" ? `${pad(Math.floor(minutes / 60))}:${stamp},${fraction}` : `${stamp}.${fraction}`;
}

function exportLyrics(format) {
  const track = currentTrack();
  if (!track || track.preview || !state.lyrics.length) return showToast("暂无可导出的歌词");
  const contents = state.lyrics.map((line, index) => {
    const stamp = lyricStamp(line.time, format);
    if (format === "lrc") {
      const text = line.words?.length
        ? line.words.map(word => `<${lyricStamp(word.time, format)}>${word.text}`).join("") : line.text;
      return `[${stamp}]${text}` + (line.trans ? `\n[${stamp}]${line.trans}` : "");
    }
    const next = state.lyrics[index + 1]?.time ?? track.duration;
    const end = line.end > line.time ? line.end : next > line.time ? next : line.time + 3;
    return `${index + 1}\n${stamp} --> ${lyricStamp(end, format)}\n${line.text}` + (line.trans ? `\n${line.trans}` : "");
  }).join(format === "srt" ? "\n\n" : "\n");
  downloadText(`${track.title}.${format}`, contents + "\n");
}

$("lyricLrcBtn")?.addEventListener("click", () => exportLyrics("lrc"));
$("lyricSrtBtn")?.addEventListener("click", () => exportLyrics("srt"));
$("lyricPasteSaveBtn").onclick = async () => {
  const rawText = $("lyricPasteInput").value.trim();
  if (!rawText || !state.currentTrackId) return showToast("请先粘贴歌词内容");
  await saveLyrics(state.currentTrackId, { rawText });
};

async function saveLyrics(tid, body) {
  const request = ++lyricRequest;
  try {
    const res = await api(`/api/tracks/${tid}/lyrics`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (state.currentTrackId !== tid || request !== lyricRequest) return;
    state.lyrics = res.lines || [];
    state.lyricSource = res.source || "自定义歌词";
    state.activeLyricIdx = -1;
    $("lyricPasteBar").style.display = "none";
    $("lyricSearchBar").style.display = "none";
    $("lyricPasteInput").value = "";
    renderLyricsDOM();
    syncLyricsProgress(audio.currentTime || 0, true);
    showToast(`已保存 ${state.lyrics.length} 句 · ${state.lyricSource}`);
  } catch (err) {
    if (state.currentTrackId !== tid || request !== lyricRequest) return;
    showToast(`保存失败：${err.message || "格式无效"}`);
    if (!state.lyrics.length) renderLyricsDOM("暂未匹配到时间轴歌词");
  }
}

// Favorites Importer & Clean Names Bindings
$("openFavImportBtn").onclick = openFavImportModal;
$("topFavImportBtn").onclick = openFavImportModal;
$("topQuickLinkBtn").onclick = () => openImportModal();
$("closeFavImportModalBtn").onclick = () => ($("favImportModal").style.display = "none");
$("favImportModal").onclick = (e) => { if (e.target === $("favImportModal")) $("favImportModal").style.display = "none"; };
$("favSelectAll").addEventListener("change", (e) => {
  document.querySelectorAll(".fav-cb").forEach((cb) => (cb.checked = e.target.checked));
});
$("favLoadMoreBtn").onclick = () => loadFavFolderItems(favCurrentFolderId, favCurrentFolderName, favCurrentPage + 1, true);
$("favConfirmBtn").onclick = async () => {
  const cbs = [...document.querySelectorAll(".fav-cb:checked")];
  if (!cbs.length) return showToast("请至少勾选 1 首视频");
  const selected = cbs.map((cb) => favImportItems[Number(cb.dataset.idx)]);
  const createPl = $("favCreatePl").checked;
  const button = $("favConfirmBtn");
  button.disabled = true;
  button.textContent = `正在导入 ${selected.length} 首…`;
  try {
    const data = await api("/api/tracks/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        items: selected,
        newPlaylistName: createPl ? favCurrentFolderName.slice(0, 28) : null,
      }),
    });
    $("favImportModal").style.display = "none";
    await loadLibrary();
    if (data.playlist) switchView(data.playlist.id);
    const reused = data.reused || 0;
    showToast(`新增 ${data.added.length - reused} 首，复用 ${reused} 首，失败 ${data.failed || 0} 首`);
  } catch (err) {
    showToast(err.message);
  } finally {
    button.disabled = false;
    button.textContent = "确认导入";
  }
};

$("heroCleanNamesBtn").onclick = async () => {
  const visibleIds = getVisibleTracks().map((t) => t.id);
  if (!visibleIds.length) return;
  const res = await api("/api/tracks/clean_names", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ids: visibleIds }),
  });
  await loadLibrary();
  showToast(res.changed ? `已自动洗净 ${res.changed} 首曲目的歌名与歌手` : "当前列表歌名已经很干净啦");
};
$("editTrackTitleInput").addEventListener("keydown", (e) => { if (e.key === "Enter") $("confirmEditTrackBtn").click(); });
$("editTrackArtistInput").addEventListener("keydown", (e) => { if (e.key === "Enter") $("confirmEditTrackBtn").click(); });
$("sheetEditTitleBtn").onclick = () => {
  const track = state.tracks.find((t) => t.id === state.currentTrackId);
  if (track) openEditTrackModal(track);
};

// Shortcuts & Global Paste
window.addEventListener("keydown", (e) => {
  const tag = (e.target.tagName || "").toLowerCase();
  if (tag === "input" || tag === "textarea") return;
  if (e.key === "Escape" && $("ctxMenu").style.display !== "none") {
    $("ctxMenu").style.display = "none";
    return;
  }
  if (e.key === "Escape" && state.sheetOpen) { state.sheetOpen = false; renderSheet(); return; }
  if (e.code === "Space") { e.preventDefault(); togglePlayPause(); }
  else if (e.code === "ArrowRight" && e.altKey) { e.preventDefault(); playNext(true); }
  else if (e.code === "ArrowLeft" && e.altKey) { e.preventDefault(); playPrev(); }
  else if (e.code === "ArrowRight" && audio.duration) seekWithinTrack(playbackWindow().position + 5);
  else if (e.code === "ArrowLeft" && audio.duration) seekWithinTrack(playbackWindow().position - 5);
  else if (e.code === "ArrowUp") { e.preventDefault(); const v = Math.min(1, audio.volume + 0.05); audio.volume = v; $("volumeSlider").value = v; saveSettings({ volume: v }); }
  else if (e.code === "ArrowDown") { e.preventDefault(); const v = Math.max(0, audio.volume - 0.05); audio.volume = v; $("volumeSlider").value = v; saveSettings({ volume: v }); }
  else if (e.key.toLowerCase() === "f") toggleSheet();
  else if (e.key.toLowerCase() === "m") $("muteBtn").click();
});

window.addEventListener("paste", (e) => {
  const tag = (e.target.tagName || "").toLowerCase();
  if (tag === "input" || tag === "textarea") return;
  const text = (e.clipboardData || window.clipboardData)?.getData("text") || "";
  if (looksLikeVideoInput(text)) { e.preventDefault(); quickResolveAndPlay(text); }
});

// Sidebar credits copy popover
(() => {
  const btn = $("sidebarCreditsBtn");
  const pop = $("creditsPopover");
  if (!btn || !pop) return;
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    pop.style.display = pop.style.display === "none" ? "flex" : "none";
  });
  pop.querySelectorAll(".cp-item").forEach((item) => {
    item.addEventListener("click", async (e) => {
      e.stopPropagation();
      const url = item.dataset.url || "";
      if (url) {
        pop.style.display = "none";
        openInUserBrowser(url);
        return;
      }
      const val = item.dataset.copy || "";
      const lbl = item.dataset.label || "";
      try {
        await navigator.clipboard.writeText(val);
      } catch (_) {
        const ta = document.createElement("textarea");
        ta.value = val;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      }
      pop.style.display = "none";
      showToast(`已复制${lbl}：${val}`);
    });
  });
  document.addEventListener("click", (e) => {
    if (pop.style.display !== "none" && !pop.contains(e.target) && e.target !== btn) {
      pop.style.display = "none";
    }
  });
})();

loadLibrary().then(restoreQueue).catch((err) => {
  $("heroTitle").textContent = "无法读取曲库";
  $("heroSub").textContent = err.message;
  window.alert(err.message);
});
