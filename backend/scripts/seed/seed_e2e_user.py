"""E2E 测试用户播种（幂等）：创建/重置专用登录账号。

用法（app 容器内）：
    PYTHONPATH=src E2E_USERNAME=e2e_admin E2E_PASSWORD=e2e_admin_123456 \
        python3 scripts/seed/seed_e2e_user.py
    E2E_DELETE=1 ...  # 删除该账号（脚本自建的临时账号收尾用）

只操作 E2E_USERNAME 指定的账号，不碰现有 web_users。
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from sqlalchemy import delete as sql_delete
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.trading.infrastructure.backtest.backtest_store import equity_path
from futures_trading.trading.infrastructure.persistence.database import database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    BacktestRun,
    BacktestTrade,
    WebUser,
)


async def main() -> None:
    username = os.environ.get("E2E_USERNAME", "e2e_admin")
    password = os.environ.get("E2E_PASSWORD", "e2e_admin_123456")
    delete = os.environ.get("E2E_DELETE") == "1"
    async with database.session() as session:
        user = (await session.execute(select(WebUser).where(WebUser.username == username))).scalars().one_or_none()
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
        if user is None:
            session.add(WebUser(username=username, password_hash=hash_password(password), role="admin"))
            action = "created"
        else:
            user.password_hash = hash_password(password)
            user.role = "admin"
            action = "updated"
    print(f"E2E user {action}: {username}")


if __name__ == "__main__":
    asyncio.run(main())
