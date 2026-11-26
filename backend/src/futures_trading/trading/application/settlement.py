"""结算单导入与对账（M4-E-C + Wave S2-A）。

接受归一化 JSON、CTP 标准文本、中英文 CSV 与自动快照。结算行写入
``settlements``，原文/结构化板块写入一对一的 ``settlement_documents``；
两者在同一 DB 事务提交，任一失败全回滚。持仓与本地 trades 投影聚合比较，
结果写入 ``settlements.diff_summary``；同一 ``(account_id, date, source)``
幂等覆盖，``raw_sha256`` 相同复用既有 sections。
"""

from __future__ import annotations

import base64
import binascii
import csv
import io
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from datetime import date as date_type
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    Order,
    Settlement,
    SettlementDocument,
    Trade,
)
from .projections import project_account_trades
from .settlement_sections import (
    MAX_RAW_BYTES,
    MAX_RAW_LINES,
    PARSE_STATUSES,
    SettlementDocumentInput,
    SettlementTooLargeError,
    build_minimal_sections,
    ensure_raw_limits,
    parse_ctp_sections,
    raw_digest,
    sections_cash,
    sections_equity,
    sections_position_rows,
)


def _dec(value: object) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return Decimal("0")


_LONG_ALIASES = frozenset({"LONG", "多", "买", "BUY", "B", "0"})


def _direction(value: object) -> str:
    """方向别名归一化（F-56）：中文“多/空”不得静默落到 SHORT。

    未知值保持历史兼容行为（SHORT），避免旧结算单因无法识别整批失败。
    """
    text = str(value or "").strip().upper()
    return "LONG" if text in _LONG_ALIASES else "SHORT"


def _aggregate(rows: list[dict[str, Any]]) -> dict[tuple[str, str], Decimal]:
    out: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal("0"))
    for row in rows:
        out[(str(row.get("contract", "")), _direction(row.get("direction")))] += _dec(
            row.get("quantity")
        )
    return out


@dataclass(frozen=True)
class SettlementPosition:
    contract: str
    direction: str
    quantity: Decimal
    avg_price: Decimal | None = None


def serialize_positions(positions: list[SettlementPosition]) -> list[dict[str, Any]]:
    """结算单原始持仓 → JSONB 留档。

    Decimal 一律转字符串保精度；缺失均价保持 ``None``，不按对账数据
    反推或补造（历史记录不伪造）。
    """
    return [
        {
            "contract": item.contract,
            "direction": item.direction,
            "quantity": str(item.quantity),
            "avg_price": str(item.avg_price) if item.avg_price is not None else None,
        }
        for item in positions
    ]


def diff_positions(
    local: list[dict[str, Any]], imported: list[SettlementPosition]
) -> tuple[str, ...]:
    local_agg = _aggregate(local)
    imported_agg = _aggregate(
        [
            {
                "contract": item.contract,
                "direction": item.direction,
                "quantity": item.quantity,
            }
            for item in imported
        ]
    )
    diffs: list[str] = []
    for key in sorted(set(local_agg) | set(imported_agg)):
        if local_agg[key] != imported_agg[key]:
            diffs.append(
                f"持仓不一致 {key[0]} {key[1]} 本地={local_agg[key]} 结算={imported_agg[key]}"
            )
    return tuple(diffs)


async def _local_positions(account_id: int | None = None) -> list[dict[str, Any]]:
    """本地持仓投影（账号级：跨实例净额）；给定 account_id 时只读该账号成交。

    账号归属与 ``trading._load_trade_dicts`` 同口径：``coalesce(Trade.account_id,
    Order.account_id)``。成交行写错/缺失账号时按订单账号归属，避免「订单 A +
    成交 B」同时出现在两个账号的净额里。
    """
    async with database.session() as session:
        stmt = select(Trade, Order).join(Order, Trade.order_pk == Order.id).order_by(Trade.ts)
        if account_id is not None:
            stmt = stmt.where(
                func.coalesce(Trade.account_id, Order.account_id) == account_id
            )
        rows = (await session.execute(stmt)).all()
    trades: list[dict[str, object]] = [
        {
            "instance_id": order.instance_id,
            "account_id": (
                trade.account_id if trade.account_id is not None else order.account_id
            ),
            "contract": order.contract,
            "symbol": order.symbol,
            "direction": order.direction,
            "offset": order.offset,
            "quantity": str(trade.quantity),
            "price": str(trade.price),
            "ts": trade.ts.isoformat(),
        }
        for trade, order in rows
    ]
    return [
        {
            "contract": p.contract,
            "direction": p.direction,
            "quantity": str(p.quantity),
        }
        for p in project_account_trades(trades).positions
        if p.quantity > 0
    ]


