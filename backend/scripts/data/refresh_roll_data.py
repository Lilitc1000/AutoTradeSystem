#!/usr/bin/env python3
"""换月映射自动刷新编排（F-94 云上自动化）。

顺序：
1. 检查 `data/main_contract_history.json` 最新日期/年龄；
2. 需要刷新时调用 `fetch_contract_map.py`（有 TQ_USER/TQ_PASS；失败保留旧文件）；
3. 调用 `build_roll_events.py`（TQ 具体合约日线 open）增量补充
   `data/roll_events.json`（子脚本通过 `--status-json` 回报 `changed_symbols`/
   `added_symbols`、added/updated/skipped 统计；汇总行带 `roll_events_skipped=N`，不让 `roll_events=OK`
   掩盖历史缺口）；
4. 有 TQ 凭证且本次有新增/变更事件时，调用 `validate_roll_events.py --symbols
   <changed_symbols> --merge-validated`，只校验本次变更品种并合并进旧
   `roll_events_validated.json`（回测优先加载该文件）。**不再自动全量
   `--no-resume`**：真实全量会 1800s 超时，导致新增换月永远进不了 validated；
   全量模式仍保留给手工兜底。本次新增/变更事件仍有 `verified=false` 时记
   `roll_validate=FAIL` 并**恢复调用前的 validated**（不用未验证结果覆盖旧文件）。

凭证判定与本流程子进程一致：环境变量 `TQ_USER`/`TQ_PASS` 优先，缺省读
`.devcontainer/.env`（与 `build_roll_events.py` 同源，只读、不打印）；读到的
凭证会注入子进程 env，避免“编排判 SKIP、子脚本却能读 .env”的分裂。
**需要刷新映射但无凭证时 `roll_map=FAIL`（不是 SKIP）**，本次有新增/变更事件
却无凭证时 `roll_validate=FAIL`，二者都让本脚本非零退出，maintenance 据此
阻断 contract_labels/roll_detect。

`--status-json <path>` 把各步骤状态（含 `roll_events_skipped`、validate 的
symbols/skipped/unverified 与 `roll_validate`）原子写入指定文件，供 maintenance 透传真实
状态（内部 SKIP 不记成 OK）。

失败语义：各步骤独立；任一步失败不删除/清空旧文件，编排返回非零供 maintenance
记 ERROR。验证步骤的 `validate` 状态：
- `SKIP`：无 TQ 凭证、`--dry-run`、上一步 roll_events 未成功、或 build 状态里
  没有 `changed_symbols`/`added_symbols`（含无变更）——保留旧 validated，不跑全量；
- `OK`：增量校验子进程成功；本次新增/变更事件是否全部验证由 `roll_validate`
  单独表示（`OK` / `FAIL`）；
- `FAIL`：校验子进程失败/超时——恢复调用前的 validated 内容（原本不存在则删除
  半成品），`roll_events.json` 全程只读不被破坏；失败不静默当成功。
  本次新增/变更事件仍有未验证时 `validate=OK` 但 `roll_validate=FAIL`，同样恢复
  调用前的 validated。旧历史 unverified 不重评，只检查 `changed_symbols/
  added_symbols` 指向品种中本次新增/变更的事件。

状态 JSON 额外写入 `roll_validate=OK/FAIL`（本次新增/变更事件的硬门禁）与
`validate_unverified`；maintenance 据此阻断 contract_labels/roll_detect。

不打印 TQ 凭证；状态汇总行输出 `roll_map=... roll_events=... validate=...`。

用法（backend 目录；由 maintenance 每周/映射过期时自动调用）：
  PYTHONPATH=src python3 scripts/data/refresh_roll_data.py
  PYTHONPATH=src python3 scripts/data/refresh_roll_data.py --force-map
  PYTHONPATH=src python3 scripts/data/refresh_roll_data.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from futures_trading.trading.infrastructure.market_data.parquet_store import DATA_ROOT
from scripts.data.contract_map_io import DEFAULT_HISTORY_DAYS as MAP_HISTORY_DAYS

BACKEND_ROOT = Path(__file__).resolve().parents[2]
FETCH_SCRIPT = BACKEND_ROOT / "scripts" / "data" / "fetch_contract_map.py"
BUILD_SCRIPT = BACKEND_ROOT / "scripts" / "data" / "build_roll_events.py"
VALIDATE_SCRIPT = BACKEND_ROOT / "scripts" / "data" / "validate_roll_events.py"
DEFAULT_MAP = DATA_ROOT / "main_contract_history.json"
DEFAULT_OUT = DATA_ROOT / "roll_events.json"
DEFAULT_BACKUP_DIR = DATA_ROOT / "backups" / "roll"
ENV_FILE = BACKEND_ROOT.parent / ".devcontainer" / ".env"
VALIDATED_NAME = "roll_events_validated.json"
MAX_MAP_AGE_DAYS = 0  # 默认只要映射不是当天就刷新（每个交易日都刷新到当天）
STEP_TIMEOUT = 1800


def map_latest(path: Path) -> date | None:
    """读取映射中最新日期；文件缺失/损坏返回 None。"""
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    latest: date | None = None
    for rows in raw.values():
        if not isinstance(rows, dict):
            continue
        for day in rows:
            try:
                parsed = date.fromisoformat(str(day)[:10])
            except ValueError:
                continue
            if latest is None or parsed > latest:
                latest = parsed
    return latest


def needs_map_refresh(
    path: Path,
    today: date,
    *,
    max_age_days: int = MAX_MAP_AGE_DAYS,
    force: bool = False,
) -> tuple[bool, str]:
    """返回 (是否需要刷新 TQ 映射, 原因)。

    默认 ``max_age_days=0``：映射最新日期 < 当前自然日即刷新，保证 maintenance
    每个交易日 16:30 都拿到当天映射；缺失/损坏立即刷新。
    """
    if force:
        return True, "force"
    latest = map_latest(path)
    if latest is None:
        return True, "missing_or_unreadable"
    lag = (today - latest).days
    if lag > max_age_days:
        return True, f"lag={lag}d>max={max_age_days}d"
    return False, f"fresh lag={lag}d"


def load_tq_credentials() -> tuple[str, str]:
    """TQ 凭据：环境变量优先，其次 `.devcontainer/.env`（只读，绝不打印值）。

    与 `build_roll_events.py::_load_credentials` 同源；编排与子进程必须用同一
    判定，否则会出现“编排判无凭证 SKIP、子进程却能读 .env 取数”的分裂。
    """
    user = os.getenv("TQ_USER", "").strip()
    password = os.getenv("TQ_PASS", "").strip()
    if user and password:
        return user, password
    if not ENV_FILE.exists():
        return "", ""
    user_plain = pass_plain = ""
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return "", ""
    for line in lines:
        if line.startswith("TQ_USER="):
            user_plain = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("TQ_PASS="):
            pass_plain = line.split("=", 1)[1].strip().strip('"')
    return user_plain, pass_plain


def has_tq_credentials() -> bool:
    """只判断是否配置，绝不回显值（AGENTS #7）；含 .devcontainer/.env。"""
    user, password = load_tq_credentials()
    return bool(user and password)


