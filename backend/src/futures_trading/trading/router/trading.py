"""交易域 API 聚合器（G-01-E1）：按资源域 include 子路由。

G-01-E1 起 ``trading.py`` 只保留 prefix/tags 与 include 顺序，端点、DTO 与
业务 helper 全部下沉到同目录资源子模块（settlements / positions / orders /
trades / account_summary / reconciliation / heartbeat）。

子路由自身不设 prefix/tags/dependencies：path 前缀与 tags 由本聚合器继承，
鉴权仍由 ``api_dashboard`` 在 include 聚合器时统一挂载，避免双层鉴权。
``/settlements/equity-curve`` 必须在 ``/settlements/{settlement_id}`` 之前
注册（见 settlements 子路由内部顺序），本聚合器保持子路由间 include 顺序稳定。
"""

from __future__ import annotations

from fastapi import APIRouter

from . import (
    account_summary,
    heartbeat,
    order_amend,
    orders,
    positions,
    reconciliation,
    settlement_imports,
    settlement_observability,
    settlements,
    trades,
)

# 子 router 用相对路径，path 前缀与 tags 由父 router include 时继承
# （避免双重 /api/trading）。
router = APIRouter(prefix="/api/trading", tags=["trading"])
router.include_router(settlement_imports.router)
router.include_router(settlements.router)
router.include_router(settlement_observability.router)
router.include_router(positions.router)
router.include_router(orders.router)
router.include_router(order_amend.router)
router.include_router(trades.router)
router.include_router(account_summary.router)
router.include_router(reconciliation.router)
router.include_router(heartbeat.router)