_COLUMNS = {
    "contract": ("contract", "合约", "合约代码"),
    "direction": ("direction", "方向", "买卖"),
    "quantity": ("quantity", "持仓量", "手数", "数量"),
    "avg_price": ("avg_price", "均价", "开仓均价", "持仓均价"),
    "date": ("date", "日期", "交易日"),
    "source": ("source", "来源"),
    "equity": ("equity", "权益", "客户权益"),
}


def _column(row: dict[str, str], key: str) -> str:
    lowered = {str(k).strip().lower(): str(v).strip() for k, v in row.items()}
    for alias in _COLUMNS[key]:
        if alias.lower() in lowered:
            return lowered[alias.lower()]
    return ""


def normalize_business_day(value: datetime) -> datetime:
    """业务日规范为 Asia/Shanghai 自然日 00:00 → UTC 时刻。

    表单/JSON 的 ``YYYY-MM-DD`` 常被解析成 naive datetime；naive 一律按
    北京时间解释（容器 ``TZ=Asia/Shanghai``），aware 输入先转北京时间再取
    自然日。表单、CSV、CTP 文本与自动快照因此落成同一个 UTC 时刻，
    ``(account_id, date, source)`` 幂等与“同日正式单隐藏快照”不再因输入
    时区不同而失配（INV-S2-17）。
    """
    local = (
        value.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        if value.tzinfo is None
        else value.astimezone(ZoneInfo("Asia/Shanghai"))
    )
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(UTC)


def _parse_day(text: str, fallback: datetime) -> datetime:
    if not text:
        return normalize_business_day(fallback)
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return normalize_business_day(datetime.strptime(text, fmt))
        except ValueError:
            continue
    return normalize_business_day(datetime.fromisoformat(text))


def _cst_day_start(now: datetime | None = None) -> datetime:
    """当前北京时间的自然日零点（F-32）。

    CSV 未带日期且表单未填日期时，必须按 Asia/Shanghai 取当天；直接
    ``datetime.now(UTC)`` 会让北京时间 00:00–07:59 落到 UTC 前一日，
    结算行整体错一天。
    """
    moment = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    local = moment.astimezone(ZoneInfo("Asia/Shanghai"))
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def parse_settlement_csv(
    text: str,
    *,
    default_date: datetime | None = None,
    default_source: str = "broker",
) -> list[dict[str, Any]]:
    """解析归一化结算 CSV，按 date+source 分组。

    支持英文表头 contract/direction/quantity/avg_price/date/source/equity
    及中文别名 合约/方向/持仓量/均价/日期/来源/权益。
    每组携带行内 ``equity``（F-31）：同一组多行时取最后一个非空值。
    """
    fallback = default_date or _cst_day_start()
    ensure_raw_limits(text)
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    groups: dict[tuple[datetime, str], list[SettlementPosition]] = defaultdict(list)
    equities: dict[tuple[datetime, str], Decimal] = {}
    for row in reader:
        contract = _column(row, "contract")
        if not contract:
            continue
        direction = _direction(_column(row, "direction") or "LONG")
        quantity = _dec(_column(row, "quantity"))
        if quantity == 0:
            continue
        avg_text = _column(row, "avg_price")
        day = _parse_day(_column(row, "date"), fallback)
        source = _column(row, "source") or default_source
        key = (day, source)
        groups[key].append(
            SettlementPosition(
                contract=contract,
                direction=direction,
                quantity=quantity,
                avg_price=Decimal(avg_text) if avg_text else None,
            )
        )
        equity_text = _column(row, "equity")
        if equity_text:
            equities[key] = Decimal(equity_text)
    return [
        {
            "date": day,
            "source": source,
            "positions": positions,
            "equity": equities.get((day, source)),
        }
        for (day, source), positions in groups.items()
    ]


