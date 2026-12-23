"""独立多行正文识别与操作指令隔离模块（纯标准库、无内部模块依赖）。

职责：
1. 在统一词法扫描下识别围栏代码块、成对中文引号（“”、‘’、「」、『』）、
   英文双引号（""）的多行与单行字面量正文，并兼容既有行内反引号、英文单引号、
   方括号与六角括号单行行为；
2. 逐字保留引号/代码块内部的 LF、CRLF、空行、首尾空格、标点、编号与大小写；
3. 将已可靠识别的正文与外部真实操作指令严格隔离，并保留完整原文索引，支持
   原文无损还原；
4. 对未闭合引号、孤立右引号、未闭合围栏、同类型嵌套引号歧义、跨段误配及
   跨已屏蔽区间边界等不可靠格式，显式返回结构化歧义信息，绝不吞掉外部指令
   或截断伪造正文。

设计约束：
- 仅依赖 Python 标准库，不导入 planning_guard.py / planner.py，避免循环依赖；
- 纯函数、无全局可变状态、禁止硬编码特定器件位号、测试编号或示例文案。
"""

from dataclasses import dataclass
import re
from typing import Sequence

SPAN_KIND_FENCE = "fence"
SPAN_KIND_QUOTE = "quote"
SPAN_KIND_BRACKET = "bracket"

ISSUE_UNCLOSED_QUOTE = "unclosed_quote"
ISSUE_UNMATCHED_CLOSING_QUOTE = "unmatched_closing_quote"
ISSUE_UNCLOSED_FENCE = "unclosed_fence"
ISSUE_NESTED_QUOTE_AMBIGUITY = "nested_quote_ambiguity"
ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR = "cross_segment_quote_mispair"
ISSUE_MASKED_BOUNDARY_CONFLICT = "masked_boundary_conflict"

# 既有单行方括号/六角括号尾部允许紧邻字符（与 planning_guard.py 保持一致）
_BRACKET_ALLOWED_TAIL_CHARS = frozenset(" \t\r\n，,。！？；;!?）)》>")

# 英文双引号极性判定字符集（通用标点与空白，无领域词硬编码）
_WHITESPACE_CHARS = frozenset(" \t\r\n\u3000")
_OPEN_LEFT_PUNCT = frozenset(" \t\r\n\u3000:：=（([【<《,，;；。、")
_CLOSE_RIGHT_PUNCT = frozenset(" \t\r\n\u3000,，。.;；!！?？:：)）]】>》、”’」』")
_NON_CONTENT_AFTER_OPEN = frozenset(" \t\r\n\u3000\"”’」』,，。.;；!！?？:：)）]】>》、")

# 成对非对称中文引号定义：open_char -> (close_char, style_name, display_pair)
_ASYMMETRIC_QUOTES: dict[str, tuple[str, str, str]] = {
    "“": ("”", "chinese_double_quote", "“”"),
    "‘": ("’", "chinese_single_quote", "‘’"),
    "「": ("」", "corner_bracket", "「」"),
    "『": ("』", "white_corner_bracket", "『』"),
}
_ASYMMETRIC_CLOSERS: dict[str, tuple[str, str, str]] = {
    close_ch: (open_ch, style_name, pair_label)
    for open_ch, (close_ch, style_name, pair_label) in _ASYMMETRIC_QUOTES.items()
}

# 用于检测跨行两处未闭合英文双引号时，第二处引号前是否出现通用引出/赋值语境
_INLINE_QUOTE_INTRO_BEFORE_RE = re.compile(
    r"(?:(?:追加|附加|改为|改成|替换为|替换成|写成|填成|填写|填入|更新为|设为|置为|为|是)\s*$|[：:=]\s*$)"
)
# 用于区分相邻多行英文双引号与无空格内嵌英文双引号的连接文本
_ADJACENT_QUOTE_CONNECTOR_RE = re.compile(
    r"^(?:和|与|及|以及|或|或者|还是|、|到|至|跟|同|改为|改成|换成|替换为|替换成|变为|变成|追加|接|and|or|to|vs|VS)$"
)
_CONNECTOR_OR_PUNCT_START_RE = re.compile(r"^(?:[\s,，。.;；!！?？:：)）]】>》、]|和|与|及|以及|或|或者|还是|并|且)")
_CLAUSE_BOUNDARY_CHAR_RE = re.compile(r"[，,。.;；!！?？:：=（(\n\r]")


@dataclass(frozen=True)
class ParsedLiteralSpan:
    """已可靠识别的字面量正文区间。"""

    start: int
    end: int
    body_start: int
    body_end: int
    raw: str
    inner: str
    kind: str  # "fence" | "quote" | "bracket"
    delimiter_open: str
    delimiter_close: str
    delimiter_style: str
    is_multiline: bool
    has_leading_space_before: bool = False

    def to_legacy_dict(self) -> dict[str, object]:
        """导出与 planning_guard.LiteralSpan 构造参数直接对齐的字段字典。"""
        return {
            "start": self.start,
            "end": self.end,
            "raw": self.raw,
            "inner": self.inner,
            "kind": self.kind,
            "has_leading_space_before": self.has_leading_space_before,
        }


@dataclass(frozen=True)
class LiteralSpanIssue:
    """无法可靠解析正文边界时的显式歧义或格式异常记录。"""

    code: str
    delimiter: str
    start: int
    end: int
    message: str
    snippet: str = ""


@dataclass(frozen=True)
class ExternalTextSegment:
    """位于所有已识别字面量与已屏蔽区间之外的外部原文片段。"""

    start: int
    end: int
    text: str


