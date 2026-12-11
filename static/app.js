const $ = (id) => document.getElementById(id);

const state = {
  videos: [],
  skipFiles: new Set(),
  scripts: [],
  subtitleMode: "auto",
  autoAvailable: null,
  scriptInfo: [],
  music: null,
  jobId: null,
  timer: null,
  cues: [],
  originalCues: [],
  reviewIssues: [],
  batchId: null,
  batchTimer: null,
  fromBatch: false,
  batchMode: false,
  groupSize: 4,
  downloadNames: new Map(),
  renameTarget: null,
  renameSaving: false,
  busy: false,
  reviewJobId: null,
  reviewLimits: { line_max_chars: 10, cue_min_duration: 0.35, cue_min_gap: 0.1, cue_max_cps: 9, cue_max_hold: 7 },
  reviewWindows: [],
  reviewDuration: 0,
  reviewSeeking: false,
  reviewSync: {},
  reviewQuery: "",
  reviewOnlyIssues: false,
  reviewActive: null,
  reviewCueLock: null,
  cueCarets: new Map(),
  reviewFirstPaint: false,
  reviewSourceReady: false,
  rowIssues: [],
  cueTimeTouched: new Set(),
  historyJobs: [],
  historyPage: 0,
  historyLimit: 10,
  historyStatus: "all",
  historyTimer: null,
  historyRequest: 0,
  historyController: null,
  batchNotified: null,
  monitor: null,
  historyActive: 0,
  historyQuery: "",
  historyCache: new Map(),
  selectedJobs: new Set(),
  searchTimer: null,
  deleteTargets: [],
  deleteBusy: false,
  clipRevision: 0,
  jobRetries: 0,
  batchRetries: 0,
};

const reducedMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
const scrollBehavior = () => reducedMotion() ? "instant" : "smooth";

function openDialog(id) {
  const dialog = $(id);
  if (dialog.open || dialog.classList.contains("is-closing")) return false;
  dialog._opener = document.activeElement;
  dialog._returnJob = dialog._opener?.closest(".history-record")?.dataset.jobId;
  dialog._returnLabel = dialog._opener?.textContent;
  dialog.showModal();
  return true;
}

function closeDialog(id) {
  const dialog = $(id);
  if (!dialog.open || dialog.classList.contains("is-closing")) return;
  dialog.classList.add("is-closing");
  setTimeout(() => {
    dialog.close();
    dialog.classList.remove("is-closing");
  }, reducedMotion() ? 0 : 140);
}

for (const id of ["renameDialog", "deleteDialog", "configModal", "transcriptDialog"]) {
  const dialog = $(id);
  const canClose = () => id === "renameDialog" ? !state.renameSaving : id === "deleteDialog" ? !state.deleteBusy : true;
  dialog.addEventListener("cancel", (event) => { event.preventDefault(); if (canClose()) closeDialog(id); });
  let backdropDown = false;
  const outside = (event) => {
    const rect = dialog.getBoundingClientRect();
    return event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom;
  };
  dialog.addEventListener("pointerdown", (event) => { backdropDown = event.target === dialog && outside(event); });
  dialog.addEventListener("click", (event) => {
    if (backdropDown && event.target === dialog && outside(event) && canClose()) closeDialog(id);
    backdropDown = false;
  });
  dialog.addEventListener("close", () => {
    let target = dialog._opener;
    if (!target?.isConnected && dialog._returnJob) {
      const row = [...document.querySelectorAll(".history-record")].find((el) => el.dataset.jobId === dialog._returnJob);
      target = row && [...row.querySelectorAll("button")].find((el) => el.textContent === dialog._returnLabel);
    }
    if (!target?.isConnected || target.disabled) target = $("historyRefresh");
    target.focus({ preventScroll: true });
  });
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[char]));
}

function naturalCompare(a, b) {
  const parse = (s) => s.split(/(\d+)/).map((p) => (/^\d+$/.test(p) ? Number(p) : p.toLowerCase()));
  const pa = parse(a.name);
  const pb = parse(b.name);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    if (pa[i] === undefined) return -1;
    if (pb[i] === undefined) return 1;
    if (pa[i] < pb[i]) return -1;
    if (pa[i] > pb[i]) return 1;
  }
  return 0;
}

function toast(message, isError = false) {
  const el = $("toast");
  $("toastMessage").textContent = message;
  el.setAttribute("role", isError ? "alert" : "status");
  el.setAttribute("aria-live", isError ? "assertive" : "polite");
  $("toastClose").tabIndex = 0;
  el.className = `toast show${isError ? " err" : ""}`;
  clearTimeout(toast._t);
  toast._remaining = isError ? 6500 : 3500;
  toast._start = Date.now();
  toast._t = setTimeout(hideToast, toast._remaining);
}

function hideToast() {
  clearTimeout(toast._t); $("toast").classList.remove("show"); $("toastClose").tabIndex = -1;
  if (document.activeElement === $("toastClose")) $("manageRecordsBtn").focus({ preventScroll: true });
}
$("toastClose").addEventListener("click", hideToast);
const pauseToast = () => { clearTimeout(toast._t); toast._remaining = Math.max(0, toast._remaining - (Date.now() - toast._start)); };
const resumeToast = () => { clearTimeout(toast._t); toast._start = Date.now(); toast._t = setTimeout(hideToast, Math.max(800, toast._remaining || 0)); };
$("toast").addEventListener("mouseenter", pauseToast);
$("toast").addEventListener("mouseleave", resumeToast);
$("toast").addEventListener("focusin", pauseToast);
$("toast").addEventListener("focusout", resumeToast);

document.addEventListener("pointerdown", (event) => {
  const button = event.target.closest("button, a.bg-act");
  if (!button || button.disabled || event.button !== 0 || reducedMotion()) return;
  button.querySelector(".press-wave")?.remove();
  const rect = button.getBoundingClientRect();
  const wave = document.createElement("span"); wave.className = "press-wave"; wave.setAttribute("aria-hidden", "true");
  wave.style.left = `${event.clientX - rect.left}px`; wave.style.top = `${event.clientY - rect.top}px`;
  button.appendChild(wave); setTimeout(() => wave.remove(), 500);
});

// 与后端 server.py::clip_has_own_subtitle 保持同一套规则：
// 显式跳过标记 + 文件名含「字幕」且不是否定写法。
const SKIP_CLIP_MARK = /\[\s*skip\s*\]|\(\s*skip\s*\)|【\s*跳过\s*】|（\s*跳过\s*）|\(\s*跳过\s*\)|\[\s*跳过\s*\]/i;
const NO_SUBTITLE_MARK = /(无|去|除|去除|清除|不要|不带|未|没|非)\s*字幕/g;

function hasOwnSubtitleMark(name) {
  if (SKIP_CLIP_MARK.test(name)) return true;
  return /字幕/.test(name.replace(NO_SUBTITLE_MARK, ""));
}

function renderClips() {
  state.clipRevision += 1;
  const box = $("clips");
  const ordered = [...state.videos].sort(naturalCompare);
  box.innerHTML = "";
  ordered.forEach((file, index) => {
    const el = document.createElement("div");
    const skipped = state.skipFiles.has(file);
    el.className = `clip${skipped ? " is-skip" : ""}`;
    el.style.animationDelay = `${Math.min(index * 30, 180)}ms`;
    el.innerHTML = `
      <span class="clip-idx">${index + 1}</span>
      <span class="clip-name" title="${escapeHtml(file.name)}">${escapeHtml(file.name)}</span>
      <button class="clip-del" title="移除" aria-label="移除 ${escapeHtml(file.name)}">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18"></path></svg>
      </button>
      <button class="clip-skip" aria-pressed="${skipped}" title="这一段原视频已经带字幕 我们的字幕不再烧进去">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="14" rx="3"></rect><path d="M7 15h4M13 15h4M7 11h2M11 11h6"></path></svg>
        <span>${skipped ? "自带字幕" : "标记自带字幕"}</span>
      </button>`;
    el.querySelector(".clip-del").onclick = () => {
      const hadFocus = el.contains(document.activeElement);
      state.videos = state.videos.filter((f) => f !== file);
      state.skipFiles.delete(file);
      syncStart();
      const revision = ++state.clipRevision;
      el.classList.add("clip-out");
      el.inert = true;
      setTimeout(() => {
        if (revision !== state.clipRevision) { el.remove(); return; }
        renderClips();
        if (hadFocus) ($("clips").children[Math.min(index, state.videos.length - 1)]?.querySelector(".clip-del") || $("videoZone")).focus({ preventScroll: true });
      }, reducedMotion() ? 0 : 150);
    };
    el.querySelector(".clip-skip").onclick = () => {
      if (state.skipFiles.has(file)) {
        state.skipFiles.delete(file);
      } else {
        state.skipFiles.add(file);
      }
      const button = el.querySelector(".clip-skip");
      const skipped = state.skipFiles.has(file);
      el.classList.toggle("is-skip", skipped);
      button.setAttribute("aria-pressed", String(skipped));
      button.querySelector("span").textContent = skipped ? "自带字幕" : "标记自带字幕";
      $("skipHint").hidden = !state.skipFiles.size;
      $("skipHint").textContent = `已标记 ${state.skipFiles.size} 段自带字幕，这些片段不烧字幕。`;
    };
    box.appendChild(el);
  });
  const hint = $("skipHint");
  if (hint) {
    const count = state.skipFiles.size;
    hint.hidden = count === 0;
    hint.textContent = `已标记 ${count} 段自带字幕 这些片段不烧字幕 其余照常烧录`;
  }
  syncStart();
}

function syncStart() {
  const batch = state.batchMode;
  const size = state.groupSize;
  const groups = Math.ceil(state.videos.length / size);
  const remainder = state.videos.length % size;
  // 字幕来源固定为自动识别，不再提供台词 TXT 模式。
  const minimum = batch ? size : 1;
  const problem = state.autoAvailable === false ? "请重新启动工作台服务并刷新页面，以启用自动识别模式。"
    : state.autoAvailable === null ? "正在确认自动识别服务，请稍候。"
    : batch && state.videos.length > size && remainder === 1 ? "末组只有 1 段，请调整每组段数或补充素材。" : "";
  $("uploadFeedback").hidden = !problem;
  $("uploadFeedback").textContent = problem;
  $("clearMusicBtn").hidden = !state.music;
  $("uploadCount").textContent = state.videos.length
    ? `${state.videos.length} 段素材 · ${formatSize(state.videos.reduce((sum, file) => sum + file.size, 0))}`
    : "尚未添加素材";
  $("batchHint").textContent = `共 ${groups} 组${remainder && state.videos.length >= size ? ` · 末组 ${remainder} 段` : ""}`;
  $("startBtn").disabled = state.busy || !!problem || state.videos.length < minimum;
  $("startBtn").querySelector(".btn-label").textContent = state.busy ? "正在处理…" : batch ? "开始批量" : "识别并生成";
  $("reviewRecognition").disabled = state.busy;
  $("asrReviewNote").classList.toggle("is-warn", !$("reviewRecognition").checked);
  $("videoHint").textContent = "可选一段或多段视频，按原声生成字幕";
  for (const option of $("groupSeg").querySelectorAll("[data-size]")) {
    option.hidden = false;
    option.classList.toggle("active", Number(option.dataset.size) === size);
    option.setAttribute("aria-pressed", String(Number(option.dataset.size) === size));
  }
  $("batchToggle").disabled = state.busy;
  $("batchToggle").classList.toggle("active", batch);
  $("batchToggle").setAttribute("aria-pressed", String(batch));
  $("batchTray").hidden = !batch;
  renderBatchPlan();
  $("startBtn").classList.toggle("is-loading", state.busy);
  $("startBtn").setAttribute("aria-busy", String(state.busy));
  $("startBtn").title = state.busy ? "正在处理当前任务" : problem || ($("startBtn").disabled ? `请至少添加 ${minimum} 段视频` : "开始合成（Ctrl + Enter）");
  $("resetBtn").disabled = !state.videos.length && !state.music;
  renderScriptMap();
}

