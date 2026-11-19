"""结算单导入与对账（M4-E-C）。

当前接受归一化 JSON（由券商结算单/CSV 适配器转换后调用）：
日期、来源、持仓、资金/权益。持仓与本地 trades 投影聚合比较，结果写入
settlements.diff_summary；同一 date+source 幂等覆盖。
"""

from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import Order, Settlement, Trade
from .projections import project_account_trades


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


def _parse_day(text: str, fallback: datetime) -> datetime:
    if not text:
        return fallback
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=fallback.tzinfo)
        except ValueError:
            continue
    return datetime.fromisoformat(text)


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


async def import_settlement(
    *,
    date: datetime,
    source: str,
    positions: list[SettlementPosition],
    equity: Decimal | None = None,
    cash: dict[str, Decimal] | None = None,
    account_id: int | None = None,
) -> dict[str, Any]:
    """导入结算快照并对账；同 (account_id, date, source) 覆盖 diff_summary。

    P1-4：新导入（API/自动快照）必须显式传 ``account_id``。``account_id``
    为空仅保留给历史/兼容读取：不执行跨账号 diff（避免把 A 账号结算单与
    全量本地成交比较），summary 标记 ``legacy_all_accounts=True`` 且
    ``ok=False``，不产生“对账通过”的假信号。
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
    day = date.astimezone(UTC) if date.tzinfo else date.replace(tzinfo=UTC)
    # 原始持仓留档：新导入写 [] 或明细；旧行保持 NULL（source_missing）。
    stored_positions = serialize_positions(positions)
    async with database.session() as session:
        stmt = select(Settlement).where(
            Settlement.date == day, Settlement.source == source
        )
        if account_id is None:
            stmt = stmt.where(Settlement.account_id.is_(None))
        else:
            stmt = stmt.where(Settlement.account_id == account_id)
        row = (await session.execute(stmt)).scalar_one_or_none()
        if row is None:
            row = Settlement(
                account_id=account_id,
                date=day,
                source=source,
                diff_summary=summary,
                settlement_positions=stored_positions,
                imported_at=datetime.now(UTC),
            )
            session.add(row)
        else:
            row.diff_summary = summary
            row.settlement_positions = stored_positions
            row.imported_at = datetime.now(UTC)
    return {"date": day.isoformat(), "source": source, "account_id": account_id, **summary}


_NUM = r"[-+]?\d[\d,]*\.?\d*"


def _number(pattern: str, text: str) -> Decimal | None:
    match = re.search(pattern, text)
    if not match:
        return None
    return _dec(match.group(1).replace(",", ""))


def _parse_ctp_positions(lines: list[str], start: int) -> list[SettlementPosition]:
    rows: list[SettlementPosition] = []
    headers: list[str] | None = None
    for line in lines[start:]:
        stripped = line.strip()
        if stripped.startswith("|"):
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if headers is None:
                if any("Instrument" in cell or "合约" in cell for cell in cells):
                    headers = cells
                continue
            if cells and cells[0].startswith("共"):
                break
            if len(cells) < len(headers):
                continue
            data = dict(zip(headers, cells, strict=False))
            contract = data.get("Instrument") or data.get("合约") or ""
            if not contract:
                continue
            side = data.get("B/S") or data.get("买/卖") or data.get("方向") or ""
            direction = _direction(side)
            quantity = next(
                (
                    _dec(data[key])
                    for key in ("Lots", "Position", "Volume", "持仓量", "手数")
                    if key in data and data[key]
                ),
                Decimal("0"),
            )
            if quantity <= 0:
                continue
            avg = next(
                (
                    _dec(data[key])
                    for key in ("Pos. Open Price", "Open Price", "开仓价", "持仓均价")
                    if key in data and data[key]
                ),
                None,
            )
            rows.append(
                SettlementPosition(
                    contract=contract,
                    direction=direction,
                    quantity=quantity,
                    avg_price=avg,
                )
            )
        elif headers is not None:
            break
    return rows


def parse_ctp_settlement(
    text: str, *, default_date: datetime | None = None
) -> dict[str, Any]:
    """解析 CTP/期货公司标准文本结算单。

    解析资金汇总和持仓明细；成交/平仓明细暂不导入（成交由 trades 维护）。
    返回 date/equity/cash/positions，供 import_settlement 使用。文本未带日期时
    使用 ``default_date``（C20 import-auto 的显式 date），最后才回退当前时间。
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    date_text = re.search(r"(?:日期|Date)\s*[：:]\s*(\d{8})", normalized)
    if date_text:
        day = datetime.strptime(date_text.group(1), "%Y%m%d").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    else:
        day = default_date or datetime.now(ZoneInfo("Asia/Shanghai"))
    equity = _number(r"客户权益\s*Client Equity\s*[：:]\s*(" + _NUM + r")", normalized)
    if equity is None:
        equity = _number(r"客户权益\s*[：:]\s*(" + _NUM + r")", normalized)
    cash = {
        "balance": _number(r"期末结存\s*Balance C/F\s*[：:]\s*(" + _NUM + r")", normalized),
        "available": _number(r"可用资金\s*Fund Avail\.\s*[：:]\s*(" + _NUM + r")", normalized),
        "margin": _number(r"保证金占用\s*Margin Occupied\s*[：:]\s*(" + _NUM + r")", normalized),
        "commission": _number(r"手续费\s*Commission\s*[：:]\s*(" + _NUM + r")", normalized),
    }
    positions: list[SettlementPosition] = []
    for index, line in enumerate(lines):
        if "持仓明细" in line or "Position Detail" in line or "持仓汇总" in line:
            positions = _parse_ctp_positions(lines, index + 1)
            break
    return {
        "date": day,
        "equity": equity,
        "cash": {key: value for key, value in cash.items() if value is not None},
        "positions": positions,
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


def should_snapshot(now: datetime) -> bool:
    """日终结算快照时间：北京时间 15:05 后。"""
    local = now.astimezone(ZoneInfo("Asia/Shanghai"))
    return local.hour > 15 or (local.hour == 15 and local.minute >= 5)


__all__ = [
    "SettlementPosition",
    "diff_positions",
    "import_settlement",
    "parse_ctp_settlement",
    "parse_settlement_auto",
    "parse_settlement_csv",
    "should_snapshot",
]
