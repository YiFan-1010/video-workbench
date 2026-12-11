"""字幕时间轴对齐与机械质检

设计原则（来自调研）：
- 文本永远用用户给的原文，ASR 只提供时间，不提供文本（零错字）
- 纯台词不再按字数均分，而是用词级时间戳做单调对齐（video-use 的输出时间轴规则）
- 对齐失败不静默吞掉，写入 warnings 交给校对页兜底

本模块不 import server.py，所有外部能力通过参数注入，避免循环依赖。
"""
from __future__ import annotations

import difflib
import functools
import re
from pathlib import Path
from typing import Any, Callable

# ---------------------------------------------------------------- 文本归一化

_PUNCT = re.compile(r"[\s，。！？、；：,\.!\?;:'\"“”‘’（）\(\)\[\]【】—…·\-]+")

# 字幕上屏文本要用的标点：比匹配用的 _PUNCT 窄，不含空白，
# 这样英文单词之间的空格会保留，中文之间的空格会被压掉。
# 数字之间的小数点、千分位和连字符要留（12.5 不能变成 125，8-1 不能变成 81），
# 所以这几个符号用负向环视限定只在非数字之间才删。
_DISPLAY_PUNCT = re.compile(
    r"[，。！？、；：!?;:'\"“”‘’「」『』《》〈〉（）\(\)\[\]【】—…·]"
    r"|(?<!\d)[.,\-]+(?!\d)"
)


def strip_display_punctuation(text: str) -> str:
    """去掉字幕显示文本里的标点，只保留文字、数字、字母。

    字幕上屏不带标点。对齐阶段用的匹配键本来就忽略标点，所以这里清理
    显示文本不会影响时间轴；只影响字幕画面、SRT 导出和字数统计。
    """
    cleaned = _DISPLAY_PUNCT.sub("", str(text or ""))
    # 标点被删掉后可能留下多余空格：中文之间的空格直接去掉，英文之间的压成一个。
    cleaned = re.sub(r"(?<=[^\x00-\x7f])[ \t]+(?=[^\x00-\x7f])", "", cleaned)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def normalize_text(text: str) -> str:
    """归一化：去标点空白、全角转半角、小写，用于字符级匹配。"""
    text = text.strip().lower()
    # 全角 ASCII 转半角
    result: list[str] = []
    for char in text:
        code = ord(char)
        if 0xFF01 <= code <= 0xFF5E:
            result.append(chr(code - 0xFEE0))
        else:
            result.append(char)
    return _PUNCT.sub("", "".join(result))


# ---------------------------------------------------------------- 拼音匹配键

try:  # pypinyin 是纯 Python 可选依赖，缺失时自动退回字面匹配
    from pypinyin import lazy_pinyin as _lazy_pinyin
except Exception:  # noqa: BLE001
    _lazy_pinyin = None

PINYIN_AVAILABLE = _lazy_pinyin is not None


@functools.lru_cache(maxsize=8192)
def match_key(char: str) -> str:
    """单个字的匹配键：汉字取无声调拼音，其余字符取自身。

    逐字取拼音而不是整句取拼音，是为了让脚本和 ASR 两侧用同一套读音规则。
    整句取拼音会受上下文影响（同一字在两侧上下文不同可能读音不同），反而丢匹配。
    相同字的拼音必然相同，所以拼音键是字面匹配的严格超集，不会降低原有命中率。
    """
    if _lazy_pinyin is not None and "\u4e00" <= char <= "\u9fff":
        result = _lazy_pinyin(char)
        if result:
            return str(result[0])
    return char


# ---------------------------------------------------------------- 台词解析

_GLOBAL_TS = re.compile(
    r"^\s*(?:\[?(\d{1,2}):(\d{2}(?:\.\d+)?)\s*[-–~]\s*(\d{1,2}):(\d{2}(?:\.\d+)?)\]?\s*)?(.*)$"
)
_CLIP_TS = re.compile(
    r"^\s*clip\s*(\d+)\s+(\d{1,2}):(\d{2}(?:\.\d+)?)\s*[-–~]\s*(\d{1,2}):(\d{2}(?:\.\d+)?)\s+(.*)$",
    re.IGNORECASE,
)
# 分组标记：=== 1 ===（等号数量 >=2，数字可带前后空白）
_GROUP_MARK = re.compile(r"^\s*={2,}\s*(\d+)\s*={2,}\s*$")
# 跳过标记：行首 [skip] / 【跳过】 / [自带字幕]。表示这一行画面里已经有字幕，不要再烧。
# 也允许写在时间码之后，如 `0:01-0:02 [skip] 文本`。
_SKIP_MARK = re.compile(r"^\s*[\[\【]\s*(?:skip|跳过|自带字幕)\s*[\]\】]\s*", re.IGNORECASE)


def strip_skip_marker(line: str) -> tuple[str, bool]:
    """剥离行首的跳过标记，返回 (正文, 是否跳过)。"""
    match = _SKIP_MARK.match(line)
    if match:
        return line[match.end():].strip(), True
    return line, False


def _sec(minute: str, second: str) -> float:
    return int(minute) * 60 + float(second)


def parse_script(text: str) -> list[dict[str, Any]]:
    """解析台词 txt。

    返回每条 cue 的字典，可能包含：
    - text: 台词原文（必有，标记已剥离）
    - skip: 该行是否标记为「画面已有字幕，不烧录」（默认 False）
    - start / end: 全局时间码（可选）
    - clip: 分段时间码所属的片段序号，1-based（可选）
    - group: 分组标记 `=== N ===` 的组号（可选，未分组时为 None）
    """
    cues: list[dict[str, Any]] = []
    group: int | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        line, skip = strip_skip_marker(line)
        if not line:
            continue
        # 分组标记优先识别，绝不能当成台词烧进画面
        group_match = _GROUP_MARK.match(line)
        if group_match:
            group = int(group_match.group(1))
            continue
        clip_match = _CLIP_TS.match(line)
        if clip_match:
            clip_no, m1, s1, m2, s2, body = clip_match.groups()
            body, body_skip = strip_skip_marker(body.strip())
            skip = skip or body_skip
            if body:
                cues.append(
                    {
                        "text": body,
                        "clip": int(clip_no),
                        "start": _sec(m1, s1),
                        "end": _sec(m2, s2),
                        "time_scope": "clip",
                        "group": group,
                        "skip": skip,
                    }
                )
            continue
        match = _GLOBAL_TS.match(line)
        if not match:
            continue
        m1, s1, m2, s2, body = match.groups()
        body, body_skip = strip_skip_marker((body or "").strip())
        skip = skip or body_skip
        if not body:
            continue
        cue: dict[str, Any] = {"text": body, "group": group, "skip": skip}
        if m1 is not None:
            cue.update(start=_sec(m1, s1), end=_sec(m2, s2), time_scope="global")
        cues.append(cue)
    return cues


def split_groups(cues: list[dict[str, Any]]) -> dict[int | None, list[dict[str, Any]]]:
    """按 group 字段切分 cue，保持原有顺序。"""
    groups: dict[int | None, list[dict[str, Any]]] = {}
    for cue in cues:
        groups.setdefault(cue.get("group"), []).append(cue)
    return groups


