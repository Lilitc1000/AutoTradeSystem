"""alembic 异步迁移环境（复刻 doc_process_studio 模式）。

连接串优先级：环境变量 DATABASE_URL > settings.database_url。
绝不使用 alembic.ini 里的占位值——密钥轮换后会静默失效。
"""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import Connection, pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from futures_trading.common.settings import settings
from futures_trading.trading.infrastructure.persistence import models  # noqa: F401 - 必须导入 models 以注册全部表到 Base.metadata，供 alembic 使用
from futures_trading.trading.infrastructure.persistence.base import Base

config = context.config

if os.getenv("DATABASE_URL"):
    config.set_main_option("sqlalchemy.url", os.environ["DATABASE_URL"])
else:
    config.set_main_option("sqlalchemy.url", settings.database_url)

# 迁移测试会进程内调用本环境（见 tests/persistence/conftest.py）：此时不能重配全局日志，
# 否则每个用例都会重置 logger 并使 alembic 的 INFO 日志丢失。默认行为不变。
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
