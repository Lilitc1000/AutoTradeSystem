#!/usr/bin/env python3
"""G-08-A 模块边界 ratchet：文件 -> 逻辑域映射 + AST import 图 + baseline。

设计基线：docs/agents/_g08-module-boundary-design.md §3.2 / §5.2 / §8 / §9。
- 只扫描 ``trading/application/**/*.py`` 之间的 import；domain/infrastructure/router/
  processes 的层方向仍由 ``backend/.importlinter`` 管。
- 新增跨域内部 import、新增向上边、baseline stale、未映射文件、新增模块环一律非 0。
- kernel 契约（Bar/Tick/OrderCommand/端口）G-08-B0 已下沉 ``common/``，不再位于
  application 扫描范围；kernel 层保留在 target_layers 尾部用于层序校验，public 为空。
- baseline 只减不增：``--update`` 会拒绝新增逻辑域方向、边数上升或环数上升。

边界：只读源码与 baseline，不修改业务代码。配置/baseline 缺失或损坏一律非 0（fail-closed）。
"""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
import sys
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = REPO_ROOT / "backend" / ".module-boundaries.toml"
PACKAGE = "futures_trading.trading.application"
SKIP_DIRS = {"__pycache__"}


class ConfigError(RuntimeError):
    """配置缺失、损坏或映射不完整。"""


class BaselineError(RuntimeError):
    """baseline 缺失、损坏或违反只减不增。"""


@dataclass
class Config:
    """checker 配置（backend/.module-boundaries.toml）。"""

    path: Path
    root: Path
    app_root: str
    baseline_path: Path
    kernel_domain: str
    layers: tuple[str, ...]
    domains: dict[str, tuple[str, ...]]
    file_domain: dict[str, str]
    public_files: frozenset[str]
    public_domain: dict[str, str]


@dataclass(frozen=True)
class EdgeInfo:
    """application 内部一条文件级 import 边。"""

    src: str
    dst: str
    src_domain: str
    dst_domain: str
    upward: bool
    top: bool
    nested: bool


@dataclass
class Snapshot:
    """当前源码的映射与 import 图快照。"""

    modules: tuple[str, ...]
    file_domain: dict[str, str]
    edges: dict[tuple[str, str], EdgeInfo]
    cycles: tuple[tuple[str, ...], ...]
    unresolved: tuple[tuple[str, str], ...]
    unmapped: tuple[str, ...]
    domain_counts: dict[str, int]


@dataclass
class Baseline:
    """冻结的跨域业务边与模块环。"""

    edges: dict[tuple[str, str], dict[str, object]] = field(default_factory=dict)
    cycles: frozenset[frozenset[str]] = frozenset()


def _norm_rel(value: str) -> str:
    """把 TOML/JSON 中的相对路径规范为 posix 相对路径。"""
    rel = value.replace("\\", "/").strip()
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.strip("/")
    if not rel or rel.startswith("/") or any(part == ".." for part in rel.split("/")):
        raise ConfigError(f"非法相对路径: {value!r}")
    return rel


def _module_name(rel: str) -> str:
    """相对 backend/src/futures_trading 的路径 -> Python 模块名。"""
    parts = rel.removesuffix(".py").split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(["futures_trading", *parts])


def _resolve_base(node: ast.ImportFrom, module_name: str) -> str | None:
    """计算 ``from ... import`` 的绝对基础模块名。"""
    if not node.level:
        return node.module or ""
    package = module_name.rsplit(".", 1)[0]
    parts = package.split(".")
    drop = node.level - 1
    if drop > len(parts):
        return None
    base = ".".join(parts[: len(parts) - drop])
    if node.module:
        base = f"{base}.{node.module}" if base else node.module
    return base