def verify_against_source(
    processed_text: str, source_text: str
) -> dict[str, Any]:
    """逐字校验：整理稿去标记/标点后，必须与原稿完全一致。

    这是防止 GPT 顺手润色、改错字、合并句子的最后一道闸门。
    返回 {match, source_chars, processed_chars, first_diff, context}
    """
    processed = normalize_text("".join(c["text"] for c in parse_script(processed_text)))
    source = normalize_text("".join(c["text"] for c in parse_script(source_text)))

    if processed == source:
        return {
            "match": True,
            "source_chars": len(source),
            "processed_chars": len(processed),
            "first_diff": None,
            "context": "",
        }

    limit = min(len(source), len(processed))
    index = limit
    for i in range(limit):
        if source[i] != processed[i]:
            index = i
            break

    start = max(0, index - 12)
    return {
        "match": False,
        "source_chars": len(source),
        "processed_chars": len(processed),
        "first_diff": index,
        "context": (
            f"原稿: …{source[start:index + 12]}…\n"
            f"整理稿: …{processed[start:index + 12]}…"
        ),
    }


# ---------------------------------------------------------------- ASR 词级时间戳


def _patch_av_compat() -> None:
    """兼容层：faster-whisper 1.2.x 会传 metadata_errors 给 av.open，
    但部分 PyAV 版本（如 19.x）不接受该参数。去掉它不影响功能。"""
    try:
        import av

        if getattr(av.open, "_wb_patched", False):
            return
        original = av.open

        @functools.wraps(original)
        def patched(*args, **kwargs):
            kwargs.pop("metadata_errors", None)
            return original(*args, **kwargs)

        patched._wb_patched = True  # type: ignore[attr-defined]
        av.open = patched
    except Exception:  # noqa: BLE001
        pass


def transcribe_words(
    audio_path: Path,
    model_name: str,
    language: str | None,
    beam_size: int = 5,
    vad_filter: bool = False,
    initial_prompt: str | None = None,
) -> list[dict[str, Any]]:
    """用 faster-whisper 生成词级时间戳，返回 [{word, start, end}]。

    vad_filter 默认关闭：短剧常有轻声对白压在背景音乐上，VAD 会把这类片段
    整段判成静音丢掉，导致台词找不到时间锚点（实测漏掉整句「你少拿长辈身份压我」）。
    """
    _patch_av_compat()
    from faster_whisper import WhisperModel

    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(
        str(audio_path),
        language=language or None,
        beam_size=beam_size,
        vad_filter=vad_filter,
        word_timestamps=True,
        initial_prompt=initial_prompt,
        condition_on_previous_text=initial_prompt is None,
    )
    words: list[dict[str, Any]] = []
    for segment in segments:
        for word in getattr(segment, "words", None) or []:
            token = str(getattr(word, "word", "")).strip()
            start = getattr(word, "start", None)
            end = getattr(word, "end", None)
            if token and start is not None and end is not None and end > start:
                words.append({"word": token, "start": float(start), "end": float(end)})
    return words


def asr_cues(words: list[dict[str, Any]], config: dict[str, Any]) -> list[dict[str, Any]]:
    """优先在停顿、标点和词边界分句，用所含词的时间作为这句的起止点。"""
    line = max(1, int(config.get("line_max_chars", 10)))
    limit = max(1, min(int(config.get("cue_max_chars", 18)), line * int(config.get("max_lines", 2))))
    cues: list[dict[str, Any]] = []
    parts: list[tuple[str, float, float]] = []

    def phrase(items: list[tuple[str, float, float]]) -> str:
        result = ""
        for token, _, _ in items:
            if result[-1:].isascii() and result[-1:].isalnum() and token[0].isascii() and token[0].isalnum():
                result += " "
            result += token
        return result

    def flush() -> None:
        if not parts:
            return
        groups = [parts]
        if len(phrase(parts)) > line:
            # 优先切成两句可放一行的短字幕。停顿、逗号优先，其次避免只剩一个字。
            options = []
            for i in range(1, len(parts)):
                left, right = len(phrase(parts[:i])), len(phrase(parts[i:]))
                if max(left, right) <= line and normalize_text(parts[i][0]):
                    pause = min(0.5, max(0, parts[i][1] - parts[i - 1][2]))
                    punctuation = parts[i - 1][0].endswith(tuple("，、,：:"))
                    options.append((punctuation, pause * 12 - abs(left - right), i))
            if options:
                cut = max(options)[2]
                groups = [parts[:cut], parts[cut:]]
        for group in groups:
            cues.append({"text": phrase(group), "start": group[0][1], "end": group[-1][2],
                         "source": "asr_word", "confidence": "matched"})
        parts.clear()

    for word in words:
        token = word["word"].strip()
        begin, finish = float(word["start"]), float(word["end"])
        if not token or finish <= begin:
            continue
        # 个别识别词本身就超过两行，仅在这种情况下细分该词的区间。
        for offset in range(0, len(token), limit):
            part = token[offset:offset + limit]
            left = begin + (finish - begin) * offset / len(token)
            right = begin + (finish - begin) * (offset + len(part)) / len(token)
            item = (part, left, right)
            size = len(phrase([*parts, item]))
            if parts and (left - parts[-1][2] >= 0.55 or parts[-1][0].endswith(tuple("。！？!?；;"))
                          or size > limit or (size > line and left - parts[-1][2] >= 0.18)):
                flush()
            parts.append(item)
    flush()
    return cues


# ---------------------------------------------------------------- SenseVoice 引擎


def transcribe_words_sensevoice(
    audio_path: Path,
    model_dir: Path,
    language: str | None = "zh",
    num_threads: int = 8,
    tail: float = 0.28,
) -> list[dict[str, Any]]:
    """用 sherpa-onnx SenseVoice 生成字级时间戳，返回与 transcribe_words 相同的结构。

    选它的原因：同一段 58.9s 中文素材实测字错率 1.4%（faster-whisper base 为 5.8%），
    推理 1.69s 对 2.7s，且模型只有 227MB、纯 ONNX Runtime、零联网依赖。

    两点与 whisper 的差异必须处理：
    - timestamps 只给每个 token 的**起始**时间，没有结束时间。这里用「下一个 token 的
      起点」当终点，并在长停顿处按 tail 收尾，避免一条字幕横跨静音。
    - use_itn 开或关，输出的 tokens 都**不带标点**，所以不能靠标点分句，要靠停顿。
    """
    import wave

    import numpy as np
    import sherpa_onnx

    model_dir = Path(model_dir)
    recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model_dir / "model.int8.onnx"),
        tokens=str(model_dir / "tokens.txt"),
        num_threads=num_threads,
        use_itn=False,
        language=language or "zh",
    )
    with wave.open(str(audio_path), "rb") as handle:
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())
    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0

    stream = recognizer.create_stream()
    stream.accept_waveform(rate, samples)
    recognizer.decode_stream(stream)
    result = stream.result

    tokens = [str(t).strip() for t in getattr(result, "tokens", []) or []]
    starts = [float(x) for x in getattr(result, "timestamps", []) or []]
    if not tokens or len(tokens) != len(starts):
        return []

    words: list[dict[str, Any]] = []
    for index, (token, begin) in enumerate(zip(tokens, starts)):
        if not token:
            continue
        following = starts[index + 1] if index + 1 < len(starts) else begin + tail
        gap = following - begin
        finish = min(following, begin + tail) if gap > tail else following
        if finish <= begin:
            finish = begin + 0.08
        words.append({"word": token, "start": round(begin, 3), "end": round(finish, 3)})
    return words


