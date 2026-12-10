"""B7.2 / R-22：默认策略副本（模板来源列 + 已有用户 seed）

Revision ID: b7d2e3f4a5b6
Revises: a9b0c1d2e3f4
Create Date: 2026-11-15

- ``strategies.source_template_key``：模板来源 key；用户直接创建为 NULL。
- 部分唯一索引 ``(owner_id, source_template_key) WHERE source_template_key IS NOT NULL``：
  seed 幂等 + 同一用户同一模板最多一份副本。
- ``web_users.default_strategy_seeded_at``：seed 审计标记（只增不改；删除副本不清空）。
- 为已存在用户一次性 seed 默认副本（不检查配额；有同模板代码副本则跳过并只回填标记）。

downgrade 只删列/索引，不删除任何用户策略（升级后这些策略就是普通策略）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

logger = logging.getLogger("alembic.runtime.migration")

revision: str = "b7d2e3f4a5b6"
down_revision: str | None = "a9b0c1d2e3f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TEMPLATE_KEY = "DEFAULT_TREND_ATR"
_TEMPLATE_NAME = "默认趋势策略"
_TEMPLATE_UNIVERSE = ["rb"]
# B8-C3：默认副本必须符合当前策略 SDK（ctx.bars/indicator + ctx.open），否则新
# CODE 运行时/保存门禁会拒绝。文本与应用层 ``default_strategies.TREND_ATR_CODE``
# 保持一致（本迁移只 seed 模板副本；不得在这里覆盖用户已有代码）。
_TEMPLATE_CODE = '''
from decimal import Decimal

from futures_trading.strategy_sdk import Bar, CodeContext, Strategy


class DefaultTrendAtr(Strategy):
    """默认趋势策略：SMA 交叉开仓 + ATR 固定止损（当前策略 SDK）。"""

    name = "默认趋势策略"
    supported_intervals = ("15m", "60m")

    def on_start(self, ctx: CodeContext) -> None:
        ctx.log("默认趋势策略启动")

    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        fast_window = int(ctx.params.get("fast_window", 12))
        slow_window = int(ctx.params.get("slow_window", 34))
        atr_window = int(ctx.params.get("atr_window", 18))
        stop_multiplier = Decimal(str(ctx.params.get("stop_multiplier", 2)))
        if fast_window >= slow_window or atr_window < 2:
            ctx.log("参数非法：fast_window 必须小于 slow_window 且 atr_window >= 2", "WARNING")
            return
        timeframe = ctx.interval
        bars = ctx.bars(bar.symbol, timeframe, slow_window + 2)
        if len(bars) < slow_window + 1:
            return
        closes = [Decimal(str(item.close)) for item in bars]
        fast_now = _sma(closes, fast_window)
        fast_prev = _sma(closes[:-1], fast_window)
        slow_now = _sma(closes, slow_window)
        slow_prev = _sma(closes[:-1], slow_window)
        atr_value = ctx.indicator("atr", bar.symbol, timeframe, period=atr_window)
        if atr_value is None or atr_value.value <= Decimal("0"):
            return
        position = ctx.position(bar.symbol)
        flat = position is None or position.is_flat
        distance = atr_value.value * stop_multiplier
        close = Decimal(str(bar.close))
        if fast_prev <= slow_prev and fast_now > slow_now and flat:
            ctx.open(bar.symbol, "LONG", reason="SMA 金叉", stop_loss=close - distance)
        elif fast_prev >= slow_prev and fast_now < slow_now and flat:
            ctx.open(bar.symbol, "SHORT", reason="SMA 死叉", stop_loss=close + distance)


def _sma(closes: list[Decimal], period: int) -> Decimal:
    if len(closes) < period:
        return Decimal("0")
    return sum(closes[-period:], Decimal("0")) / Decimal(period)
'''.strip()

_PARAMS_SCHEMA: dict[str, Any] = {
    "fast_window": {"type": "int", "label": "快速均线窗口", "default": 12, "min": 2},
    "slow_window": {"type": "int", "label": "慢速均线窗口", "default": 34, "min": 3},
    "atr_window": {"type": "int", "label": "ATR 窗口", "default": 18, "min": 2},
    "stop_multiplier": {
        "type": "float",
        "label": "止损 ATR 倍数",
        "default": 2,
        "min": 0.5,
        "step": 0.1,
    },
}
_DEFAULT_PARAMS: dict[str, Any] = {
    "fast_window": 12,
    "slow_window": 34,
    "atr_window": 18,
    "stop_multiplier": 2,
}


def _seed_existing_users() -> dict[str, int]:
    """为已有用户 seed 默认副本。

    命中策略时只回填 ``source_template_key``（让前端「默认」tag 不丢失），
    不修改名称、代码、参数，也不新增版本；副本被用户改过代码则不回填。
    """
    conn = op.get_bind()
    user_ids = list(conn.execute(sa.text("SELECT id FROM web_users ORDER BY id")).scalars())
    schema_json = json.dumps(_PARAMS_SCHEMA, ensure_ascii=False)
    params_json = json.dumps(_DEFAULT_PARAMS, ensure_ascii=False)
    universe_json = json.dumps(_TEMPLATE_UNIVERSE, ensure_ascii=False)
    code_hash = hashlib.sha256(_TEMPLATE_CODE.encode("utf-8")).hexdigest()
    stats = {"users": 0, "created": 0, "backfilled": 0, "existing": 0}
    for user_id in user_ids:
        stats["users"] += 1
        existing_key = conn.execute(
            sa.text(
                """
                SELECT id FROM strategies
                WHERE owner_id = :owner_id AND source_template_key = :template_key
                LIMIT 1
                """
            ),
            {"owner_id": user_id, "template_key": _TEMPLATE_KEY},
        ).scalar_one_or_none()
        if existing_key is not None:
            stats["existing"] += 1
        else:
            # 历史副本没有 source_template_key，但 code 仍与模板一致：
            # 回填来源列，不覆盖名称/参数（B7.2 review 一般项）。
            manual_id = conn.execute(
                sa.text(
                    """
                    SELECT id FROM strategies
                    WHERE owner_id = :owner_id
                      AND source_template_key IS NULL
                      AND code = :code
                    ORDER BY id
                    LIMIT 1
                    """
                ),
                {"owner_id": user_id, "code": _TEMPLATE_CODE},
            ).scalar_one_or_none()
            if manual_id is not None:
                conn.execute(
                    sa.text(
                        """
                        UPDATE strategies SET source_template_key = :template_key
                        WHERE id = :strategy_pk AND source_template_key IS NULL
                        """
                    ),
                    {"strategy_pk": manual_id, "template_key": _TEMPLATE_KEY},
                )
                stats["backfilled"] += 1
            else:
                strategy_pk = conn.execute(
                    sa.text(
                        """
                        INSERT INTO strategies (
                            strategy_id, name, owner_id, type, universe, code,
                            params_schema, current_version, status, created_at,
                            source_template_key
                        ) VALUES (
                            :strategy_id, :name, :owner_id, 'USER',
                            CAST(:universe AS jsonb), :code, CAST(:schema AS jsonb),
                            1, 'READY', now(), :template_key
                        )
                        RETURNING id
                        """
                    ),
                    {
                        "strategy_id": f"stg-{uuid.uuid4().hex[:12]}",
                        "name": _TEMPLATE_NAME,
                        "owner_id": user_id,
                        "universe": universe_json,
                        "code": _TEMPLATE_CODE,
                        "schema": schema_json,
                        "template_key": _TEMPLATE_KEY,
                    },
                ).scalar_one()
                conn.execute(
                    sa.text(
                        """
                        INSERT INTO strategy_versions (
                            strategy_pk, version, params, code, code_hash,
                            params_schema, changelog, created_at
                        ) VALUES (
                            :strategy_pk, 1, CAST(:params AS jsonb), :code, :code_hash,
                            CAST(:schema AS jsonb), '默认模板副本', now()
                        )
                        """
                    ),
                    {
                        "strategy_pk": strategy_pk,
                        "params": params_json,
                        "code": _TEMPLATE_CODE,
                        "code_hash": code_hash,
                        "schema": schema_json,
                    },
                )
                stats["created"] += 1
        # 无论新建还是命中已有副本，都标记该用户已 seed，避免后续入口重复。
        conn.execute(
            sa.text(
                "UPDATE web_users SET default_strategy_seeded_at = now() WHERE id = :user_id"
            ),
            {"user_id": user_id},
        )
    return stats


def upgrade() -> None:
    op.add_column(
        "strategies",
        sa.Column("source_template_key", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "uq_strategies_owner_template_key",
        "strategies",
        ["owner_id", "source_template_key"],
        unique=True,
        postgresql_where=sa.text("source_template_key IS NOT NULL"),
    )
    op.add_column(
        "web_users",
        sa.Column("default_strategy_seeded_at", sa.DateTime(timezone=True), nullable=True),
    )
    stats = _seed_existing_users()
    logger.info(
        "B7.2 默认策略副本 seed 完成：users=%(users)s created=%(created)s "
        "backfilled=%(backfilled)s existing=%(existing)s",
        stats,
    )


def downgrade() -> None:
    # 风险提示：本迁移 downgrade 只删列/索引，不删除任何用户策略；之后再 upgrade
    # 会重新执行 seed。source_template_key 与 default_strategy_seeded_at 已丢失：
    # - 副本 code 仍与模板一致 → 回填来源列（不重复建）；
    # - 副本已被用户编辑（code 不匹配）或已删除 → 会再 seed 一份新副本（可能重复），
    #   且「删后不重建」标记失效。
    # 这是 downgrade/re-upgrade 的已知限制：不重写历史、不在 downgrade 删用户数据。
    logger.warning(
        "B7.2 downgrade 删除 source_template_key/default_strategy_seeded_at；"
        "再次 upgrade 会重新 seed 且可能为已编辑/已删除副本的用户新建默认副本"
    )
    op.drop_index("uq_strategies_owner_template_key", table_name="strategies")
    op.drop_column("strategies", "source_template_key")
    op.drop_column("web_users", "default_strategy_seeded_at")
