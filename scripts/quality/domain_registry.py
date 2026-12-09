#!/usr/bin/env python3
"""域注册一致性检查（G-14）：新增业务域的机器闭环。

校验四份真相源必须一致：
1. backend/.module-boundaries.toml 的 [domains.*] / target_layers / public
2. backend/.importlinter 的 full-layers
3. 实际包目录：application/<domain>/__init__.py 或 common/__init__.py
4. public 入口路径实际存在

只读检查，不改业务代码。配置缺失/损坏/不一致一律非 0（fail-closed）。
"""

from __future__ import annotations

import argparse
import configparser
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MODULE_CONFIG = REPO_ROOT / "backend" / ".module-boundaries.toml"
IMPORTLINTER_CONFIG = REPO_ROOT / "backend" / ".importlinter"
SRC_ROOT = REPO_ROOT / "backend" / "src" / "futures_trading"
APPLICATION_ROOT = SRC_ROOT / "trading" / "application"

KERNEL_DOMAIN = "kernel"
KERNEL_PACKAGE = SRC_ROOT / "common"
DOMAIN_LAYER_PREFIX = "futures_trading.trading.application."
DOMAIN_LAYER = "futures_trading.trading.domain"
KERNEL_LAYER = "futures_trading.common"


def fail(message: str, code: int = 1) -> None:
    print(f"[domain-registry] FAIL {message}", file=sys.stderr)
    raise SystemExit(code)


def load_module_config() -> dict:
    if not MODULE_CONFIG.is_file():
        fail(f"缺少 {MODULE_CONFIG.relative_to(REPO_ROOT)}", 2)
    try:
        return tomllib.loads(MODULE_CONFIG.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        fail(f"读取 {MODULE_CONFIG.relative_to(REPO_ROOT)} 失败: {exc}", 2)


def load_layers() -> list[str]:
    if not IMPORTLINTER_CONFIG.is_file():
        fail(f"缺少 {IMPORTLINTER_CONFIG.relative_to(REPO_ROOT)}", 2)
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(IMPORTLINTER_CONFIG, encoding="utf-8")
    except configparser.Error as exc:
        fail(f"解析 .importlinter 失败: {exc}", 2)
    section = "importlinter:contract:full-layers"
    if not parser.has_section(section):
        fail("缺少 [importlinter:contract:full-layers]", 2)
    raw = parser.get(section, "layers", fallback="")
    layers = [line.strip() for line in raw.splitlines() if line.strip()]
    if not layers:
        fail("full-layers 未声明任何层", 2)
    return layers


def package_for(domain: str) -> Path:
    if domain == KERNEL_DOMAIN:
        return KERNEL_PACKAGE
    return APPLICATION_ROOT / domain


def check() -> int:
    data = load_module_config()
    meta = data.get("meta")
    domains = data.get("domains")
    public = data.get("public", {})
    if not isinstance(meta, dict) or not isinstance(domains, dict):
        fail("配置缺少 meta/domains", 2)
    target_layers = meta.get("target_layers")
    if not isinstance(target_layers, list) or not target_layers:
        fail("meta.target_layers 必须是非空数组", 2)
    if target_layers[-1] != KERNEL_DOMAIN:
        fail("target_layers 最后一层必须是 kernel", 2)
    if len(set(target_layers)) != len(target_layers):
        fail("target_layers 存在重复域", 2)
    if set(target_layers) != set(domains):
        fail(
            "target_layers 与 [domains.*] 不一致: "
            f"layers={sorted(set(target_layers) - set(domains))} "
            f"domains={sorted(set(domains) - set(target_layers))}"
        )

    application_domains = [d for d in target_layers if d != KERNEL_DOMAIN]
    expected_layers = [f"{DOMAIN_LAYER_PREFIX}{d}" for d in application_domains]
    expected_layers += [DOMAIN_LAYER, KERNEL_LAYER]
    actual_layers = load_layers()
    if actual_layers != expected_layers:
        fail(
            "full-layers 与 target_layers 不一致:\n"
            f"  expected={expected_layers}\n"
            f"  actual  ={actual_layers}"
        )

    for domain in target_layers:
        package_dir = package_for(domain)
        init_file = package_dir / "__init__.py"
        if not init_file.is_file():
            fail(f"域 {domain} 缺少包入口 {init_file.relative_to(REPO_ROOT)}")
        files = domains.get(domain, {}).get("files")
        if not isinstance(files, list):
            fail(f"[domains.{domain}].files 必须是数组")
        if domain != KERNEL_DOMAIN and not files:
            fail(f"域 {domain} 没有任何登记文件（新域必须至少有一个实现文件）")

    if not isinstance(public, dict):
        fail("[public] 必须是表", 2)
    for domain in application_domains:
        entries = public.get(domain)
        if not isinstance(entries, list) or not entries:
            fail(f"域 {domain} 缺少 [public.{domain}] 包根入口")
        for raw in entries:
            if not isinstance(raw, str):
                fail(f"[public.{domain}] 含非字符串路径")
            path = REPO_ROOT / "backend" / "src" / "futures_trading" / raw
            if not (path.is_dir() or path.is_file()):
                fail(f"[public.{domain}] 路径不存在: {raw}")
            expected_prefix = f"trading/application/{domain}"
            if not raw.startswith(expected_prefix):
                fail(f"[public.{domain}] 路径不属于该域: {raw}")

    actual_domain_dirs = {
        item.name
        for item in APPLICATION_ROOT.iterdir()
        if item.is_dir() and not item.name.startswith("__")
    }
    unregistered = actual_domain_dirs - set(application_domains)
    if unregistered:
        fail(f"存在未登记 application 域目录: {sorted(unregistered)}")
    missing = set(application_domains) - actual_domain_dirs
    if missing:
        fail(f"登记域缺少实际目录: {sorted(missing)}")

    print(
        "[domain-registry] OK "
        f"domains={len(application_domains)} "
        f"layers={len(actual_layers)} public={len(public)}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="域注册一致性检查（G-14）")
    parser.add_argument("command", choices=("check",), nargs="?", default="check")
    parser.parse_args()
    return check()


if __name__ == "__main__":
    raise SystemExit(main())