def _run(cmd: list[str]) -> bool:
    print("执行: " + " ".join(cmd), flush=True)
    env = dict(os.environ)
    # fetch/validate 子脚本只读 os.environ；把 .env 凭证补进子进程 env，
    # 与编排的凭证判定保持同源（已有环境变量优先，不覆盖）。
    user, password = load_tq_credentials()
    if user and password:
        if not env.get("TQ_USER"):
            env["TQ_USER"] = user
        if not env.get("TQ_PASS"):
            env["TQ_PASS"] = password
    src = str(BACKEND_ROOT / "src")
    # 子脚本 import futures_trading 不依赖调用方是否已设 PYTHONPATH（绝对路径，不含凭证）
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=STEP_TIMEOUT,
            cwd=str(BACKEND_ROOT),
            env=env,
        )
    except Exception as exc:  # noqa: BLE001 - 子进程失败只影响本步骤
        print(f"[失败] {exc}", file=sys.stderr, flush=True)
        return False
    for line in (result.stdout or "").strip().splitlines()[-8:]:
        print("  " + line, flush=True)
    if result.returncode != 0:
        print(
            f"[失败] 退出码 {result.returncode}: {(result.stderr or '')[-300:]}",
            file=sys.stderr,
            flush=True,
        )
        return False
    return True


def validated_path_for(out_path: Path) -> Path:
    """validated 文件与 roll_events 同目录（回测优先加载）。"""
    return out_path.with_name(VALIDATED_NAME)