def build_document(
    *,
    positions: list[SettlementPosition],
    equity: Decimal | None = None,
    cash: Mapping[str, Decimal] | None = None,
    raw_format: str | None = None,
    raw_text: str | None = None,
    parse_status: str = "raw_missing",
) -> SettlementDocumentInput:
    """构造归一化 JSON / CSV / 自动快照的 document 输入。

    - JSON 归一化通道：``raw_format=None, raw_text=None, parse_status='raw_missing'``；
    - CSV 文件通道：``raw_format='csv', raw_text=<上传原文>, parse_status='parsed'``；
    - 自动快照：``raw_format=None, raw_text=None, parse_status='snapshot_only'``。

    sections 只包含资金与持仓等调用方明确给出的板块，不伪造其它板块。
    """
    sections = build_minimal_sections(
        positions=serialize_positions(positions),
        equity=equity,
        cash=cash,
    )
    return SettlementDocumentInput(
        raw_format=raw_format,
        raw_text=raw_text,
        sections=sections,
        parse_status=parse_status,
    )


def build_ctp_document(raw_text: str, parsed: Mapping[str, Any]) -> SettlementDocumentInput:
    """把 ``parse_ctp_settlement`` 的结果转成带原文的 document 输入。"""
    sections = parsed.get("sections")
    if not isinstance(sections, dict):
        sections = build_minimal_sections(
            positions=serialize_positions(parsed["positions"]),  # type: ignore[arg-type]
            equity=parsed.get("equity"),
            cash=parsed.get("cash"),
        )
    warnings = tuple(parsed.get("parse_warnings") or ())
    return SettlementDocumentInput(
        raw_format="ctp_text",
        raw_text=raw_text,
        sections=sections,
        parse_status=str(parsed.get("parse_status") or "parsed"),
        parse_warnings=warnings,
    )


async def _existing_settlement_day(
    session: Any,
    *,
    account_id: int | None,
    day: datetime,
    source: str,
) -> datetime | None:
    """同账号同 CST 自然日同来源的既有行 ``date``（兼容历史落库口径）。

    历史行可能落在 UTC 00:00（旧表单口径）而非 CST 00:00 → UTC 前一日
    16:00；两者在 ``(account_id, date, source)`` 上是不同时间戳。若直接
    用新口径插入会多出一行，因此命中既有行时沿用它的 ``date`` 做 upsert
    键，保证重复导入幂等（INV-S2-07）。
    """
    local_day = day.astimezone(ZoneInfo("Asia/Shanghai")).date()
    stmt = select(Settlement.date).where(
        func.date(func.timezone("Asia/Shanghai", Settlement.date)) == local_day,
        Settlement.source == source,
    )
    if account_id is None:
        stmt = stmt.where(Settlement.account_id.is_(None))
    else:
        stmt = stmt.where(Settlement.account_id == account_id)
    value = (
        await session.execute(stmt.order_by(Settlement.id).limit(1))
    ).scalar_one_or_none()
    return value if isinstance(value, datetime) else None


async def _upsert_settlement(
    session: Any,
    *,
    account_id: int | None,
    day: datetime,
    source: str,
    summary: dict[str, Any],
    stored_positions: list[dict[str, Any]],
) -> tuple[int, datetime]:
    """按 ``(account_id, date, source)`` upsert 结算行并返回 (id, 实际 date)。

    使用 PostgreSQL ``ON CONFLICT`` 而不是先查后插：并发重复导入时唯一键
    冲突走更新分支，不会 500（INV-S2-07）。
    """
    existing_day = await _existing_settlement_day(
        session, account_id=account_id, day=day, source=source
    )
    if existing_day is not None:
        day = existing_day
    values = {
        "account_id": account_id,
        "date": day,
        "source": source,
        "diff_summary": summary,
        "settlement_positions": stored_positions,
        "imported_at": datetime.now(UTC),
    }
    update_set = {
        key: value
        for key, value in values.items()
        if key not in ("account_id", "date", "source")
    }
    stmt: Any = pg_insert(Settlement).values(**values)
    if account_id is None:
        stmt = stmt.on_conflict_do_update(
            index_elements=["date", "source"],
            index_where=text("account_id IS NULL"),
            set_=update_set,
        )
    else:
        stmt = stmt.on_conflict_do_update(
            index_elements=["account_id", "date", "source"],
            set_=update_set,
        )
    stmt = stmt.returning(Settlement.id)
    return int((await session.execute(stmt)).scalar_one()), day


async def _upsert_document(
    session: Any,
    *,
    settlement_id: int,
    document: SettlementDocumentInput,
) -> None:
    """写/覆盖 ``settlement_documents``（与结算行同事务）。

    ``raw_sha256`` 与既有 document 相同且已有 sections 时复用既有解析结果，
    不重复覆盖（INV-S2-07）。同一 ``settlement_id`` 唯一键冲突走更新分支。
    """
    if document.parse_status not in PARSE_STATUSES:
        raise ValueError(f"非法 parse_status：{document.parse_status}")
    raw_text = document.raw_text
    if raw_text is not None:
        ensure_raw_limits(raw_text)
        raw_bytes, raw_sha256 = raw_digest(raw_text)
    else:
        raw_bytes, raw_sha256 = None, None

    existing = (
        await session.execute(
            select(SettlementDocument).where(
                SettlementDocument.settlement_id == settlement_id
            )
        )
    ).scalar_one_or_none()

    sections = document.sections
    status = document.parse_status
    warnings = [dict(item) for item in document.parse_warnings]
    version = document.sections_version
    parsed_at = datetime.now(UTC) if sections is not None else None
    if (
        existing is not None
        and raw_sha256 is not None
        and existing.raw_sha256 == raw_sha256
        and existing.sections is not None
    ):
        sections = existing.sections
        status = existing.parse_status
        warnings = list(existing.parse_warnings or [])
        version = existing.sections_version
        parsed_at = existing.parsed_at

    now = datetime.now(UTC)
    values = {
        "settlement_id": settlement_id,
        "raw_format": document.raw_format,
        "raw_text": raw_text,
        "raw_sha256": raw_sha256,
        "raw_bytes": raw_bytes,
        "sections": sections,
        "sections_version": version,
        "parse_status": status,
        "parse_warnings": warnings,
        "parsed_at": parsed_at,
        "created_at": now,
        "updated_at": now,
    }
    stmt = pg_insert(SettlementDocument).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=["settlement_id"],
        set_={
            key: value
            for key, value in values.items()
            if key not in ("settlement_id", "created_at")
        },
    )
    await session.execute(stmt)


async def import_settlement(
    *,
    date: datetime,
    source: str,
    positions: list[SettlementPosition],
    equity: Decimal | None = None,
    cash: dict[str, Decimal] | None = None,
    account_id: int | None = None,
    document: SettlementDocumentInput | None = None,
) -> dict[str, Any]:
    """导入结算快照并对账；同 (account_id, date, source) 覆盖两表。

    P1-4：新导入（API/自动快照）必须显式传 ``account_id``。``account_id``
    为空仅保留给历史/兼容读取：不执行跨账号 diff（避免把 A 账号结算单与
    全量本地成交比较），summary 标记 ``legacy_all_accounts=True`` 且
    ``ok=False``，不产生“对账通过”的假信号。

    Wave S2-A：``document`` 非空时，结算行与 ``settlement_documents`` 在
    同一 DB 事务提交；document 写失败则结算行一并回滚（INV-S2-02）。
    ``document=None`` 仅用于旧调用/测试，不伪造原文（详情由后续接口推导
    ``legacy_missing``）。
    """
    legacy_all_accounts = account_id is None
    if legacy_all_accounts:
        summary: dict[str, Any] = {
            "ok": False,
            "account_id": None,
            "legacy_all_accounts": True,
            "reason": "account_id_missing_no_cross_account_diff",
            "position_diffs": [],
            "local_position_count": None,
            "settlement_position_count": len(positions),
            "equity": str(equity) if equity is not None else None,
            "cash": {k: str(v) for k, v in (cash or {}).items()},
        }
    else:
        local = await _local_positions(account_id)
        diffs = diff_positions(local, positions)
        summary = {
            "ok": not diffs,
            "account_id": account_id,
            "legacy_all_accounts": False,
            "position_diffs": list(diffs),
            "local_position_count": len(local),
            "settlement_position_count": len(positions),
            "equity": str(equity) if equity is not None else None,
            "cash": {k: str(v) for k, v in (cash or {}).items()},
        }
    day = normalize_business_day(date)
    # 原始持仓留档：新导入写 [] 或明细；旧行保持 NULL（source_missing）。
    stored_positions = serialize_positions(positions)
    async with database.session() as session:
        settlement_id, day = await _upsert_settlement(
            session,
            account_id=account_id,
            day=day,
            source=source,
            summary=summary,
            stored_positions=stored_positions,
        )
        if document is not None:
            await _upsert_document(
                session, settlement_id=settlement_id, document=document
            )
    return {
        "date": day.isoformat(),
        "source": source,
        "account_id": account_id,
        "settlement_id": settlement_id,
        **summary,
    }


_NUM = r"[-+]?\d[\d,]*\.?\d*"


def _number(pattern: str, text: str) -> Decimal | None:
    match = re.search(pattern, text)
    if not match:
        return None
    return _dec(match.group(1).replace(",", ""))


def _positions_from_sections(sections: Mapping[str, Any]) -> list[SettlementPosition]:
    positions: list[SettlementPosition] = []
    for row in sections_position_rows(sections):
        contract = str(row.get("contract") or "")
        quantity_text = row.get("quantity")
        if not contract or quantity_text in (None, ""):
            continue
        try:
            quantity = Decimal(str(quantity_text))
        except ArithmeticError:
            continue
        if quantity <= 0:
            continue
        avg_text = row.get("avg_price")
        try:
            avg_price = Decimal(str(avg_text)) if avg_text not in (None, "") else None
        except ArithmeticError:
            avg_price = None
        positions.append(
            SettlementPosition(
                contract=contract,
                direction=str(row.get("direction") or "UNKNOWN"),
                quantity=quantity,
                avg_price=avg_price,
            )
        )
    return positions


def parse_ctp_settlement(
    text: str, *, default_date: datetime | None = None
) -> dict[str, Any]:
    """解析 CTP/期货公司标准文本结算单。

    Wave S2-A：解析固定 7 板块（资金/出入金/成交/平仓/持仓/汇总/交割），
    返回 ``sections/parse_status/parse_warnings`` 供 document 留存；导入对账
    仍使用 ``date/equity/cash/positions``。资金正则保留为兜底：某些文本没有
    板块标题但仍有“客户权益”行时，不让整单静默降级。文本未带日期时使用
    ``default_date``（C20 import-auto 的显式 date），最后才回退当前时间。
    """
    parsed = parse_ctp_sections(text)
    sections = parsed.sections
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    date_text = re.search(r"(?:日期|Date)\s*[：:]\s*(\d{8})", normalized)
    if date_text:
        day = normalize_business_day(datetime.strptime(date_text.group(1), "%Y%m%d"))
    else:
        day = normalize_business_day(
            default_date or datetime.now(ZoneInfo("Asia/Shanghai"))
        )

    equity = sections_equity(sections)
    if equity is None:
        equity = _number(r"客户权益\s*Client Equity\s*[：:]\s*(" + _NUM + r")", normalized)
    if equity is None:
        equity = _number(r"客户权益\s*[：:]\s*(" + _NUM + r")", normalized)

    cash = sections_cash(sections)
    if not cash:
        fallback_cash = {
            "balance": _number(r"期末结存\s*Balance C/F\s*[：:]\s*(" + _NUM + r")", normalized),
            "available": _number(r"可用资金\s*Fund Avail\.\s*[：:]\s*(" + _NUM + r")", normalized),
            "margin": _number(r"保证金占用\s*Margin Occupied\s*[：:]\s*(" + _NUM + r")", normalized),
            "commission": _number(r"手续费\s*Commission\s*[：:]\s*(" + _NUM + r")", normalized),
        }
        cash = {key: value for key, value in fallback_cash.items() if value is not None}

    positions = _positions_from_sections(sections)
    return {
        "date": day,
        "equity": equity,
        "cash": cash,
        "positions": positions,
        "sections": sections,
        "parse_status": parsed.parse_status,
        "parse_warnings": list(parsed.warnings),
    }


def parse_settlement_auto(
    text: str,
    *,
    default_date: datetime | None = None,
    default_source: str | None = None,
) -> dict[str, Any] | None:
    """自动识别 CTP 标准文本或归一化 CSV（C20）。

    返回 ``{"format": "ctp", "date", "equity", "cash", "positions"}`` 或
    ``{"format": "csv", "groups"}``；无法识别返回 ``None``（调用方映射
    ``SETTLEMENT_FORMAT_UNRECOGNIZED``）。不在这里写库，便于复用现有解析器
    的幂等/审计路径。
    """
    stripped = text.strip()
    if not stripped:
        return None
    looks_ctp = (
        "|" in stripped
        or "客户权益" in stripped
        or "持仓明细" in stripped
        or "Position Detail" in stripped
    )
    if looks_ctp:
        parsed = parse_ctp_settlement(stripped, default_date=default_date)
        if parsed["equity"] is not None or parsed["positions"]:
            return {"format": "ctp", **parsed}
    groups = parse_settlement_csv(
        stripped,
        default_date=default_date,
        default_source=default_source or "broker",
    )
    if groups:
        return {"format": "csv", "groups": groups}
    return None


class FetchedSettlementError(ValueError):
    """S3-A 柜台结算单拉取结果的有限失败分类（不落库）。

    code 与设计页失败枚举一致，供 B 批 fetcher 映射 job.last_error_code：
    ``EMPTY/NO_NEW_SETTLEMENT/TOO_LARGE/DECODE_FAILED/PARSE_FAILED/
    DATE_MISMATCH/DAY_UNKNOWN``。
    """

    def __init__(self, code: str, message: str | None = None) -> None:
        self.code = code
        super().__init__(f"{code}: {message}" if message else code)


_CTP_DOCUMENT_DATE_RE = re.compile(r"(?:日期|Date)\s*[：:]\s*(\d{8})")


def _target_trading_day(trading_day: datetime | date_type | str) -> datetime:
    """把 job 目标交易日规范为 CST 自然日 00:00 → UTC（与入库口径一致）。"""
    if isinstance(trading_day, datetime):
        return normalize_business_day(trading_day)
    if isinstance(trading_day, date_type):
        return normalize_business_day(datetime(trading_day.year, trading_day.month, trading_day.day))
    text = str(trading_day or "").strip()
    if not text:
        raise FetchedSettlementError("DAY_UNKNOWN", "缺少目标交易日")
    try:
        return _parse_day(text, datetime.now(ZoneInfo("Asia/Shanghai")))
    except (TypeError, ValueError) as exc:
        raise FetchedSettlementError("DAY_UNKNOWN", "目标交易日格式非法") from exc


def _broker_trading_day(value: object) -> datetime | None:
    """柜台 ``TradingDay`` → CST 00:00 UTC；空/非法返回 None（调用方 DAY_UNKNOWN）。

    CTP 的 TradingDay 形态不稳定：正常为 ``YYYYMMDD``，个别柜台/探针返回
    空串或 ISO 日期。这里只做宽松解析，不做“自然日今天”兜底（INV-S3-08）。
    """
    if isinstance(value, datetime):
        return normalize_business_day(value)
    if isinstance(value, date_type):
        return normalize_business_day(
            datetime(value.year, value.month, value.day)
        )
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return normalize_business_day(datetime.strptime(text, fmt))
        except ValueError:
            continue
    try:
        return normalize_business_day(datetime.fromisoformat(text))
    except ValueError:
        return None


