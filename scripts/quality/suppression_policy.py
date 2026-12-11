"""前端抑制语法门禁（WQ-FE）：禁止无原因的前端 lint/类型抑制。

扫描 `frontend/src`、`frontend/tests` 的 `.ts/.tsx/.js/.vue`，只认注释中的真实指令：

- 行级：`eslint-disable-next-line` / `eslint-disable-line` / `@ts-ignore` /
  `@ts-expect-error`，必须带 `-- <原因>`，原因去空白后 >=8 字符，且不能只是
  TODO/暂缓/规则码/开发批次号；
- 文件级：`eslint-disable`（非 next-line/line）与 `@ts-nocheck` 一律禁止。

本脚本是独立于 ESLint/npm 的标准库门禁，不读取 ESLint 配置、不新增依赖；
`--staged` 读取 git 索引，供 pre-commit 使用。当前基线为 0，不提供 baseline 命令：
发现存量无原因抑制时先报告，不得通过放宽规则或基线绕过。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("frontend/src", "frontend/tests")
TARGET_SUFFIXES = (".ts", ".tsx", ".js", ".vue")

FILE_KINDS = ("eslint-disable", "@ts-nocheck")

_DIRECTIVE_PATTERNS = (
    ("eslint-disable-next-line", re.compile(r"^eslint-disable-next-line(?:\s|$)")),
    ("eslint-disable-line", re.compile(r"^eslint-disable-line(?:\s|$)")),
    ("eslint-disable", re.compile(r"^eslint-disable(?![\w-])")),
    ("@ts-ignore", re.compile(r"^@ts-ignore(?:\s|$)")),
    ("@ts-expect-error", re.compile(r"^@ts-expect-error(?:\s|$)")),
    ("@ts-nocheck", re.compile(r"^@ts-nocheck(?:\s|$)")),
)

_PLACEHOLDER_REASONS = {
    "todo",
    "fixme",
    "tbd",
    "hack",
    "xxx",
    "暂缓",
    "待定",
    "以后",
    "后续",
    "临时",
    "无",
    "none",
}
_PLACEHOLDER_PREFIX_RE = re.compile(
    r"^(?:todo|fixme|tbd|hack|xxx|暂缓|待定|以后|后续)",
    re.IGNORECASE,
)
_BATCH_RE = re.compile(
    r"^(?:"
    r"Wave\s*\d*|批次\s*\d*|本批|"
    r"WQ-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*|"
    r"G-\d{1,3}(?:-[A-Za-z0-9]+)*|"
    r"[BWPFRSOGE]\d{1,4}(?:-[A-Za-z0-9]+)*"
    r")$",
    re.IGNORECASE,
)
_RULE_CODE_RE = re.compile(
    r"^(?:"
    r"@[\w.-]+/[\w./-]+"
    r"|[a-z][\w.-]*/[\w./-]+"
    r"|no-[a-z][\w-]*"
    r"|eqeqeq|curly|semi|quotes"
    r")$",
    re.IGNORECASE,
)


class SuppressionPolicyError(RuntimeError):
    """基础设施/输入错误（fail-closed，退出码 2）。"""


@dataclass(frozen=True)
class Comment:
    """扫描器提取的一段注释内容（块注释按行拆开）。"""

    line: int
    text: str


@dataclass(frozen=True)
class Violation:
    """一条不合规的抑制指令。"""

    path: str
    line: int
    kind: str
    problem: str
    reason: str | None = None


def _iter_comments(source: str) -> Iterator[Comment]:
    """逐行产出注释片段，跳过字符串/模板字符串中的伪指令。

    只做识别注释边界所需的最小词法：字符串（含模板跨行）、块注释、HTML 注释
    与正则字面量。不解析表达式，${...} 内的注释不支持（宁可漏报不误报）。
    """
    in_block = False
    in_html = False
    in_regex = False
    in_regex_class = False
    quote: str | None = None
    last_significant: str | None = None
    chunk = ""

    for lineno, line in enumerate(source.splitlines(), 1):
        i = 0
        while i < len(line):
            ch = line[i]

            if in_block:
                if ch == "*" and i + 1 < len(line) and line[i + 1] == "/":
                    yield Comment(lineno, chunk)
                    chunk = ""
                    in_block = False
                    i += 2
                    continue
                chunk += ch
                i += 1
                continue

            if in_html:
                if line.startswith("-->", i):
                    yield Comment(lineno, chunk)
                    chunk = ""
                    in_html = False
                    i += 3
                    continue
                chunk += ch
                i += 1
                continue

            if in_regex:
                if ch == "\\":
                    i += 2
                    continue
                if ch == "[":
                    in_regex_class = True
                elif ch == "]" and in_regex_class:
                    in_regex_class = False
                elif ch == "/" and not in_regex_class:
                    in_regex = False
                    last_significant = ")"
                i += 1
                continue

            if quote is not None:
                if ch == "\\":
                    i += 2
                    continue
                if ch == quote:
                    quote = None
                    last_significant = ")"
                i += 1
                continue

            if ch.isspace():
                i += 1
                continue

            if ch in ("'", '"', "`"):
                quote = ch
                i += 1
                continue

            if line.startswith("//", i):
                yield Comment(lineno, line[i + 2 :])
                i = len(line)
                continue

            if line.startswith("/*", i):
                in_block = True
                i += 2
                continue

            if line.startswith("<!--", i):
                in_html = True
                i += 4
                continue

            if ch == "/" and _regex_can_start(last_significant):
                in_regex = True
                in_regex_class = False
                i += 1
                continue

            last_significant = ch
            i += 1

        if in_block or in_html:
            yield Comment(lineno, chunk)
            chunk = ""
        if quote in ("'", '"'):
            # 普通字符串不允许裸换行；行末重置，避免单行引号错误吞掉后续文件。
            quote = None
        if in_regex:
            # 未闭合的正则按行容错，避免卡在正则状态。
            in_regex = False
            in_regex_class = False

    if in_block or in_html:
        yield Comment(len(source.splitlines()), chunk)


def _regex_can_start(last_significant: str | None) -> bool:
    """判断 `/` 是否可能开启正则字面量（用于跳过 `//` 假注释）。"""
    return last_significant is None or last_significant in "([{:;,=!&|?+-*%^~<>"


def _normalized_comment_text(text: str) -> str:
    """去掉块/HTML 注释的行首 `*` 与空白，便于判断指令是否位于注释开头。"""
    stripped = text.strip()
    if stripped.startswith("*"):
        stripped = stripped[1:].lstrip()
    return stripped


def _split_reason(remainder: str) -> tuple[list[str], str | None]:
    """从指令参数中拆出规则码与 `-- <原因>`。"""
    match = re.search(r"(?:^|\s)--\s+(.+)$", remainder)
    if match is None:
        return [token for token in re.split(r"[\s,]+", remainder.strip()) if token], None
    before = remainder[: match.start()].strip()
    codes = [token for token in re.split(r"[\s,]+", before) if token]
    reason = match.group(1).strip()
    return codes, reason or None


def _reason_problem(reason: str | None, codes: list[str]) -> str | None:
    """返回原因不合规的说明；合规返回 None。"""
    if not reason:
        return "缺少 `-- <原因>`"
    compact = re.sub(r"\s+", "", reason)
    if len(compact) < 8:
        return "原因去空白后不足 8 字符"
    if not re.search(r"[A-Za-z\u4e00-\u9fff]", compact):
        return "原因缺少说明文字"
    lowered = compact.lower()
    if lowered in _PLACEHOLDER_REASONS or _PLACEHOLDER_PREFIX_RE.match(compact):
        return "原因只是 TODO/暂缓等占位词"
    if lowered in {code.lower() for code in codes}:
        return "原因只是规则码"
    if _RULE_CODE_RE.fullmatch(compact):
        return "原因只是规则码"
    if _BATCH_RE.fullmatch(compact):
        return "原因只是开发批次号"
    return None


def _parse_comment(path: str, comment: Comment) -> Violation | None:
    text = _normalized_comment_text(comment.text)
    for kind, pattern in _DIRECTIVE_PATTERNS:
        match = pattern.match(text)
        if match is None:
            continue
        remainder = text[match.end() :].strip()
        if kind in FILE_KINDS:
            return Violation(
                path,
                comment.line,
                kind,
                "文件级抑制一律禁止",
            )
        codes, reason = _split_reason(remainder)
        problem = _reason_problem(reason, codes)
        if problem is not None:
            return Violation(path, comment.line, kind, problem, reason)
        return None
    return None


def _scan_source(path: str, source: str) -> list[Violation]:
    violations: list[Violation] = []
    for comment in _iter_comments(source):
        violation = _parse_comment(path, comment)
        if violation is not None:
            violations.append(violation)
    return violations


def _git(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise SuppressionPolicyError(f"git 不可用: {exc}") from exc
    if check and proc.returncode != 0:
        raise SuppressionPolicyError(
            f"git {' '.join(args)} 失败（退出码 {proc.returncode}）: {proc.stderr.strip()}"
        )
    return proc


def _ensure_git() -> None:
    proc = _git(["rev-parse", "--is-inside-work-tree"], check=False)
    if proc.returncode != 0 or proc.stdout.strip() != "true":
        raise SuppressionPolicyError("当前目录不是 git 工作树；门禁 fail-closed")


def _is_target(path: str) -> bool:
    return path.endswith(TARGET_SUFFIXES)


def _list_files(*, staged: bool) -> list[str]:
    """返回相对仓库根的目标文件；--staged 读取 git 索引。"""
    if staged:
        proc = _git(
            [
                "diff",
                "--cached",
                "--name-only",
                "--diff-filter=ACM",
                "--",
                *SCAN_DIRS,
            ]
        )
        return sorted(path for path in proc.stdout.splitlines() if _is_target(path))

    files: list[str] = []
    for scan_dir in SCAN_DIRS:
        root = REPO_ROOT / scan_dir
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if path.is_file() and path.suffix in TARGET_SUFFIXES:
                files.append(path.relative_to(REPO_ROOT).as_posix())
    if not files and not any((REPO_ROOT / scan_dir).is_dir() for scan_dir in SCAN_DIRS):
        raise SuppressionPolicyError(
            f"扫描目录不存在: {', '.join(SCAN_DIRS)}（门禁 fail-closed）"
        )
    return sorted(files)


def _read_source(relpath: str, *, staged: bool) -> str:
    if staged:
        proc = _git(["show", f":{relpath}"], check=False)
        if proc.returncode != 0:
            raise SuppressionPolicyError(
                f"读取索引文件失败: {relpath}（{proc.stderr.strip()}）"
            )
        return proc.stdout
    try:
        return (REPO_ROOT / relpath).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SuppressionPolicyError(f"读取源码失败: {relpath}（{exc}）") from exc


def scan(*, staged: bool) -> dict[str, object]:
    """扫描目标文件并返回结构化结果。"""
    if staged:
        _ensure_git()
    files = _list_files(staged=staged)
    violations: list[Violation] = []
    for relpath in files:
        violations.extend(_scan_source(relpath, _read_source(relpath, staged=staged)))
    return {
        "scanned_files": len(files),
        "total": len(violations),
        "violations": violations,
    }


def _format_violation(violation: Violation) -> str:
    return (
        f"{violation.path}:{violation.line}: [{violation.kind}] {violation.problem}"
    )


def _guard_report_only(*, staged: bool) -> None:
    """`--report-only` 只能本地观察，禁止进入 pre-commit/CI 硬门禁路径。"""
    if staged:
        raise SuppressionPolicyError(
            "--report-only 不得与 --staged 同用（pre-commit/ratchet 硬门禁路径）"
        )
    active = [name for name in ("CI", "GITLAB_CI", "PRE_COMMIT") if os.environ.get(name)]
    if active:
        raise SuppressionPolicyError(
            "--report-only 不得在 CI/pre-commit 环境使用"
            f"（检测到 {', '.join(active)}）"
        )
    print(
        "[suppression-policy][degraded] --report-only 已启用：违规只报告不阻断，禁止用于门禁",
        file=sys.stderr,
    )


def cmd_check(args: argparse.Namespace) -> int:
    staged = bool(args.staged)
    if getattr(args, "report_only", False):
        _guard_report_only(staged=staged)
    result = scan(staged=staged)
    violations = result["violations"]
    assert isinstance(violations, list)
    mode = "索引(staged)" if staged else "工作区"
    print(f"[suppression-policy] 扫描 {result['scanned_files']} 个前端文件（{mode}）")
    for violation in violations:
        assert isinstance(violation, Violation)
        print(f"[suppression-policy] 违规 {_format_violation(violation)}")
    if not violations:
        print("[suppression-policy] 通过：无无原因前端抑制")
        return 0
    if getattr(args, "report_only", False):
        print(
            f"[suppression-policy][degraded] {len(violations)} 处违规未阻断（仅接入观察）"
        )
        return 0
    print(
        f"[suppression-policy] 失败：{len(violations)} 处前端抑制缺少合规原因或为文件级抑制",
        file=sys.stderr,
    )
    return 1


def cmd_report(args: argparse.Namespace) -> int:
    result = scan(staged=bool(args.staged))
    violations = result["violations"]
    assert isinstance(violations, list)
    payload = {
        "scanned_files": result["scanned_files"],
        "total": result["total"],
        "by_kind": _count_by_kind(violations),
        "violations": [
            {
                "path": violation.path,
                "line": violation.line,
                "kind": violation.kind,
                "problem": violation.problem,
                "reason": violation.reason,
            }
            for violation in violations
            if isinstance(violation, Violation)
        ],
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"扫描文件: {payload['scanned_files']}")
        print(f"违规总数: {payload['total']}")
        for kind, count in payload["by_kind"].items():
            print(f"  {kind}: {count}")
    return 0


def _count_by_kind(violations: list[Violation]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for violation in violations:
        counts[violation.kind] = counts.get(violation.kind, 0) + 1
    return dict(sorted(counts.items()))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="前端抑制语法门禁（WQ-FE）")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="检查无原因/文件级前端抑制")
    check.add_argument(
        "--staged", action="store_true", help="只检查 git 索引（pre-commit）"
    )
    check.add_argument(
        "--report-only", action="store_true", help="只报告不阻断（本地接入观察）"
    )
    check.set_defaults(func=cmd_check)

    report = sub.add_parser("report", help="输出前端抑制统计")
    report.add_argument("--json", action="store_true", help="JSON 输出")
    report.add_argument("--staged", action="store_true", help="读取 git 索引")
    report.set_defaults(func=cmd_report)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except SuppressionPolicyError as exc:
        print(f"[suppression-policy] 失败: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