def _restore_validated(path: Path, previous: bytes | None) -> None:
    """校验失败时恢复旧 validated；原本不存在则删除半成品。

    用临时文件 + os.replace 原子恢复，避免回测读到写了一半的文件。
    只处理 validated 文件：`roll_events.json` 在验证阶段全程只读，不受影响。
    """
    if previous is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(previous)
    os.replace(tmp, path)


def _read_build_status(path: Path) -> dict[str, object]:
    """读取 build_roll_events 的状态 JSON；缺失/损坏时返回空（不阻断编排）。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _added_symbols(build_status: dict[str, object]) -> tuple[list[str], bool]:
    """从 build 状态取本次需要重校验的品种；返回 (symbols, 字段是否存在)。

    `changed_symbols`（新增 + 价格更新）优先：TQ 日线会重算已有事件，updated
    也必须进 validated，否则旧价格残留。旧版状态只有 `added_symbols` 时回退。
    字段缺失（状态写失败）与显式空列表语义不同：前者不能假设无变更，
    编排按 SKIP 处理并在日志明确提示手工全量，避免静默漏校验。
    """
    raw = build_status.get("changed_symbols")
    if not isinstance(raw, list):
        raw = build_status.get("added_symbols")
    if not isinstance(raw, list):
        return [], False
    return [str(symbol) for symbol in raw if str(symbol)], True


def _event_signature(row: dict[str, object]) -> tuple[str, ...]:
    """事件内容签名：只比较换月事实，不比较 verified/validation。"""
    return tuple(str(row.get(key, "")) for key in ("ts", "old_contract", "new_contract", "old_price", "new_price"))


def _validated_rows(raw: object) -> dict[str, list[dict[str, object]]]:
    """validated JSON → {symbol: [event]}；损坏/非 dict 返回空（fail-open 用于旧行比较）。"""
    if not isinstance(raw, dict):
        return {}
    rows: dict[str, list[dict[str, object]]] = {}
    for symbol, events in raw.items():
        if not isinstance(events, list):
            continue
        rows[str(symbol)] = [event for event in events if isinstance(event, dict)]
    return rows


def _count_unverified_changed(
    validated_path: Path,
    symbols: list[str],
    previous: bytes | None,
) -> int:
    """统计**本次新增/变更**事件中未验证的条数。

    旧历史 unverified 不重评：按 ``ts`` 与旧 validated 行配对，内容签名未变的
    事件跳过，只检查本次新增（旧文件无该 ts）或价格/合约变更的行。旧文件缺失/
    损坏时视为全部新增（fail-closed，首次校验本就应全覆盖）。
    """
    try:
        current_raw = json.loads(validated_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    current = _validated_rows(current_raw)
    try:
        previous_raw = json.loads(previous.decode("utf-8")) if previous else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        previous_raw = None
    old_by_symbol = _validated_rows(previous_raw)

    unverified = 0
    for symbol in symbols:
        old_by_ts = {str(row.get("ts", "")): row for row in old_by_symbol.get(symbol, [])}
        for row in current.get(symbol, []):
            old = old_by_ts.get(str(row.get("ts", "")))
            if old is not None and _event_signature(old) == _event_signature(row):
                continue
            if not bool(row.get("verified", False)):
                unverified += 1
    return unverified


def _missing_in_events(path: Path, symbols: list[str]) -> int:
    """统计指定品种在 roll_events 中缺失/为空的个数；文件不可读时返回 0（不误报）。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(raw, dict):
        return 0
    return sum(1 for symbol in symbols if not raw.get(symbol))


