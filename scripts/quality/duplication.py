#!/usr/bin/env python3
"""重复代码 ratchet：jscpd 包装 + baseline 冻结。

设计基线：docs/agents/quality-baseline.md §3.2（QG-08、QINV-08）。
- 配置真相源：仓库根 `.jscpd.json`（min-tokens=100 / min-lines=10，排除 migrations/generated/二进制，
  **不排除任何 `tests/` 目录**）；
- 后端范围 `backend/`，前端范围 `frontend/src` + `frontend/tests`；
- baseline 冻结当前重复块数、重复行数、百分比与总行数；**门禁主指标是绝对重复量**
  （clones、duplicated_lines），只减不增；
- percentage 仍报告/记录，但**不单独作为失败条件**：格式化/删代码缩小分母会让它上升而
  绝对重复量下降；只有 clones 或 duplicated_lines 也上升时，percentage 才作为真实重复
  增长的失败证据；否则仅 INFO“分母效应”；
- 工具/配置/基线缺失或损坏一律非 0（fail-closed）；report 写入临时目录，不污染工作区。

重复检测本质是全局性质，`--staged` 仍按全量范围扫描（更严格，不做静默跳过）。
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple, NoReturn

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = Path(__file__).resolve().parent / "baseline" / "duplication.json"

MIN_TOKENS = 100
MIN_LINES = 10
SCOPES: dict[str, list[str]] = {
    "backend": ["backend"],
    "frontend": ["frontend/src", "frontend/tests"],
}
# 前端已有自己的 `.jscpd.json`（G-01-D 前端部分）；后端使用仓库根跨端配置。
CONFIG_BY_SCOPE: dict[str, Path] = {
    "backend": REPO_ROOT / ".jscpd.json",
    "frontend": REPO_ROOT / "frontend" / ".jscpd.json",
}
# 参与基线记录/校验的字段；`lines`/`sources` 只记录（总行数会随代码增长）。
METRICS = ("clones", "duplicated_lines", "percentage", "lines", "sources")
# 门禁主指标：绝对重复量，只减不增（不受总行数/分母变化影响）。
GATED_METRICS = ("clones", "duplicated_lines")
# 辅助指标：仍报告/记录；只有绝对重复量同步上升时才作为失败证据。
EVIDENCE_METRIC = "percentage"


class DupError(RuntimeError):
    """jscpd 执行或报告解析失败。"""


class Verdict(NamedTuple):
    """单个范围的判定结果；纯数据，便于自测。"""

    failures: list[str]
    tighter: list[str]
    infos: list[str]


def _fail(message: str, code: int = 2) -> NoReturn:
    print(f"[duplication] 失败: {message}", file=sys.stderr)
    raise SystemExit(code)


def _find_jscpd() -> str:
    local = REPO_ROOT / "frontend" / "node_modules" / ".bin" / "jscpd"
    if local.is_file():
        return str(local)
    found = shutil.which("jscpd")
    if found:
        return found
    _fail(
        "缺少 jscpd。frontend devDependencies 已声明，执行 "
        "`cd frontend && npm install` 后可用；不允许静默跳过。"
    )


def _load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DupError(f"读取 {path} 失败: {exc}") from exc


def run_jscpd(scope: str) -> dict:
    """运行 jscpd 并返回该范围的统计摘要。"""
    config_path = CONFIG_BY_SCOPE[scope]
    if not config_path.exists():
        _fail(
            f"jscpd 配置缺失: {config_path.relative_to(REPO_ROOT)}（fail-closed）"
        )
    jscpd = _find_jscpd()
    with tempfile.TemporaryDirectory(prefix=f"jscpd-{scope}-") as outdir:
        command = [
            jscpd,
            "--config",
            str(config_path),
            "--reporters",
            "json",
            "--output",
            outdir,
            *SCOPES[scope],
        ]
        proc = subprocess.run(
            command,
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise DupError(proc.stderr.strip() or proc.stdout.strip() or "jscpd 非 0 退出")
        report_path = Path(outdir) / "jscpd-report.json"
        if not report_path.exists():
            raise DupError("jscpd 未生成 jscpd-report.json")
        report = _load_json(report_path)

    duplicates = report.get("duplicates")
    total = report.get("statistics", {}).get("total")
    if not isinstance(duplicates, list) or not isinstance(total, dict):
        raise DupError("jscpd 报告结构非法（缺少 duplicates / statistics.total）")
    return {
        "clones": len(duplicates),
        "duplicated_lines": int(total.get("duplicatedLines", 0)),
        "percentage": round(float(total.get("percentage", 0.0)), 6),
        "lines": int(total.get("lines", 0)),
        "sources": int(total.get("sources", 0)),
    }


def _scope_list(scope: str) -> list[str]:
    if scope == "all":
        return ["backend", "frontend"]
    return [scope]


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
    for scope, stats in data["scopes"].items():
        if scope not in SCOPES or not isinstance(stats, dict):
            _fail(f"基线 scope 非法: {scope!r}")
        for metric in METRICS:
            value = stats.get(metric)
            if not isinstance(value, (int, float)) or value < 0:
                _fail(f"基线指标非法: {scope}.{metric}={value!r}")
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


def _increased(metric: str, current: float, baseline: float) -> bool:
    if metric == "percentage":
        return current > baseline and not math.isclose(
            current, baseline, rel_tol=1e-9, abs_tol=1e-9
        )
    return current > baseline


def _same(metric: str, current: float, baseline: float) -> bool:
    if metric == "percentage":
        return math.isclose(current, baseline, rel_tol=1e-9, abs_tol=1e-9)
    return current == baseline


def judge(scope: str, current: dict, frozen: dict) -> Verdict:
    """判定单范围当前统计 vs 基线；纯函数（不执行 jscpd），供 check/自测复用。

    门禁口径：
    - clones / duplicated_lines 任一上升 = 失败；下降 = 可收紧；
    - percentage 上升本身不失败（分母缩小效应）；但若 clones 或 duplicated_lines
      同时上升，percentage 作为“真实重复增长”的失败证据；
    - percentage 下降仍可作为可收紧项。
    """
    absolute_growth = [
        metric
        for metric in GATED_METRICS
        if _increased(metric, current[metric], frozen[metric])
    ]
    failures: list[str] = []
    tighter: list[str] = []
    infos: list[str] = []

    for metric in GATED_METRICS:
        if metric in absolute_growth:
            failures.append(
                f"{scope}.{metric}: {current[metric]} > baseline {frozen[metric]}（只减不增）"
            )
        elif not _same(metric, current[metric], frozen[metric]):
            tighter.append(
                f"{scope}.{metric}: {current[metric]} < baseline {frozen[metric]}（可收紧）"
            )

    percentage = EVIDENCE_METRIC
    if _increased(percentage, current[percentage], frozen[percentage]):
        if absolute_growth:
            failures.append(
                f"{scope}.{percentage}: {current[percentage]} > baseline {frozen[percentage]}，"
                f"且绝对重复量同步上升（{', '.join(absolute_growth)}）→ 真实重复增长"
            )
        else:
            infos.append(
                f"{scope}.{percentage}: {current[percentage]} > baseline {frozen[percentage]}，"
                f"但 clones/duplicated_lines 未上升；总行 {frozen['lines']}->{current['lines']}"
                " 缩小分母，仅记录（分母效应）"
            )
    elif not _same(percentage, current[percentage], frozen[percentage]):
        tighter.append(
            f"{scope}.{percentage}: {current[percentage]} < baseline "
            f"{frozen[percentage]}（可收紧）"
        )

    return Verdict(failures=failures, tighter=tighter, infos=infos)


def cmd_check(args: argparse.Namespace) -> int:
    baseline = load_baseline()
    failures: list[str] = []
    tighter: list[str] = []
    infos: list[str] = []

    for scope in _scope_list(args.scope):
        frozen = baseline["scopes"].get(scope)
        if frozen is None:
            failures.append(f"{scope}: baseline 未登记该范围（先运行 baseline --update）")
            continue
        try:
            current = run_jscpd(scope)
        except DupError as exc:
            _fail(str(exc))
        print(
            f"[duplication] {scope}: clones={current['clones']} "
            f"duplicated_lines={current['duplicated_lines']} "
            f"percentage={current['percentage']:.4f}% sources={current['sources']}"
        )
        verdict = judge(scope, current, frozen)
        failures.extend(verdict.failures)
        tighter.extend(verdict.tighter)
        infos.extend(verdict.infos)

    mode = "全量（--staged 只影响体量/helper 检查）" if args.staged else "全量"
    print(f"[duplication] 检查范围={args.scope} 模式={mode}")
    for item in tighter:
        print(f"[duplication] INFO  {item}")
    for item in infos:
        print(f"[duplication] INFO  {item}")
    if failures:
        for failure in failures:
            print(f"[duplication] FAIL  {failure}", file=sys.stderr)
        return 1
    print("[duplication] OK")
    return 0


def _merge_other_scope(old: dict, scope: str) -> dict[str, dict]:
    merged: dict[str, dict] = {}
    for other_scope, stats in old.get("scopes", {}).items():
        if scope in ("all", other_scope):
            continue
        merged[other_scope] = dict(stats)
    return merged


def _comparable(data: dict) -> dict:
    """基线一致性只比较规则与统计；commit 是生成元数据，不参与门禁。"""
    return {
        "version": data.get("version"),
        "config": data.get("config"),
        "scopes": data.get("scopes"),
    }


def cmd_baseline(args: argparse.Namespace) -> int:
    if args.update and not args.reason.strip():
        _fail("--update 必须同时提供 --reason <原因>（baseline 更新需可审计）")

    old_exists = BASELINE_PATH.exists()
    old = load_baseline() if old_exists else {"version": 1, "scopes": {}}
    merged = _merge_other_scope(old, args.scope)

    for scope in _scope_list(args.scope):
        try:
            current = run_jscpd(scope)
        except DupError as exc:
            _fail(str(exc))
        previous = old.get("scopes", {}).get(scope)
        if previous is not None:
            for metric in GATED_METRICS:
                if _increased(metric, current[metric], previous[metric]):
                    print(
                        f"[duplication] REFUSE  {scope}.{metric}: "
                        f"不得增大（baseline {previous[metric]} -> {current[metric]}）",
                        file=sys.stderr,
                    )
                    return 1
            if _increased(
                EVIDENCE_METRIC, current[EVIDENCE_METRIC], previous[EVIDENCE_METRIC]
            ):
                print(
                    f"[duplication] INFO  {scope}.{EVIDENCE_METRIC}: "
                    f"{previous[EVIDENCE_METRIC]} -> {current[EVIDENCE_METRIC]}，"
                    "clones/duplicated_lines 未上升（分母效应），允许收紧并写入 reason",
                )
        merged[scope] = current

    commit, commit_date = _commit_meta()
    candidate = {
        "version": 1,
        "commit": commit,
        "commit_date": commit_date,
        "config": {
            "backend_config": CONFIG_BY_SCOPE["backend"].relative_to(REPO_ROOT).as_posix(),
            "frontend_config": CONFIG_BY_SCOPE["frontend"].relative_to(REPO_ROOT).as_posix(),
            "min_tokens": MIN_TOKENS,
            "min_lines": MIN_LINES,
        },
        "scopes": merged,
    }
    if args.update:
        candidate["reason"] = args.reason.strip()

    if not args.update:
        if not old_exists:
            _fail("基线不存在；先运行 `ratchet.sh baseline --update --reason <原因>` 生成")
        if _comparable(candidate) != _comparable(old):
            print(
                "[duplication] 基线待更新（只允许收紧）；"
                "运行 `bash scripts/quality/ratchet.sh baseline --update --reason <原因>`",
                file=sys.stderr,
            )
            return 1
        print("[duplication] baseline 一致")
        return 0

    _write_json(candidate)
    print(
        f"[duplication] 已写入 {BASELINE_PATH.relative_to(REPO_ROOT)} "
        f"({', '.join(f'{scope}:{len(stats)} 项' for scope, stats in merged.items())})"
    )
    return 0


def cmd_explain(args: argparse.Namespace) -> int:
    baseline = load_baseline()
    for scope in _scope_list(args.scope):
        stats = baseline["scopes"].get(scope)
        if stats is None:
            print(f"[duplication] {scope}: 基线未登记")
            continue
        print(f"[duplication] {scope}")
        for metric in METRICS:
            print(f"  {metric}: {stats[metric]}")
    print(
        "  配置: "
        + ", ".join(
            f"{scope}={path.relative_to(REPO_ROOT).as_posix()}"
            for scope, path in CONFIG_BY_SCOPE.items()
        )
        + f" (minTokens={MIN_TOKENS}, minLines={MIN_LINES})"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="重复代码 ratchet（G-01-D）")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="检查重复统计 vs baseline")
    check.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    check.add_argument("--staged", action="store_true", help="兼容统一入口；重复检测仍全量")
    check.set_defaults(func=cmd_check)

    baseline = sub.add_parser("baseline", help="校验或更新重复基线")
    baseline.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    baseline.add_argument("--update", action="store_true", help="写入基线（只允许收紧）")
    baseline.add_argument("--reason", default="", help="更新原因（--update 必填）")
    baseline.set_defaults(func=cmd_baseline)

    explain = sub.add_parser("explain", help="打印重复基线统计")
    explain.add_argument("--scope", choices=("backend", "frontend", "all"), default="all")
    explain.set_defaults(func=cmd_explain)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
