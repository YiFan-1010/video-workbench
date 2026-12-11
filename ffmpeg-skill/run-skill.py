"""Run an installed ffmpeg-skill tool with its local FFmpeg build."""

import os
from pathlib import Path
import re
import subprocess
import sys


def main(arguments):
    if arguments and arguments[0] in ("-h", "--help"):
        print("Usage: python run-skill.py [doctor | contract | TOOL] [OPTIONS]")
        return 0

    tool, *options = arguments or ["doctor"]
    if re.fullmatch(r"[a-z][a-z0-9_]*", tool) is None:
        sys.exit(f"Unknown ffmpeg-skill tool: {tool}")

    root = Path(__file__).resolve().parent
    if tool in ("doctor", "contract"):
        script = root / "scripts" / "_contract.py"
        options = [tool, *options]
    else:
        script = root / "scripts" / f"{tool}.py"
        if not script.is_file():
            sys.exit(f"Unknown ffmpeg-skill tool: {tool}")

    runtime = root / "ffmpeg-bin"
    if not all((runtime / program).is_file() for program in ("ffmpeg.exe", "ffprobe.exe")):
        sys.exit(f"The portable FFmpeg binaries are missing from {runtime}.")

    environment = os.environ.copy()
    environment["PATH"] = os.pathsep.join((str(runtime), environment.get("PATH", "")))
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-B", str(script), *options],
        env=environment,
        check=False,
    ).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))