$("reviewRecognition").addEventListener("change", syncStart);

function renderBatchPlan() {
  const plan = $("batchPlan");
  plan.hidden = !state.batchMode || !state.videos.length;
  if (plan.hidden || !plan.open) return;

  const files = [...state.videos].sort(naturalCompare);
  const list = $("batchPlanList");
  list.replaceChildren();
  for (let offset = 0; offset < files.length; offset += state.groupSize) {
    const group = files.slice(offset, offset + state.groupSize);
    const row = document.createElement("li");
    const label = document.createElement("strong");
    label.textContent = `第 ${list.children.length + 1} 组 · ${group.length} 段`;
    if (group.length === 1 && state.groupSize > 1) row.classList.add("incomplete");
    const names = document.createElement("span");
    names.textContent = group.map(file => file.name).join(" → ");
    row.append(label, names);
    list.append(row);
  }
}
$("batchPlan").addEventListener("toggle", renderBatchPlan);

$("batchToggle").addEventListener("click", () => {
  state.batchMode = !state.batchMode;
  syncStart();
  toast(state.batchMode ? "已开启批量模式" : "已切回单条模式");
});

$("groupSeg").addEventListener("click", (event) => {
  const btn = event.target.closest("[data-size]");
  if (!btn) return;
  $("groupSeg").querySelectorAll(".seg-btn").forEach((el) => el.classList.remove("active"));
  btn.classList.add("active");
  state.groupSize = Number(btn.dataset.size);
  syncStart();
});

function bindDrop(zone, input, onFiles) {
  zone.addEventListener("click", (event) => { if (event.target !== input) input.click(); });
  zone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      input.click();
    }
  });
  input.addEventListener("change", () => {
    onFiles([...input.files]);
    input.value = "";
  });
  let dragDepth = 0;
  zone.addEventListener("dragenter", (event) => { event.preventDefault(); dragDepth += 1; zone.classList.add("drag"); });
  zone.addEventListener("dragover", (event) => { event.preventDefault(); event.dataTransfer.dropEffect = "copy"; });
  zone.addEventListener("dragleave", (event) => { event.preventDefault(); if (--dragDepth <= 0) { dragDepth = 0; zone.classList.remove("drag"); } });
  zone.addEventListener("drop", (event) => { event.preventDefault(); dragDepth = 0; zone.classList.remove("drag"); onFiles([...event.dataTransfer.files]); });
  window.addEventListener("dragend", () => { dragDepth = 0; zone.classList.remove("drag"); });
}

for (const type of ["dragover", "drop"]) document.addEventListener(type, (event) => {
  if ([...event.dataTransfer?.types || []].includes("Files")) event.preventDefault();
});

bindDrop($("videoZone"), $("videoInput"), (files) => {
  const videos = files.filter((f) => f.type.startsWith("video/") || /\.(mp4|mov|mkv|avi|webm|m4v|ts|mts)$/i.test(f.name));
  if (!videos.length) return toast("请拖入视频文件", true);
  const accepted = [];
  let duplicates = 0, conflicts = 0;
  for (const file of videos) {
    const previous = [...state.videos, ...accepted].find((item) => item.name.toLowerCase() === file.name.toLowerCase());
    if (previous) {
      if (previous.size === file.size && previous.lastModified === file.lastModified) duplicates += 1;
      else conflicts += 1;
    } else accepted.push(file);
  }
  state.videos.push(...accepted);
  const marked = accepted.filter((f) => hasOwnSubtitleMark(f.name));
  marked.forEach((f) => state.skipFiles.add(f));
  renderClips();
  toast(`已添加 ${accepted.length} 段${duplicates ? ` · 跳过 ${duplicates} 个重复文件` : ""}${conflicts ? ` · ${conflicts} 个同名素材请先改名` : ""}`, conflicts > 0);
});

function parseEpisodeNumber(name) {
  const stem = name.replace(/\.[^.]+$/, "").trim();
  const named = stem.match(/第\s*(\d+)\s*集/);
  if (named) return Number(named[1]);
  if (/^\d+$/.test(stem)) return Number(stem);
  const numbers = stem.match(/\d+/g) || [];
  if (numbers.length === 1) return Number(numbers[0]);
  return null;
}

async function renderScriptMap() {
  const revision = state.scriptRevision = (state.scriptRevision || 0) + 1;
  const box = $("scriptMap");
  const files = state.scripts;
  if (state.subtitleMode === "auto" || !state.batchMode || files.length < 2) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }

  const size = state.groupSize;
  const groups = Math.ceil(state.videos.length / size);
  const rows = [];
  let bad = 0;

  for (const file of files) {
    const cached = state.scriptInfo.find((s) => s.file === file);
    let info = cached;
    if (!info) {
      let lines = 0;
      try {
        const text = await file.text();
        lines = text.split(/\r?\n/).filter((l) => l.trim()).length;
      } catch (error) {
        lines = -1;
      }
      if (revision !== state.scriptRevision) return;
      info = { file, number: parseEpisodeNumber(file.name), lines };
      state.scriptInfo.push(info);
    }
    rows.push(info);
  }

  rows.sort((a, b) => (a.number === null ? 9999 : a.number) - (b.number === null ? 9999 : b.number));

  box.innerHTML =
    `<div class="map-head">台词与分组对应</div>` +
    rows
      .map((r) => {
        const ok = r.number !== null && r.lines > 0;
        if (!ok) bad += 1;
        const label = r.number === null ? "集号无法识别" : `第 ${r.number} 组`;
        return `<div class="map-row${ok ? "" : " map-bad"}">
          <span class="map-group">${label}</span>
          <span class="map-arrow">←</span>
          <span class="map-file" title="${escapeHtml(r.file.name)}">${escapeHtml(r.file.name)}</span>
          <span class="map-lines">${r.lines > 0 ? r.lines + " 行" : "空文件"}</span>
        </div>`;
      })
      .join("") +
    `<p class="map-note${bad ? " map-warn" : ""}">${
      bad
        ? `有 ${bad} 个文件需要处理：集号无法识别或内容为空`
        : `文件数 ${files.length} / 组数 ${groups}${files.length === groups ? " 匹配" : " 不匹配"}`
    }</p>`;

  box.hidden = false;
}

for (const [card, input] of [["scriptCard", "scriptInput"], ["musicCard", "musicInput"]]) {
  $(card).addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      $(input).click();
    }
  });
}
$("scriptInput").addEventListener("change", async () => {
  const files = [...$("scriptInput").files].filter((f) => f.name);
  if (!files.length) return;
  state.scripts = files;
  state.scriptInfo = [];
  const one = files.length === 1;
  $("scriptName").textContent = one ? files[0].name : `${files.length} 个文件`;
  $("scriptCard").classList.add("filled");
  toast(one ? "台词文件已就绪" : `已选 ${files.length} 个台词文件`);
  await renderScriptMap();
  syncStart();
});

$("musicInput").addEventListener("change", () => {
  const file = $("musicInput").files[0];
  if (!file) return;
  state.music = file;
  $("musicName").textContent = file.name;
  $("musicCard").classList.add("filled");
  syncStart();
  toast("背景音乐已替换");
});

$("clearScriptBtn").addEventListener("click", () => {
  state.scripts = []; state.scriptInfo = []; $("scriptInput").value = "";
  $("scriptName").textContent = "选择 TXT，批量时可每集一个";
  $("scriptCard").classList.remove("filled"); syncStart();
});
$("clearMusicBtn").addEventListener("click", () => {
  state.music = null; $("musicInput").value = ""; $("musicName").textContent = "默认：恨爱交加";
  $("musicCard").classList.remove("filled"); syncStart();
});

function showPanel(id) {
  const el = $(id);
  const wasHidden = el.hidden;
  el.hidden = false;
  if (wasHidden) { el.classList.remove("show"); void el.offsetWidth; el.classList.add("show"); }
  el.scrollIntoView({ behavior: scrollBehavior(), block: "nearest" });
}



function downloadNameFor(job) {
  return state.downloadNames.get(job.id || job.job_id) || job.download_name ||
    (job.index ? `第${String(job.index).padStart(2, "0")}组.mp4` : "合成视频.mp4");
}

function updateDownloadName(jobId, filename) {
  state.downloadNames.set(jobId, filename);
  if (state.historyCache.has(jobId)) state.historyCache.get(jobId).download_name = filename;
  document.querySelectorAll(".batch-group").forEach((row) => {
    if (row.dataset.jobId !== jobId) return;
    const label = row.querySelector(".bg-filename");
    if (label) { label.textContent = filename; label.title = filename; }
    const link = row.querySelector("a[download]");
    if (link) { link.download = filename; link.setAttribute("aria-label", `下载 ${filename}`); }
  });
  document.querySelectorAll(".history-record").forEach((row) => {
    if (row.dataset.jobId !== jobId) return;
    const label = row.querySelector(".history-name");
    label.textContent = filename; label.title = filename;
    row.querySelector(".record-check")?.setAttribute("aria-label", `选择 ${filename}`);
    const link = row.querySelector("a[download]");
    if (link) { link.download = filename; link.setAttribute("aria-label", `下载 ${filename}`); }
  });
}

function setBusy(busy) {
  state.busy = busy;
  $("confirmBtn").disabled = busy;
  syncStart();
}

function openRename(jobId, filename) {
  state.renameTarget = jobId;
  $("renameInput").value = filename.replace(/\.mp4$/i, "");
  $("renameInput").removeAttribute("aria-invalid");
  $("renameError").hidden = true;
  if (!openDialog("renameDialog")) return;
  $("renameInput").focus();
  $("renameInput").select();
}

function closeRename() {
  if (!state.renameSaving) closeDialog("renameDialog");
}