def asr_cues_by_pause(
    words: list[dict[str, Any]],
    config: dict[str, Any],
    min_pause: float = 0.45,
    min_chars: int = 3,
) -> list[dict[str, Any]]:
    """停顿优先分句，用于不带标点的 ASR 输出（SenseVoice）。

    现有 asr_cues 按字数硬切，在单行 10 字限制下会切出单字字幕
    （实测 21 条里 5 条是「子」「芬」「人」「妈」「行」）。这里改成四步：
    1. 按 >= min_pause 的真实停顿切原子段；
    2. 段内仍超宽的，在段内最长停顿处再切，切点尽量靠近等分位置；
    3. 把过短片段并入相邻片段，前提是合并后不超宽、且中间没有长停顿；
    4. 消除相邻字幕的时间重叠。

    实测同一素材：22 条、0 单字、0 超宽、0 重叠，平均 6.3 字。
    """
    line = max(1, int(config.get("line_max_chars", 10)))
    kept = [w for w in words if str(w.get("word", "")).strip()]
    tokens = [str(w["word"]).strip() for w in kept]
    starts = [float(w["start"]) for w in kept]
    total = len(tokens)
    if not total:
        return []

    def text_of(a: int, b: int) -> str:
        result = ""
        for token in tokens[a:b]:
            if result[-1:].isascii() and result[-1:].isalnum() and token[0].isascii() and token[0].isalnum():
                result += " "
            result += token
        return result

    def size_of(a: int, b: int) -> int:
        return len(normalize_text(text_of(a, b)))

    # 1) 原子段
    atoms: list[list[int]] = []
    begin = 0
    for index in range(1, total):
        if starts[index] - starts[index - 1] >= min_pause:
            atoms.append([begin, index])
            begin = index
    atoms.append([begin, total])

    # 2) 段内超宽再切：按**字数**等分（不是 token 数），切点优先落在最长停顿上
    def split(segment: list[int]) -> list[list[int]]:
        a, b = segment
        length = size_of(a, b)
        if length <= line:
            return [segment]
        pieces = -(-length // line)
        target = length / pieces
        # 每个候选切点左侧的字数
        left_size = {i: size_of(a, i) for i in range(a + 1, b)}
        low = max(a + 1, next((i for i in sorted(left_size) if left_size[i] >= target - 3), a + 1))
        high = min(b - 1, next((i for i in sorted(left_size, reverse=True) if left_size[i] <= target + 3), b - 1))
        if low > high:
            return [segment]
        best = max(range(low, high + 1),
                   key=lambda i: (starts[i] - starts[i - 1], -abs(left_size[i] - target)))
        return split([a, best]) + split([best, b])

    parts: list[list[int]] = []
    for segment in atoms:
        parts.extend(split(segment))

    # 3) 合并过短片段：先试向前并，不行再试向后并
    merged: list[list[int]] = []
    for a, b in parts:
        if merged:
            pa, pb = merged[-1]
            close_in_time = starts[a] - starts[pb - 1] < 1.2
            fits = size_of(pa, b) <= line
            if close_in_time and fits and min(size_of(a, b), size_of(pa, pb)) < min_chars:
                merged[-1] = [pa, b]
                continue
        merged.append([a, b])

    # 3b) 仍过短的片段并入下一段（上一段已放不下时）
    index = 0
    while index < len(merged) - 1:
        a, b = merged[index]
        na, nb = merged[index + 1]
        if size_of(a, b) < min_chars and size_of(a, nb) <= line and starts[na] - starts[b - 1] < 1.2:
            merged[index:index + 2] = [[a, nb]]
            continue
        index += 1

    cues: list[dict[str, Any]] = []
    for a, b in merged:
        if a >= b:
            continue
        cues.append({
            "text": text_of(a, b),
            "start": starts[a],
            "end": float(kept[b - 1]["end"]),
            "source": "asr_word",
            "confidence": "matched",
        })

    # 4) 消除重叠
    for index in range(len(cues) - 1):
        if cues[index]["end"] > cues[index + 1]["start"]:
            cues[index]["end"] = max(cues[index]["start"] + 0.2, cues[index + 1]["start"] - 0.02)
    return cues


def has_audible_samples(wav: Path) -> bool:
    """只筛除全程接近数字静音的单声道 PCM，不把音乐或底噪当成人声判定依据。"""
    import wave
    import numpy as np

    with wave.open(str(wav), "rb") as audio:
        while block := audio.readframes(32000):
            samples = np.frombuffer(block, dtype="<i2")
            if samples.size and (samples.max() > 8 or samples.min() < -8):
                return True
    return False


def simplified_chinese(text: str) -> str:
    """Windows 本机的繁转简映射，仅用于机器识别的字幕。"""
    import sys
    if sys.platform != "win32":
        return text
    import ctypes
    convert = ctypes.windll.kernel32.LCMapStringW
    # zh-CN, LCMAP_SIMPLIFIED_CHINESE；以 NUL 结尾也能正确处理代理对。
    size = convert(0x0804, 0x02000000, text, -1, None, 0)
    if not size:
        return text
    result = ctypes.create_unicode_buffer(size)
    return result.value if convert(0x0804, 0x02000000, text, -1, result, size) else text


# ---------------------------------------------------------------- 单调对齐核心


def detect_speech_regions(
    wav_path: str | Path,
    min_region: float = 0.30,
    rel_threshold: float = 0.12,
) -> list[tuple[float, float]]:
    """从音轨里找出实际有声音的区间，用于给未命中的台词定位。

    只看能量起伏，不判断内容。音乐底噪也会算进来，但相比把字幕摆在静音里，
    落在有声区间始终更接近真实说话位置。
    """
    import wave

    path = Path(wav_path)
    if not path.exists():
        return []
    try:
        with wave.open(str(path), "rb") as handle:
            rate = handle.getframerate()
            channels = handle.getnchannels()
            width = handle.getsampwidth()
            frames = handle.readframes(handle.getnframes())
    except Exception:  # noqa: BLE001
        return []

    if width != 2:
        return []
    import numpy as np

    data = np.frombuffer(frames, dtype=np.int16)
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    if data.size == 0 or rate <= 0:
        return []

    hop = max(1, int(rate * 0.02))  # 20ms
    usable = (data.size // hop) * hop
    if usable == 0:
        return []
    frames_energy = np.sqrt(
        np.mean(np.square(data[:usable].astype(np.float32).reshape(-1, hop)), axis=1)
    )
    if frames_energy.size == 0:
        return []

    peak = float(np.percentile(frames_energy, 95))
    floor = float(np.percentile(frames_energy, 10))
    if peak <= 0:
        return []
    threshold = max(floor * 1.8, peak * rel_threshold)
    if threshold <= 0:
        return []

    loud = frames_energy >= threshold
    regions: list[tuple[float, float]] = []
    index = 0
    total = len(loud)
    while index < total:
        if not loud[index]:
            index += 1
            continue
        start = index
        while index < total and loud[index]:
            index += 1
        begin = start * 0.02
        finish = index * 0.02
        if finish - begin >= min_region:
            regions.append((round(begin, 3), round(finish, 3)))
    return regions


def _map_virtual_to_real(
    position: float, regions: list[tuple[float, float]]
) -> float:
    """把「有声时间轴」上的位置映射回真实时间，自动跳过静音。"""
    remaining = position
    for start, end in regions:
        span = end - start
        if remaining <= span:
            return start + remaining
        remaining -= span
    return regions[-1][1] if regions else position


def _refine_adjacent_boundaries(
    matched_ranges: dict[int, tuple[float, float]],
    first_pair: dict[int, tuple[int, int]],
    last_pair: dict[int, tuple[int, int]],
    char_to_cue: list[int],
    char_to_word: list[int],
    words: list[dict[str, Any]],
    gap_limit: float = 0.7,
) -> int:
    """相邻两条都命中时，把被截断的边界补回真实词边界。

    difflib 只能匹配完全相同的字。同音字、繁简差异（脚本「长辈」对 ASR「照卑」）
    会让一条台词只钉住前半句，边界停在半个词之前，表现为字幕提前消失。

    这里把两条之间「脚本未命中的字」与「ASR 未命中的字」按字数比例重新分配，
    让前一条的终点、后一条的起点都落在真实词上。中间隔着超过 gap_limit 的静音
    就停手，不会把字幕拉进无声段。
    """
    order = sorted(matched_ranges)
    refined = 0

    for position in range(len(order) - 1):
        left = order[position]
        right = order[position + 1]
        if right != left + 1:
            continue
        left_pair = last_pair.get(left)
        right_pair = first_pair.get(right)
        if left_pair is None or right_pair is None:
            continue
        left_a, left_b = left_pair
        right_a, right_b = right_pair
        if right_a <= left_a + 1 or right_b <= left_b + 1:
            continue

        tail = sum(1 for a in range(left_a + 1, right_a) if char_to_cue[a] == left)
        head = sum(1 for a in range(left_a + 1, right_a) if char_to_cue[a] == right)
        if tail <= 0 and head <= 0:
            continue

        # 只取连续语音里的 ASR 字：中间隔着静音就不跨过去
        usable: list[int] = []
        previous_end = float(words[char_to_word[left_b]]["end"])
        for b in range(left_b + 1, right_b):
            word = words[char_to_word[b]]
            if float(word["start"]) - previous_end > gap_limit:
                break
            usable.append(b)
            previous_end = max(previous_end, float(word["end"]))
        if not usable:
            continue

        count = len(usable)
        if tail > 0 and head > 0:
            give = int(round(count * tail / (tail + head)))
            if count >= 2:
                give = min(max(give, 1), count - 1)
            else:
                give = 1 if tail >= head else 0
        elif tail > 0:
            give = count
        else:
            give = 0

        if tail > 0 and give > 0:
            word = words[char_to_word[usable[give - 1]]]
            start, end = matched_ranges[left]
            matched_ranges[left] = (start, max(end, float(word["end"])))
            refined += 1
        if head > 0 and give < count:
            word = words[char_to_word[usable[give]]]
            start, end = matched_ranges[right]
            matched_ranges[right] = (min(start, float(word["start"])), end)
            refined += 1

    return refined


def _character_timestamps(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """词内按字符分配时间，避免跨两行的同一个词把两行都钉在整个词上。

    这是词内边界的近似值，不是额外识别出的逐字时间；完整词的起止保持不变。
    """
    result: list[dict[str, Any]] = []
    for word in words:
        text = normalize_text(str(word["word"]))
        start, end = float(word["start"]), float(word["end"])
        if not text or end <= start:
            continue
        step = (end - start) / len(text)
        for index, char in enumerate(text):
            result.append({"word": char, "start": start + step * index,
                           "end": start + step * (index + 1)})
    return result


def align_plain_cues(
    cues: list[dict[str, Any]],
    words: list[dict[str, Any]],
    speech_regions: list[tuple[float, float]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """把用户台词的「文本」放到 ASR 词流测到的「时间」上。

    算法：
    1. 拼接用户台词为单一字符串，记录每个字符属于哪条 cue
    2. 拼接 ASR 词为单一字符串，记录每个字符属于哪个词
    3. difflib 匹配（对识别错字、多字、漏字有容错），匹配键为无声调拼音，
       繁简与同音差异不再算作不匹配
    4. 每条 cue 取其匹配到的 ASR 字符区间对应的词时间戳
    5. 相邻两条都命中时，把边界补回真实词边界
    6. 完全没匹配上的 cue 用相邻 cue 线性插值兜底，并标记 warning

    返回 (aligned_cues, alignment_info)
    """
    if not cues:
        return [], {"method": "none", "matched": 0, "total": 0, "warnings": []}

    if not words:
        # 无 ASR 词流：无法定时，均分兜底并明确警告
        warnings = ["无词级时间戳 无法按语音定时 已按字数均分兜底"]
        aligned = _fallback_even(cues, 0.0, 0.0, warnings)
        return aligned, {"method": "fallback_even", "matched": 0, "total": len(cues), "warnings": warnings}

    asr_word_count = len(words)
    words = _character_timestamps(words)

    # 1. 用户文本流 + 字符 -> cue 索引
    script_parts: list[str] = []
    char_to_cue: list[int] = []
    for idx, cue in enumerate(cues):
        norm = normalize_text(str(cue["text"]))
        script_parts.append(norm)
        char_to_cue.extend([idx] * len(norm))
    script_stream = "".join(script_parts)

    # 2. ASR 文本流 + 字符 -> 词索引
    asr_parts: list[str] = []
    char_to_word: list[int] = []
    for idx, word in enumerate(words):
        norm = normalize_text(str(word["word"]))
        asr_parts.append(norm)
        char_to_word.extend([idx] * len(norm))
    asr_stream = "".join(asr_parts)

    warnings: list[str] = []
    if not PINYIN_AVAILABLE:
        warnings.append("未安装 pypinyin 已退回字面匹配 繁简与同音字会漏匹配")
    matched_ranges: dict[int, tuple[float, float]] = {}
    matched_chars: dict[int, int] = {}
    # 记录每条台词命中区间在两个字符流上的首尾位置，边界回补要用
    first_pair: dict[int, tuple[int, int]] = {}
    last_pair: dict[int, tuple[int, int]] = {}

    if script_stream and asr_stream:
        # 匹配键：汉字取拼音，其余取自身。繁简差异（妈/媽）与同音字（血/戲）因此能对上
        script_keys = [match_key(ch) for ch in script_stream]
        asr_keys = [match_key(ch) for ch in asr_stream]
        matcher = difflib.SequenceMatcher(None, script_keys, asr_keys, autojunk=False)
        blocks = matcher.get_matching_blocks()
        # 块: (a_index, b_index, size)，size==0 是哨兵
        for a_idx, b_idx, size in blocks:
            if size <= 0:
                continue
            for offset in range(size):
                cue_idx = char_to_cue[a_idx + offset]
                word_idx = char_to_word[b_idx + offset]
                pair = (a_idx + offset, b_idx + offset)
                if cue_idx not in first_pair:
                    first_pair[cue_idx] = pair
                last_pair[cue_idx] = pair
                existing = matched_ranges.get(cue_idx)
                word = words[word_idx]
                if existing is None:
                    matched_ranges[cue_idx] = (word["start"], word["end"])
                else:
                    matched_ranges[cue_idx] = (
                        min(existing[0], word["start"]),
                        max(existing[1], word["end"]),
                    )
                matched_chars[cue_idx] = matched_chars.get(cue_idx, 0) + 1

    # 弱匹配剔除：只命中文中零星的「我」「你」这类常用字，不能当作时间锚点。
    # 否则一条台词会被一个孤立字钉死在错误的位置，比不匹配更糟。
    weak: list[int] = []
    for idx in list(matched_ranges):
        total_chars = len(normalize_text(str(cues[idx]["text"])))
        need = 2 if total_chars >= 3 else 1
        if matched_chars.get(idx, 0) < need:
            weak.append(idx)
    for idx in weak:
        matched_ranges.pop(idx, None)
    if weak:
        warnings.append(f"{len(weak)} 条台词仅零星命中常用字 未作为时间锚点")

    # 2.5 边界回补：相邻两条都命中时，把边界补回真实词边界
    refined = _refine_adjacent_boundaries(
        matched_ranges, first_pair, last_pair, char_to_cue, char_to_word, words
    )
    if refined:
        warnings.append(f"{refined} 处相邻字幕边界已按语音补齐")

    if not matched_ranges:
        raise ValueError("台词未能匹配到语音，请核对台词与视频是否对应")

    # 3. 组装结果；未匹配的用相邻锚点插值
    aligned: list[dict[str, Any]] = []
    anchors = sorted(matched_ranges.items())
    for idx, cue in enumerate(cues):
        skip = bool(cue.get("skip"))
        if idx in matched_ranges:
            start, end = matched_ranges[idx]
            aligned.append(
                {
                    "text": str(cue["text"]),
                    "start": round(start, 3),
                    "end": round(end, 3),
                    "source": "asr_word_aligned",
                    "confidence": "matched",
                    "match_ratio": round(matched_chars.get(idx, 0) / max(1, len(normalize_text(str(cue['text'])))), 3),
                    "skip": skip,
                }
            )
        else:
            aligned.append(
                {
                    "text": str(cue["text"]),
                    "start": None,
                    "end": None,
                    "source": "unmatched",
                    "confidence": "low",
                    "skip": skip,
                }
            )

    # 4. 插值未匹配条目
    _interpolate_unmatched(aligned, anchors, speech_regions, words)

    # 5. 单调化 + 最短时长保护
    _enforce_monotonic(aligned, warnings)

    matched_count = sum(1 for c in aligned if c["confidence"] == "matched")
    if matched_count < len(cues):
        warnings.append(f"{len(cues) - matched_count} 条台词未直接命中语音 已用相邻时间插值 建议校对")

    return aligned, {
        "method": "asr_word_monotonic",
        "match_mode": "pinyin" if PINYIN_AVAILABLE else "char",
        "matched": matched_count,
        "total": len(cues),
        "asr_words": asr_word_count,
        "warnings": warnings,
    }


def needs_script_retry(cues: list[dict[str, Any]]) -> bool:
    return any(c.get('confidence') == 'low' or float(c.get('match_ratio', 1)) < 0.6 for c in cues)


def refine_with_hinted_words(
    parsed: list[dict[str, Any]],
    aligned: list[dict[str, Any]],
    info: dict[str, Any],
    hinted_words: list[dict[str, Any]],
    speech_regions: list[tuple[float, float]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """只修补漏识/弱命中，保留可靠的原始时间锚点。

    带提示的识别也会漏字或幻觉，因此不能整段替换；候选必须字面/拼音命中，
    命中比例提高，而且完全落在相邻可靠对白之间。仍不确定的条目继续保留提示。
    """
    candidates, _ = align_plain_cues(parsed, hinted_words, speech_regions)
    result = [dict(c) for c in aligned]
    targets = {i for i, c in enumerate(aligned) if needs_script_retry([c])}
    recovered = 0
    for index in sorted(targets):
        original, candidate = aligned[index], candidates[index]
        if candidate.get('confidence') != 'matched':
            continue
        ratio = float(candidate.get('match_ratio', 0))
        if ratio < 0.6 or ratio <= float(original.get('match_ratio', 0)):
            continue
        left = next((i for i in range(index - 1, -1, -1) if i not in targets), None)
        right = next((i for i in range(index + 1, len(aligned)) if i not in targets), None)
        lower = float(aligned[left]['end']) if left is not None else 0.0
        upper = float(aligned[right]['start']) if right is not None else float('inf')
        if float(candidate['start']) < lower - 0.02 or float(candidate['end']) > upper + 0.02:
            continue
        # 不让一次补识别占满音乐或静音，粗略排除不合理的阅读速度。
        span = float(candidate['end']) - float(candidate['start'])
        chars = max(1, len(normalize_text(candidate['text'])))
        if span <= 0 or chars / span > 18 or span > max(3.0, chars * 0.8):
            continue
        result[index] = {**candidate, 'source': 'asr_script_retry'}
        recovered += 1
    # 局部候选之间也必须顺序一致；冲突时整个补识别不应用，保留原稿。
    if any(a['end'] > b['start'] + 0.02 for a, b in zip(result, result[1:])):
        return aligned, {**info, 'retry_recovered': 0}
    updated = dict(info)
    updated['matched'] = sum(c.get('confidence') == 'matched' for c in result)
    updated['retry_recovered'] = recovered
    updated['warnings'] = [w for w in info.get('warnings', []) if '条台词未直接命中语音' not in w]
    if recovered:
        updated['warnings'].append(f'{recovered} 条台词已用带台词提示的本地识别补齐')
    missing = sum(c.get('confidence') != 'matched' for c in result)
    if missing:
        updated['warnings'].append(f'{missing} 条台词未直接命中语音 已用相邻时间插值 建议校对')
    return result, updated


def _fallback_even(
    cues: list[dict[str, Any]],
    start: float,
    end: float,
    warnings: list[str],
) -> list[dict[str, Any]]:
    """兜底：按字数比例均分。仅在无 ASR 能力时使用。"""
    if not cues:
        return []
    weights = [max(len(normalize_text(str(c["text"]))), 1) for c in cues]
    total = sum(weights)
    span = max(end - start, 1.0)
    cursor = start
    result: list[dict[str, Any]] = []
    for cue, weight in zip(cues, weights):
        width = span * weight / total
        result.append(
            {
                "text": str(cue["text"]),
                "start": round(cursor, 3),
                "end": round(min(cursor + width, end), 3),
                "source": "fallback_even",
                "confidence": "low",
            }
        )
        cursor += width
    return result


def _interpolate_unmatched(
    aligned: list[dict[str, Any]],
    anchors: list[tuple[int, tuple[float, float]]],
    speech_regions: list[tuple[float, float]] | None = None,
    words: list[dict[str, Any]] | None = None,
) -> None:
    """补上未匹配 cue 的时间。

    优先落在「实际有声区间」内并按字数分配，避免把字幕铺进静音段；
    没有可用区间时才退回按索引线性插值。
    """
    if not anchors:
        return
    anchor_map = dict(anchors)
    positions = [idx for idx, _ in anchors]

    runs: list[tuple[int, int | None, list[int]]] = []
    for order, left in enumerate(positions):
        right = positions[order + 1] if order + 1 < len(positions) else None
        stop = right if right is not None else len(aligned)
        run = [i for i in range(left + 1, stop) if aligned[i]["start"] is None]
        if run:
            runs.append((left, right, run))
    head = [i for i in range(0, positions[0]) if aligned[i]["start"] is None]
    if head:
        runs.insert(0, (-1, positions[0], head))

    for left, right, run in runs:
        left_end = anchor_map[left][1] if left >= 0 else 0.0
        right_start = anchor_map[right][0] if right is not None else None

        # 优先使用两侧锚点之间未被占用的 ASR 时间。能量检测也会把背景音乐
        # 当作有声区间，单靠它插值可能把漏识的一句摆到说话前一两秒。
        remaining = []
        for word in words or []:
            start = max(left_end, float(word["start"]))
            end = float(word["end"])
            if right_start is not None:
                end = min(end, right_start)
            if end <= start:
                continue
            if remaining and start - remaining[-1][1] <= 0.25:
                remaining[-1] = (remaining[-1][0], max(remaining[-1][1], end))
            else:
                remaining.append((start, end))
        # 只剩零星识别词时，它们不足以容纳整段漏识对白，继续用能量区间兜底。
        # 例如漏了十几个字却只识别到一个词，不能把整段挤到这一个词的时间里。
        expected_chars = sum(max(1, len(normalize_text(str(aligned[i]['text'])))) for i in run)
        if sum(e - s for s, e in remaining) < max(0.25, expected_chars / 14.0):
            remaining = []
        regions = remaining or speech_regions
        if regions:
            slots = [
                (max(left_end, s), min(right_start, e) if right_start is not None else e)
                for s, e in regions
                if e > left_end and (right_start is None or s < right_start)
            ]
            slots = [(s, e) for s, e in slots if e - s >= 0.25]
            total_speech = sum(e - s for s, e in slots)
            if slots and total_speech >= (0.25 if remaining else 0.4):
                weights = []
                for index in run:
                    chars = len(normalize_text(str(aligned[index].get("text", ""))))
                    weights.append(max(1, chars))
                total_weight = sum(weights)

                # 按字数比例算出每条在「有声时间轴」上的位置，再落到具体语音段。
                # 一条字幕只放进一个语音段，绝不跨过静音，否则又会出现"字幕挂在无声处"。
                slot_index: list[list[int]] = [[] for _ in slots]
                cursor = 0.0
                for index, weight in zip(run, weights):
                    begin = cursor / total_weight * total_speech
                    finish = (cursor + weight) / total_weight * total_speech
                    cursor += weight
                    middle = (begin + finish) / 2
                    walked = 0.0
                    target = len(slots) - 1
                    for position, (start, end) in enumerate(slots):
                        walked += end - start
                        if middle <= walked:
                            target = position
                            break
                    slot_index[target].append(index)

                for position, members in enumerate(slot_index):
                    if not members:
                        continue
                    start, end = slots[position]
                    group_weight = sum(weights[run.index(i)] for i in members) or 1
                    edge = start
                    for index in members:
                        share = (end - start) * weights[run.index(index)] / group_weight
                        # 该条实际需要的时长；分配到的更长时不要硬撑，
                        # 否则一个字会被拉成一点几秒，看着像卡住
                        chars = weights[run.index(index)]
                        need = max(0.4, chars / 11.0)
                        piece = min(share, need) if share > need else share
                        aligned[index].update(
                            start=round(edge, 3),
                            end=round(min(end, edge + max(piece, min(0.12, share))), 3),
                            source="interpolated_speech",
                        )
                        edge += piece
                continue

        span = (right_start - left_end) / (len(run) + 1) if right_start is not None else 1.0
        cursor = left_end
        for offset, index in enumerate(run, 1):
            start = left_end + span * offset if right_start is not None else cursor
            width = max(span, 0.5) if right_start is not None else 0.9
            aligned[index].update(
                start=round(start, 3),
                end=round(start + width, 3),
                source="interpolated",
            )
            cursor = start + width


def _enforce_monotonic(aligned: list[dict[str, Any]], warnings: list[str]) -> None:
    """保证时间单调、时长不小于 0.12s、不重叠。"""
    min_duration = 0.12
    cursor = 0.0
    for cue in aligned:
        start = cue.get("start")
        end = cue.get("end")
        if start is None or end is None:
            continue
        if start < cursor:
            start = cursor
        if end - start < min_duration:
            end = start + min_duration
        cue["start"] = round(start, 3)
        cue["end"] = round(end, 3)
        cursor = end


# ---------------------------------------------------------------- 分段时间码换算


def clip_output_starts(durations: list[float], transition: float) -> list[float]:
    """计算每段在拼接输出时间轴上的起点（xfade 重叠 transition 秒）。"""
    starts: list[float] = []
    cursor = 0.0
    for index, duration in enumerate(durations):
        starts.append(round(cursor, 3))
        cursor += duration - (transition if index < len(durations) - 1 else 0.0)
    return starts


def apply_clip_offsets(
    cues: list[dict[str, Any]],
    clip_starts: list[float],
    warnings: list[str],
) -> list[dict[str, Any]]:
    """把 clipN 相对时间码换算成输出时间轴全局时间码。"""
    result: list[dict[str, Any]] = []
    for cue in cues:
        clip_no = int(cue.get("clip", 1))
        if clip_no < 1 or clip_no > len(clip_starts):
            warnings.append(f"台词指定的片段 {clip_no} 超出实际片段数 已按第一段处理")
            clip_no = 1
        offset = clip_starts[clip_no - 1]
        result.append(
            {
                "text": cue["text"],
                "start": round(float(cue["start"]) + offset, 3),
                "end": round(float(cue["end"]) + offset, 3),
                "source": "script_clip_timecode",
                "confidence": "exact",
                "skip": bool(cue.get("skip")),
            }
        )
    return result


def mark_skip_by_ranges(
    cues: list[dict[str, Any]],
    ranges: list[tuple[float, float]],
) -> list[dict[str, Any]]:
    """把落在指定时间区间内的字幕标记为「画面已有字幕，不烧录」。

    用于按片段跳过：某些片段原视频自带字幕，这段时间内我们的字幕不烧。
    归属按字幕中点判定，避免横跨片段交界的那一句被误判。
    字幕仍然参与对齐与质检，只是不写进 SRT、不烧录。
    """
    if not ranges:
        return cues
    for cue in cues:
        start = cue.get("start")
        end = cue.get("end")
        if start is None or end is None:
            continue
        mid = (float(start) + float(end)) / 2
        if any(low <= mid < high for low, high in ranges):
            cue["skip"] = True
            # 标记来源：校对面板据此默认隐藏这类行，避免用户重复核对片段自带字幕。
            # 用户手动点「不要」的行不带此标记，仍会显示。
            cue["skip_reason"] = "clip"
    return cues


# ---------------------------------------------------------------- 机械质检（P2）


def apply_subtitle_lead(
    cues: list[dict[str, Any]],
    lead: float,
    min_duration: float = 0.35,
) -> list[dict[str, Any]]:
    """字幕整体提前出现，让人眼在语音起始前读到第一个字。

    只提前起点、保留终点：字幕早出但不早退，读完不会突然消失。
    三重边界保护：
    - 不早于 0
    - 不早于上一条结束（否则两条字幕会同时压在画面上）
    - 至少保留 min_duration 的显示时长
    """
    if lead <= 0:
        return cues

    result: list[dict[str, Any]] = []
    previous_end = 0.0
    for cue in cues:
        updated = dict(cue)
        start = float(cue.get("start") or 0.0)
        end = float(cue.get("end") or 0.0)
        new_start = max(0.0, start - lead, previous_end)
        # 提前后不能挤掉最小时长，挤掉就放弃这一条的提前量
        if end - new_start < min_duration:
            new_start = start
        updated["start"] = round(new_start, 3)
        updated["end"] = round(end, 3)
        previous_end = updated["end"]
        result.append(updated)
    return result


def retime_short_cues(
    cues: list[dict[str, Any]],
    cps_target: float = 11.0,
    min_duration: float = 0.35,
    gap: float = 0.02,
    max_extension: float = 0.12,
) -> tuple[list[dict[str, Any]], int]:
    """把过短的字幕拉长到可读时长，文本与顺序都不动。

    保留语音起点，只在句尾补少量阅读时间，不向前借用上一句的说话时间。
    无法在限额内达到阅读目标时保留短句，由质检提示，不挪动下一句。
    """
    result = [dict(c) for c in cues]
    total = len(result)
    adjusted = 0

    for index, cue in enumerate(result):
        chars = len(normalize_text(str(cue.get("text", ""))))
        if chars == 0:
            continue
        need = max(min_duration, chars / cps_target)
        if float(cue["end"]) - float(cue["start"]) >= need:
            continue

        original_end = float(cue["end"])
        # 向后延伸，留出与下一条的间隙，并限制停留在静音中的时间。
        limit = (
            float(result[index + 1]["start"]) - gap
            if index + 1 < total
            else float("inf")
        )
        target_end = min(float(cue["start"]) + need, limit,
                         original_end + max(0.0, max_extension))
        if target_end > float(cue["end"]):
            cue["end"] = round(target_end, 3)

        if float(cue["end"]) > original_end + 0.0005:
            adjusted += 1

    return result, adjusted


def repair_cues(
    cues: list[dict[str, Any]],
    duration: float,
    min_gap: float = 0.02,
    min_duration: float = 0.3,
) -> tuple[list[dict[str, Any]], list[str]]:
    """出片前的自动修复：只修时间，不动文本与顺序。

    处理三类可确定修复的问题：
    - 超出片长：把终点裁到片长内
    - 与上一条重叠：优先裁掉上一条多占的句尾，保留下一条语音起点
    - 起点晚于片长：裁到片尾前一小段，避免完全不显示
    无法修复的（台词与语音对不上、覆盖率过低）不在这里处理。
    """
    notes: list[str] = []
    result = [dict(c) for c in cues]
    limit = float(duration)

    for index, cue in enumerate(result):
        start = float(cue.get("start") or 0.0)
        end = float(cue.get("end") or 0.0)
        if limit > 0 and start >= limit:
            start = max(0.0, limit - min_duration)
            end = limit
            notes.append(f"「{cue.get('text')}」起点超出片长，已移到片尾")
        elif limit > 0 and end > limit:
            end = limit
            notes.append(f"「{cue.get('text')}」终点超出片长，已裁到片尾")
        if end - start < min_duration:
            end = start + min_duration
            if index + 1 < len(result):
                next_start = float(result[index + 1].get("start") or 0.0)
                if next_start > start:
                    end = min(end, next_start)
            if limit > 0:
                end = min(end, limit)
        cue["start"] = round(start, 3)
        cue["end"] = round(end, 3)

    # 重叠：优先保留语音起点
    for index in range(1, len(result)):
        previous_end = float(result[index - 1]["end"])
        current_start = float(result[index]["start"])
        if current_start < previous_end:
            # 起点是语音锚点，优先裁掉上一句多占的尾巴，避免后续逐句顺延。
            if current_start - float(result[index - 1]["start"]) >= 0.12:
                result[index - 1]["end"] = round(current_start, 3)
                notes.append(f"「{result[index - 1].get('text')}」句尾与下一条重叠，已裁齐")
                continue
            new_start = previous_end + min_gap
            if float(result[index]["end"]) - new_start >= min_duration:
                result[index]["start"] = round(new_start, 3)
                notes.append(f"「{result[index].get('text')}」与上一条重叠，已顺延")

    return result, notes


def quality_check(
    cues: list[dict[str, Any]],
    words: list[dict[str, Any]],
    transition_windows: list[tuple[float, float]],
    config: dict[str, Any],
    duration: float,
    align_info: dict[str, Any] | None = None,
    speech_regions: list[tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """七项机械质检，返回报告。

    - speech_hit: cue 时间窗内是否有 ASR 词命中
    - density: 过短 cue / 过密间隔 / 单行超宽
    - too_fast: 阅读速度超过舒适上限
    - too_long: 单条字幕停留过久（通常意味着台词与语音没对上）
    - beyond_duration: 字幕超出片长
    - overlap: 与上一条字幕重叠
    - low_match: 台词与语音的整体命中率过低
    - low_coverage: 字幕覆盖率过低（台词条数明显不足）

    说明：命中率低时对齐算法会把整段台词硬铺到全片，表现为个别字幕停留十几秒。
    """
    min_duration = float(config.get("cue_min_duration", 0.35))
    min_gap = float(config.get("cue_min_gap", 0.10))
    max_cps = float(config.get("cue_max_cps", 9.0))
    max_hold = float(config.get("cue_max_hold", 7.0))
    min_match_rate = float(config.get("min_match_rate", 0.8))
    min_coverage = float(config.get("min_subtitle_coverage", 0.4))
    # 单行容量由字号与画面尺寸决定；超宽时允许折行，质检只作提示。
    max_chars = int(config.get("line_max_chars", config.get("cue_max_chars", 10)))

    issues: list[dict[str, Any]] = []
    total = len(cues)

    for index, cue in enumerate(cues):
        start = float(cue.get("start", 0.0) or 0.0)
        end = float(cue.get("end", 0.0) or 0.0)
        text = str(cue.get("text", ""))

        # 1. 语音命中
        hit = False
        if words:
            for word in words:
                if word["end"] < start:
                    continue
                if word["start"] > end:
                    break
                hit = True
                break
        if words and not hit:
            # 能量检测到有声、只是没被识别成词（叹气、轻声、被音乐盖住）时不算错位
            if speech_regions and any(
                start < region_end and end > region_start
                for region_start, region_end in speech_regions
            ):
                hit = True
        if words and not hit:
            # 长时间窗内完全没有语音，通常不是对齐错位，而是视频里本来就没有这句对白
            # （台词版本比视频多、或视频被剪短）。这种情况不拦出片，但要明确提示。
            stuck = (end - start) >= 1.5
            issues.append(
                {
                    "level": "medium" if stuck else "high",
                    "type": "no_speech",
                    "cue": index + 1,
                    "detail": (
                        f"时间窗 {start:.2f}-{end:.2f}s 内未检测到语音"
                        + ("，视频里可能没有这句对白" if stuck else "")
                    ),
                    "start": start,
                    "end": end,
                }
            )

        # 2. 时长与密度
        if 0 < end - start < min_duration:
            issues.append(
                {
                    "level": "medium",
                    "type": "short_cue",
                    "cue": index + 1,
                    "detail": f"字幕时长 {end - start:.2f}s 短于 {min_duration}s",
                    "start": start,
                    "end": end,
                }
            )
        # 按行显示：一行 txt 对应一条字幕，强制单行、不折行。超过单行容量的行
        # 不再折成两行，而是按原字号溢出画面两侧，所以要明确提示。
        char_count = len(normalize_text(text))
        if char_count > max_chars:
            issues.append(
                {
                    "level": "medium" if char_count > max_chars + 2 else "low",
                    "type": "line_overflow",
                    "cue": index + 1,
                    "detail": f"{char_count} 字 超过单行 {max_chars} 字 字幕不折行会溢出画面两侧 建议把这一行拆成两条",
                    "start": start,
                    "end": end,
                }
            )
        if index + 1 < total:
            next_start = float(cues[index + 1].get("start", 0.0) or 0.0)
            if 0 <= next_start - end < min_gap:
                issues.append(
                    {
                        "level": "low",
                        "type": "dense",
                        "cue": index + 1,
                        "detail": f"与下一条间隔 {next_start - end:.2f}s 过小",
                        "start": start,
                        "end": end,
                    }
                )

        # 3. 阅读速度：中文字幕的舒适上限约 9 字/秒，超过则来不及看
        duration_s = end - start
        if duration_s > 0:
            cps = len(normalize_text(text)) / duration_s
            if cps > max_cps:
                issues.append(
                    {
                        "level": "high",
                        "type": "too_fast",
                        "cue": index + 1,
                        "detail": f"阅读速度 {cps:.1f} 字/秒 超过 {max_cps} 字/秒，来不及看",
                        "start": start,
                        "end": end,
                    }
                )

        # 4. 超出片长：字幕会卡在最后一帧或被裁掉
        if duration > 0 and end > duration + 0.05:
            issues.append(
                {
                    "level": "high",
                    "type": "beyond_duration",
                    "cue": index + 1,
                    "detail": f"结束于 {end:.2f}s，超出片长 {duration:.2f}s",
                    "start": start,
                    "end": end,
                }
            )

        # 5. 与上一条重叠：两条字幕同时出现会互相压字
        if index > 0:
            previous_end = float(cues[index - 1].get("end", 0.0) or 0.0)
            if start < previous_end - 0.01:
                issues.append(
                    {
                        "level": "high",
                        "type": "overlap",
                        "cue": index + 1,
                        "detail": f"起点 {start:.2f}s 早于上一条结束 {previous_end:.2f}s",
                        "start": start,
                        "end": end,
                    }
                )

        # 6. 停留过久：单行字幕在画面上挂十几秒，通常是对齐失败把台词硬铺开了
        if duration_s > max_hold:
            issues.append(
                {
                    "level": "high",
                    "type": "too_long",
                    "cue": index + 1,
                    "detail": (
                        f"停留 {duration_s:.1f}s 超过 {max_hold}s，"
                        "通常表示该句未对上语音"
                    ),
                    "start": start,
                    "end": end,
                }
            )

        # 7. 转场边界
        for trans_start, trans_end in transition_windows:
            if start < trans_end and end > trans_start:
                issues.append(
                    {
                        "level": "medium",
                        "type": "cross_transition",
                        "cue": index + 1,
                        "detail": f"字幕跨越闪黑转场 {trans_start:.2f}-{trans_end:.2f}s",
                        "start": start,
                        "end": end,
                    }
                )
                break

    high = [i for i in issues if i["level"] == "high"]
    medium = [i for i in issues if i["level"] == "medium"]
    low = [i for i in issues if i["level"] == "low"]

    # 整体命中率：单条都"看着正常"但大量未命中时，时间轴整体不可信
    match_rate = None
    if align_info:
        matched = int(align_info.get("matched") or 0)
        total_parsed = int(align_info.get("total") or 0)
        if total_parsed > 0:
            match_rate = matched / total_parsed
            if match_rate < min_match_rate:
                issues.append(
                    {
                        "level": "high",
                        "type": "low_match",
                        "cue": 0,
                        "detail": (
                            f"台词仅 {matched}/{total_parsed} 条命中语音"
                            f"（{match_rate:.0%}），低于 {min_match_rate:.0%}，"
                            "时间轴不可信，请核对台词与视频是否对应"
                        ),
                        "start": 0.0,
                        "end": 0.0,
                    }
                )
                high.append(issues[-1])

    # 字幕覆盖率：台词条数远少于实际对白时，画面上会有大片没字幕的空白。
    # 命中率查不出这种情况（命中的那几条都是对的），只能靠覆盖率兜底。
    coverage = None
    if duration > 0 and cues:
        covered = sum(
            max(0.0, float(c.get("end") or 0) - float(c.get("start") or 0)) for c in cues
        )
        coverage = min(1.0, covered / duration)
        if coverage < min_coverage:
            issues.append(
                {
                    "level": "high",
                    "type": "low_coverage",
                    "cue": 0,
                    "detail": (
                        f"字幕只覆盖 {coverage:.0%} 的片长"
                        f"（低于 {min_coverage:.0%}），台词可能不完整"
                    ),
                    "start": 0.0,
                    "end": 0.0,
                }
            )
            high.append(issues[-1])

    return {
        "total_cues": total,
        "issue_count": len(issues),
        "high": len(high),
        "medium": len(medium),
        "low": len(low),
        "match_rate": round(match_rate, 3) if match_rate is not None else None,
        "coverage": round(coverage, 3) if coverage is not None else None,
        "issues": issues,
        "verdict": "block" if high else ("review" if medium else "pass"),
        "duration": round(duration, 3),
    }
