"""回测 API：任务创建 / 列表 / 详情 / 报告 / 权益曲线 / 取消 / 参数扫描。

任务创建只入队并立即返回 run_id；执行由 backtest_worker 进程完成。
报告摘要落 PG，成交明细落 backtest_trades，权益曲线落 Parquet。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Literal, cast

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from ...common.errors import ValidationError
from ..application.roll import DEFAULT_ROLL_ADJUST
from ..application.settlement import CostProfileError
from ..application.strategy import get_default_strategy, get_strategy, record_audit
from ..application.strategy.backtest.backtest_service import (
    BacktestJobSpec,
    build_job_cost_model,
    create_run,
    enqueue,
    fail_run,
    read_progress,
    request_cancel,
)
from ..application.strategy.backtest.scan import (
    ScanRequestError,
    normalize_scan,
)
from ..application.strategy.backtest.scan_dispatch import submit_scan
from ..application.strategy.backtest.scan_ir import normalize_ir_scan
from ..domain.service.cost_model import cost_model_to_snapshot
from ..domain.strategy_contract import StrategyContractViolation
from ..infrastructure.backtest.backtest_store import load_equity_curve
from ..infrastructure.backtest.timeline_store import load_timeline
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import BacktestRun, BacktestTrade, WebUser
from .auth import CurrentUser

router = APIRouter(prefix="/api/backtest", tags=["backtest"])


class RiskLimitsRequest(BaseModel):
    """回测风控软阈值（规则不可关闭；仅在 (0, 1] 内调阈值）。

    默认值必须与 domain.service.risk_engine.RiskLimits 一致；研究/PDF 对齐
    探针可传 1.0 近似停用熔断（组合回撤/实例回撤/日亏规则仍执行，但阈值不可达）。
    """

    daily_loss_limit_pct: Decimal = Field(default=Decimal("0.02"), gt=0, le=1)
    slice_drawdown_limit_pct: Decimal = Field(default=Decimal("0.15"), gt=0, le=1)
    portfolio_drawdown_limit_pct: Decimal = Field(default=Decimal("0.10"), gt=0, le=1)


class JobRequest(BaseModel):
    """创建回测任务请求。"""

    symbols: list[str] = Field(min_length=1)
    interval: str = "day"
    params: dict[str, Any] = Field(default_factory=dict)
    risk_per_trade_pct: Decimal = Decimal("0.01")
    stop_multiplier: Decimal = Decimal("2")
    initial_capital: Decimal = Decimal("1000000")
    risk_limits: RiskLimitsRequest | None = None
    strategy_id: str | None = None
    strategy_version: int | None = None
    signal_intervals: list[str] = Field(default_factory=list)
    execution_interval: str = "1m"
    # R-11.3：可选自然日区间（ISO date）；空 = 全部历史，与旧行为一致。
    start_date: date | None = None
    end_date: date | None = None
    # 指标序列后复权口径；默认 ratio 与引擎一致。非法值由 Pydantic
    # 在请求入口直接 422（不进入任务创建）。Literal 值必须与
    # application/roll/book.py::ROLL_ADJUST_MODES 一致——Pydantic 需要静态
    # Literal，mypy 不支持 `Literal[*tuple]`，由 test_backtest_router 守护。
    roll_adjust: Literal["difference", "ratio", "none"] = DEFAULT_ROLL_ADJUST
    # 预热：仅 CODE 回测；start_date 前加载 N 根已闭合信号 bar 供 ctx.bars，
    # 不触发 on_bar/不参与撮合。默认 0 保持旧结果可复现。
    warmup_bars: int = Field(default=0, ge=0, le=1000)


class ScanRequest(BaseModel):
    """参数扫描请求（多信号周期 × 参数网格 × 单执行周期；同步执行）。

    独立于 ``JobRequest``：不使用单值 ``interval``，``signal_intervals`` 与
    ``execution_interval`` 必填；``extra="forbid"`` 让带 ``interval`` 的旧请求
    直接 422，不保留隐式回退/双路径（INV-B3-11）。
    """

    model_config = ConfigDict(extra="forbid")

    symbols: list[str] = Field(min_length=1)
    signal_intervals: list[str] = Field(default_factory=list)
    execution_interval: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    grid: dict[str, list[Any]] = Field(default_factory=dict)
    initial_capital: Decimal = Decimal("1000000")
    risk_per_trade_pct: Decimal = Decimal("0.01")
    stop_multiplier: Decimal = Decimal("2")
    strategy_id: str | None = None
    strategy_version: int | None = None
    start_date: date | None = None
    end_date: date | None = None
    # B-5：指标序列后复权口径（与 JobRequest 同枚举）；默认 ratio 与引擎一致，
    # 非法值由 Pydantic 在请求入口直接 422。Literal 值来源同 JobRequest。
    roll_adjust: Literal["difference", "ratio", "none"] = DEFAULT_ROLL_ADJUST


def _is_admin(user: CurrentUser) -> bool:
    return user.role == "admin"


def _can_see(run: BacktestRun, user: CurrentUser) -> bool:
    return _is_admin(user) or run.owner_id == user.id


def _error(status_code: int, code: str, message: str, **context: object) -> HTTPException:
    """新端点统一错误体（§8.1.1）：detail={code,message,context}。"""
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, "context": dict(context)},
    )


async def _requested_strategy(user: CurrentUser, strategy_id: str | None) -> dict[str, Any]:
    """显式 strategy_id 或当前用户默认 CODE 策略；都没有则 422。"""
    if strategy_id:
        return await get_strategy(strategy_id, owner_id=user.id, is_admin=_is_admin(user))
    default = await get_default_strategy(owner_id=user.id)
    if default is None:
        raise _error(
            422,
            "STRATEGY_REQUIRED",
            "请选择策略；当前用户没有默认策略",
        )
    return cast(dict[str, Any], default)


def _requested_version(strategy: dict[str, Any], requested: int | None) -> dict[str, Any]:
    """取策略版本；未指定时用 current_version（C19）。"""
    versions = strategy.get("versions") or []
    version_number = requested
    if version_number is None:
        version_number = strategy.get("current_version")
        if version_number is None:
            version_number = max((int(item["version"]) for item in versions), default=None)
        if version_number is None:
            raise ValidationError(f"策略 {strategy.get('strategy_id')} 没有可用版本")
    version = next((item for item in versions if item["version"] == version_number), None)
    if version is None:
        raise ValidationError(f"策略 {strategy.get('strategy_id')} 不存在版本 {version_number}")
    return cast(dict[str, Any], version)


@router.post("/jobs", status_code=202)
async def create_job(req: JobRequest, user: CurrentUser) -> dict[str, object]:
    """创建后台回测任务；立即返回 run_id，前端轮询状态/进度。"""
    try:
        raw = req.model_dump(mode="json")
        strategy = await _requested_strategy(user, req.strategy_id)
        version = _requested_version(strategy, req.strategy_version)
        strategy_id = str(strategy["strategy_id"])
        # 硬切换：LEGACY/NULL 版本只读，不能重跑回测；IR 版本
        # 由 IR 引擎执行；CODE 由 StrategyRuntime 执行，不回退其它策略类型。
        kind = version.get("kind")
        if kind not in ("IR", "CODE") or not version.get("runnable"):
            raise _error(
                422,
                "LEGACY_BACKTEST_READONLY",
                "历史策略版本只读，不能重跑回测；请迁移为 IR 或 CODE 版本",
                strategy_id=strategy_id,
                strategy_version=version.get("version"),
                kind=kind,
            )
        raw["strategy_id"] = strategy_id
        raw["strategy_kind"] = kind
        raw["strategy_name"] = strategy.get("name", "")
        raw["strategy_version"] = version["version"]
        raw["params"] = req.params or version.get("params") or {}
        if kind == "IR":
            # IR 的 universe/timeframes/execution 以冻结快照为准（INV-PLAN-03）；
            # 请求里的 symbols/signal_intervals 不允许改写执行调度。
            plan = version.get("plan") or {}
            timeframes = plan.get("timeframes") if isinstance(plan, dict) else None
            universe = plan.get("universe") if isinstance(plan, dict) else None
            raw["plan"] = plan
            raw["ir"] = version.get("ir")
            raw["plan_hash"] = version.get("plan_hash")
            raw["compiled_hash"] = version.get("compiled_hash")
            if isinstance(universe, dict) and universe.get("symbols"):
                raw["symbols"] = list(universe["symbols"])
            if isinstance(timeframes, dict):
                evaluation = list(timeframes.get("evaluation") or [])
                raw["signal_intervals"] = evaluation
                raw["execution_interval"] = str(timeframes.get("execution") or "1m")
                # BacktestRun.interval_minutes 只作展示；IR 以最短评估周期为准。
                if evaluation:
                    raw["interval"] = str(evaluation[0])
        else:
            if not req.signal_intervals:
                raise _error(
                    422,
                    "IR_INVALID",
                    "CODE 版本回测必须选择至少一个信号周期",
                    strategy_id=strategy_id,
                )
            raw["strategy_code"] = version["code"]
            raw["signal_intervals"] = req.signal_intervals
            raw["execution_interval"] = req.execution_interval
        spec = BacktestJobSpec.from_dict(raw)
        run_id = await create_run(spec, owner_id=user.id, enforce_quota=not _is_admin(user))
    except StrategyContractViolation as exc:
        raise _error(exc.status_code, exc.code, exc.message, path=exc.path, **exc.context) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        await enqueue(run_id)
    except Exception as exc:
        await fail_run(run_id, f"回测任务入队失败：{exc}")
        raise HTTPException(status_code=503, detail="回测队列不可用，请稍后重试") from exc
    await record_audit("backtest.create", user.username, {"run_id": run_id})
    return {"run_id": run_id, "status": "PENDING"}


@router.post("/scan")
async def create_scan(req: ScanRequest, user: CurrentUser) -> dict[str, Any]:
    """策略参数扫描（同步，多信号周期/参数网格；CODE 与 IR 分流）。

    扫描按 ``strategy_id + strategy_version`` 取版本：CODE 在 bwrap 内用
    ``StrategyRuntime`` 跑候选；IR 在 ``backtest_worker`` 内直接跑
    ``IrBacktestEngine``（不执行用户代码、不建沙箱）。IR 的品种/周期以版本
    PLAN 冻结快照为准，请求与 PLAN 不一致 422；LEGACY/NULL 只读 422。
    未传 ``strategy_id`` 时使用当前用户默认策略。日期范围与回测任务共用语义
    （自然日含起止，空 = 全部历史）；候选线性执行，单候选失败进 ``failures``，
    0 成功才 422。扫描不建任务、不写 DB、不占每日配额。
    """
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="当前版本仅管理员可使用参数扫描")
    try:
        strategy = await _requested_strategy(user, req.strategy_id)
        version = _requested_version(strategy, req.strategy_version)
        kind = version.get("kind")
        if kind not in ("IR", "CODE") or not version.get("runnable"):
            raise _error(
                422,
                "LEGACY_BACKTEST_READONLY",
                "历史策略版本只读，不能扫描；请迁移为 IR 或 CODE 版本",
                strategy_id=strategy.get("strategy_id"),
                strategy_version=version.get("version"),
                kind=kind,
            )
        raw = req.model_dump(mode="json")
        raw["strategy_id"] = str(strategy["strategy_id"])
        raw["strategy_version"] = version["version"]
        raw["strategy_name"] = strategy.get("name", "")
        if kind == "IR":
            plan = version.get("plan") or {}
            ir_payload = version.get("ir") or {}
            raw["strategy_kind"] = "IR"
            raw["plan"] = plan
            raw["ir"] = ir_payload
            raw["plan_hash"] = version.get("plan_hash")
            raw["compiled_hash"] = version.get("compiled_hash")
            raw["params_schema"] = version.get("params_schema") or {}
            raw_ir_params = ir_payload.get("params") if isinstance(ir_payload, dict) else None
            base_params: dict[str, Any] = dict(raw_ir_params) if isinstance(raw_ir_params, dict) else {}
            # ``risk`` 是版本级系统保留键，不属于 IR 策略参数。
            raw["base_params"] = {str(key): value for key, value in base_params.items() if key != "risk"}
            # IR 不适用复权：无论请求传什么，都以 none 执行（INV-S10-08）。
            raw["roll_adjust"] = "none"
            # 结构/PLAN 一致性/int-only 网格/遮蔽预检先于成本模型。
            normalize_ir_scan(raw)
        else:
            raw["strategy_kind"] = "CODE"
            raw["strategy_code"] = version.get("code") or ""
            raw["code_hash"] = version.get("code_hash") or ""
            raw["base_params"] = version.get("params") or {}
            # 扫描网格按本版本参数定义校验（只允许整数参数，校验 min/max）。
            raw["params_schema"] = version.get("params_schema") or {}
            # 设计 §5.1 校验顺序：结构/参数/执行周期/候选先于成本模型。
            normalize_scan(raw)
        cost_model = await build_job_cost_model(raw)
        snapshot = cost_model_to_snapshot(cost_model)
        # S8b：API 只投递/等待，扫描由具备执行能力的 backtest_worker 分流执行。
        return await submit_scan(raw, snapshot)
    except ScanRequestError as exc:
        raise _error(exc.status_code, exc.code, exc.message, **exc.context) from exc
    except CostProfileError as exc:
        raise _error(exc.status_code, exc.code, exc.message, **exc.context) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/runs")
async def list_runs(
    user: CurrentUser,
    limit: int = Query(default=20, ge=1, le=200),
    scope: str = Query(default="mine", pattern="^(mine|all)$"),
    owner_id: int | None = Query(default=None, ge=1),
) -> dict[str, Any]:
    """回测任务列表（C16）：普通用户强制 mine；admin 默认 mine。

    ``scope=all`` 仅管理员可用；``owner_id`` 显式指定目标 owner（admin 可查他人，
    普通用户只能指定自己）。归属判定与详情保持一致（越权/不存在均 404）。
    """
    is_admin = _is_admin(user)
    if scope == "all" and not is_admin:
        raise HTTPException(status_code=403, detail="仅管理员可查看全部回测任务")

    if owner_id is not None:
        if not is_admin and owner_id != user.id:
            raise HTTPException(status_code=403, detail="无权查看其他用户的回测任务")
        if is_admin:
            async with database.session() as session:
                if await session.get(WebUser, owner_id) is None:
                    raise HTTPException(status_code=404, detail=f"用户 {owner_id} 不存在")
        target_owner: int | None = owner_id
    elif scope == "all":
        target_owner = None
    else:
        target_owner = user.id

    async with database.session() as session:
        stmt = select(BacktestRun).order_by(BacktestRun.created_at.desc()).limit(limit)
        if target_owner is not None:
            stmt = stmt.where(BacktestRun.owner_id == target_owner)
        result = await session.execute(stmt)
        runs = result.scalars().all()
        items: list[dict[str, Any]] = []
        for run in runs:
            progress = await read_progress(run.run_id, run.progress) if run.status == "RUNNING" else run.progress
            items.append(_run_summary(run, progress))
        return {"runs": items}


@router.get("/runs/{run_id}")
async def get_run(run_id: str, user: CurrentUser) -> dict[str, Any]:
    async with database.session() as session:
        run = (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one_or_none()
        if run is None or not _can_see(run, user):
            raise HTTPException(status_code=404, detail=f"回测任务 {run_id} 不存在")
        progress = await read_progress(run.run_id, run.progress) if run.status == "RUNNING" else run.progress
        return _run_summary(run, progress)


@router.get("/runs/{run_id}/trades")
async def list_run_trades(
    run_id: str,
    user: CurrentUser,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
) -> dict[str, Any]:
    """回测成交明细分页（C17）：``{run_id,total,trades}``，鉴权同 run（越权 404）。"""
    async with database.session() as session:
        run = (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one_or_none()
        if run is None or not _can_see(run, user):
            raise _error(
                404,
                "BACKTEST_RUN_NOT_FOUND",
                f"回测任务 {run_id} 不存在",
                run_id=run_id,
            )
        total = int(
            (
                await session.execute(select(func.count(BacktestTrade.id)).where(BacktestTrade.run_pk == run.id))
            ).scalar_one()
        )
        rows = (
            (
                await session.execute(
                    select(BacktestTrade)
                    .where(BacktestTrade.run_pk == run.id)
                    .order_by(BacktestTrade.ts, BacktestTrade.id)
                    .offset(offset)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return {
            "run_id": run.run_id,
            "total": total,
            "trades": [_trade_dict(trade) for trade in rows],
        }


@router.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str, user: CurrentUser) -> dict[str, Any]:
    async with database.session() as session:
        run = (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one_or_none()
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
        run = (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one_or_none()
        if run is None or not _can_see(run, user):
            raise HTTPException(status_code=404, detail=f"回测任务 {run_id} 不存在")
        trades_result = await session.execute(
            select(BacktestTrade).where(BacktestTrade.run_pk == run.id).order_by(BacktestTrade.ts)
        )
        trades = [_trade_dict(t) for t in trades_result.scalars().all()]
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
        run = (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one_or_none()
        if run is None or not _can_see(run, user):
            raise HTTPException(status_code=404, detail=f"回测任务 {run_id} 不存在")
        # 权益曲线唯一来源是 Parquet；无文件即空曲线，不回退 report JSONB。
        points = load_equity_curve(run_id, max_points=max_points)
        return {"run_id": run_id, "points": points}


@router.get("/runs/{run_id}/timeline")
async def get_timeline(
    run_id: str,
    user: CurrentUser,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=500, ge=1, le=5000),
    symbol: str | None = Query(default=None, max_length=32),
    rule_id: str | None = Query(default=None, max_length=64),
    event_type: str | None = Query(default=None, max_length=40),
) -> dict[str, Any]:
    """读取回测状态时间线（Parquet，按 seq 升序，支持 symbol/rule/type 筛选）。

    时间线与 ``strategy_state_events`` 同字段 schema；只有 IR 回测会产出，
    LEGACY/非 IR 回测返回空集合。
    """
    async with database.session() as session:
        run = (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one_or_none()
        if run is None or not _can_see(run, user):
            raise _error(
                404,
                "BACKTEST_RUN_NOT_FOUND",
                f"回测任务 {run_id} 不存在",
                run_id=run_id,
            )
    try:
        payload = load_timeline(
            run_id,
            offset=offset,
            limit=limit,
            symbol=symbol,
            rule_id=rule_id,
            event_type=event_type,
        )
    except ValidationError as exc:
        raise _error(422, "TIMELINE_QUERY_INVALID", str(exc), run_id=run_id) from exc
    return {"run_id": run_id, "source": "parquet", **payload}


def _trade_dict(t: BacktestTrade) -> dict[str, Any]:
    """BacktestTrade 响应字段（报告与 C17 分页共用，不新增未冻结指标）。"""
    return {
        "symbol": t.symbol,
        "contract": t.contract,
        "direction": t.direction,
        "offset": t.offset,
        "quantity": str(t.quantity),
        "price": str(t.price),
        "commission": str(t.commission),
        # RC-C2：旧任务为 NULL，前端显示“不适用”，不用 0 冒充。
        "slippage_cost": str(t.slippage_cost) if t.slippage_cost is not None else None,
        "fee_detail": dict(t.fee_detail) if isinstance(t.fee_detail, dict) else None,
        "pnl": str(t.pnl) if t.pnl is not None else None,
        "ts": t.ts.isoformat(),
    }


def _run_summary(run: BacktestRun, progress: int) -> dict[str, Any]:
    request = run.request if isinstance(run.request, dict) else {}
    strategy_name = request.get("strategy_name") or None
    return {
        "run_id": run.run_id,
        "owner_id": run.owner_id,
        "strategy_id": run.strategy_id,
        "strategy_name": strategy_name,
        "param_version": run.param_version,
        "universe": run.universe,
        "interval_minutes": run.interval_minutes,
        "status": run.status,
        "progress": progress,
        "retry_count": run.retry_count,
        "error": run.error,
        "created_at": run.created_at.isoformat(),
        "start_date": run.start_date.isoformat() if run.start_date else None,
        "end_date": run.end_date.isoformat() if run.end_date else None,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }


__all__ = ["router"]
