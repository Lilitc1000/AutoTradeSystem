"""结算单读路由（G-01-E1-B）：列表、权益曲线、详情、CSV 导出。

从 ``trading.py`` 原样迁出。注册顺序必须保持 ``/settlements/equity-curve``
在 ``/settlements/{settlement_id}`` 之前，否则静态两段路径会被参数路由
按 ``settlement_id="equity-curve"`` 捕获并因 int 转换失败返回 422。
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response
from sqlalchemy import and_, func, select
from sqlalchemy.orm import aliased

from ...common.beijing_time import day_bounds_cst, sql_cst_date, to_cst
from ..application.equity_curve import build_equity_curve
from ..application.settlement_export import (
    SettlementExportEmptyError,
    build_detail_sections,
    build_settlement_csv,
    has_exportable_rows,
)
from ..application.strategy_service import record_audit
from ..infrastructure.persistence.models import (
    Settlement,
    SettlementDocument,
    TradeAccount,
)
from . import trading_shared as shared
from .account_scope import resolve_account_scope
from .auth import CurrentUser
from .trading_shared import (
    _api_error,
    _fmt,
    _is_admin,
    _owned_account_ids,
    _row_to_dict,
    _session,
)

router = APIRouter()
logger = logging.getLogger(__name__)


async def _account_name_map(session: Any, account_ids: set[int]) -> dict[int, str]:
    """账号 id → 名称（结算记录展示用）。

    R-17.3：历史已删账号可能没有对应行（或 ``account_id`` 已被 FK 置空），
    调用方按缺失落 ``None``，由前端显示“已删除”；查询本身不因历史账号报错。
    """
    if not account_ids:
        return {}
    rows = await session.execute(
        select(TradeAccount.id, TradeAccount.name).where(
            TradeAccount.id.in_(account_ids)
        )
    )
    return {int(account_id): str(name) for account_id, name in rows.all()}


def _cst_date_start(day: date) -> datetime:
    """Asia/Shanghai 自然日 00:00 → UTC 时刻。

    ``settlements.date`` 以带时区的时间戳存储（导入时按 CST 自然日 00:00
    规范后转 UTC 落库），因此日期过滤不能拿 ``date`` 直接与 UTC naive 值
    比较：必须把北京自然日的起止先转成同一时区口径的绝对时刻。
    """
    return day_bounds_cst(day)[0]


def _cst_day_expr(column: Any) -> Any:
    """timestamptz 列 → Asia/Shanghai 自然日（SQL 下推）。

    同账号同日判定不能用时间戳精确相等：历史行可能落在 UTC 00:00，新行落在
    CST 00:00 → UTC 前一日 16:00，两者其实是同一个 CST 自然日。统一按
    ``date(timezone('Asia/Shanghai', date))`` 比较，兼顾新旧数据（INV-S2-10）。
    """
    return sql_cst_date(column)


def _business_date(value: datetime) -> date:
    """DB 时间戳 → Asia/Shanghai 自然日（naive 按 UTC 兼容历史）。

    naive 值视为 UTC 再转 CST（保留历史落库口径），因此不能直接交给
    ``to_cst``（它把 naive 当 CST）；aware 值的转换统一走 helper。
    """
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return to_cst(moment).date()


@router.get("/settlements")
async def list_settlements(
    user: CurrentUser,
    account_id: int | None = None,
    owner_id: int | None = None,
    aggregate: bool = False,
    start_date: date | None = None,
    end_date: date | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, object]:
    """结算单列表；P2-01 默认只查当前用户自有账号（显式全量才含 NULL 归属行）。

    R-17.3：普通用户 ``aggregate=true``（不传 ``account_id``）是**本人全部账号**
    总视图——含已停用/历史账号，但绝不扩到他人；管理员 ``aggregate=true`` 仍是
    全量，``owner_id`` 仍按 owner 聚合。

    本批新增：``start_date``/``end_date`` 按 Asia/Shanghai 交易日自然日过滤
    （含起止），``page`` + ``limit`` 分页，``total`` 为过滤后总数；排序固定
    ``date DESC, imported_at DESC, id DESC``。同账号同日存在正式结算单
    （``source NOT LIKE 'ctp:%'``）时，隐藏自动持仓快照行（不删数据）。
    """
    if start_date is not None and end_date is not None and start_date > end_date:
        raise HTTPException(status_code=422, detail="起始日期不能晚于结束日期")
    is_admin = _is_admin(user)
    if not is_admin and (owner_id is not None or aggregate):
        # 普通用户不能跨 owner 查询；aggregate 只允许“本人总视图”。
        if owner_id is not None:
            raise HTTPException(
                status_code=403, detail="普通用户不能跨交易账号或全量查看交易数据"
            )
        if account_id is not None:
            raise HTTPException(
                status_code=422, detail="aggregate 不能与 account_id/owner_id 同时使用"
            )
        scope: dict[str, Any] = {
            "account_ids": await _owned_account_ids(user),
            "account_id": None,
            "owner_id": int(user.id),
            "scope": "self",
            "aggregate": True,
        }
    else:
        scope = await resolve_account_scope(
            user,
            account_id=account_id,
            owner_id=owner_id,
            aggregate=aggregate,
            db=shared.database,
        )
    account_ids = scope["account_ids"]
    # 用别名区分“外层待返回行”与“同账号同日的正式单存在性”子查询。
    row_alias = aliased(Settlement)
    formal = aliased(Settlement)
    formal_exists = (
        select(formal.id)
        .where(
            formal.account_id.is_not_distinct_from(row_alias.account_id),
            _cst_day_expr(formal.date) == _cst_day_expr(row_alias.date),
            ~formal.source.like("ctp:%"),
        )
        .exists()
    )
    filters: list[Any] = [
        # 自动快照 = source LIKE 'ctp:%'；同账号同日有正式单时整行不返回。
        ~and_(row_alias.source.like("ctp:%"), formal_exists)
    ]
    if account_ids is not None:
        # 非显式全量时只返回范围内账号；历史 NULL 归属行不返回（不猜归属）。
        filters.append(row_alias.account_id.in_(account_ids))
    if start_date is not None:
        filters.append(row_alias.date >= _cst_date_start(start_date))
    if end_date is not None:
        filters.append(
            row_alias.date < _cst_date_start(end_date + timedelta(days=1))
        )
    async with _session() as session:
        total = (
            await session.execute(
                select(func.count()).select_from(row_alias).where(*filters)
            )
        ).scalar_one()
        stmt = (
            select(row_alias)
            .where(*filters)
            .order_by(
                row_alias.date.desc(),
                row_alias.imported_at.desc(),
                row_alias.id.desc(),
            )
            .offset((page - 1) * limit)
            .limit(limit)
        )
        rows = (await session.execute(stmt)).scalars().all()
        names = await _account_name_map(
            session,
            {
                int(row.account_id)
                for row in rows
                if row.account_id is not None
            },
        )
    items: list[dict[str, Any]] = []
    for row in rows:
        item = _row_to_dict(row)
        item["account_name"] = (
            names.get(int(row.account_id)) if row.account_id is not None else None
        )
        items.append(item)
    return {
        "settlements": items,
        "account_id": scope["account_id"],
        "owner_id": scope["owner_id"],
        "scope": scope["scope"],
        "aggregate": scope["aggregate"],
        "total": total,
        "page": page,
        "limit": limit,
    }


def _parse_iso_day(value: str | None, field: str) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise _api_error(
            422,
            "SETTLEMENT_DATE_INVALID",
            f"{field} 日期格式非法，应为 YYYY-MM-DD",
            field=field,
        ) from exc


@router.get("/settlements/equity-curve")
async def settlement_equity_curve(
    user: CurrentUser,
    account_id: int = Query(ge=1),
    start: str | None = None,
    end: str | None = None,
) -> dict[str, Any]:
    """结算权益曲线 + 13 项指标（W12-B1-C21）。

    权益只取 ``settlements.diff_summary.equity``，不插值；数据不足返回
    200 + null 指标 + ``missing`` 标注。普通用户越权与不存在统一 404。
    """
    async with _session() as session:
        account = await session.get(TradeAccount, account_id)
    if account is None or (not _is_admin(user) and account.owner_id != user.id):
        raise _api_error(
            404,
            "ACCOUNT_NOT_FOUND",
            f"交易账号 {account_id} 不存在",
            account_id=account_id,
        )
    start_day = _parse_iso_day(start, "start")
    end_day = _parse_iso_day(end, "end")
    if start_day is not None and end_day is not None and start_day > end_day:
        raise _api_error(
            422,
            "SETTLEMENT_DATE_RANGE",
            "start 不能晚于 end",
            start=start_day.isoformat(),
            end=end_day.isoformat(),
        )
    return await build_equity_curve(account_id, start=start_day, end=end_day)


# 详情只返回结算行白名单列；新增敏感列（如未来的原文列）不得进入响应（INV-S2-01）。
_SETTLEMENT_DETAIL_FIELDS: tuple[str, ...] = (
    "id",
    "account_id",
    "date",
    "source",
    "diff_summary",
    "settlement_positions",
    "imported_at",
)


def _settlement_not_found(settlement_id: int) -> HTTPException:
    """详情/导出统一不可见错误（不存在/越权/NULL 行普通用户不区分）。"""
    return _api_error(
        404,
        "SETTLEMENT_NOT_FOUND",
        f"结算单 {settlement_id} 不存在",
        settlement_id=settlement_id,
    )


def _settlement_snapshot_superseded(settlement_id: int) -> HTTPException:
    """同账号同日已有正式单：该自动快照详情/导出 404（INV-S2-10）。"""
    return _api_error(
        404,
        "SETTLEMENT_SNAPSHOT_SUPERSEDED",
        "该自动快照已被同日正式结算单取代",
        settlement_id=settlement_id,
    )


def _settlement_json_value(value: object) -> object:
    """白名单列值 → JSON 标量（Decimal 保精度、datetime ISO）。"""
    if isinstance(value, Decimal):
        return _fmt(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _settlement_stored_positions(value: object) -> list[dict[str, Any]] | None:
    """``settlement_positions`` JSONB → 旧行派生展示用的持仓列表。"""
    if not isinstance(value, list):
        return None
    return [dict(item) for item in value if isinstance(item, dict)]


async def _settlement_snapshot_is_superseded(row: Settlement) -> bool:
    """同账号同日是否存在正式单（与列表隐藏口径一致：source NOT LIKE 'ctp:%'）。

    按 CST 自然日比较，不用时间戳精确相等：兼容历史 UTC 00:00 行与新
    CST 00:00 → UTC 行（INV-S2-10）。
    """
    async with _session() as session:
        formal = (
            await session.execute(
                select(Settlement.id)
                .where(
                    Settlement.account_id.is_not_distinct_from(row.account_id),
                    _cst_day_expr(Settlement.date) == _business_date(row.date),
                    ~Settlement.source.like("ctp:%"),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    return formal is not None


async def _load_visible_settlement(
    settlement_id: int, user: CurrentUser
) -> tuple[Settlement, SettlementDocument | None]:
    """加载单条结算记录并按 owner/admin 鉴权（INV-S2-09/10）。

    普通用户仅本人 owner 账号；admin 任意；``account_id IS NULL`` 历史行仅
    admin 可见。不可见统一 404，不区分“不存在/越权”。快照 superseded 只在
    鉴权通过后判定，避免向他人泄露快照状态。
    """
    async with _session() as session:
        row = await session.get(Settlement, settlement_id)
        if row is None:
            raise _settlement_not_found(settlement_id)
        document = (
            await session.execute(
                select(SettlementDocument).where(
                    SettlementDocument.settlement_id == row.id
                )
            )
        ).scalar_one_or_none()
    if not _is_admin(user):
        owned = await _owned_account_ids(user)
        if (
            row.account_id is None
            or owned is None
            or int(row.account_id) not in owned
        ):
            raise _settlement_not_found(settlement_id)
    if str(row.source).startswith("ctp:") and await _settlement_snapshot_is_superseded(row):
        raise _settlement_snapshot_superseded(settlement_id)
    return row, document


@router.get("/settlements/{settlement_id}")
async def get_settlement_detail(
    settlement_id: int, user: CurrentUser
) -> dict[str, object]:
    """结算单详情（Wave S2-B）：结算行白名单 + 结构化板块 + 导出能力。

    只返回 ``_SETTLEMENT_DETAIL_FIELDS`` 白名单列与 sections/状态字段，
    ``raw_text/raw_format/raw_sha256`` 永不进入响应（INV-S2-01/11）。旧行无
    document → ``legacy_missing``；有 ``settlement_positions`` 时派生持仓并标
    ``derived_from``，其它板块不伪造（INV-S2-03）。
    """
    row, document = await _load_visible_settlement(settlement_id, user)
    sections, sections_status, derived_from = build_detail_sections(
        sections=document.sections if document is not None else None,
        parse_status=document.parse_status if document is not None else None,
        stored_positions=_settlement_stored_positions(row.settlement_positions),
    )
    payload: dict[str, object] = {
        name: _settlement_json_value(getattr(row, name))
        for name in _SETTLEMENT_DETAIL_FIELDS
    }
    payload.update(
        {
            "sections": sections,
            "sections_status": sections_status,
            "parse_warnings": (
                list(document.parse_warnings or []) if document is not None else []
            ),
            "exportable": has_exportable_rows(sections),
            "source_kind": (
                "snapshot" if str(row.source).startswith("ctp:") else "formal"
            ),
            "derived_from": derived_from,
        }
    )
    return payload


def _settlement_csv_day(value: datetime) -> str:
    """CSV 文件名日期：按 Asia/Shanghai 展示，禁止手工 +8（INV-S2-17）。"""
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return to_cst(moment).strftime("%Y%m%d")


@router.get("/settlements/{settlement_id}/export.csv")
async def export_settlement_csv(
    settlement_id: int, user: CurrentUser
) -> Response:
    """单文件 CSV 导出（Wave S2-B）：与详情同权限/同可见性。

    固定 17 列中文表头、UTF-8 BOM、CRLF；先完整构建 bytes 再一次性响应，
    构建失败抛 5xx 且不写半截文件（INV-S2-13）。无可导出内容 →
    422 ``SETTLEMENT_EXPORT_EMPTY``。审计只记 id/行数/字节数与操作者，
    **不含任何单元格内容**（INV-S2-15）。
    """
    row, document = await _load_visible_settlement(settlement_id, user)
    sections, _, _ = build_detail_sections(
        sections=document.sections if document is not None else None,
        parse_status=document.parse_status if document is not None else None,
        stored_positions=_settlement_stored_positions(row.settlement_positions),
    )
    try:
        payload, rows = build_settlement_csv(sections)
    except SettlementExportEmptyError as exc:
        raise _api_error(
            422,
            "SETTLEMENT_EXPORT_EMPTY",
            "该结算单没有可导出的板块或持仓",
            settlement_id=settlement_id,
        ) from exc
    except Exception:  # noqa: BLE001 - 记录后原样抛出；框架返回 5xx，不返回半截文件
        logger.exception("结算单 %s CSV 构建失败", settlement_id)
        raise
    await record_audit(
        "settlement.export",
        user.username,
        {
            "settlement_id": settlement_id,
            "rows": rows,
            "bytes": len(payload),
            "actor": user.username,
        },
    )
    day = row.date if isinstance(row.date, datetime) else datetime.now(UTC)
    filename = f"settlement-{settlement_id}-{_settlement_csv_day(day)}.csv"
    return Response(
        content=payload,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )
