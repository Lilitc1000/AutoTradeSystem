"""测试公共 fixtures。"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
import tqsdk  # noqa: F401 - import tqsdk 触发其 logging 初始化副作用，见下方说明

from futures_trading.common.instrument import Exchange, Instrument
from futures_trading.trading.infrastructure.persistence import models as _models
from futures_trading.trading.infrastructure.persistence.base import Base
from futures_trading.trading.infrastructure.persistence.database import Database

# tqsdk 依赖的 shinny_structlog 在 import 时替换全局 logging.Manager / getLogger
# （`logging.Logger.manager = Manager(...)`）。若它发生在 ATS/测试 logger 已创建之后，
# 旧 logger 会变成孤儿（parent 指向旧 root），而 caplog.at_level 设置的是新建的同名
# logger，日志断言假红且与测试文件顺序相关（回归集 test_tq_stream 之后必现）。
# 在测试进程启动时先触发这次性副作用，保证所有 logger 从一开始就在同一 Manager 下。

START = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True, scope="session")
def _risk_protection_ports() -> None:
    """装配 risk_protection kernel 端口。

    risk 域不再 import execution/settlement application 实现；测试进程统一
    用组合根适配器注入与生产一致的实现。需要替换端口的用例用 monkeypatch
    覆盖 ``risk_protection.ports`` 模块级全局。
    """
    from futures_trading.trading.composition.risk_adapters import configure_risk_ports

    configure_risk_ports()


@pytest.fixture(autouse=True)
def _strategy_dry_run_gate_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认把 dry-run 门禁注入 PASS fake（设计 §10 测试接缝）。

    保存/启动在 2-C 起会调用 strategy_validation；单测没有真实 worker 时
    不得因此 503。需要验证失败/不可用/超时语义的用例应显式传入 client，
    或覆盖本 fixture 的默认工厂。
    """

    from futures_trading.trading.application.strategy.dry_run import gate as gate

    class _PassClient:
        async def submit(self, _request: object) -> dict[str, object]:
            return {
                "ok": True,
                "verdict": "PASS",
                "code": None,
                "message": "",
                "layers": {},
                "actions": [],
                "logs": [],
                "errors": [],
                "duration_ms": 0,
                "sample": None,
            }

    monkeypatch.setattr(gate, "default_validation_client", lambda: _PassClient())


@pytest.fixture(autouse=True)
def _backtest_scan_dispatch_fake(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认给扫描投递注入 fake client（S8b 测试接缝）。

    router 单测需要断言投递参数时显式 monkeypatch ``backtest.submit_scan``；
    本 fixture 只防止遗漏时打到真实 Redis。需要验证失败/超时/协议语义的用例
    直接向 ``scan_dispatch.submit_scan`` 传 client。
    """

    from futures_trading.trading.application.strategy.backtest import (
        scan_dispatch,
    )

    class _FakeScanClient:
        async def submit(self, raw: object, cost_snapshot: object) -> dict[str, object]:
            del raw, cost_snapshot
            return {
                "strategy_id": None,
                "strategy_version": None,
                "signal_intervals": [],
                "execution_interval": "",
                "grid": {},
                "candidate_count": 0,
                "evaluated_count": 0,
                "partial": False,
                "results": [],
                "failures": [],
            }

    monkeypatch.setattr(scan_dispatch, "default_scan_client", lambda: _FakeScanClient())


@pytest.fixture(autouse=True)
def _restore_root_logging() -> Iterator[None]:
    """保存/恢复 root logger 状态，防止用例间日志配置串味。

    setup_logging 已改为非破坏式（只管理 ATS 自己的 stdout handler），但测试
    仍可能直接改 root level / logging.disable，或遗留后台任务在后续用例里写
    handler；统一在用例结束后恢复，避免 caplog 假红与跨文件顺序依赖。
    """
    root = logging.getLogger()
    handlers = root.handlers[:]
    level = root.level
    disabled = logging.root.manager.disable
    try:
        yield
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        logging.disable(disabled)


def _test_holiday_dates() -> list[str]:
    """测试用节假日：覆盖固定断言年份（2025-2027）与当前系统年份。

    只用于把交易日历重定向到临时缓存，不追求与真实节假日逐日一致；
    用例引用的日期（春节/国庆/跨年）必须出现在此集合中。
    """
    today = datetime.now().date()
    years = {2023, 2024, 2025, 2026, 2027, today.year - 3, today.year - 2, today.year - 1, today.year, today.year + 1}
    dates: list[str] = []
    for year in sorted(years):
        dates.extend(
            [
                f"{year}-01-01",
                f"{year}-02-16",
                f"{year}-02-17",
                f"{year}-02-18",
                f"{year}-02-19",
                f"{year}-02-20",
                f"{year}-05-01",
                *(f"{year}-10-{day:02d}" for day in range(1, 8)),
            ]
        )
    return dates


@pytest.fixture(autouse=True)
def _trading_calendar_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """把所有测试的交易日历重定向到临时缓存，禁止测试触网。

    交易日历模块有进程内缓存，测试前后必须 reset，避免路径/内容跨用例串味。
    """
    from futures_trading.common import trading_calendar

    # URL 固定成 test://，缓存 source 与之一致 → 任何代码路径都不会触发真实网络。
    # 同时 patch DEFAULT（覆盖测试内 delenv 的情况）与 env（覆盖生产默认读取）。
    url = "test://holiday"
    monkeypatch.setattr(trading_calendar, "DEFAULT_HOLIDAY_URL", url)
    monkeypatch.setenv(trading_calendar.HOLIDAY_URL_ENV, url)
    cache = tmp_path / "trading_calendar.json"
    cache.write_text(
        json.dumps(
            {
                "source": url,
                "fetched_at": datetime.now().isoformat(timespec="seconds"),
                "holidays": _test_holiday_dates(),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(trading_calendar, "CACHE_PATH", cache)
    trading_calendar.reset_cache()
    try:
        yield cache
    finally:
        trading_calendar.reset_cache()


@pytest.fixture
def rb_instrument() -> Instrument:
    """螺纹钢主力合约（乘数 10，最小变动 1 元，保证金 12%）。"""
    return Instrument(
        symbol="rb",
        contract="rb2510",
        name="螺纹钢",
        exchange=Exchange.SHFE,
        multiplier=Decimal("10"),
        tick_size=Decimal("1"),
        margin_rate=Decimal("0.12"),
    )


@pytest.fixture
def start_ts() -> datetime:
    return START


def resolve_test_db_url() -> str:
    """测试库 URL 解析（所有真实 PG fixture 统一入口）。

    安全防线：本套件的真实 PG fixture 测试后清空全表——URL 库名
    必须含 "_test" 后缀，否则拒绝（曾连生产库 autotrade 清空全部数据的事故，
    2026-10-21）。测试库由 compose 注入 ATS_TEST_DATABASE_URL（autotrade_test）。
    """
    url = os.getenv("ATS_TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("未设置 ATS_TEST_DATABASE_URL / DATABASE_URL，跳过真实 PG 测试")
    if not _is_safe_test_db(url):
        pytest.skip(f"拒绝在非测试库上运行删除性测试（{url.rsplit('@', 1)[-1]}）；请设置 ATS_TEST_DATABASE_URL")
    return url


def _is_safe_test_db(url: str) -> bool:
    """本套件会清空全表：库名必须含 `_test` 后缀（2026-10-21 事故防线）。"""
    return "_test" in url.rsplit("/", 1)[-1]


_DELETE_ALL_SQL: list[str] | None = None


def _delete_all_sql() -> list[str]:
    """全表清理语句（子表到父表顺序）。

    不用 TRUNCATE：实测 `TRUNCATE ... CASCADE` 对 34 张表逐表做文件截断 + 立即同步
    （`pg_stat_activity.wait_event = DataFileImmediateSync`），单次可达 8s，
    比逐表 DELETE 慢一个数量级。DELETE 只写 WAL，配合测试库 `synchronous_commit=off`
    后提交代价可忽略。
    """
    global _DELETE_ALL_SQL
    if _DELETE_ALL_SQL is None:
        _DELETE_ALL_SQL = [f'DELETE FROM "{table.name}"' for table in reversed(Base.metadata.sorted_tables)]
    return _DELETE_ALL_SQL


def pytest_sessionstart(session: pytest.Session) -> None:  # noqa: ARG001 - pytest 钩子签名要求 session 参数，函数体未直接使用
    """会话启动建表一次（幂等），替代每条用例的 create_all。

    不放进 fixture：fixture 与 asyncio 事件循环都是 function scope，
    跨用例共享 engine 会绑到已关闭的 loop。
    """
    # 防泄漏：只要进程里存在 DATABASE_URL/ATS_TEST_DATABASE_URL，就必须是测试库。
    # 仅设置 ATS_TEST_DATABASE_URL 而 DATABASE_URL 仍指生产时，未 patch 的模块会写主库。
    for name in ("ATS_TEST_DATABASE_URL", "DATABASE_URL"):
        value = os.getenv(name)
        if value and not _is_safe_test_db(value):
            raise pytest.UsageError(f"{name} 指向非测试库；拒绝运行（必须先设置 *_test 库 URL）")
    url = os.getenv("ATS_TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not url:
        return
    import asyncio

    database = Database(url)

    async def _init() -> None:
        try:
            async with database.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            # 测试库关闭提交落盘：实测 synchronous_commit=on 时每次 commit 32ms
            # （容器盘 fsync），off 后 1.37ms，快 23 倍；单条用例十几次提交，
            # 正是 322ms/条的来源。只对 `_test` 库生效（_is_safe_test_db 已守）。
            dbname = url.rsplit("/", 1)[-1].split("?")[0]
            # 权限不足（非库 owner）或托管 PG 禁用该参数时不要让整轮测试起不来，
            # 降级为警告：这只是提速项，不是正确性前提。
            try:
                async with database.engine.begin() as conn:
                    await conn.exec_driver_sql(f'ALTER DATABASE "{dbname}" SET synchronous_commit = off')
            except Exception as exc:  # noqa: BLE001 - 测试库关闭 synchronous_commit 失败仅告警，测试继续
                print(
                    f"[conftest] 测试库 synchronous_commit=off 设置失败，继续以默认值运行："
                    f"{exc.__class__.__name__}: {exc}"
                )
        finally:
            await database.dispose()

    asyncio.run(_init())


# 测试用默认合约主数据：TradeGuard 对最终 OrderCommand 做挂牌/到期/限价校验，
# 现有定向测试的 rb2701/hc2701/TA512 等需要主数据存在；生产绝不因表空而跳过校验。
_DEFAULT_TEST_CONTRACTS: tuple[tuple[str, str, str, str, str, str], ...] = (
    ("rb", "rb2701", "SHFE", "螺纹钢", "1", "10"),
    ("hc", "hc2701", "SHFE", "热轧卷板", "1", "10"),
    ("rb", "rb2510", "SHFE", "螺纹钢", "1", "10"),
    ("TA", "TA512", "CZCE", "精对苯二甲酸", "2", "5"),
)


async def _seed_default_contract_masters(database: Database) -> None:
    now = datetime.now(UTC)
    async with database.session() as session:
        for symbol, contract, exchange, name, tick, multiplier in _DEFAULT_TEST_CONTRACTS:
            session.add(
                _models.ContractMaster(
                    exchange=exchange,
                    contract=contract,
                    symbol=symbol,
                    name=name,
                    tick_size=Decimal(tick),
                    multiplier=Decimal(multiplier),
                    open_date=date(2020, 1, 1),
                    expire_date=date(2099, 12, 31),
                    life_phase="TRADING",
                    is_trading=True,
                    source="TEST",
                    source_ts=now,
                    updated_at=now,
                )
            )


@pytest_asyncio.fixture
async def db() -> Database:
    """真实 PostgreSQL（ATS_TEST_DATABASE_URL 或 DATABASE_URL 设置时可用）。

    未设置时自动跳过（对齐 doc_process_studio 的 db marker 模式）。
    表结构由 alembic 管理（真相源）：建表在 `pytest_sessionstart` 做一次（幂等），
    本 fixture 只负责测试后清数据——绝不 drop_all（那会删掉 alembic 的成果，
    曾导致 API 冒烟时 relation 不存在）。
    """
    url = resolve_test_db_url()
    from sqlalchemy import text

    database = Database(url)
    await _seed_default_contract_masters(database)
    try:
        yield database
    finally:
        # 单事务清空全部表：避免每个用例的建表检查与多次提交落盘。
        # dispose 放在独立 finally：清库失败也要释放连接。
        try:
            async with database.engine.begin() as conn:
                for statement in _delete_all_sql():
                    await conn.execute(text(statement))
        finally:
            await database.dispose()
