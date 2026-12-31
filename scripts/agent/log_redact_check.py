#!/usr/bin/env python3
"""扫描运行日志中的凭据模式；只报告计数/位置，不输出原始匹配值。"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections import Counter
from pathlib import Path

PATTERNS: dict[str, re.Pattern[str]] = {
    "db_url_credentials": re.compile(r"(?:postgres(?:ql)?(?:\+\w+)?|mysql|mariadb)://[^:\s/]+:[^@\s/]+@", re.I),
    "redis_url_credentials": re.compile(r"rediss?://:[^@\s/]+@", re.I),
    "private_key_block": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "secret_assignment": re.compile(
        r"\b(?:password|passwd|pwd|auth_?code|token|secret|api[_-]?key)\b\s*[:=]\s*[\"']?[^\s\"',;]{3,}",
        re.I,
    ),
    "authorization_header": re.compile(r"authorization\s*[:=]\s*(?:bearer|basic)\s+\S+", re.I),
}
DEFAULT_CONTAINERS = (
    "devcontainer-api_dashboard-1",
    "devcontainer-trade_gateway-1",
    "devcontainer-tq_stream-1",
    "devcontainer-md_gateway-1",
    "devcontainer-maintenance-1",
    "devcontainer-strategy_core-1",
)


def read_container(name: str, lines: int) -> str:
    proc = subprocess.run(["docker", "logs", "--tail", str(lines), name], text=True, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"docker logs {name} failed: {proc.stderr.strip()[:200]}")
    return (proc.stdout or "") + "\n" + (proc.stderr or "")


def scan_text(source: str, text: str) -> dict[str, object]:
    counts: Counter[str] = Counter()
    hits: list[dict[str, object]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for name, pattern in PATTERNS.items():
            match = pattern.search(line)
            if match is None:
                continue
            counts[name] += 1
            if len(hits) < 20:
                # 只记录线号与脱敏片段：用占位符替换匹配段，不保留凭据原文。
                redacted = pattern.sub("[REDACTED]", line)
                hits.append({"source": source, "line": lineno, "pattern": name, "redacted": redacted[:240]})
    return {"source": source, "lines": len(text.splitlines()), "counts": dict(counts), "hits": hits}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--containers", nargs="*", default=list(DEFAULT_CONTAINERS))
    parser.add_argument("--files", nargs="*", default=[])
    parser.add_argument("--lines", type=int, default=5000)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()
    results = []
    for container in args.containers:
        results.append(scan_text(f"docker:{container}", read_container(container, args.lines)))
    for raw in args.files:
        path = Path(raw)
        results.append(scan_text(str(path), path.read_text(encoding="utf-8", errors="replace")))
    total_hits = sum(sum(item["counts"].values()) for item in results)
    summary = {"sources": len(results), "total_hits": total_hits, "results": results}
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.json_out:
        args.json_out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 1 if total_hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
