"""api_dashboard：监控面板 API 进程。

- /healthz：db + redis + 三 worker 心跳 + outbox 只读摘要（公开——监控探针
  不需要登录；outbox 摘要查询失败/超时只标 unknown，不影响整体判定）
- /api/backtest/*：回测任务 / 报告 / 参数扫描（M1）
- /api/market/*：行情中心 API（P1：品种/ K 线/ 实时快照）
只读观测 + 显式干预指令，永不直接下单（设计文档 2.2）。

P0 鉴权：除 /healthz 与 /api/auth/*（登录/引导自身）外，所有业务路由
经 dependencies=[Depends(get_current_user)] 统一保护——新增 router 时
默认继承同一把守（忘记挂 = 裸奔，这里集中声明）。

P1 投影协程（lifespan 内启停）：
- FillWriter：trade.fill → PG orders/trades（持仓/成交页数据源；
  停机期间的 fill 会丢——pub/sub 语义，对账补齐见 CTP ReqQryOrder）；
- BarAccumulator：md.bar.* → min1 Parquet（分钟 K 线历史的实时来源，
  其余周期由 market API 重采样）。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import redis.asyncio as redis
from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from sqlalchemy import text

from ..common.instrument_registry import known_symbols
from ..common.settings import settings
from ..trading.application.execution import order_outbox_observability
from ..trading.application.execution.fill_writer import FillWriter
from ..trading.application.strategy.default_strategies import validate_template_registry
from ..trading.infrastructure.market_data.bar_accumulator import BarAccumulator
from ..trading.infrastructure.persistence.database import database
from ..trading.router.accounts import router as accounts_router
from ..trading.router.auth import get_current_user
from ..trading.router.auth import router as auth_router
from ..trading.router.backtest import router as backtest_router
from ..trading.router.close_tasks import router as close_tasks_router
from ..trading.router.cost_profiles import router as cost_profiles_router
from ..trading.router.error_handlers import validation_exception_handler
from ..trading.router.manual_order import router as manual_order_router
from ..trading.router.market import router as market_router
from ..trading.router.outbox import router as outbox_router
from ..trading.router.preferences import router as preferences_router
from ..trading.router.protective_orders import router as protective_orders_router
from ..trading.router.rolls import router as rolls_router
from ..trading.router.strategies import router as strategies_router
from ..trading.router.stream import router as stream_router
from ..trading.router.trading import router as trading_router
from ..trading.router.universe import instance_router as universe_instance_router
from ..trading.router.universe import router as universe_router
from ..trading.router.users import router as users_router

# 被监控的 worker 进程（写 Redis 心跳）。api_dashboard 自身不在列——
# 能访问到 healthz 即证明它活着。
WORKER_PROCESSES = (
    "md_gateway",
    "strategy_core",
    "trade_gateway",
    "backtest_worker",
    # 结算单自动拉取（生产必须同步部署，否则 healthz=degraded）。
    "settlement_fetcher",
)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # R-22：默认模板缺失/禁用属于启动配置错误，fail-fast（不静默创建空模板）。
    validate_template_registry()
    # P1 投影协程（失败不拖垮 API——记录后继续）
    tasks: list[asyncio.Task[None]] = []
    try:
        writer = FillWriter()
        accumulator = BarAccumulator(symbols=known_symbols())
        tasks = [
            asyncio.create_task(writer.run(), name="fill-writer"),
            asyncio.create_task(accumulator.run(), name="bar-accumulator"),
        ]
    except Exception as exc:  # noqa: BLE001 - 投影协程启动失败只记日志，不阻塞 API 启动
        print(f"[api_dashboard] 投影协程启动失败: {exc}", flush=True)
    yield
    for task in tasks:
        task.cancel()
    await database.dispose()


app = FastAPI(title="AutoTradeSystem Dashboard API", version="0.1.0", lifespan=lifespan)
# F-115：默认 422 会回显 Pydantic 的 input（含密码/auth_code 明文），统一脱敏。
app.add_exception_handler(RequestValidationError, validation_exception_handler)

# 鉴权路由自身公开（status/bootstrap/login/logout；me 自带 CurrentUser 依赖）
app.include_router(auth_router)

# 业务路由统一鉴权（P0）
app.include_router(backtest_router, dependencies=[Depends(get_current_user)])
app.include_router(accounts_router, dependencies=[Depends(get_current_user)])
app.include_router(manual_order_router, dependencies=[Depends(get_current_user)])
# F-10 A：任务创建/内部查询/取消；不接入用户 UI。
app.include_router(close_tasks_router, dependencies=[Depends(get_current_user)])
app.include_router(trading_router, dependencies=[Depends(get_current_user)])
# order_outbox 只读观测（summary/list admin、detail owner/admin）。
app.include_router(outbox_router, dependencies=[Depends(get_current_user)])
app.include_router(market_router, dependencies=[Depends(get_current_user)])
app.include_router(preferences_router, dependencies=[Depends(get_current_user)])
app.include_router(stream_router, dependencies=[Depends(get_current_user)])
app.include_router(strategies_router, dependencies=[Depends(get_current_user)])
# 滚动品种范围：/api/universe/* + /api/strategies/instances/{id}/universe*（统一鉴权）。
app.include_router(universe_router, dependencies=[Depends(get_current_user)])
app.include_router(universe_instance_router, dependencies=[Depends(get_current_user)])
app.include_router(protective_orders_router, dependencies=[Depends(get_current_user)])
# 换月计划列表/详情/手工创建（dry_run）/人工干预；不直接下单。
app.include_router(rolls_router, dependencies=[Depends(get_current_user)])
# 成本配置版本（GET 只读 / POST admin）；暂不接回测/前端。
app.include_router(cost_profiles_router, dependencies=[Depends(get_current_user)])
app.include_router(users_router, dependencies=[Depends(get_current_user)])


@app.get("/healthz")
async def healthz() -> dict[str, object]:
    """健康检查：db / redis / 四进程心跳 + outbox 只读摘要。

    outbox 摘要只做只读聚合，内部带硬超时；查询失败/超时返回
    ``{"status": "unknown"}``，**不**参与整体 ok 判定，也不改变 HTTP 200——
    观测面不可用不得把健康探针拖红。
    """
    db_ok = False
    try:
        async with database.session() as session:
            await session.execute(text("SELECT 1"))
        db_ok = True
    except Exception:  # noqa: BLE001 - 健康检查探测失败降级为 degraded，绝不抛出
        pass

    redis_ok = False
    heartbeats: dict[str, bool] = {}
    try:
        client = redis.from_url(settings.redis_url, decode_responses=True)
        redis_ok = await client.ping()
        for name in WORKER_PROCESSES:
            heartbeats[name] = bool(await client.exists(f"{settings.redis_key_prefix}:proc:{name}:hb"))
        await client.aclose()
    except Exception:  # noqa: BLE001 - Redis 心跳探测失败降级为 degraded，不让 healthz 失败
        pass

    # outbox 摘要：DB 已不可用时直接 unknown，避免额外连接/超时；其余情况
    # 由 health_summary 内部兜底（失败/超时只标 unknown，绝不抛出）。
    outbox: dict[str, object] = {"status": "unknown"}
    if db_ok:
        try:
            outbox = await order_outbox_observability.health_summary()
        except Exception:  # noqa: BLE001 - outbox 观测失败只标 unknown，不阻断健康检查返回
            outbox = {"status": "unknown"}

    ok = db_ok and redis_ok and all(heartbeats.values())
    return {
        "status": "ok" if ok else "degraded",
        "db": db_ok,
        "redis": redis_ok,
        "processes": heartbeats,
        "outbox": outbox,
    }


def main() -> None:
    import uvicorn

    from ..trading.composition.risk_adapters import configure_risk_ports

    configure_risk_ports()
    uvicorn.run(app, host="0.0.0.0", port=8000, log_config=None)


if __name__ == "__main__":
    main()
