#!/usr/bin/env python3
"""@owner dev
@scope dev
@stability stable
@since 2026-11-08
@doc scripts/README.md

生成并补齐 .devcontainer/.env（开发环境基础设施密钥）。

行为（F-96：已存在文件时合并，不白名单覆盖）：
- 文件不存在：生成全部必需键
- 文件已存在：只补缺失的 REQUIRED_KEYS，既有键（含未知键 TQ/ATS_ADMIN/CTP/E2E 等）
  及其值原样保留；注释、空行、既有行顺序与换行风格（LF/CRLF）都不动，缺失键追加末尾
- 有变化才写：写回前先备份原文件（`.env.bak.<UTC 时间戳>`，创建即 0600），备份失败则
  拒绝写；写回走临时文件 + os.replace 原子替换，权限 0600
- 既有 SETTINGS_ENCRYPTION_KEY 不是合法 Fernet key（44 字符 urlsafe-base64 → 32 字节）时
  标记“已存在但非法（需手工替换）”，main 在 stderr 警告并返回非 0；原值绝不自动覆盖/删除
- 历史备份只清理脚本自己生成的 `.env.bak.<UTC 时间戳>`，不碰 `.env.bak.manual` 等手工备份；
  只保留最近 BACKUP_KEEP 个，更旧的自动清理并在输出中提示
- 同一键出现多次时按 dotenv 语义以最后一次为准（与加载值一致）
- 非 UTF-8 文件给可读错误而非 traceback，原文件保持不变
- 密钥只落在 .gitignore 忽略的文件里，不进仓库；stdout 只打印键名与状态

用法：python3 scripts/dev/ensure_env.py [--env dev]（当前仅支持 dev）
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import secrets
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

# POSTGRES_USER/DB 有默认值；密钥类缺失时自动生成
# REDIS_VALIDATION_PASSWORD 供 strategy_validation worker 的受限 ACL 用户使用
# （default 用户仍由 REDIS_PASSWORD 持有，API 不变）
FERNET_KEY_NAME = "SETTINGS_ENCRYPTION_KEY"
REQUIRED_KEYS: dict[str, str | None] = {
    "POSTGRES_USER": "autotrade",
    "POSTGRES_DB": "autotrade",
    "POSTGRES_PASSWORD": None,
    "REDIS_PASSWORD": None,
    "REDIS_VALIDATION_PASSWORD": None,
    "JWT_SECRET_KEY": None,
    FERNET_KEY_NAME: None,
}

ENV_RELATIVE_PATH = Path(".devcontainer") / ".env"

# 历史备份保留数量：.env 含密钥，无限累积既占空间也扩大暴露面
BACKUP_KEEP = 5

# 既有值不是合法 Fernet key 时的状态：绝不自动覆盖/删除，交由人工替换
STATUS_INVALID_FERNET = "已存在但非法（需手工替换）"
STATUS_EMPTY = "已存在但为空"
STATUS_KEPT = "已有(保留)"

# 只识别合法环境变量名的赋值行；值部分不解析，整行原样保留（值里的 `=`、引号、空白不会丢）
_ASSIGNMENT_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")

# 脚本自己生成的备份时间戳格式 `%Y%m%dT%H%M%S%fZ`（UTC），用于把手工备份排除在清理之外
_BACKUP_TIMESTAMP_RE = re.compile(r"^\d{8}T\d{12}Z$")


class EnvFileError(Exception):
    """env 文件不可处理（编码非法等）；抛出时原文件保持不变。"""


@dataclass(frozen=True)
class EnsureResult:
    """一次 ensure_env 的结果（供测试/调用方断言，不含任何密钥值）。"""

    env_path: Path
    created: bool
    changed: bool
    backup_path: Path | None
    statuses: tuple[tuple[str, str], ...]
    pruned_backups: tuple[Path, ...] = ()


def _parse_assignment(line: str) -> str | None:
    """返回赋值行声明的键名；注释、空行、非法行返回 None。"""
    match = _ASSIGNMENT_RE.match(line.lstrip("\ufeff").lstrip())
    return match.group(1) if match else None


def _assignments(lines: list[str]) -> dict[str, str]:
    """收集赋值行的键与原始值文本（同一键按 dotenv 语义以最后一次出现为准）。"""
    values: dict[str, str] = {}
    for line in lines:
        key = _parse_assignment(line)
        if key is None:
            continue
        values[key] = line.split("=", 1)[1] if "=" in line else ""
    return values


def _unquote(raw: str) -> str:
    """去掉值两侧成对的引号（dotenv 语义），不解析引号内的转义。"""
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value


def _is_blank_value(raw: str) -> bool:
    """判断赋值行右侧是否为空（含仅空白、`""`、`''`）。"""
    return _unquote(raw).strip() == ""


def _is_valid_fernet_key(raw: str) -> bool:
    """校验 Fernet key：44 字符 urlsafe-base64，解码后恰好 32 字节。"""
    value = _unquote(raw)
    if len(value) != 44:
        return False
    try:
        decoded = base64.b64decode(value.encode("ascii"), altchars=b"-_", validate=True)
    except ValueError:
        # base64 非法（binascii.Error）与非 ASCII（UnicodeEncodeError）都是 ValueError 子类
        return False
    return len(decoded) == 32


def _generate_urlsafe_secret() -> str:
    """通用密钥：43 字符 urlsafe 文本，供数据库/Redis/JWT 使用。"""
    return secrets.token_urlsafe(32)


def _generate_fernet_key() -> str:
    """Fernet 密钥：32 字节 urlsafe-base64（44 字符，含 `=`）。

    common/crypto.py 直接 `Fernet(key.encode())`，token_urlsafe(32) 的 43 字符
    不是合法 Fernet key（F-96 复审）。
    """
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")


_GENERATORS: dict[str, Callable[[], str]] = {
    FERNET_KEY_NAME: _generate_fernet_key,
}


def _generate_value(key: str) -> str:
    """按键选择生成器；未登记的密钥键走通用 urlsafe 文本。"""
    return _GENERATORS.get(key, _generate_urlsafe_secret)()


def _read_text(env_path: Path) -> str:
    """按 UTF-8 读取并保留原始换行（CRLF 不被转换成 LF）。"""
    try:
        return env_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EnvFileError(f"{env_path} 不是合法 UTF-8（{exc.reason}，字节偏移 {exc.start}）") from exc


def _detect_newline(content: str) -> str:
    """取文件使用的换行风格；含 CRLF 即按 CRLF 追加，保持逐字节兼容。"""
    return "\r\n" if "\r\n" in content else "\n"


def _backup_file(env_path: Path) -> Path:
    """备份原文件并校验内容一致；备份创建即为 0600，失败时清理半成品并抛 OSError。"""
    # 文件名用 UTC 时间戳只为避免覆盖历史备份，不是业务时间
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = env_path.with_name(f"{env_path.name}.bak.{stamp}")
    original = env_path.read_bytes()
    # O_EXCL 碰撞说明同时间戳备份已存在：直接抛出，绝不能把已存在的备份当半成品删除
    fd: int | None = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        # 直接用 0600 创建，避免 copy2 后补 chmod 的权限窗口
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(original)
            handle.flush()
            os.fsync(handle.fileno())
        if backup_path.read_bytes() != original:
            raise OSError("备份内容与原文件不一致")
    except BaseException:
        if fd is not None:
            os.close(fd)
        backup_path.unlink(missing_ok=True)
        raise
    return backup_path


def _script_backup_paths(env_path: Path) -> list[Path]:
    """只返回脚本生成的 `.env.bak.<UTC 时间戳>` 备份，避免误伤 `.env.bak.manual` 等手工备份。"""
    prefix = f"{env_path.name}.bak."
    paths = [
        path
        for path in env_path.parent.glob(f"{prefix}*")
        if _BACKUP_TIMESTAMP_RE.fullmatch(path.name.removeprefix(prefix))
    ]
    return sorted(paths)


def _prune_backups(env_path: Path, keep: int = BACKUP_KEEP) -> tuple[Path, ...]:
    """删除超出保留数量的旧备份；清理失败不阻断主流程，返回实际删除的路径。"""
    backups = _script_backup_paths(env_path)
    stale = backups[:-keep] if keep > 0 else backups
    removed: list[Path] = []
    for path in stale:
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError:
            # 清理失败只影响磁盘占用，不能阻断已成功的 env 写入
            continue
        removed.append(path)
    return tuple(removed)


def _atomic_write(env_path: Path, content: str) -> None:
    """同目录临时文件 + os.replace 原子写；newline="" 保证 CRLF 不被翻译。"""
    fd, tmp_name = tempfile.mkstemp(prefix=f"{env_path.name}.", suffix=".tmp", dir=env_path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, env_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def ensure_env(env_path: Path, *, backup_keep: int = BACKUP_KEEP) -> EnsureResult:
    """确保 env_path 含全部 REQUIRED_KEYS；只追加缺失键，既有内容逐字节保留。"""
    env_path = Path(env_path)
    existed = env_path.exists()
    original = _read_text(env_path) if existed else ""
    newline = _detect_newline(original)
    assignments = _assignments(original.splitlines())

    statuses: list[tuple[str, str]] = []
    missing_lines: list[str] = []
    for key, default in REQUIRED_KEYS.items():
        if key in assignments:
            raw = assignments[key]
            if _is_blank_value(raw):
                status = STATUS_EMPTY
            elif key == FERNET_KEY_NAME and not _is_valid_fernet_key(raw):
                status = STATUS_INVALID_FERNET
            else:
                status = STATUS_KEPT
            statuses.append((key, status))
            continue
        if default is None:
            value = _generate_value(key)
            statuses.append((key, "新生成"))
        else:
            value = default
            statuses.append((key, "默认值"))
        missing_lines.append(f"{key}={value}")

    if not missing_lines:
        return EnsureResult(
            env_path=env_path,
            created=False,
            changed=False,
            backup_path=None,
            statuses=tuple(statuses),
        )

    env_path.parent.mkdir(parents=True, exist_ok=True)
    # 原文件逐字节保留（含注释、空行、行尾）；缺失键按原文件换行风格追加到末尾
    content = original
    if content and not content.endswith(("\n", "\r")):
        content += newline
    content += "".join(f"{line}{newline}" for line in missing_lines)

    backup_path = _backup_file(env_path) if existed else None
    _atomic_write(env_path, content)
    pruned = _prune_backups(env_path, backup_keep) if backup_path is not None else ()
    return EnsureResult(
        env_path=env_path,
        created=not existed,
        changed=True,
        backup_path=backup_path,
        statuses=tuple(statuses),
        pruned_backups=pruned,
    )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """显式接收并校验 --env（当前仅 dev），不再静默忽略未知参数。"""
    parser = argparse.ArgumentParser(description="生成并补齐 .devcontainer/.env")
    parser.add_argument("--env", choices=["dev"], default="dev", help="目标环境（当前仅 dev）")
    return parser.parse_args(argv)


def _print_backup_policy(env_path: Path, pruned: tuple[Path, ...]) -> None:
    """输出备份保留策略，避免历史备份无限累积却无提示。"""
    backups = _script_backup_paths(env_path)
    if pruned:
        print(f"历史备份已清理 {len(pruned)} 个，当前保留 {len(backups)} 个（策略上限 {BACKUP_KEEP}）")
    elif backups:
        print(f"历史备份 {len(backups)} 个（策略：仅保留最近 {BACKUP_KEEP} 个）")


def main(root: Path | None = None, argv: Sequence[str] | None = None) -> int:
    """入口；root/argv 可注入（测试用临时目录与参数），None 时用仓库根与 sys.argv。"""
    # --env 由 argparse choices 校验（当前仅 dev），这里只需触发解析
    _parse_args(argv)
    base = Path(__file__).resolve().parents[2] if root is None else Path(root)
    env_path = base / ENV_RELATIVE_PATH

    try:
        result = ensure_env(env_path)
    except EnvFileError as exc:
        print(f"错误：{exc}，原文件未改动", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"错误：写入 {env_path} 失败（{exc.__class__.__name__}），原文件未改动", file=sys.stderr)
        return 1

    for key, status in result.statuses:
        print(f"  {key}: {status}")

    invalid = tuple((key, status) for key, status in result.statuses if status == STATUS_INVALID_FERNET)
    hint = "python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'"
    for key, _status in invalid:
        print(
            f"警告：{key} 已存在但不是合法 Fernet key（需 44 字符 urlsafe-base64），请手工替换；脚本不会覆盖或删除原值",
            file=sys.stderr,
        )
        print(f"  生成命令：{hint}", file=sys.stderr)
    exit_code = 1 if invalid else 0

    if not result.changed:
        suffix = "（存在需人工处理的键，见上方警告）" if invalid else ""
        print(f"\n{env_path} 未写入、未备份{suffix}")
        _print_backup_policy(env_path, result.pruned_backups)
        return exit_code

    if result.backup_path is not None:
        print(f"\n原文件已备份：{result.backup_path}")
    _print_backup_policy(env_path, result.pruned_backups)
    print(f"已写入 {env_path}")
    print("（.gitignore 已忽略该文件，不会入库；删除后重新生成会导致既有数据卷密码错位，请妥善保管）")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