$("renameCancel").addEventListener("click", closeRename);
$("renameClose").addEventListener("click", closeRename);
$("renameDialog").addEventListener("cancel", (event) => {
  if (state.renameSaving) event.preventDefault();
});
$("renameDialog").addEventListener("close", () => { state.renameTarget = null; });
$("renameInput").addEventListener("input", () => {
  $("renameInput").removeAttribute("aria-invalid");
  $("renameError").hidden = true;
});
$("renameForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (state.renameSaving || !state.renameTarget || $("renameDialog").classList.contains("is-closing")) return;
  const jobId = state.renameTarget;
  state.renameSaving = true;
  $("renameSave").disabled = true;
  $("renameSave").textContent = "正在保存…";
  $("renameSave").classList.add("is-loading");
  $("renameInput").readOnly = true;
  $("renameDialog").setAttribute("aria-busy", "true");
  try {
    const response = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/download-name`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: $("renameInput").value }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "名称保存失败，请重试");
    updateDownloadName(jobId, data.download_name);
    refreshHistory();
    closeDialog("renameDialog");
    toast("下载名称已保存");
  } catch (error) {
    $("renameError").textContent = error.message;
    $("renameError").hidden = false;
    $("renameInput").setAttribute("aria-invalid", "true");
    $("renameInput").focus();
  } finally {
    state.renameSaving = false;
    $("renameSave").disabled = false;
    $("renameSave").textContent = "保存名称";
    $("renameSave").classList.remove("is-loading");
    $("renameInput").readOnly = false;
    $("renameDialog").removeAttribute("aria-busy");
  }
});

$("manageRecordsBtn").addEventListener("click", () => showPanel("historyPanel"));
$("batchRecordsBtn").addEventListener("click", () => showPanel("historyPanel"));

$("processingRetry").addEventListener("click", () => { if (state.monitor?.type === "job") poll(0); });

function setStage(stage, progress) {
  $("stageText").textContent = stage;
  $("pctText").textContent = `${progress}%`;
  $("barFill").style.width = `${progress}%`;
  $("barFill").parentElement.setAttribute("aria-valuenow", Math.max(0, Math.min(100, Number(progress) || 0)));
  const passed = ["探测素材", "拼接视频", "生成字幕时间轴", "烧录字幕", "混入背景音乐"];
  const currentIndex = passed.indexOf(stage);
  document.querySelectorAll("#steps li").forEach((li) => {
    const index = passed.indexOf(li.dataset.step);
    li.classList.toggle("active", index === currentIndex);
    li.classList.toggle("passed", index < currentIndex || stage === "完成");
  });
}

function appendSkipClips(form) {
  const names = [...state.skipFiles].map((f) => f.name);
  if (names.length) form.append("skip_clips", JSON.stringify(names));
}

function appendSubtitleOptions(form) {
  form.append("subtitle_mode", "auto");
  if ($("reviewRecognition").checked) form.append("review_recognition", "true");
}

function uploadForm(url, form, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest(); xhr.open("POST", url); xhr.responseType = "json";
    xhr.upload.onprogress = (event) => { if (event.lengthComputable) onProgress(Math.round(event.loaded / event.total * 100), event.loaded, event.total); };
    xhr.onload = () => {
      const data = xhr.response;
      if (xhr.status >= 200 && xhr.status < 300 && data) resolve(data);
      else reject(new Error(typeof data?.detail === "string" ? data.detail : "上传失败，请检查素材后重试"));
    };
    xhr.onerror = () => reject(new Error("上传连接中断，请先在处理记录确认任务状态后重试"));
    xhr.onabort = () => reject(new Error("上传已取消")); xhr.send(form);
  });
}

async function startBatch() {
  if ($("startBtn").disabled || state.busy || state.videos.length < state.groupSize) return;
  setBusy(true);
  state.monitor = { type: "submit" };
  state.batchNotified = null;
  const size = state.groupSize;
  const form = new FormData();
  [...state.videos].sort(naturalCompare).forEach((file) => form.append("videos", file));
  appendSubtitleOptions(form);
  if (state.music) form.append("music", state.music);
  form.append("group_size", String(size));
  appendSkipClips(form);

  showPanel("batchPanel");
  $("batchList").innerHTML = "";
  $("batchMeta").textContent = "正在建立分组";
  $("batchStats").innerHTML = "";

  try {
    const data = await uploadForm("/api/batches", form, (percent, loaded, total) => {
      $("batchMeta").textContent = `上传 ${percent}% · ${formatSize(loaded)} / ${formatSize(total)}`;
    });
    state.batchId = data.batch_id;
    state.monitor = { type: "batch", id: data.batch_id };
    refreshHistory();
    $("batchMeta").textContent = `共 ${data.groups} 组 每组 ${data.group_size} 段`;
    pollBatch();
  } catch (error) {
    setBusy(false);
    state.monitor = null;
    $("batchMeta").textContent = error.message;
    toast(error.message, true);
  }
}

function batchGroupRow(group) {
  const row = document.createElement("div");
  row.className = `batch-group bg-${group.status}`;
  const labels = { queued: "排队中", running: group.stage || "处理中", done: "已完成", review: "待校对", error: "失败" };
  const progress = Math.max(0, Math.min(100, Number(group.progress) || 0));
  row.innerHTML = `<span class="bg-idx">${String(group.index).padStart(2, "0")}</span><span class="bg-main"><span class="bg-status">${escapeHtml(labels[group.status] || group.status)}</span><span class="bg-bar"><span class="bg-bar-fill" style="width:${progress}%"></span></span></span><span class="bg-pct">${progress}%</span>`;
  return row;
}

function pollBatch(delay = 2000) {
  clearTimeout(state.batchTimer);
  const batchId = state.batchId;
  state.batchTimer = setTimeout(async () => {
    try {
      const response = await fetch(`/api/batches/${encodeURIComponent(batchId)}`, { signal: AbortSignal.timeout(15000) });
      const data = await response.json();
      if (state.batchId !== batchId) return;
      if (!response.ok) throw Object.assign(new Error(data.detail || "批次读取失败"), { status: response.status });
      state.batchRetries = 0;

      const list = $("batchList");
      list.innerHTML = "";
      data.groups.forEach((group) => list.appendChild(batchGroupRow(group)));

      $("batchStats").innerHTML = [
        `<span class="sum-chip sum-ok">完成 ${data.done}</span>`,
        data.blocked ? `<span class="sum-chip sum-high">待处理 ${data.blocked}</span>` : "",
        data.failed ? `<span class="sum-chip sum-med">失败 ${data.failed}</span>` : "",
        data.running ? `<span class="sum-chip sum-low">进行中 ${data.running}</span>` : "",
      ].join("");

      if (data.running > 0) {
        $("batchMeta").textContent = `共 ${data.total} 组 · 正在处理 ${data.running} 组`;
        pollBatch();
      } else {
        const own = state.monitor?.type === "batch" && state.monitor.id === batchId;
        if (own) { setBusy(false); state.monitor = null; }
        $("batchMeta").textContent =
          `共 ${data.total} 组 · 完成 ${data.done} · 待处理 ${data.blocked} · 失败 ${data.failed}`;
        if (own && state.batchNotified !== batchId) {
          state.batchNotified = batchId;
          toast(data.blocked ? `有 ${data.blocked} 组需要处理` : "批量完成");
        }
        refreshHistory();
      }
    } catch (error) {
      if (state.batchId !== batchId) return;
      if (error.status === 404) {
        if (state.monitor?.type === "batch" && state.monitor.id === batchId) { setBusy(false); state.monitor = null; }
        $("batchMeta").textContent = "批次已不存在，可在处理记录中查看其他任务。";
        state.batchId = null; return;
      }
      state.batchRetries += 1;
      $("batchMeta").textContent = "暂时无法获取进度，正在自动重连…";
      pollBatch(Math.min(8000, 1500 * state.batchRetries));
    }
  }, delay);
}

function formatSize(bytes) {
  if (!bytes) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1073741824) return `${(bytes / 1048576).toFixed(1)} MB`;
  return `${(bytes / 1073741824).toFixed(1)} GB`;
}

async function refreshDisk() {
  try {
    const data = await fetch("/api/disk").then((r) => r.json());
    const text = `中间文件 ${formatSize(data.jobs_bytes)} · 成片 ${formatSize(data.outputs_bytes)}`;
    document.querySelectorAll("[data-disk]").forEach((el) => {
      el.textContent = text;
    });
  } catch (error) {
    /* 磁盘占用只是提示 取不到就不显示 */
  }
}

refreshDisk();

$("batchRefresh").addEventListener("click", () => {
  if (state.batchId) pollBatch(0);
});

async function start() {
  if ($("startBtn").disabled || state.busy) return;
  if (state.batchMode) return startBatch();
  setBusy(true);
  state.monitor = { type: "submit" };

  const form = new FormData();
  const subtitleSource = "自动识别视频对白";
  [...state.videos].sort(naturalCompare).forEach((file) => form.append("videos", file));
  appendSubtitleOptions(form);
  if (state.music) form.append("music", state.music);
  appendSkipClips(form);

  showPanel("progressPanel");
  $("spinner").className = "spinner";
  $("sourceText").textContent = `字幕来源 · ${subtitleSource}`;
  setStage("排队中", 0);

  try {
    const data = await uploadForm("/api/jobs", form, (percent, loaded, total) => {
      setStage("上传素材", Math.min(4, percent * 0.04)); $("pctText").textContent = `上传 ${percent}%`;
      $("sourceText").textContent = `${formatSize(loaded)} / ${formatSize(total)}`;
    });
    $("sourceText").textContent = `字幕来源 ${subtitleSource}`; setStage("排队中", 4);
    state.jobId = data.job_id;
    state.monitor = { type: "job", id: data.job_id };
    refreshHistory();
    poll();
  } catch (error) {
    fail(error.message);
  }
}

function fail(message) {
  setBusy(false);
  state.monitor = null;
  $("processingNotice").hidden = true;
  $("spinner").className = "spinner error";
  $("stageText").textContent = "合成失败";
  $("sourceText").textContent = message;
  $("progressPanel").classList.add("show");
  $("progressPanel").hidden = false;
  refreshHistory();
}

function poll(delay = 900) {
  clearTimeout(state.timer);
  const jobId = state.jobId;
  state.timer = setTimeout(async () => {
    try {
      const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`, { signal: AbortSignal.timeout(15000) });
      const job = await res.json();
      if (state.jobId !== jobId) return;
      if (state.monitor && (state.monitor.type !== "job" || state.monitor.id !== jobId)) return;
      if (!res.ok) throw Object.assign(new Error(job.detail || "任务读取失败"), { status: res.status });
      state.jobRetries = 0;
      $("processingNotice").hidden = true;
      if (job.status === "done") {
        setBusy(false);
        state.monitor = null;
        setStage("完成", 100);
        $("spinner").className = "spinner done";
        $("sourceText").textContent = "成片已生成，可在下方记录中下载或改名。";
        refreshHistory();
        toast("合成完成");
        state.fromBatch = false;
        return;
      }
      if (job.status === "error") {
        fail(job.error || "未知错误");
        return;
      }
      if (job.status === "review") {
        setBusy(false);
        state.monitor = null;
        setStage("待校对字幕", 75);
        $("spinner").className = "spinner paused";
        await loadReview(jobId);
        refreshHistory();
        return;
      }
      setStage(job.stage || "处理中", job.progress || 0);
      poll();
    } catch (error) {
      if (state.jobId !== jobId || state.monitor?.type !== "job" || state.monitor.id !== jobId) return;
      if (error.status === 404) { fail("任务已不存在，请刷新处理记录。"); return; }
      state.jobRetries += 1;
      $("processingNotice").hidden = false;
      poll(Math.min(8000, 1500 * state.jobRetries));
    }
  }, delay);
}

$("startBtn").addEventListener("click", start);

$("resetBtn").addEventListener("click", () => {
  state.videos = [];
  state.skipFiles.clear();
  state.scripts = [];
  state.scriptInfo = [];
  state.music = null;
  renderClips();
  $("scriptName").textContent = "选择 TXT，批量时可每集一个";
  $("musicName").textContent = "默认 恨爱交加";
  $("scriptCard").classList.remove("filled");
  $("musicCard").classList.remove("filled");
  $("videoInput").value = "";
  $("scriptInput").value = "";
  $("musicInput").value = "";
  showPanel("uploadPanel");
  toast("上传素材已清空，处理记录和成片保留");
});

// ---------------- 字幕校对 ----------------

const REVIEW_ISSUE_LABELS = {
  no_speech: "未检测到对白", short_cue: "时长较短", line_overflow: "超出单行",
  line_wrapped: "字幕换行", line_too_long: "字幕较长", dense: "间隔过密",
  too_fast: "阅读过快", beyond_duration: "超出片长", overlap: "时间重叠",
  too_long: "停留过久", cross_transition: "跨越转场", low_match: "台词匹配较低",
  low_coverage: "对白覆盖较低", empty: "字幕为空", invalid_time: "时间无效",
};

