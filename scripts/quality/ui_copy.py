#!/usr/bin/env python3
"""用户可见文案 P0 禁用词门禁（ui_copy）。

扫描范围（只读，不改业务代码）：

- `.vue`：`<template>` 内的文本节点 + 静态属性
  `title/placeholder/aria-label/description/label`；忽略 moustache（`{{ ... }}`）、
  指令/动态属性（`:title`、`v-bind:*`、`@*`）、标签名/属性名/注释。
  `<script>` 块复用 TS 中文串规则，覆盖组件 setup 里的 toast/错误映射。
- `.ts`：至少包含一个中文字符的字符串字面量（单/双/反引号）；忽略注释、
  纯英文技术字符串、正则字面量与模板字符串 `${...}` 表达式。

禁用词口径见 `docs/agents/product.md`「用户可见文案规范」；执行清单见
`docs/backlog.md §2A`。只匹配用户可见文本，不扫描代码标识符/字段名。

退出码：0 无命中；1 有命中；2 参数/路径/读取等基础设施错误（fail-closed）。
"""

from __future__ import annotations

import argparse
import bisect
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_ROOT = "frontend/src"
TARGET_SUFFIXES = (".vue", ".ts")

# 生成文件/测试文件/依赖目录不属于用户手写文案，不扫描。
EXCLUDED_DIR_PARTS = frozenset({"node_modules", "dist", "__generated__", "generated"})
EXCLUDED_FILE_SUFFIXES = (
    ".spec.ts",
    ".test.ts",
    ".d.ts",
    ".gen.ts",
    ".gen.vue",
    ".generated.ts",
    ".generated.vue",
)

TEMPLATE_ATTRS = frozenset(
    {"title", "placeholder", "aria-label", "description", "label"}
)


class UiCopyError(RuntimeError):
    """参数/路径/读取错误（退出码 2，fail-closed）。"""


@dataclass(frozen=True)
class TermRule:
    """一个禁用词规则。"""

    name: str
    pattern: re.Pattern[str]


# 具体词优先于宽泛的需求编号；命中区间重叠时只保留更具体的一条。
_TERM_RULES: tuple[TermRule, ...] = (
    TermRule("bwrap", re.compile(r"\bbwrap\b", re.IGNORECASE)),
    TermRule("sandbox", re.compile(r"\bsandbox\b", re.IGNORECASE)),
    TermRule("沙箱", re.compile(r"沙箱")),
    TermRule("Redis", re.compile(r"\bredis\b", re.IGNORECASE)),
    TermRule("PostgreSQL", re.compile(r"\bpostgres(?:ql)?\b", re.IGNORECASE)),
    TermRule("canonical", re.compile(r"\bcanonical\b", re.IGNORECASE)),
    TermRule("final", re.compile(r"\bfinal\b", re.IGNORECASE)),
    TermRule("outbox", re.compile(r"\boutbox\b", re.IGNORECASE)),
    TermRule("fail-closed", re.compile(r"\bfail[- ]?closed\b", re.IGNORECASE)),
    TermRule("idempotent", re.compile(r"\bidempoten(?:t|cy|ce)\b", re.IGNORECASE)),
    TermRule("ownership", re.compile(r"\bownership\b", re.IGNORECASE)),
    TermRule("DRAINING", re.compile(r"\bdraining\b", re.IGNORECASE)),
    TermRule("PRECHECK", re.compile(r"\bprecheck\b", re.IGNORECASE)),
    TermRule("next_open", re.compile(r"\bnext_open\b", re.IGNORECASE)),
    TermRule("R-10", re.compile(r"\bR-10\b", re.IGNORECASE)),
    TermRule("M4-F-2/M4-F-3", re.compile(r"\bM4-F-\d+\b", re.IGNORECASE)),
    TermRule("STRATEGY_PLAN", re.compile(r"\bSTRATEGY_PLAN\b", re.IGNORECASE)),
    TermRule("kind=CODE", re.compile(r"\bkind\s*=\s*(?:CODE|LEGACY)\b", re.IGNORECASE)),
    TermRule("roll_adjust=none", re.compile(r"\broll_adjust\s*=\s*none\b", re.IGNORECASE)),
    TermRule("reduce-only", re.compile(r"\breduce[- ]?only\b", re.IGNORECASE)),
    TermRule("retained", re.compile(r"\bretained\b", re.IGNORECASE)),
    TermRule("ARMED", re.compile(r"\barmed\b", re.IGNORECASE)),
    # product 清单的 `bar` 裸词；词边界避免 toolbar/sidebar 误报。
    TermRule("bar", re.compile(r"\bbar\b", re.IGNORECASE)),
)

