#!/usr/bin/env python3
"""type: ignore 策略门禁：用 tokenize 精确统计真实指令，阻止新增无原因/无 code 抑制。

设计基线：docs/agents/quality-baseline.md §3.26（WQ-TYPE-A）。

口径：
- 只统计 Python `COMMENT` token 中的 `# type: ignore`；字符串/docstring 里的同名文本不计。
- 禁止无 code 的 `# type: ignore`（含裸指令与 `[]`），与 mypy `ignore-without-code` 双保险。
- 新增/被改行必须是 `# type: ignore[<code>[, <code>]]  # <原因>`：原因去空白后 ≥8 字符，
  且不得只是 TODO/暂缓/规则码/批次号。mypy 2.4 不接受 `] - <原因>`（会报
  `Invalid "type: ignore" comment` 并让抑制失效），因此原因用第二个 `#` 引入；
  旧 ` - ` 形式仍解析兼容，但新代码一律用 `#`。
- 存量按 scope 冻结 total / unreasoned，`check` 不允许任一增长；即便带合规原因，
  新增 ignore 也会让 total 上升而被拦截（只减不增）。
- `--staged` 读 git 索引，供 pre-commit 使用；`--base REF` 比较 merge-base 后的变更行。

fail-closed：无 git、baseline 缺失/损坏、源码解析失败、baseline 含 no-code 存量一律非 0；
禁止按空基线放行，禁止静默跳过。本脚本只读源码与 git，不改业务代码。
"""

from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = Path(__file__).resolve().parent / "baseline" / "typeignore_policy.json"

# 统计范围与 noqa_policy 保持一致；顺序固定，report 输出稳定。
SCOPES: tuple[str, ...] = (
    "backend/src",
    "backend/tests",
    "backend/scripts",
    "backend/migrations",
    ".devcontainer",
    "scripts/quality",
)

SCOPE_GROUPS: dict[str, tuple[str, ...]] = {
    "all": SCOPES,
    "backend": ("backend/src", "backend/tests", "backend/scripts", "backend/migrations"),
    "scripts": ("backend/scripts", "scripts/quality"),
    "quality": ("scripts/quality",),
    "devcontainer": (".devcontainer",),
}

_TYPE_IGNORE_RE = re.compile(r"^#\s*type\s*:\s*ignore\b(?P<rest>.*)$", re.IGNORECASE)
_TYPE_CODE_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_TYPE_CODE_LIST_RE = re.compile(r"^[a-z][a-z0-9-]*(?:\s*,\s*[a-z][a-z0-9-]*)*$")

_PLACEHOLDER_PREFIX_RE = re.compile(
    r"^(todo|fixme|xxx|hack|tbd|wip|na|n/a|暂缓|待定|待补|待办|以后|后续再说)\b",
    re.IGNORECASE,
)
_BATCH_RE = re.compile(
    r"^(?:WQ-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*|G-\d+(?:-[A-Z0-9]+)*|"
    r"B\d+(?:-[A-Z0-9]+)*|E\d+[a-z]?|Wave\d*|批次\d*|P[0-5](?:-\d+)*)$",
    re.IGNORECASE,
)
# 纯 mypy 规则码（如 `attr-defined`）不能当原因；普通单词（如 `upstream`）不误伤。
_MYPY_CODE_ONLY_RE = re.compile(r"^[a-z]+(?:-[a-z]+)+$")

# 变更行 reason 校验的最小长度。
MIN_REASON_LEN = 8


class TypeIgnorePolicyError(RuntimeError):
    """基础设施/配置错误（fail-closed，退出码 2）。"""


# ---------------------------------------------------------------------------
# git 辅助
# ---------------------------------------------------------------------------