// 这些类型完全由文字和时间决定，改完就该重算。服务端带来的同名报告只在首次载入时参考，
// 之后的显示一律以本地重算为准，否则修好的问题会一直挂着。
const RECOMPUTED_ISSUE_TYPES = new Set([
  "short_cue", "line_overflow", "line_wrapped", "line_too_long", "dense",
  "too_fast", "beyond_duration", "overlap", "too_long", "cross_transition",
]);

const DEFAULT_REVIEW_LIMITS = {
  line_max_chars: 10, cue_min_duration: 0.35, cue_min_gap: 0.1, cue_max_cps: 9, cue_max_hold: 7,
};

function fmtTime(sec) {
  const s = Math.max(0, Number(sec) || 0);
  const m = Math.floor(s / 60);
  const rest = (s % 60).toFixed(2).padStart(5, "0");
  return `${m}:${rest}`;
}

// 与后端 strip_display_punctuation 保持一致：上屏文本不带标点，
// 但数字之间的小数点、千分位和连字符要留（12.5 不能变成 125，8-1 不能变成 81）。
// 不用后行断言，老版本 Safari 解析正则字面量会直接抛错、整份脚本失效。
function displayText(value) {
  let text = String(value ?? "").replace(/[，。！？、；：!?;:'"“”‘’「」『』《》〈〉（）()\[\]【】—…·]/g, "");
  text = text.replace(/[.,\-]+/g, (mark, offset, whole) => {
    const before = whole[offset - 1] || "";
    const after = whole[offset + mark.length] || "";
    return /\d/.test(before) && /\d/.test(after) ? mark : "";
  });
  text = text.replace(/[ \t]+/g, (space, offset, whole) => {
    const before = whole[offset - 1] || "";
    const after = whole[offset + space.length] || "";
    return /[^\x00-\x7f]/.test(before) && /[^\x00-\x7f]/.test(after) ? "" : space;
  });
  return text.replace(/[ \t]{2,}/g, " ").trim();
}

function cueChars(value) {
  return Array.from(displayText(value).replace(/\s+/g, "")).length;
}

// 阈值与后端 quality_check 同源（/review 返回 limits），改文字或时间后立即重算。
function computeLocalIssues(cues, duration, limits, windows) {
  const rows = cues.map(() => []);
  const add = (index, level, type, detail) => rows[index].push({ level, type, detail, cue: index + 1 });
  cues.forEach((cue, index) => {
    const start = Number(cue.start);
    const end = Number(cue.end);
    const chars = cueChars(cue.text);
    const span = end - start;
    // 标记为「不要」的行不写进 SRT，上屏相关的提醒对它没有意义；
    // 只保留会影响后端时间修复的时间问题。
    if (cue.skip) {
      if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end <= start) {
        add(index, "high", "invalid_time", "时间必须是从 0 秒起且结束晚于开始");
      }
      if (Number.isFinite(end) && duration > 0 && end > duration + 0.05) {
        add(index, "high", "beyond_duration", `结束于 ${end.toFixed(2)}s 超出片长 ${duration.toFixed(2)}s`);
      }
      if (Number.isFinite(start) && index > 0 && start < Number(cues[index - 1].end) - 0.01) {
        add(index, "high", "overlap", `起点 ${start.toFixed(2)}s 早于上一条结束 ${Number(cues[index - 1].end).toFixed(2)}s`);
      }
      return;
    }
    if (!displayText(cue.text)) add(index, "high", "empty", "字幕为空，出片前请补上文字或删除这一条");
    if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0) {
      add(index, "high", "invalid_time", "时间必须是从 0 秒起的数字");
    } else if (span <= 0) {
      add(index, "high", "invalid_time", "结束时间必须晚于开始时间");
    }
    if (span > 0 && span < limits.cue_min_duration) {
      add(index, "medium", "short_cue", `字幕时长 ${span.toFixed(2)}s 短于 ${limits.cue_min_duration}s`);
    }
    if (chars > limits.line_max_chars) {
      add(index, chars > limits.line_max_chars + 2 ? "medium" : "low", "line_overflow",
        `${chars} 字 超过单行 ${limits.line_max_chars} 字 字幕不折行会溢出画面两侧 建议拆成两条`);
    }
    if (span > 0 && chars / span > limits.cue_max_cps) {
      add(index, "high", "too_fast", `阅读速度 ${(chars / span).toFixed(1)} 字/秒 超过 ${limits.cue_max_cps} 字/秒`);
    }
    if (duration > 0 && end > duration + 0.05) {
      add(index, "high", "beyond_duration", `结束于 ${end.toFixed(2)}s 超出片长 ${duration.toFixed(2)}s`);
    }
    if (index > 0 && start < Number(cues[index - 1].end) - 0.01) {
      add(index, "high", "overlap", `起点 ${start.toFixed(2)}s 早于上一条结束 ${Number(cues[index - 1].end).toFixed(2)}s`);
    }
    if (span > limits.cue_max_hold) {
      add(index, "high", "too_long", `停留 ${span.toFixed(1)}s 超过 ${limits.cue_max_hold}s`);
    }
    if (index + 1 < cues.length) {
      const gap = Number(cues[index + 1].start) - end;
      if (gap >= 0 && gap < limits.cue_min_gap) add(index, "low", "dense", `与下一条间隔 ${gap.toFixed(2)}s 过小`);
    }
    for (const [from, to] of windows) {
      if (start < to && end > from) {
        add(index, "medium", "cross_transition", `字幕跨越闪黑转场 ${from.toFixed(2)}-${to.toFixed(2)}s`);
        break;
      }
    }
  });
  return rows;
}

function reviewRowIssues() {
  const rows = computeLocalIssues(state.cues, state.reviewDuration, state.reviewLimits, state.reviewWindows);
  // 语音命中、整体命中率、覆盖率依赖后端才有的词级数据，本地算不了，沿用服务端报告。
  // 改过时间的行不再显示「未检测到对白」——那条报告对应的是旧时间窗。
  for (const issue of state.reviewIssues) {
    if (RECOMPUTED_ISSUE_TYPES.has(issue.type) || !(issue.cue > 0)) continue;
    // 跳过的句子不上屏，服务端针对它的对齐报告不再展示。
    if (state.cues[issue.cue - 1]?.skip) continue;
    if (issue.type === "no_speech" && state.cueTimeTouched.has(issue.cue - 1)) continue;
    (rows[issue.cue - 1] ||= []).push(issue);
  }
  return rows;
}

function renderReviewSummary() {
  const all = (state.rowIssues || []).flat();
  const high = all.filter((i) => i.level === "high").length;
  const medium = all.filter((i) => i.level === "medium").length;
  const low = all.filter((i) => i.level === "low").length;
  const clipSkipped = state.cues.filter(isClipSkipped).length;
  const skipped = state.cues.filter((cue) => cue.skip && !isClipSkipped(cue)).length;
  let html = `<span class="sum-chip sum-ok">待校对 ${state.cues.length - clipSkipped} 条</span>`;
  if (clipSkipped) html += `<span class="sum-chip sum-clip" title="标记自带字幕的片段 已自动跳过 无需核对">片段自带 ${clipSkipped} 条</span>`;
  if (skipped) html += `<span class="sum-chip sum-skip">不要 ${skipped} 条 · 不上屏</span>`;
  if (high) html += `<span class="sum-chip sum-high">高危 ${high}</span>`;
  if (medium) html += `<span class="sum-chip sum-med">待查 ${medium}</span>`;
  if (low) html += `<span class="sum-chip sum-low">轻微 ${low}</span>`;
  if (!all.length) html += `<span class="sum-chip sum-ok">未发现问题</span>`;
  const sync = state.reviewSync || {};
  if (sync.applied) html += `<span class="sum-chip sum-ok">同步校正 ${sync.offset}s</span>`;
  else if (sync.reason) html += `<span class="sum-chip sum-low" title="${escapeHtml(String(sync.reason))}">未二次校正</span>`;
  $("reviewSummary").innerHTML = html;
}

function updateReviewStat() {
  const original = state.originalCues || [];
  const changed = state.cues.reduce((count, cue, index) => {
    const before = original[index];
    if (!before) return count + 1;
    return count + (before.text !== cue.text || Number(before.start) !== Number(cue.start) || Number(before.end) !== Number(cue.end) || Boolean(before.skip) !== Boolean(cue.skip) ? 1 : 0);
  }, 0) + Math.abs(state.cues.length - original.length);
  const all = (state.rowIssues || []).flat();
  const high = all.filter((i) => i.level === "high").length;
  const clipSkipped = state.cues.filter(isClipSkipped).length;
  const skipped = state.cues.filter((cue) => cue.skip && !isClipSkipped(cue)).length;
  const parts = [`待校对 ${state.cues.length - clipSkipped} 条`, `片段自带 ${clipSkipped} 条`, `不要 ${skipped} 条`, `已改动 ${changed} 条`, `待处理 ${all.length} 项`];
  if (high) parts.push(`高危 ${high} 项`);
  $("reviewStat").textContent = parts.join(" · ");
  $("reviewStat").classList.toggle("is-warn", high > 0);
}

function applyActiveCue(index) {
  const box = $("cueList");
  [...box.children].forEach((row) => row.classList.toggle("is-active", Number(row.dataset.index) === index));
  const cue = state.cues[index];
  const sub = $("reviewSub");
  if (!cue) { sub.textContent = ""; sub.classList.remove("is-overflow", "is-skipped"); return; }
  sub.textContent = displayText(cue.text);
  sub.classList.toggle("is-overflow", !cue.skip && cueChars(cue.text) > state.reviewLimits.line_max_chars);
  sub.classList.toggle("is-skipped", Boolean(cue.skip));
}

// 片段自带字幕的行由后端标了 skip_reason=clip，校对时默认折叠，不需要人工核对。
function isClipSkipped(cue) {
  return Boolean(cue && cue.skip && cue.skip_reason === "clip");
}

function addReviewCue() {
  const video = $("reviewVideo");
  const duration = Number(state.reviewDuration) || (Number.isFinite(video.duration) ? video.duration : 0);
  const at = Math.max(0, Number(video.currentTime) || 0);
  const start = Number(Math.min(at, Math.max(0, duration - 0.5)).toFixed(2));
  const end = Number((duration > start + 2 ? start + 2 : duration || start + 2).toFixed(2));
  const cue = { text: "", start, end, source: "manual" };
  let index = state.cues.findIndex((item) => Number(item.start) > start);
  if (index < 0) index = state.cues.length;
  state.cues.splice(index, 0, cue);
  shiftIssueIndexes(index, 1);
  state.cueTimeTouched.add(index);
  renderCues({ focusIndex: index, focusSelector: ".cue-text" });
  syncPreviewAtCurrentTime();
  toast(`已在 ${fmtTime(start)} 新增一行 填字即可上屏`);
}

// 编辑字幕后按视频当前位置立刻重算预览：暂停时 timeupdate 不会触发，
// 必须主动刷新画面字幕与高亮行，否则改完时间看不到效果。
function syncPreviewAtCurrentTime() {
  const video = $("reviewVideo");
  const now = Number(video.currentTime) || 0;
  const index = state.cues.findIndex((cue) => !isClipSkipped(cue) && now >= Number(cue.start) && now < Number(cue.end));
  const before = state.reviewActive;
  state.reviewActive = index < 0 ? null : index;
  applyActiveCue(state.reviewActive);
  if (before !== state.reviewActive && state.reviewActive != null && !video.paused) {
    const row = $("cueList").querySelector(`[data-index="${state.reviewActive}"]`);
    row?.scrollIntoView({ block: "nearest", behavior: scrollBehavior() });
  }
}

function setActiveCue(index) {
  if (state.reviewActive === index) return;
  state.reviewActive = index;
  applyActiveCue(index);
  const row = $("cueList").querySelector(`[data-index="${index}"]`);
  if (row && !$("reviewVideo").paused) row.scrollIntoView({ block: "nearest", behavior: scrollBehavior() });
}