@dataclass(frozen=True)
class LiteralSpanExtractionResult:
    """多行/单行字面量识别与指令隔离的结构化结果。"""

    source_text: str
    spans: tuple[ParsedLiteralSpan, ...]
    issues: tuple[LiteralSpanIssue, ...]
    external_segments: tuple[ExternalTextSegment, ...]
    masked_ranges: tuple[tuple[int, int], ...]
    stripped_text: str
    placeholder_text: str

    @property
    def is_reliable(self) -> bool:
        return not self.issues

    @property
    def has_ambiguity(self) -> bool:
        return bool(self.issues)

    @property
    def issue_codes(self) -> tuple[str, ...]:
        return tuple(issue.code for issue in self.issues)

    @property
    def external_text(self) -> str:
        return "".join(seg.text for seg in self.external_segments)


def normalize_masked_ranges(
    masked_ranges: Sequence[tuple[int, int]] | None,
    text_length: int,
) -> tuple[tuple[int, int], ...]:
    """规范化已屏蔽区间：裁剪至有效范围、忽略空区间并合并重叠或首尾相接区间。"""
    if not masked_ranges or text_length <= 0:
        return ()
    cleaned: list[tuple[int, int]] = []
    for item in masked_ranges:
        if item is None or len(item) != 2:
            continue
        raw_start, raw_end = item
        if raw_start is None or raw_end is None:
            continue
        start = max(0, min(text_length, int(raw_start)))
        end = max(0, min(text_length, int(raw_end)))
        if start < end:
            cleaned.append((start, end))
    if not cleaned:
        return ()
    cleaned.sort(key=lambda pair: (pair[0], pair[1]))
    merged: list[tuple[int, int]] = [cleaned[0]]
    for start, end in cleaned[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _make_snippet(text: str, start: int, end: int, *, radius: int = 18, max_len: int = 80) -> str:
    s = max(0, start - radius)
    e = min(len(text), max(end, start + 1) + radius)
    piece = text[s:e]
    if len(piece) > max_len:
        piece = piece[: max_len - 3] + "..."
    return piece


def _is_ascii_alnum(ch: str) -> bool:
    return bool(ch) and ch.isascii() and ch.isalnum()


def _is_apostrophe_between_alnum(text: str, pos: int) -> bool:
    prev_ch = text[pos - 1] if pos > 0 else ""
    next_ch = text[pos + 1] if pos + 1 < len(text) else ""
    return _is_ascii_alnum(prev_ch) and _is_ascii_alnum(next_ch)


def _line_bounds(text: str, pos: int, seg_start: int, seg_end: int) -> tuple[int, int]:
    """返回 pos 所在行在 [seg_start, seg_end) 内的 [line_start, line_end) 边界（不含换行符）。"""
    nl_before = text.rfind("\n", seg_start, pos)
    cr_before = text.rfind("\r", seg_start, pos)
    line_start = max(seg_start, nl_before + 1, cr_before + 1)

    nl_after = text.find("\n", pos, seg_end)
    cr_after = text.find("\r", pos, seg_end)
    candidates = [c for c in (nl_after, cr_after) if c != -1]
    line_end = min(candidates) if candidates else seg_end
    return line_start, line_end


def _has_newline(text: str, start: int, end: int) -> bool:
    return ("\n" in text[start:end]) or ("\r" in text[start:end])


def _is_strict_ascii_dq_opener(text: str, pos: int) -> bool:
    prev_ch = text[pos - 1] if pos > 0 else ""
    next_ch = text[pos + 1] if pos + 1 < len(text) else ""
    if not next_ch or next_ch in _NON_CONTENT_AFTER_OPEN:
        return False
    return (prev_ch == "") or (prev_ch in _OPEN_LEFT_PUNCT)


def _is_strict_ascii_dq_closer(text: str, pos: int) -> bool:
    prev_ch = text[pos - 1] if pos > 0 else ""
    next_ch = text[pos + 1] if pos + 1 < len(text) else ""
    if not prev_ch or prev_ch in _WHITESPACE_CHARS or prev_ch == '"':
        return False
    return (next_ch == "") or (next_ch in _CLOSE_RIGHT_PUNCT)


def _is_clear_ascii_dq_closer_boundary(text: str, pos: int) -> bool:
    """判断英文双引号右侧是否处于清晰的闭合边界（结尾、空白或闭标点）。"""
    next_ch = text[pos + 1] if pos + 1 < len(text) else ""
    return (next_ch == "") or (next_ch in _CLOSE_RIGHT_PUNCT)


def _is_escaped_quote(text: str, pos: int, limit_start: int = 0) -> bool:
    """判断 pos 处的引号是否被紧邻的奇数个反斜杠转义（例如 \\\" 为转义，\\\\\" 为非转义）。"""
    backslashes = 0
    i = pos - 1
    while i >= limit_start and text[i] == "\\":
        backslashes += 1
        i -= 1
    return (backslashes % 2) == 1


def _find_unescaped_dq(text: str, start: int, end: int) -> int:
    """在 [start, end) 内查找首个未被反斜杠转义的英文双引号，找不到返回 -1。"""
    cursor = start
    while cursor < end:
        idx = text.find('"', cursor, end)
        if idx == -1:
            return -1
        if not _is_escaped_quote(text, idx, start):
            return idx
        cursor = idx + 1
    return -1


def _find_nested_ascii_dq_end(
    text: str,
    q1: int,
    q2: int,
    following: Sequence[int],
) -> int:
    """检查 (q1, q2) 与后续未转义双引号 following 是否构成不可靠的同类英文双引号嵌套。

    若判定为嵌套歧义，返回应覆盖到的最外层闭合双引号位置 q_end；否则返回 -1。
    """
    if len(following) < 2:
        return -1

    q3 = following[0]
    q4 = following[1]
    between = text[q2 + 1 : q3]
    if not between:
        # 零间隔相邻引用（如 "A1\nA2""B1\nB2"）
        return -1
    stripped_between = between.strip()
    if _ADJACENT_QUOTE_CONNECTOR_RE.match(stripped_between):
        # 显式连接词（如 "A"和"B"、"原说明;"和" / 新备注"、"旧"改为"新"）
        return -1
    if _INLINE_QUOTE_INTRO_BEFORE_RE.search(between):
        # 外部引出动词（如 "原说明;"后面追加" / 新备注"）
        return -1

    # 形态 1：清晰极性嵌套 [q1=OPEN, q2=STRICT_OPEN, q3=STRICT_CLOSE, ... q_end!=STRICT_OPEN]
    if _is_strict_ascii_dq_opener(text, q2) and _is_strict_ascii_dq_closer(text, q3):
        idx = 1
        while idx < len(following):
            cand = following[idx]
            if not _is_strict_ascii_dq_opener(text, cand):
                return cand
            if idx + 2 < len(following) and _is_strict_ascii_dq_closer(text, following[idx + 1]):
                idx += 2
                continue
            return -1
        return -1

    # 形态 2：非空格分隔的内嵌双引号（q2 不具备清晰闭合边界，且 q2..q3 为同行无子句边界的裸内嵌内容）
    if _has_newline(text, q2 + 1, q3):
        return -1
    if _is_clear_ascii_dq_closer_boundary(text, q2):
        # q2 右侧紧接空白或闭标点（如 "A" 和 "B"、"A"，改为"B"）
        return -1
    if _CLAUSE_BOUNDARY_CHAR_RE.search(between):
        # q2..q3 含子句分隔标点（如 "A"后不要修改R2，保留"B"）
        return -1

    has_ws = any(c in _WHITESPACE_CHARS for c in between)
    if has_ws and not _is_strict_ascii_dq_closer(text, q3):
        return -1

    if _is_strict_ascii_dq_opener(text, q4):
        return -1

    end_idx = 1
    q_end = q4
    while (
        not _is_clear_ascii_dq_closer_boundary(text, q_end)
        and end_idx + 2 < len(following)
        and not _has_newline(text, q_end + 1, following[end_idx + 2])
        and not _CLAUSE_BOUNDARY_CHAR_RE.search(text[q_end + 1 : following[end_idx + 1]])
    ):
        end_idx += 2
        q_end = following[end_idx]
    return q_end


def _find_line_start_fence(text: str, start: int, end: int) -> int:
    """查找 [start, end) 内位于行首的围栏代码块起始位置，找不到返回 -1。"""
    cursor = start
    while cursor < end:
        idx = text.find("```", cursor, end)
        if idx == -1:
            return -1
        line_start = max(start, text.rfind("\n", start, idx) + 1)
        if text[line_start:idx].strip() == "":
            nl = text.find("\n", idx + 3, end)
            if nl != -1:
                return idx
        cursor = idx + 3
    return -1


def _has_unbalanced_asymmetric_quotes(segment: str, *, exclude_open: str | None = None) -> bool:
    """检查多行正文内部是否存在未配对的非对称中文引号（跨界定符错配信号）。"""
    stacks: dict[str, int] = {
        open_ch: 0 for open_ch in _ASYMMETRIC_QUOTES if open_ch != exclude_open
    }
    for i, ch in enumerate(segment):
        if ch in stacks:
            stacks[ch] += 1
        elif ch in _ASYMMETRIC_CLOSERS:
            if ch == "’" and _is_apostrophe_between_alnum(segment, i):
                continue
            open_ch = _ASYMMETRIC_CLOSERS[ch][0]
            if open_ch not in stacks:
                continue
            if stacks[open_ch] == 0:
                return True
            stacks[open_ch] -= 1
    return any(count != 0 for count in stacks.values())


def _has_unpaired_opener_ascii_dq_at_tail(body: str) -> bool:
    """检查多行中文引号末尾行是否存在未闭合的英文双引号（如 “行1\\n不要写成"草稿”）。"""
    if '"' not in body:
        return False
    dq_indices = [
        i for i, ch in enumerate(body) if ch == '"' and not _is_escaped_quote(body, i, 0)
    ]
    if len(dq_indices) % 2 == 0:
        return False
    last_dq = dq_indices[-1]
    tail = body[last_dq + 1 :]
    if not tail or "\n" in tail or "\r" in tail:
        return False
    prev_ch = body[last_dq - 1] if last_dq > 0 else ""
    next_ch = tail[0]
    if prev_ch.isdigit() and next_ch in _WHITESPACE_CHARS:
        return False
    if next_ch in _NON_CONTENT_AFTER_OPEN:
        return False
    return bool(tail.strip())


def _collect_top_level_dqs_after(text: str, start: int, seg_end: int) -> list[int]:
    """从 start 扫描至 seg_end，收集顶层未转义英文双引号位置（跳过后续平衡围栏与平衡中文引号）。"""
    positions: list[int] = []
    pos = start
    while pos < seg_end:
        ch = text[pos]
        if ch == "`" and text.startswith("```", pos):
            nl = text.find("\n", pos + 3, seg_end)
            if nl != -1:
                close_fence = text.find("```", nl + 1, seg_end)
                if close_fence != -1:
                    pos = close_fence + 3
                    continue
                break
        if ch in _ASYMMETRIC_QUOTES:
            close_ch = _ASYMMETRIC_QUOTES[ch][0]
            close_pos = text.find(close_ch, pos + 1, seg_end)
            next_open = text.find(ch, pos + 1, close_pos if close_pos != -1 else seg_end)
            if close_pos != -1 and next_open == -1:
                pos = close_pos + 1
                continue
        if ch == '"' and not _is_escaped_quote(text, pos, start):
            positions.append(pos)
        pos += 1
    return positions


def _build_unmasked_intervals(
    text_length: int,
    masked_ranges: tuple[tuple[int, int], ...],
) -> list[tuple[int, int]]:
    intervals: list[tuple[int, int]] = []
    cursor = 0
    for ms, me in masked_ranges:
        if cursor < ms:
            intervals.append((cursor, ms))
        cursor = max(cursor, me)
    if cursor < text_length:
        intervals.append((cursor, text_length))
    return intervals


def _scan_segment(
    text: str,
    seg_start: int,
    seg_end: int,
    *,
    full_len: int,
    spans_out: list[ParsedLiteralSpan],
    issues_out: list[LiteralSpanIssue],
) -> None:
    """在单个未屏蔽连续区间 [seg_start, seg_end) 内执行线性扫描。"""
    pos = seg_start
    cached_dq_scan_from: int | None = None
    cached_dq_positions: list[int] = []
    cached_dq_cursor = 0

    def _get_following_dqs(after_pos: int) -> list[int]:
        nonlocal cached_dq_scan_from, cached_dq_positions, cached_dq_cursor
        if cached_dq_scan_from is None or after_pos < cached_dq_scan_from:
            cached_dq_positions = _collect_top_level_dqs_after(text, after_pos, seg_end)
            cached_dq_scan_from = after_pos
            cached_dq_cursor = 0
        while cached_dq_cursor < len(cached_dq_positions) and cached_dq_positions[cached_dq_cursor] < after_pos:
            cached_dq_cursor += 1
        return cached_dq_positions[cached_dq_cursor:]

    while pos < seg_end:
        ch = text[pos]

        # 1) 围栏代码块 ```[lang]\r?\n ... ```
        if ch == "`" and text.startswith("```", pos):
            nl = text.find("\n", pos + 3, seg_end)
            if nl != -1:
                body_start = nl + 1
                close_fence = text.find("```", body_start, seg_end)
                if close_fence == -1:
                    later_fence = text.find("```", seg_end, full_len) if seg_end < full_len else -1
                    if later_fence != -1:
                        issues_out.append(
                            LiteralSpanIssue(
                                code=ISSUE_MASKED_BOUNDARY_CONFLICT,
                                delimiter="```",
                                start=pos,
                                end=pos + 3,
                                message="围栏代码块跨越已屏蔽区间边界，无法可靠配对闭合。",
                                snippet=_make_snippet(text, pos, pos + 3),
                            )
                        )
                    else:
                        issues_out.append(
                            LiteralSpanIssue(
                                code=ISSUE_UNCLOSED_FENCE,
                                delimiter="```",
                                start=pos,
                                end=pos + 3,
                                message="围栏代码块未闭合，已保留后续外部文字以防吞掉操作指令。",
                                snippet=_make_snippet(text, pos, pos + 3),
                            )
                        )
                    pos += 3
                    continue

                raw_end = close_fence + 3
                body_end = close_fence
                if body_end - body_start >= 2 and text[body_end - 2 : body_end] == "\r\n":
                    body_end -= 2
                elif body_end - body_start >= 1 and text[body_end - 1 : body_end] == "\n":
                    body_end -= 1
                inner = text[body_start:body_end]
                spans_out.append(
                    ParsedLiteralSpan(
                        start=pos,
                        end=raw_end,
                        body_start=body_start,
                        body_end=body_end,
                        raw=text[pos:raw_end],
                        inner=inner,
                        kind=SPAN_KIND_FENCE,
                        delimiter_open=text[pos:body_start],
                        delimiter_close="```",
                        delimiter_style="fence",
                        is_multiline=("\n" in inner) or ("\r" in inner),
                        has_leading_space_before=(pos > 0 and text[pos - 1] == " "),
                    )
                )
                pos = raw_end
                continue

        # 2) 成对非对称中文引号（“”、‘’、「」、『』）—— 支持多行与单行
        if ch in _ASYMMETRIC_QUOTES:
            close_ch, style_name, pair_label = _ASYMMETRIC_QUOTES[ch]
            fence_barrier = _find_line_start_fence(text, pos + 1, seg_end)
            search_limit = fence_barrier if fence_barrier != -1 else seg_end
            next_close = text.find(close_ch, pos + 1, search_limit)
            if next_close == -1:
                later_close = text.find(close_ch, seg_end, full_len) if seg_end < full_len else -1
                if fence_barrier == -1 and later_close != -1:
                    issues_out.append(
                        LiteralSpanIssue(
                            code=ISSUE_MASKED_BOUNDARY_CONFLICT,
                            delimiter=pair_label,
                            start=pos,
                            end=pos + 1,
                            message=f"中文引号 {pair_label} 跨越已屏蔽区间边界，无法可靠配对闭合。",
                            snippet=_make_snippet(text, pos, pos + 1),
                        )
                    )
                else:
                    issues_out.append(
                        LiteralSpanIssue(
                            code=ISSUE_UNCLOSED_QUOTE,
                            delimiter=pair_label,
                            start=pos,
                            end=pos + 1,
                            message=f"中文引号 {pair_label} 未闭合，已显式报告歧义并保留后续外部指令。",
                            snippet=_make_snippet(text, pos, pos + 1),
                        )
                    )
                pos += 1
                continue

            nested_open = text.find(ch, pos + 1, next_close)
            if nested_open != -1:
                depth = 1
                scan = pos + 1
                balanced_end = -1
                while scan < search_limit:
                    c = text[scan]
                    if c == ch:
                        depth += 1
                    elif c == close_ch:
                        if close_ch == "’" and _is_apostrophe_between_alnum(text, scan):
                            scan += 1
                            continue
                        depth -= 1
                        if depth == 0:
                            balanced_end = scan
                            break
                    scan += 1

                if balanced_end != -1:
                    issues_out.append(
                        LiteralSpanIssue(
                            code=ISSUE_NESTED_QUOTE_AMBIGUITY,
                            delimiter=pair_label,
                            start=pos,
                            end=balanced_end + 1,
                            message=f"检测到同类型嵌套引号 {pair_label}，无法可靠区分正文边界，建议改用围栏代码块或异类内层引号。",
                            snippet=_make_snippet(text, pos, balanced_end + 1),
                        )
                    )
                    pos = balanced_end + 1
                    continue

                issues_out.append(
                    LiteralSpanIssue(
                        code=ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR,
                        delimiter=pair_label,
                        start=pos,
                        end=pos + 1,
                        message=f"检测到未闭合引号 {pair_label} 后紧接后续同类型引号，存在跨段误配并吞掉外部指令的风险。",
                        snippet=_make_snippet(text, pos, nested_open + 1),
                    )
                )
                pos += 1
                continue

            body_start = pos + 1
            body_end = next_close
            inner = text[body_start:body_end]
            is_multi = ("\n" in inner) or ("\r" in inner)

            if is_multi and (
                _has_unpaired_opener_ascii_dq_at_tail(inner)
                or _has_unbalanced_asymmetric_quotes(inner, exclude_open=ch)
            ):
                issues_out.append(
                    LiteralSpanIssue(
                        code=ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR,
                        delimiter=pair_label,
                        start=pos,
                        end=next_close + 1,
                        message=f"多行引号 {pair_label} 内部存在未配对的异类引号，存在跨界定符误配风险。",
                        snippet=_make_snippet(text, pos, next_close + 1),
                    )
                )
                pos = next_close + 1
                continue

            raw_end = next_close + 1
            spans_out.append(
                ParsedLiteralSpan(
                    start=pos,
                    end=raw_end,
                    body_start=body_start,
                    body_end=body_end,
                    raw=text[pos:raw_end],
                    inner=inner,
                    kind=SPAN_KIND_QUOTE,
                    delimiter_open=ch,
                    delimiter_close=close_ch,
                    delimiter_style=style_name,
                    is_multiline=is_multi,
                    has_leading_space_before=(pos > 0 and text[pos - 1] == " "),
                )
            )
            pos = raw_end
            continue

        # 2b) 孤立中文右引号
        if ch in _ASYMMETRIC_CLOSERS:
            if ch == "’" and _is_apostrophe_between_alnum(text, pos):
                pos += 1
                continue
            _, _, pair_label = _ASYMMETRIC_CLOSERS[ch]
            issues_out.append(
                LiteralSpanIssue(
                    code=ISSUE_UNMATCHED_CLOSING_QUOTE,
                    delimiter=pair_label,
                    start=pos,
                    end=pos + 1,
                    message=f"检测到孤立右引号 {ch}（缺少匹配的左引号），无法可靠确定正文起点。",
                    snippet=_make_snippet(text, pos, pos + 1),
                )
            )
            pos += 1
            continue

        # 3) 英文双引号 "" —— 支持多行与单行，带转义、极性与跨段误配防护
        if ch == '"':
            fence_barrier = _find_line_start_fence(text, pos + 1, seg_end)
            search_limit = fence_barrier if fence_barrier != -1 else seg_end
            next_dq = _find_unescaped_dq(text, pos + 1, search_limit)

            if next_dq == -1:
                later_dq = _find_unescaped_dq(text, seg_end, full_len) if seg_end < full_len else -1
                if fence_barrier == -1 and later_dq != -1:
                    issues_out.append(
                        LiteralSpanIssue(
                            code=ISSUE_MASKED_BOUNDARY_CONFLICT,
                            delimiter='""',
                            start=pos,
                            end=pos + 1,
                            message='英文双引号 "" 跨越已屏蔽区间边界，无法可靠配对闭合。',
                            snippet=_make_snippet(text, pos, pos + 1),
                        )
                    )
                else:
                    issues_out.append(
                        LiteralSpanIssue(
                            code=ISSUE_UNCLOSED_QUOTE,
                            delimiter='""',
                            start=pos,
                            end=pos + 1,
                            message='英文双引号 "" 未闭合，已显式报告歧义并保留后续外部指令。',
                            snippet=_make_snippet(text, pos, pos + 1),
                        )
                    )
                pos += 1
                continue

            is_multi = _has_newline(text, pos + 1, next_dq)

            if not is_multi:
                _, line_end = _line_bounds(text, pos, seg_start, search_limit)
                same_line_dqs = [pos, next_dq]
                cur_scan = next_dq + 1
                while cur_scan < line_end:
                    nxt = _find_unescaped_dq(text, cur_scan, line_end)
                    if nxt == -1:
                        break
                    same_line_dqs.append(nxt)
                    cur_scan = nxt + 1

                if len(same_line_dqs) >= 4:
                    nested_end = _find_nested_ascii_dq_end(text, pos, next_dq, same_line_dqs[2:])
                    if nested_end != -1:
                        issues_out.append(
                            LiteralSpanIssue(
                                code=ISSUE_NESTED_QUOTE_AMBIGUITY,
                                delimiter='""',
                                start=pos,
                                end=nested_end + 1,
                                message='检测到同行嵌套英文双引号 ""，无法可靠确定正文边界。',
                                snippet=_make_snippet(text, pos, nested_end + 1),
                            )
                        )
                        pos = nested_end + 1
                        continue

                if len(same_line_dqs) % 2 == 1 and len(same_line_dqs) >= 3:
                    # 检查首行出现同类内嵌双引号且外层右引号落在后续行的多行嵌套形态（如 "型号"R2"\n第二行"）
                    later_dqs = _get_following_dqs(same_line_dqs[-1] + 1)
                    if fence_barrier != -1:
                        later_dqs = [q for q in later_dqs if q < fence_barrier]
                    if later_dqs:
                        nested_end = _find_nested_ascii_dq_end(
                            text, pos, next_dq, [*same_line_dqs[2:], *later_dqs]
                        )
                        if nested_end != -1:
                            issues_out.append(
                                LiteralSpanIssue(
                                    code=ISSUE_NESTED_QUOTE_AMBIGUITY,
                                    delimiter='""',
                                    start=pos,
                                    end=nested_end + 1,
                                    message='检测到多行英文双引号首行嵌套同类型双引号，无法可靠区分正文边界。',
                                    snippet=_make_snippet(text, pos, nested_end + 1),
                                )
                            )
                            pos = nested_end + 1
                            continue

                    if _is_strict_ascii_dq_opener(text, same_line_dqs[1]) and _is_strict_ascii_dq_closer(
                        text, same_line_dqs[2]
                    ):
                        issues_out.append(
                            LiteralSpanIssue(
                                code=ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR,
                                delimiter='""',
                                start=pos,
                                end=pos + 1,
                                message='检测到未闭合英文双引号后紧接另一组同行双引号，已拒绝跨段误配。',
                                snippet=_make_snippet(text, pos, same_line_dqs[1] + 1),
                            )
                        )
                        pos += 1
                        continue

                raw_end = next_dq + 1
                inner = text[pos + 1 : next_dq]
                spans_out.append(
                    ParsedLiteralSpan(
                        start=pos,
                        end=raw_end,
                        body_start=pos + 1,
                        body_end=next_dq,
                        raw=text[pos:raw_end],
                        inner=inner,
                        kind=SPAN_KIND_QUOTE,
                        delimiter_open='"',
                        delimiter_close='"',
                        delimiter_style="ascii_double_quote",
                        is_multiline=False,
                        has_leading_space_before=(pos > 0 and text[pos - 1] == " "),
                    )
                )
                pos = raw_end
                continue

            following = _get_following_dqs(next_dq + 1)
            if fence_barrier != -1:
                following = [q for q in following if q < fence_barrier]
            remaining_count = 2 + len(following)

            # 检查 3a：多行嵌套英文双引号
            nested_end = _find_nested_ascii_dq_end(text, pos, next_dq, following)
            if nested_end != -1:
                issues_out.append(
                    LiteralSpanIssue(
                        code=ISSUE_NESTED_QUOTE_AMBIGUITY,
                        delimiter='""',
                        start=pos,
                        end=nested_end + 1,
                        message='检测到多行嵌套英文双引号 ""，无法可靠区分正文边界，建议改用围栏代码块。',
                        snippet=_make_snippet(text, pos, nested_end + 1),
                    )
                )
                pos = nested_end + 1
                continue

            # 检查 3b：奇数个顶层英文双引号导致跨段误配
            if remaining_count % 2 == 1 and len(following) >= 1:
                q2 = next_dq
                q3 = following[0]
                q2_is_clear_closer = _is_clear_ascii_dq_closer_boundary(text, q2) and not _is_strict_ascii_dq_opener(text, q2)
                q3_is_opener_only = _is_strict_ascii_dq_opener(text, q3) and len(following) == 1
                if not (q2_is_clear_closer and q3_is_opener_only):
                    issues_out.append(
                        LiteralSpanIssue(
                            code=ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR,
                            delimiter='""',
                            start=pos,
                            end=pos + 1,
                            message='检测到未闭合英文双引号与后续引号存在跨段误配风险，已拒绝配对并保留外部指令。',
                            snippet=_make_snippet(text, pos, q2 + 1),
                        )
                    )
                    pos += 1
                    continue

            # 检查 3c：跨行两处未闭合英文双引号（q2 位于新子句左引号引出位）
            q2_line_start, q2_line_end = _line_bounds(text, next_dq, seg_start, search_limit)
            q2_line_prefix = text[q2_line_start:next_dq]
            q2_line_suffix = text[next_dq + 1 : q2_line_end]
            q2_intro_opener = (
                bool(q2_line_suffix.strip())
                and not _CONNECTOR_OR_PUNCT_START_RE.match(q2_line_suffix)
                and (
                    (
                        _is_strict_ascii_dq_opener(text, next_dq)
                        and (
                            bool(_CLAUSE_BOUNDARY_CHAR_RE.search(q2_line_prefix))
                            or bool(_INLINE_QUOTE_INTRO_BEFORE_RE.search(q2_line_prefix))
                        )
                    )
                    or (
                        len(following) == 0
                        and bool(_INLINE_QUOTE_INTRO_BEFORE_RE.search(q2_line_prefix))
                    )
                )
            )
            if q2_intro_opener:
                issues_out.append(
                    LiteralSpanIssue(
                        code=ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR,
                        delimiter='""',
                        start=pos,
                        end=pos + 1,
                        message='检测到跨行双引号第二处引号位于新指令引出位置，存在跨段误配并吞掉外部指令的风险。',
                        snippet=_make_snippet(text, pos, next_dq + 1),
                    )
                )
                pos += 1
                continue

            # 检查 3d：多行英文双引号内部含未闭合中文引号
            inner = text[pos + 1 : next_dq]
            if _has_unbalanced_asymmetric_quotes(inner):
                issues_out.append(
                    LiteralSpanIssue(
                        code=ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR,
                        delimiter='""',
                        start=pos,
                        end=next_dq + 1,
                        message='多行英文双引号内部存在未配对的中文引号，存在跨界定符误配风险。',
                        snippet=_make_snippet(text, pos, next_dq + 1),
                    )
                )
                pos = next_dq + 1
                continue

            raw_end = next_dq + 1
            spans_out.append(
                ParsedLiteralSpan(
                    start=pos,
                    end=raw_end,
                    body_start=pos + 1,
                    body_end=next_dq,
                    raw=text[pos:raw_end],
                    inner=inner,
                    kind=SPAN_KIND_QUOTE,
                    delimiter_open='"',
                    delimiter_close='"',
                    delimiter_style="ascii_double_quote",
                    is_multiline=True,
                    has_leading_space_before=(pos > 0 and text[pos - 1] == " "),
                )
            )
            pos = raw_end
            continue

        # 4) 既有单行行内反引号 `...`
        if ch == "`":
            _, line_end = _line_bounds(text, pos, seg_start, seg_end)
            close_bt = text.find("`", pos + 1, line_end)
            if close_bt != -1 and close_bt > pos + 1:
                raw_end = close_bt + 1
                inner = text[pos + 1 : close_bt]
                spans_out.append(
                    ParsedLiteralSpan(
                        start=pos,
                        end=raw_end,
                        body_start=pos + 1,
                        body_end=close_bt,
                        raw=text[pos:raw_end],
                        inner=inner,
                        kind=SPAN_KIND_QUOTE,
                        delimiter_open="`",
                        delimiter_close="`",
                        delimiter_style="inline_backtick",
                        is_multiline=False,
                        has_leading_space_before=(pos > 0 and text[pos - 1] == " "),
                    )
                )
                pos = raw_end
                continue
            pos += 1
            continue

        # 5) 既有单行英文单引号 '...'
        if ch == "'":
            prev_ch = text[pos - 1] if pos > 0 else ""
            if not _is_ascii_alnum(prev_ch):
                _, line_end = _line_bounds(text, pos, seg_start, seg_end)
                close_sq = text.find("'", pos + 1, line_end)
                if close_sq != -1 and close_sq > pos + 1:
                    after_ch = text[close_sq + 1] if close_sq + 1 < full_len else ""
                    if not _is_ascii_alnum(after_ch):
                        raw_end = close_sq + 1
                        inner = text[pos + 1 : close_sq]
                        spans_out.append(
                            ParsedLiteralSpan(
                                start=pos,
                                end=raw_end,
                                body_start=pos + 1,
                                body_end=close_sq,
                                raw=text[pos:raw_end],
                                inner=inner,
                                kind=SPAN_KIND_QUOTE,
                                delimiter_open="'",
                                delimiter_close="'",
                                delimiter_style="ascii_single_quote",
                                is_multiline=False,
                                has_leading_space_before=(pos > 0 and text[pos - 1] == " "),
                            )
                        )
                        pos = raw_end
                        continue
            pos += 1
            continue

        # 6) 既有单行独立方括号 [...] 与六角括号 【...】
        if ch in ("[", "【"):
            close_br = "]" if ch == "[" else "】"
            style_name = "square_bracket" if ch == "[" else "lenticular_bracket"
            _, line_end = _line_bounds(text, pos, seg_start, seg_end)
            close_pos = text.find(close_br, pos + 1, line_end)
            if close_pos != -1 and close_pos > pos + 1:
                raw_end = close_pos + 1
                tail_char = text[raw_end : raw_end + 1]
                if not tail_char or tail_char in _BRACKET_ALLOWED_TAIL_CHARS:
                    raw = text[pos:raw_end]
                    spans_out.append(
                        ParsedLiteralSpan(
                            start=pos,
                            end=raw_end,
                            body_start=pos,
                            body_end=raw_end,
                            raw=raw,
                            inner=raw,
                            kind=SPAN_KIND_BRACKET,
                            delimiter_open=ch,
                            delimiter_close=close_br,
                            delimiter_style=style_name,
                            is_multiline=False,
                            has_leading_space_before=(pos > 0 and text[pos - 1] == " "),
                        )
                    )
                    pos = raw_end
                    continue
            pos += 1
            continue

        pos += 1


def extract_external_segments(
    text: str,
    spans: Sequence[ParsedLiteralSpan],
    *,
    masked_ranges: Sequence[tuple[int, int]] = (),
) -> tuple[ExternalTextSegment, ...]:
    """提取位于所有已识别正文与已屏蔽区间之外的外部原文片段，保留精确索引。"""
    source = text or ""
    n = len(source)
    if n == 0:
        return ()

    excluded: list[tuple[int, int]] = list(normalize_masked_ranges(masked_ranges, n))
    for sp in spans:
        if 0 <= sp.start < sp.end <= n:
            excluded.append((sp.start, sp.end))
    if not excluded:
        return (ExternalTextSegment(start=0, end=n, text=source),)

    excluded.sort(key=lambda item: (item[0], item[1]))
    segments: list[ExternalTextSegment] = []
    cursor = 0
    for s, e in excluded:
        if s > cursor:
            segments.append(ExternalTextSegment(start=cursor, end=s, text=source[cursor:s]))
        if e > cursor:
            cursor = e
    if cursor < n:
        segments.append(ExternalTextSegment(start=cursor, end=n, text=source[cursor:n]))
    return tuple(segments)


def mask_literal_spans(
    text: str,
    spans: Sequence[ParsedLiteralSpan],
    *,
    masked_ranges: Sequence[tuple[int, int]] = (),
    replacement: str = " ",
) -> str:
    """将已识别正文与已屏蔽区间替换为占位空白，隔离正文内控制词/位号并保留外部指令。"""
    source = text or ""
    n = len(source)
    if n == 0:
        return ""
    masked: list[tuple[int, int, str]] = [
        (ms, me, replacement) for ms, me in normalize_masked_ranges(masked_ranges, n)
    ]
    for sp in spans:
        if 0 <= sp.start < sp.end <= n:
            masked.append((sp.start, sp.end, replacement))
    if not masked:
        return source

    masked.sort(key=lambda item: (item[0], item[1]))
    pieces: list[str] = []
    cursor = 0
    for s, e, repl in masked:
        if s < cursor:
            continue
        pieces.append(source[cursor:s])
        pieces.append(repl)
        cursor = e
    pieces.append(source[cursor:])
    return "".join(pieces)


def replace_literal_spans_with_placeholders(
    text: str,
    spans: Sequence[ParsedLiteralSpan],
    *,
    masked_ranges: Sequence[tuple[int, int]] = (),
    block_placeholder: str = " <<BLOCK>> ",
) -> str:
    """将已识别正文替换为 <<SPAN_i>>、将已屏蔽区间替换为 <<BLOCK>>，兼容规划护栏子句切分。"""
    source = text or ""
    n = len(source)
    if n == 0:
        return ""
    masked: list[tuple[int, int, str]] = [
        (ms, me, block_placeholder) for ms, me in normalize_masked_ranges(masked_ranges, n)
    ]
    for idx, sp in enumerate(spans):
        if 0 <= sp.start < sp.end <= n:
            masked.append((sp.start, sp.end, f"<<SPAN_{idx}>>"))
    if not masked:
        return source

    masked.sort(key=lambda item: (item[0], item[1]))
    pieces: list[str] = []
    cursor = 0
    for s, e, repl in masked:
        if s < cursor:
            continue
        pieces.append(source[cursor:s])
        pieces.append(repl)
        cursor = e
    pieces.append(source[cursor:])
    return "".join(pieces)


def reconstruct_source_text(result: LiteralSpanExtractionResult) -> str:
    """按原文索引拼合外部片段、已识别正文与已屏蔽区间，验证无损覆盖原输入。"""
    source = result.source_text
    parts: list[tuple[int, int, str]] = []
    for seg in result.external_segments:
        parts.append((seg.start, seg.end, seg.text))
    for sp in result.spans:
        parts.append((sp.start, sp.end, sp.raw))
    for ms, me in result.masked_ranges:
        parts.append((ms, me, source[ms:me]))
    parts.sort(key=lambda item: (item[0], item[1]))
    return "".join(piece for _, _, piece in parts)


def extract_literal_spans(
    text: str,
    *,
    masked_ranges: Sequence[tuple[int, int]] = (),
    block_placeholder: str = " <<BLOCK>> ",
) -> LiteralSpanExtractionResult:
    """统一扫描字面量正文区间并隔离外部操作指令（纯函数）。

    Args:
        text: 用户原始输入文本（本函数不做 strip 或字符改写，严格保留原始索引与换行）。
        masked_ranges: 上游已占用的原文区间列表，如独立正文段落 `(block_start, block_end)`。
        block_placeholder: 构造 `placeholder_text` 时用于替换 `masked_ranges` 的占位符。

    Returns:
        LiteralSpanExtractionResult，包含已可靠识别的 spans、显式歧义列表 issues、
        外部原文片段 external_segments，以及隔离后的 stripped_text / placeholder_text。
    """
    source = "" if text is None else str(text)
    full_len = len(source)
    norm_masked = normalize_masked_ranges(masked_ranges, full_len)
    if full_len == 0:
        return LiteralSpanExtractionResult(
            source_text="",
            spans=(),
            issues=(),
            external_segments=(),
            masked_ranges=(),
            stripped_text="",
            placeholder_text="",
        )

    spans: list[ParsedLiteralSpan] = []
    issues: list[LiteralSpanIssue] = []

    for seg_start, seg_end in _build_unmasked_intervals(full_len, norm_masked):
        _scan_segment(
            source,
            seg_start,
            seg_end,
            full_len=full_len,
            spans_out=spans,
            issues_out=issues,
        )

    spans_tuple = tuple(spans)
    issues_tuple = tuple(issues)
    external_segments = extract_external_segments(source, spans_tuple, masked_ranges=norm_masked)
    stripped_text = mask_literal_spans(source, spans_tuple, masked_ranges=norm_masked, replacement=" ")
    placeholder_text = replace_literal_spans_with_placeholders(
        source,
        spans_tuple,
        masked_ranges=norm_masked,
        block_placeholder=block_placeholder,
    )

    return LiteralSpanExtractionResult(
        source_text=source,
        spans=spans_tuple,
        issues=issues_tuple,
        external_segments=external_segments,
        masked_ranges=norm_masked,
        stripped_text=stripped_text,
        placeholder_text=placeholder_text,
    )


__all__ = [
    "SPAN_KIND_FENCE",
    "SPAN_KIND_QUOTE",
    "SPAN_KIND_BRACKET",
    "ISSUE_UNCLOSED_QUOTE",
    "ISSUE_UNMATCHED_CLOSING_QUOTE",
    "ISSUE_UNCLOSED_FENCE",
    "ISSUE_NESTED_QUOTE_AMBIGUITY",
    "ISSUE_CROSS_SEGMENT_QUOTE_MISPAIR",
    "ISSUE_MASKED_BOUNDARY_CONFLICT",
    "ParsedLiteralSpan",
    "LiteralSpanIssue",
    "ExternalTextSegment",
    "LiteralSpanExtractionResult",
    "normalize_masked_ranges",
    "extract_literal_spans",
    "extract_external_segments",
    "mask_literal_spans",
    "replace_literal_spans_with_placeholders",
    "reconstruct_source_text",
]