# 需求编号：R-10 等具体规则已在上面；这里兜底 `[A-Z]-\d+`。
_ID_RULES: tuple[TermRule, ...] = (
    TermRule("需求编号", re.compile(r"\b[A-Z]-\d+\b")),
)

# 裸缩写只在用户可见文本中出现时报告；「中文（缩写）」首次写法是规范允许的。
_ABBREV_RULES: tuple[TermRule, ...] = (
    TermRule("PLAN", re.compile(r"\bPLAN\b")),
    TermRule("IR", re.compile(r"\bIR\b")),
    TermRule("CODE", re.compile(r"\bCODE\b")),
)
_ALLOWED_ABBREV_RE = re.compile(
    r"(?:执行计划|规则策略|代码策略|历史策略)\s*[（(]\s*(?:PLAN|IR|CODE|LEGACY)\s*[）)]"
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


@dataclass(frozen=True)
class Hit:
    """一条用户可见文案命中。"""

    path: str
    line: int
    word: str
    context: str


@dataclass(frozen=True)
class _Match:
    """文本片段内的命中区间。"""

    word: str
    start: int
    end: int


def _line_starts(source: str) -> list[int]:
    return [0, *(index + 1 for index, char in enumerate(source) if char == "\n")]


def _line_of(line_starts: list[int], offset: int) -> int:
    return bisect.bisect_right(line_starts, offset)


def _context(source: str, line_starts: list[int], offset: int, *, width: int = 160) -> str:
    """取命中所在行的上下文；超长行围绕命中位置截断。"""
    line_index = _line_of(line_starts, offset) - 1
    line_start = line_starts[line_index]
    line_end = source.find("\n", line_start)
    if line_end < 0:
        line_end = len(source)
    line = source[line_start:line_end].strip()
    if len(line) <= width:
        return re.sub(r"\s+", " ", line)
    column = max(0, offset - line_start)
    begin = max(0, column - width // 3)
    end = min(len(line), begin + width)
    snippet = line[begin:end]
    prefix = "…" if begin > 0 else ""
    suffix = "…" if end < len(line) else ""
    return re.sub(r"\s+", " ", prefix + snippet + suffix)


def _overlaps(start: int, end: int, hits: list[_Match]) -> bool:
    return any(start < hit.end and hit.start < end for hit in hits)


def _find_terms(text: str) -> list[_Match]:
    """在用户可见文本片段中查找 P0 禁用词。"""
    hits: list[_Match] = []
    for rule in _TERM_RULES:
        for match in rule.pattern.finditer(text):
            hits.append(_Match(rule.name, match.start(), match.end()))
    for rule in _ID_RULES:
        for match in rule.pattern.finditer(text):
            if _overlaps(match.start(), match.end(), hits):
                continue
            hits.append(_Match(rule.name, match.start(), match.end()))

    masked = _ALLOWED_ABBREV_RE.sub(lambda match: " " * len(match.group()), text)
    for rule in _ABBREV_RULES:
        for match in rule.pattern.finditer(masked):
            if _overlaps(match.start(), match.end(), hits):
                continue
            hits.append(_Match(rule.name, match.start(), match.end()))

    unique: dict[tuple[int, int, str], _Match] = {}
    for hit in hits:
        unique.setdefault((hit.start, hit.end, hit.word), hit)
    return sorted(unique.values(), key=lambda hit: (hit.start, hit.end, hit.word))


def _tag_end(source: str, index: int) -> int:
    """返回标签 `>` 之后的位置；忽略属性引号内的 `>`。"""
    quote: str | None = None
    position = index + 1
    while position < len(source):
        char = source[position]
        if quote is not None:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char == ">":
            return position + 1
        position += 1
    return len(source)


def _is_tag_name(line: str, name: str) -> bool:
    after = line[len(name) : len(name) + 1]
    return not after or after in " \t\r\n>/"


def _find_template_end(source: str, start: int) -> tuple[int, int]:
    """从顶层 `<template>` 内容起点找到匹配的结束标签。"""
    depth = 1
    index = start
    while index < len(source):
        opening = source.find("<", index)
        if opening < 0:
            break
        if source.startswith("<!--", opening):
            closing = source.find("-->", opening + 4)
            index = len(source) if closing < 0 else closing + 3
            continue
        if source.startswith("</template>", opening):
            depth -= 1
            index = opening + len("</template>")
            if depth == 0:
                return opening, index
            continue
        if source.startswith("<template", opening) and _is_tag_name(
            source[opening:], "<template"
        ):
            depth += 1
            index = opening + len("<template")
            continue
        index = opening + 1
    raise UiCopyError("未闭合的 <template> 块")


def _iter_top_level_blocks(source: str) -> Iterator[tuple[str, int, int]]:
    """产出 SFC 顶层 `<template>` / `<script>` 块的内容区间。

    顶层块从行首（允许空白）开始；进入后按标签深度跳过整个块，因此模板内
    嵌套的 `<template v-if>` 不会被误当成新的顶层块。
    """
    offset = 0
    length = len(source)
    while offset < length:
        line_end = source.find("\n", offset)
        if line_end < 0:
            line_end = length
        line = source[offset:line_end]
        stripped = line.lstrip(" \t")
        tag_start = offset + len(line) - len(stripped)

        if stripped.startswith("<template") and _is_tag_name(stripped, "<template"):
            start = _tag_end(source, tag_start)
            end, next_offset = _find_template_end(source, start)
            yield "template", start, end
            offset = next_offset
            continue
        if stripped.startswith("<script") and _is_tag_name(stripped, "<script"):
            start = _tag_end(source, tag_start)
            closing = source.find("</script>", start)
            if closing < 0:
                raise UiCopyError("未闭合的 <script> 块")
            yield "script", start, closing
            offset = closing + len("</script>")
            continue
        if stripped.startswith("<style") and _is_tag_name(stripped, "<style"):
            closing = source.find("</style>", offset)
            if closing < 0:
                raise UiCopyError("未闭合的 <style> 块")
            offset = closing + len("</style>")
            continue
        offset = line_end + 1


def _skip_quoted(source: str, index: int) -> int:
    """跳过一段引号字符串，返回闭合引号之后的位置。"""
    quote = source[index]
    index += 1
    while index < len(source):
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if char == quote:
            return index + 1
        index += 1
    return len(source)


def _skip_braced(source: str, index: int) -> int:
    """跳过模板字符串 `${...}` 表达式，index 指向 `{` 之后。"""
    depth = 1
    while index < len(source):
        char = source[index]
        if char in "'\"`":
            index = _skip_quoted(source, index)
            continue
        if source.startswith("//", index):
            newline = source.find("\n", index + 2)
            index = len(source) if newline < 0 else newline
            continue
        if source.startswith("/*", index):
            closing = source.find("*/", index + 2)
            index = len(source) if closing < 0 else closing + 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return len(source)


def _looks_like_regex(source: str, index: int) -> bool:
    before = source[:index].rstrip()
    if not before:
        return True
    if before[-1] in "=([{,:;!&|?+-*%^~<>":
        return True
    return before.endswith(
        ("return", "case", "typeof", "instanceof", "in", "of", "delete", "void", "new")
    )


def _skip_regex(source: str, index: int) -> int:
    index += 1
    in_class = False
    while index < len(source):
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "/" and not in_class:
            index += 1
            while index < len(source) and source[index].isalpha():
                index += 1
            return index
        index += 1
    return len(source)


def _read_string(source: str, index: int) -> tuple[int, str, list[int], int]:
    """读取单/双/反引号字符串，返回 (起始引号偏移, 文本, 字符偏移表, 结束位置)。"""
    quote = source[index]
    start = index
    index += 1
    chars: list[str] = []
    offsets: list[int] = []
    while index < len(source):
        char = source[index]
        if char == "\\":
            if index + 1 < len(source):
                chars.append(source[index + 1])
                offsets.append(index)
            index += 2
            continue
        if quote == "`" and source.startswith("${", index):
            index = _skip_braced(source, index + 2)
            continue
        if char == quote:
            return start, "".join(chars), offsets, index + 1
        chars.append(char)
        offsets.append(index)
        index += 1
    return start, "".join(chars), offsets, len(source)


def _iter_ts_strings(source: str, start: int, end: int) -> Iterator[tuple[str, list[int]]]:
    """产出 TS/JS 字符串字面量（内容与源偏移表），跳过注释与正则。"""
    index = start
    while index < end:
        char = source[index]
        if source.startswith("//", index):
            newline = source.find("\n", index + 2, end)
            index = end if newline < 0 else newline
            continue
        if source.startswith("/*", index):
            closing = source.find("*/", index + 2, end)
            index = end if closing < 0 else closing + 2
            continue
        if char in "'\"`":
            _, content, offsets, index = _read_string(source, index)
            yield content, offsets
            continue
        if char == "/" and _looks_like_regex(source, index):
            index = _skip_regex(source, index)
            continue
        index += 1


def _scan_ts_segment(
    source: str,
    start: int,
    end: int,
    relpath: str,
    line_starts: list[int],
) -> list[Hit]:
    hits: list[Hit] = []
    for content, offsets in _iter_ts_strings(source, start, end):
        if not offsets or _CJK_RE.search(content) is None:
            continue
        for match in _find_terms(content):
            offset = offsets[match.start]
            hits.append(
                Hit(
                    relpath,
                    _line_of(line_starts, offset),
                    match.word,
                    _context(source, line_starts, offset),
                )
            )
    return hits


def _static_attr_value(
    source: str, index: int, end: int
) -> tuple[str | None, int, int]:
    """解析一个属性，返回 (静态用户可见属性值, 值起始偏移, 新位置)。"""
    if index >= end:
        return None, index, end
    if source[index] == "/":
        # `<br/ >` 这类非标准自闭合写法：跳过分隔符，避免原地打转。
        return None, index + 1, index + 1
    attr_start = index
    while index < end and not source[index].isspace() and source[index] not in "=>/":
        index += 1
    attr_name = source[attr_start:index]
    while index < end and source[index].isspace():
        index += 1
    if index >= end or source[index] != "=":
        return None, index, index
    index += 1
    while index < end and source[index].isspace():
        index += 1
    if index >= end:
        return None, index, end
    if source[index] in "'\"":
        quote = source[index]
        value_start = index + 1
        index += 1
        while index < end and source[index] != quote:
            index += 1
        value = source[value_start:index]
        index += 1
    else:
        value_start = index
        while index < end and not source[index].isspace() and source[index] != ">":
            index += 1
        value = source[value_start:index]
    if attr_name not in TEMPLATE_ATTRS or "{{" in value:
        return None, value_start, index
    return value, value_start, index


def _scan_template(
    source: str,
    start: int,
    end: int,
    relpath: str,
    line_starts: list[int],
) -> list[Hit]:
    hits: list[Hit] = []
    index = start
    text_start: int | None = None

    def flush_text(stop: int) -> None:
        nonlocal text_start
        if text_start is None or text_start >= stop:
            text_start = None
            return
        segment = source[text_start:stop]
        for match in _find_terms(segment):
            offset = text_start + match.start
            hits.append(
                Hit(
                    relpath,
                    _line_of(line_starts, offset),
                    match.word,
                    _context(source, line_starts, offset),
                )
            )
        text_start = None

    while index < end:
        if source.startswith("<!--", index):
            flush_text(index)
            closing = source.find("-->", index + 4, end)
            index = end if closing < 0 else closing + 3
            continue
        char = source[index]
        if char == "<":
            flush_text(index)
            if source.startswith("</", index):
                closing = source.find(">", index + 2, end)
                index = end if closing < 0 else closing + 1
                continue
            # 解析标签名，再逐个属性；静态用户可见属性在此检测。
            index += 1
            while index < end and (
                source[index].isalnum() or source[index] in "-_:."
            ):
                index += 1
            while index < end:
                while index < end and source[index].isspace():
                    index += 1
                if index >= end:
                    break
                if source[index] == ">":
                    index += 1
                    break
                if source.startswith("/>", index):
                    index += 2
                    break
                value, value_start, index = _static_attr_value(source, index, end)
                if value is None:
                    continue
                for match in _find_terms(value):
                    offset = value_start + match.start
                    hits.append(
                        Hit(
                            relpath,
                            _line_of(line_starts, offset),
                            match.word,
                            _context(source, line_starts, offset),
                        )
                    )
            continue
        if source.startswith("{{", index):
            flush_text(index)
            closing = source.find("}}", index + 2, end)
            index = end if closing < 0 else closing + 2
            continue
        if text_start is None:
            text_start = index
        index += 1
    flush_text(end)
    return hits


def _is_excluded(relpath: str) -> bool:
    parts = relpath.split("/")
    if any(part in EXCLUDED_DIR_PARTS for part in parts):
        return True
    if "/tests/" in relpath or relpath.startswith("frontend/tests/"):
        return True
    return relpath.endswith(EXCLUDED_FILE_SUFFIXES)


def _iter_files() -> list[Path]:
    root = REPO_ROOT / SCAN_ROOT
    if not root.is_dir():
        raise UiCopyError(f"扫描目录不存在: {root}（门禁 fail-closed）")
    files: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in TARGET_SUFFIXES:
            continue
        relpath = path.relative_to(REPO_ROOT).as_posix()
        if _is_excluded(relpath):
            continue
        files.append(path)
    return sorted(files)


def _scan_file(relpath: str, source: str) -> list[Hit]:
    line_starts = _line_starts(source)
    suffix = Path(relpath).suffix
    if suffix == ".ts":
        return _scan_ts_segment(source, 0, len(source), relpath, line_starts)

    hits: list[Hit] = []
    for kind, start, end in _iter_top_level_blocks(source):
        if kind == "template":
            hits.extend(_scan_template(source, start, end, relpath, line_starts))
        else:
            hits.extend(_scan_ts_segment(source, start, end, relpath, line_starts))
    return hits


def scan() -> dict[str, object]:
    """扫描 frontend/src 并返回结构化结果。"""
    if not (REPO_ROOT / SCAN_ROOT).is_dir():
        raise UiCopyError(f"扫描目录不存在: {REPO_ROOT / SCAN_ROOT}")
    files = _iter_files()
    hits: list[Hit] = []
    for path in files:
        relpath = path.relative_to(REPO_ROOT).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise UiCopyError(f"读取源码失败: {relpath}（{exc}）") from exc
        hits.extend(_scan_file(relpath, source))
    # 同一行同一禁用词只报一次（例如一条错误文案里重复出现 IR）。
    deduped: dict[tuple[str, int, str], Hit] = {}
    for hit in hits:
        deduped.setdefault((hit.path, hit.line, hit.word), hit)
    ordered = sorted(
        deduped.values(), key=lambda hit: (hit.path, hit.line, hit.word)
    )
    abbrev_total = sum(1 for hit in ordered if hit.word in {"PLAN", "IR", "CODE"})
    return {
        "scanned_files": len(files),
        "total": len(ordered),
        "abbrev_total": abbrev_total,
        "hits": ordered,
    }


def cmd_check(args: argparse.Namespace) -> int:
    if args.scope != "frontend":
        raise UiCopyError(
            f"未知 scope: {args.scope}（当前只支持 frontend；退出码 2）"
        )
    result = scan()
    hits = result["hits"]
    assert isinstance(hits, list)
    print(
        f"[ui-copy] 扫描 {result['scanned_files']} 个前端文件"
        "（frontend/src，template 文本/静态属性 + 中文串）"
    )
    for hit in hits:
        assert isinstance(hit, Hit)
        print(
            f"[ui-copy] 命中 {hit.path}:{hit.line}: [{hit.word}] {hit.context}",
        )
    if not hits:
        print("[ui-copy] 通过：未发现用户可见 P0 禁用词")
        return 0
    abbrev_total = int(result["abbrev_total"])
    print(
        f"[ui-copy] 失败：{len(hits)} 处用户可见文案命中"
        f"（P0 禁用词 {len(hits) - abbrev_total} / 裸内部缩写 {abbrev_total}）"
        "（口径见 docs/agents/product.md「用户可见文案规范」）",
        file=sys.stderr,
    )
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ui_copy.py",
        description="用户可见文案 P0 禁用词门禁（只读，不改业务代码）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    check = subparsers.add_parser("check", help="扫描并检查 P0 禁用词")
    check.add_argument(
        "--scope",
        default="frontend",
        help="扫描范围；当前只支持 frontend（默认）",
    )
    check.set_defaults(func=cmd_check)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except UiCopyError as exc:
        print(f"[ui-copy] 错误: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