function reviewSyncToggle() {
  const video = $("reviewVideo");
  const playing = !video.paused && !video.ended;
  const btn = $("reviewToggle");
  btn.setAttribute("aria-pressed", String(playing));
  btn.setAttribute("aria-label", playing ? "暂停" : "播放");
  $("reviewToggleLabel").textContent = playing ? "暂停" : "播放";
  $("reviewFrame").classList.toggle("is-playing", playing);
}

// 自由播放不锁句：点播放键从头或从当前位置连续播，循环只对「播放本句」生效。
function reviewTogglePlay() {
  if (!state.reviewSourceReady) return toast("中间文件已清理，无法试听原片，请对照成片核对。", true);
  const video = $("reviewVideo");
  if (video.paused || video.ended) {
    if (video.ended) video.currentTime = 0;
    state.reviewCueLock = null;
    video.play().catch(() => {});
  } else {
    video.pause();
  }
}

function reviewPlayCue(index = state.reviewActive) {
  const cue = state.cues[index];
  if (!cue) return;
  if (!state.reviewSourceReady) return toast("中间文件已清理，无法试听原片，请对照成片核对。", true);
  const video = $("reviewVideo");
  state.reviewActive = null;
  setActiveCue(index);
  state.reviewCueLock = index;
  video.currentTime = Math.max(0, Number(cue.start) || 0);
  video.play().catch(() => {});
}

function prepareReviewPlayer(jobId, available) {
  const video = $("reviewVideo");
  state.reviewSourceReady = available;
  state.reviewCueLock = null;
  $("reviewStageFallback").hidden = available;
  $("reviewPlayCue").disabled = !available;
  $("reviewToggle").disabled = !available;
  $("reviewSeek").disabled = !available;
  document.querySelectorAll(".speed-btn").forEach((btn) => { btn.disabled = !available; });
  state.reviewSeeking = false;
  const duration = Math.max(0.1, state.reviewDuration);
  $("reviewSeek").max = String(duration);
  $("reviewSeek").value = "0";
  $("reviewSeek").style.setProperty("--seek-pct", "0%");
  $("reviewDuration").textContent = fmtTime(state.reviewDuration);
  $("reviewStageHint").textContent = available
    ? "点行号试听该句 · 点画面或按空格播放暂停 · 字幕按成片样式预览"
    : "无法试听 · 请对照已下载的成片核对";
  if (!available) { video.removeAttribute("src"); video.load(); reviewSyncToggle(); return; }
  if (video.dataset.jobId !== jobId) {
    video.dataset.jobId = jobId;
    video.src = `/api/jobs/${encodeURIComponent(jobId)}/source`;
    video.load();
  }
  reviewSyncToggle();
}

function renderCues({ focusIndex = null, focusSelector = null } = {}) {
  const box = $("cueList");
  const keepScroll = box.scrollTop;
  const rows = reviewRowIssues();
  state.rowIssues = rows;
  const query = state.reviewQuery.trim().toLowerCase();
  const limit = state.reviewLimits.line_max_chars;
  box.innerHTML = "";
  let visible = 0;

  state.cues.forEach((cue, index) => {
    const issues = rows[index] || [];
    const level = issues.some((i) => i.level === "high") ? "high" : issues.some((i) => i.level === "medium") ? "medium" : "";
    const chars = cueChars(cue.text);
    const span = Number(cue.end) - Number(cue.start);
    const canSplit = Array.from(displayText(cue.text)).length >= 2;
    const canMerge = index + 1 < state.cues.length;
    const row = document.createElement("div");
    row.className = `cue-row${cue.skip ? " is-skipped" : ""}${level ? " cue-" + level : ""}`;
    row.dataset.index = String(index);
    row.style.animationDelay = state.reviewFirstPaint ? `${Math.min(index * 18, 400)}ms` : "0ms";
    const matches = !query || String(cue.text).toLowerCase().includes(query);
    row.hidden = isClipSkipped(cue) || !matches || (state.reviewOnlyIssues && !issues.length);
    if (!row.hidden) visible += 1;

    const tags = issues.length
      ? `<div class="cue-tags">${issues.map((i) => `<span class="cue-tag ${["high", "medium", "low"].includes(i.level) ? i.level : "low"}" title="${escapeHtml(i.detail || "")}">${escapeHtml(REVIEW_ISSUE_LABELS[i.type] || "请核对")}</span>`).join("")}</div>`
      : "";

    row.innerHTML = `
      <button class="cue-index" type="button" title="试听第 ${index + 1} 句" aria-label="试听第 ${index + 1} 句">${index + 1}</button>
      <div class="cue-time">
        <input type="number" min="0" step="0.05" aria-label="第 ${index + 1} 条开始时间（秒）" class="cue-start" value="${Number(cue.start).toFixed(2)}">
        <span class="cue-arrow">→</span>
        <input type="number" min="0" step="0.05" aria-label="第 ${index + 1} 条结束时间（秒）" class="cue-end" value="${Number(cue.end).toFixed(2)}">
        <span class="cue-dur${span < state.reviewLimits.cue_min_duration ? " is-short" : ""}" title="本条时长">${Number.isFinite(span) ? span.toFixed(2) : "—"}s</span>
        <span class="cue-nudge">
          <button class="nudge-btn" type="button" data-nudge="start" data-d="-0.1" title="起点提前 0.1s">−</button>
          <button class="nudge-btn" type="button" data-nudge="both" data-d="-0.1" title="整条提前 0.1s">◀</button>
          <button class="nudge-btn" type="button" data-nudge="both" data-d="0.1" title="整条推后 0.1s">▶</button>
          <button class="nudge-btn" type="button" data-nudge="start" data-d="0.1" title="起点推后 0.1s">+</button>
        </span>
      </div>
      <input type="text" class="cue-text" aria-label="第 ${index + 1} 条字幕内容" value="${escapeHtml(cue.text)}">
      <div class="cue-tools">
        <span class="cue-count${chars > limit && !cue.skip ? " is-over" : ""}" title="上屏字数 / 单行容量">${chars}/${limit}</span>
        <button class="cue-tool" type="button" data-act="split" title="在文本框光标处拆分，时间按两段字数比例分配"${canSplit ? "" : " disabled"}>拆分</button>
        <button class="cue-tool" type="button" data-act="merge" title="与下一条合并成一条"${canMerge ? "" : " disabled"}>合并</button>
        <button class="cue-tool cue-tool-skip${cue.skip ? " is-on" : ""}" type="button" data-act="skip" aria-pressed="${cue.skip ? "true" : "false"}" title="${cue.skip ? "这句不上屏，点一下恢复" : "这句不要字幕，出片时不烧录到画面"}">${cue.skip ? "已不要" : "不要"}</button>
        <button class="cue-tool cue-tool-danger" type="button" data-act="delete" title="删除这一条">删除</button>
      </div>
      ${tags}`;

    row.querySelector(".cue-index").addEventListener("click", () => reviewPlayCue(index));
    row.querySelector(".cue-start").addEventListener("change", (event) => {
      state.cues[index].start = Number(event.target.value);
      state.cueTimeTouched.add(index);
      renderCues({ focusIndex: index, focusSelector: ".cue-start" });
      syncPreviewAtCurrentTime();
    });
    row.querySelector(".cue-end").addEventListener("change", (event) => {
      state.cues[index].end = Number(event.target.value);
      state.cueTimeTouched.add(index);
      renderCues({ focusIndex: index, focusSelector: ".cue-end" });
      syncPreviewAtCurrentTime();
    });
    const textField = row.querySelector(".cue-text");
    // 点「拆分」按钮时输入框已经失焦，先把光标位置按行号记下来。
    const rememberCaret = () => state.cueCarets.set(index, textField.selectionStart ?? 0);
    textField.addEventListener("input", rememberCaret);
    textField.addEventListener("click", rememberCaret);
    textField.addEventListener("keyup", rememberCaret);
    textField.addEventListener("select", rememberCaret);
    textField.addEventListener("change", () => {
      state.cues[index].text = textField.value;
      renderCues({ focusIndex: index, focusSelector: ".cue-text" });
      syncPreviewAtCurrentTime();
    });
    textField.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.isComposing) return;
      event.preventDefault();
      const visible = [...box.children].filter((el) => !el.hidden);
      const position = visible.findIndex((el) => Number(el.dataset.index) === index);
      const target = visible[position + (event.shiftKey ? -1 : 1)];
      if (!target) return;
      target.querySelector(".cue-text")?.focus();
      target.scrollIntoView({ block: "nearest", behavior: scrollBehavior() });
    });
    row.querySelectorAll(".nudge-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        let d = Number(btn.dataset.d);
        const kind = btn.dataset.nudge;
        const current = state.cues[index];
        if (kind === "start") {
          current.start = Number(Math.max(0, Math.min(Number(current.end) - 0.05, Number(current.start) + d)).toFixed(2));
        } else {
          d = Math.max(d, -Number(current.start));
          current.start = Number((Number(current.start) + d).toFixed(2));
          current.end = Number((Number(current.end) + d).toFixed(2));
        }
        state.cueTimeTouched.add(index);
        renderCues({ focusIndex: index, focusSelector: `[data-nudge="${kind}"][data-d="${btn.dataset.d}"]` });
        syncPreviewAtCurrentTime();
      });
    });
    row.querySelectorAll(".cue-tool").forEach((btn) => {
      btn.addEventListener("click", () => {
        const cue = state.cues[index];
        const act = btn.dataset.act;
        if (act === "skip") {
          cue.skip = !cue.skip;
          if (cue.skip) cue.skip_reason = "manual";
          else delete cue.skip_reason;
          renderCues({ focusIndex: index, focusSelector: '[data-act="skip"]' });
          syncPreviewAtCurrentTime();
          toast(cue.skip ? `第 ${index + 1} 条已设为不要 出片时不上屏` : `第 ${index + 1} 条已恢复上屏`);
          return;
        }
        // 拆分 / 合并 / 删除都会让索引错位，锁定的试听句必须作废。
        state.reviewCueLock = null;
        if (act === "split") {
          const start = Number(cue.start);
          const end = Number(cue.end);
          const span = end - start;
          const minDur = Number(state.reviewLimits.cue_min_duration) || 0.35;
          const gap = 0.05;
          if (span < minDur * 2 + gap) return toast("这条字幕时间较短，请先延长时间再拆分。", true);
          const text = Array.from(displayText(cue.text));
          if (text.length < 2) return toast("字幕至少需要两个字才能拆分。", true);
          // 光标落在原始输入框上，先截到光标处再去掉不显示的标点，得到左半句的字数。
          const caret = state.cueCarets.get(index);
          let cut = caret == null
            ? Math.ceil(text.length / 2)
            : Array.from(displayText(String(cue.text).slice(0, caret))).length;
          cut = Math.max(1, Math.min(cut, text.length - 1));
          // 时间按两段字数比例分配，并给每段留够最短显示时长。
          const usable = span - gap;
          const firstDur = Math.max(minDur, Math.min(usable * cut / text.length, usable - minDur));
          const mid = Number((start + firstDur + gap).toFixed(2));
          const first = { ...cue, text: text.slice(0, cut).join(""), start, end: Number((mid - gap).toFixed(2)) };
          const second = { ...cue, text: text.slice(cut).join(""), start: mid, end };
          state.cueCarets.clear(); // 行号已整体后移，旧光标位置不再对应原来的行
          state.cues.splice(index, 1, first, second);
          shiftIssueIndexes(index, 1);
          renderCues({ focusIndex: index, focusSelector: ".cue-text" });
          syncPreviewAtCurrentTime();
          toast(`第 ${index + 1} 条已按光标位置拆成 ${cut} + ${text.length - cut} 字`);
        } else if (act === "merge") {
          const next = state.cues[index + 1];
          if (!next) return;
          state.cueCarets.clear();
          // 只有两条都不要，合并后才不要；否则保留要上屏的那一句。
          const bothSkipped = Boolean(cue.skip && next.skip);
          const merged = { ...cue, text: `${displayText(cue.text)}${displayText(next.text)}`, start: Number(cue.start), end: Number(next.end), skip: bothSkipped, skip_reason: bothSkipped ? (cue.skip_reason || "manual") : undefined };
          state.cues.splice(index, 2, merged);
          shiftIssueIndexes(index + 1, -1);
          state.cueTimeTouched.add(index);
          renderCues({ focusIndex: index, focusSelector: ".cue-text" });
          syncPreviewAtCurrentTime();
          toast(`第 ${index + 1} 条已与下一条合并`);
        } else if (act === "delete") {
          if (state.cues.length <= 1) return toast("至少保留一条记录 全部不上屏请用「不要」", true);
          state.cueCarets.clear();
          state.cues.splice(index, 1);
          shiftIssueIndexes(index + 1, -1);
          state.reviewActive = null;
          renderCues();
          syncPreviewAtCurrentTime();
          toast(`已删除第 ${index + 1} 条`);
        }
      });
    });
    box.appendChild(row);
  });

  $("cueEmpty").hidden = visible > 0;
  box.scrollTop = keepScroll;
  renderReviewSummary();
  updateReviewStat();
  state.reviewFirstPaint = false;
  if (focusIndex != null) {
    const target = box.querySelector(`[data-index="${focusIndex}"]`);
    target?.querySelector(focusSelector || ".cue-text")?.focus({ preventScroll: true });
  }
  applyActiveCue(state.reviewActive);
}