class _ImportCollector(ast.NodeVisitor):
    """收集 import 节点，并标记是否位于函数/类体内（nested）。"""

    def __init__(self) -> None:
        self.scope = 0
        self.nodes: list[tuple[ast.Import | ast.ImportFrom, bool]] = []

    def _visit_scoped(self, node: ast.AST) -> None:
        self.scope += 1
        self.generic_visit(node)
        self.scope -= 1

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scoped(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scoped(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scoped(node)

    def visit_Import(self, node: ast.Import) -> None:
        self.nodes.append((node, self.scope > 0))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.nodes.append((node, self.scope > 0))


def _resolve_import(
    node: ast.Import | ast.ImportFrom,
    module_name: str,
    module_to_rel: dict[str, str],
) -> tuple[set[str], list[str]]:
    """把一条 import 解析为 application 内部目标文件集合；无法解析的记入 unresolved。"""
    targets: set[str] = set()
    unresolved: list[str] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            name = alias.name
            if name == PACKAGE or not name.startswith(f"{PACKAGE}."):
                continue
            rel = module_to_rel.get(name)
            if rel is None:
                unresolved.append(name)
            else:
                targets.add(rel)
        return targets, unresolved

    base = _resolve_base(node, module_name)
    if base is None:
        unresolved.append(ast.unparse(node))
        return targets, unresolved
    if base == PACKAGE:
        for alias in node.names:
            if alias.name == "*":
                unresolved.append(ast.unparse(node))
                continue
            rel = module_to_rel.get(f"{PACKAGE}.{alias.name}")
            if rel is not None:
                targets.add(rel)
        return targets, unresolved
    if not base.startswith(f"{PACKAGE}."):
        # domain/infrastructure/common 等非 application 目标不在本 checker 范围。
        return targets, unresolved
    if base not in module_to_rel:
        unresolved.append(base)
        return targets, unresolved

    rel = module_to_rel[base]
    if not rel.endswith("__init__.py"):
        targets.add(rel)
        return targets, unresolved

    # from <package> import name：name 是子模块则指向子模块，否则指向包根公开符号。
    for alias in node.names:
        if alias.name == "*":
            unresolved.append(ast.unparse(node))
            continue
        child = module_to_rel.get(f"{base}.{alias.name}")
        targets.add(child if child is not None else rel)
    return targets, unresolved


def _expand_domain_path(root: Path, value: str) -> Path:
    """把域配置里的路径规范为文件路径（目录按包根 __init__.py 处理）。"""
    rel = _norm_rel(value)
    path = root / rel
    if path.is_dir():
        path = path / "__init__.py"
    if not path.is_file():
        raise ConfigError(f"域映射文件不存在（stale mapping）: {rel}")
    return path


def _load_public(
    raw: object,
    root: Path,
    app_root: str,
    domains: dict[str, tuple[str, ...]],
    file_domain: dict[str, str],
) -> tuple[frozenset[str], dict[str, str]]:
    if not isinstance(raw, dict):
        raise ConfigError("[public] 必须是表（域 -> 文件/目录列表）")
    public_files: set[str] = set()
    public_domain: dict[str, str] = {}
    for domain, entries in raw.items():
        if domain not in domains:
            raise ConfigError(f"[public.{domain}] 不是已登记的逻辑域")
        if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
            raise ConfigError(f"[public.{domain}] 必须是字符串数组")
        for entry in entries:
            path = _expand_domain_path(root, entry)
            rel = path.relative_to(root).as_posix()
            mapped = file_domain.get(rel)
            if mapped is None:
                parts = rel.split("/")
                if rel.endswith("/__init__.py") and len(parts) >= 4:
                    mapped = parts[2] if parts[:2] == app_root.split("/") else None
            if mapped != domain:
                raise ConfigError(f"[public.{domain}] 文件 {rel} 实际归属域 {mapped!r}，与 public 域名不一致")
            public_files.add(rel)
            public_domain[rel] = domain
    return frozenset(public_files), public_domain


def load_config(path: Path) -> Config:
    """读取并校验配置；任何缺失/损坏/重复映射都 fail-closed。"""
    path = path.resolve()
    if not path.is_file():
        raise ConfigError(f"配置缺失: {path}（禁止空配置放行）")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"TOML 损坏: {path}: {exc}") from exc

    meta = data.get("meta")
    if not isinstance(meta, dict):
        raise ConfigError("缺少 [meta]")
    root_raw = meta.get("root")
    app_root_raw = meta.get("application_root")
    baseline_raw = meta.get("baseline")
    layers_raw = meta.get("target_layers")
    kernel_domain = meta.get("kernel_domain", "kernel")
    if not isinstance(root_raw, str) or not isinstance(app_root_raw, str) or not isinstance(baseline_raw, str):
        raise ConfigError("[meta] 必须包含 root / application_root / baseline 字符串")
    if not isinstance(layers_raw, list) or not layers_raw or not all(isinstance(item, str) for item in layers_raw):
        raise ConfigError("[meta.target_layers] 必须是非空字符串数组")
    if not isinstance(kernel_domain, str):
        raise ConfigError("[meta.kernel_domain] 必须是字符串")

    root = Path(root_raw)
    if not root.is_absolute():
        root = REPO_ROOT / root
    root = root.resolve()
    if not root.is_dir():
        raise ConfigError(f"[meta.root] 不存在: {root}")
    app_root = _norm_rel(app_root_raw)
    if not (root / app_root).is_dir():
        raise ConfigError(f"[meta.application_root] 不存在: {app_root}")
    baseline_path = Path(baseline_raw)
    if not baseline_path.is_absolute():
        baseline_path = REPO_ROOT / baseline_path
    baseline_path = baseline_path.resolve()

    domains_raw = data.get("domains")
    if not isinstance(domains_raw, dict) or not domains_raw:
        raise ConfigError("缺少 [domains.*] 映射")
    domains: dict[str, tuple[str, ...]] = {}
    file_domain: dict[str, str] = {}
    for domain, body in domains_raw.items():
        if not isinstance(body, dict):
            raise ConfigError(f"[domains.{domain}] 必须是表")
        files = body.get("files")
        if not isinstance(files, list) or not all(isinstance(item, str) for item in files):
            raise ConfigError(f"[domains.{domain}].files 必须是字符串数组")
        if not files and domain != kernel_domain:
            raise ConfigError(f"[domains.{domain}].files 必须是非空字符串数组")
        mapped: list[str] = []
        for entry in files:
            path_obj = _expand_domain_path(root, entry)
            rel = path_obj.relative_to(root).as_posix()
            if not rel.startswith(f"{app_root}/"):
                raise ConfigError(f"[domains.{domain}] 文件不在 {app_root} 下: {rel}")
            if rel.endswith("__init__.py"):
                raise ConfigError(f"[domains.{domain}] 不得映射包根 __init__.py: {rel}")
            previous = file_domain.get(rel)
            if previous is not None:
                raise ConfigError(f"文件重复映射: {rel} 同时属于 {previous} 与 {domain}")
            file_domain[rel] = domain
            mapped.append(rel)
        domains[domain] = tuple(sorted(mapped))

    layers = tuple(layers_raw)
    if len(set(layers)) != len(layers):
        raise ConfigError("[meta.target_layers] 存在重复层")
    missing_layers = set(domains) - set(layers)
    extra_layers = set(layers) - set(domains)
    if missing_layers:
        raise ConfigError(f"域未出现在 target_layers: {sorted(missing_layers)}")
    if extra_layers:
        raise ConfigError(f"target_layers 含未登记域: {sorted(extra_layers)}")
    if kernel_domain not in domains:
        raise ConfigError(f"kernel_domain={kernel_domain!r} 不在 [domains.*]")
    if layers[-1] != kernel_domain:
        raise ConfigError("kernel_domain 必须是 target_layers 最后一层（kernel 最低层）")

    public_files, public_domain = _load_public(
        data.get("public", {}), root, app_root, domains, file_domain
    )
    return Config(
        path=path,
        root=root,
        app_root=app_root,
        baseline_path=baseline_path,
        kernel_domain=kernel_domain,
        layers=layers,
        domains=domains,
        file_domain=file_domain,
        public_files=public_files,
        public_domain=public_domain,
    )


def _target_domain(cfg: Config, rel: str) -> str | None:
    """目标文件归属域：显式映射优先，包根按域目录兜底。"""
    mapped = cfg.file_domain.get(rel)
    if mapped is not None:
        return mapped
    mapped = cfg.public_domain.get(rel)
    if mapped is not None:
        return mapped
    parts = rel.split("/")
    if len(parts) >= 4 and "/".join(parts[:2]) == cfg.app_root and rel.endswith("/__init__.py"):
        candidate = parts[2]
        if candidate in cfg.domains:
            return candidate
    return None


def _find_cycles(edges: dict[tuple[str, str], EdgeInfo], modules: set[str]) -> tuple[tuple[str, ...], ...]:
    """Tarjan SCC；返回成员 >1 的模块环（每个环内路径排序）。"""
    adjacency: dict[str, set[str]] = {node: set() for node in modules}
    for src, dst in edges:
        adjacency.setdefault(src, set()).add(dst)
        adjacency.setdefault(dst, set())
    sys.setrecursionlimit(max(10_000, len(adjacency) * 4))
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    result: list[tuple[str, ...]] = []
    counter = 0

    def strongconnect(node: str) -> None:
        nonlocal counter
        index[node] = low[node] = counter
        counter += 1
        stack.append(node)
        on_stack.add(node)
        for nxt in sorted(adjacency[node]):
            if nxt not in index:
                strongconnect(nxt)
                low[node] = min(low[node], low[nxt])
            elif nxt in on_stack:
                low[node] = min(low[node], index[nxt])
        if low[node] == index[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1:
                result.append(tuple(sorted(component)))

    for node in sorted(adjacency):
        if node not in index:
            strongconnect(node)
    return tuple(sorted(result))


def build_snapshot(cfg: Config) -> Snapshot:
    """AST 解析 application，构造映射、跨域边、模块环与未解析清单。"""
    app_dir = cfg.root / cfg.app_root
    all_files = sorted(
        path.relative_to(cfg.root).as_posix()
        for path in app_dir.rglob("*.py")
        if not (SKIP_DIRS & set(path.parts))
    )
    module_to_rel = {_module_name(rel): rel for rel in all_files}
    sources = tuple(rel for rel in all_files if not rel.endswith("__init__.py"))
    unmapped = tuple(rel for rel in sources if rel not in cfg.file_domain)
    rank = {domain: position for position, domain in enumerate(cfg.layers)}
    edges: dict[tuple[str, str], EdgeInfo] = {}
    unresolved: list[tuple[str, str]] = []
    app_package_init = f"{cfg.app_root}/__init__.py"

    for rel in sources:
        src_domain = cfg.file_domain.get(rel)
        if src_domain is None:
            continue
        try:
            tree = ast.parse((cfg.root / rel).read_text(encoding="utf-8"), filename=rel)
        except SyntaxError as exc:
            raise ConfigError(f"源码解析失败: {rel}: {exc}") from exc
        collector = _ImportCollector()
        collector.visit(tree)
        module_name = _module_name(rel)
        for node, nested in collector.nodes:
            targets, misses = _resolve_import(node, module_name, module_to_rel)
            unresolved.extend((rel, miss) for miss in misses)
            for dst in sorted(targets):
                if dst in (app_package_init, rel):
                    continue
                dst_domain = _target_domain(cfg, dst)
                if dst_domain is None:
                    unresolved.append((rel, f"目标未映射域: {dst}"))
                    continue
                key = (rel, dst)
                previous = edges.get(key)
                edges[key] = EdgeInfo(
                    src=rel,
                    dst=dst,
                    src_domain=src_domain,
                    dst_domain=dst_domain,
                    upward=rank[dst_domain] < rank[src_domain],
                    top=(previous.top if previous else False) or not nested,
                    nested=(previous.nested if previous else False) or nested,
                )

    cycles = _find_cycles(edges, set(sources))
    counts = Counter(cfg.file_domain[rel] for rel in sources if rel in cfg.file_domain)
    return Snapshot(
        modules=sources,
        file_domain=dict(cfg.file_domain),
        edges=edges,
        cycles=cycles,
        unresolved=tuple(sorted(set(unresolved))),
        unmapped=unmapped,
        domain_counts=dict(sorted(counts.items())),
    )


def _edge_allowed(cfg: Config, info: EdgeInfo) -> bool:
    return info.dst_domain == cfg.kernel_domain or info.dst in cfg.public_files


def _git_commit() -> str:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _baseline_edge_record(info: EdgeInfo) -> dict[str, object]:
    return {
        "src": info.src,
        "dst": info.dst,
        "src_domain": info.src_domain,
        "dst_domain": info.dst_domain,
        "upward": info.upward,
    }


def build_baseline_payload(cfg: Config, snap: Snapshot) -> dict[str, object]:
    """只冻结必须冻结的跨域业务边（不含同域、kernel、public）。"""
    edges = [
        _baseline_edge_record(info)
        for _, info in sorted(snap.edges.items())
        if info.src_domain != info.dst_domain
        and (info.upward or not _edge_allowed(cfg, info))
    ]
    cycles = [list(cycle) for cycle in snap.cycles]
    return {
        "version": 1,
        "commit": _git_commit(),
        "config": cfg.path.relative_to(REPO_ROOT).as_posix()
        if cfg.path.is_relative_to(REPO_ROOT)
        else cfg.path.as_posix(),
        "cross_domain_edges": edges,
        "module_cycles": cycles,
        "notes": (
            "G-08-A 冻结存量：kernel 边不冻结；A 阶段业务边全部冻结；"
            "域成包后包根 public 边不冻结；只减不增，stale 即失败。"
        ),
    }


def _canonical_baseline(payload: dict[str, object]) -> str:
    body = {key: value for key, value in payload.items() if key != "commit"}
    return json.dumps(body, ensure_ascii=False, sort_keys=True, indent=2)


def write_baseline(cfg: Config, payload: dict[str, object]) -> None:
    cfg.baseline_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.baseline_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def load_baseline(path: Path) -> Baseline:
    """读取 baseline；缺失/损坏/重复条目一律 fail-closed。"""
    if not path.is_file():
        raise BaselineError(f"baseline 缺失: {path}；先运行 module_boundaries.py baseline 生成")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BaselineError(f"baseline JSON 损坏: {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != 1:
        raise BaselineError("baseline version 必须为 1")
    edges_raw = data.get("cross_domain_edges")
    cycles_raw = data.get("module_cycles")
    if not isinstance(edges_raw, list) or not isinstance(cycles_raw, list):
        raise BaselineError("baseline 必须包含 cross_domain_edges / module_cycles 数组")
    edges: dict[tuple[str, str], dict[str, object]] = {}
    for raw in edges_raw:
        if not isinstance(raw, dict):
            raise BaselineError("baseline cross_domain_edges 条目必须是对象")
        fields = ("src", "dst", "src_domain", "dst_domain")
        if not all(isinstance(raw.get(name), str) for name in fields):
            raise BaselineError(f"baseline 边缺少字段: {raw!r}")
        src = _norm_rel(raw["src"])  # type: ignore[arg-type]  # baseline 边元素为 dict[str, object]，src/dst 值非静态 str
        dst = _norm_rel(raw["dst"])  # type: ignore[arg-type]  # baseline 边元素为 dict[str, object]，src/dst 值非静态 str
        upward = raw.get("upward", False)
        if not isinstance(upward, bool):
            raise BaselineError(f"baseline 边 upward 必须是布尔值: {raw!r}")
        key = (src, dst)
        if key in edges:
            raise BaselineError(f"baseline 边重复: {src} -> {dst}")
        edges[key] = {
            "src": src,
            "dst": dst,
            "src_domain": raw["src_domain"],
            "dst_domain": raw["dst_domain"],
            "upward": upward,
        }
    cycles: set[frozenset[str]] = set()
    for raw_cycle in cycles_raw:
        if not isinstance(raw_cycle, list) or not raw_cycle or not all(
            isinstance(item, str) for item in raw_cycle
        ):
            raise BaselineError(f"baseline 环格式错误: {raw_cycle!r}")
        member = frozenset(_norm_rel(item) for item in raw_cycle)
        if len(member) < 2:
            raise BaselineError(f"baseline 环至少需要 2 个模块: {raw_cycle!r}")
        if member in cycles:
            raise BaselineError(f"baseline 环重复: {raw_cycle!r}")
        cycles.add(member)
    return Baseline(edges=edges, cycles=frozenset(cycles))


def _summary(cfg: Config, snap: Snapshot, base: Baseline | None) -> dict[str, object]:
    business = [
        info
        for info in snap.edges.values()
        if info.src_domain != info.dst_domain
        and (info.upward or not _edge_allowed(cfg, info))
    ]
    return {
        "modules": len(snap.modules),
        "domain_counts": snap.domain_counts,
        "business_edges": len(business),
        "upward_edges": sum(1 for info in snap.edges.values() if info.upward),
        "kernel_edges": sum(
            1
            for info in snap.edges.values()
            if info.dst_domain == cfg.kernel_domain and info.src_domain != cfg.kernel_domain
        ),
        "public_edges": sum(
            1
            for info in snap.edges.values()
            if info.dst in cfg.public_files and info.dst_domain != cfg.kernel_domain
        ),
        "module_cycles": len(snap.cycles),
        "baseline_edges": len(base.edges) if base else 0,
        "baseline_cycles": len(base.cycles) if base else 0,
        "unmapped": len(snap.unmapped),
        "unresolved": len(snap.unresolved),
    }


def _print_summary(summary: dict[str, object]) -> None:
    print(
        "[module-boundaries] 模块: "
        f"{summary['modules']} {summary['domain_counts']}"
    )
    print(
        "[module-boundaries] 业务跨域边: "
        f"{summary['business_edges']}（其中向上 {summary['upward_edges']}）；"
        f"application→kernel 允许边: {summary['kernel_edges']}；"
        f"public 允许边: {summary['public_edges']}"
    )
    print(
        "[module-boundaries] 模块环: "
        f"{summary['module_cycles']}；baseline: "
        f"{summary['baseline_edges']} 条业务边 / {summary['baseline_cycles']} 个环"
    )
    if summary["unmapped"] or summary["unresolved"]:
        print(
            "[module-boundaries] 未映射: "
            f"{summary['unmapped']}；未解析 import: {summary['unresolved']}"
        )


def _violation(code: str, message: str, **extra: object) -> dict[str, object]:
    return {"code": code, "message": message, **extra}


def check(cfg: Config) -> tuple[dict[str, object], list[dict[str, object]]]:
    """执行全量检查；返回 (summary, violations)。"""
    snap = build_snapshot(cfg)
    base = load_baseline(cfg.baseline_path)
    violations: list[dict[str, object]] = []

    for rel in snap.unmapped:
        violations.append(
            _violation(
                "UNMAPPED_FILE",
                f"application 文件未映射到任何逻辑域: {rel}",
                src=rel,
                suggestion="在 backend/.module-boundaries.toml 显式登记域；不得按前缀猜测",
            )
        )
    for src, detail in snap.unresolved:
        violations.append(
            _violation(
                "UNRESOLVED_IMPORT",
                f"无法解析 application 内部 import: {src} -> {detail}",
                src=src,
                suggestion="检查 import 路径；禁止用字符串/动态 import 绕过边界",
            )
        )

    for rel in snap.modules:
        domain = cfg.file_domain.get(rel)
        if domain is None:
            continue
        if Path(rel).parent.as_posix() != cfg.app_root:
            continue
        domain_dir = cfg.root / cfg.app_root / domain
        if domain_dir.is_dir() and (domain_dir / "__init__.py").is_file():
            violations.append(
                _violation(
                    "FLAT_FILE_IN_EXTRACTED_DOMAIN",
                    f"域 {domain} 已成包，禁止在平铺 application 根新增文件: {rel}",
                    src=rel,
                    suggestion=f"移动到 {cfg.app_root}/{domain}/ 并更新映射/import/baseline",
                )
            )

    actual_cycles = {frozenset(cycle) for cycle in snap.cycles}
    for key, info in sorted(snap.edges.items()):
        in_baseline = key in base.edges
        allowed = _edge_allowed(cfg, info)
        if info.src_domain == info.dst_domain:
            if in_baseline:
                violations.append(
                    _violation(
                        "BASELINE_REDUNDANT",
                        f"同域边不应冻结: {info.src} -> {info.dst}",
                        src=info.src,
                        dst=info.dst,
                        suggestion="从 baseline 删除该条（同域允许）",
                    )
                )
            continue
        if info.upward:
            if not in_baseline:
                violations.append(
                    _violation(
                        "NEW_UPWARD",
                        f"新增向上边: {info.src_domain} -> {info.dst_domain} "
                        f"({info.src} -> {info.dst})",
                        src=info.src,
                        dst=info.dst,
                        src_domain=info.src_domain,
                        dst_domain=info.dst_domain,
                        upward=True,
                        public=allowed,
                        suggestion="低层不得依赖高层；改用 kernel 端口/公开接口或调整设计",
                    )
                )
                if not allowed:
                    violations.append(
                        _violation(
                            "NEW_CROSS_DOMAIN",
                            f"新增跨域内部 import: {info.src_domain} -> {info.dst_domain} "
                            f"({info.src} -> {info.dst})",
                            src=info.src,
                            dst=info.dst,
                            src_domain=info.src_domain,
                            dst_domain=info.dst_domain,
                            upward=True,
                            public=False,
                            suggestion="跨域只能经目标域公开接口；先收紧设计再登记",
                        )
                    )
            else:
                frozen = base.edges[key]
                if frozen["src_domain"] != info.src_domain or frozen["dst_domain"] != info.dst_domain:
                    violations.append(
                        _violation(
                            "BASELINE_DOMAIN_MISMATCH",
                            f"baseline 域与当前映射不一致: {info.src} -> {info.dst}",
                            src=info.src,
                            dst=info.dst,
                            suggestion="路径搬迁必须同批重写 baseline，且逻辑边不变",
                        )
                    )
                if frozen["upward"] is not True:
                    violations.append(
                        _violation(
                            "BASELINE_UPWARD_MISMATCH",
                            f"baseline 未标记向上边: {info.src} -> {info.dst}",
                            src=info.src,
                            dst=info.dst,
                            suggestion="同批重写 baseline 的 upward 字段",
                        )
                    )
            continue
        if allowed:
            if in_baseline:
                violations.append(
                    _violation(
                        "BASELINE_REDUNDANT",
                        f"目标已允许（kernel/public），baseline 不应冻结: {info.src} -> {info.dst}",
                        src=info.src,
                        dst=info.dst,
                        suggestion="从 baseline 删除该条（kernel/public 允许）",
                    )
                )
            continue
        if not in_baseline:
            violations.append(
                _violation(
                    "NEW_CROSS_DOMAIN",
                    f"新增跨域内部 import: {info.src_domain} -> {info.dst_domain} "
                    f"({info.src} -> {info.dst})",
                    src=info.src,
                    dst=info.dst,
                    src_domain=info.src_domain,
                    dst_domain=info.dst_domain,
                    upward=False,
                    public=False,
                    suggestion="跨域只能经目标域公开接口；先收紧设计再登记",
                )
            )
            continue
        frozen = base.edges[key]
        if frozen["src_domain"] != info.src_domain or frozen["dst_domain"] != info.dst_domain:
            violations.append(
                _violation(
                    "BASELINE_DOMAIN_MISMATCH",
                    f"baseline 域与当前映射不一致: {info.src} -> {info.dst}",
                    src=info.src,
                    dst=info.dst,
                    suggestion="路径搬迁必须同批重写 baseline，且逻辑边不变",
                )
            )
        if frozen["upward"] is not False:
            violations.append(
                _violation(
                    "BASELINE_UPWARD_MISMATCH",
                    f"baseline 将向下边标记为向上: {info.src} -> {info.dst}",
                    src=info.src,
                    dst=info.dst,
                    suggestion="同批重写 baseline 的 upward 字段",
                )
            )

    for key in sorted(base.edges):
        if key not in snap.edges:
            src, dst = key
            violations.append(
                _violation(
                    "STALE_BASELINE",
                    f"baseline 边已不存在（stale）: {src} -> {dst}",
                    src=src,
                    dst=dst,
                    suggestion="收紧 baseline（只减不增），删除 stale 条目",
                )
            )

    for cycle in sorted(actual_cycles - base.cycles, key=lambda item: tuple(sorted(item))):
        members = sorted(cycle)
        violations.append(
            _violation(
                "NEW_MODULE_CYCLE",
                f"新增模块级 import 环: {' -> '.join(members)}",
                modules=members,
                suggestion="拆环或调整依赖；存量环只允许在 baseline 中冻结",
            )
        )
    for cycle in sorted(base.cycles - actual_cycles, key=lambda item: tuple(sorted(item))):
        members = sorted(cycle)
        violations.append(
            _violation(
                "STALE_MODULE_CYCLE",
                f"baseline 模块环已不存在（stale）: {' -> '.join(members)}",
                modules=members,
                suggestion="收紧 baseline，删除 stale 环",
            )
        )

    violations.sort(key=lambda item: (str(item["code"]), str(item.get("src", "")), str(item.get("dst", ""))))
    return _summary(cfg, snap, base), violations


def _validate_baseline_update(old: Baseline, payload: dict[str, object]) -> None:
    """baseline --update 只允许减少或同域对路径重写，禁止新增逻辑方向/环。"""
    new_edges_raw = payload["cross_domain_edges"]
    new_cycles_raw = payload["module_cycles"]
    assert isinstance(new_edges_raw, list)
    assert isinstance(new_cycles_raw, list)
    if len(new_edges_raw) > len(old.edges):
        raise BaselineError(f"baseline 只减不增：业务边 {len(old.edges)} -> {len(new_edges_raw)}")
    old_pairs = Counter(
        (str(edge["src_domain"]), str(edge["dst_domain"])) for edge in old.edges.values()
    )
    new_pairs: Counter[tuple[str, str]] = Counter()
    for edge in new_edges_raw:
        assert isinstance(edge, dict)
        new_pairs[(str(edge["src_domain"]), str(edge["dst_domain"]))] += 1
    for pair, count in sorted(new_pairs.items()):
        if count > old_pairs.get(pair, 0):
            raise BaselineError(
                f"baseline 只减不增：域方向 {pair[0]} -> {pair[1]} 由 "
                f"{old_pairs.get(pair, 0)} 增至 {count}"
            )
    if len(new_cycles_raw) > len(old.cycles):
        raise BaselineError(f"baseline 只减不增：模块环 {len(old.cycles)} -> {len(new_cycles_raw)}")


def _cmd_check(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))
    summary, violations = check(cfg)
    if args.json:
        print(
            json.dumps(
                {"ok": not violations, "summary": summary, "violations": violations},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        _print_summary(summary)
        if violations:
            print(f"[module-boundaries] 检查未通过: {len(violations)} 项")
            for item in violations:
                details = [
                    f"{key}={item[key]}"
                    for key in ("src_domain", "dst_domain", "upward", "public")
                    if key in item
                ]
                suffix = f"；{', '.join(details)}" if details else ""
                print(
                    f"  [{item['code']}] {item['message']}{suffix}"
                    + (f"；建议: {item['suggestion']}" if "suggestion" in item else "")
                )
        else:
            print("[module-boundaries] 检查通过")
    return 1 if violations else 0


def _cmd_baseline(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))
    snap = build_snapshot(cfg)
    if snap.unmapped or snap.unresolved:
        _print_summary(_summary(cfg, snap, None))
        raise BaselineError("存在未映射文件或未解析 import，拒绝生成 baseline")
    payload = build_baseline_payload(cfg, snap)
    if cfg.baseline_path.is_file():
        try:
            old_data = json.loads(cfg.baseline_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise BaselineError(f"现有 baseline 损坏: {cfg.baseline_path}: {exc}") from exc
        if not isinstance(old_data, dict):
            raise BaselineError("现有 baseline 不是 JSON 对象")
        old_canonical = _canonical_baseline(old_data)
        new_canonical = _canonical_baseline(payload)
        if old_canonical == new_canonical:
            print(f"[module-boundaries] baseline 已是最新（幂等）: {cfg.baseline_path}")
            return 0
        if not args.update:
            raise BaselineError(
                "baseline 与当前树不一致；确认只减不增后使用 "
                "baseline --update --reason <原因>（禁止直接覆盖）"
            )
        if not args.reason:
            raise BaselineError("baseline --update 必须提供 --reason")
        old = load_baseline(cfg.baseline_path)
        _validate_baseline_update(old, payload)
        print(f"[module-boundaries] baseline 收紧: {cfg.baseline_path}（原因: {args.reason}）")
    else:
        print(f"[module-boundaries] 生成 baseline: {cfg.baseline_path}")
    write_baseline(cfg, payload)
    base = load_baseline(cfg.baseline_path)
    _print_summary(_summary(cfg, snap, base))
    print("[module-boundaries] baseline 已写入")
    return 0


def _edge_status(cfg: Config, base: Baseline | None, info: EdgeInfo) -> str:
    key = (info.src, info.dst)
    in_baseline = base is not None and key in base.edges
    if info.src_domain == info.dst_domain:
        return "same-domain"
    if info.upward:
        return "frozen-upward" if in_baseline else "new-upward"
    if _edge_allowed(cfg, info):
        return "allowed"
    return "frozen" if in_baseline else "new"


def _print_edge(cfg: Config, base: Baseline | None, info: EdgeInfo) -> None:
    kind = "top" if info.top and not info.nested else ("nested" if info.nested and not info.top else "top+nested")
    print(
        f"  {info.src} -> {info.dst} "
        f"[{info.src_domain}->{info.dst_domain}; {kind}; "
        f"{'upward' if info.upward else 'downward'}; {_edge_status(cfg, base, info)}]"
    )


def _resolve_module_token(cfg: Config, snap: Snapshot, token: str) -> str:
    raw = token.replace("\\", "/").strip()
    normalized = raw.lstrip("./")
    if normalized in cfg.file_domain:
        return normalized
    if normalized.startswith(cfg.app_root + "/") and normalized in snap.modules:
        return normalized
    candidates = [
        rel
        for rel in snap.modules
        if Path(rel).name == raw
        or Path(rel).stem == raw
        or rel.endswith("/" + raw)
        or rel.endswith(raw + ".py")
    ]
    if not candidates:
        raise ConfigError(f"找不到模块: {token}")
    if len(candidates) > 1:
        raise ConfigError(f"模块名不唯一: {token} -> {candidates}")
    return candidates[0]


def _cmd_explain(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))
    snap = build_snapshot(cfg)
    base: Baseline | None
    try:
        base = load_baseline(cfg.baseline_path)
    except BaselineError as exc:
        base = None
        print(f"[module-boundaries] 注意: {exc}")
    _print_summary(_summary(cfg, snap, base))

    if args.domain:
        if args.domain not in cfg.domains:
            raise ConfigError(f"未知域: {args.domain}")
        print(f"[module-boundaries] 域 {args.domain} 文件:")
        for rel in cfg.domains[args.domain]:
            print(f"  {rel}")
        print(f"[module-boundaries] 域 {args.domain} 相关跨域边:")
        for _, info in sorted(snap.edges.items()):
            if (
                info.src_domain == args.domain or info.dst_domain == args.domain
            ) and info.src_domain != info.dst_domain:
                _print_edge(cfg, base, info)

    if args.target:
        if "->" in args.target:
            left, right = (part.strip() for part in args.target.split("->", 1))
            src = _resolve_module_token(cfg, snap, left)
            dst = _resolve_module_token(cfg, snap, right)
            info = snap.edges.get((src, dst))
            if info is None:
                raise ConfigError(f"边不存在: {src} -> {dst}")
            print(f"[module-boundaries] 边 {src} -> {dst}")
            _print_edge(cfg, base, info)
        else:
            rel = _resolve_module_token(cfg, snap, args.target)
            print(f"[module-boundaries] 模块 {rel}（域 {cfg.file_domain.get(rel)}）")
            print("  出边:")
            for (src, _), info in sorted(snap.edges.items()):
                if src == rel:
                    _print_edge(cfg, base, info)
            print("  入边:")
            for (_, dst), info in sorted(snap.edges.items()):
                if dst == rel:
                    _print_edge(cfg, base, info)

    if snap.cycles:
        print("[module-boundaries] 模块环:")
        for cycle in snap.cycles:
            print("  " + " -> ".join(cycle))
    return 0


def _add_config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG),
        help=f"配置文件路径（默认 {DEFAULT_CONFIG}）",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="G-08-A 模块边界 ratchet")
    subparsers = parser.add_subparsers(dest="command", required=True)

    check_parser = subparsers.add_parser("check", help="全量检查（失败非 0）")
    _add_config_arg(check_parser)
    check_parser.add_argument("--json", action="store_true", help="输出 JSON（CI/证据）")
    check_parser.set_defaults(func=_cmd_check)

    baseline_parser = subparsers.add_parser("baseline", help="生成/校验 baseline")
    _add_config_arg(baseline_parser)
    baseline_parser.add_argument("--update", action="store_true", help="允许收紧 baseline")
    baseline_parser.add_argument("--reason", help="--update 的原因")
    baseline_parser.set_defaults(func=_cmd_baseline)

    explain_parser = subparsers.add_parser("explain", help="解释统计/模块/域/边")
    _add_config_arg(explain_parser)
    explain_parser.add_argument("--summary", action="store_true", help="只输出汇总（默认行为）")
    explain_parser.add_argument("--domain", help="列出域文件与相关跨域边")
    explain_parser.add_argument("target", nargs="?", help="模块名，或 src->dst")
    explain_parser.set_defaults(func=_cmd_explain)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ConfigError, BaselineError) as exc:
        print(f"[module-boundaries] 失败: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"[module-boundaries] 失败: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