def _git(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:  # git 不存在
        raise TypeIgnorePolicyError(f"git 不可用: {exc}") from exc
    if check and proc.returncode != 0:
        raise TypeIgnorePolicyError(f"git {' '.join(args)} 失败（退出码 {proc.returncode}）: {proc.stderr.strip()}")
    return proc


def _ensure_git() -> None:
    proc = _git(["rev-parse", "--is-inside-work-tree"], check=False)
    if proc.returncode != 0 or proc.stdout.strip() != "true":
        raise TypeIgnorePolicyError("当前目录不是 git 工作树；门禁 fail-closed")


def _scope_group(scope: str) -> tuple[str, ...]:
    if scope not in SCOPE_GROUPS:
        raise TypeIgnorePolicyError(f"未知 --scope {scope!r}；可选: {', '.join(SCOPE_GROUPS)}")
    return SCOPE_GROUPS[scope]


def _list_py_files(dirs: tuple[str, ...], *, staged: bool) -> list[str]:
    """返回相对仓库根、位于 dirs 内的 .py 文件。

    staged：读取 git 索引；否则读取工作区（含未跟踪、未忽略文件）。
    """
    tracked = _git(["ls-files", "--cached", "--", *dirs]).stdout.splitlines()
    files: list[str] = list(tracked)
    if not staged:
        untracked = _git(["ls-files", "--others", "--exclude-standard", "--", *dirs]).stdout.splitlines()
        files.extend(untracked)
    unique = sorted({path for path in files if path.endswith(".py")})
    if not staged:
        # 工作区中已删除、索引里尚未移除的文件没有源码可读；删除不会新增 type: ignore。
        unique = [path for path in unique if (REPO_ROOT / path).is_file()]
    return unique


def _read_source(relpath: str, *, staged: bool) -> str:
    if staged:
        proc = _git(["show", f":{relpath}"], check=False)
        if proc.returncode != 0:
            raise TypeIgnorePolicyError(f"读取索引文件失败: {relpath}（{proc.stderr.strip()}）")
        return proc.stdout
    try:
        return (REPO_ROOT / relpath).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TypeIgnorePolicyError(f"读取源码失败: {relpath}（{exc}）") from exc


# ---------------------------------------------------------------------------
# 解析 type: ignore 指令
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TypeIgnoreDirective:
    """一条真实 `# type: ignore` 指令。"""

    path: str
    line: int
    codes: tuple[str, ...]
    reason: str | None
    no_code: bool
    standard_reason_form: bool

    @property
    def has_valid_reason(self) -> bool:
        return _valid_reason(self.reason, self.codes)


@dataclass
class ScanResult:
    directives: list[TypeIgnoreDirective] = field(default_factory=list)
    files_with_ignore: set[str] = field(default_factory=set)

    @property
    def total(self) -> int:
        return len(self.directives)

    @property
    def unreasoned(self) -> int:
        return sum(1 for d in self.directives if not d.has_valid_reason)

    @property
    def no_code(self) -> int:
        return sum(1 for d in self.directives if d.no_code)

    @property
    def by_code(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for directive in self.directives:
            for code in directive.codes:
                counts[code] = counts.get(code, 0) + 1
        return counts


def _valid_reason(reason: str | None, codes: tuple[str, ...] = ()) -> bool:
    if reason is None:
        return False
    text = reason.strip()
    if len(text) < MIN_REASON_LEN:
        return False
    if _PLACEHOLDER_PREFIX_RE.match(text):
        return False
    if _BATCH_RE.match(text):
        return False
    if _MYPY_CODE_ONLY_RE.fullmatch(text) or text in codes:
        return False
    # 必须含字母或汉字，排除纯数字/标点。
    return bool(re.search(r"[A-Za-z\u4e00-\u9fff]", text))


def _parse_comment(path: str, line: int, comment: str) -> TypeIgnoreDirective | None:
    """解析 COMMENT token；非 type: ignore 返回 None。"""
    match = _TYPE_IGNORE_RE.match(comment)
    if match is None:
        return None
    rest = match.group("rest").strip()
    if not rest.startswith("["):
        return TypeIgnoreDirective(
            path=path,
            line=line,
            codes=(),
            reason=None,
            no_code=True,
            standard_reason_form=False,
        )
    close = rest.find("]")
    if close < 0:
        return TypeIgnoreDirective(
            path=path,
            line=line,
            codes=(),
            reason=None,
            no_code=True,
            standard_reason_form=False,
        )
    codes_part = rest[1:close].strip()
    after = rest[close + 1 :].strip()
    reason: str | None = None
    standard_reason_form = False
    if after.startswith("-"):
        reason = after[1:].strip() or None
        standard_reason_form = True
    elif after.startswith("#"):
        # mypy 2.4 只接受 `# type: ignore[code]  # <原因>`；`] - 原因` 会报 syntax。
        candidate = after[1:].strip()
        # 第二段若仍是抑制指令（如 `noqa: SLF001`），不能当原因。
        if not re.match(r"^(noqa|type\s*:|pragma\s*:|pyright\s*:)", candidate, re.IGNORECASE):
            reason = candidate or None
            standard_reason_form = True
    if not codes_part or not _TYPE_CODE_LIST_RE.match(codes_part):
        return TypeIgnoreDirective(
            path=path,
            line=line,
            codes=(),
            reason=reason,
            no_code=True,
            standard_reason_form=standard_reason_form,
        )
    codes = tuple(part.strip() for part in codes_part.split(",") if part.strip())
    if not codes or any(not _TYPE_CODE_RE.match(code) for code in codes):
        return TypeIgnoreDirective(
            path=path,
            line=line,
            codes=(),
            reason=reason,
            no_code=True,
            standard_reason_form=standard_reason_form,
        )
    return TypeIgnoreDirective(
        path=path,
        line=line,
        codes=codes,
        reason=reason,
        no_code=False,
        standard_reason_form=standard_reason_form,
    )


def _scan_file(path: str, source: str) -> ScanResult:
    result = ScanResult()
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        for token in tokens:
            if token.type != tokenize.COMMENT:
                continue
            directive = _parse_comment(path, token.start[0], token.string)
            if directive is None:
                continue
            result.directives.append(directive)
            result.files_with_ignore.add(path)
    except (tokenize.TokenError, IndentationError, SyntaxError) as exc:
        raise TypeIgnorePolicyError(f"源码解析失败: {path}（{exc}）") from exc
    return result


def scan_scopes(scopes: tuple[str, ...], *, staged: bool) -> dict[str, ScanResult]:
    results: dict[str, ScanResult] = {}
    for scope in scopes:
        aggregate = ScanResult()
        for relpath in _list_py_files((scope,), staged=staged):
            file_result = _scan_file(relpath, _read_source(relpath, staged=staged))
            aggregate.directives.extend(file_result.directives)
            aggregate.files_with_ignore |= file_result.files_with_ignore
        results[scope] = aggregate
    return results


# ---------------------------------------------------------------------------
# baseline
# ---------------------------------------------------------------------------


def _fail(message: str, code: int = 2) -> None:
    print(f"[typeignore-policy] 失败: {message}", file=sys.stderr)
    raise SystemExit(code)


def _snapshot(scopes: tuple[str, ...], scans: dict[str, ScanResult] | None = None) -> dict:
    results = scans if scans is not None else scan_scopes(scopes, staged=False)
    return {
        "total": {scope: results[scope].total for scope in scopes},
        "unreasoned": {scope: results[scope].unreasoned for scope in scopes},
    }


def _load_baseline() -> dict:
    if not BASELINE_PATH.exists():
        _fail(
            f"基线缺失: {BASELINE_PATH.relative_to(REPO_ROOT)}；"
            "运行 `python3 scripts/quality/typeignore_policy.py baseline --update --reason <原因>`"
        )
    try:
        data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _fail(f"基线损坏: {BASELINE_PATH.relative_to(REPO_ROOT)}（{exc}）；不得按空基线放行")
    if data.get("version") != 1:
        _fail(f"基线结构不合法: {BASELINE_PATH.relative_to(REPO_ROOT)}（需要 version=1）")
    for key in ("total", "unreasoned"):
        section = data.get(key)
        if not isinstance(section, dict):
            _fail(f"基线 {key} 非法（需对象）")
        for scope, value in section.items():
            if not isinstance(scope, str) or not isinstance(value, int) or value < 0:
                _fail(f"基线 {key}[{scope!r}] 非法（需非负整数）")
    return data


def _commit_meta() -> tuple[str, str]:
    proc = _git(["rev-parse", "--verify", "--quiet", "HEAD"], check=False)
    if proc.returncode != 0:
        return "", ""
    commit = proc.stdout.strip()
    date = _git(["show", "-s", "--format=%cI", "HEAD"], check=False).stdout.strip()
    return commit, date


def _write_baseline(data: dict) -> None:
    BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    BASELINE_PATH.write_text(text, encoding="utf-8")


def _comparable(data: dict) -> dict:
    return {key: data.get(key) for key in ("total", "unreasoned")}


# ---------------------------------------------------------------------------
# 变更行检测
# ---------------------------------------------------------------------------


def _added_lines(scopes: tuple[str, ...], *, staged: bool, base: str | None) -> dict[str, set[int]]:
    dirs = tuple(scopes)
    if staged:
        # pre-commit 只检查待提交快照，不能被工作区未暂存 diff 干扰。
        diff_args = ["diff", "--cached", "--unified=0", "--no-color", "--", *dirs]
    elif base:
        merge_base = _git(["merge-base", base, "HEAD"], check=False)
        if merge_base.returncode != 0:
            raise TypeIgnorePolicyError(f"无法计算 merge-base({base}, HEAD): {merge_base.stderr.strip()}")
        base_ref = merge_base.stdout.strip()
        diff_args = ["diff", base_ref, "--unified=0", "--no-color", "--", *dirs]
    else:
        return {}
    diff = _git(diff_args, check=False)
    if diff.returncode not in (0, 1):
        raise TypeIgnorePolicyError(f"git diff 失败: {diff.stderr.strip()}")
    added: dict[str, set[int]] = {}
    current: str | None = None
    new_line = 0
    for raw in diff.stdout.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            current = None if target == "/dev/null" else target.removeprefix("b/")
            continue
        if raw.startswith("@@"):
            match = re.search(r"\+(\d+)(?:,\d+)?", raw)
            if match:
                new_line = int(match.group(1))
            continue
        if current is None:
            continue
        if raw.startswith("+"):
            added.setdefault(current, set()).add(new_line)
            new_line += 1
        elif raw.startswith("-"):
            continue
        elif raw.startswith(" ") or raw == "":
            new_line += 1
    return added


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


def _baseline_violations(baseline: dict, scans: dict[str, ScanResult], scopes: tuple[str, ...]) -> list[str]:
    violations: list[str] = []
    for scope in scopes:
        result = scans[scope]
        allowed_total = int(baseline["total"].get(scope, 0))
        allowed_unreasoned = int(baseline["unreasoned"].get(scope, 0))
        if result.total > allowed_total:
            violations.append(f"{scope}: type ignore 总数 {result.total} > baseline {allowed_total}（只减不增）")
        if result.unreasoned > allowed_unreasoned:
            violations.append(
                f"{scope}: 无原因 type ignore {result.unreasoned} > baseline {allowed_unreasoned}（只减不增）"
            )
    return violations


def _no_code_violations(scans: dict[str, ScanResult], scopes: tuple[str, ...]) -> list[str]:
    violations: list[str] = []
    for scope in scopes:
        for directive in scans[scope].directives:
            if directive.no_code:
                violations.append(
                    f"{directive.path}:{directive.line}: 禁止无 code 的 `# type: ignore`"
                    "（必须写 `# type: ignore[code]  # <原因>`）"
                )
    return violations


def _check_changed_lines(scopes: tuple[str, ...], *, staged: bool, base: str | None) -> list[str]:
    violations: list[str] = []
    added = _added_lines(scopes, staged=staged, base=base)
    if not added:
        return violations
    for relpath, lines in sorted(added.items()):
        if not relpath.endswith(".py"):
            continue
        source = _read_source(relpath, staged=staged)
        file_result = _scan_file(relpath, source)
        for directive in file_result.directives:
            if directive.line not in lines:
                continue
            if directive.no_code:
                # 全局 no-code 已报，避免同一行重复提示。
                continue
            if not directive.standard_reason_form or not directive.has_valid_reason:
                violations.append(
                    f"{relpath}:{directive.line}: 变更行 type ignore 缺少合规原因"
                    f"（需 `# type: ignore[code]  # <≥{MIN_REASON_LEN} 字具体原因>`）"
                )
    return violations


def cmd_check(args: argparse.Namespace) -> int:
    _ensure_git()
    baseline = _load_baseline()
    scopes = _scope_group(args.scope)
    staged = bool(args.staged)
    base = args.base

    scans = scan_scopes(scopes, staged=staged)
    violations = _no_code_violations(scans, scopes)
    violations.extend(_baseline_violations(baseline, scans, scopes))
    if staged or base:
        violations.extend(_check_changed_lines(scopes, staged=staged, base=base))

    mode = "索引(staged)" if staged else ("base=" + str(base) if base else "工作区")
    print(f"[typeignore-policy] 检查范围={args.scope} 模式={mode}")
    for scope in scopes:
        result = scans[scope]
        print(
            f"[typeignore-policy]   {scope}: total={result.total} "
            f"unreasoned={result.unreasoned} no_code={result.no_code} "
            f"files={len(result.files_with_ignore)}"
        )
    if violations:
        for violation in violations:
            print(f"[typeignore-policy] FAIL  {violation}", file=sys.stderr)
        return 1
    print("[typeignore-policy] OK")
    return 0


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


def cmd_report(args: argparse.Namespace) -> int:
    _ensure_git()
    scopes = _scope_group(args.scope)
    scans = scan_scopes(scopes, staged=bool(args.staged))
    payload = {
        scope: {
            "total": scans[scope].total,
            "unreasoned": scans[scope].unreasoned,
            "no_code": scans[scope].no_code,
            "by_code": dict(sorted(scans[scope].by_code.items())),
            "files": sorted(scans[scope].files_with_ignore),
        }
        for scope in scopes
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    for scope, item in payload.items():
        print(
            f"[typeignore-policy] {scope}: total={item['total']} "
            f"unreasoned={item['unreasoned']} no_code={item['no_code']} "
            f"files={len(item['files'])}"
        )
        for code, count in item["by_code"].items():
            print(f"    {code}: {count}")
    return 0


# ---------------------------------------------------------------------------
# baseline
# ---------------------------------------------------------------------------


def _monotonic_violations(old: dict, current: dict) -> list[str]:
    violations: list[str] = []
    for scope in SCOPES:
        old_total = int(old["total"].get(scope, 0))
        new_total = int(current["total"].get(scope, 0))
        if new_total > old_total:
            violations.append(f"total[{scope}] 不得增大（{old_total} -> {new_total}）")
        old_unreasoned = int(old["unreasoned"].get(scope, 0))
        new_unreasoned = int(current["unreasoned"].get(scope, 0))
        if new_unreasoned > old_unreasoned:
            violations.append(f"unreasoned[{scope}] 不得增大（{old_unreasoned} -> {new_unreasoned}）")
    return violations


def cmd_baseline(args: argparse.Namespace) -> int:
    _ensure_git()
    if args.update and not args.reason.strip():
        _fail("--update 必须同时提供 --reason <原因>（baseline 更新需可审计）")

    old_exists = BASELINE_PATH.exists()
    old = _load_baseline() if old_exists else None
    scans = scan_scopes(SCOPES, staged=False)
    current = _snapshot(SCOPES, scans)

    no_code = sum(scans[scope].no_code for scope in SCOPES)
    if no_code:
        _fail(
            f"存在 {no_code} 条无 code 的 `# type: ignore`；先补 code 再冻结基线"
            "（无 code 抑制恒为硬违规，不能写入 baseline）"
        )

    if args.update:
        if old is not None:
            violations = _monotonic_violations(old, current)
            if violations:
                for violation in violations:
                    print(f"[typeignore-policy] REFUSE  {violation}", file=sys.stderr)
                return 1
        commit, commit_date = _commit_meta()
        data = {
            "version": 1,
            "reason": args.reason.strip(),
            "commit": commit,
            "commit_date": commit_date,
            **current,
        }
        _write_baseline(data)
        print(f"[typeignore-policy] 已写入 {BASELINE_PATH.relative_to(REPO_ROOT)}")
        return 0

    if old is None:
        _fail("基线不存在；先运行 `typeignore_policy.py baseline --update --reason <原因>` 生成")
    if _comparable(old) != _comparable(current):
        print(
            "[typeignore-policy] 基线待更新（只允许收紧）；"
            "运行 `python3 scripts/quality/typeignore_policy.py baseline --update --reason <原因>`",
            file=sys.stderr,
        )
        return 1
    print("[typeignore-policy] baseline 一致")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="type: ignore 策略门禁（WQ-TYPE-A）")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_scope(target: argparse.ArgumentParser) -> None:
        target.add_argument(
            "--scope",
            choices=tuple(SCOPE_GROUPS),
            default="all",
            help="统计范围组（默认 all）",
        )

    check = sub.add_parser("check", help="检查 type: ignore 策略与存量")
    add_scope(check)
    check.add_argument("--staged", action="store_true", help="只检查 git 索引（pre-commit）")
    check.add_argument("--base", default=None, help="与 merge-base 比较的基准 ref")
    check.set_defaults(func=cmd_check)

    report = sub.add_parser("report", help="输出各范围 type: ignore 统计")
    add_scope(report)
    report.add_argument("--json", action="store_true", help="JSON 输出")
    report.add_argument("--staged", action="store_true", help="读取 git 索引")
    report.set_defaults(func=cmd_report)

    # baseline 固定六范围全量快照，不提供 --scope，避免部分更新覆盖整份基线。
    baseline = sub.add_parser("baseline", help="校验或更新 type: ignore 基线（全量）")
    baseline.add_argument("--update", action="store_true", help="写入基线（只允许收紧）")
    baseline.add_argument("--reason", default="", help="更新原因（--update 必填）")
    baseline.set_defaults(func=cmd_baseline)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except TypeIgnorePolicyError as exc:
        print(f"[typeignore-policy] 失败: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
