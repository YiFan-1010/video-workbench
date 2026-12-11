"""台词导入前预检

用法：
    python precheck.py 整理稿.txt                          # 单文件，不校验分组数
    python precheck.py 整理稿.txt --groups 10              # 单文件 + === N === 分组
    python precheck.py 整理稿.txt --groups 10 --source 原稿.txt
    python precheck.py 台词目录 --groups 10                # 目录，每集一个 txt
    python precheck.py 1.txt 2.txt ... --groups 10         # 多个文件

检查项：
    1. 分组标记是否齐全、组号是否连续、组数是否等于预期
    2. 每组行数、空组
    3. 每行归一化字数是否超过单行容量（默认 10）
    4. 是否残留未被识别的标记行
    5. 重复行（仅提示）
    6. 若给了原稿，逐字比对，指出第一处改写

退出码：0 全部通过；1 存在阻断问题
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import alignment


def read_text(path: Path) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
    raise SystemExit(f"无法识别文件编码：{path}")


def parse_episode_number(filename: str) -> int | None:
    """与 server.py 保持一致的文件名集号解析规则。"""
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


def collect_files(targets: list[str]) -> list[Path]:
    """把目录或文件列表展开成待检文件列表。"""
    files: list[Path] = []
    for raw in targets:
        path = Path(raw)
        if path.is_dir():
            files.extend(sorted(p for p in path.glob("*.txt") if p.is_file()))
        elif path.exists():
            files.append(path)
        else:
            raise SystemExit(f"[错误] 路径不存在：{path}")
    return files


def check_multiple(files: list[Path], expect_groups: int, max_chars: int) -> int:
    """每集一个文件的模式。"""
    errors: list[str] = []
    warnings: list[str] = []

    mapped: dict[int, tuple[Path, list[str]]] = {}
    broken: list[Path] = []
    for path in files:
        number = parse_episode_number(path.name)
        if number is None:
            broken.append(path)
            continue
        if number in mapped:
            errors.append(
                f"集号重复：{mapped[number][0].name} 与 {path.name} 都解析为第 {number} 集"
            )
            continue
        text = read_text(path)
        lines = []
        skipped = 0
        for raw in text.splitlines():
            if not raw.strip():
                continue
            body, is_skip = alignment.strip_skip_marker(raw.strip())
            if not body:
                continue
            if is_skip:
                skipped += 1
            lines.append(body)
        mapped[number] = (path, lines, skipped)

    print(f"共 {len(files)} 个文件，解析出 {len(mapped)} 集")
    print("")

    if broken:
        for path in broken:
            errors.append(f"文件名「{path.name}」无法确定集号，请改成 1.txt / 01.txt / 第1集.txt")

    if expect_groups > 0:
        missing = [n for n in range(1, expect_groups + 1) if n not in mapped]
        if missing:
            errors.append(f"缺少这些集的文件：{missing}")
        extra = [n for n in sorted(mapped) if n > expect_groups]
        if extra:
            errors.append(f"集号超出范围：{extra}，视频只有 {expect_groups} 组")

    for number in sorted(mapped):
        path, lines, skipped = mapped[number]
        if not lines:
            errors.append(f"第 {number} 集（{path.name}）内容为空")
            continue
        over = [
            (no, text, len(alignment.normalize_text(text)))
            for no, text in enumerate(lines, 1)
            if len(alignment.normalize_text(text)) > max_chars
        ]
        longest = max((len(alignment.normalize_text(t)) for t in lines), default=0)
        flag = "  <-- 有超宽行（自动折两行）" if over else ""
        skip_note = f"，其中 {skipped} 行标记已有字幕不烧" if skipped else ""
        print(f"  第 {number:>2} 集：{len(lines):>3} 行，最长 {longest} 字{skip_note}  {path.name}{flag}")
        for no, text, count in over[:3]:
            warnings.append(f"第 {number} 集第 {no} 行 {count} 字，会折两行：{text}")
        if len(over) > 3:
            warnings.append(f"第 {number} 集另有 {len(over) - 3} 行会折两行")

    duplicates = 0
    for number, (path, lines, _skipped) in mapped.items():
        seen = {}
        for line in lines:
            key = alignment.normalize_text(line)
            if key:
                seen[key] = seen.get(key, 0) + 1
        repeats = {k: v for k, v in seen.items() if v > 1}
        if repeats:
            duplicates += len(repeats)
    if duplicates:
        warnings.append(f"共 {duplicates} 处重复行；剧本里重复同一句属正常，仅作提示")

    print("")
    if errors:
        print(f"结果：{len(errors)} 项阻断问题")
        for item in errors:
            print(f"  - {item}")
        return 1
    if warnings:
        print(f"结果：通过，{len(warnings)} 项提示")
        for item in warnings:
            print(f"  - {item}")
        return 0
    print("结果：全部通过，可以按每集一个文件导入")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="台词导入前预检")
    parser.add_argument("script", nargs="+", help="整理稿 txt、多个文件，或台词目录")
    parser.add_argument("--groups", type=int, default=0, help="预期组数，例如 10；0 表示不校验")
    parser.add_argument("--max-chars", type=int, default=10, help="单行字数上限，默认 10")
    parser.add_argument("--source", default=None, help="原始台词 txt，用于逐字比对（仅单文件）")
    args = parser.parse_args()

    files = collect_files(args.script)
    if not files:
        print("[错误] 没有找到任何 txt 文件")
        return 1

    multi = len(args.script) > 1 or Path(args.script[0]).is_dir()
    if multi:
        return check_multiple(files, args.groups, args.max_chars)

    path = files[0]
    if not path.exists():
        print(f"[错误] 文件不存在：{path}")
        return 1

    text = read_text(path)
    cues = alignment.parse_script(text)
    groups = alignment.split_groups(cues)

    errors: list[str] = []
    warnings: list[str] = []

    print(f"文件：{path.name}")
    print(f"识别到 {len(cues)} 条字幕，{len(groups)} 个分组")
    skipped = [c for c in cues if c.get("skip")]
    if skipped:
        print(f"其中 {len(skipped)} 行标记为「画面已有字幕」，出片时不会烧录")
    print("")

    # 1. 分组结构
    ungrouped = groups.get(None)
    if ungrouped:
        message = (
            f"有 {len(ungrouped)} 条字幕不在任何分组内（缺少 === N === 标记），"
            f"首条为「{ungrouped[0]['text']}」"
        )
        # 指定 --groups 表示按批量导入，必须有分组；否则单条任务不要求分组
        if args.groups > 0:
            errors.append(message)
        else:
            warnings.append(message + "；单条任务可忽略")

    numbered = sorted(k for k in groups if k is not None)
    if numbered:
        expected = list(range(1, (max(numbered) or 0) + 1))
        missing = [n for n in expected if n not in numbered]
        if missing:
            errors.append(f"组号不连续，缺少：{missing}")
        if args.groups and max(numbered) != args.groups:
            errors.append(f"最大组号为 {max(numbered)}，预期组数为 {args.groups}")
        for n in numbered:
            if not groups[n]:
                errors.append(f"第 {n} 组为空")

    # 2. 单行容量与重复
    seen: dict[str, int] = {}
    over_limit: list[tuple[int | None, int, str, int]] = []
    for index, cue in enumerate(cues, 1):
        body = alignment.normalize_text(cue["text"])
        if len(body) > args.max_chars:
            over_limit.append((cue.get("group"), index, cue["text"], len(body)))
        key = f"{cue.get('group')}|{body}"
        if body:
            seen[key] = seen.get(key, 0) + 1

    if over_limit:
        warnings.append(f"{len(over_limit)} 行超过 {args.max_chars} 字，会折成两行显示（不影响一条字幕对应一行）")
    duplicates = {k: v for k, v in seen.items() if v > 1}

    # 3. 残留标记（合法分组标记与跳过标记已解析，不算残留）
    leftovers = [
        line for line in text.splitlines()
        if line.strip()
        and "===" in alignment.strip_skip_marker(line.strip())[0]
        and not alignment._GROUP_MARK.match(alignment.strip_skip_marker(line.strip())[0])
    ]

    # 4. 逐字比对
    verify = None
    if args.source:
        source_path = Path(args.source)
        if not source_path.exists():
            errors.append(f"原稿不存在：{source_path}")
        else:
            verify = alignment.verify_against_source(text, read_text(source_path))
            if not verify["match"]:
                errors.append(
                    f"整理稿与原稿不一致：原稿 {verify['source_chars']} 字，"
                    f"整理稿 {verify['processed_chars']} 字，"
                    f"第 {verify['first_diff'] + 1} 个字符起出现差异"
                )

    # 输出分组明细
    for n in numbered:
        rows = groups[n]
        longest = max((len(alignment.normalize_text(c["text"])) for c in rows), default=0)
        flag = "  <-- 超限" if longest > args.max_chars else ""
        print(f"  第 {n:>2} 组：{len(rows):>3} 行，最长 {longest} 字{flag}")

    if over_limit:
        print("")
        print(f"超过 {args.max_chars} 字的行：")
        for group, index, body, length in over_limit[:20]:
            where = f"第 {group} 组" if group is not None else "未分组"
            print(f"  {where} 第 {index} 行（{length} 字）：{body}")
        if len(over_limit) > 20:
            print(f"  …… 另有 {len(over_limit) - 20} 行")

    if duplicates:
        print("")
        print("重复行：")
        for key, count in list(duplicates.items())[:10]:
            group, body = key.split("|", 1)
            print(f"  第 {group} 组「{body}」出现 {count} 次")

    if leftovers:
        print("")
        print("疑似未被识别的标记行：")
        for line in leftovers[:10]:
            print(f"  {line.strip()}")

    if verify and not verify["match"]:
        print("")
        print("逐字比对差异：")
        for line in verify["context"].splitlines():
            print(f"  {line}")

    print("")
    if errors:
        print(f"结果：{len(errors)} 项阻断问题")
        for item in errors:
            print(f"  - {item}")
        return 1

    if warnings:
        print(f"结果：通过，{len(warnings)} 项提示")
        for item in warnings:
            print(f"  - {item}")
        return 0

    print("结果：全部通过，可以直接导入")
    return 0


if __name__ == "__main__":
    sys.exit(main())