def _write_status(path: Path, payload: dict[str, object]) -> None:
    """原子写状态 JSON，供 maintenance 解析内部 SKIP/PARTIAL。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def refresh(
    *,
    map_path: Path = DEFAULT_MAP,
    out_path: Path = DEFAULT_OUT,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    dry_run: bool = False,
    force_map: bool = False,
    max_age_days: int = MAX_MAP_AGE_DAYS,
    today: date | None = None,
    runner: Callable[[list[str]], bool] | None = None,
    credentials: bool | None = None,
    status_path: Path | None = None,
    write_validated: bool = True,
) -> dict[str, str]:
    """执行一次映射刷新编排；返回各步骤状态（OK/SKIP/FAIL）。"""
    day = today or datetime.now().date()
    run = runner or _run
    creds = has_tq_credentials() if credentials is None else credentials
    status: dict[str, str] = {}

    need, reason = needs_map_refresh(map_path, day, max_age_days=max_age_days, force=force_map)
    latest = map_latest(map_path)
    print(
        f"[检查] mapping={map_path} 最新={latest.isoformat() if latest else '无'} "
        f"需要刷新={'是' if need else '否'}（{reason}）",
        flush=True,
    )
    if not need:
        status["roll_map"] = "SKIP"
    elif not creds:
        # 需要刷新却没有凭证：不能 SKIP（SKIP 会被 maintenance 当“无需动作”），
        # 必须 FAIL，让依赖当天映射的 contract_labels/roll_detect 全部阻断。
        status["roll_map"] = "FAIL"
        print(
            "[错误] 需要刷新换月映射但缺少 TQ_USER/TQ_PASS"
            "（环境变量或 .devcontainer/.env）——roll_map=FAIL，"
            "不得用旧映射修标签/判定",
            file=sys.stderr,
            flush=True,
        )
    else:
        cmd = [
            sys.executable,
            str(FETCH_SCRIPT),
            "--out",
            str(map_path),
            "--backup-dir",
            str(backup_dir),
            # 与 fetch_contract_map 默认同源；显式传防止编排侧/默认值漂移回 800，
            # 导致 2023-07 前的换月映射被截断。
            "--days",
            str(MAP_HISTORY_DAYS),
        ]
        if dry_run:
            cmd.append("--dry-run")
        status["roll_map"] = "OK" if run(cmd) else "FAIL"

    # build 状态（skipped 明细）走临时文件：历史缺口是常态，不能在汇总里
    # 让 roll_events=OK 掩盖“只补到近期、历史仍缺”的事实。
    fd, build_status_name = tempfile.mkstemp(prefix="roll_build_", suffix=".json")
    os.close(fd)
    build_status_file = Path(build_status_name)
    build_status_file.unlink(missing_ok=True)
    skipped_count = 0
    added_symbols: list[str] = []
    validate_symbols = 0
    validate_unverified = 0
    validate_skipped = 0
    try:
        build_cmd = [
            sys.executable,
            str(BUILD_SCRIPT),
            "--symbols",
            "all",
            "--map",
            str(map_path),
            # 基线必须与写目标同文件：否则自定义 --out 时会把生产事件合并进来。
            "--existing",
            str(out_path),
            "--out",
            str(out_path),
            "--backup-dir",
            str(backup_dir),
            "--status-json",
            str(build_status_file),
        ]
        if dry_run:
            build_cmd.append("--dry-run")
        status["roll_events"] = "OK" if run(build_cmd) else "FAIL"
        build_status = _read_build_status(build_status_file)
        skipped_rows = build_status.get("skipped")
        skipped_count = len(skipped_rows) if isinstance(skipped_rows, list) else 0
        added_symbols, has_added_field = _added_symbols(build_status)
        validate_symbols = len(added_symbols)

        validated_path = validated_path_for(out_path)
        if dry_run:
            status["validate"] = "SKIP"
            print("[跳过] dry-run 不写 validated 文件，保留旧结果", flush=True)
        elif not write_validated:
            # maintenance 走 canonical 重建（mainmap+1m）写 validated；此处绝不把
            # TQ 旧事件列表合并进 canonical，避免整品种列表被覆盖回旧口径。
            status["validate"] = "SKIP"
            print("[跳过] --no-validated-write：validated 由 canonical 重建步骤负责", flush=True)
        elif status["roll_events"] != "OK":
            status["validate"] = "SKIP"
            print("[跳过] roll_events 未成功更新，保留旧 validated 文件", flush=True)
        elif not has_added_field:
            # 状态缺失不能当“无新增”：跳过并提示手工全量，避免静默漏校验。
            status["validate"] = "SKIP"
            print(
                "[跳过] build 状态缺少 changed_symbols/added_symbols，无法确定变更品种；保留旧 validated"
                "（可手工跑 validate_roll_events.py --no-resume）",
                flush=True,
            )
        elif not creds:
            status["validate"] = "SKIP"
            if added_symbols:
                # 本次确有新增/变更却无凭证校验：不能静默放行。
                status["roll_validate"] = "FAIL"
                print(
                    "[失败] 缺少 TQ 凭证，本次新增/变更换月事件无法校验（roll_validate=FAIL），保留旧 validated",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                print("[跳过] 无变更换月事件，保留旧 validated", flush=True)
        elif not added_symbols:
            status["validate"] = "SKIP"
            print("[跳过] 无变更换月事件，validate=SKIP，保留旧 validated", flush=True)
        else:
            # 先留存旧内容：校验子进程失败/超时（含中途被打断的半成品）时恢复，
            # 保证回测继续使用上一次完整校验结果，不把失败静默当成功。
            previous = validated_path.read_bytes() if validated_path.exists() else None
            validate_cmd = [
                sys.executable,
                str(VALIDATE_SCRIPT),
                "--events",
                str(out_path),
                "--out",
                str(validated_path),
                "--symbols",
                ",".join(added_symbols),
                # 只校验本次变更品种并合并：全量 --no-resume 在真实数据上会超过
                # STEP_TIMEOUT（F-94 P1），新增换月永远进不了 validated。
                "--merge-validated",
            ]
            print(
                f"[校验] 本次变更品种 {len(added_symbols)} 个：{','.join(added_symbols)}",
                flush=True,
            )
            if run(validate_cmd):
                validate_unverified = _count_unverified_changed(validated_path, added_symbols, previous)
                validate_skipped = _missing_in_events(out_path, added_symbols)
                status["validate"] = "OK"
                if validate_unverified:
                    # 新映射/新事件不可信：不覆盖旧 validated，maintenance 据此
                    # 记 roll_validate=FAIL 并阻断 contract_labels/roll_detect。
                    _restore_validated(validated_path, previous)
                    status["roll_validate"] = "FAIL"
                    print(
                        f"[失败] 本次新增/变更换月事件仍有 {validate_unverified} 条未验证，"
                        f"已恢复调用前的 validated（{validated_path}）",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    status["roll_validate"] = "OK"
            else:
                _restore_validated(validated_path, previous)
                status["validate"] = "FAIL"
                print(
                    f"[失败] validate 失败，已恢复调用前的 validated（{validated_path}）",
                    file=sys.stderr,
                    flush=True,
                )
    finally:
        build_status_file.unlink(missing_ok=True)

    if status_path is not None:
        payload: dict[str, object] = dict(status)
        payload["roll_events_skipped"] = skipped_count
        payload["added_symbols"] = added_symbols
        payload["validate_symbols"] = validate_symbols
        payload["validate_skipped"] = validate_skipped
        payload["validate_unverified"] = validate_unverified
        try:
            _write_status(status_path, payload)
        except OSError as exc:
            print(f"[警告] 状态文件写入失败：{exc}", file=sys.stderr, flush=True)

    updated = map_latest(map_path)
    summary = " ".join(f"{name}={value}" for name, value in status.items())
    if skipped_count:
        summary += f" roll_events_skipped={skipped_count}"
    if added_symbols:
        summary += (
            f" validate_symbols={validate_symbols}"
            f" validate_skipped={validate_skipped}"
            f" validate_unverified={validate_unverified}"
        )
    print(
        f"[完成] {summary} mapping_latest={updated.isoformat() if updated else '无'} dry_run={dry_run}",
        flush=True,
    )
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description="换月映射自动刷新编排（TQ 映射 + TQ 日线换月事件 + validate）")
    parser.add_argument("--map", default=str(DEFAULT_MAP))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--backup-dir", default=str(DEFAULT_BACKUP_DIR))
    parser.add_argument("--max-age-days", type=int, default=MAX_MAP_AGE_DAYS)
    parser.add_argument("--force-map", action="store_true", help="强制刷新 TQ 映射（忽略年龄）")
    parser.add_argument("--dry-run", action="store_true", help="不写任何文件（fetch/build 仍取数校验；validate 跳过）")
    parser.add_argument("--status-json", default="", help="把各步骤状态写入该 JSON（供 maintenance 解析）")
    parser.add_argument(
        "--no-validated-write",
        action="store_true",
        help="不写 roll_events_validated.json（maintenance 的 canonical 重建步骤负责写）",
    )
    args = parser.parse_args()

    status = refresh(
        map_path=Path(args.map),
        out_path=Path(args.out),
        backup_dir=Path(args.backup_dir),
        dry_run=args.dry_run,
        force_map=args.force_map,
        max_age_days=args.max_age_days,
        status_path=Path(args.status_json) if args.status_json else None,
        write_validated=not args.no_validated_write,
    )
    return 1 if "FAIL" in status.values() else 0


if __name__ == "__main__":
    raise SystemExit(main())
