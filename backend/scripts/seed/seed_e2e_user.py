"""E2E 测试用户播种（幂等）：创建/重置/删除专用登录账号。

用法（app 容器内）：
    # 创建/重置：必须显式提供账号与强口令（≥12 字符，非默认/纯用户名/全数字）
    PYTHONPATH=src E2E_USERNAME=<account> E2E_PASSWORD='<strong-secret>' \
        python3 scripts/seed/seed_e2e_user.py
    # 删除：只需账号；E2E_DELETE=1
    PYTHONPATH=src E2E_USERNAME=<account> E2E_DELETE=1 \
        python3 scripts/seed/seed_e2e_user.py

执行守卫（F-106，fail-closed）：
- 不再提供默认账号/默认口令；缺失或空值直接非 0 退出。
- 库守卫默认只允许测试库（库名含 `_test` / `e2e`）；本机 `autotrade`
  等非测试库必须显式设置 `E2E_ALLOW_DB=<当前库名>` 才允许执行。
- 只操作 `E2E_USERNAME` 指定的 **e2e_ 前缀**账号；传入或已存在的非 e2e_ 前缀
  真实用户一律拒绝，绝不覆盖密码、角色或删除账号。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

from sqlalchemy import delete as sql_delete
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.common.settings import settings
from futures_trading.trading.application.strategy_service import seed_default_strategy
from futures_trading.trading.infrastructure.backtest.backtest_store import equity_path
from futures_trading.trading.infrastructure.persistence.database import database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    BacktestRun,
    BacktestTrade,
    WebUser,
)

MIN_PASSWORD_LENGTH = 12
E2E_USERNAME_PREFIX = "e2e_"

# 已知默认/常见弱口令（含历史 E2E 默认口令）；比较前统一转小写。
KNOWN_WEAK_PASSWORDS = frozenset(
    {
        "e2e_admin_123456",
        "password",
        "password123",
        "123456789012",
        "qwertyuiop123",
        "admin123456789",
    }
)


class SeedGuardError(RuntimeError):
    """E2E 播种守卫拒绝执行（凭据缺失/弱口令/非测试库）。"""


def validate_e2e_username(username: str) -> None:
    """E2E 账号必须以 e2e_ 开头；防止误重置/删除真实用户。"""
    if not username.startswith(E2E_USERNAME_PREFIX):
        raise SeedGuardError(
            f"E2E_USERNAME 必须以 {E2E_USERNAME_PREFIX} 开头（当前：{username}），"
            "拒绝覆盖/删除真实账号"
        )


def read_e2e_username(environ: Mapping[str, str]) -> str:
    """读取必填的 E2E_USERNAME，并强制 e2e_ 前缀；不再提供默认账号。"""
    username = (environ.get("E2E_USERNAME") or "").strip()
    if not username:
        raise SeedGuardError("必须显式设置 E2E_USERNAME（不再提供默认 E2E 管理员账号）")
    validate_e2e_username(username)
    return username


def validate_e2e_password(username: str, password: str) -> None:
    """校验 E2E 口令强度；最低要求可通过下方单测稳定复现。"""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SeedGuardError(f"E2E_PASSWORD 至少 {MIN_PASSWORD_LENGTH} 个字符")
    lowered = password.lower()
    if lowered in KNOWN_WEAK_PASSWORDS:
        raise SeedGuardError("E2E_PASSWORD 命中已知默认弱口令，拒绝使用")
    if lowered == username.lower():
        raise SeedGuardError("E2E_PASSWORD 不能与 E2E_USERNAME 相同")
    if password.isdigit():
        raise SeedGuardError("E2E_PASSWORD 不能是纯数字")
    if len(set(password)) == 1:
        raise SeedGuardError("E2E_PASSWORD 不能是单一重复字符")


def read_e2e_password(username: str, environ: Mapping[str, str]) -> str:
    """读取并校验必填的 E2E_PASSWORD；不再提供默认口令。"""
    password = environ.get("E2E_PASSWORD") or ""
    if not password.strip():
        raise SeedGuardError("必须显式设置 E2E_PASSWORD（不再提供默认口令）")
    validate_e2e_password(username, password)
    return password


def parse_database_name(database_url: str) -> str:
    """从数据库 URL 提取库名；返回值不含凭据部分。"""
    return database_url.rsplit("/", 1)[-1].split("?", 1)[0].strip()


def validate_database_allowed(database_url: str, allow_db: str | None) -> str:
    """库守卫：默认只允许测试/E2E 库，或显式 E2E_ALLOW_DB 精确授权。"""
    db_name = parse_database_name(database_url)
    if not db_name:
        raise SeedGuardError("无法从 DATABASE_URL 解析库名，拒绝执行")
    lowered = db_name.lower()
    if "_test" in lowered or "e2e" in lowered:
        return db_name
    allowed = (allow_db or "").strip()
    if allowed and allowed == db_name:
        return db_name
    raise SeedGuardError(
        f"拒绝在非测试库 {db_name} 上运行 E2E 播种；"
        "仅允许库名含 _test/e2e 的测试库，或显式设置 E2E_ALLOW_DB=<库名>"
    )


async def main() -> None:
    username = read_e2e_username(os.environ)
    delete = os.environ.get("E2E_DELETE") == "1"
    password = None if delete else read_e2e_password(username, os.environ)
    validate_database_allowed(settings.database_url, os.environ.get("E2E_ALLOW_DB"))

    async with database.session() as session:
        user = (await session.execute(select(WebUser).where(WebUser.username == username))).scalars().one_or_none()
        if user is not None:
            # 双保险：即使环境变量被绕过，也不允许命中库里的真实用户。
            validate_e2e_username(user.username)
        if delete:
            if user is None:
                print(f"E2E user not found: {username}")
                return
            runs = (
                await session.execute(select(BacktestRun).where(BacktestRun.owner_id == user.id))
            ).scalars().all()
            for run in runs:
                await session.execute(sql_delete(BacktestTrade).where(BacktestTrade.run_pk == run.id))
                await session.delete(run)
                Path(equity_path(run.run_id)).unlink(missing_ok=True)
                shutil.rmtree(Path(equity_path(run.run_id)).parent, ignore_errors=True)
            await session.execute(sql_delete(AuditLog).where(AuditLog.actor == username))
            await session.delete(user)
            print(f"E2E user deleted: {username} (runs={len(runs)})")
            return
        assert password is not None  # delete 分支已在上面返回
        if user is None:
            user = WebUser(username=username, password_hash=hash_password(password), role="admin")
            session.add(user)
            await session.flush()
            action = "created"
        else:
            user.password_hash = hash_password(password)
            user.role = "admin"
            action = "updated"
        # B7 / R-22 INV-S08：E2E 账号与 create_user/bootstrap 共用同一 seed 服务；
        # 已 seed 且副本被删除时不会重建（seed 函数内保证）。
        await seed_default_strategy(session, user, actor_name=username)
    print(f"E2E user {action}: {username}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except SeedGuardError as exc:
        print(f"seed_e2e_user 拒绝执行：{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
