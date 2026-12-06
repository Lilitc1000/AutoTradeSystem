#!/usr/bin/env python3
"""质量指标 ratchet：noqa / type: ignore / 裸 fetch / 重复 req 计数。

设计基线：docs/agents/quality-baseline.md §3.2。
- 存量指标只减不增；下降后可显式 `baseline --update --reason <原因>` 收紧。
- 基线缺失/损坏、git 不可用一律非 0（fail-closed）。
- `--staged` 用 git 索引快照计数（pre-commit）；默认用工作区（含未跟踪未忽略文件）。

边界：只读 git 与源码，不修改业务代码。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = Path(__file__).resolve().parent / "baseline" / "metrics.json"

# 指标定义：prefix 决定 --scope 过滤。
DEFINITIONS: dict[str, str] = {
    "backend_src_noqa": "backend/src 中含 noqa 的行数",
    "backend_src_type_ignore": "backend/src 中含 `type: ignore` 的行数",
    "backend_tests_noqa": "backend/tests 中含 noqa 的行数",
    "backend_tests_type_ignore": "backend/tests 中含 `type: ignore` 的行数",
    "frontend_bare_fetch": "frontend/src 中裸 fetch( 的行数（排除 api/client.ts）",
    "frontend_dup_req": "frontend/src/api 中重复定义 async function req 的文件数",
}


class MetricError(RuntimeError):
    """git grep 失败。"""


def _fail(message: str, code: int = 2) -> None:
    print(f"[metrics] 失败: {message}", file=sys.stderr)
    raise SystemExit(code)


def _git_grep(pattern: str, paths: list[str], *, staged: bool, files_only: bool, excludes: list[str] | None = None) -> int:
    args = [
        "git",
        "-C",
        str(REPO_ROOT),
        "grep",
        "-l" if files_only else "-n",
        "-E",
        "--cached" if staged else "--untracked",
        pattern,
        "--",
    ]
    args.extend(paths)
    for exclude in excludes or []:
        args.append(f":(exclude){exclude}")
    proc = subprocess.run(args, check=False, capture_output=True, text=True)
    if proc.returncode == 0:
        return len(proc.stdout.splitlines())
    if proc.returncode == 1:
        return 0
    raise MetricError(proc.stderr.strip() or f"git grep 退出码 {proc.returncode}")


def scan(staged: bool, scope: str) -> dict[str, int]:
    """按范围统计指标。"""
    counts: dict[str, int] = {}
    if scope in ("backend", "all"):
        counts["backend_src_noqa"] = _git_grep(
            "noqa", ["backend/src"], staged=staged, files_only=False
        )
        counts["backend_src_type_ignore"] = _git_grep(
            "type:[[:space:]]*ignore", ["backend/src"], staged=staged, files_only=False
        )
        counts["backend_tests_noqa"] = _git_grep(
            "noqa", ["backend/tests"], staged=staged, files_only=False
        )
        counts["backend_tests_type_ignore"] = _git_grep(
            "type:[[:space:]]*ignore", ["backend/tests"], staged=staged, files_only=False
        )
    if scope in ("frontend", "all"):
        counts["frontend_bare_fetch"] = _git_grep(
            "fetch[[:space:]]*\\(",
            ["frontend/src"],
            staged=staged,
            files_only=False,
            excludes=["frontend/src/api/client.ts"],
        )
        counts["frontend_dup_req"] = _git_grep(
            "async[[:space:]]+function[[:space:]]+req",
            ["frontend/src/api"],
            staged=staged,
            files_only=True,
        )
    return counts


def _key_scope(key: str) -> str:
    return key.split("_", 1)[0]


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
    if data.get("version") != 1 or not isinstance(data.get("metrics"), dict):
        _fail(f"基线结构不合法: {BASELINE_PATH.relative_to(REPO_ROOT)}（需要 version=1 + metrics 对象）")
    for key, value in data["metrics"].items():
        if key not in DEFINITIONS or not isinstance(value, int) or value < 0:
            _fail(f"基线指标非法: {key!r}={value!r}")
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


def _filter_scope(counts: dict[str, int], scope: str) -> dict[str, int]:
    return {key: value for key, value in counts.items() if scope in ("all", _key_scope(key))}


def cmd_check(args: argparse.Namespace) -> int:
    baseline = load_baseline()
    current_all = scan(staged=args.staged, scope=args.scope)
    current = _filter_scope(current_all, args.scope)
    failures: list[str] = []
    tighter: list[str] = []

    for key, baseline_value in baseline["metrics"].items():
        if args.scope != "all" and _key_scope(key) != args.scope:
            continue
        if key not in current:
            failures.append(f"{key}: 指标已无定义，但 baseline 仍有记录（baseline 过期）")
            continue
        value = current[key]
        if value > baseline_value:
            failures.append(f"{key}: {value} > baseline {baseline_value}（只减不增）")
        elif value < baseline_value:
            tighter.append(f"{key}: {value} < baseline {baseline_value}（可收紧）")

    for key in current:
        if key not in baseline["metrics"]:
            failures.append(f"{key}: 新指标未入 baseline（先运行 baseline --update）")

    mode = "暂存区" if args.staged else "工作区"
    print(f"[metrics] 检查范围={args.scope} 模式={mode}")
    for item in tighter:
        print(f"[metrics] INFO  {item}")
    if failures:
        for failure in failures:
            print(f"[metrics] FAIL  {failure}", file=sys.stderr)
        return 1
    print("[metrics] OK")
    return 0


def _comparable(data: dict) -> dict:
    """基线一致性只比较指标；commit 是生成元数据，不参与门禁。"""
    return {"version": data.get("version"), "metrics": data.get("metrics")}


def cmd_baseline(args: argparse.Namespace) -> int:
    if args.update and not args.reason.strip():
        _fail("--update 必须同时提供 --reason <原因>（baseline 更新需可审计）")

    old_exists = BASELINE_PATH.exists()
    old = load_baseline() if old_exists else {"version": 1, "metrics": {}}
    current_all = scan(staged=False, scope=args.scope)
    current = _filter_scope(current_all, args.scope)

    merged = dict(old.get("metrics", {}))
    failures: list[str] = []
    for key, value in current.items():
        if key in merged:
            if value > merged[key]:
                failures.append(f"{key}: 不得增大（baseline {merged[key]} -> {value}）")
            else:
                merged[key] = value
        else:
            # 新指标首次冻结当前值；后续同样只减不增。
            merged[key] = value
    # 本次 scope 内已消失的指标从基线删除（指标定义变更需显式处理）。
    for key in list(merged):
        if args.scope != "all" and _key_scope(key) != args.scope:
            continue
        if key not in current:
            del merged[key]

    if failures:
        for failure in failures:
            print(f"[metrics] REFUSE  {failure}", file=sys.stderr)
        return 1

    commit, commit_date = _commit_meta()
    candidate = {
        "version": 1,
        "commit": commit,
        "commit_date": commit_date,
        "metrics": merged,
    }

    if not args.update:
        if not old_exists:
            _fail("基线不存在；先运行 `ratchet.sh baseline --update --reason <原因>` 生成")
        if _comparable(candidate) != _comparable(old):
            print(
                "[metrics] 基线待更新（只允许收紧/新增指标）；"
                "运行 `bash scripts/quality/ratchet.sh baseline --update --reason <原因>`",
                file=sys.stderr,
            )
            return 1
        print("[metrics] baseline 一致")
        return 0

    _write_json(candidate)
    print(f"[metrics] 已写入 {BASELINE_PATH.relative_to(REPO_ROOT)}（{len(merged)} 项）")
    return 0


def cmd_explain(args: argparse.Namespace) -> int:
    baseline = load_baseline()
    key = args.metric
    if key not in DEFINITIONS:
        _fail(f"未知指标: {key}；可选: {', '.join(DEFINITIONS)}")
    current = scan(staged=args.staged, scope="all")[key]
    baseline_value = baseline["metrics"].get(key)
    print(f"[metrics] {key}")
    print(f"  定义: {DEFINITIONS[key]}")
    print(f"  当前: {current}")
    print(f"  基线: {baseline_value if baseline_value is not None else '未登记'}")
    if baseline_value is not None:
        print(f"  差值: {current - baseline_value:+d}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="质量指标 ratchet（G-01）")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="检查指标 vs baseline")
    check.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    check.add_argument("--staged", action="store_true", help="只检查暂存区（pre-commit）")
    check.set_defaults(func=cmd_check)

    baseline = sub.add_parser("baseline", help="校验或更新指标基线")
    baseline.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    baseline.add_argument("--update", action="store_true", help="写入基线（只允许收紧）")
    baseline.add_argument("--reason", default="", help="更新原因（--update 必填）")
    baseline.set_defaults(func=cmd_baseline)

    explain = sub.add_parser("explain", help="打印单个指标")
    explain.add_argument("metric")
    explain.add_argument("--staged", action="store_true")
    explain.set_defaults(func=cmd_explain)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
