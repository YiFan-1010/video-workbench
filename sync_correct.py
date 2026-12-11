"""ffsubsync 可选校正（P1）

安全约束（来自调研 Issue #238 / #240）：
- 强制 --vad webrtc，避免默认模式拿视频内嵌字幕做基准导致的大偏移
- 强制 --skip-sync-on-low-quality
- 永远输出到临时文件，绝不使用 --overwrite-input
- 质量闸门：score > 0、|offset| < max_accept_offset、framerate 在合理区间
- 任何失败都降级为 skipped，不阻断主流程

实现用 ffsubsync 的 Python API run()，从结构化返回值取 offset/scale，
不解析日志文本（日志字段名在不同版本间不稳定）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


def _apply_shift(
    cues: list[dict[str, Any]],
    offset: float,
    scale: float,
) -> list[dict[str, Any]]:
    """把 ffsubsync 的 offset / framerate_scale 应用到 cue 时间。"""
    result: list[dict[str, Any]] = []
    for cue in cues:
        updated = dict(cue)
        start = float(cue.get("start", 0.0) or 0.0)
        end = float(cue.get("end", 0.0) or 0.0)
        updated["start"] = round(max(0.0, start * scale + offset), 3)
        updated["end"] = round(max(0.0, end * scale + offset), 3)
        source = str(cue.get("source", ""))
        if not source.startswith("script"):
            updated["source"] = (source + "+ffsubsync").strip("+")
        result.append(updated)
    return result


def skipped_report(config: dict[str, Any], reason: str) -> dict[str, Any]:
    """构造一份"未校正"报告，字段与 sync_cues 保持一致。"""
    return {
        "enabled": bool(config.get("enable_ffsubsync", True)),
        "applied": False,
        "reason": reason,
        "vad": config.get("sync_vad", "webrtc"),
        "offset": None,
        "framerate_scale": None,
    }


def sync_cues(
    srt_path: Path,
    video_path: Path,
    cues: list[dict[str, Any]],
    work_dir: Path,
    config: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """对字幕时间做 ffsubsync 校正，返回 (cues, report)。"""
    report: dict[str, Any] = skipped_report(config, "")
    if not report["enabled"]:
        report["reason"] = "配置关闭"
        return cues, report

    out_srt = work_dir / "synced.srt"
    max_offset = float(config.get("max_accept_offset", 3.0))

    try:
        from ffsubsync.ffsubsync import make_parser, run

        parser = make_parser()
        args = parser.parse_args(
            [
                str(video_path),
                "-i", str(srt_path),
                "-o", str(out_srt),
                "--vad", str(report["vad"]),
                "--skip-sync-on-low-quality",
            ]
        )
        result = run(args)

        if result.get("retval") != 0 or not result.get("sync_was_successful"):
            report["reason"] = "ffsubsync 未成功同步 保留原时间轴"
            return cues, report

        offset = result.get("offset_seconds")
        scale = result.get("framerate_scale_factor")
        report.update(
            {
                "offset": round(float(offset), 3) if offset is not None else None,
                "framerate_scale": round(float(scale), 5) if scale is not None else None,
            }
        )

        # 闸门 1：offset 必须可解析
        if offset is None or scale is None:
            report["reason"] = "offset 或 framerate_scale 缺失 保留原时间轴"
            return cues, report

        # 闸门 2：offset 绝对值
        if abs(float(offset)) > max_offset:
            report["reason"] = f"offset {float(offset):.2f}s 超过 {max_offset}s 阈值 保留原时间轴"
            return cues, report

        # 闸门 3：帧率缩放
        if not (0.95 <= float(scale) <= 1.05):
            report["reason"] = f"framerate_scale {float(scale):.4f} 超出 0.95-1.05 保留原时间轴"
            return cues, report

        if not out_srt.exists():
            report["reason"] = "ffsubsync 未产出输出文件 保留原时间轴"
            return cues, report

        report["applied"] = True
        report["reason"] = "已采纳"
        return _apply_shift(cues, float(offset), float(scale)), report

    except ModuleNotFoundError:
        report["reason"] = "ffsubsync 未安装 跳过校正"
        return cues, report
    except Exception as exc:  # noqa: BLE001
        report["reason"] = f"ffsubsync 异常 {str(exc)[:120]} 保留原时间轴"
        return cues, report
