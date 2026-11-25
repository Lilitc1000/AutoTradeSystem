"""结算单详情视图与单文件 CSV 导出（Wave S2-B）。

职责边界：
- 把 ``settlement_documents.sections`` 或旧行 ``settlement_positions`` 归一化为
  详情/导出共用的板块视图；旧行只允许派生持仓并标注来源，绝不伪造其它板块；
- 生成单文件、单长表、17 列固定中文表头的 CSV（UTF-8 BOM、CRLF、RFC4180）。

本模块不读库、不鉴权、不写审计、不记日志——这些由 router 负责。输入只有
sections 与持仓留档，**永不接收 raw_text**；因此详情/导出响应不可能带出原文
（INV-S2-01/09～15）。数据缺失按 ``legacy_missing`` 等状态降级，不用空表冒充
成功。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from .settlement_sections import empty_sections

# 17 列固定中文表头；顺序不可变（设计页 §7.2）。
CSV_HEADERS: tuple[str, ...] = (
    "板块",
    "序号",
    "日期",
    "合约",
    "方向",
    "开平",
    "数量",
    "价格",
    "开仓价",
    "成交额",
    "手续费",
    "平仓盈亏",
    "结算价",
    "保证金",
    "项目",
    "金额",
    "备注",
)

# 板块顺序：资金状况 → 出入金 → 成交明细 → 平仓明细 → 持仓明细 → 持仓汇总 → 交割明细。
SECTION_LABELS: dict[str, str] = {
    "funds": "资金状况",
    "cash_flows": "出入金",
    "trades": "成交明细",
    "closes": "平仓明细",
    "positions": "持仓明细",
    "position_summary": "持仓汇总",
    "delivery": "交割明细",
}
SECTION_ORDER: tuple[str, ...] = tuple(SECTION_LABELS)

LEGACY_MISSING = "legacy_missing"
DERIVED_FROM_POSITIONS = "settlement_positions"

_DIRECTION_LABELS = {"LONG": "买", "SHORT": "卖", "UNKNOWN": "未知"}
_OFFSET_LABELS = {
    "OPEN": "开仓",
    "CLOSE": "平仓",
    "CLOSE_TODAY": "平今",
    "CLOSE_YESTERDAY": "平昨",
    "UNKNOWN": "未知",
}
_INJECTION_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_CENT = Decimal("0.01")
_DATE_DIGITS = re.compile(r"^\d{8}$")


class SettlementExportEmptyError(ValueError):
    """无可导出板块/持仓（映射 422 ``SETTLEMENT_EXPORT_EMPTY``）。"""

    code = "SETTLEMENT_EXPORT_EMPTY"


def build_detail_sections(
    *,
    sections: Mapping[str, Any] | None,
    parse_status: str | None,
    stored_positions: Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[str, Any] | None, str, str | None]:
    """详情/导出共用板块视图。

    返回 ``(sections, sections_status, derived_from)``：

    - 有 document.sections → 原样返回，状态取 document.parse_status；
    - 无 sections 但有旧行持仓留档 → 派生的 ``positions`` 板块，状态保持原状态
      （无 document 即 ``legacy_missing``），``derived_from=settlement_positions``；
    - 两者都没有 → ``sections=None``，不伪造空表。
    """
    status = parse_status or LEGACY_MISSING
    if isinstance(sections, Mapping):
        return dict(sections), status, None
    derived = _derive_positions_sections(stored_positions)
    if derived is not None:
        return derived, status, DERIVED_FROM_POSITIONS
    return None, status, None


def has_exportable_rows(sections: Mapping[str, Any] | None) -> bool:
    """是否存在可导出数据行（空板块/仅表头不算）。"""
    if not isinstance(sections, Mapping):
        return False
    return any(_section_lines(key, sections.get(key)) for key in SECTION_ORDER)


def build_settlement_csv(sections: Mapping[str, Any] | None) -> tuple[bytes, int]:
    """构建单文件 CSV 字节与数据行数。

    先完整拼出 bytes 再返回；调用方一次性响应，避免半截文件（INV-S2-13）。
    ``sections`` 中没有 ``parsed`` 且有内容的板块时抛
    ``SettlementExportEmptyError``，不返回只有表头的文件。
    """
    body: list[str] = []
    if isinstance(sections, Mapping):
        for key in SECTION_ORDER:
            body.extend(",".join(line) for line in _section_lines(key, sections.get(key)))
    if not body:
        raise SettlementExportEmptyError("该结算单没有可导出的板块或持仓")
    text = ",".join(CSV_HEADERS) + "\r\n" + "\r\n".join(body) + "\r\n"
    # UTF-8 BOM 保证 Excel 直接打开中文表头不乱码；行尾固定 CRLF。
    return b"\xef\xbb\xbf" + text.encode("utf-8"), len(body)


def _derive_positions_sections(
    stored_positions: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any] | None:
    """旧行持仓留档 → 仅 ``positions`` 的派生板块（其它板块 absent）。

    派生数据只做展示/导出，不回写对账口径（INV-S2-04）；``derived_from`` 供
    前端显式提示“来自导入留档”。
    """
    if not stored_positions:
        return None
    rows: list[dict[str, Any]] = []
    for item in stored_positions:
        if not isinstance(item, Mapping):
            continue
        contract = str(item.get("contract") or "").strip()
        quantity = _number_text(item.get("quantity"))
        if not contract or quantity is None:
            continue
        rows.append(
            {
                "contract": contract,
                "direction": _normalize_direction(item.get("direction")),
                "quantity": quantity,
                "avg_price": _number_text(item.get("avg_price")),
                "settle_price": None,
                "margin": None,
                "position_pnl": None,
            }
        )
    if not rows:
        return None
    sections = empty_sections()
    sections["positions"] = {
        "status": "parsed",
        "reason": None,
        "rows": rows,
        "derived_from": DERIVED_FROM_POSITIONS,
    }
    return sections


def _section_lines(key: str, section: object) -> list[list[str]]:
    """单个板块 → 已格式化的 17 列 CSV 行；非 ``parsed`` 一律不导出。"""
    if not isinstance(section, Mapping) or section.get("status") != "parsed":
        return []
    label = SECTION_LABELS[key]
    if key == "funds":
        items = section.get("items")
        if not isinstance(items, list):
            return []
        lines: list[list[str]] = []
        for index, item in enumerate(items, start=1):
            if not isinstance(item, Mapping):
                continue
            project = item.get("label") or item.get("key") or ""
            lines.append(
                _build_line(
                    section=label,
                    index=index,
                    item=_text(project),
                    item_amount=_amount(item.get("value")),
                )
            )
        return lines

    rows = section.get("rows")
    if not isinstance(rows, list):
        return []
    lines = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, Mapping):
            continue
        if key == "cash_flows":
            lines.append(
                _build_line(
                    section=label,
                    index=index,
                    day=_date(row.get("date")),
                    item=_text(row.get("type")),
                    item_amount=_amount(row.get("amount")),
                )
            )
        elif key == "trades":
            lines.append(
                _build_line(
                    section=label,
                    index=index,
                    day=_date(row.get("date")),
                    contract=_text(row.get("contract")),
                    direction=_direction_label(row.get("direction")),
                    offset=_offset_label(row.get("offset")),
                    quantity=_number_text(row.get("quantity")) or "",
                    price=_number_text(row.get("price")) or "",
                    amount=_amount(row.get("amount")),
                    fee=_amount(row.get("fee")),
                    close_pnl=_amount(row.get("close_pnl")),
                )
            )
        elif key == "closes":
            lines.append(
                _build_line(
                    section=label,
                    index=index,
                    day=_date(row.get("date")),
                    contract=_text(row.get("contract")),
                    direction=_direction_label(row.get("direction")),
                    quantity=_number_text(row.get("quantity")) or "",
                    price=_number_text(row.get("price")) or "",
                    open_price=_number_text(row.get("open_price")) or "",
                    close_pnl=_amount(row.get("close_pnl")),
                )
            )
        elif key in ("positions", "position_summary"):
            lines.append(
                _build_line(
                    section=label,
                    index=index,
                    contract=_text(row.get("contract")),
                    direction=_direction_label(row.get("direction")),
                    quantity=_number_text(row.get("quantity")) or "",
                    open_price=_number_text(row.get("avg_price")) or "",
                    settle_price=_number_text(row.get("settle_price")) or "",
                    margin=_amount(row.get("margin")),
                )
            )
        elif key == "delivery":
            lines.append(
                _build_line(
                    section=label,
                    index=index,
                    day=_date(row.get("date")),
                    contract=_text(row.get("contract")),
                    direction=_direction_label(row.get("direction")),
                    quantity=_number_text(row.get("quantity")) or "",
                    price=_number_text(row.get("price")) or "",
                    item_amount=_amount(row.get("amount")),
                )
            )
    return lines


def _build_line(
    *,
    section: str,
    index: int,
    day: str = "",
    contract: str = "",
    direction: str = "",
    offset: str = "",
    quantity: str = "",
    price: str = "",
    open_price: str = "",
    amount: str = "",
    fee: str = "",
    close_pnl: str = "",
    settle_price: str = "",
    margin: str = "",
    item: str = "",
    item_amount: str = "",
    note: str = "",
) -> list[str]:
    """按固定列序组装一行；文本列加引号并做注入防护，数值列裸输出。"""
    return [
        _quote(section),
        str(index),
        day,
        _quote(contract),
        _quote(direction),
        _quote(offset),
        quantity,
        price,
        open_price,
        amount,
        fee,
        close_pnl,
        settle_price,
        margin,
        _quote(item),
        item_amount,
        _quote(note),
    ]


def _quote(value: str) -> str:
    """RFC4180 文本单元格：危险前缀中和 + 双引号转义。"""
    text = value
    if text.startswith(_INJECTION_PREFIXES):
        text = "'" + text
    return '"' + text.replace('"', '""') + '"'


def _text(value: object) -> str:
    return "" if value is None else str(value)


def _to_decimal(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _amount(value: object) -> str:
    """金额列：2 位小数；空/非法为空字符串，不输出 --/null/NaN。"""
    parsed = _to_decimal(value)
    if parsed is None:
        return ""
    try:
        quantized = parsed.quantize(_CENT)
    except InvalidOperation:
        return ""
    return "0.00" if quantized == 0 else format(quantized, "f")


def _number_text(value: object) -> str | None:
    """数量/价格列：去尾零（format 'f' 避开科学计数法）；非法返回 None。"""
    parsed = _to_decimal(value)
    if parsed is None:
        return None
    if parsed == 0:
        return "0"
    return format(parsed.normalize(), "f")


def _date(value: object) -> str:
    """日期列：固定 ``YYYY-MM-DD``；无法识别为空字符串。"""
    text = "" if value is None else str(value).strip()
    if not text:
        return ""
    if _DATE_DIGITS.match(text):
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return ""


def _normalize_direction(value: object) -> str:
    text = str(value or "").strip().upper()
    if text in {"LONG", "多", "买", "BUY", "B"}:
        return "LONG"
    if text in {"SHORT", "空", "卖", "SELL", "S"}:
        return "SHORT"
    return "UNKNOWN"


def _direction_label(value: object) -> str:
    return _DIRECTION_LABELS.get(str(value or "").strip().upper(), "未知")


def _offset_label(value: object) -> str:
    return _OFFSET_LABELS.get(str(value or "").strip().upper(), "未知")


__all__ = [
    "CSV_HEADERS",
    "DERIVED_FROM_POSITIONS",
    "LEGACY_MISSING",
    "SECTION_LABELS",
    "SECTION_ORDER",
    "SettlementExportEmptyError",
    "build_detail_sections",
    "build_settlement_csv",
    "has_exportable_rows",
]
