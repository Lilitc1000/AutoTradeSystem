#!/usr/bin/env python3
"""文档治理门禁（docs_check）。

只做结构与引用检查，不判断业务语义：
- 必需入口文档存在；旧台账 inventory.md / ir-scan.md 不再出现；
- docs/features/*.md 都列入 README，首批头部指向 current.md / backlog.md；
- feature 文档不得重新出现操作走查清单、里程碑总账、日期化当前态段落；
- backlog.md 活动表不得保留 DONE/CLOSED 行；文档引用的 backlog 章节必须存在。

退出码：0 通过；1 发现问题；2 参数/基础设施错误。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

REQUIRED_FILES = (
    "AGENTS.md",
    "docs/agents/workflow.md",
    "docs/agents/product.md",
    "docs/agents/orchestrator.md",
    "docs/agents/reviewer.md",
    "docs/backlog.md",
    "docs/features/README.md",
    "docs/features/requirements/current.md",
)
RETIRED_FILES = (
    "docs/features/inventory.md",
    "docs/features/ir-scan.md",
)
HISTORICAL_HEADING_PATTERNS = ("操作走查清单", "里程碑总账")
DATED_LINE_RE = re.compile(r"^(?:>\s*)?\*\*?2026-")
BACKLOG_REF_RE = re.compile(r"backlog\.md\s*§(\d+(?:\.\d+)?[A-Za-z]?)")
HEADING_RE = re.compile(r"^#{2,4}\s+(\d+(?:\.\d+)?[A-Za-z]?)\b", re.M)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _strip_markdown_cell(cell: str) -> str:
    return cell.strip().strip("*` ").strip()


def _check_required(root: Path) -> list[str]:
    errors: list[str] = []
    for rel in REQUIRED_FILES:
        if not (root / rel).is_file():
            errors.append(f"缺少必需文档: {rel}")
    for rel in RETIRED_FILES:
        if (root / rel).exists():
            errors.append(f"已退役文档重新出现: {rel}")
    return errors


def _check_feature_docs(root: Path) -> list[str]:
    errors: list[str] = []
    feature_dir = root / "docs/features"
    readme = feature_dir / "README.md"
    if not readme.is_file():
        return ["缺少 docs/features/README.md"]
    index_text = _read(readme)
    for path in sorted(feature_dir.glob("*.md")):
        if path.name == "README.md":
            continue
        rel = path.relative_to(root).as_posix()
        if path.name not in index_text:
            errors.append(f"{rel}: 未列入 docs/features/README.md 索引")
        text = _read(path)
        first = "\n".join(text.splitlines()[:30])
        if "requirements/current.md" not in first or "backlog.md" not in first:
            errors.append(f"{rel}: 顶部未指向 requirements/current.md 与 backlog.md")
        for lineno, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("## ") and any(p in stripped for p in HISTORICAL_HEADING_PATTERNS):
                errors.append(f"{rel}:{lineno}: 禁止历史章节: {stripped}")
            if DATED_LINE_RE.match(stripped):
                errors.append(f"{rel}:{lineno}: 禁止按日期当前态段落: {stripped[:80]}")
    return errors


def _check_backlog_refs(root: Path) -> list[str]:
    errors: list[str] = []
    backlog = root / "docs/backlog.md"
    if not backlog.is_file():
        return errors
    backlog_text = _read(backlog)
    headings = set(HEADING_RE.findall(backlog_text))
    doc_paths = [root / "AGENTS.md", *sorted((root / "docs").rglob("*.md"))]
    for path in doc_paths:
        if not path.is_file():
            continue
        for lineno, line in enumerate(_read(path).splitlines(), 1):
            for ref in BACKLOG_REF_RE.findall(line):
                if ref not in headings and ref.rstrip("A") not in headings:
                    errors.append(f"{path.relative_to(root).as_posix()}:{lineno}: backlog.md §{ref} 不存在")
    return errors


def _check_backlog_active_rows(root: Path) -> list[str]:
    errors: list[str] = []
    backlog = root / "docs/backlog.md"
    if not backlog.is_file():
        return errors
    for lineno, line in enumerate(_read(backlog).splitlines(), 1):
        if not line.lstrip().startswith("|"):
            continue
        cells = [c for c in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        for cell in cells[1:]:
            value = _strip_markdown_cell(cell)
            if re.match(r"^(?:DONE|CLOSED)\b", value):
                errors.append(f"docs/backlog.md:{lineno}: 活动表仍含 DONE/CLOSED 行")
                break
    return errors


def check(root: Path | None = None) -> list[str]:
    target = root or REPO_ROOT
    errors: list[str] = []
    errors.extend(_check_required(target))
    errors.extend(_check_feature_docs(target))
    errors.extend(_check_backlog_refs(target))
    errors.extend(_check_backlog_active_rows(target))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="文档治理门禁")
    parser.add_argument("command", nargs="?", default="check", choices=("check",))
    parser.parse_args(argv)
    try:
        errors = check()
    except OSError as exc:
        print(f"[docs_check] 基础设施错误: {exc}", file=sys.stderr)
        return 2
    if errors:
        for error in errors:
            print(f"[docs_check] {error}", file=sys.stderr)
        return 1
    print("[docs_check] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
