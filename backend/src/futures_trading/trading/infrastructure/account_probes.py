"""账号运行态端口的默认基础设施实现（G-08-C）。

``RetainedProbePort`` 的默认适配器：读取 trade_gateway 写入的柜台持仓快照
（Redis）与本地 ``strategy_order_intents`` 的活动 CLOSE 意图。行为与被替换的
``account_runtime._load_broker_position_ids`` / ``_load_pending_ids`` 完全一致；
account 域不再 import execution / strategy application。

组合根可注入自定义实现（processes）；未注入时 account 运行态使用本默认实现，
保证 stdout/测试与生产使用同一快照/新鲜度口径。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select

from ...common.account_ports import (
    INTENT_ACTIVE_STATUSES,
    ONLINE_INSTANCE_STATUSES,
    BrokerPositionProbeResult,
)
from ...common.broker_snapshot import (
    read_broker_position_snapshot,
    snapshot_is_fresh,
)
from ...common.types import ZERO
from .persistence.database import Database
from .persistence.database import database as default_database
from .persistence.models import StrategyInstance, StrategyOrderIntent


class DefaultRetainedProbe:
    """默认运行态探针（柜台快照 + 本地活动减仓 intent）。

    ``database`` / ``broker_reader`` 仅用于测试注入；生产使用模块默认值，口径
    与迁移前 ``account_runtime`` 完全一致。
    """

    def __init__(
        self,
        *,
        database: Database | None = None,
        broker_reader: Callable[..., Any] = read_broker_position_snapshot,
    ) -> None:
        self._database = database or default_database
        self._broker_reader = broker_reader

    async def broker_position_probe(self, account_ids: Sequence[int]) -> BrokerPositionProbeResult:
        """柜台持仓快照确认有敞口的账号 + 快照是否完整可用。

        ``complete`` 表示快照 ok/新鲜且覆盖全部账号。快照缺失或不可用只说明
        “无法确认无持仓”，不作为 retained 证据（W-MA 修订），否则 inactive
        无快照账号会被误判为可能有持仓并持续启动 CTP 会话。
        """
        if not account_ids:
            return BrokerPositionProbeResult(frozenset(), True)
        rows_by_account, checked_at, ok, _available, error = await self._broker_reader(sorted(account_ids))
        if error is not None or not ok or not snapshot_is_fresh(checked_at):
            return BrokerPositionProbeResult(frozenset(), False)
        hit: set[int] = set()
        for account_id, rows in rows_by_account.items():
            for row in rows:
                try:
                    quantity = Decimal(str(row.get("Position", "0") or "0"))
                except (InvalidOperation, ValueError):
                    # 行数据非法时整批不可信，不能少计后当成“无持仓”。
                    return BrokerPositionProbeResult(frozenset(), False)
                if quantity > ZERO:
                    hit.add(int(account_id))
        # 缺快照的账号无法确认敞口，但也不能因此反向保留（见 docstring）。
        missing = set(account_ids) - set(rows_by_account)
        return BrokerPositionProbeResult(frozenset(hit), not missing)

    async def pending_close_intent_ids(self, account_ids: Sequence[int]) -> set[int]:
        """待执行减仓意图（实例在线）。

        W-MA-A/B 裁决：切换时旧账号 OPEN intent 一律取消，只有 ``action=CLOSE``
        需要 retained 通道继续执行；因此这里只算减仓意图。STOPPED 实例的活动
        intent 由停止路径取消，不算 retained。
        """
        if not account_ids:
            return set()
        async with self._database.session() as session:
            rows = (
                (
                    await session.execute(
                        select(StrategyOrderIntent.account_id)
                        .join(
                            StrategyInstance,
                            StrategyInstance.instance_id == StrategyOrderIntent.instance_id,
                        )
                        .where(
                            StrategyOrderIntent.account_id.in_(sorted(account_ids)),
                            StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
                            StrategyOrderIntent.action == "CLOSE",
                            StrategyInstance.status.in_(ONLINE_INSTANCE_STATUSES),
                        )
                        .distinct()
                    )
                )
                .scalars()
                .all()
            )
        return {int(value) for value in rows if value is not None}


__all__ = ["DefaultRetainedProbe"]
