"""回测 API：任务创建 / 列表 / 详情 / 报告 / 权益曲线 / 取消 / 参数扫描。

任务创建只入队并立即返回 run_id；执行由 backtest_worker 进程完成。
报告摘要落 PG，成交明细落 backtest_trades，权益曲线落 Parquet。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...common.errors import ValidationError
from ..application.backtest_service import (
    BacktestJobSpec,
    create_run,
    enqueue,
    fail_run,
    load_inputs,
    read_progress,
    request_cancel,
)
from ..application.strategy_service import get_strategy, record_audit
from ..infrastructure.backtest.backtest_store import load_equity_curve
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import BacktestRun, BacktestTrade
from ..infrastructure.scanner import grid_scan
from .auth import CurrentUser

router = APIRouter(prefix="/api/backtest", tags=["backtest"])


class JobRequest(BaseModel):
    """创建回测任务请求。"""

    symbols: list[str] = Field(min_length=1)
    interval: str = "day"
    params: dict[str, Any] = Field(default_factory=dict)
    risk_per_trade_pct: Decimal = Decimal("0.01")
    stop_multiplier: Decimal = Decimal("2")
    initial_capital: Decimal = Decimal("1000000")
    strategy_id: str | None = None
    strategy_version: int | None = None
    signal_intervals: list[str] = Field(default_factory=list)
    execution_interval: str = "1m"


class ScanRequest(JobRequest):
    """参数扫描请求（最多 2 个参数；同步执行，异步扫描后续补）。"""

    grid: dict[str, list[Any]] = Field(min_length=1)


def _is_admin(user: CurrentUser) -> bool:
    return user.role == "admin"


def _can_see(run: BacktestRun, user: CurrentUser) -> bool:
    return _is_admin(user) or run.owner_id == user.id


@router.post("/jobs", status_code=202)
async def create_job(req: JobRequest, user: CurrentUser) -> dict[str, object]:
    """创建后台回测任务；立即返回 run_id，前端轮询状态/进度。"""
    try:
        raw = req.model_dump(mode="json")
        if req.strategy_id:
            if not _is_admin(user):
                raise HTTPException(
                    status_code=422,
                    detail="当前版本仅管理员可回测用户策略；多用户沙箱尚未开放",
                )
            if not req.signal_intervals:
                raise HTTPException(status_code=422, detail="用户策略回测必须选择至少一个信号周期")
            strategy = await get_strategy(
                req.strategy_id, owner_id=user.id, is_admin=_is_admin(user)
            )
            version = next(
                (item for item in strategy["versions"] if item["version"] == req.strategy_version),
                None,
            )
            if version is None:
                raise ValidationError(f"策略 {req.strategy_id} 不存在版本 {req.strategy_version}")
            raw["strategy_code"] = version["code"]
            raw["strategy_name"] = strategy.get("name", "")
            raw["strategy_version"] = version["version"]
            raw["params"] = req.params or version.get("params") or {}
            raw["signal_intervals"] = req.signal_intervals
            raw["execution_interval"] = req.execution_interval
        spec = BacktestJobSpec.from_dict(raw)
        run_id = await create_run(spec, owner_id=user.id)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        await enqueue(run_id)
    except Exception as exc:  # noqa: BLE001 - 入队失败必须让任务可见地失败
        await fail_run(run_id, f"回测任务入队失败：{exc}")
        raise HTTPException(status_code=503, detail="回测队列不可用，请稍后重试") from exc
    await record_audit("backtest.create", user.username, {"run_id": run_id})
    return {"run_id": run_id, "status": "PENDING"}


@router.post("/scan")
async def create_scan(req: ScanRequest, user: CurrentUser) -> dict[str, Any]:
    """参数扫描（同步）；后续可复用任务队列拆成多个子任务。"""
    if not _is_admin(user):
        raise HTTPException(status_code=422, detail="当前版本仅管理员可使用参数扫描")
    if req.strategy_id:
        raise HTTPException(status_code=422, detail="参数扫描暂只支持内置趋势策略")
    try:
        spec = BacktestJobSpec.from_dict(req.model_dump(mode="json"))
        spec.validate()
        config, bars, instruments = load_inputs(spec)
        results = grid_scan(config, bars, instruments, req.grid, max_params=2)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "grid": {k: [str(v) for v in vs] for k, vs in req.grid.items()},
        "results": [
            {
                "params": {k: str(v) for k, v in r.params.items()},
                "total_return_pct": r.total_return_pct,
                "max_drawdown_pct": r.max_drawdown_pct,
                "sharpe": r.sharpe,
                "round_trips": r.round_trips,
            }
            for r in results
        ],
    }


@router.get("/runs")
async def list_runs(
    user: CurrentUser, limit: int = Query(default=20, ge=1, le=200)
) -> dict[str, Any]:
    async with database.session() as session:
        stmt = select(BacktestRun).order_by(BacktestRun.created_at.desc()).limit(limit)
        if not _is_admin(user):
            stmt = stmt.where(BacktestRun.owner_id == user.id)
        result = await session.execute(stmt)
        runs = result.scalars().all()
        items: list[dict[str, Any]] = []
        for run in runs:
            progress = (
                await read_progress(run.run_id, run.progress)
                if run.status == "RUNNING"
                else run.progress
            )
            items.append(_run_summary(run, progress))
        return {"runs": items}


@router.get("/runs/{run_id}")
async def get_run(run_id: str, user: CurrentUser) -> dict[str, Any]:
    async with database.session() as session:
        run = (
            await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))
        ).scalar_one_or_none()
        if run is None or not _can_see(run, user):
            raise HTTPException(status_code=404, detail=f"回测任务 {run_id} 不存在")
        progress = (
            await read_progress(run.run_id, run.progress)
            if run.status == "RUNNING"
            else run.progress
        )
        return _run_summary(run, progress)


@router.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str, user: CurrentUser) -> dict[str, Any]:
    async with database.session() as session:
        run = (
            await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))
        ).scalar_one_or_none()
        if run is None or not _can_see(run, user):
            raise HTTPException(status_code=404, detail=f"回测任务 {run_id} 不存在")
    try:
        status = await request_cancel(run_id)
    except ValidationError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"run_id": run_id, "status": status}


@router.get("/reports/{run_id}")
async def get_report(run_id: str, user: CurrentUser) -> dict[str, Any]:
    async with database.session() as session:
        run = (
            await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))
        ).scalar_one_or_none()
        if run is None or not _can_see(run, user):
            raise HTTPException(status_code=404, detail=f"回测任务 {run_id} 不存在")
        trades_result = await session.execute(
            select(BacktestTrade).where(BacktestTrade.run_pk == run.id).order_by(BacktestTrade.ts)
        )
        trades = [
            {
                "symbol": t.symbol,
                "contract": t.contract,
                "direction": t.direction,
                "offset": t.offset,
                "quantity": str(t.quantity),
                "price": str(t.price),
                "commission": str(t.commission),
                "pnl": str(t.pnl) if t.pnl is not None else None,
                "ts": t.ts.isoformat(),
            }
            for t in trades_result.scalars().all()
        ]
        return {
            "run_id": run.run_id,
            "status": run.status,
            "error": run.error,
            "report": run.report,
            "trades": trades,
        }


@router.get("/runs/{run_id}/equity")
async def get_equity(
    run_id: str,
    user: CurrentUser,
    max_points: int = Query(default=2000, ge=100, le=20000),
) -> dict[str, Any]:
    """权益曲线（Parquet 读取 + 等距降采样）。"""
    async with database.session() as session:
        run = (
            await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))
        ).scalar_one_or_none()
        if run is None or not _can_see(run, user):
            raise HTTPException(status_code=404, detail=f"回测任务 {run_id} 不存在")
        points = load_equity_curve(run_id, max_points=max_points)
        # 兼容 M4-0 的同步报告（曲线还在 report JSONB 里）
        if not points and run.report:
            legacy = run.report.get("equity_curve") or []
            points = list(legacy)[-max_points:]
        return {"run_id": run_id, "points": points}


def _run_summary(run: BacktestRun, progress: int) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "owner_id": run.owner_id,
        "strategy_id": run.strategy_id,
        "param_version": run.param_version,
        "universe": run.universe,
        "interval_minutes": run.interval_minutes,
        "status": run.status,
        "progress": progress,
        "retry_count": run.retry_count,
        "error": run.error,
        "created_at": run.created_at.isoformat(),
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }


__all__ = ["router"]
