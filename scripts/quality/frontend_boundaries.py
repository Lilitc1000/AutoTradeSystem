#!/usr/bin/env python3
"""G-12 前端 feature 边界 ratchet：feature map + import 图 + baseline。

设计基线：docs/agents/architecture.md §5、docs/agents/frontend.md。

规则（违反任一条即非 0，fail-closed）：
- ``features/A`` 只允许 import 另一个 feature 的公开出口 ``features/B``（index.ts）；
  禁止 import ``features/B/*`` 内部文件。
- feature 不得 import 应用壳 ``views/``。
- 共享层 ``api|lib|components|stores|shared`` 不得 import ``features/``（方向只能是
  feature/views → shared，不能反向）。
- ``router.ts`` 只允许 import feature 公开出口，不得 deep import feature 内部视图。
- 新增 feature/顶层目录/根文件/业务 view 未在 baseline 登记 -> 未归类，失败。
- feature 间出现 baseline 未登记的公开依赖边 -> 新增跨 feature，失败。
- feature 依赖图出现环 -> 失败（基线无环，不登记环）。

baseline 只记录「地图与允许的存量公开边」，不记录违规；``--update`` 必须带原因。
边界：只读源码与 baseline，不修改业务代码；配置/baseline 缺失或损坏一律非 0。
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "frontend" / "src"
BASELINE_PATH = Path(__file__).resolve().parent / "baseline" / "frontend_boundaries.json"

# 应用壳页面白名单：业务视图不得继续落在 views/（G-12 收口）。
SHELL_VIEWS = frozenset(
    {"LoginView.vue", "SetupView.vue", "PasswordView.vue", "NotFoundView.vue"}
)
# 共享层：允许 feature/views 依赖它们，但它们不能反向依赖 feature。
SHARED_LAYERS = {"api", "lib", "components", "stores", "shared"}
# 不参与 import 语义的目录。
SKIP_DIRS = {"node_modules", "__pycache__", "dist"}

_IMPORT_RE = re.compile(
    r"""(?:
        \bfrom\s*["'](?P<from>[^"']+)["']
        | \bimport\s*\(\s*["'](?P<dynamic>[^"']+)["']\s*\)
        | \bimport\s+["'](?P<bare>[^"']+)["']
    )""",
    re.VERBOSE,
)


class ConfigError(RuntimeError):
    """baseline 缺失、损坏或结构不合法。"""


@dataclass(frozen=True)
class ImportEdge:
    """一条源码 import 边。"""

    source: str  # src 下相对路径，posix
    target: str  # src 下相对路径，posix；已去掉扩展名差异（保留原样）
    resolved: str  # 归一化后的目标模块（去 .ts/.vue、去 /index）
    raw: str


@dataclass
class Snapshot:
    """当前前端结构快照。"""

    top_level_dirs: tuple[str, ...]
    root_files: tuple[str, ...]
    features: tuple[str, ...]
    views_shell: tuple[str, ...]
    edges: tuple[ImportEdge, ...]
    feature_edges: tuple[tuple[str, str], ...]
    cycles: tuple[tuple[str, ...], ...]


def _fail(message: str, code: int = 2) -> None:
    print(f"[frontend-boundaries] 失败: {message}", file=sys.stderr)
    raise SystemExit(code)


def _iter_source_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(SRC_ROOT.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix not in (".ts", ".vue"):
            continue
        files.append(path)
    return files


def _rel(path: Path) -> str:
    return path.relative_to(SRC_ROOT).as_posix()


def _normalize_target(source_rel: str, raw: str) -> str | None:
    """把相对 import 归一化为 src 下的 posix 路径；非相对 import 返回 None。"""
    if not raw.startswith("."):
        return None
    base = posixpath.dirname(source_rel)
    joined = posixpath.normpath(posixpath.join(base, raw))
    if joined.startswith("../") or joined == "..":
        return None
    return joined


def _module_key(path: str) -> str:
    """去扩展名与 /index，用于判断 feature 公开出口与稳定比较。"""
    key = path
    for suffix in (".vue", ".ts", ".d.ts"):
        if key.endswith(suffix):
            key = key[: -len(suffix)]
            break
    if key.endswith("/index"):
        key = key[: -len("/index")]
    return key


def _feature_of(module: str) -> str | None:
    parts = module.split("/")
    if len(parts) >= 2 and parts[0] == "features":
        return parts[1]
    return None


def _is_feature_public(module: str) -> bool:
    """``features/X``（module_key 已去 /index）即公开出口。"""
    parts = module.split("/")
    return len(parts) == 2 and parts[0] == "features"


def _read_imports(path: Path) -> list[ImportEdge]:
    text = path.read_text(encoding="utf-8", errors="replace")
    source = _rel(path)
    edges: list[ImportEdge] = []
    for match in _IMPORT_RE.finditer(text):
        raw = match.group("from") or match.group("dynamic") or match.group("bare")
        if not raw:
            continue
        target = _normalize_target(source, raw)
        if target is None:
            continue
        edges.append(
            ImportEdge(
                source=source,
                target=target,
                resolved=_module_key(target),
                raw=raw,
            )
        )
    return edges


def _find_cycles(graph: dict[str, set[str]]) -> list[tuple[str, ...]]:
    """返回 feature 依赖图中的环（每个环统一旋转到字典序最小节点开头，去重）。"""
    cycles: set[tuple[str, ...]] = set()
    visiting: list[str] = []
    visited: set[str] = set()

    def dfs(node: str) -> None:
        if node in visiting:
            start = visiting.index(node)
            cycle = visiting[start:]
            # 旋转到最小节点开头，保证同环只记录一次。
            pivot = min(range(len(cycle)), key=lambda i: cycle[i])
            rotated = tuple(cycle[pivot:] + cycle[:pivot])
            cycles.add(rotated)
            return
        if node in visited:
            return
        visiting.append(node)
        for nxt in sorted(graph.get(node, ())):
            dfs(nxt)
        visiting.pop()
        visited.add(node)

    for node in sorted(graph):
        dfs(node)
    return sorted(cycles)


def scan() -> Snapshot:
    if not SRC_ROOT.is_dir():
        _fail(f"源码目录不存在: {SRC_ROOT}")

    top_dirs = tuple(
        sorted(
            child.name
            for child in SRC_ROOT.iterdir()
            if child.is_dir() and child.name not in SKIP_DIRS
        )
    )
    root_files = tuple(
        sorted(child.name for child in SRC_ROOT.iterdir() if child.is_file())
    )
    features_dir = SRC_ROOT / "features"
    features = tuple(
        sorted(
            child.name
            for child in features_dir.iterdir()
            if child.is_dir() and child.name not in SKIP_DIRS
        )
    ) if features_dir.is_dir() else ()
    views_dir = SRC_ROOT / "views"
    views_shell = tuple(
        sorted(child.name for child in views_dir.iterdir() if child.is_file())
    ) if views_dir.is_dir() else ()

    edges: list[ImportEdge] = []
    for path in _iter_source_files():
        edges.extend(_read_imports(path))

    feature_edges = {
        (src_feature, dst_feature)
        for edge in edges
        if (src_feature := _feature_of(_module_key(edge.source))) is not None
        and (dst_feature := _feature_of(edge.resolved)) is not None
        and src_feature != dst_feature
    }
    graph: dict[str, set[str]] = {name: set() for name in features}
    for src_feature, dst_feature in feature_edges:
        graph.setdefault(src_feature, set()).add(dst_feature)

    return Snapshot(
        top_level_dirs=top_dirs,
        root_files=root_files,
        features=features,
        views_shell=views_shell,
        edges=tuple(edges),
        feature_edges=tuple(sorted(feature_edges)),
        cycles=tuple(_find_cycles(graph)),
    )


def load_baseline() -> dict:
    if not BASELINE_PATH.exists():
        _fail(
            f"baseline 缺失: {BASELINE_PATH.relative_to(REPO_ROOT)}；"
            "运行 `python3 scripts/quality/frontend_boundaries.py baseline --update --reason <原因>`"
        )
    try:
        data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _fail(f"baseline 损坏: {BASELINE_PATH.relative_to(REPO_ROOT)} ({exc})")
    if data.get("version") != 1:
        _fail("baseline version 必须为 1")
    for key in ("top_level_dirs", "root_files", "features", "views_shell", "feature_edges"):
        if not isinstance(data.get(key), (list, tuple)):
            _fail(f"baseline 缺少数组字段: {key}")
    return data


def _check_structure(snapshot: Snapshot, baseline: dict) -> list[str]:
    failures: list[str] = []

    allowed_dirs = set(baseline["top_level_dirs"])
    for name in snapshot.top_level_dirs:
        if name not in allowed_dirs:
            failures.append(f"未归类目录: src/{name}/（先在 feature map 登记并落位）")

    allowed_root = set(baseline["root_files"])
    for name in snapshot.root_files:
        if name not in allowed_root:
            failures.append(f"未归类根文件: src/{name}（应用壳/共享入口需显式登记）")

    allowed_features = set(baseline["features"])
    for name in snapshot.features:
        if name not in allowed_features:
            failures.append(f"未归类 feature: src/features/{name}/（先在 feature map 登记）")

    allowed_views = set(baseline["views_shell"])
    for name in snapshot.views_shell:
        if name not in SHELL_VIEWS:
            failures.append(
                f"未归类业务页面: src/views/{name}（业务视图应迁入 features/<feature>/，"
                "views 只留 Login/Setup/Password/NotFound）"
            )
        elif name not in allowed_views:
            failures.append(
                f"未登记应用壳: src/views/{name}（先在 baseline 登记应用壳页面）"
            )

    allowed_edges = {tuple(edge) for edge in baseline["feature_edges"]}
    for edge in snapshot.feature_edges:
        if edge not in allowed_edges:
            failures.append(
                f"新增跨 feature 依赖: {edge[0]} -> {edge[1]}"
                "（先在 baseline 登记并确认方向合理，或改为经公开出口/下沉 shared）"
            )

    for cycle in snapshot.cycles:
        failures.append("feature 依赖环: " + " -> ".join([*cycle, cycle[0]]))

    return failures


def _check_imports(snapshot: Snapshot, baseline: dict) -> list[str]:
    failures: list[str] = []
    allowed_edges = {tuple(edge) for edge in baseline["feature_edges"]}

    for edge in snapshot.edges:
        source_module = _module_key(edge.source)
        src_feature = _feature_of(source_module)
        dst_feature = _feature_of(edge.resolved)

        # 规则：feature 不得 import views。
        if src_feature is not None and (
            edge.resolved == "views" or edge.resolved.startswith("views/")
        ):
            failures.append(
                f"{edge.source} -> {edge.target}: feature 不得 import views（应用壳反向依赖）"
            )
            continue

        # 规则：共享层不得 import feature。
        source_top = source_module.split("/", 1)[0]
        if source_top in SHARED_LAYERS and dst_feature is not None:
            failures.append(
                f"{edge.source} -> {edge.target}: 共享层 {source_top}/ 不得 import feature "
                f"{dst_feature}（依赖方向只能是 feature/views -> shared）"
            )
            continue

        # 规则：router 只 import feature 公开出口。
        if (
            source_module == "router"
            and dst_feature is not None
            and not _is_feature_public(edge.resolved)
        ):
            failures.append(
                f"{edge.source} -> {edge.target}: router 只能 import feature 公开出口 "
                f"features/{dst_feature}，不得 deep import 内部文件"
            )
            continue

        # 规则：跨 feature 只能经公开出口。
        if src_feature is not None and dst_feature is not None and src_feature != dst_feature:
            if not _is_feature_public(edge.resolved):
                failures.append(
                    f"{edge.source} -> {edge.target}: features/{src_feature} 不得 import "
                    f"features/{dst_feature} 内部文件，只能经 features/{dst_feature} 出口"
                )
                continue
            if (src_feature, dst_feature) not in allowed_edges:
                failures.append(
                    f"{edge.source} -> {edge.target}: 新增跨 feature 依赖边 "
                    f"{src_feature} -> {dst_feature}（未登记）"
                )

    return failures


def cmd_check(args: argparse.Namespace) -> int:
    baseline = load_baseline()
    snapshot = scan()
    failures = _check_structure(snapshot, baseline) + _check_imports(snapshot, baseline)
    print(
        f"[frontend-boundaries] features={len(snapshot.features)} "
        f"views={len(snapshot.views_shell)} imports={len(snapshot.edges)} "
        f"feature_edges={len(snapshot.feature_edges)} cycles={len(snapshot.cycles)}"
    )
    if args.json:
        print(
            json.dumps(
                {
                    "ok": not failures,
                    "failures": failures,
                    "features": list(snapshot.features),
                    "feature_edges": [list(edge) for edge in snapshot.feature_edges],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    if failures:
        for failure in failures:
            print(f"[frontend-boundaries] FAIL  {failure}", file=sys.stderr)
        return 1
    print("[frontend-boundaries] OK")
    return 0


def _snapshot_payload(snapshot: Snapshot) -> dict:
    return {
        "version": 1,
        "top_level_dirs": list(snapshot.top_level_dirs),
        "root_files": list(snapshot.root_files),
        "features": list(snapshot.features),
        "views_shell": list(snapshot.views_shell),
        "feature_edges": [list(edge) for edge in snapshot.feature_edges],
    }


def cmd_baseline(args: argparse.Namespace) -> int:
    if not args.update:
        baseline = load_baseline()
        snapshot = scan()
        expected = _snapshot_payload(snapshot)
        # updated_reason 只是审计字段，不参与一致性比较。
        comparable = {key: baseline.get(key) for key in expected}
        if comparable != expected:
            _fail("baseline 与当前结构不一致；确认后用 --update --reason 更新")
        print("[frontend-boundaries] baseline 与当前结构一致")
        return 0

    if not args.reason or not args.reason.strip():
        _fail("--update 必须同时提供 --reason <原因>")
    snapshot = scan()
    # --update 用于登记「迁移后的新 feature/新公开边」，但拒绝把尚未消除的
    # deep import 违规写进基线（未归类项通过登记显式落位，环无基线豁免）。
    candidate = _snapshot_payload(snapshot)
    failures = _check_structure(snapshot, candidate) + _check_imports(snapshot, candidate)
    if failures:
        for failure in failures:
            print(f"[frontend-boundaries] FAIL  {failure}", file=sys.stderr)
        _fail("存在结构性违规，拒绝写入 baseline（不得用 baseline 绕过检查）")

    payload = _snapshot_payload(snapshot)
    payload["updated_reason"] = args.reason.strip()
    BASELINE_PATH.parent.mkdir(parents=True, exist_ok=True)
    BASELINE_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(
        f"[frontend-boundaries] baseline 已更新: "
        f"{BASELINE_PATH.relative_to(REPO_ROOT)}（{args.reason.strip()}）"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="前端 feature 边界 ratchet")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="检查 feature 边界与未归类/新增边/环")
    check.add_argument("--json", action="store_true", help="输出 JSON（CI/证据）")
    base = sub.add_parser("baseline", help="校验或更新 feature map 基线")
    base.add_argument("--update", action="store_true", help="更新 baseline（需 --reason）")
    base.add_argument("--reason", default="", help="更新原因")
    args = parser.parse_args(argv)
    if args.command == "check":
        return cmd_check(args)
    return cmd_baseline(args)


if __name__ == "__main__":
    raise SystemExit(main())
