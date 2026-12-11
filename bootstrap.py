#!/usr/bin/env python3
"""video-workbench 一键部署。

检查 Python 版本，创建虚拟环境并安装依赖，下载 FFmpeg 与两套 ASR 模型，
最后跑一遍单元测试确认环境可用。重复执行会跳过已完成的步骤。

用法：
    python bootstrap.py            # 完整部署
    python bootstrap.py --check    # 只检查，不下载不安装
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
PY = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
CACHE = ROOT / ".cache"

FFMPEG_ZIP = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
    "ffmpeg-master-latest-win64-gpl.zip"
)
HF_MIRRORS = ["https://hf-mirror.com", "https://huggingface.co"]

WHISPER_REPO = "Systran/faster-whisper-base"
WHISPER_FILES = {
    "config.json": 1_000,
    "model.bin": 100_000_000,
    "tokenizer.json": 1_000_000,
    "vocabulary.txt": 100_000,
}
SENSE_REPO = "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
SENSE_FILES = {"model.int8.onnx": 200_000_000, "tokens.txt": 100_000}


def log(message: str = "") -> None:
    print(message, flush=True)


def download(url: str, dest: Path, min_bytes: int = 0, retries: int = 2) -> None:
    """下载到 .part 再改名；已存在且大小达标时直接跳过。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size >= min_bytes:
        log(f"  已存在 {dest.relative_to(ROOT)}")
        return
    tmp = dest.with_name(dest.name + ".part")
    headers = {"User-Agent": "video-workbench-bootstrap/1.0"}
    for attempt in range(retries + 1):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=90) as response:
                total = int(response.headers.get("Content-Length") or 0)
                done = 0
                with open(tmp, "wb") as handle:
                    while True:
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        handle.write(chunk)
                        done += len(chunk)
                        if total:
                            log(f"\r  {dest.name}: {done * 100 // total}%  ", end="")
            if total:
                log()
            size = tmp.stat().st_size
            if size < min_bytes:
                raise RuntimeError(f"文件过小（{size} 字节），可能被拦截")
            tmp.replace(dest)
            log(f"  完成 {dest.relative_to(ROOT)}（{size / 1048576:.1f} MB）")
            return
        except Exception as exc:  # noqa: BLE001
            tmp.unlink(missing_ok=True)
            if attempt >= retries:
                raise
            log(f"  失败，重试 {attempt + 1}/{retries}：{exc}")
            time.sleep(2)


def download_hf(repo: str, name: str, dest: Path, min_bytes: int) -> None:
    """按镜像顺序尝试 HuggingFace 下载。"""
    errors = []
    for base in HF_MIRRORS:
        try:
            download(f"{base}/{repo}/resolve/main/{name}", dest, min_bytes)
            return
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{base}: {exc}")
            log(f"  镜像不可用 {base}")
    raise RuntimeError(f"{name} 下载失败：{'；'.join(errors)}")


def install_deps() -> None:
    log("\n[1/4] Python 依赖")
    if sys.version_info < (3, 10):
        raise RuntimeError(f"需要 Python 3.10+，当前 {sys.version.split()[0]}")
    if not PY.exists():
        log(f"  创建虚拟环境 {VENV.name}")
        subprocess.run([sys.executable, "-m", "venv", str(VENV)], check=True)
    subprocess.run([str(PY), "-m", "pip", "install", "--upgrade", "pip"], check=True)
    subprocess.run(
        [str(PY), "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")],
        check=True,
    )


def install_ffmpeg() -> None:
    log("\n[2/4] FFmpeg")
    bin_dir = ROOT / "ffmpeg-skill" / "ffmpeg-bin"
    if (bin_dir / "ffmpeg.exe").is_file() and (bin_dir / "ffprobe.exe").is_file():
        log("  已存在 ffmpeg.exe / ffprobe.exe")
        return
    archive = CACHE / "ffmpeg.zip"
    download(FFMPEG_ZIP, archive, 50_000_000)
    bin_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.namelist():
            name = Path(member).name
            if member.endswith("/bin/ffmpeg.exe") or member.endswith("/bin/ffprobe.exe"):
                with bundle.open(member) as src, open(bin_dir / name, "wb") as out:
                    shutil.copyfileobj(src, out)
                log(f"  提取 {name}")
    if not (bin_dir / "ffmpeg.exe").is_file():
        raise RuntimeError("压缩包里没有找到 ffmpeg.exe")


def install_models() -> None:
    log("\n[3/4] ASR 模型")
    base = ROOT / "asr-model" / "base"
    for name, minimum in WHISPER_FILES.items():
        download_hf(WHISPER_REPO, name, base / name, minimum)
    sense = ROOT / "asr-model" / "sense-voice"
    for name, minimum in SENSE_FILES.items():
        download_hf(SENSE_REPO, name, sense / name, minimum)


def check_environment() -> list[str]:
    problems = []
    ffmpeg = ROOT / "ffmpeg-skill" / "ffmpeg-bin" / "ffmpeg.exe"
    if not ffmpeg.is_file():
        problems.append(f"缺少 {ffmpeg.relative_to(ROOT)}")
    for name, minimum in WHISPER_FILES.items():
        path = ROOT / "asr-model" / "base" / name
        if not path.is_file() or path.stat().st_size < minimum:
            problems.append(f"缺少或损坏 asr-model/base/{name}")
    for name, minimum in SENSE_FILES.items():
        path = ROOT / "asr-model" / "sense-voice" / name
        if not path.is_file() or path.stat().st_size < minimum:
            problems.append(f"缺少或损坏 asr-model/sense-voice/{name}")
    music = ROOT / "assets" / "default-music.mp3"
    if not music.is_file():
        problems.append("缺少 assets/default-music.mp3")
    return problems


def run_tests() -> None:
    log("\n[4/4] 环境自检")
    subprocess.run(
        [str(PY), "-m", "unittest", "discover", "-p", "test_*.py"],
        cwd=str(ROOT),
        check=True,
    )


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="video-workbench 一键部署")
    parser.add_argument("--check", action="store_true", help="只检查环境，不下载不安装")
    parser.add_argument("--skip-deps", action="store_true", help="跳过依赖安装")
    parser.add_argument("--skip-ffmpeg", action="store_true", help="跳过 FFmpeg 下载")
    parser.add_argument("--skip-models", action="store_true", help="跳过模型下载")
    parser.add_argument("--no-test", action="store_true", help="跳过单元测试")
    args = parser.parse_args()

    log(f"项目目录：{ROOT}")
    if args.check:
        problems = check_environment()
        if problems:
            log("环境未就绪：")
            for item in problems:
                log(f"  - {item}")
            return 1
        log("环境就绪。")
        return 0

    try:
        if not args.skip_deps:
            install_deps()
        else:
            log("\n[1/4] 依赖：已跳过")
        if not args.skip_ffmpeg:
            install_ffmpeg()
        else:
            log("\n[2/4] FFmpeg：已跳过")
        if not args.skip_models:
            install_models()
        else:
            log("\n[3/4] 模型：已跳过")

        problems = check_environment()
        if problems:
            log("\n环境检查未通过：")
            for item in problems:
                log(f"  - {item}")
            return 1
        if not args.no_test:
            run_tests()
    except subprocess.CalledProcessError as exc:
        log(f"\n命令失败（退出码 {exc.returncode}）：{' '.join(map(str, exc.cmd))}")
        return exc.returncode or 1
    except Exception as exc:  # noqa: BLE001
        log(f"\n部署失败：{exc}")
        return 1

    log("\n部署完成。启动：")
    log(f"  {PY} server.py")
    log("  浏览器打开 http://127.0.0.1:8765")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