def _parse_fetched_settlement_payload(
    raw_b64: str,
    trading_day: datetime | date_type | str,
    *,
    packets: int | None = None,
    broker_trading_day: object = None,
) -> dict[str, Any]:
    """传输层解码 + 资源上限 + 日期归属校验（纯函数，不落库）。

    归属日顺序（INV-S3-08）：结算单内日期 > 柜台登录/查询 ``TradingDay`` >
    ``DAY_UNKNOWN``；随后必须与 job 的 ``trading_day`` 比较：早于目标日视为
    柜台尚未生成新结算单（``NO_NEW_SETTLEMENT``），晚于目标日为异常
    （``DATE_MISMATCH``）。禁止用“自然日今天”兜底。
    """
    target = _target_trading_day(trading_day)
    if not isinstance(raw_b64, str) or not raw_b64:
        raise FetchedSettlementError("DECODE_FAILED", "缺少结算单原文")
    try:
        raw = base64.b64decode(raw_b64.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise FetchedSettlementError("DECODE_FAILED", "结算单原文 base64 非法") from exc
    if not raw.strip():
        raise FetchedSettlementError("EMPTY", "柜台结算单内容为空")
    if len(raw) > MAX_RAW_BYTES:
        raise FetchedSettlementError("TOO_LARGE", "结算单原文超过字节上限")
    try:
        # CTP 结算单固定 GBK；strict 失败即 DECODE_FAILED，不尝试 latin-1 兜底
        # （错误编码下静默替换字符会污染资金/持仓字段）。
        raw_text = raw.decode("gbk", errors="strict")
    except UnicodeDecodeError as exc:
        raise FetchedSettlementError("DECODE_FAILED", "结算单 GBK 解码失败") from exc
    if not raw_text.strip():
        raise FetchedSettlementError("EMPTY", "柜台结算单内容为空")
    # 与 S2-A 的 ensure_raw_limits 同口径（UTF-8 字节数）：GBK 原文解码后
    # UTF-8 可能更大，必须在导入前按同一上限分类，避免落库时才抛另一类错。
    if len(raw_text.encode("utf-8")) > MAX_RAW_BYTES:
        raise FetchedSettlementError("TOO_LARGE", "结算单原文超过字节上限")
    if len(raw_text.splitlines()) > MAX_RAW_LINES:
        raise FetchedSettlementError("TOO_LARGE", "结算单原文超过行数上限")

    date_match = _CTP_DOCUMENT_DATE_RE.search(raw_text)
    if date_match is not None:
        # 单据内日期优先（设计待确认 #7）。
        document_day = _parse_day(date_match.group(1), target)
    else:
        fallback_day = _broker_trading_day(broker_trading_day)
        if fallback_day is None:
            raise FetchedSettlementError(
                "DAY_UNKNOWN", "结算单内无日期且柜台 TradingDay 缺失"
            )
        document_day = fallback_day
    target_day = target.astimezone(ZoneInfo("Asia/Shanghai")).date()
    document_cst_day = document_day.astimezone(ZoneInfo("Asia/Shanghai")).date()
    if document_cst_day < target_day:
        # 目标日无交易时，柜台仍可能返回上一交易日结算单；这是“尚未生成新单”，
        # 不是日期异常，按空类可重试直到窗口关闭。
        raise FetchedSettlementError(
            "NO_NEW_SETTLEMENT",
            f"柜台返回上一交易日结算单 {document_cst_day.isoformat()} "
            f"< 目标交易日 {target_day.isoformat()}",
        )
    if document_cst_day > target_day:
        raise FetchedSettlementError(
            "DATE_MISMATCH",
            f"结算单日期 {document_cst_day.isoformat()} > 目标交易日 {target_day.isoformat()}",
        )

    parsed = parse_ctp_settlement(raw_text, default_date=target)
    if parsed["equity"] is None and not parsed["positions"]:
        raise FetchedSettlementError("PARSE_FAILED", "结算单无资金且无持仓")
    return {
        "date": target,
        "raw_text": raw_text,
        "packets": packets,
        "equity": parsed["equity"],
        "cash": parsed["cash"],
        "positions": parsed["positions"],
        "sections": parsed["sections"],
        "parse_status": parsed["parse_status"],
        "parse_warnings": parsed["parse_warnings"],
    }


async def _import_parsed_fetched_settlement(
    account_id: int, parsed: Mapping[str, Any]
) -> dict[str, Any]:
    """唯一存储路径：``import_settlement`` + document 同事务（S2-A）。"""
    return await import_settlement(
        date=parsed["date"],
        source="ctp",
        account_id=account_id,
        positions=parsed["positions"],
        equity=parsed["equity"],
        cash=parsed["cash"],
        document=build_ctp_document(str(parsed["raw_text"]), parsed),
    )


async def parse_fetched_settlement(
    raw_b64: str,
    trading_day: datetime | date_type | str,
    *,
    packets: int | None = None,
    broker_trading_day: object = None,
    account_id: int | None = None,
) -> dict[str, Any]:
    """解析（并在给出 account_id 时导入）柜台拉取的正式结算单（S3-A）。

    解析部分不新增存储路径；``account_id`` 非空时成功后只调用
    ``import_settlement``（同事务写结算行 + document），失败两表零写入。
    已有正式单（``source NOT LIKE 'ctp:%'``）→ ``already_present``，
    在解析前短路、零写入、不触发任何会话动作。

    ``broker_trading_day``：柜台登录/查询返回的 ``TradingDay``，仅在单据
    内容无日期时作为归属日回退（随后仍须与 job 目标日比较）。

    失败抛 ``FetchedSettlementError``：EMPTY/NO_NEW_SETTLEMENT/TOO_LARGE/
    DECODE_FAILED/PARSE_FAILED/DATE_MISMATCH/DAY_UNKNOWN，绝不截断后冒充成功。
    """
    target = _target_trading_day(trading_day)
    if account_id is not None and await has_formal_settlement(account_id, target):
        return {
            "already_present": True,
            "imported": False,
            "date": target.isoformat(),
            "account_id": account_id,
        }
    parsed = _parse_fetched_settlement_payload(
        raw_b64,
        target,
        packets=packets,
        broker_trading_day=broker_trading_day,
    )
    if account_id is None:
        return {"already_present": False, "imported": False, **parsed}
    result = await _import_parsed_fetched_settlement(account_id, parsed)
    return {"already_present": False, "imported": True, **result}


async def has_formal_settlement(
    account_id: int, trading_day: datetime | date_type | str
) -> bool:
    """同账号同 CST 日是否已有正式单（``source NOT LIKE 'ctp:%'``）。

    ``ctp`` 正式单命中该条件（冒号才是自动快照）；因此重复拉取也返回
    True，调用方记 ``already_present`` 并零写入（INV-S3-05）。
    """
    target = _target_trading_day(trading_day)
    local_day = target.astimezone(ZoneInfo("Asia/Shanghai")).date()
    async with database.session() as session:
        row = (
            await session.execute(
                select(Settlement.id)
                .where(
                    Settlement.account_id == account_id,
                    func.date(func.timezone("Asia/Shanghai", Settlement.date))
                    == local_day,
                    Settlement.source.not_like("ctp:%"),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    return row is not None


async def import_fetched_settlement(
    *,
    account_id: int,
    raw_b64: str,
    trading_day: datetime | date_type | str,
    packets: int | None = None,
    broker_trading_day: object = None,
) -> dict[str, Any]:
    """解析并导入柜台正式结算单（``parse_fetched_settlement`` 的显式别名）。"""
    return await parse_fetched_settlement(
        raw_b64,
        trading_day,
        packets=packets,
        broker_trading_day=broker_trading_day,
        account_id=account_id,
    )


def should_snapshot(now: datetime) -> bool:
    """日终结算快照时间：北京时间 15:30 后（每账号每天最多主动一次，重启可覆盖）。

    15:30 用于覆盖国债期货 15:15 收盘后的柜台回报；交易日判断由调用方
    ``is_trading_day`` 负责，本函数只做时刻窗口。
    """
    local = now.astimezone(ZoneInfo("Asia/Shanghai"))
    return local.hour > 15 or (local.hour == 15 and local.minute >= 30)


__all__ = [
    "FetchedSettlementError",
    "SettlementDocumentInput",
    "SettlementPosition",
    "SettlementTooLargeError",
    "build_ctp_document",
    "build_document",
    "diff_positions",
    "has_formal_settlement",
    "import_fetched_settlement",
    "import_settlement",
    "normalize_business_day",
    "parse_ctp_settlement",
    "parse_fetched_settlement",
    "parse_settlement_auto",
    "parse_settlement_csv",
    "serialize_positions",
    "should_snapshot",
]
