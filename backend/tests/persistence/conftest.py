"""迁移测试提速：把 `python -m alembic` 子进程改为进程内执行（仅作用于本目录测试）。

实测（2026-11-25）：单次子进程 710ms，其中 `import alembic` 就占 332ms；
进程内首次 290ms、之后 31ms。`mig` 车道 624s 里约 165s 是纯子进程启动开销，
进程内化后 624s → 414s。

实现要点：
1. `migrations/env.py` 用 `asyncio.run()`，而迁移测试跑在 pytest-asyncio 的活事件循环里，
   直接调用会 `RuntimeError` → 放到工作线程执行。
2. `env.py` 每次 `fileConfig()` 会重配全局日志；用 `Config.attributes["configure_logger"]=False`
   跳过，并自行挂 handler 把 alembic 日志收进缓冲区，等价于子进程的 stderr。
3. 保守解析调用参数：只识别 `-c <cfg>` 与位置参数（含 `-1` 这类相对 revision）；
   出现未知 `--flag`（如 `--sql` 离线模式）时**退回子进程**，避免改变语义。
4. `env=` 里的变量会被临时注入并完整还原（部分用例靠它注入开关）。
5. 尊重 `check=True`（失败时抛 `CalledProcessError`）。`timeout` 无法在进程内强制，忽略。
6. 依赖 CLI 输出文本 / 跨进程隔离的模块用 `ALEMBIC_SUBPROCESS_ONLY = True` 豁免。
7. 设 `ATS_ALEMBIC_SUBPROCESS=1` 可整体退回子进程（排障用）。

B-7 迁移用例库隔离（2026-11-26）：每个迁移用例跑在**独立临时库**上（head 模板克隆），
共享测试库 `autotrade_test` 全程不被迁移用例触碰。此前迁移用例直接改写共享库，
用例失败后库停在中间 stamp（如 `strategy_pending_signals_archive` 被降级改名回
pending），同轮后续迁移用例与全量后段连锁失败、每次挂的文件不同、单跑全绿。
机制见文件末尾「迁移用例库隔离」一节。
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import subprocess
import threading
import traceback
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

BACKEND_DIR = Path(__file__).resolve().parents[2]

_VERBS = {
    "upgrade",
    "downgrade",
    "stamp",
    "current",
    "history",
    "heads",
    "branches",
}

_STATE: dict[str, bool] = {"bypass": False}


def _parse(argv: list[str]) -> tuple[str, list[str], str] | None:
    """拆出 (verb, 位置参数, config)；无法安全解析时返回 None（退回子进程）。

    `-1` / `+1` 这类相对 revision 以 `-` 开头，必须保留为位置参数；
    未知的长选项（如 `--sql` 离线模式）一律放弃拦截。
    """
    try:
        idx = argv.index("alembic")
    except ValueError:
        return None
    rest = argv[idx + 1 :]

    config_path = "alembic.ini"
    verb: str | None = None
    args: list[str] = []
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "-c" and index + 1 < len(rest):
            config_path = rest[index + 1]
            index += 2
            continue
        if verb is None:
            if token.startswith("--"):
                return None  # 未知长选项：不猜语义
            if token.startswith("-") and not token[1:].isdigit() and token != "-1":
                index += 1
                continue
            if token not in _VERBS:
                return None
            verb = token
            index += 1
            continue
        if token.startswith("--"):
            return None  # 例如 --sql：离线模式，必须在子进程里跑
        args.append(token)
        index += 1

    if verb is None:
        return None
    return verb, args, config_path


def _run_inprocess(
    verb: str, args: list[str], config_path: str, env_overlay: dict[str, str]
) -> tuple[int, str]:
    """在工作线程里执行 alembic 命令，返回 (returncode, 合并输出)。"""
    from alembic import command
    from alembic.config import Config

    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setFormatter(logging.Formatter("%(levelname)s  [%(name)s] %(message)s"))
    alembic_logger = logging.getLogger("alembic")
    previous_level = alembic_logger.level
    alembic_logger.setLevel(logging.INFO)
    alembic_logger.addHandler(handler)

    saved_env: dict[str, str | None] = {}
    for key, value in env_overlay.items():
        if key == "PYTHONPATH":
            continue  # 进程内无需 PYTHONPATH，注入反而污染
        saved_env[key] = os.environ.get(key)
        os.environ[key] = value

    status: dict[str, int] = {"rc": 0}

    def work() -> None:
        try:
            config = Config(str(BACKEND_DIR / config_path))
            config.attributes["configure_logger"] = False
            url = os.environ.get("DATABASE_URL", "")
            if url:
                config.set_main_option("sqlalchemy.url", url)
            getattr(command, verb)(config, *args)
        except SystemExit as exc:  # alembic 用 SystemExit 表示命令失败
            status["rc"] = int(exc.code or 1)
            buffer.write(f"SystemExit: {exc.code}\n")
        except BaseException:  # noqa: BLE001 - 与子进程一致：任何异常都置失败并写入栈
            status["rc"] = 1
            buffer.write(traceback.format_exc())

    try:
        worker = threading.Thread(target=work, name=f"alembic-{verb}")
        worker.start()
        worker.join()
    finally:
        alembic_logger.removeHandler(handler)
        alembic_logger.setLevel(previous_level)
        for key, previous in saved_env.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous
    return status["rc"], buffer.getvalue()


_ORIGINAL_RUN = subprocess.run


def _patched_run(args: Any, *rest: Any, **kwargs: Any) -> Any:
    if _STATE["bypass"]:
        return _ORIGINAL_RUN(args, *rest, **kwargs)
    argv = list(args) if isinstance(args, (list, tuple)) else None
    if not argv or "-m" not in argv:
        return _ORIGINAL_RUN(args, *rest, **kwargs)
    parsed = _parse(argv)
    if parsed is None:
        return _ORIGINAL_RUN(args, *rest, **kwargs)

    verb, extra, config_path = parsed
    env_overlay = dict(kwargs.get("env") or os.environ)
    code, output = _run_inprocess(verb, extra, config_path, env_overlay)
    if kwargs.get("check") and code != 0:
        raise subprocess.CalledProcessError(code, args, output="", stderr=output)
    return subprocess.CompletedProcess(args, code, stdout="", stderr=output)


def pytest_runtest_setup(item: pytest.Item) -> None:
    """模块级豁免：`ALEMBIC_SUBPROCESS_ONLY = True` 的模块保持子进程语义。

    这类用例验证的是 CLI 输出文本 / 跨进程隔离（fail-closed 降级），
    进程内执行会改变它们的语义，必须留在子进程。
    """
    _STATE["bypass"] = bool(
        getattr(item.module, "ALEMBIC_SUBPROCESS_ONLY", False)  # type: ignore[attr-defined]
    )


@pytest.fixture(scope="session", autouse=True)
def _alembic_inprocess() -> Any:
    """整个 persistence 会话期间拦截 alembic 子进程（可用环境变量关闭）。"""
    if os.getenv("ATS_ALEMBIC_SUBPROCESS") == "1":
        yield
        return
    subprocess.run = _patched_run  # type: ignore[assignment]
    try:
        yield
    finally:
        subprocess.run = _ORIGINAL_RUN  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# 迁移用例库隔离（B-7，2026-11-26）
#
# 迁移用例会真实执行 alembic upgrade/downgrade 改写库结构。此前全部用例共享
# `autotrade_test`，任何用例失败后库停在中间 stamp/形状（如归档表被改名回
# pending），同轮后续迁移用例连锁失败、全量后段（sessionstart 的 create_all 只建
# 缺表不修版本）也被殃及——表现为"每次挂的文件不同、单跑全绿"。
#
# 方案：会话启动时对空库做一次性 fresh replay 建 `autotrade_test_mig_template`
# （与共享库当前状态无关、确定性；实测 52 个迁移 16s）；每个迁移用例
# `CREATE DATABASE ... TEMPLATE` 克隆独立库（库在 head，用例 fixture 里的
# `upgrade head` 是 no-op，downgrade/upgrade 只重放用例涉及区间，与旧方案等速），
# 用例结束 DROP（WITH FORCE 兜底泄漏连接）。模块内 import 的
# `resolve_test_db_url` 在用例期间被替换为返回本用例临时库 URL（monkeypatch
# 自动还原）。共享库不被任何迁移用例触碰；用例间（含同模块先后）与全量后段
# 彻底隔离。实测开销：每用例克隆+DROP 约 0.5s，模板 16s/会话。
#
# 仅改写 `resolve_test_db_url` 的模块（迁移用例）；`test_models.py` 等只读/只清
# 共享库数据的用例不受影响。维护管理操作走 `postgres` 维护库 AUTOCOMMIT
# （CREATE/DROP DATABASE 不能在事务里跑）。
# ---------------------------------------------------------------------------

_MIG_TEMPLATE_DB = "autotrade_test_mig_template"
_MIG_DB_PREFIX = "autotrade_test_mig_"
_MIG_STATE: dict[str, Any] = {"ready": False, "base_url": ""}


def _swap_db(url: str, dbname: str) -> str:
    """替换 URL 中的库名（保留认证/主机参数；不隐藏密码，仅内部使用）。"""
    return make_url(url).set(database=dbname).render_as_string(hide_password=False)


async def _admin_exec(url: str, *statements: str) -> None:
    """AUTOCOMMIT 依次执行管理语句（CREATE/DROP DATABASE 须在事务外）。"""
    engine = create_async_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            for statement in statements:
                await conn.exec_driver_sql(statement)
    finally:
        await engine.dispose()


async def _list_mig_dbs(base_url: str) -> list[str]:
    """列出本方案名下（`autotrade_test_mig_*`）的全部库。"""
    engine = create_async_engine(base_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                text("SELECT datname FROM pg_database WHERE datname LIKE :p"),
                {"p": _MIG_DB_PREFIX + "%"},
            )
            return [str(row[0]) for row in rows]
    finally:
        await engine.dispose()


async def _drop_mig_db(base_url: str, dbname: str) -> None:
    """断开残留连接后强制删除 mig 临时库（dbname 由本模块生成，字符安全）。"""
    await _admin_exec(
        _swap_db(base_url, "postgres"),
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE datname = '{dbname}' AND pid <> pg_backend_pid()",
        f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)',
    )


async def _cleanup_all_mig_dbs(base_url: str) -> None:
    """清理全部 mig 临时库与模板库（上次会话崩溃残留的兜底）。"""
    for dbname in await _list_mig_dbs(base_url):
        await _drop_mig_db(base_url, dbname)


async def _prepare_template(base_url: str) -> None:
    """空库 fresh replay 建一次性 head 模板（不依赖共享库当前状态）。"""
    await _cleanup_all_mig_dbs(base_url)
    await _admin_exec(
        _swap_db(base_url, "postgres"),
        f'CREATE DATABASE "{_MIG_TEMPLATE_DB}"',
        f'ALTER DATABASE "{_MIG_TEMPLATE_DB}" SET log_min_messages = \'fatal\'',
    )
    rc, output = _run_inprocess(
        "upgrade",
        ["head"],
        "alembic.ini",
        {"DATABASE_URL": _swap_db(base_url, _MIG_TEMPLATE_DB)},
    )
    if rc != 0:
        raise AssertionError(f"迁移模板库 fresh replay 失败（rc={rc}）:\n{output}")


@pytest.fixture(scope="session", autouse=True)
def _mig_template_db() -> Iterator[None]:
    """会话启动建 head 模板库，会话结束清理全部 mig 临时库。

    未配置测试库（或库名不含 `_test`）时不做任何事：迁移用例各自经
    `resolve_test_db_url` 的既有逻辑 skip，与全局 conftest 口径一致。
    """
    base_url = os.getenv("ATS_TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not base_url or "_test" not in base_url.rsplit("/", 1)[-1].split("?")[0]:
        return
    asyncio.run(_prepare_template(base_url))
    _MIG_STATE["ready"] = True
    _MIG_STATE["base_url"] = base_url
    try:
        yield
    finally:
        _MIG_STATE["ready"] = False
        _MIG_STATE["base_url"] = ""
        try:
            asyncio.run(_cleanup_all_mig_dbs(base_url))
        except Exception as exc:  # noqa: BLE001 - 临时库清理失败不掩盖测试结果，留待下轮启动清理
            print(
                f"[persistence conftest] mig 临时库清理失败（下轮会话启动清理）："
                f"{exc.__class__.__name__}: {exc}"
            )


@pytest_asyncio.fixture(autouse=True)
async def _mig_isolated_db(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[None]:
    """每个迁移用例一个独立临时库（head 模板克隆），跑完 DROP。

    模块内 import 的 `resolve_test_db_url` 在用例期间返回本用例临时库 URL，
    用例自己的 `upgrade head` fixture 因此成为 no-op、downgrade/upgrade 只重放
    用例区间。用例失败/中断也不留痕：DROP 兜底（FORCE），下一个用例拿到的
    永远是全新 head 库。非迁移模块（未 import `resolve_test_db_url`）不受影响。
    """
    if not _MIG_STATE["ready"]:
        return
    base_url: str = _MIG_STATE["base_url"]
    dbname = f"{_MIG_DB_PREFIX}{os.getpid():d}_{uuid4().hex[:10]}"
    await _admin_exec(
        _swap_db(base_url, "postgres"),
        f'CREATE DATABASE "{dbname}" TEMPLATE "{_MIG_TEMPLATE_DB}"',
        f'ALTER DATABASE "{dbname}" SET log_min_messages = \'fatal\'',
    )
    url = _swap_db(base_url, dbname)
    monkeypatch.setattr(request.module, "resolve_test_db_url", lambda: url, raising=False)
    try:
        yield
    finally:
        try:
            await _drop_mig_db(base_url, dbname)
        except Exception as exc:  # noqa: BLE001 - 临时库清理失败不掩盖用例结果，留待下轮启动清理
            print(
                f"[persistence conftest] 临时迁移库 {dbname} 清理失败"
                f"（下轮会话启动清理）：{exc.__class__.__name__}: {exc}"
            )
