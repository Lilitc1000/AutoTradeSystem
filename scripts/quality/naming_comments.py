#!/usr/bin/env python3
"""命名与注释批次号 ratchet：冻结存量、拒绝新增（G-09-A）。

设计依据：`docs/agents/_g09a-naming-comments-audit.md` 与
`docs/agents/quality-baseline.md`（G-09 门禁）。
- 扫描 `backend/src`、`backend/tests`、`frontend/src`、`frontend/tests`；
- 标识符：`b7_` / `f80_` / `B8Camel` 等批次前缀、日期后缀（`_20261209`）；
- 注释 / 测试标题：开发批次号（`Wave`、`B8-D`、`G-01-E3` 等）、
  `TODO/FIXME/HACK/XXX`、`兼容`、开发语义的 `临时`；
- 永久规则 allowlist：`INV-*`、`R10*`（风险不变量）、`Q-R*`（裁决编号）、
  裸 `P0`–`P5`（严重级别/优先级，不是批次）；
- 存量按「文件 x 类别」冻结，新增文件出现命中、同文件命中数上升均失败；
- baseline 缺失/损坏、规则版本变化、未映射代码文件、git 不可用一律非 0（fail-closed）。

边界：只读源码，不修改业务注释或变量。`--staged` 用 git 索引快照扫描（pre-commit）。
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import subprocess
import sys
import tokenize
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = Path(__file__).resolve().parent / "baseline" / "naming_comments.json"

RULES_VERSION = 1

SCAN_ROOTS: dict[str, tuple[str, ...]] = {
    "backend": ("backend/src", "backend/tests"),
    "frontend": ("frontend/src", "frontend/tests"),
}
SUPPORTED_SUFFIXES = (".py", ".ts", ".vue")
# 这些是代码文件但当前没有词法解析器：出现即 fail-closed，避免新语言静默漏检。
UNMAPPED_CODE_SUFFIXES = (
    ".pyi",
    ".js",
    ".jsx",
    ".tsx",
    ".mjs",
    ".cjs",
    ".mts",
    ".cts",
    ".svelte",
)
EXCLUDED_DIRS = {
    "__pycache__",
    "node_modules",
    "dist",
    "build",
    "coverage",
    "test-results",
    "playwright-report",
    "htmlcov",
}
EXCLUDED_SUFFIXES = (".d.ts", ".gen.ts", ".generated.ts", ".min.js")

KIND_IDENTIFIER_BATCH = "identifier_batch"
KIND_IDENTIFIER_DATE = "identifier_date"
KIND_COMMENT_BATCH = "comment_batch"
KIND_TEST_TITLE_BATCH = "test_title_batch"
KIND_COMMENT_MARKER = "comment_marker"
KINDS = (
    KIND_IDENTIFIER_BATCH,
    KIND_IDENTIFIER_DATE,
    KIND_COMMENT_BATCH,
    KIND_TEST_TITLE_BATCH,
    KIND_COMMENT_MARKER,
)
KIND_LABELS = {
    KIND_IDENTIFIER_BATCH: "标识符批次前缀",
    KIND_IDENTIFIER_DATE: "标识符日期后缀",
    KIND_COMMENT_BATCH: "注释/文档批次号",
    KIND_TEST_TITLE_BATCH: "测试标题批次号",
    KIND_COMMENT_MARKER: "注释/标题标记词",
}

# 批次 token：与审计报告口径一致，但排除 INV/R10/Q-R 永久编号与裸 P0–P5。
_BATCH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"Wave|WAVE|"
    r"批次\s*\d*|"
    r"本批|"
    r"G-\d{1,3}(?:-[A-Za-z0-9]+)*|"
    r"[BWPFRSOGE]\d{1,4}(?:-[A-Za-z0-9]+)*"
    r")(?![A-Za-z0-9_])"
)
_PERMANENT_COMMENT_RE = re.compile(
    r"INV[-_][A-Za-z0-9_/-]+"  # INV-R10-12 / INV_S3_01
    r"|\bR10(?:[-_][A-Za-z0-9]+)*\b"  # R10-12 / R10_AUDIT_ACTION
    r"|\bQ-R\d+\b"  # Q-R9 裁决编号
)
# 裸 P0–P5 是严重级别/优先级；P2-05 这类带任务号后缀仍算开发批次。
_BARE_PRIORITY_RE = re.compile(r"\bP[0-5]\b(?!-)")
# 只有“开发临时方案”才是债；临时文件/库/账号、临时故障/休市、临时 E2E/策略等
# 都是正常技术或测试语义，排除后不计标记。
_TECHNICAL_TEMP_RE = re.compile(
    r"临时\s*(?:故障|休市|覆盖|建|注入|失败|改|绕行|设为|方案|"
    r"库|日历|交易日历|[Ee]2[Ee]|策略|账号|态|参数|"
    r"文件|目录|文件夹|数据库|表|账户|端口|进程|变量|值|数据|DATA_ROOT|Parquet|"
    r"快照|缓存|连接|对象|路径|证书|文件系统|容器|服务|会话|锁|环境|工作区|副本|占位|"
    r"[Ff]low)"
)
# 注意：这里只排除正常技术/测试短语；「临时兼容层」「临时补丁」「临时方案兼容」
# 等开发债仍会命中——不要用 `临时\S+` 之类的宽泛规则放行。
_MARKER_RES = (
    ("TODO", re.compile(r"\bTODO\b")),
    ("FIXME", re.compile(r"\bFIXME\b")),
    ("HACK", re.compile(r"\bHACK\b")),
    ("XXX", re.compile(r"\bXXX\b")),
    ("兼容", re.compile(r"兼容")),
)
_TEMP_MARKER_RE = re.compile(r"临时")
# lint 抑制指令（`noqa` / `noqa: BLE001,F401`）。只剥离指令本身，后面用 `-`
# 写的真实豁免原因仍参与批次/兼容/临时检测，避免整行跳过掩盖开发债。
_NOQA_DIRECTIVE_RE = re.compile(
    r"\bnoqa\b(?:\s*:\s*[A-Za-z]{1,4}\d{3,4}"
    r"(?:\s*[,\s]\s*[A-Za-z]{1,4}\d{3,4})*)?",
    re.IGNORECASE,
)
# 常见 lint 规则码（ruff/flake8/bandit 等）：`F401`/`BLE001`/`SLF001` 等 3–4
# 位规则号看起来像批次 token，剥离后避免误报；1–2 位批次（B7/F80/S02）不受影响。
_COMMON_LINT_CODE_RE = re.compile(
    r"\b(?:ANN|ARG|AIR|ASYNC|BLE|C4|COM|CPY|D|DJ|DTZ|E|EM|ERA|EXE|F|FA|FBT|"
    r"FLY|FURB|G|I|ICN|INP|INT|ISC|LOG|N|NPY|PD|PERF|PGH|PIE|PL|PLC|PLE|"
    r"PLR|PLW|PT|PTH|PYI|Q|RET|RSE|RUF|S|SIM|SLF|T|TCH|TD|TID|TRY|UP|W)"
    r"\d{3,4}\b"
)


def _strip_lint_suppression(text: str) -> str:
    """剥离 `noqa` 指令与 lint 规则码，保留真实说明文本供语义检测。"""
    without_noqa = _NOQA_DIRECTIVE_RE.sub(" ", text)
    return _COMMON_LINT_CODE_RE.sub(" ", without_noqa)

# 标识符批次前缀只认 1–2 位数字：3–4 位在存量里多为 Alembic revision、
# 合约/排名测试数据（B015_REVISION、R235、B2701），不是开发批次。
_BATCH_IDENTIFIER_RE = re.compile(
    r"(?:^|_)[a-z]\d{1,2}(?:[a-z])?_", re.IGNORECASE
)
_BATCH_CAMEL_RE = re.compile(r"^(?:A0|[A-Z]\d{1,2}[A-Z])")
_DATE_IDENTIFIER_RE = re.compile(r"_(?:19|20)\d{6}$")

_TS_TITLE_RE = re.compile(
    r"\b(?:describe|it|test)(?:\.(?:only|skip|concurrent))?\s*\(\s*"
    r"(?P<quote>[\"'`])(?P<title>[^\"'`\n]*?)(?P=quote)"
)
_HTML_COMMENT_RE = re.compile(r"<!--(?P<body>.*?)-->", re.DOTALL)
_SCRIPT_BLOCK_RE = re.compile(
    r"<script\b[^>]*>(?P<body>.*?)</script>", re.DOTALL | re.IGNORECASE
)


class GitError(RuntimeError):
    """git 命令失败。"""


class ScanError(RuntimeError):
    """源码无法解析或出现未映射文件。"""


@dataclass(frozen=True)
class Hit:
    """一处命中。"""

    path: str
    line: int
    kind: str
    token: str
    text: str


def _fail(message: str, code: int = 2) -> NoReturn:
    print(f"[naming-comments] 失败: {message}", file=sys.stderr)
    raise SystemExit(code)


def _git(*args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args],
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise GitError(f"git 不可用: {exc}") from exc
    if proc.returncode != 0:
        raise GitError(proc.stderr.strip() or f"git {' '.join(args)} 退出码 {proc.returncode}")
    return proc.stdout


def _commit_meta() -> tuple[str, str]:
    try:
        if not _git("rev-parse", "--verify", "--quiet", "HEAD").strip():
            return "", ""
        return _git("rev-parse", "HEAD").strip(), _git(
            "show", "-s", "--format=%cI", "HEAD"
        ).strip()
    except GitError:
        return "", ""


# ---------------------------------------------------------------------------
# 词法扫描
# ---------------------------------------------------------------------------


def _is_excluded(rel: str) -> bool:
    parts = rel.split("/")
    if any(part in EXCLUDED_DIRS for part in parts):
        return True
    return rel.endswith(EXCLUDED_SUFFIXES)


def _python_comments_and_names(text: str, path: str) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    comments: list[tuple[int, str]] = []
    names: list[tuple[int, str]] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                comments.append((token.start[0], token.string))
            elif token.type == tokenize.NAME:
                names.append((token.start[0], token.string))
    except (tokenize.TokenError, IndentationError) as exc:
        raise ScanError(f"{path}: Python tokenize 失败: {exc}") from exc
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise ScanError(f"{path}: Python AST 解析失败: {exc}") from exc
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                comments.append((getattr(node, "lineno", 1), doc))
    return comments, names


@dataclass
class TsLex:
    """TS/Vue 词法结果：注释、字符串标题、代码中的标识符。"""

    comments: list[tuple[int, str]]
    titles: list[tuple[int, str]]
    names: list[tuple[int, str]]


def _lex_ts(text: str) -> TsLex:
    """轻量 TS 词法：剥离注释/字符串，提取标识符与 describe/it/test 标题。"""
    n = len(text)
    code = list(text)
    comments: list[tuple[int, str]] = []
    titles: list[tuple[int, str]] = []
    i = 0
    line = 1
    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch in ('"', "'", "`"):
            start = i
            start_line = line
            quote = ch
            i += 1
            while i < n:
                current = text[i]
                if current == "\\":
                    code[i] = " "
                    if i + 1 < n:
                        if text[i + 1] == "\n":
                            line += 1
                            code[i + 1] = "\n"
                        else:
                            code[i + 1] = " "
                        i += 2
                        continue
                if current == quote:
                    code[i] = " "
                    i += 1
                    break
                if current == "\n":
                    line += 1
                    code[i] = "\n"
                else:
                    code[i] = " "
                i += 1
            content = text[start + 1 : max(start + 1, i - 1)]
            prefix = "".join(code[max(0, start - 80) : start])
            if _TS_TITLE_RE.search(prefix + quote + content + quote):
                titles.append((start_line, content))
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            start = i
            end = text.find("\n", i)
            if end < 0:
                end = n
            comments.append((line, text[start:end]))
            for pos in range(start, end):
                code[pos] = " "
            i = end
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            start = i
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
            body = text[start:end]
            line += body.count("\n")
            comments.append((line - body.count("\n"), body))
            for pos in range(start, end):
                if code[pos] != "\n":
                    code[pos] = " "
            i = end
            continue
        i += 1

    code_text = "".join(code)
    names = [(line, token) for line, _, token in _identifier_tokens(code_text)]
    return TsLex(comments=comments, titles=titles, names=names)


def _identifier_tokens(text: str) -> list[tuple[int, int, str]]:
    tokens: list[tuple[int, int, str]] = []
    for match in re.finditer(r"[A-Za-z_$][\w$]*", text):
        token = match.group(0)
        if token in {"true", "false", "null", "undefined", "this", "new", "return"}:
            continue
        line = text.count("\n", 0, match.start()) + 1
        tokens.append((line, match.start(), token))
    return tokens


def _scan_python(path: str, text: str) -> tuple[list[Hit], list[tuple[int, str]]]:
    comments, names = _python_comments_and_names(text, path)
    hits: list[Hit] = []
    for line, name in names:
        hits.extend(_identifier_hits(path, line, name))
    for line, comment in comments:
        hits.extend(_comment_hits(path, line, comment))
    return hits, names


def _scan_ts(path: str, text: str) -> list[Hit]:
    lex = _lex_ts(text)
    hits: list[Hit] = []
    for line, name in lex.names:
        hits.extend(_identifier_hits(path, line, name))
    for line, comment in lex.comments:
        hits.extend(_comment_hits(path, line, comment))
    for line, title in lex.titles:
        tokens = _batch_tokens(title)
        for token in tokens:
            hits.append(Hit(path, line, KIND_TEST_TITLE_BATCH, token, title.strip()))
        for marker in _markers(title):
            hits.append(Hit(path, line, KIND_COMMENT_MARKER, marker, title.strip()))
    return hits


def _scan_vue(path: str, text: str) -> list[Hit]:
    hits: list[Hit] = []
    # 只对 script 块做 TS 词法；HTML 注释单独提取，避免把模板当 JS。
    for match in _HTML_COMMENT_RE.finditer(text):
        line = text.count("\n", 0, match.start()) + 1
        body = match.group("body")
        hits.extend(_comment_hits(path, line, body))
    for match in _SCRIPT_BLOCK_RE.finditer(text):
        base_line = text.count("\n", 0, match.start("body"))
        body = match.group("body")
        lex = _lex_ts(body)
        for line, name in lex.names:
            hits.extend(_identifier_hits(path, base_line + line, name))
        for line, comment in lex.comments:
            hits.extend(_comment_hits(path, base_line + line, comment))
        for line, title in lex.titles:
            tokens = _batch_tokens(title)
            for token in tokens:
                hits.append(
                    Hit(path, base_line + line, KIND_TEST_TITLE_BATCH, token, title.strip())
                )
            for marker in _markers(title):
                hits.append(
                    Hit(path, base_line + line, KIND_COMMENT_MARKER, marker, title.strip())
                )
    return hits


def _identifier_hits(path: str, line: int, name: str) -> list[Hit]:
    lowered = name.lower()
    # 永久/正常语义 allowlist：
    # - INV_* / R10_*：风控不变量编号；
    # - E2E：端到端测试，不是 E2 批次；
    # - *_REVISION：Alembic revision 常量，改动会破坏迁移历史。
    if (
        lowered.startswith(("inv_", "e2e_", "e2e"))
        or "e2e" in lowered
        or (("script" in path.lower() or "/scripts/" in path) and re.search(r"(?:^|_)l[789]", lowered))
        or re.search(r"(?:^|_)v\d+_", lowered)
        or lowered.endswith("_revision")
    ):
        return []
    hits: list[Hit] = []
    if _BATCH_IDENTIFIER_RE.search(name) or _BATCH_CAMEL_RE.search(name):
        # 形如 R10_AUDIT_ACTION 的永久不变量编号已在上面放行。
        hits.append(Hit(path, line, KIND_IDENTIFIER_BATCH, name, name))
    if _DATE_IDENTIFIER_RE.search(name):
        hits.append(Hit(path, line, KIND_IDENTIFIER_DATE, name, name))
    return hits


def _batch_tokens(text: str) -> list[str]:
    cleaned = _PERMANENT_COMMENT_RE.sub("", text)
    cleaned = _BARE_PRIORITY_RE.sub("", cleaned)
    return [match.group(0) for match in _BATCH_TOKEN_RE.finditer(cleaned)]


def _markers(text: str) -> list[str]:
    markers = [label for label, pattern in _MARKER_RES if pattern.search(text)]
    if _TEMP_MARKER_RE.search(_TECHNICAL_TEMP_RE.sub("", text)):
        markers.append("临时")
    return markers


def _comment_hits(path: str, line: int, text: str) -> list[Hit]:
    # 只剥离 noqa 指令与规则码，不整行跳过：`# noqa: BLE001 - <原因>` 中的
    # 真实原因若含批次/兼容/临时语义仍要命中。
    cleaned = _strip_lint_suppression(text)
    if not cleaned.strip(" #\t\r\n"):
        return []
    hits: list[Hit] = []
    for token in _batch_tokens(cleaned):
        hits.append(Hit(path, line, KIND_COMMENT_BATCH, token, text.strip()))
    for marker in _markers(cleaned):
        hits.append(Hit(path, line, KIND_COMMENT_MARKER, marker, text.strip()))
    return hits


def _scan_text(path: str, text: str) -> list[Hit]:
    if path.endswith(".py"):
        return _scan_python(path, text)[0]
    if path.endswith(".vue"):
        return _scan_vue(path, text)
    return _scan_ts(path, text)


# ---------------------------------------------------------------------------
# 文件枚举
# ---------------------------------------------------------------------------


def _scope_roots(scope: str) -> list[str]:
    if scope == "all":
        return [root for roots in SCAN_ROOTS.values() for root in roots]
    return list(SCAN_ROOTS[scope])


def _worktree_files(scope: str) -> list[str]:
    files: list[str] = []
    for root in _scope_roots(scope):
        base = REPO_ROOT / root
        if not base.is_dir():
            raise ScanError(f"扫描根缺失: {root}（fail-closed）")
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            if _is_excluded(rel):
                continue
            files.append(rel)
    return files


def _staged_files(scope: str) -> list[str]:
    try:
        output = _git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "--")
    except GitError as exc:
        raise ScanError(f"读取暂存区失败: {exc}（fail-closed）") from exc
    files: list[str] = []
    for rel in output.splitlines():
        if not any(rel.startswith(root + "/") for root in _scope_roots(scope)):
            continue
        if _is_excluded(rel):
            continue
        files.append(rel)
    return files


def _read_staged(rel: str) -> str:
    try:
        return _git("show", f":{rel}")
    except GitError as exc:
        raise ScanError(f"读取暂存区内容失败: {rel}: {exc}") from exc


def _unmapped(files: list[str]) -> list[str]:
    return [
        rel
        for rel in files
        if rel.endswith(UNMAPPED_CODE_SUFFIXES) and not rel.endswith(EXCLUDED_SUFFIXES)
    ]


def scan_scope(scope: str, *, staged: bool) -> tuple[dict[str, Counter[str]], list[Hit]]:
    files = _staged_files(scope) if staged else _worktree_files(scope)
    unmapped = _unmapped(files)
    if unmapped:
        preview = ", ".join(unmapped[:5])
        raise ScanError(
            f"未映射代码文件类型（{len(unmapped)} 个）: {preview}；"
            "请扩展 naming_comments.py 词法或移出扫描目录（fail-closed）"
        )
    by_file: dict[str, Counter[str]] = {}
    all_hits: list[Hit] = []
    for rel in files:
        suffix = Path(rel).suffix
        if suffix not in SUPPORTED_SUFFIXES:
            continue
        text = _read_staged(rel) if staged else (REPO_ROOT / rel).read_text(encoding="utf-8")
        try:
            hits = _scan_text(rel, text)
        except (UnicodeDecodeError, OSError) as exc:
            raise ScanError(f"读取/解析失败: {rel}: {exc}") from exc
        if not hits:
            continue
        counter: Counter[str] = Counter()
        for hit in hits:
            counter[hit.kind] += 1
        by_file[rel] = counter
        all_hits.extend(hits)
    return by_file, all_hits


def _scope_counts(by_file: dict[str, Counter[str]]) -> dict[str, int]:
    totals: Counter[str] = Counter()
    for counts in by_file.values():
        totals.update(counts)
    return {kind: totals.get(kind, 0) for kind in KINDS if totals.get(kind, 0)}


# ---------------------------------------------------------------------------
# 基线
# ---------------------------------------------------------------------------


def _relative(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def load_baseline(path: Path = BASELINE_PATH) -> dict:
    if not path.exists():
        _fail(
            f"基线缺失: {_relative(path)}；"
            "运行 `bash scripts/quality/ratchet.sh baseline --update --reason <原因>`"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _fail(f"基线损坏: {_relative(path)} ({exc})；不得按空基线放行")
    if data.get("version") != 1 or not isinstance(data.get("scopes"), dict):
        _fail(f"基线结构不合法: {_relative(path)}（需要 version=1 + scopes 对象）")
    if data.get("rules_version") != RULES_VERSION:
        _fail(
            f"基线规则版本 {data.get('rules_version')!r} != {RULES_VERSION}；"
            "检测规则已变化，运行 baseline --update --reason 重新冻结存量"
        )
    for scope, entry in data["scopes"].items():
        if scope not in SCAN_ROOTS:
            _fail(f"基线 scope 非法: {scope!r}")
        if not isinstance(entry, dict) or not isinstance(entry.get("files"), dict):
            _fail(f"基线 scope 结构非法: {scope!r}（需要 files 对象）")
        files = entry["files"]
        totals: Counter[str] = Counter()
        for rel, counts in files.items():
            if not isinstance(rel, str) or not any(
                rel.startswith(root + "/") for root in SCAN_ROOTS[scope]
            ):
                _fail(f"基线文件不属于 scope {scope}: {rel!r}")
            if not rel.endswith(SUPPORTED_SUFFIXES):
                _fail(f"基线文件类型不支持: {rel!r}")
            if not isinstance(counts, dict):
                _fail(f"基线文件条目非法: {rel!r}")
            for kind, value in counts.items():
                if kind not in KINDS or not isinstance(value, int) or value <= 0:
                    _fail(f"基线命中非法: {rel}.{kind!r}={value!r}")
                totals[kind] += value
        recorded = entry.get("totals")
        if recorded is not None:
            if not isinstance(recorded, dict):
                _fail(f"基线 totals 非法: {scope!r}")
            normalized = {kind: value for kind, value in recorded.items() if value}
            if normalized != dict(totals):
                _fail(f"基线 totals 与 files 汇总不一致: {scope!r}")
    return data


def _write_json(data: dict) -> None:
    BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    BASELINE_PATH.write_text(text, encoding="utf-8")


def _comparable(data: dict) -> dict:
    """只比较 scopes；commit/rules_version 是生成元数据。"""
    return {"version": data.get("version"), "scopes": data.get("scopes")}


def _scope_entry(by_file: dict[str, Counter[str]]) -> dict:
    files = {
        rel: {kind: value for kind, value in sorted(counts.items()) if value > 0}
        for rel, counts in sorted(by_file.items())
    }
    return {"files": files, "totals": _scope_counts(by_file)}


def _parse_scope_arg(scope: str) -> list[str]:
    return ["backend", "frontend"] if scope == "all" else [scope]


def cmd_check(args: argparse.Namespace) -> int:
    baseline = load_baseline()
    failures: list[str] = []
    tighter: list[str] = []
    mode = "暂存区（git 索引）" if args.staged else "工作区"

    for scope in _parse_scope_arg(args.scope):
        entry = baseline["scopes"].get(scope)
        if entry is None:
            failures.append(f"{scope}: baseline 未登记该范围（先运行 baseline --update --reason）")
            continue
        try:
            by_file, _ = scan_scope(scope, staged=args.staged)
        except ScanError as exc:
            _fail(str(exc))
        frozen = entry["files"]
        for rel, counts in by_file.items():
            base_counts = frozen.get(rel)
            if base_counts is None:
                total = sum(counts.values())
                failures.append(
                    f"{rel}: 新增文件含 {total} 处批次/标记命中（baseline 未登记；先语义化命名/注释）"
                )
                continue
            for kind, value in counts.items():
                baseline_value = base_counts.get(kind, 0)
                if value > baseline_value:
                    failures.append(
                        f"{rel}: {KIND_LABELS[kind]} {value} 处 > baseline {baseline_value}"
                        "（只减不增）"
                    )
                elif value < baseline_value:
                    tighter.append(f"{rel}: {KIND_LABELS[kind]} {value} < {baseline_value}（可收紧）")
        if not args.staged:
            for rel in frozen:
                if rel not in by_file:
                    tighter.append(f"{rel}: 命中已清零（可收紧）")

    print(f"[naming-comments] 检查范围={args.scope} 模式={mode}")
    if not args.staged:
        for shown, item in enumerate(tighter):
            if shown >= 10:
                print(f"[naming-comments] INFO  另有 {len(tighter) - shown} 条可收紧项")
                break
            print(f"[naming-comments] INFO  {item}")
    if failures:
        for failure in failures:
            print(f"[naming-comments] FAIL  {failure}", file=sys.stderr)
        return 1
    print("[naming-comments] OK")
    return 0


def cmd_baseline(args: argparse.Namespace) -> int:
    if args.update and not args.reason.strip():
        _fail("--update 必须同时提供 --reason <原因>（baseline 更新需可审计）")

    old_exists = BASELINE_PATH.exists()
    old = load_baseline() if old_exists else {
        "version": 1,
        "rules_version": RULES_VERSION,
        "scopes": {},
    }
    merged_scopes: dict[str, dict] = {}
    for scope, entry in old.get("scopes", {}).items():
        if scope not in _parse_scope_arg(args.scope):
            merged_scopes[scope] = entry

    for scope in _parse_scope_arg(args.scope):
        try:
            by_file, _ = scan_scope(scope, staged=False)
        except ScanError as exc:
            _fail(str(exc))
        current = _scope_entry(by_file)
        previous = old.get("scopes", {}).get(scope)
        if previous is not None:
            previous_files = previous.get("files", {})
            for rel, counts in current["files"].items():
                base_counts = previous_files.get(rel)
                if base_counts is None:
                    print(
                        f"[naming-comments] REFUSE  {rel}: 新增文件含批次/标记命中；"
                        "先语义化命名/注释，不能直接写入 baseline",
                        file=sys.stderr,
                    )
                    return 1
                for kind, value in counts.items():
                    baseline_value = base_counts.get(kind, 0)
                    if value > baseline_value:
                        print(
                            f"[naming-comments] REFUSE  {rel}: {KIND_LABELS[kind]} "
                            f"{baseline_value} -> {value}（只允许收紧）",
                            file=sys.stderr,
                        )
                        return 1
        merged_scopes[scope] = current

    commit, commit_date = _commit_meta()
    candidate = {
        "version": 1,
        "rules_version": RULES_VERSION,
        "commit": commit,
        "commit_date": commit_date,
        "scopes": merged_scopes,
    }

    if not args.update:
        if not old_exists:
            _fail("基线不存在；先运行 `ratchet.sh baseline --update --reason <原因>` 生成")
        if _comparable(candidate) != _comparable(old):
            print(
                "[naming-comments] 基线待更新（只允许收紧）；"
                "运行 `bash scripts/quality/ratchet.sh baseline --update --reason <原因>`",
                file=sys.stderr,
            )
            return 1
        print("[naming-comments] baseline 一致")
        return 0

    _write_json(candidate)
    total = sum(sum(scope["totals"].values()) for scope in merged_scopes.values())
    print(
        f"[naming-comments] 已写入 {_relative(BASELINE_PATH)} "
        f"(scope={len(merged_scopes)}, 命中 {total} 处)"
    )
    return 0


def cmd_explain(args: argparse.Namespace) -> int:
    baseline = load_baseline()
    target = args.target.strip()
    scopes = _parse_scope_arg(args.scope)
    if not target:
        print(
            f"[naming-comments] baseline commit={baseline.get('commit', '')[:12]} "
            f"rules_version={baseline.get('rules_version')}"
        )
        for scope in scopes:
            entry = baseline["scopes"].get(scope)
            if entry is None:
                print(f"  {scope}: 未登记")
                continue
            totals = entry.get("totals", {})
            summary = ", ".join(
                f"{KIND_LABELS[kind]}={totals.get(kind, 0)}" for kind in KINDS
            )
            print(f"  {scope}: {len(entry['files'])} 个文件；{summary}")
            top = sorted(
                entry["files"].items(),
                key=lambda item: sum(item[1].values()),
                reverse=True,
            )[:10]
            for rel, counts in top:
                print(f"    {rel}: {sum(counts.values())} 处")
        return 0

    found = False
    for scope in scopes:
        try:
            by_file, hits = scan_scope(scope, staged=False)
        except ScanError as exc:
            _fail(str(exc))
        entry = baseline["scopes"].get(scope, {})
        frozen_files = entry.get("files", {})
        if target in by_file or target in frozen_files:
            found = True
            print(f"[naming-comments] {scope}: {target}")
            print(f"  当前: {dict(by_file.get(target, {})) if target in by_file else '无命中'}")
            print(f"  基线: {frozen_files.get(target, '未登记')}")
            for hit in hits:
                if hit.path == target:
                    print(f"    {hit.path}:{hit.line} [{hit.kind}] {hit.token} :: {hit.text[:120]}")
            continue
        if target in KINDS:
            found = True
            print(f"[naming-comments] {scope}: {KIND_LABELS[target]} 基线={entry.get('totals', {}).get(target, 0)}")
            shown = 0
            for hit in hits:
                if hit.kind != target:
                    continue
                print(f"    {hit.path}:{hit.line} {hit.token} :: {hit.text[:120]}")
                shown += 1
                if shown >= 30:
                    print("    ...（截断，最多显示 30 条）")
                    break
    if not found:
        _fail(f"未找到目标: {target}（可为文件路径或类别 {', '.join(KINDS)}）")
    return 0


def cmd_selftest(_args: argparse.Namespace) -> int:
    """noqa 剥离口径自测：纯规则码不命中，真实豁免原因仍参与检测。"""
    cases = (
        ("# noqa: F401", []),
        ("# noqa: BLE001, SLF001", []),
        ("# 普通说明 F401", []),
        ("# noqa: BLE001 - 兼容旧契约", [(KIND_COMMENT_MARKER, "兼容")]),
        ("# noqa: BLE001 - 临时补丁", [(KIND_COMMENT_MARKER, "临时")]),
        (
            "# noqa: BLE001, SLF001 - G-09-D 暂缓",
            [(KIND_COMMENT_BATCH, "G-09-D")],
        ),
        ("# noqa - 批次3 收尾", [(KIND_COMMENT_BATCH, "批次3")]),
        ("# noqa: BLE001 - 临时文件损坏", []),
        ("# noqa: BLE001 - 心跳异常不能拖垮主循环", []),
    )
    for text, expected in cases:
        got = [(hit.kind, hit.token) for hit in _comment_hits("selftest.py", 1, text)]
        if got != expected:
            print(
                f"[naming-comments] selftest FAIL: {text!r} -> {got!r}"
                f"（期望 {expected!r}）",
                file=sys.stderr,
            )
            return 1
    print("[naming-comments] selftest OK")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="命名与注释批次号 ratchet（G-09-A）")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="检查批次/标记 vs baseline")
    check.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    check.add_argument("--staged", action="store_true", help="只检查暂存区（pre-commit）")
    check.set_defaults(func=cmd_check)

    baseline = sub.add_parser("baseline", help="校验或更新命名/注释基线")
    baseline.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    baseline.add_argument("--update", action="store_true", help="写入基线（只允许收紧）")
    baseline.add_argument("--reason", default="", help="更新原因（--update 必填）")
    baseline.set_defaults(func=cmd_baseline)

    explain = sub.add_parser("explain", help="打印基线存量或定位命中")
    explain.add_argument("target", nargs="?", default="")
    explain.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    explain.set_defaults(func=cmd_explain)

    selftest = sub.add_parser("selftest", help="noqa 剥离口径自测")
    selftest.set_defaults(func=cmd_selftest)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
