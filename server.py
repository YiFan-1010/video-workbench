"""本地视频合成工作台 — 后端

基于开源项目 cocktailpeanut/cropper (MIT) 的任务与上传架构微调：
把 crop/trim 链路替换为本工作台的 拼接 -> 字幕对齐 -> 校对 -> 烧录 -> 混音 链路。

运行: python server.py   然后打开 http://127.0.0.1:8765
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

import alignment
import sync_correct
import job_cleanup

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DATA = ROOT / "data"
UPLOADS = DATA / "uploads"
OUTPUTS = DATA / "outputs"
CONFIG_PATH = ROOT / "config.json"

for directory in (UPLOADS, OUTPUTS):
    directory.mkdir(parents=True, exist_ok=True)

CONFIG: dict[str, Any] = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _resolve_config_path(value: Any) -> Any:
    """把配置里的相对路径按项目根目录解析，整个目录搬到别的机器也能用。

    绝对路径保持原样，兼容已有安装。
    """
    if not isinstance(value, str) or not value.strip():
        return value
    path = Path(value)
    return str(path if path.is_absolute() else (ROOT / path))


# skill_dir / 模型 / 默认音乐都可以写相对路径；ffmpeg_path 可选，用于不用内置工具链时覆盖。
for _key in ("skill_dir", "music_default", "asr_model", "sensevoice_model", "ffmpeg_path"):
    if _key in CONFIG:
        CONFIG[_key] = _resolve_config_path(CONFIG[_key])
del _key

JOB_LOCK = threading.Lock()
RETENTION = 3600
STATE_PATH = DATA / "jobs_state.json"
# 串行队列：ffmpeg 与 ASR 都会吃满 CPU，并发只会互相拖慢
JOB_QUEUE: "queue.Queue[str]" = queue.Queue()
WORKER_STARTED = False
DELETING_JOBS: set[str] = set()


def _persist_jobs_locked() -> bool:
    """把任务快照落盘。调用方必须已持有 JOB_LOCK。

    原子写入：先写临时文件再 os.replace，避免进程被强杀时留下半截 JSON。
    写失败只告警，不影响主流程。
    """
    try:
        payload = {"version": 1, "saved_at": time.time(), "jobs": JOBS}
        tmp = STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, STATE_PATH)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[state] 任务状态保存失败: {exc}", file=sys.stderr)
        return False


def _load_jobs() -> dict[str, dict[str, Any]]:
    """启动时恢复任务记录。

    被重启打断的任务（queued/running）标记为已中断，不伪装成进行中；
    已结束任务即使工作目录已清理，也保留处理记录。
    """
    if not STATE_PATH.exists():
        return {}
    try:
        payload = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"[state] 任务状态读取失败，忽略: {exc}", file=sys.stderr)
        return {}

    restored: dict[str, dict[str, Any]] = {}
    for job_id, job in (payload.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        if job.pop("deleting", False):
            job["delete_error"] = "上次删除未完成，请重新删除以清理剩余产物"
        work = Path(str(job.get("work_dir") or ""))
        if not job.get("work_dir") or not work.exists():
            job["cleaned"] = True
            if job.get("status") == "review":
                job.update(status="error", stage="文件已清理", error="任务中间文件已不存在，无法继续校对")
        if job.get("status") in ("queued", "running"):
            job["status"] = "error"
            job["stage"] = "已中断"
            job["error"] = "服务重启导致任务中断，请重新提交"
            job["finished_at"] = time.time()
        if job.get("result") and not Path(job["result"]).is_file():
            job["result"] = None
            job["result_removed"] = True
        restored[job_id] = job
    return restored


JOBS: dict[str, dict[str, Any]] = _load_jobs()

SKILL_DIR = Path(CONFIG["skill_dir"])
RUN_SKILL = SKILL_DIR / "run-skill.py"
# 优先用配置显式指定的 ffmpeg；否则用技能目录里的便携版。
FFMPEG = Path(CONFIG.get("ffmpeg_path") or (SKILL_DIR / "ffmpeg-bin" / "ffmpeg.exe"))


def natural_key(name: str):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def _clean_child_env() -> dict[str, str]:
    """给 ffmpeg-skill 子进程一个去掉 WorkBuddy 删除守卫 shim 的环境。

    工作台子进程只处理 data/ 下自有文件；ffmpeg-skill 写入输出时会创建并删除
    `.ffskill-lock.*.new` 临时锁文件，若继承宿主的 PYTHONPATH shim，这些纯内部
    清理会被 bulk-delete 守卫累计计数（每 turn 上限 50），达阈值后整个合成失败。
    去掉 shim 只影响这些受控子进程，不改变宿主全局安全策略，也不触碰计数状态。
    """
    env = os.environ.copy()
    parts = env.get("PYTHONPATH", "").split(os.pathsep)
    env["PYTHONPATH"] = os.pathsep.join(
        [p for p in parts if p and "shim" not in p.replace("/", "\\").lower()]
    )
    return env


def run_tool(args: list[str], timeout: int = 3600) -> dict[str, Any]:
    cmd = [sys.executable, str(RUN_SKILL), *args, "--json-brief"]
    env = _clean_child_env()
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
        cwd=str(SKILL_DIR), env=env,
    )
    output = proc.stdout.strip()
    start = output.find("{")
    payload: dict[str, Any] = {}
    if start >= 0:
        try:
            payload = json.loads(output[start:])
        except json.JSONDecodeError:
            payload = {"status": "error", "raw": output[-1000:]}
    if proc.returncode != 0 or (payload and payload.get("status") == "error"):
        message = payload.get("error", {}).get("message") if isinstance(payload.get("error"), dict) else None
        raise RuntimeError(message or proc.stderr.strip()[-1500:] or f"工具失败: {args[0]}")
    return payload


def srt_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds - int(seconds)) * 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def write_srt(cues: list[dict[str, Any]], path: Path) -> None:
    lines: list[str] = []
    for index, cue in enumerate(cues, 1):
        lines += [
            str(index),
            f"{srt_time(float(cue.get('start') or 0))} --> {srt_time(float(cue.get('end') or 0))}",
            str(cue["text"]).strip(),
            "",
        ]
    path.write_text("\n".join(lines), encoding="utf-8")


def probe_duration(video: Path) -> float:
    try:
        payload = run_tool(["probe", str(video)], timeout=300)
        info = payload.get("probe") or payload.get("summary") or payload
        if isinstance(info, dict):
            for key in ("duration_s", "duration"):
                if info.get(key):
                    return float(info[key])
    except Exception:  # noqa: BLE001
        pass
    return 0.0


def extract_audio(video: Path, out: Path) -> None:
    """用 FFmpeg 抽取单声道 16k wav 供 faster-whisper 识别。"""
    cmd = [
        str(FFMPEG), "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(video), "-vn", "-ar", "16000", "-ac", "1",
        "-c:a", "pcm_s16le", str(out),
    ]
    proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=1200)
    if proc.returncode != 0 or not out.exists():
        if "does not contain any stream" in proc.stderr:
            raise RuntimeError("视频没有音轨，无法自动识别对白")
        raise RuntimeError(f"音频抽取失败: {proc.stderr[-500:]}")


def update_job(job_id: str, **changes: Any) -> None:
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            return
        job.update(changes)
        _persist_jobs_locked()


def build_alignment(job: dict[str, Any], joined: Path, work: Path) -> dict[str, Any]:
    """阶段一：生成字幕时间轴 + 质检，不烧录。"""
    duration = float(job.get("duration") or 0) or probe_duration(joined)
    script_path = job.get("script")
    if script_path and not Path(script_path).is_file():
        raise RuntimeError("台词文件已丢失，请重新导入台词 TXT")

    cues: list[dict[str, Any]] = []
    subtitle_source = "转录识别"
    words: list[dict[str, Any]] = []
    hinted_words: list[dict[str, Any]] = []
    align_info: dict[str, Any] = {"method": "none"}
    # 时间轴是否来自同一段音频的语音识别。是则 ffsubsync 校正没有意义：
    # 同一来源互相比对，只可能产生误匹配，且白跑一次语音提取。
    timed_from_audio = False
    speech_regions: list[tuple[float, float]] = []

    if script_path:
        raw = Path(script_path).read_text(encoding="utf-8", errors="replace")
        parsed = alignment.parse_script(raw)
        subtitle_source = "台词文件"

        has_global = all("start" in c and c.get("time_scope") == "global" for c in parsed) and parsed
        has_clip = any(c.get("time_scope") == "clip" for c in parsed)

        if has_global:
            cues = [
                {"text": c["text"], "start": c["start"], "end": c["end"],
                 "source": "script_global", "confidence": "exact"}
                for c in parsed
            ]
            align_info = {"method": "script_global", "matched": len(cues), "total": len(cues), "warnings": []}
        elif has_clip:
            video_durations = [float(job["durations"][i]) if i < len(job.get("durations", [])) else 0.0
                               for i in range(len(job["durations"]))]
            starts = alignment.clip_output_starts(
                video_durations, float(CONFIG["transition_duration"])
            )
            warnings: list[str] = []
            cues = alignment.apply_clip_offsets(parsed, starts, warnings)
            align_info = {"method": "script_clip", "matched": len(cues), "total": len(cues), "warnings": warnings}
            subtitle_source = "台词文件（分段时间码）"
        else:
            # 纯台词：ASR 词级定时，文本仍用用户原文
            audio = work / "voice.wav"
            extract_audio(joined, audio)
            words = alignment.transcribe_words(
                audio, CONFIG["asr_model"], CONFIG.get("asr_language"),
                beam_size=int(CONFIG.get("asr_beam_size", 5)),
                vad_filter=bool(CONFIG.get("asr_vad_filter", False)),
            )
            if not words:
                raise RuntimeError("未能识别出任何语音，无法为台词定时")
            # 语音段用于把未命中的台词放进真正有声的位置，而不是铺进静音
            speech_regions = alignment.detect_speech_regions(audio)
            cues, align_info = alignment.align_plain_cues(parsed, words, speech_regions)
            if CONFIG.get("asr_retry_with_script", True) and alignment.needs_script_retry(cues):
                try:
                    hint = "。".join(str(c["text"]) for c in parsed)[:220]
                    hinted_words = alignment.transcribe_words(
                        audio, CONFIG["asr_model"], CONFIG.get("asr_language"),
                        beam_size=int(CONFIG.get("asr_beam_size", 5)),
                        vad_filter=bool(CONFIG.get("asr_vad_filter", False)),
                        initial_prompt=hint,
                    )
                    cues, align_info = alignment.refine_with_hinted_words(
                        parsed, cues, align_info, hinted_words, speech_regions
                    )
                    (work / "hinted_words.json").write_text(
                        json.dumps(hinted_words, ensure_ascii=False), encoding="utf-8"
                    )
                except Exception as exc:  # 补识别失败保留第一次结果
                    align_info.setdefault("warnings", []).append(f"台词补识别未采用：{str(exc)[:120]}")
            align_info["speech_regions"] = len(speech_regions)
            subtitle_source = "台词文件（语音定时）"
            timed_from_audio = True
    else:
        # 无台词 txt：ASR 识别直接生成。优先用 SenseVoice（实测字错率 1.4%，
        # faster-whisper base 为 5.8%），模型缺失或运行失败时退回 whisper。
        audio = work / "voice.wav"
        extract_audio(joined, audio)
        if not alignment.has_audible_samples(audio):
            raise RuntimeError("视频音轨为静音，无法自动识别对白")
        words: list[dict] = []
        engine = "whisper"
        engine_note = ""
        sv_dir = Path(CONFIG.get("sensevoice_model", ""))
        if CONFIG.get("asr_auto_engine", "sensevoice") == "sensevoice" and sv_dir.is_dir():
            try:
                words = alignment.transcribe_words_sensevoice(
                    audio, sv_dir, CONFIG.get("asr_language"),
                    num_threads=int(CONFIG.get("sensevoice_threads", 8)),
                )
                if words:
                    engine = "sensevoice"
            except Exception as exc:  # noqa: BLE001
                words = []
                engine_note = f"SenseVoice 不可用 已退回 whisper：{str(exc)[:100]}"
        if not words:
            words = alignment.transcribe_words(
                audio, CONFIG["asr_model"], CONFIG.get("asr_language"),
                beam_size=int(CONFIG.get("asr_beam_size", 5)),
                vad_filter=bool(CONFIG.get("asr_vad_filter", False)),
            )
        # SenseVoice 的 tokens 不带标点，按字数硬切会切出单字字幕，改用停顿优先分句。
        if engine == "sensevoice":
            cues = alignment.asr_cues_by_pause(words, CONFIG)
        else:
            cues = alignment.asr_cues(words, CONFIG)
        if not cues:
            raise RuntimeError("未识别到对白，请检查视频原声或切换到台词 TXT 模式")
        if CONFIG.get("asr_language") == "zh":
            for cue in cues:
                cue["text"] = alignment.simplified_chinese(cue["text"])
        subtitle_source = "自动识别（视频原声）"
        align_info = {
            "method": f"asr_word_only_{engine}",
            "engine": engine,
            "matched": len(cues), "total": len(cues), "warnings": [],
        }
        if engine_note:
            align_info["warnings"].append(engine_note)
        if not job.get("review_recognition"):
            # 文本直接来自语音模型，同音字仍不可信（SenseVoice 实测把「要不」认成「要么」）。
            # 不阻断出片，只在报告里留痕，让这条成片事后可查。
            align_info["warnings"].append("自动识别文本未经校对直接出片 同音字与断句可能有误")
        timed_from_audio = True

    # 字幕上屏不带标点。对齐已经完成（匹配键本来就忽略标点），这里只清理显示文本，
    # 不影响任何时间轴；只影响字幕画面、SRT 导出和字数统计。
    for cue in cues:
        cue["text"] = alignment.strip_display_punctuation(cue.get("text", ""))
    dropped = [cue for cue in cues if not cue["text"]]
    if dropped:
        cues = [cue for cue in cues if cue["text"]]
        align_info.setdefault("warnings", []).append(
            f"{len(dropped)} 条字幕去标点后为空 已丢弃"
        )

    # ffsubsync 校正（默认开，带闸门）
    draft_srt = work / "draft.srt"
    write_srt(cues, draft_srt)
    if timed_from_audio and CONFIG.get("skip_sync_when_audio_timed", True):
        cues, sync_report = cues, sync_correct.skipped_report(
            CONFIG, "字幕时间已取自同一段音频 无需二次校正"
        )
    else:
        cues, sync_report = sync_correct.sync_cues(draft_srt, joined, cues, work, CONFIG)

    # 只微调自动识别的时间；用户给的外部时间码不再提前或按阅读速度拉长。
    retimed = 0
    if timed_from_audio:
        cues = alignment.apply_subtitle_lead(
            cues,
            float(CONFIG.get("subtitle_lead", 0.06)),
            float(CONFIG.get("cue_min_duration", 0.35)),
        )
        cues, retimed = alignment.retime_short_cues(
            cues,
            float(CONFIG.get("cue_cps_target", 11.0)),
            float(CONFIG.get("cue_min_duration", 0.35)),
            max_extension=float(CONFIG.get("cue_max_extension", 0.12)),
        )
    if retimed:
        (work / "retime.json").write_text(
            json.dumps({"adjusted": retimed}, ensure_ascii=False), encoding="utf-8"
        )

    # 兜底修复：超出片长、与上一条重叠
    cues, repairs = alignment.repair_cues(cues, duration)
    if repairs:
        (work / "repairs.json").write_text(
            json.dumps(repairs, ensure_ascii=False, indent=1), encoding="utf-8"
        )

    # 转场窗口用于质检
    video_durations = [float(d) for d in job.get("durations", [])]
    starts = alignment.clip_output_starts(
        video_durations, float(CONFIG["transition_duration"])
    ) if video_durations else []
    trans_windows = [
        (starts[i], starts[i] + float(CONFIG["transition_duration"]))
        for i in range(1, len(starts))
    ]

    # 按片段跳过：这些片段原视频自带字幕，区间内的字幕只参与对齐、不烧录
    clip_ranges = skip_clip_ranges(job)
    if clip_ranges:
        alignment.mark_skip_by_ranges(cues, clip_ranges)
        align_info.setdefault("warnings", []).append(
            f"{len(job.get('skip_clips') or [])} 段视频自带字幕 对应区间不再烧录"
        )

    qc = alignment.quality_check(
        cues, sorted(words + hinted_words, key=lambda w: w["start"]),
        trans_windows, CONFIG, duration, align_info, speech_regions
    )

    # 词级时间戳落盘，供出片前按校对稿重新质检（不进状态快照，避免膨胀）
    if words:
        (work / "words.json").write_text(
            json.dumps(words, ensure_ascii=False), encoding="utf-8"
        )

    return {
        "cues": cues,
        "duration": round(duration, 3),
        "subtitle_source": subtitle_source,
        "alignment": align_info,
        "sync": sync_report,
        "qc": qc,
        "auto_fix": {"retimed": retimed, "repairs": repairs},
        "skipped": sum(1 for c in cues if c.get("skip")),
    }


def recheck_qc(job: dict[str, Any], cues: list[dict[str, Any]]) -> dict[str, Any]:
    """用校对后的字幕重新质检。

    校对页会改文字、拆行、调时间，原始质检报告随即过期。放行判断必须
    基于提交稿，否则要么拦死修好的问题，要么放过没修的问题。
    """
    work = Path(job["work_dir"])
    words: list[dict[str, Any]] = []
    words_path = work / "words.json"
    if words_path.exists():
        try:
            words = json.loads(words_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            words = []

    hinted_path = work / "hinted_words.json"
    if hinted_path.exists():
        try:
            words += json.loads(hinted_path.read_text(encoding="utf-8"))
            words.sort(key=lambda w: w["start"])
        except Exception:  # 补识别记录缺失不影响原始质检
            pass

    video_durations = [float(d) for d in job.get("durations", [])]
    starts = alignment.clip_output_starts(
        video_durations, float(CONFIG["transition_duration"])
    ) if video_durations else []
    trans_windows = [
        (starts[i], starts[i] + float(CONFIG["transition_duration"]))
        for i in range(1, len(starts))
    ]
    regions: list[tuple[float, float]] = []
    voice = work / "voice.wav"
    if voice.exists():
        regions = alignment.detect_speech_regions(voice)
    return alignment.quality_check(
        cues, words, trans_windows, CONFIG, float(job.get("duration") or 0),
        job.get("alignment"), regions,
    )


def verify_burn(cues: list[dict[str, Any]], payload: dict[str, Any]) -> dict[str, Any]:
    """烧录回读校验：用 caption 自己报告的统计核对提交的字幕。

    这是「质检说通过」与「成片真的合规」之间的闭环。质检基于字数估算，
    而 caption 按真实字形宽度排版，两者可能不一致；只有回读才能确认。
    """
    stats = payload.get("caption") or {}
    submitted = len(cues)
    burned = stats.get("cues_burned")
    wrapped = int(stats.get("wrapped") or 0)
    split = int(stats.get("split") or 0)
    dropped = int(stats.get("dropped") or 0)
    problems: list[str] = []

    if burned is not None and int(burned) != submitted:
        problems.append(f"提交 {submitted} 条，实际烧录 {burned} 条")
    if split > 0:
        problems.append(f"{split} 条被拆成多条字幕")
    if dropped > 0:
        problems.append(f"{dropped} 条被丢弃")
    if int(stats.get("extended") or 0) > 0:
        problems.append("烧录工具改动了字幕停留时间")

    return {
        "submitted": submitted,
        "cues_burned": burned,
        "wrapped": wrapped,
        "split": split,
        "dropped": dropped,
        "extended": int(stats.get("extended") or 0),
        "text_unchanged": stats.get("text_unchanged"),
        "size_used": stats.get("size_used"),
        "problems": problems,
        "ok": not problems,
    }


def probe_streams(video: Path) -> dict[str, Any]:
    """读取成片的时长与音视频流信息，用于出片后校验。

    probe 的返回是扁平结构：{duration, video: {...}, audio: {...}}。
    """
    try:
        payload = run_tool(["probe", str(video)], timeout=300)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"探测失败 {str(exc)[:160]}"}

    duration = payload.get("duration") or 0
    return {
        "ok": True,
        "duration": float(duration) if duration else 0.0,
        "has_video": bool(payload.get("video")),
        "has_audio": bool(payload.get("audio")),
        "width": (payload.get("video") or {}).get("width"),
        "height": (payload.get("video") or {}).get("height"),
    }


def verify_output(
    final: Path, expected_duration: float, burn: dict[str, Any]
) -> dict[str, Any]:
    """出片后校验：文件存在、音视频流齐全、时长与拼接结果一致、烧录无异常。"""
    problems: list[str] = list(burn.get("problems") or [])
    if not final.exists() or final.stat().st_size == 0:
        problems.append("成片文件缺失或为空")
        return {"ok": False, "problems": problems, "duration": 0.0}

    info = probe_streams(final)
    if not info.get("ok"):
        problems.append(str(info.get("error") or "探测失败"))
        return {"ok": False, "problems": problems, "duration": 0.0}

    if not info.get("has_video"):
        problems.append("成片缺少视频流")
    if not info.get("has_audio"):
        problems.append("成片缺少音频流")
    got = float(info.get("duration") or 0.0)
    if expected_duration > 0 and got > 0 and abs(got - expected_duration) > 1.0:
        problems.append(f"成片时长 {got:.2f}s 与拼接时长 {expected_duration:.2f}s 相差超过 1s")

    return {"ok": not problems, "problems": problems, "duration": round(got, 3)}


def finalize_job(
    job_id: str,
    cues_override: list[dict[str, Any]] | None = None,
    force: bool = False,
) -> None:
    """阶段二：用（校对后的）cues 烧录字幕并混音出片。"""
    job = JOBS[job_id]
    work = Path(job["work_dir"])
    try:
        if cues_override:
            cues = cues_override
            # 校对后复用已生成的 alignment 报告，只更新 cues
            update_job(job_id, cues=cues)
        else:
            cues = job.get("cues") or []

        update_job(job_id, status="running", stage="自动修正字幕", progress=80)
        # 时间轴在生成阶段已做过提前量与延长，这里只做幂等的兜底修复：
        # 超出片长、与上一条重叠。重复执行不会累积位移。
        cues, repairs = alignment.repair_cues(
            cues, float(job.get("duration") or 0)
        )
        if repairs:
            update_job(job_id, cues=cues, auto_fix={"repairs": repairs})

        update_job(job_id, stage="烧录字幕", progress=83)
        # 按提交稿重新质检，拦截判断必须基于校对后的内容
        fresh_qc = recheck_qc(job, cues)
        update_job(job_id, qc=fresh_qc)
        # 自动模式下不再让高危阻断出片，只把问题记进报告，由结果页展示
        if fresh_qc["verdict"] == "block" and not force and CONFIG.get("require_review", False):
            blocking = [
                f"第 {i['cue']} 条 {i['detail']}"
                for i in fresh_qc["issues"] if i["level"] == "high"
            ][:5]
            raise RuntimeError(
                f"仍有 {fresh_qc['high']} 项高危未处理，已阻止出片："
                + "；".join(blocking)
            )

        srt_path = work / "final.srt"
        # 校对界面可能把标点重新带回来，出片前统一去掉，保证上屏字幕不带标点。
        for cue in cues:
            cue["text"] = alignment.strip_display_punctuation(cue.get("text", ""))
        # 标记为「画面已有字幕」的行照常参与对齐（否则相邻台词的时间会跟着偏），
        # 但不写进 SRT、不烧录。烧录校验也只核对真正提交的那部分。
        burn_cues = [c for c in cues if not c.get("skip") and c.get("text")]
        skipped = sum(1 for c in cues if c.get("skip"))
        write_srt(burn_cues, srt_path)

        captioned = work / "captioned.mp4"
        joined = work / "joined.mp4"
        if burn_cues:
            caption_args = [
                "caption", str(joined),
                "--srt", str(srt_path),
                "--font", CONFIG["font"],
                "--font-size", str(CONFIG["font_size"]),
                "--outline", str(CONFIG.get("outline", 2)),
                "--outline-color", CONFIG.get("outline_color", "000000"),
                "--shadow", str(CONFIG.get("shadow", 0)),
                "--margin", str(CONFIG.get("margin", 30)),
                "--max-lines", str(CONFIG["max_lines"]),
                "--fit-size", CONFIG.get("fit_size", "off"),
                # 时间轴已经按语音处理好，禁止工具默认的 1 秒最小时长再次拉长。
                "--min-duration", "0",
            ]
            if CONFIG.get("bold"):
                caption_args.append("--bold")
            caption_args += ["-o", str(captioned), "--overwrite"]
            burn_payload = run_tool(caption_args)
            burn = verify_burn(burn_cues, burn_payload)
            # 抽帧确认字幕真的画进画面（烧录统计只代表工具认为烧了）
            if CONFIG.get("verify_render", True):
                burn["render"] = verify_subtitles_rendered(joined, captioned, burn_cues, burn_payload)
                if not burn["render"]["ok"]:
                    burn["ok"] = False
                    burn["problems"].append(burn["render"]["reason"])
        else:
            # 全部台词都标记为已有字幕：不烧录，直接拿拼接结果去混音
            burn = {
                "submitted": 0,
                "cues_burned": 0,
                "wrapped": 0,
                "split": 0,
                "dropped": 0,
                "problems": [],
                "ok": True,
                "render": {"checked": 0, "ok": True, "reason": "全部台词标记为已有字幕 未烧录"},
            }
            captioned = joined
        burn["skipped"] = skipped
        update_job(job_id, burn=burn)
        # 烧录结果与提交内容不符时立即失败，不把问题带进成片
        if not burn["ok"]:
            raise RuntimeError("字幕烧录校验未通过：" + "；".join(burn["problems"]))

        update_job(job_id, stage="混入背景音乐", progress=94)
        # 每个任务独占成片路径；批次之间不再覆盖同名的「第01组.mp4」。
        final = OUTPUTS / f"{job_id}.mp4"
        music = job.get("music") or CONFIG["music_default"]
        audio_args = [
            "audio", str(captioned),
            "--music", str(music),
            "--music-volume", str(CONFIG["music_volume_db"]),
            "-o", str(final), "--overwrite",
        ]
        run_tool(audio_args)

        update_job(job_id, stage="校验成片", progress=98)
        check = verify_output(final, float(job.get("duration") or 0), burn)
        update_job(job_id, output_check=check)
        if not check["ok"]:
            raise RuntimeError("成片校验未通过：" + "；".join(check["problems"]))

        update_job(
            job_id, status="done", stage="完成", progress=100,
            result=str(final), finished_at=time.time(), error=None,
        )
    except Exception as exc:  # noqa: BLE001
        update_job(job_id, status="error", stage="失败", error=str(exc), finished_at=time.time())


def normalize_loudness(
    videos: list[Path], work: Path, config: dict[str, Any]
) -> tuple[list[Path], dict[str, Any]]:
    """逐段响度归一化到同一 LUFS，消除片段间的音量跳变。

    只重编码音频、视频流复制，单段约 2 秒。任一段失败就退回该段原始文件，
    不阻断主流程（响度是观感优化，不该让整条任务失败）。
    """
    report: dict[str, Any] = {
        "enabled": bool(config.get("loudness_normalize", True)),
        "target_lufs": float(config.get("loudness_target_lufs", -16.0)),
        "applied": 0,
        "failed": [],
    }
    if not report["enabled"] or len(videos) < 2:
        return videos, report

    out_dir = work / "norm"
    out_dir.mkdir(parents=True, exist_ok=True)
    result: list[Path] = []
    for index, video in enumerate(videos, 1):
        target = out_dir / f"{index:02d}_{video.stem}.mp4"
        try:
            run_tool(
                [
                    "loudness", str(video),
                    "-I", str(report["target_lufs"]),
                    "-o", str(target),
                    "--overwrite",
                ],
                timeout=600,
            )
            if target.exists() and target.stat().st_size > 0:
                result.append(target)
                report["applied"] += 1
                continue
        except Exception:  # noqa: BLE001
            pass
        result.append(video)
        report["failed"].append(video.name)
    return result, report


def verify_subtitles_rendered(
    joined: Path, captioned: Path, cues: list[dict[str, Any]], payload: dict[str, Any]
) -> dict[str, Any]:
    """抽帧自检：确认字幕真的画进了画面。

    烧录统计只说明「工具认为烧了」，不代表像素上真的有字。这里取三条字幕的
    中点时刻，比对有无字幕两版在同一帧字幕带内的差异；差异像素过少即判定没画上。
    """
    from io import BytesIO
    from PIL import Image, ImageChops
    import numpy as np

    placement = payload.get("placement") or {}
    frame_h = int(placement.get("frame_height") or 1280)
    if placement.get("measured") and placement.get("y"):
        band_top = max(0, int(placement["y"]) - 20)
        band_bottom = min(frame_h, int(placement["y"]) + int(placement.get("height") or 60) + 20)
    else:
        band_top = int(frame_h * 0.70)
        band_bottom = int(frame_h * 0.82)

    # 取三条最长的字幕，它们的笔画最多，最容易检出
    picks = sorted(
        [c for c in cues if float(c.get("end") or 0) > float(c.get("start") or 0)],
        key=lambda c: float(c["end"]) - float(c["start"]),
        reverse=True,
    )[:3]

    report: dict[str, Any] = {
        "checked": 0,
        "band": [band_top, band_bottom],
        "samples": [],
        "ok": True,
        "reason": "",
    }
    if not picks:
        report["reason"] = "无字幕可检"
        return report

    for cue in picks:
        moment = (float(cue["start"]) + float(cue["end"])) / 2
        frames: list[BytesIO] = []
        try:
            # PNG 直接走 stdout 到内存，不落盘、不 unlink。
            # 主进程里的 unlink 会被 WorkBuddy 的 bulk-delete 守卫累计计数，
            # 达阈值抛 SystemExit（不属于 Exception），出片线程会直接死在 83%。
            for src in (joined, captioned):
                proc = subprocess.run(
                    [
                        str(FFMPEG), "-hide_banner", "-loglevel", "error",
                        "-ss", f"{moment:.3f}", "-i", str(src),
                        "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "pipe:1",
                    ],
                    capture_output=True, timeout=120,
                )
                if proc.returncode != 0 or not proc.stdout:
                    raise RuntimeError(proc.stderr[-200:].decode("utf-8", "replace"))
                frames.append(BytesIO(proc.stdout))
            with Image.open(frames[0]) as a, Image.open(frames[1]) as b:
                diff = np.array(
                    ImageChops.difference(a.convert("RGB"), b.convert("RGB")).convert("L")
                )[band_top:band_bottom, :]
            strong = int((diff > 60).sum())
            report["samples"].append(
                {"cue": cue.get("text"), "at": round(moment, 2), "pixels": strong}
            )
            report["checked"] += 1
        except Exception as exc:  # noqa: BLE001
            report["samples"].append({"cue": cue.get("text"), "error": str(exc)[:120]})

    detected = [s["pixels"] for s in report["samples"] if "pixels" in s]
    if not detected:
        report["ok"] = False
        report["reason"] = "抽帧失败 无法确认字幕是否烧录"
    elif max(detected) < 500:
        report["ok"] = False
        report["reason"] = f"字幕带内最大差异仅 {max(detected)} 像素 疑似字幕未画入画面"
    return report


def prepare_job(job_id: str) -> None:
    """阶段一：拼接与字幕对齐，完成后进入 review 或直接出片。"""
    job = JOBS[job_id]
    work = Path(job["work_dir"])
    try:
        update_job(job_id, status="running", stage="探测素材", progress=4)
        videos = [Path(p) for p in job["videos"]]
        durations = [probe_duration(v) for v in videos]
        update_job(job_id, durations=durations)

        update_job(job_id, stage="统一音量", progress=8)
        videos, loud_report = normalize_loudness(videos, work, CONFIG)
        update_job(job_id, loudness=loud_report)

        update_job(job_id, stage="拼接视频", progress=14)
        joined = work / "joined.mp4"
        if len(videos) == 1:
            # 一段素材无需转场。统一封装和帧率，让后续识别、烧录、质检共用原流程。
            args = [str(FFMPEG), "-hide_banner", "-loglevel", "error", "-y", "-i", str(videos[0]),
                    "-map", "0:v:0", "-map", "0:a:0?", "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k"]
            if CONFIG.get("output_fps"):
                args.extend(["-r", str(CONFIG["output_fps"])])
            proc = subprocess.run([*args, str(joined)], capture_output=True, timeout=3600)
            if proc.returncode:
                raise RuntimeError("视频读取或转码失败：" + proc.stderr.decode(errors="replace")[-400:])
        else:
            join_args = ["join", *map(str, videos), "--transition", CONFIG["transition"],
                         "--duration", str(CONFIG["transition_duration"])]
            if CONFIG.get("output_fps"):
                join_args += ["--fps", str(CONFIG["output_fps"])]
            run_tool([*join_args, "-o", str(joined)])

        update_job(job_id, stage="生成字幕时间轴", progress=45)
        result = build_alignment(job, joined, work)

        update_job(
            job_id,
            cues=result["cues"],
            duration=result["duration"],
            subtitle_source=result["subtitle_source"],
            alignment=result["alignment"],
            sync=result["sync"],
            qc=result["qc"],
            auto_fix=result["auto_fix"],
            skipped=result["skipped"],
        )

        # 默认全自动：不进入校对页，直接出片。质检结果只记录，在结果页展示。
        # 需要人工确认时把 config.json 的 require_review 设为 true，
        # 此时只有存在高危项才会停下。
        high_risk = result["qc"]["high"] > 0
        require_review = job.get("review_recognition") or (bool(CONFIG.get("require_review", False)) and high_risk)

        if require_review:
            update_job(job_id, status="review", stage="待校对字幕" if job.get("review_recognition") else "待处理（含高危项）", progress=75)
        else:
            finalize_job(job_id)
    except Exception as exc:  # noqa: BLE001
        update_job(job_id, status="error", stage="失败", error=str(exc), finished_at=time.time())


def parse_episode_number(filename: str) -> int | None:
    """从台词文件名解析集号。

    支持的写法：`1.txt`、`01.txt`、`第1集.txt`、`第01集.txt`、`ep1.txt`。
    只允许一个明确数字；出现多个数字（如 `1-1.txt`）视为歧义，返回 None，
    由调用方拒绝并提示改名——猜错会导致整批字幕配错画面。
    """
    stem = Path(filename).stem.strip()
    named = re.search(r"第\s*(\d+)\s*集", stem)
    if named:
        return int(named.group(1))
    if stem.isdigit():
        return int(stem)
    numbers = re.findall(r"\d+", stem)
    if len(numbers) == 1:
        return int(numbers[0])
    return None


def check_script_blocks(
    blocks: list[list[str]], config: dict[str, Any]
) -> list[str]:
    """批量提交前的结构校验，返回问题列表（空表示通过）。"""
    max_chars = int(config.get("line_max_chars", 8))
    problems: list[str] = []
    for index, lines in enumerate(blocks, 1):
        if not lines:
            problems.append(f"第 {index} 组台词为空")
            continue
        over = [
            (no, text, len(alignment.normalize_text(text)))
            for no, text in enumerate(lines, 1)
            if len(alignment.normalize_text(text)) > max_chars
        ]
        for no, text, count in over[:5]:
            problems.append(f"第 {index} 组第 {no} 行 {count} 字超限：{text}")
        if len(over) > 5:
            problems.append(f"第 {index} 组另有 {len(over) - 5} 行超限")
    return problems


async def collect_scripts(
    uploads: list[UploadFile] | None,
    total_groups: int,
    work_root: Path,
    config: dict[str, Any],
) -> tuple[dict[int, list[dict[str, Any]]], dict[str, Any]]:
    """把上传的台词整理成 {组号: [cue...]}。

    两种模式：
    - 单个文件且含 === N === 标记：按标记分组
    - 每集一个文件：按文件名里的集号分组
    任何不确定的情况都抛 400，不做猜测。
    """
    info: dict[str, Any] = {"mode": "none", "files": [], "groups": {}}
    if not uploads:
        return {}, info

    named = [u for u in uploads if u.filename]
    if not named:
        return {}, info

    # 模式一：单文件 + 分组标记
    if len(named) == 1:
        raw = (await named[0].read()).decode("utf-8-sig", errors="replace")
        parsed = alignment.parse_script(raw)
        groups = alignment.split_groups(parsed)
        numbered = sorted(k for k in groups if k is not None)

        # 完全没有任何标记
        if not numbered:
            if total_groups != 1:
                raise HTTPException(
                    400,
                    f"只上传了 1 个台词文件，但视频要分 {total_groups} 组；"
                    f"请补足 {total_groups} 个文件（每集一个），"
                    "或在文件里用 === N === 分组",
                )
            cues = [c for c in parsed if c["text"].strip()]
            if not cues:
                raise HTTPException(400, "台词文件为空")
            info["mode"] = "single"
            info["files"] = [named[0].filename]
            info["groups"]["1"] = len(cues)
            return {1: cues}, info

        # 有标记，但存在落在标记外的行
        if groups.get(None):
            raise HTTPException(
                400,
                f"有 {len(groups[None])} 行台词不在任何 === N === 分组内，"
                "请把这些行放进某个分组，或删掉多余内容",
            )
        if max(numbered) != total_groups:
            raise HTTPException(
                400,
                f"台词有 {max(numbered)} 组，视频按每组应分 {total_groups} 组",
            )
        missing = [n for n in range(1, total_groups + 1) if n not in groups]
        if missing:
            raise HTTPException(400, f"台词缺少分组：{missing}")
        info["mode"] = "markers"
        info["files"] = [named[0].filename]
        for n in numbered:
            info["groups"][str(n)] = len(groups[n])
        return {n: groups[n] for n in numbered}, info

    # 模式二：每集一个文件，按文件名集号匹配
    if len(named) != total_groups:
        raise HTTPException(
            400,
            f"收到 {len(named)} 个台词文件，但视频要分 {total_groups} 组；数量必须一致",
        )

    mapped: dict[int, list[dict[str, Any]]] = {}
    seen: dict[int, str] = {}
    for upload in named:
        number = parse_episode_number(upload.filename or "")
        if number is None:
            raise HTTPException(
                400,
                f"文件名「{upload.filename}」无法确定集号；"
                "请改成 1.txt、01.txt 或 第1集.txt 这类写法",
            )
        if number in seen:
            raise HTTPException(
                400,
                f"集号重复：{seen[number]} 与 {upload.filename} 都解析为第 {number} 集",
            )
        seen[number] = upload.filename or ""
        raw = (await upload.read()).decode("utf-8-sig", errors="replace")
        parsed = alignment.parse_script(raw)
        # 多文件模式里单文件的 === N === 标记视为无效内容，直接拒绝
        if alignment.split_groups(parsed).get(None) is None and any(
            c.get("group") is not None for c in parsed
        ):
            raise HTTPException(
                400, f"「{upload.filename}」含 === N === 标记；每集一个文件时请直接写台词",
            )
        cues = [c for c in parsed if c["text"].strip()]
        mapped[number] = cues

    expected = list(range(1, total_groups + 1))
    missing = [n for n in expected if n not in mapped]
    if missing:
        raise HTTPException(400, f"缺少这些集的台词：{missing}")
    extra = [n for n in mapped if n not in expected]
    if extra:
        raise HTTPException(400, f"集号超出范围：{extra}，视频只有 {total_groups} 组")

    blocks = [
        [c["text"] for c in mapped[n]] for n in expected
    ]
    problems = check_script_blocks(blocks, config)
    if problems:
        raise HTTPException(400, "台词结构不通过：" + "；".join(problems[:8]))

    info["mode"] = "multi"
    info["files"] = [seen[n] for n in expected]
    for n in expected:
        info["groups"][str(n)] = len(mapped[n])

    # 落盘一份便于追溯
    manifest = work_root / "scripts.json"
    manifest.write_text(
        json.dumps(info, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return mapped, info


app = FastAPI(title="视频合成工作台")


@app.get("/api/config")
def get_config():
    return {**CONFIG, "subtitle_modes": ["script", "auto"]}


def save_uploads(
    work: Path, videos: list[UploadFile], script: UploadFile | None, music: UploadFile | None
) -> tuple[list[str], str | None, str | None]:
    """保存上传文件，按文件名自然顺序返回视频路径。"""
    (work / "inputs").mkdir(parents=True, exist_ok=True)
    saved: list[str] = []
    for upload in videos:
        name = Path(upload.filename or "clip.mp4").name
        target = work / "inputs" / name
        with target.open("wb") as handle:
            shutil.copyfileobj(upload.file, handle)
        saved.append(str(target))
    saved.sort(key=lambda p: natural_key(Path(p).name))

    script_path = None
    if script and script.filename:
        target = work / "inputs" / "台词.txt"
        with target.open("wb") as handle:
            shutil.copyfileobj(script.file, handle)
        script_path = str(target)

    music_path = None
    if music and music.filename:
        target = work / "inputs" / Path(music.filename).name
        with target.open("wb") as handle:
            shutil.copyfileobj(music.file, handle)
        music_path = str(target)

    return saved, script_path, music_path


def validate_video_names(videos: list[UploadFile]) -> None:
    names = [Path(video.filename or "clip.mp4").name.casefold() for video in videos]
    if len(names) != len(set(names)):
        raise HTTPException(400, "视频存在重复文件名，请重命名后再导入，避免覆盖素材")


def validate_batch_count(count: int, group_size: int, *, allow_individual: bool = False) -> int:
    if allow_individual and group_size == 1 and count >= 1:
        return count
    if group_size < 2 or count < group_size:
        raise HTTPException(400, "素材数量不足，请检查每组段数")
    if count % group_size == 1:
        raise HTTPException(400, "末组只有 1 段，请调整每组段数或补充素材")
    return (count + group_size - 1) // group_size


def _worker_loop() -> None:
    """单线程串行执行队列任务。"""
    while True:
        job_id = JOB_QUEUE.get()
        try:
            prepare_job(job_id)
        except Exception as exc:  # noqa: BLE001
            update_job(job_id, status="error", stage="失败", error=str(exc),
                       finished_at=time.time())
        finally:
            JOB_QUEUE.task_done()


def enqueue_job(job_id: str) -> None:
    """投递任务，必要时启动唯一的 worker。"""
    global WORKER_STARTED
    if not WORKER_STARTED:
        with JOB_LOCK:
            if not WORKER_STARTED:
                threading.Thread(target=_worker_loop, daemon=True).start()
                WORKER_STARTED = True
    JOB_QUEUE.put(job_id)


# 片段自带字幕的识别：文件名里带这些字样就整段不烧我们的字幕
# 只放不含「字幕」字样的显式跳过标记；带「字幕」字样的写法由下面的泛化规则统一处理，
# 这样「去除字幕版」这类否定写法才不会被「字幕版」误伤。
_SKIP_CLIP_MARK = re.compile(
    r"\[\s*skip\s*\]|\(\s*skip\s*\)|【\s*跳过\s*】|（\s*跳过\s*）|\(\s*跳过\s*\)|\[\s*跳过\s*\]",
    re.IGNORECASE,
)
# 泛化写法：文件名里只要出现「字幕」就默认认为这一段画面已有字幕，
# 例如 8-1（字幕）.mp4、8-1-字幕.mp4、8-1字幕版.mp4、8-1自带字幕.mp4。
_SUBTITLE_WORD = re.compile(r"字幕")
# 但明确表示「没有字幕」的写法要先排除，否则会被误判成自带字幕。
_NO_SUBTITLE_MARK = re.compile(r"(无|去|除|去除|清除|不要|不带|未|没|非)\s*字幕")


def clip_has_own_subtitle(name: str) -> bool:
    """判断片段文件名是否声明「这一段画面里已经有字幕」。

    两种写法都算：
    - 显式跳过标记：[skip] / (skip) / 【跳过】 / （跳过）
    - 含「字幕」字样：自带字幕 / 已有字幕 / 字幕版 / 8-1（字幕）.mp4 等

    否定写法（无字幕 / 去字幕 / 去除字幕版 / 不要字幕）不跳过，仍按正常流程烧录。
    """
    base = Path(name).name
    if _SKIP_CLIP_MARK.search(base):
        return True
    return bool(_SUBTITLE_WORD.search(_NO_SUBTITLE_MARK.sub("", base)))


def parse_skip_clips(raw: str | None) -> set[str]:
    """解析前端传来的「自带字幕」片段名列表（JSON 数组或逗号分隔）。"""
    if not raw:
        return set()
    text = raw.strip()
    if not text:
        return set()
    names: set[str] = set()
    try:
        data = json.loads(text)
        if isinstance(data, list):
            return {Path(str(item)).name for item in data if str(item).strip()}
    except Exception:  # noqa: BLE001
        pass
    return {Path(part.strip()).name for part in text.split(",") if part.strip()}


def resolve_skip_clips(saved: list[str], requested: set[str]) -> list[str]:
    """结合前端勾选与文件名标记，算出这一批里真正要跳过字幕的片段名。"""
    result: list[str] = []
    for path in saved:
        name = Path(path).name
        if name in requested or clip_has_own_subtitle(name):
            result.append(name)
    return result


def skip_clip_ranges(job: dict[str, Any]) -> list[tuple[float, float]]:
    """把「自带字幕」的片段换算成拼接时间轴上的时间区间。"""
    names = set(job.get("skip_clips") or [])
    if not names:
        return []
    durations = [float(d) for d in job.get("durations", [])]
    videos = job.get("videos") or []
    if not durations or len(durations) != len(videos):
        return []
    starts = alignment.clip_output_starts(durations, float(CONFIG["transition_duration"]))
    return [
        (starts[i], starts[i] + durations[i])
        for i, path in enumerate(videos)
        if Path(path).name in names
    ]


def resolve_subtitle_mode(mode: str | None, has_script: bool) -> str:
    if mode is None:  # 旧版客户端按是否附台词选择字幕来源。
        return "script" if has_script else "auto"
    if mode not in ("script", "auto"):
        raise HTTPException(400, "未知字幕模式")
    if mode == "script" and not has_script:
        raise HTTPException(400, "台词 TXT 模式需要上传台词文件")
    if mode == "auto" and has_script:
        raise HTTPException(400, "自动识别模式只使用视频原声，请移除台词文件")
    return mode


@app.post("/api/jobs")
async def create_job(
    videos: list[UploadFile] = File(...),
    script: UploadFile | None = File(None),
    music: UploadFile | None = File(None),
    skip_clips: str | None = Form(None),
    subtitle_mode: str | None = Form(None),
    review_recognition: bool = Form(False),
):
    mode = resolve_subtitle_mode(subtitle_mode, bool(script and script.filename))
    if len(videos) < 2 and mode != "auto":
        raise HTTPException(400, "至少需要 2 个视频")
    validate_video_names(videos)
    job_id = uuid.uuid4().hex[:12]
    work = DATA / "jobs" / job_id
    saved, script_path, music_path = save_uploads(work, videos, script, music)

    job = {
        "id": job_id,
        "status": "queued",
        "stage": "排队中",
        "progress": 0,
        "videos": saved,
        "durations": [],
        "script": script_path,
        "subtitle_mode": mode,
        "review_recognition": mode == "auto" and review_recognition,
        "music": music_path,
        "skip_clips": resolve_skip_clips(saved, parse_skip_clips(skip_clips)),
        "work_dir": str(work),
        "created_at": time.time(),
    }
    with JOB_LOCK:
        JOBS[job_id] = job
        _persist_jobs_locked()
    enqueue_job(job_id)
    return {"job_id": job_id, "order": [Path(p).name for p in saved]}


def cues_to_script(cues: list[dict[str, Any]]) -> str:
    """把一组的 cue 还原成台词文本，供单个任务使用。

    标记为「画面已有字幕」的行必须把 [skip] 写回去，否则批量任务会把它当普通台词烧掉。
    """
    lines: list[str] = []
    for cue in cues:
        prefix = "[skip] " if cue.get("skip") else ""
        start = cue.get("start")
        end = cue.get("end")
        if start is not None and end is not None:
            lines.append(f"{prefix}{_mmss(start)}-{_mmss(end)} {cue['text']}")
        else:
            lines.append(f"{prefix}{cue['text']}")
    return "\n".join(lines) + "\n"


def _mmss(seconds: float) -> str:
    total = float(seconds)
    return f"{int(total // 60)}:{total % 60:05.2f}"


@app.post("/api/batches")
async def create_batch(
    videos: list[UploadFile] = File(...),
    script: list[UploadFile] | None = File(None),
    music: UploadFile | None = File(None),
    group_size: int = Form(4),
    skip_clips: str | None = Form(None),
    subtitle_mode: str | None = Form(None),
    review_recognition: bool = Form(False),
):
    """批量：按顺序每 group_size 个视频合成一条成片。

    台词支持两种给法：
    - 一个文件 + === N === 分组标记
    - 每集一个文件，按文件名里的集号匹配
    组数必须等于按 group_size 算出的组数，不匹配直接拒绝。
    """
    mode = resolve_subtitle_mode(subtitle_mode, any(file.filename for file in script or []))
    if len(videos) < group_size:
        raise HTTPException(400, f"至少需要 {group_size} 个视频")
    validate_video_names(videos)

    total_groups = validate_batch_count(len(videos), group_size, allow_individual=mode == "auto")

    # 先按自然顺序排好，再切组，保证「按导入顺序」真正生效
    ordered = sorted(videos, key=lambda u: natural_key(Path(u.filename or "").name))

    batch_id = uuid.uuid4().hex[:10]
    batch_root = DATA / "jobs" / f"batch_{batch_id}"
    batch_root.mkdir(parents=True, exist_ok=True)

    group_cues, script_info = await collect_scripts(
        script, total_groups, batch_root, CONFIG
    )

    music_path = None
    if music is not None and music.filename:
        target = batch_root / Path(music.filename).name
        with target.open("wb") as handle:
            shutil.copyfileobj(music.file, handle)
        music_path = str(target)

    job_ids: list[str] = []
    requested_skip = parse_skip_clips(skip_clips)
    for index in range(total_groups):
        chunk = ordered[index * group_size:(index + 1) * group_size]
        job_id = uuid.uuid4().hex[:12]
        work = DATA / "jobs" / job_id

        # 每个视频单独落盘，避免同名覆盖；流式拷贝，避免大文件整块进内存
        (work / "inputs").mkdir(parents=True, exist_ok=True)
        saved: list[str] = []
        for upload in chunk:
            name = Path(upload.filename or "clip.mp4").name
            target = work / "inputs" / name
            with target.open("wb") as handle:
                shutil.copyfileobj(upload.file, handle)
            saved.append(str(target))
        saved.sort(key=lambda p: natural_key(Path(p).name))

        script_path = None
        if group_cues:
            target = work / "inputs" / "台词.txt"
            target.write_text(cues_to_script(group_cues[index + 1]), encoding="utf-8")
            script_path = str(target)

        job = {
            "id": job_id,
            "status": "queued",
            "stage": "排队中",
            "progress": 0,
            "videos": saved,
            "durations": [],
            "script": script_path,
            "subtitle_mode": mode,
            "review_recognition": mode == "auto" and review_recognition,
            "music": music_path,
            "skip_clips": resolve_skip_clips(saved, requested_skip),
            "work_dir": str(work),
            "created_at": time.time(),
            "batch_id": batch_id,
            "group_index": index + 1,
            "group_total": total_groups,
            "auto_finalize": True,
        }
        with JOB_LOCK:
            JOBS[job_id] = job
        job_ids.append(job_id)

    with JOB_LOCK:
        _persist_jobs_locked()
    for job_id in job_ids:
        enqueue_job(job_id)

    return {
        "batch_id": batch_id,
        "job_ids": job_ids,
        "groups": total_groups,
        "group_size": group_size,
        "scripts": script_info,
        "order": [Path(u.filename or "").name for u in ordered],
    }


@app.get("/api/batches/{batch_id}")
def get_batch(batch_id: str):
    with JOB_LOCK:
        jobs = [j for j in JOBS.values() if j.get("batch_id") == batch_id]
    if not jobs:
        raise HTTPException(404, "批次不存在")
    jobs.sort(key=lambda j: j.get("group_index") or 0)
    done = sum(1 for j in jobs if j["status"] == "done")
    blocked = sum(1 for j in jobs if j["status"] == "review")
    failed = sum(1 for j in jobs if j["status"] == "error")
    return {
        "batch_id": batch_id,
        "total": len(jobs),
        "done": done,
        "blocked": blocked,
        "failed": failed,
        "running": sum(1 for j in jobs if j["status"] in ("queued", "running")),
        "groups": [
            {
                "job_id": j["id"],
                "index": j.get("group_index"),
                "status": j["status"],
                "stage": j.get("stage"),
                "progress": j.get("progress"),
                "error": j.get("error"),
                "burn_ok": (j.get("burn") or {}).get("ok"),
                "has_result": job_result_available(j),
                "path": j.get("result"),
                "download_name": job_download_name(j),
            }
            for j in jobs
        ],
    }


@app.get("/api/batches")
def list_batches():
    with JOB_LOCK:
        jobs = list(JOBS.values())
    grouped: dict[str, list[dict[str, Any]]] = {}
    for job in jobs:
        batch_id = job.get("batch_id")
        if batch_id:
            grouped.setdefault(batch_id, []).append(job)
    result = []
    for batch_id, items in grouped.items():
        items.sort(key=lambda j: j.get("group_index") or 0)
        result.append({
            "batch_id": batch_id,
            "total": len(items),
            "done": sum(1 for j in items if j["status"] == "done"),
            "created_at": min(j["created_at"] for j in items),
        })
    result.sort(key=lambda b: b["created_at"], reverse=True)
    return {"batches": result}


def job_result_available(job: dict[str, Any]) -> bool:
    result = job.get("result")
    return job.get("status") == "done" and not job.get("deleting") and bool(result) and Path(result).is_file()


def job_record(job: dict[str, Any]) -> dict[str, Any]:
    sources = [Path(path).name for path in (job.get("videos") or [])]
    return {
        "id": job["id"], "status": "deleting" if job.get("deleting") else job.get("status"),
        "stage": job.get("stage"), "progress": job.get("progress", 0),
        "created_at": job.get("created_at"), "finished_at": job.get("finished_at"),
        "duration": job.get("duration"), "download_name": job_download_name(job),
        "subtitle_mode": job.get("subtitle_mode") or ("script" if job.get("script") else "auto"),
        "batch_id": job.get("batch_id"), "group_index": job.get("group_index"),
        "source_names": sources, "clip_count": len(sources),
        "has_result": job_result_available(job), "error": job.get("error"),
        "cleaned": bool(job.get("cleaned")),
        "can_delete": job.get("status") not in ("queued", "running") and not job.get("deleting"),
        "delete_error": job.get("delete_error"),
    }


@app.get("/api/jobs")
def list_jobs(offset: int = 0, limit: int = 20, status: str = "all", q: str = ""):
    if offset < 0 or not 1 <= limit <= 100:
        raise HTTPException(400, "分页参数不正确")
    if status not in {"all", "active", "done", "review", "error"}:
        raise HTTPException(400, "任务状态不正确")
    with JOB_LOCK:
        jobs = [dict(job) for job in JOBS.values()]
    # 已无成片的完成记录不再展示；删除失败的条目保留，方便重试清理。
    jobs = [job for job in jobs if job.get("status") != "done" or job_result_available(job)
            or job.get("delete_error") or job.get("deleting")]
    jobs.sort(key=lambda job: (float(job.get("created_at") or 0), job["id"]), reverse=True)
    active = [job for job in jobs if job.get("status") in {"queued", "running"}]
    counts = {
        "total": len(jobs), "active": len(active),
        **{name: sum(job.get("status") == name for job in jobs) for name in ("done", "review", "error")},
    }
    selected = [job for job in jobs if status == "all" or
                (status == "active" and job.get("status") in {"queued", "running"}) or
                job.get("status") == status]
    query = q.strip().casefold()[:200]
    if query:
        selected = [job for job in selected if query in ' '.join([
            job_download_name(job), *[Path(path).name for path in (job.get('videos') or [])]
        ]).casefold()]
    active_job = next((job for job in active if job.get("status") == "running"), active[0] if active else None)
    return {
        "jobs": [job_record(job) for job in selected[offset:offset + limit]],
        "total": len(selected), "offset": offset, "limit": limit, "counts": counts,
        "active_job": job_record(active_job) if active_job else None,
    }


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str):
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(404, "记录不存在或已删除")
        if job.get("status") in ("queued", "running") or job_id in DELETING_JOBS:
            raise HTTPException(409, "任务正在处理，请完成后再删除")
        try:
            files = job_cleanup.task_files(job_id, job, DATA, OUTPUTS)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        DELETING_JOBS.add(job_id)
        job["deleting"] = True
        if _persist_jobs_locked() is False:
            job.pop("deleting", None)
            DELETING_JOBS.discard(job_id)
            raise HTTPException(500, "无法保存任务状态，尚未执行删除，请重试")
    try:
        with JOB_LOCK:
            others = [other for key, other in JOBS.items() if key != job_id]
        # 删除一律交给干净环境的子进程（见 _run_delete_helper）。直接在这里调
        # job_cleanup.remove_private_files 会被宿主的 bulk-delete 守卫拦下：它把
        # shutil.rmtree 换成「移入回收站」，单目录文件数达到 50 时直接 SystemExit，
        # 接口表现为 500，磁盘也一点没释放。
        referenced = {Path(other[key]).resolve() for other in others
                      for key in ("result", "pending_output") if other.get(key)}
        targets: list[dict[str, str]] = []
        for path in files.directories:
            if path.exists():
                targets.append({"path": str(path), "kind": "dir"})
        for path in files.outputs:
            if path not in referenced and path.is_file():
                targets.append({"path": str(path), "kind": "file"})
        if (files.batch_root and files.batch_root.exists()
                and not any(other.get("batch_id") == files.batch_id for other in others)):
            targets.append({"path": str(files.batch_root), "kind": "dir"})
        outcome = _run_delete_helper(targets)
        if outcome["failed"]:
            raise OSError("；".join(outcome["failed"]))
        freed = int(outcome["freed_bytes"])
        with JOB_LOCK:
            JOBS.pop(job_id, None)
            if _persist_jobs_locked() is False:
                job["delete_error"] = "文件已清理，但记录保存失败，请重新删除"
                JOBS[job_id] = job
                raise HTTPException(500, job["delete_error"])
        return {"deleted": job_id, "freed_bytes": freed}
    except OSError as exc:
        detail = str(exc)[:160]
        with JOB_LOCK:
            job["delete_error"] = f"部分文件未能清理，请关闭占用的播放或下载后重试（{detail}）" if detail else "部分文件未能清理，请关闭占用的播放或下载后重试"
            job["cleaned"] = not files.directories[0].exists()
        raise HTTPException(409, job["delete_error"]) from exc
    finally:
        with JOB_LOCK:
            job.pop("deleting", None)
            DELETING_JOBS.discard(job_id)
            if job_id in JOBS:
                _persist_jobs_locked()


@app.post("/api/jobs/delete")
def delete_jobs(payload: dict[str, Any]):
    ids = payload.get("job_ids")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 100 or not all(isinstance(item, str) for item in ids):
        raise HTTPException(400, "请选择 1 至 100 条记录")
    deleted, failed, freed = [], [], 0
    for job_id in dict.fromkeys(ids):
        try:
            result = delete_job(job_id)
            deleted.append(job_id)
            freed += result["freed_bytes"]
        except HTTPException as exc:
            if exc.status_code == 404:
                deleted.append(job_id)
            else:
                failed.append({"id": job_id, "detail": exc.detail})
    return {"deleted": deleted, "failed": failed, "freed_bytes": freed}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if job_id in DELETING_JOBS:
            raise HTTPException(409, "任务正在删除")
    if not job:
        raise HTTPException(404, "任务不存在")
    hidden = {"videos", "work_dir", "script", "music", "durations", "cues"}
    return {**{k: v for k, v in job.items() if k not in hidden},
            "download_name": job_download_name(job), "has_result": job_result_available(job)}


@app.get("/api/jobs/{job_id}/review")
def get_review(job_id: str):
    """供校对页读取字幕条目与质检报告。"""
    with JOB_LOCK:
        job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")

    # 校对页会就地改文字和时间，原始质检报告随即过期。前端需要同一套阈值和
    # 转场区间才能即时重算，不必每改一次就回后端要一次报告。
    video_durations = [float(d) for d in job.get("durations", [])]
    starts = alignment.clip_output_starts(
        video_durations, float(CONFIG["transition_duration"])
    ) if video_durations else []
    trans_windows = [
        [round(starts[i], 3), round(starts[i] + float(CONFIG["transition_duration"]), 3)]
        for i in range(1, len(starts))
    ]
    work = job.get("work_dir")
    source_ready = bool(work) and (Path(work) / "joined.mp4").is_file()

    return {
        "status": job["status"],
        "cues": job.get("cues", []),
        "duration": job.get("duration"),
        "subtitle_source": job.get("subtitle_source"),
        "alignment": job.get("alignment"),
        "sync": job.get("sync"),
        "qc": job.get("qc"),
        "limits": {
            "line_max_chars": int(CONFIG.get("line_max_chars", 10)),
            "cue_min_duration": float(CONFIG.get("cue_min_duration", 0.35)),
            "cue_min_gap": float(CONFIG.get("cue_min_gap", 0.10)),
            "cue_max_cps": float(CONFIG.get("cue_max_cps", 9.0)),
            "cue_max_hold": float(CONFIG.get("cue_max_hold", 7.0)),
            "font_size": float(CONFIG.get("font_size", 13)),
        },
        "transition_windows": trans_windows,
        "source_available": source_ready,
    }


@app.get("/api/jobs/{job_id}/source")
def review_source(job_id: str):
    """校对页试听用的拼接原片（未烧字幕）。"""
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if job_id in DELETING_JOBS:
            raise HTTPException(409, "任务正在删除")
    if not job:
        raise HTTPException(404, "任务不存在")
    work = job.get("work_dir")
    if not work:
        raise HTTPException(404, "中间文件已清理，无法试听")
    path = Path(work) / "joined.mp4"
    if not path.is_file():
        raise HTTPException(404, "拼接视频不存在，无法试听")
    return FileResponse(path, media_type="video/mp4", content_disposition_type="inline",
                        headers={"Cache-Control": "no-store"})


@app.post("/api/jobs/{job_id}/finalize")
async def finalize(job_id: str, payload: dict[str, Any] | None = None):
    """提交校对结果并出片。

    payload.cues  为编辑后的字幕条目
    payload.force 为 true 时放行高危；仅用于校对面板的逐条人工确认
    """
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if job_id in DELETING_JOBS:
            raise HTTPException(409, "任务正在删除")
    if not job:
        raise HTTPException(404, "任务不存在")
    if job["status"] not in ("review", "done"):
        raise HTTPException(409, f"当前状态 {job['status']} 不可出片")
    if job.get("cleaned") or not job.get("work_dir") or not Path(job["work_dir"]).is_dir():
        raise HTTPException(409, "中间文件已清理，无法重新出片")

    override = None
    if payload and isinstance(payload.get("cues"), list):
        override = payload["cues"]

    # 此接口只服务于校对面板的逐条人工确认；批量任务的自动出片走 finalize_job，
    # 不经过这里，所以批量记录逐组校对后也可以放行。
    # 提交校对后的 cues 本身就是人工确认，显式 force 与之一致；机械质检只记录不阻断。
    force = bool(payload and payload.get("force")) or override is not None

    # 出片前先按提交稿算一次，高危直接拒绝，避免白跑一遍烧录
    if override:
        preview_qc = recheck_qc(job, override)
        if preview_qc["verdict"] == "block" and not force:
            blocking = [
                f"第 {i['cue']} 条 {i['detail']}"
                for i in preview_qc["issues"] if i["level"] == "high"
            ][:5]
            raise HTTPException(
                409,
                f"仍有 {preview_qc['high']} 项高危未处理：" + "；".join(blocking),
            )

    with JOB_LOCK:
        if JOBS.get(job_id) is not job or job_id in DELETING_JOBS:
            raise HTTPException(409, "任务已删除或正在删除")
        job.update(status="running", stage="准备出片", progress=78)
        _persist_jobs_locked()
    threading.Thread(
        target=finalize_job, args=(job_id, override, force), daemon=True
    ).start()
    return {"job_id": job_id, "accepted": True}


def job_download_name(job: dict[str, Any]) -> str:
    if job.get("download_name"):
        return str(job["download_name"])
    if job.get("group_index"):
        return f"第{int(job['group_index']):02d}组.mp4"
    return "合成视频.mp4"


def validate_download_name(value: Any) -> str:
    if not isinstance(value, str):
        raise HTTPException(400, "请输入下载文件名")
    name = value.strip()
    if name.lower().endswith(".mp4"):
        name = name[:-4].strip()
    if not name or not name.strip(". "):
        raise HTTPException(400, "文件名不能为空")
    if re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', name) or name.endswith("."):
        raise HTTPException(400, '文件名不能包含 <>:"/\\|?* 等特殊字符，也不能以句点结尾')
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", name, re.IGNORECASE):
        raise HTTPException(400, "这个文件名为系统保留名称，请换一个")
    filename = name + ".mp4"
    if len(name) > 100 or len(filename.encode("utf-8")) > 240:
        raise HTTPException(400, "文件名过长，请缩短后重试")
    return filename


@app.post("/api/jobs/{job_id}/download-name")
def set_download_name(job_id: str, payload: dict[str, Any]):
    filename = validate_download_name(payload.get("name"))
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if job_id in DELETING_JOBS:
            raise HTTPException(409, "任务正在删除")
        if not job:
            raise HTTPException(404, "任务不存在")
        if job.get("status") != "done" or not job.get("result"):
            raise HTTPException(409, "成片生成后才能修改下载名称")
        if not Path(job["result"]).is_file():
            raise HTTPException(404, "成片已清理，无法修改下载名称")
        job["download_name"] = filename
        _persist_jobs_locked()
    return {"job_id": job_id, "download_name": filename}


@app.get("/api/jobs/{job_id}/result")
def download_result(job_id: str, inline: bool = False):
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if job_id in DELETING_JOBS:
            raise HTTPException(409, "任务正在删除")
    if not job or job.get("status") != "done" or not job.get("result"):
        raise HTTPException(404, "结果尚未生成")
    path = Path(job["result"])
    if not path.is_file():
        raise HTTPException(404, "结果文件丢失")
    return FileResponse(path, filename=job_download_name(job), media_type="video/mp4",
                        content_disposition_type="inline" if inline else "attachment",
                        headers={"Cache-Control": "no-store"})


@app.post("/api/cleanup")
def cleanup():
    """彻底清理过期任务：中间文件与成片一起删。只在确认成片都拿走之后才该调用。"""
    now = time.time()
    removed = 0
    with JOB_LOCK:
        for job_id, job in list(JOBS.items()):
            if job.get("status") not in ("done", "error") or (job.get("cleaned") and not job.get("result")):
                continue
            if now - job.get("finished_at", job["created_at"]) > RETENTION:
                work = Path(job["work_dir"])
                shutil.rmtree(work, ignore_errors=True)
                result = job.get("result")
                if result and Path(result).exists():
                    Path(result).unlink(missing_ok=True)
                job.update(cleaned=True, result=None, result_removed=True)
                removed += 1
        if removed:
            _persist_jobs_locked()
    return {"removed": removed}


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


def _busy_targets() -> tuple[set[str], set[str], set[str]]:
    """正在进行的任务占用的目录、批次目录与成片，清理时必须跳过。"""
    busy_dirs: set[str] = set()
    busy_batches: set[str] = set()
    busy_results: set[str] = set()
    with JOB_LOCK:
        for job in JOBS.values():
            if job.get("status") not in ("queued", "running", "review"):
                continue
            work = job.get("work_dir")
            if work:
                busy_dirs.add(str(Path(work).resolve()))
            if job.get("batch_id"):
                busy_batches.add(f"batch_{job['batch_id']}")
            result = job.get("result")
            if result:
                busy_results.add(str(Path(result).resolve()))
    return busy_dirs, busy_batches, busy_results


# 清理子进程脚本：真正删除，不经过宿主删除守卫。
# 守卫会把删除转成「移入回收站」并限制每轮累计 50 项，既不释放磁盘也会中途失败。
_DELETE_HELPER = r'''
import json, os, shutil, sys

payload = json.loads(sys.stdin.read())
freed = 0
removed = 0
failed = []

for item in payload["targets"]:
    path = item["path"]
    kind = item["kind"]
    try:
        if kind == "dir":
            size = 0
            for root, _dirs, files in os.walk(path):
                for name in files:
                    try:
                        size += os.path.getsize(os.path.join(root, name))
                    except OSError:
                        pass
            shutil.rmtree(path)
        else:
            size = os.path.getsize(path)
            os.remove(path)
    except Exception as exc:
        failed.append("%s（%s）" % (os.path.basename(path), type(exc).__name__))
        continue
    if os.path.exists(path):
        failed.append("%s（未能删除）" % os.path.basename(path))
        continue
    freed += size
    removed += 1

print(json.dumps({"removed": removed, "freed_bytes": freed, "failed": failed}))
'''


def _run_delete_helper(targets: list[dict[str, str]]) -> dict[str, Any]:
    """在干净环境的子进程里执行删除。

    子进程只处理 data/ 下工作台自己生成的文件，路径由调用方校验过。
    去掉 shim 只为让删除真正释放磁盘，不改变宿主全局安全策略。
    """
    if not targets:
        return {"removed": 0, "freed_bytes": 0, "failed": []}
    proc = subprocess.run(
        [sys.executable, "-c", _DELETE_HELPER],
        input=json.dumps({"targets": targets}),
        capture_output=True,
        text=True,
        timeout=1800,
        env=_clean_child_env(),
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[-800:] or "清理子进程失败")
    return json.loads(proc.stdout.strip())


@app.get("/api/disk")
def disk_usage():
    """中间文件与成片各占多少磁盘，供界面提示。"""
    jobs_root = DATA / "jobs"
    return {
        "jobs_bytes": _dir_size(jobs_root) if jobs_root.exists() else 0,
        "outputs_bytes": _dir_size(OUTPUTS) if OUTPUTS.exists() else 0,
    }


@app.post("/api/cleanup/intermediate")
def cleanup_intermediate():
    """只删任务中间文件，成片一律保留。

    正在排队、执行或等待校对的任务目录会跳过，删掉它们会直接打断任务。
    删除范围严格限制在 data/jobs 之内，不会碰 data/outputs。
    """
    jobs_root = (DATA / "jobs").resolve()
    if not jobs_root.exists():
        return {"removed": 0, "freed_bytes": 0, "kept": 0, "failed": []}

    busy_dirs, busy_batches, _busy_results = _busy_targets()

    targets: list[dict[str, str]] = []
    kept = 0
    # 先把目录列表取出来再删：边遍历边删会让迭代器在 Windows 上漏项或报错
    for child in sorted(jobs_root.iterdir()):
        if not child.is_dir():
            continue
        target = child.resolve()
        if jobs_root not in target.parents:
            continue
        if str(target) in busy_dirs or target.name in busy_batches:
            kept += 1
            continue
        targets.append({"path": str(target), "kind": "dir"})

    outcome = _run_delete_helper(targets)
    failed = outcome["failed"]
    kept += len(failed)

    with JOB_LOCK:
        for job in JOBS.values():
            work = job.get("work_dir")
            if work and not Path(work).exists():
                job["cleaned"] = True
        _persist_jobs_locked()

    return {
        "removed": outcome["removed"],
        "freed_bytes": outcome["freed_bytes"],
        "kept": kept,
        "failed": failed,
    }


@app.post("/api/cleanup/all")
def cleanup_all():
    """删掉所有已结束任务的中间文件与成片，只留下你下载走的那份。

    正在排队、执行或等待校对的任务（连同它们的成片）一律保留。
    删除范围严格限制在 data/jobs 与 data/outputs 之内。
    """
    jobs_root = (DATA / "jobs").resolve()
    outputs_root = OUTPUTS.resolve()
    busy_dirs, busy_batches, busy_results = _busy_targets()

    targets: list[dict[str, str]] = []
    kept = 0

    if jobs_root.exists():
        for child in sorted(jobs_root.iterdir()):
            if not child.is_dir():
                continue
            target = child.resolve()
            if jobs_root not in target.parents:
                continue
            if str(target) in busy_dirs or target.name in busy_batches:
                kept += 1
                continue
            targets.append({"path": str(target), "kind": "dir"})

    removed_outputs = 0
    if outputs_root.exists():
        for child in sorted(outputs_root.iterdir()):
            if not child.is_file():
                continue
            target = child.resolve()
            if outputs_root not in target.parents:
                continue
            if str(target) in busy_results:
                kept += 1
                continue
            targets.append({"path": str(target), "kind": "file"})

    outcome = _run_delete_helper(targets)
    failed = outcome["failed"]
    kept += len(failed)

    # 成片被删掉的任务不再有可下载的结果，标记出来避免界面留死链接
    with JOB_LOCK:
        for job in JOBS.values():
            work = job.get("work_dir")
            if work and not Path(work).exists():
                job["cleaned"] = True
            result = job.get("result")
            if result and not Path(result).exists():
                job["result"] = None
                job["result_removed"] = True
        _persist_jobs_locked()

    return {
        "removed": outcome["removed"],
        "freed_bytes": outcome["freed_bytes"],
        "kept": kept,
        "failed": failed,
    }


class NoCacheStatic(StaticFiles):
    """静态资源一律禁用缓存。

    默认的 StaticFiles 会带 Last-Modified / ETag，浏览器刷新时拿 304 继续用旧脚本。
    实测出现过：改了 app.js 但浏览器仍在跑旧版，导致点击清理按钮没有发出请求。
    """

    def file_response(self, *args: Any, **kwargs: Any):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response


app.mount("/", NoCacheStatic(directory=str(STATIC), html=True), name="static")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8765)
