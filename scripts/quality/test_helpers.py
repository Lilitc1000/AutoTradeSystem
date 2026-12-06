#!/usr/bin/env python3
"""测试 helper 重复定义 ratchet：冻结存量、拒绝新增。

设计基线：docs/agents/quality-baseline.md §2.3 / §3.2（QG-10、QINV-08）。
- 扫描 `backend/tests` 的顶层 `def` / `class`（跳过 `test_*` 与 `class Test*`）；
- 扫描 `frontend/tests` 的顶层 `function` / `const` helper；
- 同名定义出现 >1 次即“重复”；baseline 冻结存量次数，新增重复或次数上升 = 失败；
- 存量只减不增：次数下降后运行 `baseline --update --reason <原因>` 收紧。

`--staged` 用 git 索引快照扫描（pre-commit）；默认扫描工作区（含未跟踪、未忽略文件）。
基线缺失/损坏、git 不可用一律非 0（fail-closed）。只读源码，不修改业务代码。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = Path(__file__).resolve().parent / "baseline" / "test_helpers.json"

# git grep 粗筛；精确解析在 Python 侧完成，避免 ERE 与 Python re 能力差异。
_GREP_PATTERN = {
    "backend": r"^(async[[:space:]]+)?(def|class)[[:space:]]+[A-Za-z_]",
    "frontend": r"^(export[[:space:]]+)?(async[[:space:]]+)?(function|const)[[:space:]]+[A-Za-z_$]",
}
SCAN_PATHS = {
    "backend": ["backend/tests"],
    "frontend": ["frontend/tests"],
}
_EXCLUDE_PATHSPECS = (
    ":(exclude)**/__pycache__/**",
    ":(exclude)**/node_modules/**",
    ":(exclude)**/*.d.ts",
)

_BACKEND_DEF = re.compile(r"^(?:async\s+)?(def|class)\s+([A-Za-z_]\w*)")
_FRONTEND_FUNCTION = re.compile(r"^(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)")
_FRONTEND_CONST = re.compile(r"^(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*(?::[^=]*)?=")


class GitError(RuntimeError):
    """git 命令失败。"""


@dataclass(frozen=True)
class Location:
    """一处 helper 定义。"""

    path: str
    line: int


def _fail(message: str, code: int = 2) -> NoReturn:
    print(f"[test-helpers] 失败: {message}", file=sys.stderr)
    raise SystemExit(code)


def _git_grep(scope: str, staged: bool) -> list[tuple[str, int, str]]:
    """返回 [(path, line, content)]；git grep 无匹配返回空列表。"""
    args = [
        "git",
        "-C",
        str(REPO_ROOT),
        "grep",
        "-n",
        "-I",
        "-E",
        "--cached" if staged else "--untracked",
        _GREP_PATTERN[scope],
        "--",
        *SCAN_PATHS[scope],
        *_EXCLUDE_PATHSPECS,
    ]
    proc = subprocess.run(args, check=False, capture_output=True, text=True)
    if proc.returncode == 1:
        return []
    if proc.returncode != 0:
        raise GitError(proc.stderr.strip() or f"git grep 退出码 {proc.returncode}")
    matches: list[tuple[str, int, str]] = []
    for raw in proc.stdout.splitlines():
        parts = raw.split(":", 2)
        if len(parts) != 3:
            continue
        path, line_raw, content = parts
        try:
            line = int(line_raw)
        except ValueError:
            continue
        matches.append((path, line, content))
    return matches


def _backend_name(content: str) -> str | None:
    match = _BACKEND_DEF.match(content)
    if not match:
        return None
    kind, name = match.group(1), match.group(2)
    if kind == "def" and name.startswith("test_"):
        return None
    if kind == "class" and name.startswith("Test"):
        return None
    return name


def _frontend_name(content: str) -> str | None:
    match = _FRONTEND_FUNCTION.match(content) or _FRONTEND_CONST.match(content)
    return match.group(1) if match else None


def scan(scope: str, *, staged: bool) -> dict[str, list[Location]]:
    """统计范围内每个 helper 名的定义位置。"""
    parser = _backend_name if scope == "backend" else _frontend_name
    definitions: dict[str, list[Location]] = {}
    for path, line, content in _git_grep(scope, staged):
        name = parser(content)
        if name is None:
            continue
        definitions.setdefault(name, []).append(Location(path, line))
    return definitions


def _duplicates(definitions: dict[str, list[Location]]) -> dict[str, int]:
    return {name: len(locs) for name, locs in definitions.items() if len(locs) > 1}


def _scope_name(scope: str) -> str:
    return scope


def load_baseline() -> dict:
    if not BASELINE_PATH.exists():
        _fail(
            f"基线缺失: {BASELINE_PATH.relative_to(REPO_ROOT)}；"
            "运行 `bash scripts/quality/ratchet.sh baseline --update --reason <原因>`"
        )
    try:
        data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _fail(f"基线损坏: {BASELINE_PATH.relative_to(REPO_ROOT)} ({exc})；不得按空基线放行")
    if data.get("version") != 1 or not isinstance(data.get("scopes"), dict):
        _fail(
            f"基线结构不合法: {BASELINE_PATH.relative_to(REPO_ROOT)}"
            "（需要 version=1 + scopes 对象）"
        )
    for scope, entries in data["scopes"].items():
        if scope not in SCAN_PATHS or not isinstance(entries, dict):
            _fail(f"基线 scope 非法: {scope!r}")
        for name, count in entries.items():
            if not isinstance(name, str) or not isinstance(count, int) or count < 2:
                _fail(f"基线 helper 条目非法: {scope}.{name!r}={count!r}（重复次数须 >=2）")
    return data


def _commit_meta() -> tuple[str, str]:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "--quiet", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return "", ""
    commit = proc.stdout.strip()
    date = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", "-s", "--format=%cI", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return commit, date


def _write_json(data: dict) -> None:
    BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    BASELINE_PATH.write_text(text, encoding="utf-8")


def _merge_other_scope(old: dict, scope: str) -> dict[str, dict[str, int]]:
    merged: dict[str, dict[str, int]] = {}
    for other_scope, entries in old.get("scopes", {}).items():
        if scope in ("all", _scope_name(other_scope)):
            continue
        merged[other_scope] = dict(entries)
    return merged


def _parse_scope_arg(scope: str) -> list[str]:
    if scope == "all":
        return ["backend", "frontend"]
    return [scope]


def cmd_check(args: argparse.Namespace) -> int:
    baseline = load_baseline()
    failures: list[str] = []
    tighter: list[str] = []

    for scope in _parse_scope_arg(args.scope):
        current = _duplicates(scan(scope, staged=args.staged))
        frozen = baseline["scopes"].get(scope)
        if frozen is None:
            failures.append(
                f"{scope}: baseline 未登记该范围（先运行 baseline --update --reason）"
            )
            continue
        for name, baseline_count in frozen.items():
            value = current.get(name, 0)
            if value > baseline_count:
                failures.append(
                    f"{scope}.{name}: 重复定义 {value} 处 > baseline {baseline_count}（只减不增）"
                )
            elif value < baseline_count:
                tighter.append(
                    f"{scope}.{name}: {value} 处 < baseline {baseline_count}（可收紧）"
                )
        for name, value in current.items():
            if name not in frozen:
                failures.append(
                    f"{scope}.{name}: 新增重复定义 {value} 处（baseline 未登记；先消除重复）"
                )

    mode = "暂存区（git 索引）" if args.staged else "工作区"
    print(f"[test-helpers] 检查范围={args.scope} 模式={mode}")
    for item in tighter:
        print(f"[test-helpers] INFO  {item}")
    if failures:
        for failure in failures:
            print(f"[test-helpers] FAIL  {failure}", file=sys.stderr)
        return 1
    print("[test-helpers] OK")
    return 0


def _comparable(data: dict) -> dict:
    """基线一致性只比较 scopes；commit 是生成元数据，不参与门禁。"""
    return {"version": data.get("version"), "scopes": data.get("scopes")}


def cmd_baseline(args: argparse.Namespace) -> int:
    if args.update and not args.reason.strip():
        _fail("--update 必须同时提供 --reason <原因>（baseline 更新需可审计）")

    old_exists = BASELINE_PATH.exists()
    old = load_baseline() if old_exists else {"version": 1, "scopes": {}}
    merged = _merge_other_scope(old, args.scope)
    for scope in _parse_scope_arg(args.scope):
        current = _duplicates(scan(scope, staged=False))
        previous = old.get("scopes", {}).get(scope)
        scope_registered = previous is not None
        previous = previous or {}
        next_entries: dict[str, int] = {}
        for name, value in current.items():
            if name in previous:
                if value > previous[name]:
                    print(
                        f"[test-helpers] REFUSE  {scope}.{name}: "
                        f"不得增大（baseline {previous[name]} -> {value}）",
                        file=sys.stderr,
                    )
                    return 1
                next_entries[name] = value
            elif not scope_registered:
                # 该范围首次登记：冻结当前存量重复。
                next_entries[name] = value
            else:
                print(
                    f"[test-helpers] REFUSE  {scope}.{name}: 新增重复定义 {value} 处；"
                    "先消除重复，不能直接写入 baseline",
                    file=sys.stderr,
                )
                return 1
        # 本次 scope 内已消失/不再重复的条目删除（只减不增）。
        merged[scope] = next_entries

    commit, commit_date = _commit_meta()
    candidate = {
        "version": 1,
        "commit": commit,
        "commit_date": commit_date,
        "scopes": merged,
    }

    if not args.update:
        if not old_exists:
            _fail("基线不存在；先运行 `ratchet.sh baseline --update --reason <原因>` 生成")
        if _comparable(candidate) != _comparable(old):
            print(
                "[test-helpers] 基线待更新（只允许收紧）；"
                "运行 `bash scripts/quality/ratchet.sh baseline --update --reason <原因>`",
                file=sys.stderr,
            )
            return 1
        print("[test-helpers] baseline 一致")
        return 0

    _write_json(candidate)
    total = sum(sum(entries.values()) for entries in merged.values())
    print(
        f"[test-helpers] 已写入 {BASELINE_PATH.relative_to(REPO_ROOT)} "
        f"(scope={len(merged)}, 重复定义 {total} 处)"
    )
    return 0


def cmd_explain(args: argparse.Namespace) -> int:
    baseline = load_baseline()
    target = args.target.strip()
    if not target:
        print(
            f"[test-helpers] baseline commit={baseline.get('commit', '')[:12]} "
            f"scopes={','.join(sorted(baseline['scopes']))}"
        )
        for scope in _parse_scope_arg(args.scope):
            entries = baseline["scopes"].get(scope, {})
            print(f"  {scope}: {len(entries)} 个重复 helper，{sum(entries.values())} 处定义")
        return 0

    found = False
    for scope in _parse_scope_arg(args.scope):
        locations = scan(scope, staged=False).get(target)
        if not locations:
            continue
        found = True
        baseline_count = baseline["scopes"].get(scope, {}).get(target)
        print(f"[test-helpers] {scope}.{target}")
        print(f"  当前: {len(locations)} 处")
        print(f"  基线: {baseline_count if baseline_count is not None else '未登记'}")
        for location in locations:
            print(f"    {location.path}:{location.line}")
    if not found:
        _fail(f"未找到 helper 重复定义: {target}（当前未重复或名称拼写不符）")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="测试 helper 重复 ratchet（G-01-D）")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="检查重复 helper vs baseline")
    check.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    check.add_argument("--staged", action="store_true", help="只检查暂存区（pre-commit）")
    check.set_defaults(func=cmd_check)

    baseline = sub.add_parser("baseline", help="校验或更新 helper 基线")
    baseline.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    baseline.add_argument("--update", action="store_true", help="写入基线（只允许收紧）")
    baseline.add_argument("--reason", default="", help="更新原因（--update 必填）")
    baseline.set_defaults(func=cmd_baseline)

    explain = sub.add_parser("explain", help="打印单个 helper 的重复位置")
    explain.add_argument("target", nargs="?", default="")
    explain.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    explain.set_defaults(func=cmd_explain)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
