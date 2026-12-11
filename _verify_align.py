"""离线复算对齐链：复用已落盘的 words.json / voice.wav，不重新识别。

用途：改完 alignment.py 后，秒级验证同一任务的字幕时间是否变化。
用法：python _verify_align.py <job_id>
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import alignment  # noqa: E402

ROOT = Path(__file__).resolve().parent


def probe_duration(path: Path) -> float:
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    ffprobe = Path(config["skill_dir"]) / "ffmpeg-bin" / "ffprobe.exe"
    out = subprocess.run(
        [str(ffprobe), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=False,
    )
    try:
        return float(out.stdout.strip())
    except ValueError:
        return 0.0


def main() -> int:
    job_id = sys.argv[1] if len(sys.argv) > 1 else "c016d223a912"
    work = ROOT / "data" / "jobs" / job_id
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

    text = (work / "inputs" / "台词.txt").read_text(encoding="utf-8")
    parsed = alignment.parse_script(text)
    words = json.loads((work / "words.json").read_text(encoding="utf-8"))
    regions = alignment.detect_speech_regions(work / "voice.wav")

    cues, info = alignment.align_plain_cues(parsed, words, regions)
    hinted_path = work / "hinted_words.json"
    if hinted_path.exists():
        hinted = json.loads(hinted_path.read_text(encoding="utf-8"))
        cues, info = alignment.refine_with_hinted_words(parsed, cues, info, hinted, regions)
        words = sorted(words + hinted, key=lambda w: w["start"])
    print("align_info:", json.dumps({k: v for k, v in info.items() if k != "warnings"}, ensure_ascii=False))
    for w in info.get("warnings", []):
        print("  warn:", w)

    cues = alignment.apply_subtitle_lead(
        cues,
        float(config.get("subtitle_lead", 0.06)),
        float(config.get("cue_min_duration", 0.35)),
    )
    cues, retimed = alignment.retime_short_cues(
        cues,
        float(config.get("cue_cps_target", 11.0)),
        float(config.get("cue_min_duration", 0.35)),
        max_extension=float(config.get("cue_max_extension", 0.12)),
    )
    duration = probe_duration(work / "joined.mp4")
    cues, repairs = alignment.repair_cues(cues, duration)
    print(f"retimed={retimed} repairs={len(repairs)} duration={duration:.2f}")

    old = (work / "final.srt").read_text(encoding="utf-8")
    old_times = [
        line.split("-->")
        for line in old.splitlines()
        if "-->" in line
    ]

    print("\n序号  新起止                 旧起止                 文本")
    for index, cue in enumerate(cues):
        new_span = f"{cue['start']:7.3f} -> {cue['end']:7.3f}"
        if index < len(old_times):
            old_span = f"{old_times[index][0].strip()} -> {old_times[index][1].strip()}"
        else:
            old_span = "-"
        flag = "  <<<" if index < len(old_times) and f"{cue['start']:.3f}" not in old_times[index][0] else ""
        print(f"{index + 1:>3}  {new_span:<22} {old_span:<24} {cue['text']}{flag}")

    qc = alignment.quality_check(cues, words, [], config, duration, info, regions)
    print("\n质检:", json.dumps({k: v for k, v in qc.items() if k != "issues"}, ensure_ascii=False))
    high = [i for i in qc.get("issues", []) if i.get("level") == "high"]
    print("高危条数:", len(high))
    for issue in high:
        print("  ", json.dumps(issue, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
