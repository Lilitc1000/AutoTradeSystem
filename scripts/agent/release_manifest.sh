#!/usr/bin/env bash
# 生成只读发布清单：git/alembic/关键容器镜像/healthz 快照（不含凭据）。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OUT="${1:-$ROOT/backend/data/acceptance/$(date +%Y%m%d)/release-manifest.json}"
mkdir -p "$(dirname "$OUT")"

python3 - "$ROOT" "$OUT" <<'PY'
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

root = Path(sys.argv[1])
out = Path(sys.argv[2])


def run(args: list[str], *, cwd: Path | None = None) -> str:
    proc = subprocess.run(args, cwd=cwd, text=True, capture_output=True)
    return proc.stdout.strip() if proc.returncode == 0 else f"ERROR(rc={proc.returncode}): {proc.stderr.strip()[:300]}"


def first_line(text: str) -> str:
    return text.splitlines()[0].strip() if text.strip() else ""


git_commit = first_line(run(["git", "-C", str(root), "rev-parse", "HEAD"]))
branch = first_line(run(["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"]))
status = run(["git", "-C", str(root), "status", "--porcelain"])
alembic = run(
    [
        "docker",
        "exec",
        "devcontainer-db-1",
        "psql",
        "-U",
        "autotrade",
        "-d",
        "autotrade",
        "-Atc",
        "SELECT version_num FROM alembic_version ORDER BY version_num",
    ]
)
containers = [
    "devcontainer-api_dashboard-1",
    "devcontainer-trade_gateway-1",
    "devcontainer-maintenance-1",
    "devcontainer-tq_stream-1",
    "devcontainer-app-1",
]
images = {}
for name in containers:
    info = run(
        [
            "docker",
            "inspect",
            "--format",
            "{{.Image}}|{{.Config.Image}}",
            name,
        ]
    )
    image_id, _, configured = info.partition("|")
    digests = run(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_id]) if image_id else ""
    images[name] = {
        "image_id": image_id or None,
        "configured_image": configured or None,
        "repo_digests": digests or None,
    }
health = run(["curl", "-fsS", "--max-time", "5", "http://127.0.0.1:8000/healthz"])
try:
    health_json = json.loads(health) if health.startswith("{") else health
except json.JSONDecodeError:
    health_json = health
manifest = {
    "generated_at": datetime.now(timezone.utc).isoformat(),
    "git": {"branch": branch, "commit": git_commit, "dirty": bool(status), "status_lines": status.splitlines()},
    "alembic_versions": [line for line in alembic.splitlines() if line] if not alembic.startswith("ERROR") else alembic,
    "images": images,
    "healthz": health_json,
}
out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"release manifest written: {out}")
PY
