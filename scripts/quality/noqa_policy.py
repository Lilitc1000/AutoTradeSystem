#!/usr/bin/env python3
"""noqa 策略门禁：用 tokenize 精确统计真实 `# noqa`，并阻止新增无原因抑制。

设计基线：docs/agents/quality-baseline.md §3.2/§3.16；历史 WQ 设计页已按生命周期删除（见 git 历史）。

口径：
- 只统计 Python `COMMENT` token 中的 `# noqa` 指令；README/字符串里的 `noqa`
  （如 scripts/quality 的说明文字与 selftest 字符串）**不计**。
- 裸 `# noqa` 恒为 0；禁止文件级 `# ruff: noqa` / `# flake8: noqa`（ruff 两者同义）。
- 新增/被改行的 noqa 必须是 `# noqa: <CODE[, CODE]> - <原因>`，原因去空白后 ≥8 字符，
  且不得只是 TODO/暂缓/批次号/规则码。
- 存量“无有效原因”的 noqa 按目录冻结，只减不增；`by_code` 按 scope × code 也只减不增，
  新增带原因的抑制同样不能让对应 code 上升。
- `external` 只减不增；`select` 只增不减；`per-file-ignores` 必须与 baseline 快照一致，
  且 baseline 更新不得为 `src/**` 新增忽略条目（NQINV-06）。

fail-closed：无 git、baseline 缺失/损坏、源码解析失败、ruff 配置缺失一律非 0；
禁止按空基线放行，禁止静默跳过。本脚本只读源码与 git，不改业务代码。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tokenize
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = Path(__file__).resolve().parent / "baseline" / "noqa_policy.json"
RUFF_CONFIG = REPO_ROOT / "backend" / "pyproject.toml"

# 统计范围（NQINV-10）；顺序固定，report 输出稳定。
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

_NOQA_RE = re.compile(r"^#\s*noqa\b(?P<rest>.*)$", re.IGNORECASE)
# ruff 会把工具前缀为 ruff/flake8 的 noqa 指令都当作 file-level 抑制；
# 后者同样会整文件放行，必须由本门禁直接拦截，不能只依赖 PGH004（只拦裸 noqa）。
_FILE_NOQA_RE = re.compile(r"^#\s*(?P<tool>ruff|flake8)\s*:\s*noqa\b", re.IGNORECASE)
_SRC_SCOPE_KEY_RE = re.compile(r"^\.?/?src(?:/|\*|$)")
_CODE_RE = re.compile(r"^[A-Za-z]+[0-9]+$")
_CODE_LIST_RE = re.compile(r"^([A-Za-z]+[0-9]+(?:\s*,\s*[A-Za-z]+[0-9]+)*)\b(.*)$")

_PLACEHOLDER_PREFIX_RE = re.compile(
    r"^(todo|fixme|xxx|hack|tbd|wip|na|n/a|暂缓|待定|待补|待办|以后|后续再说)\b",
    re.IGNORECASE,
)
_BATCH_RE = re.compile(
    r"^(?:WQ-[A-F]\d*|G-\d+(?:-[A-Z0-9]+)*|B\d+(?:-[A-Z0-9]+)*|E\d+[a-z]?|"
    r"Wave\d*|批次\d*|P[0-5](?:-\d+)*)$",
    re.IGNORECASE,
)
_RULE_ONLY_RE = re.compile(r"^[A-Za-z]+[0-9]+(?:\s*[,/]\s*[A-Za-z]+[0-9]+)*$")

# 变更行 reason 校验的最小长度。
MIN_REASON_LEN = 8


class NoqaPolicyError(RuntimeError):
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
        raise NoqaPolicyError(f"git 不可用: {exc}") from exc
    if check and proc.returncode != 0:
        raise NoqaPolicyError(
            f"git {' '.join(args)} 失败（退出码 {proc.returncode}）: {proc.stderr.strip()}"
        )
    return proc


def _ensure_git() -> None:
    proc = _git(["rev-parse", "--is-inside-work-tree"], check=False)
    if proc.returncode != 0 or proc.stdout.strip() != "true":
        raise NoqaPolicyError("当前目录不是 git 工作树；门禁 fail-closed")


def _scope_group(scope: str) -> tuple[str, ...]:
    if scope not in SCOPE_GROUPS:
        raise NoqaPolicyError(
            f"未知 --scope {scope!r}；可选: {', '.join(SCOPE_GROUPS)}"
        )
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
        # 工作区中已删除、索引里尚未移除的文件没有源码可读；删除不会新增 noqa。
        unique = [path for path in unique if (REPO_ROOT / path).is_file()]
    return unique


def _read_source(relpath: str, *, staged: bool) -> str:
    if staged:
        proc = _git(["show", f":{relpath}"], check=False)
        if proc.returncode != 0:
            raise NoqaPolicyError(f"读取索引文件失败: {relpath}（{proc.stderr.strip()}）")
        return proc.stdout
    try:
        return (REPO_ROOT / relpath).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise NoqaPolicyError(f"读取源码失败: {relpath}（{exc}）") from exc


# ---------------------------------------------------------------------------
# 解析 noqa 指令
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NoqaDirective:
    """一条真实 noqa 指令。"""

    path: str
    line: int
    codes: tuple[str, ...]
    reason: str | None
    bare: bool
    file_level: bool
    file_level_form: str | None = None

    @property
    def has_valid_reason(self) -> bool:
        return _valid_reason(self.reason)


@dataclass
class ScanResult:
    directives: list[NoqaDirective] = field(default_factory=list)
    files_with_noqa: set[str] = field(default_factory=set)

    @property
    def total(self) -> int:
        return len(self.directives)

    @property
    def unreasoned(self) -> int:
        return sum(1 for d in self.directives if not d.has_valid_reason)

    @property
    def by_code(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for directive in self.directives:
            for code in directive.codes:
                counts[code] = counts.get(code, 0) + 1
        return counts


def _valid_reason(reason: str | None) -> bool:
    if reason is None:
        return False
    text = reason.strip()
    if len(text) < MIN_REASON_LEN:
        return False
    if _PLACEHOLDER_PREFIX_RE.match(text):
        return False
    if _BATCH_RE.match(text):
        return False
    if _RULE_ONLY_RE.match(text):
        return False
    # 必须含字母或汉字，排除纯数字/标点。
    return bool(re.search(r"[A-Za-z\u4e00-\u9fff]", text))


def _parse_comment(path: str, line: int, comment: str) -> NoqaDirective | None:
    """解析 COMMENT token；非 noqa 返回 None。"""
    file_match = _FILE_NOQA_RE.match(comment)
    if file_match:
        return NoqaDirective(
            path=path,
            line=line,
            codes=(),
            reason=None,
            bare=False,
            file_level=True,
            file_level_form=file_match.group("tool").lower(),
        )
    match = _NOQA_RE.match(comment)
    if not match:
        return None
    rest = match.group("rest").strip()
    if not rest:
        return NoqaDirective(
            path=path, line=line, codes=(), reason=None, bare=True, file_level=False
        )
    if not rest.startswith(":"):
        # 只写 noqa 后接说明（无规则码）按裸指令处理。
        return NoqaDirective(
            path=path, line=line, codes=(), reason=None, bare=True, file_level=False
        )
    payload = rest[1:].strip()
    if not payload:
        return NoqaDirective(
            path=path, line=line, codes=(), reason=None, bare=True, file_level=False
        )
    if " - " in payload:
        codes_part, reason = payload.split(" - ", 1)
        reason = reason.strip() or None
    else:
        reason = None
        code_match = _CODE_LIST_RE.match(payload)
        if not code_match:
            return NoqaDirective(
                path=path, line=line, codes=(), reason=None, bare=True, file_level=False
            )
        codes_part = code_match.group(1)
    codes = tuple(part.strip() for part in codes_part.split(",") if part.strip())
    if not codes or any(not _CODE_RE.match(code) for code in codes):
        # 规则码不合法按裸指令处理（必须为 0）。
        return NoqaDirective(
            path=path, line=line, codes=(), reason=None, bare=True, file_level=False
        )
    return NoqaDirective(
        path=path, line=line, codes=codes, reason=reason, bare=False, file_level=False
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
            result.files_with_noqa.add(path)
    except (tokenize.TokenError, IndentationError, SyntaxError) as exc:
        raise NoqaPolicyError(f"源码解析失败: {path}（{exc}）") from exc
    return result


def scan_scopes(scopes: tuple[str, ...], *, staged: bool) -> dict[str, ScanResult]:
    results: dict[str, ScanResult] = {}
    for scope in scopes:
        aggregate = ScanResult()
        for relpath in _list_py_files((scope,), staged=staged):
            file_result = _scan_file(relpath, _read_source(relpath, staged=staged))
            aggregate.directives.extend(file_result.directives)
            aggregate.files_with_noqa |= file_result.files_with_noqa
        results[scope] = aggregate
    return results


# ---------------------------------------------------------------------------
# ruff 配置
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RuffPolicy:
    select: tuple[str, ...]
    external: tuple[str, ...]
    per_file_ignores: dict[str, tuple[str, ...]]


def _load_ruff_policy() -> RuffPolicy:
    if not RUFF_CONFIG.exists():
        raise NoqaPolicyError(f"ruff 配置缺失: {RUFF_CONFIG.relative_to(REPO_ROOT)}")
    try:
        data = tomllib.loads(RUFF_CONFIG.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise NoqaPolicyError(f"ruff 配置解析失败: {exc}") from exc
    lint = data.get("tool", {}).get("ruff", {}).get("lint", {})
    select = tuple(sorted(str(item) for item in lint.get("select", [])))
    external = tuple(sorted(str(item) for item in lint.get("external", [])))
    raw_pfi = lint.get("per-file-ignores", {})
    per_file_ignores = {
        str(key): tuple(sorted(str(code) for code in value))
        for key, value in sorted(raw_pfi.items())
    }
    return RuffPolicy(select=select, external=external, per_file_ignores=per_file_ignores)


def _pfi_json(policy: dict[str, tuple[str, ...]]) -> dict[str, list[str]]:
    return {key: list(value) for key, value in sorted(policy.items())}


def _head_external() -> set[str] | None:
    """HEAD（已提交、经审查）的 ruff external；不可得返回 None（fail-closed）。"""
    proc = _git(["show", "HEAD:backend/pyproject.toml"], check=False)
    if proc.returncode != 0:
        return None
    try:
        data = tomllib.loads(proc.stdout)
    except tomllib.TOMLDecodeError:
        return None
    lint = data.get("tool", {}).get("ruff", {}).get("lint", {})
    external = lint.get("external", [])
    if not isinstance(external, list):
        return None
    return {str(item) for item in external}


# ---------------------------------------------------------------------------
# baseline
# ---------------------------------------------------------------------------


def _fail(message: str, code: int = 2) -> None:
    print(f"[noqa-policy] 失败: {message}", file=sys.stderr)
    raise SystemExit(code)


def _load_baseline() -> dict:
    if not BASELINE_PATH.exists():
        _fail(
            f"基线缺失: {BASELINE_PATH.relative_to(REPO_ROOT)}；"
            "运行 `python3 scripts/quality/noqa_policy.py baseline --update --reason <原因>`"
        )
    try:
        data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _fail(f"基线损坏: {BASELINE_PATH.relative_to(REPO_ROOT)}（{exc}）；不得按空基线放行")
    if data.get("version") != 1:
        _fail(f"基线结构不合法: {BASELINE_PATH.relative_to(REPO_ROOT)}（需要 version=1）")
    for key in ("external_max", "select_required", "per_file_ignores", "unreasoned", "by_code"):
        if key not in data:
            _fail(f"基线缺少字段: {key}")
    for key in ("external_max", "select_required"):
        value = data[key]
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            _fail(f"基线 {key} 非法（需字符串列表）: {value!r}")
    if not isinstance(data["per_file_ignores"], dict) or not isinstance(data["unreasoned"], dict):
        _fail("基线 per_file_ignores/unreasoned 非法（需对象）")
    if not isinstance(data["by_code"], dict):
        _fail("基线 by_code 非法（需对象）")
    return data


def _snapshot(scopes: tuple[str, ...]) -> dict:
    policy = _load_ruff_policy()
    scans = scan_scopes(scopes, staged=False)
    return {
        "external_max": list(policy.external),
        "select_required": list(policy.select),
        "per_file_ignores": _pfi_json(policy.per_file_ignores),
        "unreasoned": {scope: scans[scope].unreasoned for scope in scopes},
        "by_code": {scope: scans[scope].by_code for scope in scopes},
        "total": {scope: scans[scope].total for scope in scopes},
    }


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
    return {
        key: data.get(key)
        for key in (
            "external_max",
            "select_required",
            "per_file_ignores",
            "unreasoned",
            "by_code",
            "total",
        )
    }


# ---------------------------------------------------------------------------
# 变更行检测
# ---------------------------------------------------------------------------


def _added_lines(scopes: tuple[str, ...], *, staged: bool, base: str | None) -> dict[str, set[int]]:
    dirs = tuple(scopes)
    if staged:
        # 与 --base 同时给出时以索引为准：pre-commit 只应检查待提交快照，
        # 不能被工作区未暂存 diff 干扰；ratchet 可安全透传两个参数。
        diff_args = ["diff", "--cached", "--unified=0", "--no-color", "--", *dirs]
    elif base:
        merge_base = _git(["merge-base", base, "HEAD"], check=False)
        if merge_base.returncode != 0:
            raise NoqaPolicyError(f"无法计算 merge-base({base}, HEAD): {merge_base.stderr.strip()}")
        base_ref = merge_base.stdout.strip()
        diff_args = ["diff", base_ref, "--unified=0", "--no-color", "--", *dirs]
    else:
        return {}
    diff = _git(diff_args, check=False)
    if diff.returncode not in (0, 1):
        raise NoqaPolicyError(f"git diff 失败: {diff.stderr.strip()}")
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


def _file_level_message(directive: NoqaDirective) -> str:
    """file-level 抑制的统一报错文案（ruff/flake8 两种写法同义）。"""
    form = directive.file_level_form
    if form in ("ruff", "flake8"):
        return f"禁止文件级 `# {form}: noqa`（ruff 会整文件放行）"
    return "禁止文件级 `# ruff: noqa` / `# flake8: noqa`（ruff 会整文件放行）"


def _directive_violations(
    scans: dict[str, ScanResult], scopes: tuple[str, ...]
) -> list[str]:
    """裸 noqa 与文件级 noqa 恒为 0（与存量 baseline 无关）。"""
    violations: list[str] = []
    for scope in scopes:
        for directive in scans[scope].directives:
            location = f"{directive.path}:{directive.line}"
            if directive.file_level:
                violations.append(f"{location}: {_file_level_message(directive)}")
            elif directive.bare:
                violations.append(f"{location}: 禁止裸 `# noqa`")
    return violations


def _by_code_violations(
    baseline: dict,
    scans: dict[str, ScanResult],
    scopes: tuple[str, ...],
) -> list[str]:
    """每个 scope × code 只减不增；基线未登记的 code 从 0 起算。

    带有效原因的 `# noqa: BLE001 - ...` 也会让 `by_code[BLE001]` 增长，必须拦截：
    `unreasoned` 只覆盖“无原因”维度，不能证明抑制总量在下降（§7.2）。
    """
    violations: list[str] = []
    baseline_by_code = baseline.get("by_code", {})
    for scope in scopes:
        allowed = baseline_by_code.get(scope, {})
        current = scans[scope].by_code
        for code in sorted(set(allowed) | set(current)):
            old_count = int(allowed.get(code, 0))
            new_count = int(current.get(code, 0))
            if new_count > old_count:
                violations.append(
                    f"{scope}: by_code[{code}] {new_count} > baseline {old_count}（只减不增）"
                )
    return violations


def _guard_report_only(
    args: argparse.Namespace, *, staged: bool, base: str | None
) -> None:
    """`--report-only` 只能用于本地接入观察，禁止进入硬门禁路径。"""
    if not getattr(args, "report_only", False):
        return
    if staged or base:
        _fail("--report-only 不得与 --staged/--base 同用（pre-commit/CI/ratchet 硬门禁路径）")
    ci_markers = ("CI", "GITLAB_CI", "PRE_COMMIT")
    active = [name for name in ci_markers if os.environ.get(name)]
    if active:
        _fail(
            "--report-only 不得在 CI/pre-commit 环境使用"
            f"（检测到 {', '.join(active)}）"
        )
    print(
        "[noqa-policy][degraded] --report-only 已启用：违规只报告不阻断，禁止用于门禁",
        file=sys.stderr,
    )


def _check_changed_lines(
    scopes: tuple[str, ...],
    *,
    staged: bool,
    base: str | None,
) -> list[str]:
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
            if directive.file_level:
                violations.append(
                    f"{relpath}:{directive.line}: {_file_level_message(directive)}"
                )
            elif directive.bare:
                violations.append(f"{relpath}:{directive.line}: 禁止裸 `# noqa`（必须带规则码+原因）")
            elif not _valid_reason(directive.reason):
                violations.append(
                    f"{relpath}:{directive.line}: 变更行 noqa 原因不合规"
                    f"（需 `# noqa: CODE - <≥{MIN_REASON_LEN} 字具体原因>`）"
                )
    return violations


def _config_violations(baseline: dict) -> list[str]:
    violations: list[str] = []
    policy = _load_ruff_policy()
    external_max = set(baseline["external_max"])
    current_external = set(policy.external)
    extra = sorted(current_external - external_max)
    if extra:
        violations.append(
            f"external 只能缩减，新增: {', '.join(extra)}（baseline 允许: {', '.join(sorted(external_max)) or '空'}）"
        )
    missing_external = sorted(external_max - current_external)
    if missing_external:
        violations.append(
            "external_max 与当前 pyproject external 不一致"
            f"（baseline 独有: {', '.join(missing_external)}；需 baseline --update）"
        )
    head_external = _head_external()
    if head_external is None:
        violations.append("无法读取 HEAD 的 ruff external，不能校验 external_max（fail-closed）")
    else:
        stale = sorted(external_max - head_external)
        if stale:
            violations.append(
                "external_max 含 HEAD 配置之外的条目"
                f"（疑似手工写回已移除前缀）: {', '.join(stale)}"
            )
    select_required = set(baseline["select_required"])
    missing = sorted(select_required - set(policy.select))
    if missing:
        violations.append(f"select 只能扩充，缺少已启用规则: {', '.join(missing)}")
    for key in sorted(policy.per_file_ignores):
        if _is_src_directory_key(key):
            violations.append(
                f"per-file-ignores 禁止 src 目录级忽略: {key}（NQINV-06）"
            )
    current_pfi = _pfi_json(policy.per_file_ignores)
    if current_pfi != baseline["per_file_ignores"]:
        changed = sorted(
            key
            for key in set(current_pfi) | set(baseline["per_file_ignores"])
            if current_pfi.get(key) != baseline["per_file_ignores"].get(key)
        )
        violations.append(
            "per-file-ignores 与 baseline 快照不一致（需 --update --reason）: "
            + ", ".join(changed)
        )
    return violations


def cmd_check(args: argparse.Namespace) -> int:
    _ensure_git()
    baseline = _load_baseline()
    scopes = _scope_group(args.scope)
    staged = bool(args.staged)
    base = args.base
    _guard_report_only(args, staged=staged, base=base)

    scans = scan_scopes(scopes, staged=staged)

    violations: list[str] = _directive_violations(scans, scopes)
    for scope in scopes:
        result = scans[scope]
        allowed = int(baseline["unreasoned"].get(scope, 0))
        if result.unreasoned > allowed:
            violations.append(
                f"{scope}: 无原因 noqa {result.unreasoned} > baseline {allowed}（只减不增）"
            )
    violations.extend(_by_code_violations(baseline, scans, scopes))

    violations.extend(_config_violations(baseline))
    if staged or base:
        violations.extend(_check_changed_lines(scopes, staged=staged, base=base))

    mode = "索引(staged)" if staged else ("base=" + str(base) if base else "工作区")
    print(f"[noqa-policy] 检查范围={args.scope} 模式={mode}")
    for scope in scopes:
        result = scans[scope]
        print(
            f"[noqa-policy]   {scope}: total={result.total} unreasoned={result.unreasoned} "
            f"files={len(result.files_with_noqa)}"
        )
    if violations:
        for violation in violations:
            print(f"[noqa-policy] FAIL  {violation}", file=sys.stderr)
        if getattr(args, "report_only", False):
            print(
                "[noqa-policy][degraded] --report-only：以上问题不阻止本次执行",
                file=sys.stderr,
            )
            return 0
        return 1
    print("[noqa-policy] OK")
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
            "by_code": dict(sorted(scans[scope].by_code.items())),
            "files": sorted(scans[scope].files_with_noqa),
        }
        for scope in scopes
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    for scope, item in payload.items():
        print(
            f"[noqa-policy] {scope}: total={item['total']} "
            f"unreasoned={item['unreasoned']} files={len(item['files'])}"
        )
        for code, count in item["by_code"].items():
            print(f"    {code}: {count}")
    return 0


# ---------------------------------------------------------------------------
# baseline
# ---------------------------------------------------------------------------


def cmd_baseline(args: argparse.Namespace) -> int:
    _ensure_git()
    if args.update and not args.reason.strip():
        _fail("--update 必须同时提供 --reason <原因>（baseline 更新需可审计）")

    old_exists = BASELINE_PATH.exists()
    old = _load_baseline() if old_exists else None
    current = _snapshot(SCOPES)

    if args.update and old is not None:
        # baseline 的 external_max 只能是已提交配置的子集；写回已移除前缀直接拒绝。
        head_external = _head_external()
        if head_external is None:
            _fail("无法读取 HEAD 的 ruff external，拒绝更新 baseline（fail-closed）")
        stale = sorted(set(old["external_max"]) - head_external)
        if stale:
            _fail(
                "baseline external_max 含 HEAD 配置之外的条目"
                f"（疑似手工写回已移除前缀或基线过期）: {', '.join(stale)}；拒绝更新"
            )

    if args.update:
        violations = (
            _monotonic_violations(old, current)
            if old is not None
            else _initial_policy_violations(current)
        )
        if violations:
            for violation in violations:
                print(f"[noqa-policy] REFUSE  {violation}", file=sys.stderr)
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
        print(f"[noqa-policy] 已写入 {BASELINE_PATH.relative_to(REPO_ROOT)}")
        return 0

    if old is None:
        _fail("基线不存在；先运行 `noqa_policy.py baseline --update --reason <原因>` 生成")
    if _comparable(old) != _comparable(current):
        print(
            "[noqa-policy] 基线待更新（只允许收紧/新增指标）；"
            "运行 `python3 scripts/quality/noqa_policy.py baseline --update --reason <原因>`",
            file=sys.stderr,
        )
        return 1
    print("[noqa-policy] baseline 一致")
    return 0


def _is_src_scope_key(key: str) -> bool:
    """per-file-ignores 的 key 是否作用于 backend/src（NQINV-06 禁止新增忽略）。"""
    return bool(_SRC_SCOPE_KEY_RE.match(key.strip()))


def _is_src_directory_key(key: str) -> bool:
    """src 的目录级/通配 key；单文件 `.py` key 属于协议例外（如 ctp adapters）。"""
    normalized = key.strip()
    if not _is_src_scope_key(normalized):
        return False
    return "*" in normalized or normalized.endswith("/") or not normalized.endswith(".py")


def _initial_policy_violations(current: dict) -> list[str]:
    """首次生成 baseline 时也不得把 src 目录级忽略写进去。"""
    violations: list[str] = []
    for key in sorted(current.get("per_file_ignores", {})):
        if _is_src_directory_key(key):
            violations.append(
                f"per-file-ignores 新增 src 目录级忽略被拒绝: {key}（NQINV-06）"
            )
    return violations


def _newly_enabled_codes(current: dict) -> set[str]:
    """本批从 HEAD external 前缀移入 select 的规则码。

    规则启用前，其触发点没有显式抑制；启用后必须逐处写 `# noqa`（或安全收窄），
    因此这些码的 `by_code` 允许从 0/旧值重新基线化。其它未启用码仍只减不增。
    旧快照取 HEAD（已提交、经审查）的 pyproject，不信任可手工修改的 baseline；
    不可得或当前 external 不是纯缩减时返回空集（拒绝放宽）。
    """
    head_external = _head_external()
    if not head_external:
        return set()
    new_external = {str(item) for item in current.get("external_max", [])}
    if not new_external <= head_external:
        return set()
    removed_prefixes = {prefix for prefix in head_external - new_external if prefix}
    if not removed_prefixes:
        return set()
    enabled: set[str] = set()
    for code in {str(item) for item in current.get("select_required", [])}:
        for prefix in removed_prefixes:
            # external 支持类别前缀（SLF）与完整码（S102）两种登记方式。
            if code == prefix or re.fullmatch(re.escape(prefix) + r"\d+", code):
                enabled.add(code)
                break
    return enabled


def _monotonic_violations(old: dict, current: dict) -> list[str]:
    violations: list[str] = []
    old_external = set(old["external_max"])
    new_external = set(current["external_max"])
    extra = sorted(new_external - old_external)
    if extra:
        violations.append(f"external_max 只能缩减，新增: {', '.join(extra)}")
    missing_select = sorted(set(old["select_required"]) - set(current["select_required"]))
    if missing_select:
        violations.append(f"select_required 只能扩充，移除: {', '.join(missing_select)}")
    for scope, old_count in old["unreasoned"].items():
        new_count = current["unreasoned"].get(scope, 0)
        if new_count > old_count:
            violations.append(f"unreasoned[{scope}] 不得增大（{old_count} -> {new_count}）")

    # by_code 与 check 同口径：基线未登记的 code 从 0 起算，新增即视为增长。
    # 例外：本批从 external 前缀移入 select 的码，允许重新基线化（启用前无显式抑制）。
    enabled_codes = _newly_enabled_codes(current)
    old_by_code = old.get("by_code", {})
    new_by_code = current.get("by_code", {})
    for scope in sorted(set(old_by_code) | set(new_by_code)):
        old_codes = old_by_code.get(scope, {})
        new_codes = new_by_code.get(scope, {})
        for code in sorted(set(old_codes) | set(new_codes)):
            if code in enabled_codes:
                continue
            old_count = int(old_codes.get(code, 0))
            new_count = int(new_codes.get(code, 0))
            if new_count > old_count:
                violations.append(
                    f"by_code[{scope}][{code}] 不得增大（{old_count} -> {new_count}）"
                )

    # per-file-ignores：src 默认不接受新增 key，也不接受已有 key 新增忽略码。
    # 现有 ctp/adapters.py、ctp/worker.py 的 ARG002 属于协议签名，保留原条目即可。
    old_pfi = old.get("per_file_ignores", {})
    new_pfi = current.get("per_file_ignores", {})
    for key in sorted(set(new_pfi) - set(old_pfi)):
        if _is_src_scope_key(key):
            violations.append(
                f"per-file-ignores 新增 src 作用域被拒绝: {key}"
                "（NQINV-06：src 不得新增目录级/文件级忽略；确需例外由 reviewer 单独处理）"
            )
    for key in sorted(set(new_pfi) & set(old_pfi)):
        if not _is_src_scope_key(key):
            continue
        added_codes = sorted(set(new_pfi[key]) - set(old_pfi[key]))
        if added_codes:
            violations.append(
                f"per-file-ignores[{key}] 为 src 条目新增忽略码被拒绝: "
                + ", ".join(added_codes)
            )
    return violations


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="noqa 策略门禁（WQ-A）")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_scope(target: argparse.ArgumentParser) -> None:
        target.add_argument(
            "--scope",
            choices=tuple(SCOPE_GROUPS),
            default="all",
            help="统计范围组（默认 all）",
        )

    check = sub.add_parser("check", help="检查 noqa 策略与存量")
    add_scope(check)
    check.add_argument("--staged", action="store_true", help="只检查 git 索引（pre-commit）")
    check.add_argument("--base", default=None, help="与 merge-base 比较的基准 ref")
    check.add_argument(
        "--report-only", action="store_true", help="只报告不阻止（接入初期使用）"
    )
    check.set_defaults(func=cmd_check)

    report = sub.add_parser("report", help="输出各范围 noqa 统计")
    add_scope(report)
    report.add_argument("--json", action="store_true", help="JSON 输出")
    report.add_argument("--staged", action="store_true", help="读取 git 索引")
    report.set_defaults(func=cmd_report)

    # baseline 是六范围全量快照（check --scope 读同一份），因此不提供 --scope，
    # 避免“只更新部分 scope 却覆盖整份基线”的语义歧义（S1）。
    baseline = sub.add_parser("baseline", help="校验或更新 noqa 策略基线（全量）")
    baseline.add_argument("--update", action="store_true", help="写入基线（只允许收紧）")
    baseline.add_argument("--reason", default="", help="更新原因（--update 必填）")
    baseline.set_defaults(func=cmd_baseline)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except NoqaPolicyError as exc:
        print(f"[noqa-policy] 失败: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
