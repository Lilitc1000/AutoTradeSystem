"""M4-F-2 长时间 SHADOW soak：多实例、无交易、自动清理。

用法（app 容器内，DATABASE_URL 已注入；从仓库根执行）：
    cd backend && PYTHONPATH=src python3 scripts/oneoff/soak_m4f2.py --hours 24 --instances 2

只创建 SHADOW 实例，不连接 CTP、不产生订单；到期自动停止并删除临时用户。
日志默认 /tmp/m4f2_soak.log。若进程被 SIGKILL，临时用户会保留，需要手工清理。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import signal
import time
from datetime import UTC, datetime

from sqlalchemy import delete, select

from futures_trading.trading.application import strategy_service, user_service
from futures_trading.trading.infrastructure.persistence.database import database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    StrategyInstance,
    StrategyLog,
    WebUser,
)

CODE = """
from futures_trading.strategy_sdk import Strategy, Context, Bar

class Soak(Strategy):
    name = "m4f2-soak"
    supported_intervals = ("15m",)

    def on_bar(self, ctx: Context, bar: Bar) -> None:
        pass
"""


def log(message: str) -> None:
    stamp = datetime.now(UTC).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp} {message}", flush=True)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=float, default=24.0)
    parser.add_argument("--instances", type=int, default=2)
    parser.add_argument("--interval", type=int, default=120, help="状态采样秒数")
    args = parser.parse_args()

    suffix = secrets.token_hex(4)
    username = f"soak_m4f2_{suffix}"
    user = await user_service.create_user(
        username=username,
        password=secrets.token_urlsafe(18),
        role="user",
        actor_name="m4f2-soak",
    )
    uid = int(user["id"])
    instance_ids: list[str] = []
    deadline = time.monotonic() + max(0.1, args.hours) * 3600
    try:
        strategy = await strategy_service.create_strategy(
            name="M4-F-2 soak",
            code=CODE,
            owner_id=uid,
            is_admin=False,
        )
        sid = str(strategy["strategy_id"])
        for symbol in ("rb", "hc")[: max(1, min(args.instances, 2))]:
            instance = await strategy_service.create_instance(
                sid,
                version=1,
                subscriptions=[f"{symbol}@15m"],
                mode="SHADOW",
                owner_id=uid,
                is_admin=False,
            )
            instance_ids.append(str(instance["instance_id"]))
        for instance_id in instance_ids:
            await strategy_service.start_instance(
                instance_id,
                actor_id=uid,
                actor_name=username,
                is_admin=False,
            )
        log(f"started user={username} instances={instance_ids}")

        while time.monotonic() < deadline:
            async with database.session() as session:
                rows = (
                    await session.execute(
                        select(StrategyInstance).where(
                            StrategyInstance.instance_id.in_(instance_ids)
                        )
                    )
                ).scalars().all()
            states = [
                {
                    "id": row.instance_id,
                    "status": row.status,
                    "daily_pnl": str(row.daily_pnl),
                    "last_error": row.last_error,
                }
                for row in rows
            ]
            log(f"states {json.dumps(states, ensure_ascii=False)}")
            await asyncio.sleep(max(10, args.interval))
    finally:
        for instance_id in instance_ids:
            try:
                await strategy_service.stop_instance(
                    instance_id,
                    actor_id=uid,
                    actor_name=username,
                    is_admin=False,
                )
            except Exception as exc:  # noqa: BLE001 - 清理尽力而为
                log(f"stop {instance_id} failed: {exc}")
        async with database.session() as session:
            await session.execute(delete(StrategyLog).where(StrategyLog.instance_id.in_(instance_ids)))
            await session.execute(
                delete(AuditLog).where(
                    (AuditLog.actor.in_(["m4f2-soak", username]))
                    | (AuditLog.detail["username"].astext == username)
                )
            )
        async with database.session() as session:
            admin = (
                await session.execute(
                    select(WebUser).where(WebUser.role == "admin").order_by(WebUser.id)
                )
            ).scalars().first()
        if admin is not None:
            try:
                await user_service.delete_user(uid, actor_id=admin.id, actor_name="m4f2-soak")
            except Exception as exc:  # noqa: BLE001
                log(f"delete user failed: {exc}")
        log("cleanup done")


def _handle_signal(_signum: int, _frame: object) -> None:
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    asyncio.run(main())
