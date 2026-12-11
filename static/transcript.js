// 核对窗口只读取任务已有的成片和台词时间码。
const openTranscript = (() => {
  const dialog = $("transcriptDialog");
  const video = $("transcriptVideo");
  const list = $("transcriptList");
  const search = $("transcriptSearch");
  const loop = $("transcriptLoop");
  const exportButton = $("transcriptExport");
  const playback = $("transcriptPlayback");
  let job = null;
  let controller = null;
  let cues = [];
  let selected = null;
  let segment = null;
  let animation = 0;
  let playRequest = 0;

  function timecode(seconds, srt = false) {
    const ms = Math.round(seconds * 1000);
    const wholeSeconds = Math.floor(ms / 1000);
    const pad = value => String(value).padStart(2, "0");
    const minutes = Math.floor(wholeSeconds / 60);
    const tail = pad(wholeSeconds % 60);
    if (!srt) return minutes + ":" + tail + "." + String(ms % 1000).padStart(3, "0").slice(0, 2);
    return pad(Math.floor(minutes / 60)) + ":" + pad(minutes % 60) + ":" + tail + "," + String(ms % 1000).padStart(3, "0");
  }

  function stopSegment() {
    playRequest++;
    segment = null;
    cancelAnimationFrame(animation);
  }

  function checkEnd() {
    cancelAnimationFrame(animation);
    if (!segment || video.seeking || video.paused) return;
    if (video.currentTime >= Math.min(segment.end, video.duration)) {
      if (loop.checked) {
        video.currentTime = segment.start;
      } else {
        const end = Math.min(segment.end, video.duration);
        stopSegment();
        video.pause();
        video.currentTime = end;
        return;
      }
    }
    animation = requestAnimationFrame(checkEnd);
  }

  async function playCue(cue) {
    if (!job || !dialog.open) return;
    stopSegment();
    if (video.error) return;
    if (Number.isFinite(video.duration) && video.duration <= cue.start) {
      video.pause();
      playback.textContent = "该句起点超出成片时长。";
      return;
    }
    selected = segment = cue;
    const request = playRequest;
    list.querySelector('[aria-current="true"]')?.removeAttribute("aria-current");
    list.querySelector('[data-index="' + cue.index + '"]')?.setAttribute("aria-current", "true");
    playback.textContent = "第 " + (cue.index + 1) + " 句 · " + timecode(cue.start) + " – " + timecode(cue.end);
    try {
      video.currentTime = cue.start;
      await video.play();
      if (request === playRequest) checkEnd();
    } catch {
      if (request === playRequest && !video.error) {
        playback.textContent = "播放未开始，可使用播放器的播放按钮或重试本句。";
      }
    }
  }

  // 拖动播放器到所选台词之外时，交还给普通播放。
  video.addEventListener("seeking", () => {
    if (segment && (video.currentTime < segment.start - 0.02 || video.currentTime > segment.end + 0.02)) {
      stopSegment();
      playback.textContent = "自由播放";
    }
  });
  for (const event of ["playing", "seeked", "timeupdate"]) video.addEventListener(event, checkEnd);
  video.addEventListener("ended", () => {
    if (segment && loop.checked) playCue(segment);
    else stopSegment();
  });
  video.addEventListener("error", () => {
    if (!job || !video.error) return;
    stopSegment();
    playback.textContent = "成片暂时无法播放。";
    $("transcriptMediaRetry").hidden = false;
  });
  $("transcriptMediaRetry").addEventListener("click", () => {
    $("transcriptMediaRetry").hidden = true;
    playback.textContent = "正在加载成片…";
    video.load();
  });
  video.addEventListener("loadedmetadata", () => {
    if (job && !segment) playback.textContent = "点击台词可试听对应片段。";
  });

  function renderList() {
    const query = search.value.trim().toLocaleLowerCase();
    const matches = cues.filter(cue => cue.text.toLocaleLowerCase().includes(query));
    $("transcriptCount").textContent = query ? "匹配 " + matches.length + " / " + cues.length + " 句" : "共 " + cues.length + " 句";
    const rows = document.createDocumentFragment();
    for (const cue of matches) {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "transcript-cue";
      row.dataset.index = cue.index;
      if (selected === cue) row.setAttribute("aria-current", "true");
      const stamp = document.createElement("small");
      stamp.textContent = (cue.index + 1) + "  ·  " + timecode(cue.start) + " – " + timecode(cue.end) + (cue.skip ? "  ·  自带字幕" : "");
      const line = document.createElement("span");
      line.textContent = cue.text;
      row.append(stamp, line);
      row.addEventListener("click", () => playCue(cue));
      rows.append(row);
    }
    if (!matches.length) {
      const empty = document.createElement("p");
      empty.className = "transcript-empty";
      empty.textContent = query ? "没有匹配的台词，请更换关键词。" : "这条记录没有可用的字幕时间码。";
      rows.append(empty);
    }
    list.replaceChildren(rows);
    list.scrollTop = 0;
  }

  async function readCues() {
    controller?.abort();
    const request = new AbortController();
    controller = request;
    $("transcriptRetry").hidden = true;
    search.disabled = true;
    loop.disabled = true;
    exportButton.disabled = true;
    $("transcriptCount").textContent = "正在读取台词…";
    list.replaceChildren();
    try {
      const response = await fetch("/api/jobs/" + encodeURIComponent(job.id) + "/review", {
        signal: AbortSignal.any([request.signal, AbortSignal.timeout(15000)])
      });
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (request.signal.aborted) return;
      cues = (data.cues || []).filter(cue => cue && Number.isFinite(cue.start) && Number.isFinite(cue.end)
        && cue.start >= 0 && cue.end > cue.start && typeof cue.text === "string" && cue.text.trim())
        .map((cue, index) => ({ ...cue, index }));
      const canExport = cues.some(cue => !cue.skip);
      exportButton.disabled = !canExport;
      exportButton.title = canExport ? "导出全部参与烧录的字幕" : "没有参与烧录的字幕可导出";
      search.disabled = loop.disabled = !cues.length;
      renderList();
    } catch {
      if (request.signal.aborted) return;
      $("transcriptCount").textContent = "字幕读取失败";
      $("transcriptRetry").hidden = false;
    }
  }

  exportButton.addEventListener("click", () => {
    if (!job) return;
    const blocks = cues.filter(cue => !cue.skip).map((cue, index) => [
      index + 1,
      timecode(cue.start, true) + " --> " + timecode(cue.end, true),
      cue.text.trim().replace(/\r\n|\r|\n/g, "\r\n"),
    ].join("\r\n"));
    if (!blocks.length) return;
    const url = URL.createObjectURL(new Blob([blocks.join("\r\n\r\n") + "\r\n"], { type: "application/x-subrip;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = downloadNameFor(job).replace(/\.mp4$/i, "") + ".srt";
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  search.addEventListener("input", renderList);
  search.addEventListener("keydown", event => {
    if (event.key === "Escape" && !event.isComposing) {
      event.preventDefault();
      closeDialog("transcriptDialog");
    }
  });
  $("transcriptRetry").addEventListener("click", readCues);
  $("transcriptClose").addEventListener("click", () => closeDialog("transcriptDialog"));
  dialog.addEventListener("close", () => {
    controller?.abort();
    stopSegment();
    job = selected = null;
    cues = [];
    video.pause();
    video.removeAttribute("src");
    video.load();
    list.replaceChildren();
  });

  return function open(record) {
    if (!openDialog("transcriptDialog")) return;
    job = record;
    $("transcriptName").textContent = downloadNameFor(record);
    search.value = "";
    loop.checked = false;
    $("transcriptMediaRetry").hidden = true;
    playback.textContent = "正在加载成片…";
    video.src = "/api/jobs/" + encodeURIComponent(record.id) + "/result?inline=true";
    readCues();
  };
})();