// 拆行、合并、删除都会让后面几行的问题编号错位，必须跟着平移。
function shiftIssueIndexes(from, delta) {
  state.reviewIssues = state.reviewIssues
    .filter((item) => item.cue !== from || delta > 0)
    .map((item) => (item.cue > from ? { ...item, cue: item.cue + delta } : item));
  const touched = new Set();
  for (const index of state.cueTimeTouched) touched.add(index >= from ? Math.max(0, index + delta) : index);
  state.cueTimeTouched = touched;
}

async function loadReview(jobId = state.jobId) {
  try {
    const response = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/review`);
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || "字幕读取失败");
    state.reviewJobId = jobId;
    state.cues = JSON.parse(JSON.stringify(data.cues || []));
    state.originalCues = JSON.parse(JSON.stringify(data.cues || []));
    state.reviewIssues = (data.qc && data.qc.issues) || [];
    state.originalReviewIssues = structuredClone(state.reviewIssues);
    state.reviewLimits = { ...DEFAULT_REVIEW_LIMITS, ...(data.limits || {}) };
    state.reviewWindows = data.transition_windows || [];
    state.reviewDuration = Number(data.duration) || 0;
    state.reviewSync = data.sync || {};
    state.reviewQuery = "";
    state.reviewOnlyIssues = false;
    state.reviewActive = null;
    state.reviewFirstPaint = true;
    state.cueTimeTouched = new Set();
    state.cueCarets.clear();
    $("cueSearch").value = "";
    $("cueOnlyIssues").setAttribute("aria-pressed", "false");
    $("confirmBtn").disabled = state.busy;

    $("reviewMeta").textContent = `字幕来源 ${data.subtitle_source || "转录识别"} · ${data.cues ? data.cues.length : 0} 条 · 单行上限 ${state.reviewLimits.line_max_chars} 字`;
    const globalIssues = state.reviewIssues.filter((issue) => !(issue.cue > 0));
    $("reviewAlerts").innerHTML = globalIssues
      .map((issue) => `<p class="review-alert">${escapeHtml(REVIEW_ISSUE_LABELS[issue.type] || "请核对")}：${escapeHtml(issue.detail || "")}</p>`)
      .join("");

    prepareReviewPlayer(jobId, data.source_available === true);
    renderCues();
    // 进来先高亮第一条可见字幕；片段自带字幕的行不上屏，不能拿来当初始画面字幕。
    const firstVisible = state.cues.findIndex((cue) => !isClipSkipped(cue));
    state.reviewActive = firstVisible < 0 ? null : firstVisible;
    applyActiveCue(state.reviewActive);
    showPanel("reviewPanel");
  } catch (error) {
    toast(error.message, true);
  }
}

$("reviewCloseBtn").addEventListener("click", () => {
  $("reviewPanel").hidden = true;
  $("reviewVideo").pause();
  state.reviewCueLock = null;
  reviewSyncToggle();
});

function syncSeekBar(seconds) {
  const seek = $("reviewSeek");
  const total = Number(seek.max) || 0;
  if (!(total > 0)) return;
  const value = Math.max(0, Math.min(total, Number(seconds) || 0));
  seek.value = String(value);
  seek.style.setProperty("--seek-pct", `${(value / total * 100).toFixed(2)}%`);
}

$("reviewVideo").addEventListener("timeupdate", () => {
  const video = $("reviewVideo");
  const now = video.currentTime;
  $("reviewClock").textContent = fmtTime(now);
  if (!state.reviewSeeking) syncSeekBar(now);
  // 只有「播放本句」锁定的那一句才会回跳或到点暂停，连续播放不再被循环卡住。
  const lock = state.reviewCueLock;
  if (lock != null && !video.paused) {
    const cue = state.cues[lock];
    if (!cue) state.reviewCueLock = null;
    else if (now > Number(cue.end) + 0.15) {
      if ($("reviewLoop").checked) { video.currentTime = Number(cue.start); return; }
      video.pause();
      state.reviewCueLock = null;
      return;
    }
  }
  const index = state.cues.findIndex((cue) => !isClipSkipped(cue) && now >= Number(cue.start) && now < Number(cue.end));
  // 进入片段自带字幕区间时 index 为 -1，必须清空叠加字幕与高亮，
  // 否则上一句会一直挂在画面上，让人误以为字幕没跟上。
  setActiveCue(index < 0 ? null : index);
});
$("reviewVideo").addEventListener("seeked", () => {
  const now = $("reviewVideo").currentTime;
  $("reviewClock").textContent = fmtTime(now);
  if (!state.reviewSeeking) syncSeekBar(now);
});
$("reviewVideo").addEventListener("loadedmetadata", () => {
  const video = $("reviewVideo");
  if (!Number.isFinite(video.duration) || video.duration <= 0) return;
  $("reviewSeek").max = String(video.duration);
  $("reviewDuration").textContent = fmtTime(video.duration);
  syncSeekBar(video.currentTime);
});
$("reviewSeek").addEventListener("input", (event) => {
  state.reviewSeeking = true;
  const value = Number(event.target.value);
  event.target.style.setProperty("--seek-pct", `${(value / (Number(event.target.max) || 1) * 100).toFixed(2)}%`);
  $("reviewClock").textContent = fmtTime(value);
  const video = $("reviewVideo");
  if (video.readyState > 0) video.currentTime = value;
});
$("reviewSeek").addEventListener("change", (event) => {
  state.reviewSeeking = false;
  syncSeekBar(event.target.value);
});
document.querySelectorAll(".speed-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const rate = Number(btn.dataset.rate);
    $("reviewVideo").playbackRate = rate;
    document.querySelectorAll(".speed-btn").forEach((other) => {
      const on = other === btn;
      other.classList.toggle("is-on", on);
      other.setAttribute("aria-pressed", String(on));
    });
  });
});
for (const event of ["play", "playing", "pause", "ended"]) {
  $("reviewVideo").addEventListener(event, () => {
    if (event === "ended") state.reviewCueLock = null;
    reviewSyncToggle();
  });
}
$("reviewToggle").addEventListener("click", reviewTogglePlay);
$("reviewFrame").addEventListener("click", (event) => {
  if (event.target.closest("#reviewStageFallback")) return;
  reviewTogglePlay();
});
$("reviewPlayCue").addEventListener("click", () => {
  if (state.reviewActive == null) return toast("先点一行字幕，再播放该句。");
  reviewPlayCue(state.reviewActive);
});

$("cueSearch").addEventListener("input", (event) => {
  state.reviewQuery = event.target.value;
  renderCues();
});
$("cueOnlyIssues").addEventListener("click", (event) => {
  state.reviewOnlyIssues = !state.reviewOnlyIssues;
  event.currentTarget.setAttribute("aria-pressed", String(state.reviewOnlyIssues));
  renderCues();
});
$("cueAdd").addEventListener("click", addReviewCue);

document.querySelectorAll(".bulk-btn[data-shift]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const d = Math.max(Number(btn.dataset.shift), -Math.min(...state.cues.map((cue) => Number(cue.start))));
    if (!Number.isFinite(d) || !d) return toast("字幕已到视频起点，无法继续提前。");
    state.cues.forEach((cue) => {
      cue.start = Number((Number(cue.start) + d).toFixed(2));
      cue.end = Number((Number(cue.end) + d).toFixed(2));
    });
    state.cues.forEach((_, index) => state.cueTimeTouched.add(index));
    renderCues();
    syncPreviewAtCurrentTime();
    toast(`全部字幕${d < 0 ? "提前" : "推迟"} ${Math.abs(d)}s`);
  });
});

$("bulkReset").addEventListener("click", () => {
  state.cueCarets.clear();
  state.cues = JSON.parse(JSON.stringify(state.originalCues));
  state.reviewIssues = structuredClone(state.originalReviewIssues || []);
  state.cueTimeTouched = new Set();
  state.reviewActive = null;
  renderCues();
  syncPreviewAtCurrentTime();
  toast("已复位到初始时间轴");
});

$("confirmBtn").addEventListener("click", async () => {
  if (state.busy || !state.reviewJobId) return;
  if (!state.cues.length) return toast("当前没有可确认的字幕，请重新打开校对。", true);
  const rows = reviewRowIssues();
  const blocking = rows.findIndex((issues) => issues.some((i) => i.type === "empty" || i.type === "invalid_time"));
  if (blocking >= 0) {
    const field = $("cueList").querySelector(`[data-index="${blocking}"]`)
      ?.querySelector(rows[blocking].some((i) => i.type === "empty") ? ".cue-text" : ".cue-start");
    field?.setAttribute("aria-invalid", "true"); field?.focus();
    toast(`请先处理第 ${blocking + 1} 条：字幕不能为空，时间应从 0 秒起且结束晚于开始。`, true); return;
  }
  $("reviewVideo").pause();
  state.jobId = state.reviewJobId;
  state.monitor = { type: "job", id: state.reviewJobId };
  setBusy(true);
  const btn = $("confirmBtn");
  btn.disabled = true;
  $("reviewPanel").hidden = true;
  showPanel("progressPanel");
  setStage("烧录字幕", 82);
  try {
    const res = await fetch(`/api/jobs/${state.jobId}/finalize`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // 逐句校对已是人工确认：机械质检只记录、不阻断；客观错误仍由上面的本地检查拦截。
      body: JSON.stringify({ cues: state.cues, force: true }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "出片失败");
    $("sourceText").textContent = `字幕来源 ${data.subtitle_source || "已校对"}`;
    poll();
  } catch (error) {
    setBusy(false);
    btn.disabled = false;
    $("reviewPanel").hidden = false;
    fail(error.message);
  }
});

$("configBtn").addEventListener("click", async () => {
  if (!openDialog("configModal")) return;
  $("configBody").textContent = "正在加载设置…";
  $("configBody").setAttribute("aria-busy", "true");
  try {
    const response = await fetch("/api/config");
    if (!response.ok) throw new Error("设置读取失败");
    const config = await response.json();
    const items = [
      ["视频转场", `闪黑 ${config.transition_duration} 秒`],
      ["成片帧率", `${config.output_fps || 30} fps`],
      ["字幕样式", `${config.font_size} 号 · ${config.bold ? "加粗" : "常规"} · 白字黑边`],
      ["字幕提前", `${config.subtitle_lead || 0} 秒`],
      ["音乐音量", `${config.music_volume_db} dB`],
      ["对白响度", `${config.loudness_target_lufs} LUFS`],
    ];
    $("configBody").replaceChildren();
    for (const [label, value] of items) {
      const item = document.createElement("div");
      const title = document.createElement("span"); title.textContent = label;
      const detail = document.createElement("strong"); detail.textContent = value;
      item.append(title, detail); $("configBody").appendChild(item);
    }
  } catch { $("configBody").textContent = "暂时无法读取设置，请检查服务连接后重新打开。"; }
  finally { $("configBody").removeAttribute("aria-busy"); }
});
$("closeModal").addEventListener("click", () => closeDialog("configModal"));

async function syncConfigChips() {
  const dot = $("statusDot");
  const text = $("statusText");
  const meta = $("serverMeta");
  try {
    const response = await fetch("/api/config", { signal: AbortSignal.timeout(10000) });
    if (!response.ok) throw new Error("服务不可用");
    const config = await response.json();
    state.autoAvailable = config.subtitle_modes?.includes("auto") === true;
    syncStart();
    dot.className = "status-dot online";
    text.textContent = "服务运行中";
    const fps = config.output_fps ? `${config.output_fps}fps` : "原始帧率";
    meta.textContent = `${fps} · ${config.loudness_target_lufs ?? "关"} LUFS · 字幕提前 ${config.subtitle_lead ?? 0}s`;
    $("chipTransitionText").textContent = `闪黑 ${config.transition_duration}s`;
    $("chipSubtitleText").textContent = `字幕 ${config.font_size} ${config.bold ? "加粗 " : ""}白字黑边`;
    $("chipMusicText").textContent = `音乐 ${config.music_volume_db}dB`;
    $("chipOrderText").textContent = `按文件名顺序`;
  } catch (error) {
    dot.className = "status-dot offline";
    text.textContent = "服务未连接";
    meta.textContent = "请确认工作台已启动";
    meta.textContent = "等待恢复连接";
  }
}

syncStart();
syncConfigChips();

// 成片预览面板已移除，列表里只高亮当前正在校对的那一条。
function highlightHistorySelection() {
  const current = $("reviewPanel").hidden ? null : state.reviewJobId;
  document.querySelectorAll(".history-record").forEach((row) => {
    const selected = row.dataset.jobId === current;
    row.classList.toggle("is-selected", selected);
    if (selected) row.setAttribute("aria-current", "true");
    else row.removeAttribute("aria-current");
  });
}

function historyRow(job) {
  const row = document.createElement("article");
  row.className = "history-record";
  row.dataset.jobId = job.id;
  const progress = Math.max(0, Math.min(100, Number(job.progress) || 0));
  const active = job.status === "running" || job.status === "queued";
  const labels = { queued: "排队中", running: "处理中", done: job.delete_error ? "删除未完成" : "已完成", review: "待校对", deleting: "删除中", error: job.stage === "已中断" ? "已中断" : "失败" };
  row.innerHTML = `<span class="history-check"><input class="record-check" type="checkbox"></span><div class="history-work"><strong class="history-name"></strong><p class="history-source"></p></div><time class="history-time"></time><div class="history-status"><span class="status-badge"></span><small></small></div><div class="history-actions"></div>`;
  const name = downloadNameFor(job);
  row.querySelector(".history-name").textContent = name;
  row.querySelector(".history-name").title = name;
  const check = row.querySelector(".record-check");
  check.disabled = !job.can_delete;
  if (!job.can_delete) check.title = job.status === "deleting" ? "任务正在删除" : "任务处理中，完成后可删除";
  check.checked = state.selectedJobs.has(job.id);
  check.setAttribute("aria-label", `选择 ${name}`);
  check.addEventListener("change", () => {
    if (check.checked && state.selectedJobs.size >= 100) { check.checked = false; return toast("一次最多选择 100 条记录", true); }
    if (check.checked) state.selectedJobs.add(job.id); else state.selectedJobs.delete(job.id);
    updateSelectionUI();
  });
  const source = row.querySelector(".history-source");
  source.textContent = `${job.batch_id ? `批量 · 第 ${job.group_index} 组` : "单条任务"} · ${job.clip_count || 0} 段素材${job.source_names?.length ? ` · ${job.source_names[0]}` : ""}`;
  if (job.subtitle_mode) source.textContent += job.subtitle_mode === "auto" ? " · 自动识别" : " · 台词 TXT";
  source.title = (job.source_names || []).join("、");
  const time = row.querySelector("time");
  const created = new Date(Number(job.created_at || 0) * 1000);
  time.textContent = job.created_at ? new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(created) : "—";
  if (job.created_at) { time.dateTime = created.toISOString(); time.title = created.toLocaleString("zh-CN"); }
  const badge = row.querySelector(".status-badge");
  badge.textContent = labels[job.status] || "未知状态";
  badge.classList.add(`status-${job.status}`);
  if (job.delete_error) { badge.classList.add("status-error"); badge.title = job.delete_error; }
  row.querySelector(".history-status small").textContent = active ? `${job.stage || "等待处理"} · ${progress}%` : job.duration ? `${Math.round(job.duration)} 秒` : "";
  if (active) {
    const bar = document.createElement("div"); bar.className = "history-progress";
    bar.setAttribute("role", "progressbar"); bar.setAttribute("aria-label", "任务处理进度");
    bar.setAttribute("aria-valuenow", progress); bar.setAttribute("aria-valuemin", "0"); bar.setAttribute("aria-valuemax", "100");
    const fill = document.createElement("span"); fill.style.width = `${progress}%`; bar.appendChild(fill);
    row.querySelector(".history-work").appendChild(bar);
  }
  const actions = row.querySelector(".history-actions");
  const button = (text, handler) => {
    const el = document.createElement("button"); el.type = "button"; el.className = "bg-act"; el.textContent = text;
    el.addEventListener("click", handler); actions.appendChild(el); return el;
  };
  if (job.has_result) {
    button("字幕核对", () => openTranscript(job));
    button("修改名称", () => openRename(job.id, downloadNameFor(job)));
    const link = document.createElement("a"); link.className = "bg-act bg-download"; link.textContent = "下载";
    link.href = `/api/jobs/${encodeURIComponent(job.id)}/result`; link.download = name;
    link.setAttribute("aria-label", `下载 ${name}`); actions.appendChild(link);
    link.addEventListener("click", (event) => {
      if (link.getAttribute("aria-disabled") === "true") { event.preventDefault(); return; }
      link.setAttribute("aria-disabled", "true"); link.textContent = "已发起";
      toast(`已发起下载：${downloadNameFor(job)}`);
      setTimeout(() => { link.removeAttribute("aria-disabled"); link.textContent = "下载"; }, 1600);
    });
  } else if (active) button("查看进度", () => watchJob(job));
  else if (job.status === "review") button("校对字幕", () => loadReview(job.id));
  else if (job.status === "error") button("查看原因", () => toast(job.delete_error || job.error || "任务未能完成，请重新提交素材", true));
  else { const note = document.createElement("span"); note.className = "history-unavailable"; note.textContent = "无法下载"; actions.appendChild(note); }
  if (job.can_delete) {
    button(job.delete_error ? "重试删除" : "删除", () => openDelete([job.id]));
    actions.lastElementChild.classList.add("record-delete");
  }
  return row;
}

async function refreshHistory() {
  persistHistoryPrefs();
  $("clearFiltersBtn").hidden = !state.historyQuery && state.historyStatus === "all";
  clearTimeout(state.historyTimer);
  clearTimeout(state.searchTimer);
  state.historyController?.abort();
  const controller = new AbortController();
  state.historyController = controller;
  const request = ++state.historyRequest;
  $("historyRefresh").disabled = true;
  $("historyRefresh").classList.add("is-loading");
  $("historyList").setAttribute("aria-busy", "true");
  let counts = null;
  let incompatibleService = false;
  try {
    const query = new URLSearchParams({ offset: state.historyPage * state.historyLimit, limit: state.historyLimit, status: state.historyStatus, q: state.historyQuery });
    const response = await fetch(`/api/jobs?${query}`, { signal: controller.signal });
    const data = await response.json();
    if (request !== state.historyRequest) return null;
    incompatibleService = response.status === 404 || response.status === 405;
    if (incompatibleService) throw new Error("当前服务仍是旧版本，请关闭旧工作台并重新启动，再刷新处理记录。");
    if (!response.ok) throw new Error(data.detail || "处理记录读取失败");
    if (state.historyPage > 0 && state.historyPage * state.historyLimit >= data.total) {
      state.historyPage = Math.max(0, Math.floor((data.total - 1) / state.historyLimit));
      return refreshHistory();
    }
    counts = data.counts;
    state.historyActive = counts.active;
    if (data.active_job && !state.monitor && !state.busy) watchJob(data.active_job, { focus: false });
    state.historyJobs = data.jobs;
    for (const job of data.jobs) {
      state.historyCache.set(job.id, job);
      if (!job.can_delete) state.selectedJobs.delete(job.id);
    }
    $("historyCount").textContent = counts.total;
    $("historySummary").textContent = `共 ${counts.total} 条 · 处理中 ${counts.active} · 完成 ${counts.done} · 待校对 ${counts.review} · 失败 ${counts.error}`;
    $("historyNotice").hidden = true;
    const list = $("historyList");
    const signature = JSON.stringify(data.jobs);
    if (list.dataset.signature !== signature) {
      const focused = document.activeElement;
      const focusRow = focused?.closest(".history-record");
      const focusIndex = focusRow ? [...focusRow.querySelectorAll("input,button,a")].indexOf(focused) : -1;
      list.replaceChildren();
      data.jobs.forEach((job) => { state.downloadNames.set(job.id, job.download_name); list.appendChild(historyRow(job)); });
      if (!data.jobs.length) {
        const empty = document.createElement("div"); empty.className = "history-empty";
        empty.textContent = counts.total ? "没有符合筛选条件的记录，请试试其他名称或清除筛选。" : "还没有处理记录，添加视频并开始合成吧。";
        list.appendChild(empty);
      }
      list.dataset.signature = signature;
      if (focusRow && !document.querySelector("dialog[open]")) {
        const replacement = [...list.children].find((el) => el.dataset.jobId === focusRow.dataset.jobId);
        const target = replacement?.querySelectorAll("input,button,a")[focusIndex];
        if (target && !target.disabled) target.focus({ preventScroll: true });
      }
    }
    highlightHistorySelection();
    updateSelectionUI();
    const pages = Math.max(1, Math.ceil(data.total / state.historyLimit));
    $("historyPageInfo").textContent = `共 ${data.total} 条 · 第 ${state.historyPage + 1} / ${pages} 页`;
    $("historyPrev").disabled = state.historyPage === 0;
    $("historyNext").disabled = (state.historyPage + 1) * state.historyLimit >= data.total;
    return data;
  } catch (error) {
    if (error.name === "AbortError" || request !== state.historyRequest) return null;
    $("historyNoticeText").textContent = incompatibleService ? error.message : "暂时无法更新处理记录，已有内容已保留。请重试。";
    $("historyNotice").hidden = false;
    if (!state.historyJobs.length) {
      $("historyCount").textContent = "—";
      $("historySummary").textContent = "处理记录尚未加载";
      $("historyList").innerHTML = `<div class="history-empty">${incompatibleService ? "旧版服务未提供记录接口，更新服务后可查看已有记录。" : "连接服务后，可在这里查看处理记录。"}</div>`;
      delete $("historyList").dataset.signature;
    }
    return null;
  } finally {
    if (request === state.historyRequest) {
      $("historyRefresh").disabled = false;
      $("historyRefresh").classList.remove("is-loading");
      $("historyList").removeAttribute("aria-busy");
      state.historyController = null;
      if (state.historyActive || state.busy) state.historyTimer = setTimeout(refreshHistory, counts ? 2500 : 5000);
    }
  }
}

function persistHistoryPrefs() {
  try { localStorage.setItem("workbench.historyView", JSON.stringify({ status: state.historyStatus, query: state.historyQuery, limit: state.historyLimit })); } catch {}
}

function resetHistoryFilters() {
  $("historySearch").value = ""; $("historyFilter").value = "all";
  state.historyStatus = "all"; state.historyQuery = ""; state.historyPage = 0;
  state.selectedJobs.clear(); updateSelectionUI(); refreshHistory(); $("historySearch").focus({ preventScroll: true });
}
$("clearFiltersBtn").addEventListener("click", resetHistoryFilters);
$("historyRetry").addEventListener("click", () => refreshHistory());
$("historyPageSize").addEventListener("change", () => {
  state.historyLimit = Number($("historyPageSize").value); state.historyPage = 0; state.selectedJobs.clear(); updateSelectionUI(); refreshHistory();
});

function watchJob(job, { focus = true } = {}) {
  state.jobRetries = 0; state.batchRetries = 0;
  $("processingNotice").hidden = true;
  setBusy(true);
  if (job.batch_id) {
    clearTimeout(state.timer);
    state.batchId = job.batch_id;
    state.monitor = { type: "batch", id: job.batch_id };
    $("batchPanel").hidden = false;
    if (focus) showPanel("batchPanel");
    pollBatch();
  } else {
    clearTimeout(state.batchTimer);
    state.jobId = job.id;
    state.monitor = { type: "job", id: job.id };
    $("progressPanel").hidden = false;
    $("spinner").className = "spinner";
    $("sourceText").textContent = `${job.clip_count || 0} 段素材 · 正在处理`;
    setStage(job.stage || "排队中", job.progress || 0);
    if (focus) showPanel("progressPanel");
    poll();
  }
}

$("historyFilter").addEventListener("change", () => {
  state.historyStatus = $("historyFilter").value; state.historyPage = 0; state.selectedJobs.clear(); refreshHistory();
});
$("historySearch").addEventListener("input", () => {
  state.historyQuery = $("historySearch").value.trim(); state.historyPage = 0; state.selectedJobs.clear();
  clearTimeout(state.searchTimer); state.searchTimer = setTimeout(refreshHistory, 250);
});
$("historyRefresh").addEventListener("click", () => refreshHistory());
$("historyPrev").addEventListener("click", () => { if (state.historyPage > 0) { state.historyPage -= 1; refreshHistory(); } });
$("historyNext").addEventListener("click", () => { state.historyPage += 1; refreshHistory(); });

function updateSelectionUI() {
  const eligible = state.historyJobs.filter((job) => job.can_delete);
  const selected = eligible.filter((job) => state.selectedJobs.has(job.id)).length;
  $("historySelectAll").disabled = !eligible.length || state.deleteBusy;
  $("historySelectAll").checked = eligible.length > 0 && selected === eligible.length;
  $("historySelectAll").indeterminate = selected > 0 && selected < eligible.length;
  $("selectionCount").textContent = state.selectedJobs.size ? `已选择 ${state.selectedJobs.size} 条` : "未选择记录";
  $("deleteSelectedBtn").disabled = !state.selectedJobs.size || state.deleteBusy;
  $("clearSelectionBtn").hidden = !state.selectedJobs.size;
  $("clearSelectionBtn").disabled = state.deleteBusy;
  document.querySelectorAll(".history-record").forEach((row) => {
    const checked = state.selectedJobs.has(row.dataset.jobId);
    row.querySelector(".record-check").checked = checked; row.classList.toggle("is-checked", checked);
  });
}

$("historySelectAll").addEventListener("change", () => {
  for (const job of state.historyJobs.filter((item) => item.can_delete)) {
    if ($("historySelectAll").checked && state.selectedJobs.size < 100) state.selectedJobs.add(job.id);
    else if (!$("historySelectAll").checked) state.selectedJobs.delete(job.id);
  }
  updateSelectionUI();
});
$("deleteSelectedBtn").addEventListener("click", () => openDelete([...state.selectedJobs]));

// 顶栏「清理全部」：拉全量记录，挑出当前允许删除的（排队/执行中与清理失败的记录自动排除），
// 交给同一个删除对话框确认。复用 /api/jobs/delete，不新增后端接口。
async function collectDeletableIds() {
  const ids = [];
  let offset = 0;
  for (;;) {
    const response = await fetch(`/api/jobs?limit=100&offset=${offset}&status=all`);
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "读取记录失败");
    const page = data.jobs || [];
    ids.push(...page.filter((job) => job.can_delete).map((job) => job.id));
    offset += page.length;
    if (!page.length || offset >= (data.total || 0)) break;
  }
  return ids;
}

$("cleanAllBtn").addEventListener("click", async () => {
  if (state.deleteBusy) return;
  const button = $("cleanAllBtn");
  button.disabled = true;
  try {
    const ids = await collectDeletableIds();
    if (!ids.length) { toast("没有可清理的记录"); return; }
    if (ids.length > 100) { toast(`可清理记录 ${ids.length} 条 超过单次上限 100 请先分批删除`); return; }
    openDelete(ids);
  } catch (error) {
    toast(error.message || "读取记录失败，请重试");
  } finally {
    button.disabled = false;
  }
});
$("clearSelectionBtn").addEventListener("click", () => {
  state.selectedJobs.clear(); updateSelectionUI();
  ($("historySelectAll").disabled ? $("historySearch") : $("historySelectAll")).focus({ preventScroll: true });
});

function renderDeleteNames() {
  $("deleteNames").replaceChildren();
  for (const id of state.deleteTargets.slice(0, 6)) {
    const item = document.createElement("li"); item.textContent = state.historyCache.get(id)?.download_name || "处理记录";
    $("deleteNames").appendChild(item);
  }
  if (state.deleteTargets.length > 6) {
    const item = document.createElement("li"); item.textContent = `共 ${state.deleteTargets.length} 条记录`; $("deleteNames").appendChild(item);
  }
}

function openDelete(ids) {
  if (state.deleteBusy || !ids.length) return;
  if (!openDialog("deleteDialog")) return;
  state.deleteTargets = ids; $("deleteError").hidden = true; renderDeleteNames();
}
function closeDelete() { if (!state.deleteBusy) closeDialog("deleteDialog"); }
$("deleteCancel").addEventListener("click", closeDelete);
$("deleteClose").addEventListener("click", closeDelete);
$("deleteDialog").addEventListener("cancel", (event) => { if (state.deleteBusy) event.preventDefault(); });
$("deleteForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (state.deleteBusy || !state.deleteTargets.length || $("deleteDialog").classList.contains("is-closing")) return;
  const ids = [...state.deleteTargets];
  state.deleteBusy = true;
  $("deleteDialog").setAttribute("aria-busy", "true");
  $("deleteConfirm").disabled = true; $("deleteCancel").disabled = true; $("deleteClose").disabled = true;
  $("deleteConfirm").textContent = "正在清理…"; $("deleteConfirm").classList.add("is-loading"); updateSelectionUI();
  try {
    const response = await fetch("/api/jobs/delete", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ job_ids: ids }) });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "删除失败，请重试");
    for (const id of data.deleted) { state.selectedJobs.delete(id); state.historyCache.delete(id); state.downloadNames.delete(id); }
    if (data.deleted.includes(state.reviewJobId)) { $("reviewPanel").hidden = true; state.reviewJobId = null; pauseReviewPlayer(); }
    await refreshHistory(); refreshDisk();
    if (state.batchId) pollBatch();
    if (data.failed.length) {
      state.deleteTargets = data.failed.map((item) => item.id); renderDeleteNames();
      $("deleteError").textContent = `${data.deleted.length ? `已删除 ${data.deleted.length} 条。` : ""}${[...new Set(data.failed.map((item) => item.detail))].join("；")}`;
      $("deleteError").hidden = false;
    } else {
      closeDialog("deleteDialog"); toast(`已删除 ${data.deleted.length} 条 · 清理约 ${formatSize(data.freed_bytes)}`);
    }
  } catch (error) {
    $("deleteError").textContent = error.message; $("deleteError").hidden = false;
  } finally {
    state.deleteBusy = false; $("deleteDialog").removeAttribute("aria-busy");
    $("deleteConfirm").disabled = false; $("deleteCancel").disabled = false; $("deleteClose").disabled = false;
    $("deleteConfirm").textContent = "删除并清理文件"; $("deleteConfirm").classList.remove("is-loading"); updateSelectionUI();
  }
});

async function initializeWorkspace() {
  try {
    const prefs = JSON.parse(localStorage.getItem("workbench.historyView") || "{}");
    if (["all", "active", "done", "review", "error"].includes(prefs.status)) state.historyStatus = prefs.status;
    if ([10, 20, 50].includes(prefs.limit)) state.historyLimit = prefs.limit;
    if (typeof prefs.query === "string") state.historyQuery = prefs.query.slice(0, 100);
    $("historyFilter").value = state.historyStatus; $("historySearch").value = state.historyQuery; $("historyPageSize").value = state.historyLimit;
  } catch {}
  const data = await refreshHistory();
  if (!data) return;
  if (data.active_job) watchJob(data.active_job, { focus: false });
}
initializeWorkspace();

$("historySearch").title = "按 / 快速搜索，Esc 清空";
$("cueList").addEventListener("input", (event) => event.target.removeAttribute("aria-invalid"));
document.addEventListener("keydown", (event) => {
  if (event.isComposing || document.querySelector("dialog[open]")) return;
  const typing = event.target.closest("input,textarea,select,[contenteditable=true]");
  if (event.key === "/" && !typing && !event.ctrlKey && !event.metaKey && !event.altKey) {
    event.preventDefault(); showPanel("historyPanel"); $("historySearch").focus({ preventScroll: true });
  }
  if (event.key === "Escape" && event.target === $("historySearch") && state.historyQuery) { event.preventDefault(); resetHistoryFilters(); }
  // 校对面板里按空格播放 / 暂停，焦点在输入框或按钮上时不抢按键。
  if (event.key === " " && !typing && !event.ctrlKey && !event.metaKey && !event.altKey
    && !$("reviewPanel").hidden && !event.target.closest("button")) {
    event.preventDefault(); reviewTogglePlay();
  }
  if ((event.ctrlKey || event.metaKey) && event.key === "Enter" && !typing && !$("startBtn").disabled) { event.preventDefault(); start(); }
});

function resumeWorkspace() {
  syncConfigChips(); refreshDisk(); refreshHistory();
  if (state.monitor?.type === "job") poll(0);
  if (state.monitor?.type === "batch") pollBatch(0);
}
window.addEventListener("online", resumeWorkspace);
window.addEventListener("offline", () => {
  $("statusDot").className = "status-dot offline"; $("statusText").textContent = "连接已断开";
  $("serverMeta").textContent = "恢复连接后会继续获取进度";
});
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") resumeWorkspace(); });
