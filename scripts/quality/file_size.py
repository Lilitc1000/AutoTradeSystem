#!/usr/bin/env python3
"""文件体量 ratchet：新增文件阈值、被改文件净增、存量冻结/豁免清单、Python 定义数上限。

设计基线：docs/agents/quality-baseline.md §3.3。
- 新增文件：Python 业务 600 warn / 800 fail；测试 800 fail；Vue/TS 500 warn / 800 fail。
- 被改文件：Python 净增 <= +100；前端净增 <= +80；不得把 <3000 文件改到 >=3000。
- 存量 >3000 文件（baseline.frozen）：净增必须 <= 0。
- 存量超限文件（baseline.legacy）：历史遗留的新增/净增超限文件登记当前行数上限，
  之后**只能持平或缩小**，不能继续增长；新增豁免必须显式带原因和 `--accept-existing`。
- Python 业务源码定义数（函数/方法/类）：warn 60 / fail 80，防止在单文件内持续堆方法。
- baseline 只允许收缩（存量条目不得增大、不得新增冻结文件）；`--update` 必须带原因。

边界：只读 git 与源码行数，不修改业务代码。工具/基线缺失或损坏一律非 0（fail-closed）。
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = Path(__file__).resolve().parent / "baseline" / "file_size.json"

FROZEN_LIMIT = 3000
WARN_FLOOR = {"backend": 1500, "frontend": 1200}
DEFINITION_WARN = 60
DEFINITION_FAIL = 80


class GitError(RuntimeError):
    """git 命令失败。"""


@dataclass(frozen=True)
class Category:
    """一类文件的体量阈值。"""

    name: str
    root: str
    suffix: str
    scope: str
    warn: int | None
    fail: int
    allowance: int


CATEGORIES: tuple[Category, ...] = (
    Category("backend_src", "backend/src", ".py", "backend", 600, 800, 100),
    Category("backend_tests", "backend/tests", ".py", "backend", None, 800, 100),
    Category("frontend_vue", "frontend/src", ".vue", "frontend", 500, 800, 80),
    Category("frontend_ts", "frontend/src", ".ts", "frontend", 500, 800, 80),
)

# 类型声明与生成文件不适用体量上限（quality-baseline §3.3）。
_EXCLUDED_SUFFIXES = (".d.ts", ".gen.ts", ".generated.ts")
_EXCLUDED_PARTS = ("__generated__", "node_modules", "__pycache__")


@dataclass(frozen=True)
class Change:
    """一个被改动文件。"""

    path: str
    category: Category
    added: int
    deleted: int
    current: int
    is_new: bool
    definitions: int | None = None


def _git(*args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args],
        check=False,
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} 失败: {proc.stderr.strip()}")
    return proc.stdout


def _git_bytes(*args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args],
        check=False,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} 失败: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def _rev_exists(rev: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "--quiet", rev],
        check=False,
        capture_output=True,
    )
    return proc.returncode == 0


def _line_count_bytes(data: bytes) -> int:
    return len(data.splitlines())


def _line_count_worktree(path: Path) -> int:
    return _line_count_bytes(path.read_bytes())


def _line_count_index(path: str) -> int:
    return _line_count_bytes(_git_bytes("show", f":{path}"))


def _definition_count_bytes(data: bytes) -> int | None:
    """Python 定义数（函数/异步函数/类，含嵌套定义）；语法错误返回 None。"""
    try:
        tree = ast.parse(data.decode("utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return None
    return sum(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        for node in ast.walk(tree)
    )


def _definition_count(path: str, *, staged: bool) -> int | None:
    if not path.endswith(".py"):
        return None
    if staged:
        try:
            return _definition_count_bytes(_git_bytes("show", f":{path}"))
        except GitError:
            return None
    try:
        return _definition_count_bytes(_repo_path(path).read_bytes())
    except OSError:
        return None


def categorize(path: str) -> Category | None:
    """按路径判断类别；不在 ratchet 范围返回 None。"""
    normalized = path.replace("\\", "/")
    parts = normalized.split("/")
    if any(part in parts for part in _EXCLUDED_PARTS):
        return None
    if normalized.endswith(_EXCLUDED_SUFFIXES):
        return None
    for category in CATEGORIES:
        if not normalized.startswith(category.root + "/"):
            continue
        if not normalized.endswith(category.suffix):
            continue
        return category
    return None


def _repo_path(rel: str) -> Path:
    return REPO_ROOT / rel


def iter_scope_files(scope: str):
    """遍历范围内所有源码文件，产出 (相对路径, 类别, 行数)。"""
    for category in CATEGORIES:
        if scope not in ("all", category.scope):
            continue
        base = REPO_ROOT / category.root
        if not base.exists():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            matched = categorize(rel)
            if matched is None or matched.name != category.name:
                continue
            yield rel, matched, _line_count_worktree(path)


def _snapshot(scope: str) -> tuple[dict[str, int], dict[str, int]]:
    frozen: dict[str, int] = {}
    warn: dict[str, int] = {}
    for rel, category, lines in iter_scope_files(scope):
        floor = WARN_FLOOR[category.scope]
        if lines >= FROZEN_LIMIT:
            frozen[rel] = lines
        elif lines >= floor:
            warn[rel] = lines
    return frozen, warn


def _commit_meta() -> tuple[str, str]:
    if not _rev_exists("HEAD"):
        return "", ""
    commit = _git("rev-parse", "HEAD").strip()
    commit_date = _git("show", "-s", "--format=%cI", "HEAD").strip()
    return commit, commit_date


def load_baseline(path: Path = BASELINE_PATH) -> dict:
    """读取并校验基线；缺失/损坏返回非 0。"""
    if not path.exists():
        _fail(
            f"基线缺失: {path.relative_to(REPO_ROOT)}；"
            "运行 `bash scripts/quality/ratchet.sh baseline --update --reason <原因>`"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _fail(f"基线损坏: {path.relative_to(REPO_ROOT)} ({exc})；不得按空基线放行")
    if data.get("version") != 1 or not isinstance(data.get("frozen"), dict) or not isinstance(data.get("warn"), dict):
        _fail(f"基线结构不合法: {path.relative_to(REPO_ROOT)}（需要 version=1 + frozen/warn 对象）")
    if not isinstance(data.get("legacy", {}), dict):
        _fail(f"基线结构不合法: {path.relative_to(REPO_ROOT)}（legacy 必须是对象）")
    for mapping_name in ("frozen", "warn", "legacy"):
        for rel, lines in data.get(mapping_name, {}).items():
            if not isinstance(rel, str) or not isinstance(lines, int):
                _fail(f"基线 {mapping_name} 含非法条目: {rel!r}")
    return data


def _fail(message: str, code: int = 2) -> None:
    print(f"[file-size] 失败: {message}", file=sys.stderr)
    raise SystemExit(code)


_RENAME_RE = re.compile(r"^(?P<prefix>.*)\{(?P<old>.*) => (?P<new>.*)\}(?P<suffix>.*)$")


def _rename_target(raw: str) -> str:
    """返回 rename 后的目标路径；非 rename 原样返回。"""
    match = _RENAME_RE.match(raw)
    if match:
        return f"{match.group('prefix')}{match.group('new')}{match.group('suffix')}"
    if " => " in raw:
        return raw.split(" => ", 1)[1]
    return raw


def _parse_numstat(staged: bool, base: str) -> list[tuple[int, int, str, bool]]:
    if staged:
        if not _rev_exists("HEAD"):
            _fail("仓库没有 HEAD，无法校验暂存区")
        output = _git("diff", "--cached", "--numstat", "-M", "--")
    else:
        if not _rev_exists(base):
            _fail(f"基线 base 引用不存在: {base}（fail-closed）")
        output = _git("diff", "--numstat", "-M", base, "--")
    changes: list[tuple[int, int, str, bool]] = []
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added_raw, deleted_raw, raw_path = parts
        if added_raw == "-" or deleted_raw == "-":
            continue
        path = _rename_target(raw_path)
        changes.append((int(added_raw), int(deleted_raw), path, path != raw_path))
    return changes


def collect_changes(staged: bool, base: str) -> list[Change]:
    """收集本次改动集（staged=暂存区；full=base..工作区+未跟踪）。"""
    base_ref = "HEAD" if staged else base
    if not _rev_exists(base_ref):
        _fail(f"base 引用不存在: {base_ref}（fail-closed）")
    base_files = set(_git("ls-tree", "-r", "--name-only", base_ref).splitlines())
    changes: list[Change] = []
    for added, deleted, path, renamed in _parse_numstat(staged, base):
        category = categorize(path)
        if category is None:
            continue
        if staged:
            try:
                current = _line_count_index(path)
            except GitError:
                # 暂存区删除的文件：删除是负增量，直接放行。
                continue
        else:
            file_path = _repo_path(path)
            if not file_path.is_file():
                continue
            current = _line_count_worktree(file_path)
        changes.append(
            Change(
                path=path,
                category=category,
                added=added,
                deleted=deleted,
                current=current,
                is_new=path not in base_files and not renamed,
                definitions=_definition_count(path, staged=staged),
            )
        )
    if not staged:
        untracked = _git("ls-files", "--others", "--exclude-standard").splitlines()
        for path in untracked:
            category = categorize(path)
            if category is None:
                continue
            file_path = _repo_path(path)
            if not file_path.is_file():
                continue
            current = _line_count_worktree(file_path)
            changes.append(
                Change(
                    path=path,
                    category=category,
                    added=current,
                    deleted=0,
                    current=current,
                    is_new=True,
                    definitions=_definition_count(path, staged=False),
                )
            )
    return changes


def _scope_matches(scope: str, category: Category | None) -> bool:
    return category is not None and scope in ("all", category.scope)


def _describe_limits(category: Category) -> str:
    warn = "无" if category.warn is None else str(category.warn)
    defs = f" 定义数 warn={DEFINITION_WARN} fail={DEFINITION_FAIL}" if category.name == "backend_src" else ""
    return (
        f"warn={warn} fail={category.fail} 被改净增<={category.allowance} "
        f"冻结线={FROZEN_LIMIT}{defs}"
    )


def cmd_check(args: argparse.Namespace) -> int:
    baseline = load_baseline()
    frozen = baseline["frozen"]
    legacy = baseline.get("legacy", {})
    changes = collect_changes(staged=args.staged, base=args.base)
    failures: list[str] = []
    warnings: list[str] = []

    for change in changes:
        if not _scope_matches(args.scope, change.category):
            continue
        category = change.category
        # Python 业务源码看“定义数”，防止在单文件里不断堆函数/方法（即使总行数未超限）。
        if (
            change.definitions is not None
            and category.name == "backend_src"
            and change.path not in frozen
            and change.path not in legacy
        ):
            if change.definitions >= DEFINITION_FAIL:
                failures.append(
                    f"{change.path}: 定义数 {change.definitions} >= fail {DEFINITION_FAIL}"
                    "（函数/方法/类）；请按职责拆分，不要在单文件继续堆方法"
                )
            elif change.definitions >= DEFINITION_WARN:
                warnings.append(
                    f"{change.path}: 定义数 {change.definitions} >= warn {DEFINITION_WARN}"
                    "（函数/方法/类）"
                )
        if change.path in frozen:
            net = change.added - change.deleted
            if net > 0:
                failures.append(
                    f"{change.path}: 存量冻结文件净增 +{net}，要求 <= 0"
                    f"（基线 {frozen[change.path]} 行，当前 {change.current} 行）"
                )
            continue
        if change.path in legacy:
            ceiling = legacy[change.path]
            if change.current > ceiling:
                failures.append(
                    f"{change.path}: 已登记历史超限文件不得继续增长"
                    f"（基线上限 {ceiling} 行，当前 {change.current} 行）；请拆分到新文件"
                )
            continue
        if change.is_new:
            if change.current >= category.fail:
                failures.append(
                    f"{change.path}: 新增文件 {change.current} 行 >= fail {category.fail} "
                    f"({category.name})"
                )
            elif category.warn is not None and change.current >= category.warn:
                warnings.append(
                    f"{change.path}: 新增文件 {change.current} 行 >= warn {category.warn} "
                    f"({category.name})"
                )
            continue

        net = change.added - change.deleted
        if change.current >= FROZEN_LIMIT:
            failures.append(
                f"{change.path}: 当前 {change.current} 行 >= {FROZEN_LIMIT}，"
                "但不在冻结基线的“已审查清单”中（先拆分，不能直接入基线）"
            )
            continue
        if net > category.allowance:
            failures.append(
                f"{change.path}: 被改文件净增 +{net} > 允许 +{category.allowance} "
                f"({category.name})"
            )

    mode = "暂存区" if args.staged else f"工作区 vs {args.base}"
    print(f"[file-size] 检查范围={args.scope} 模式={mode} 改动文件={len(changes)}")
    for warning in warnings:
        print(f"[file-size] WARN  {warning}")
    if failures:
        for failure in failures:
            print(f"[file-size] FAIL  {failure}", file=sys.stderr)
        return 1
    print("[file-size] OK")
    return 0


def _merge_old_other_scope(old: dict, scope: str) -> tuple[dict[str, int], dict[str, int]]:
    frozen: dict[str, int] = {}
    warn: dict[str, int] = {}
    for mapping_name, target in (("frozen", frozen), ("warn", warn)):
        for rel, lines in old.get(mapping_name, {}).items():
            category = categorize(rel)
            if category is None:
                continue
            if scope in ("all", category.scope):
                continue
            target[rel] = lines
    return frozen, warn


def _legacy_carry(old: dict, scope: str) -> dict[str, int]:
    """携带历史豁免清单：同 scope 条目只允许收紧（取旧值/当前较小者），不自动放宽。"""
    legacy: dict[str, int] = {}
    for rel, old_lines in old.get("legacy", {}).items():
        category = categorize(rel)
        if category is None:
            continue
        if not _scope_matches(scope, category):
            legacy[rel] = old_lines
            continue
        path = _repo_path(rel)
        if not path.is_file():
            continue
        legacy[rel] = min(old_lines, _line_count_worktree(path))
    return legacy


def _validate_not_worse(
    old: dict,
    new_frozen: dict[str, int],
    new_warn: dict[str, int],
    new_legacy: dict[str, int],
    accept_existing: bool,
    scope: str,
) -> list[str]:
    failures: list[str] = []
    old_frozen = old.get("frozen", {})
    old_warn = old.get("warn", {})
    old_legacy = old.get("legacy", {})
    for rel, old_lines in old_frozen.items():
        category = categorize(rel)
        if not _scope_matches(scope, category):
            continue
        if rel in new_frozen and new_frozen[rel] > old_lines:
            failures.append(f"{rel}: 冻结基线不得增大（{old_lines} -> {new_frozen[rel]}）")
    for rel, lines in new_frozen.items():
        category = categorize(rel)
        if not _scope_matches(scope, category):
            continue
        if rel not in old_frozen:
            failures.append(
                f"{rel}: 新增冻结文件 {lines} 行 >= {FROZEN_LIMIT}；"
                "必须拆分或走 architect 例外，不能直接写入 baseline"
            )
    # 新增预警文件若已超过该类别的 fail 阈值，同样拒绝写入基线（防止绕过 check）。
    for rel, lines in new_warn.items():
        category = categorize(rel)
        if not _scope_matches(scope, category):
            continue
        if rel in old_frozen or rel in old_warn:
            continue
        if lines >= category.fail:
            failures.append(
                f"{rel}: 新增文件 {lines} 行 >= fail {category.fail}；"
                "先拆分，不能靠写入 baseline 绕过 check"
            )
    for rel, old_lines in old_legacy.items():
        category = categorize(rel)
        if not _scope_matches(scope, category):
            continue
        if rel in new_legacy and new_legacy[rel] > old_lines:
            failures.append(f"{rel}: 历史超限豁免上限不得增大（{old_lines} -> {new_legacy[rel]}）")
    for rel in new_legacy:
        category = categorize(rel)
        if not _scope_matches(scope, category):
            continue
        if rel not in old_legacy and not accept_existing:
            failures.append(
                f"{rel}: 新增历史超限豁免必须显式使用 --accept-existing（并填写原因）"
            )
    return failures


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    path.write_text(text, encoding="utf-8")


def _build_candidate(scope: str, old: dict) -> dict:
    frozen_new, warn_new = _snapshot(scope)
    frozen_old, warn_old = _merge_old_other_scope(old, scope)
    frozen_old.update(frozen_new)
    warn_old.update(warn_new)
    commit, commit_date = _commit_meta()
    return {
        "version": 1,
        "commit": commit,
        "commit_date": commit_date,
        "thresholds": {
            "frozen_limit": FROZEN_LIMIT,
            "warn_floor": WARN_FLOOR,
            "categories": {
                category.name: {
                    "warn": category.warn,
                    "fail": category.fail,
                    "modified_allowance": category.allowance,
                }
                for category in CATEGORIES
            },
        },
        "frozen": frozen_old,
        "warn": warn_old,
        "legacy": _legacy_carry(old, scope),
    }


def _comparable(data: dict) -> dict:
    """基线一致性只比较规则相关字段；commit 是生成元数据，不参与门禁。"""
    return {
        "version": data.get("version"),
        "thresholds": data.get("thresholds"),
        "frozen": data.get("frozen"),
        "warn": data.get("warn"),
        "legacy": data.get("legacy", {}),
    }


def cmd_baseline(args: argparse.Namespace) -> int:
    if args.update and not args.reason.strip():
        _fail("--update 必须同时提供 --reason <原因>（baseline 更新需可审计）")

    old: dict = {}
    old_exists = BASELINE_PATH.exists()
    if old_exists:
        old = load_baseline()

    candidate = _build_candidate(args.scope, old)
    # 只校验本次 scope 内的条目；other scope 已原样保留。
    candidate_frozen = {
        rel: lines
        for rel, lines in candidate["frozen"].items()
        if _scope_matches(args.scope, categorize(rel))
    }
    candidate_warn = {
        rel: lines
        for rel, lines in candidate["warn"].items()
        if _scope_matches(args.scope, categorize(rel))
    }
    if args.accept_existing:
        # 一次性接收历史遗留超限：只有显式 --accept-existing 才把当前
        # “新增文件超限 / 被改文件净增超限”的路径登记为 legacy 冻结上限。
        for change in collect_changes(staged=False, base=args.base):
            if not _scope_matches(args.scope, change.category):
                continue
            if change.current >= FROZEN_LIMIT:
                continue
            if change.path in candidate["frozen"] or change.path in candidate["legacy"]:
                continue
            violates = (change.is_new and change.current >= change.category.fail) or (
                not change.is_new and (change.added - change.deleted) > change.category.allowance
            )
            if violates:
                candidate["legacy"][change.path] = change.current
    candidate_legacy = {
        rel: lines
        for rel, lines in candidate["legacy"].items()
        if _scope_matches(args.scope, categorize(rel))
    }
    failures = (
        _validate_not_worse(
            old,
            candidate_frozen,
            candidate_warn,
            candidate_legacy,
            args.accept_existing,
            args.scope,
        )
        if old_exists
        else []
    )

    if failures:
        for failure in failures:
            print(f"[file-size] REFUSE  {failure}", file=sys.stderr)
        return 1

    if not args.update:
        if not old_exists:
            _fail("基线不存在；先运行 `ratchet.sh baseline --update --reason <原因>` 生成")
        if _comparable(candidate) != _comparable(old):
            print(
                "[file-size] 基线待更新（只允许收紧/合规新增）；"
                "运行 `bash scripts/quality/ratchet.sh baseline --update --reason <原因>`",
                file=sys.stderr,
            )
            return 1
        print("[file-size] baseline 一致")
        return 0

    _write_json(BASELINE_PATH, candidate)
    print(
        f"[file-size] 已写入 {BASELINE_PATH.relative_to(REPO_ROOT)} "
        f"(frozen={len(candidate['frozen'])}, warn={len(candidate['warn'])}, "
        f"legacy={len(candidate.get('legacy', {}))})"
    )
    return 0


def cmd_explain(args: argparse.Namespace) -> int:
    baseline = load_baseline()
    target = args.target
    if target in (None, "", "frozen", "warn", "legacy"):
        print(
            f"[file-size] baseline commit={baseline.get('commit', '')[:12]} "
            f"frozen={len(baseline['frozen'])} warn={len(baseline['warn'])} "
            f"legacy={len(baseline.get('legacy', {}))}"
        )
        if target in (None, "", "frozen"):
            print("冻结清单（>=3000，净增必须 <=0）：")
            for rel, lines in sorted(baseline["frozen"].items(), key=lambda item: -item[1]):
                if _scope_matches(args.scope, categorize(rel)):
                    print(f"  {lines:>6}  {rel}")
        if target in (None, "", "warn"):
            print("预警清单（存量较大，未冻结）：")
            for rel, lines in sorted(baseline["warn"].items(), key=lambda item: -item[1]):
                if _scope_matches(args.scope, categorize(rel)):
                    print(f"  {lines:>6}  {rel}")
        if target in (None, "", "legacy"):
            print("历史超限冻结上限（不得增长；需拆分后消除）：")
            for rel, lines in sorted(baseline.get("legacy", {}).items(), key=lambda item: -item[1]):
                if _scope_matches(args.scope, categorize(rel)):
                    print(f"  {lines:>6}  {rel}")
        return 0

    category = categorize(target)
    if category is None:
        _fail(f"不是 ratchet 范围文件: {target}")
    file_path = _repo_path(target)
    if not file_path.is_file():
        _fail(f"文件不存在: {target}")
    current = _line_count_worktree(file_path)
    frozen_size = baseline["frozen"].get(target)
    print(f"[file-size] {target}")
    print(f"  类别: {category.name}")
    print(f"  当前: {current} 行")
    print(f"  基线冻结: {frozen_size if frozen_size is not None else '无'}")
    legacy_size = baseline.get("legacy", {}).get(target)
    print(f"  历史超限上限: {legacy_size if legacy_size is not None else '无'}")
    if category.name == "backend_src":
        defs = _definition_count(target, staged=False)
        shown = defs if defs is not None else "不可解析"
        print(f"  定义数: {shown}（warn {DEFINITION_WARN} / fail {DEFINITION_FAIL}）")
    print(f"  规则: {_describe_limits(category)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="文件体量 ratchet（G-01）")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(cmd: argparse.ArgumentParser) -> None:
        cmd.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
        cmd.add_argument("--staged", action="store_true", help="只检查暂存区（pre-commit）")
        cmd.add_argument("--base", default="HEAD", help="全量检查的比较基线（默认 HEAD）")

    check = sub.add_parser("check", help="检查本次改动 vs baseline")
    add_common(check)
    check.set_defaults(func=cmd_check)

    baseline = sub.add_parser("baseline", help="校验或更新体量基线")
    baseline.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    baseline.add_argument("--update", action="store_true", help="写入基线（只允许收紧/合规新增）")
    baseline.add_argument(
        "--accept-existing",
        action="store_true",
        help="一次性接收当前已超限文件为历史冻结上限（必须配合 --update/--reason）",
    )
    baseline.add_argument("--base", default="origin/dev", help="--accept-existing 扫描的历史比较基线")
    baseline.add_argument("--reason", default="", help="更新原因（--update 必填）")
    baseline.set_defaults(func=cmd_baseline)

    explain = sub.add_parser("explain", help="打印基线/单文件体量详情")
    explain.add_argument("target", nargs="?", default=None)
    explain.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    explain.set_defaults(func=cmd_explain)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
