"""结算单板块解析与 document 输入契约（Wave S2-A）。

把 CTP/期货公司标准文本拆成固定 7 板块（``sections_version=1``）：

- ``funds`` / ``cash_flows`` / ``trades`` / ``closes`` / ``positions`` /
  ``position_summary`` / ``delivery``；
- 每个板块三态：``parsed``（成功，``rows=[]``/``items=[]`` 表示原文明确 0 条）、
  ``unparsed``（标题存在但无法解析，必须有有限 ``reason``，不写空 rows）、
  ``absent``（原文没有该板块）；
- 金额/数量/价格一律字符串保精度；方向/开平只输出固定枚举，未知不猜；
- 原文只用于本次解析与 `settlement_documents.raw_text` 留存，本模块不记录原文
  片段（``parse_warnings`` 只带板块、行号、原因与字段名）。

资源上限在解析入口 fail-closed：原文 > 2 MiB 或 > 20000 行直接抛
``SettlementTooLargeError``，由路由映射 ``SETTLEMENT_TOO_LARGE``（422），
不落结算行、不落原文。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

SECTIONS_VERSION = 1
MAX_RAW_BYTES = 2 * 1024 * 1024
MAX_RAW_LINES = 20000

SECTION_KEYS: tuple[str, ...] = (
    "funds",
    "cash_flows",
    "trades",
    "closes",
    "positions",
    "position_summary",
    "delivery",
)
TABLE_SECTION_KEYS: tuple[str, ...] = (
    "cash_flows",
    "trades",
    "closes",
    "positions",
    "position_summary",
    "delivery",
)

PARSE_STATUSES = frozenset({"parsed", "partial", "raw_missing", "snapshot_only"})

REASON_HEADER_UNRECOGNIZED = "header_unrecognized"
REASON_ROW_INVALID = "row_invalid"
REASON_TEXT_TRUNCATED = "text_truncated"

_STATUS_ABSENT = {"status": "absent", "reason": None}
_STATUS_UNPARSED = "unparsed"

# PII 最小化：这些关键词出现在资金项标签/未知板块标题/文本字段时不落库。
# 中文覆盖客户号/账号/姓名/身份证/银行账号/流水号；英文覆盖 CTP/券商标准单
# 常见标签（Client ID / Account No / Client Name / ID Card / Bank Account 等），
# 只看中文 token 会让英文结算单的客户号直接进入 sections/CSV（INV-S2-15）。
_PII_TOKENS = (
    # 中文
    "客户号",
    "客户编号",
    "客户名称",
    "客户姓名",
    "客户信息",
    "交易编码",
    "姓名",
    "身份证",
    "证件号",
    "银行",
    "账号",
    "流水",
    # 英文（大小写不敏感，见 _contains_pii）
    "client id",
    "customer id",
    "client name",
    "customer name",
    "account no",
    "account number",
    "account id",
    "account name",
    "holder name",
    "id card",
    "id number",
    "identity card",
    "identity number",
    "passport",
    "bank account",
    "bank name",
    "serial no",
    "serial number",
    "reference no",
    "reference number",
    "voucher no",
    "voucher number",
    "transaction id",
    "transaction no",
    "trading code",
    "certificate",
)


class SettlementTooLargeError(ValueError):
    """结算单原文超过解析上限（映射 422 ``SETTLEMENT_TOO_LARGE``）。"""

    code = "SETTLEMENT_TOO_LARGE"


@dataclass(frozen=True)
class SettlementDocumentInput:
    """导入时传给 ``import_settlement`` 的 document 输入。

    ``raw_text`` 只在 CTP 文本 / CSV 文件通道提供；JSON 归一化通道为
    ``None`` 且 ``parse_status='raw_missing'``；自动快照为 ``snapshot_only``。
    ``sections=None`` 表示调用方未提供结构化板块，由导入层按既有 document
    的 ``raw_sha256`` 复用（同 sha 不重解析）。
    """

    raw_format: str | None
    raw_text: str | None = None
    sections: dict[str, Any] | None = None
    parse_status: str = "raw_missing"
    parse_warnings: tuple[dict[str, Any], ...] = ()
    sections_version: int = SECTIONS_VERSION


@dataclass(frozen=True)
class SectionParseResult:
    """一次 CTP 文本解析结果（sections + 有限 warnings + 整体状态）。"""

    sections: dict[str, Any]
    warnings: tuple[dict[str, Any], ...]
    parse_status: str


def ensure_raw_limits(text: str) -> None:
    """原文资源上限 fail-closed；超限不返回任何解析结果。"""
    data = text.encode("utf-8")
    lines = text.splitlines()
    if len(data) > MAX_RAW_BYTES or len(lines) > MAX_RAW_LINES:
        raise SettlementTooLargeError(
            "结算单原文超过解析上限："
            f"{len(data)} bytes / {len(lines)} 行（上限 {MAX_RAW_BYTES} bytes / "
            f"{MAX_RAW_LINES} 行）"
        )


def raw_digest(text: str) -> tuple[int, str]:
    """返回 UTF-8 字节数与 sha256（原文留存/幂等复用用）。"""
    data = text.encode("utf-8")
    return len(data), hashlib.sha256(data).hexdigest()


def empty_sections() -> dict[str, Any]:
    """构造全 ``absent`` 的固定 7 板块骨架（每次返回新对象）。"""
    sections: dict[str, Any] = {"version": SECTIONS_VERSION}
    sections["funds"] = {**_STATUS_ABSENT, "items": None}
    for key in TABLE_SECTION_KEYS:
        sections[key] = {**_STATUS_ABSENT, "rows": None}
    return sections


def build_minimal_sections(
    *,
    positions: Sequence[Mapping[str, Any]],
    equity: Decimal | None = None,
    cash: Mapping[str, Decimal] | None = None,
) -> dict[str, Any]:
    """归一化 JSON / CSV / 自动快照的最小 sections（资金 + 持仓）。

    这些通道没有完整原文，不能伪造其它板块：除 ``funds`` / ``positions``
    外的板块一律 ``absent``。``positions`` 表示调用方明确给出的持仓集合
    （空列表即“明确 0 条”）。
    """
    sections = empty_sections()
    items: list[dict[str, Any]] = []
    if equity is not None:
        items.append(
            {"key": "equity", "label": "客户权益", "value": _format_decimal(equity)}
        )
    for key in ("balance", "available", "margin", "commission"):
        value = (cash or {}).get(key)
        if value is not None:
            items.append(
                {"key": key, "label": _FUND_LABELS.get(key, key), "value": _format_decimal(value)}
            )
    if items:
        sections["funds"] = {"status": "parsed", "reason": None, "items": items}

    rows = [
        {
            "contract": item.get("contract"),
            "direction": _normalize_direction(item.get("direction")),
            "quantity": item.get("quantity"),
            "avg_price": item.get("avg_price"),
            "settle_price": item.get("settle_price"),
            "margin": item.get("margin"),
            "position_pnl": item.get("position_pnl"),
        }
        for item in positions
    ]
    sections["positions"] = {"status": "parsed", "reason": None, "rows": rows}
    return sections


def sections_equity(sections: Mapping[str, Any]) -> Decimal | None:
    """从 ``funds`` 取客户权益（规范 key ``equity``）。"""
    value = _fund_item_value(sections, "equity")
    return _decimal_or_none(value)


def sections_cash(sections: Mapping[str, Any]) -> dict[str, Decimal]:
    """从 ``funds`` 取资金字段（balance/available/margin/commission）。"""
    out: dict[str, Decimal] = {}
    for key in ("balance", "available", "margin", "commission"):
        value = _decimal_or_none(_fund_item_value(sections, key))
        if value is not None:
            out[key] = value
    return out


def sections_position_rows(sections: Mapping[str, Any]) -> list[dict[str, Any]]:
    """取用于导入对账的持仓行：明细优先，缺失时回退持仓汇总。"""
    for key in ("positions", "position_summary"):
        section = sections.get(key)
        if not isinstance(section, Mapping):
            continue
        if section.get("status") != "parsed":
            continue
        rows = section.get("rows")
        if isinstance(rows, list):
            return [dict(row) for row in rows if isinstance(row, Mapping)]
    return []


def _format_decimal(value: Decimal) -> str:
    return format(value, "f")


def _decimal_or_none(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _fund_item_value(sections: Mapping[str, Any], key: str) -> str | None:
    funds = sections.get("funds")
    if not isinstance(funds, Mapping) or funds.get("status") != "parsed":
        return None
    items = funds.get("items")
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, Mapping) and item.get("key") == key:
            value = item.get("value")
            return str(value) if value is not None else None
    return None


# ---------------------------------------------------------------- 板块标题
_SECTION_TITLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("funds", ("资金状况", "资金情况", "account summary", "funds summary")),
    (
        "cash_flows",
        ("出入金明细", "出入金", "deposit & withdrawal", "deposit/withdrawal", "cash flow"),
    ),
    ("trades", ("成交明细", "成交记录", "trade detail", "trades detail", "transaction detail")),
    ("closes", ("平仓明细", "平仓记录", "close detail", "closed detail")),
    ("position_summary", ("持仓汇总", "position summary", "positions summary")),
    ("positions", ("持仓明细", "position detail", "positions detail")),
    ("delivery", ("交割明细", "交割记录", "delivery detail", "delivery")),
)

_UNKNOWN_TITLE_HINTS = (
    "明细",
    "汇总",
    "状况",
    "交割",
    "信息",
    "summary",
    "detail",
    "delivery",
)

# ---------------------------------------------------------------- 表头别名
_COMMON_DATE = ("date", "日期", "交易日", "发生日期", "成交日期")
_COMMON_CONTRACT = ("contract", "合约", "合约代码", "instrument", "合约号")
_COMMON_DIRECTION = ("direction", "方向", "买/卖", "b/s", "买卖", "side")
_COMMON_QUANTITY = ("quantity", "数量", "手数", "lots", "volume", "成交手数", "持仓量")

_SECTION_FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    "cash_flows": {
        "date": _COMMON_DATE,
        "type": ("type", "类型", "出入金类型", "业务类型", "摘要"),
        # 真实结算单常见“入金/出金”双金额列（中信版式）。先匹配具体的
        # amount_in/out，再由 _parse_row 合并为实际发生额；单独的“金额”
        # 列仍映射 amount。别名里的 deposit/withdrawal 也覆盖英文单。
        "amount_in": ("入金", "deposit", "deposit amount"),
        "amount_out": ("出金", "withdrawal", "withdrawal amount"),
        "amount": ("amount", "金额", "发生金额", "出入金金额"),
    },
    "trades": {
        "date": _COMMON_DATE,
        "contract": _COMMON_CONTRACT,
        "direction": _COMMON_DIRECTION,
        "offset": ("offset", "开平", "开平标志", "开平仓", "买卖开平", "交易类型"),
        "quantity": _COMMON_QUANTITY,
        "price": ("price", "价格", "成交价", "成交价格"),
        "amount": ("amount", "成交额", "成交金额", "金额", "turnover"),
        "fee": ("fee", "手续费", "commission"),
        "close_pnl": ("close_pnl", "平仓盈亏", "平仓盈亏金额", "realized p/l", "close p/l"),
    },
    "closes": {
        "date": _COMMON_DATE,
        "contract": _COMMON_CONTRACT,
        "direction": _COMMON_DIRECTION,
        "quantity": _COMMON_QUANTITY,
        "open_price": ("open_price", "开仓价", "开仓价格", "open price", "pos. open price"),
        "price": ("price", "成交价", "平仓价", "价格"),
        "close_pnl": ("close_pnl", "平仓盈亏", "平仓盈亏金额", "realized p/l", "close p/l"),
    },
    "positions": {
        "contract": _COMMON_CONTRACT,
        "direction": _COMMON_DIRECTION,
        "quantity": _COMMON_QUANTITY,
        "avg_price": (
            "avg_price",
            "持仓均价",
            "开仓价",
            "开仓均价",
            "均价",
            "avg price",
            "open price",
            "pos. open price",
        ),
        # 昨结算（prev settlement）无独立字段，不映射，避免覆盖今结算。
        "settle_price": ("settle_price", "结算价", "今结算", "settlement price", "settle price"),
        "margin": ("margin", "保证金", "保证金占用"),
        "position_pnl": ("position_pnl", "持仓盈亏", "浮动盈亏", "position p/l"),
    },
    "position_summary": {
        "contract": _COMMON_CONTRACT,
        "direction": _COMMON_DIRECTION,
        "quantity": _COMMON_QUANTITY,
        "avg_price": (
            "avg_price",
            "持仓均价",
            "开仓价",
            "开仓均价",
            "均价",
            "avg price",
            "open price",
            "pos. open price",
        ),
        # 昨结算（prev settlement）无独立字段，不映射，避免覆盖今结算。
        "settle_price": ("settle_price", "结算价", "今结算", "settlement price", "settle price"),
        "margin": ("margin", "保证金", "保证金占用"),
        "position_pnl": ("position_pnl", "持仓盈亏", "浮动盈亏", "position p/l"),
    },
    "delivery": {
        "date": _COMMON_DATE,
        "contract": _COMMON_CONTRACT,
        "direction": _COMMON_DIRECTION,
        "quantity": _COMMON_QUANTITY,
        "price": ("price", "价格", "交割价", "成交价"),
        "amount": ("amount", "金额", "交割金额", "成交额"),
    },
}

_ROW_FIELDS: dict[str, tuple[str, ...]] = {
    "cash_flows": ("date", "type", "amount"),
    "trades": (
        "date",
        "contract",
        "direction",
        "offset",
        "quantity",
        "price",
        "amount",
        "fee",
        "close_pnl",
    ),
    "closes": ("date", "contract", "direction", "quantity", "open_price", "price", "close_pnl"),
    "positions": (
        "contract",
        "direction",
        "quantity",
        "avg_price",
        "settle_price",
        "margin",
        "position_pnl",
    ),
    "position_summary": (
        "contract",
        "direction",
        "quantity",
        "avg_price",
        "settle_price",
        "margin",
        "position_pnl",
    ),
    "delivery": ("date", "contract", "direction", "quantity", "price", "amount"),
}

_REQUIRED_HEADER_FIELDS: dict[str, tuple[str, ...]] = {
    "cash_flows": ("amount",),
    "trades": ("contract", "quantity"),
    "closes": ("contract", "quantity"),
    "positions": ("contract", "quantity"),
    "position_summary": ("contract", "quantity"),
    "delivery": ("contract", "quantity"),
}

_NUMERIC_FIELDS = frozenset(
    {
        "quantity",
        "price",
        "amount",
        "amount_in",
        "amount_out",
        "fee",
        "close_pnl",
        "open_price",
        "avg_price",
        "settle_price",
        "margin",
        "position_pnl",
    }
)

_FUND_ALIASES: dict[str, tuple[str, ...]] = {
    "equity": ("客户权益", "client equity", "权益"),
    # 期初结存（Balance B/F）不是期末现金余额，必须排除，避免现金摘要取错。
    "balance": ("期末结存", "balance c/f", "closing balance", "balance"),
    "available": ("可用资金", "fund avail.", "fund avail", "available"),
    "margin": ("保证金占用", "margin occupied", "保证金"),
    "commission": ("手续费", "commission"),
    "deposit_withdraw": ("出入金", "deposit/withdrawal", "deposit & withdrawal"),
    "close_pnl": ("平仓盈亏", "realized p/l", "close p/l"),
    "position_pnl": ("持仓盈亏", "position p/l", "floating p/l"),
    "risk_ratio": ("风险度", "risk ratio", "risk degree"),
}
_OPENING_BALANCE_HINTS = ("期初", "b/f", "beginning balance", "carried forward")
# 资金行一组 ``label：value``；真实单一行常放 2～4 组：
# ``客户权益 Client Equity： 0.00  可用资金 Fund Avail.： 0.00``。
# value 不允许紧跟 ``-``（否则 ``日期：2026-10-21`` 的 ``2026`` 会被当金额）。
# 可选 ``%`` 仅用于风险度，归一化为比率（5.00% → 0.05）后落库。
_FUND_GROUP_RE = re.compile(
    r"(?P<label>[^：:\n]+?)\s*[：:]\s*"
    r"(?P<value>[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"\s*(?P<percent>%)?(?![0-9.\-])"
)
_FUND_LABELS = {
    "equity": "客户权益",
    "balance": "期末结存",
    "available": "可用资金",
    "margin": "保证金占用",
    "commission": "手续费",
    "deposit_withdraw": "出入金",
    "close_pnl": "平仓盈亏",
    "position_pnl": "持仓盈亏",
    "risk_ratio": "风险度",
}
_FUND_SKIP_LABELS = ("日期", "date", "时间", "time")

_DIRECTION_ALIASES = {
    "LONG": frozenset({"long", "多", "买", "buy", "b", "多头", "买入"}),
    "SHORT": frozenset({"short", "空", "卖", "sell", "s", "空头", "卖出"}),
}
_OFFSET_ALIASES = {
    "OPEN": frozenset({"open", "开", "开仓", "o"}),
    "CLOSE_TODAY": frozenset({"closetoday", "close_today", "平今", "平今仓"}),
    "CLOSE_YESTERDAY": frozenset({"closeyesterday", "close_yesterday", "平昨", "平昨仓"}),
    "CLOSE": frozenset({"close", "平", "平仓", "c"}),
}


@dataclass
class _Segment:
    key: str
    lines: list[tuple[int, str]]


def _contains_pii(text: str) -> bool:
    lowered = text.lower()
    return any(token.lower() in lowered for token in _PII_TOKENS)


def _looks_like_fund_item_line(line: str) -> bool:
    """行内含已知资金项 ``label：数值`` 时判定为数据行，不能当板块标题。

    真实单标题行本身就是 ``资金状况   资金账号：...``；但同一版式的资金
    明细也可能以 ``出入金 Deposit & Withdrawal： 0.00`` 开头，若被
    startswith 规则当成新板块会截断资金段。这里只看“已知资金项标签 + 紧邻
    数值”，普通标题（如 ``出入金明细：...``）没有金额，不受影响。
    """
    for match in _FUND_GROUP_RE.finditer(line):
        label = match.group("label").strip()
        if label and not _contains_pii(label) and _fund_key(label):
            return True
    return False


def _title_for(line: str) -> tuple[str, str] | None:
    """识别板块标题；允许标题后跟账号等字段（如 ``资金状况 资金账号：...``）。

    规则：已知 alias 必须在行首（``startswith``）且后接空白/冒号等边界；
    含冒号的行只有确认是标题时才放行，避免把 ``日期：...`` 等数据行或
    “出入金：0.00”资金项误判为板块。无冒号时保留历史上的子串匹配兼容。
    """
    stripped = line.strip()
    if not stripped or stripped.startswith("|"):
        return None
    lowered = stripped.lower()
    has_colon = "：" in stripped or ":" in stripped
    for key, aliases in _SECTION_TITLES:
        for alias in aliases:
            if not lowered.startswith(alias.lower()):
                continue
            rest = stripped[len(alias) :]
            if rest and not (rest[0].isspace() or rest[0] in "：:([（【"):
                continue
            if has_colon and _looks_like_fund_item_line(stripped):
                continue
            return key, stripped
    if has_colon:
        return None
    for key, aliases in _SECTION_TITLES:
        for alias in aliases:
            if alias.lower() in lowered:
                return key, stripped
    return None


def _looks_like_unknown_title(line: str) -> bool:
    stripped = line.strip()
    if not stripped or stripped.startswith("|") or "：" in stripped or ":" in stripped:
        return False
    if _title_for(stripped) is not None:
        return False
    if len(stripped) > 80:
        return False
    lowered = stripped.lower()
    return any(hint.lower() in lowered for hint in _UNKNOWN_TITLE_HINTS)


def _split_segments(text: str) -> tuple[list[_Segment], list[dict[str, Any]]]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    segments: list[_Segment] = []
    warnings: list[dict[str, Any]] = []
    current: _Segment | None = None
    for index, line in enumerate(lines, start=1):
        title = _title_for(line)
        if title is not None:
            current = _Segment(key=title[0], lines=[])
            segments.append(current)
            continue
        if _looks_like_unknown_title(line):
            current = None
            # 未知板块只记录枚举/行号/原因，不回传原始标题：标题可能是券商
            # 自由文本（含客户号等 PII），parse_warnings 会进详情响应
            # （INV-S2-01/15）。
            warnings.append(
                {
                    "section": "unknown",
                    "status": "unparsed",
                    "line": index,
                    "reason": "unknown_section",
                }
            )
            continue
        if current is not None:
            current.lines.append((index, line))
    return segments, warnings


def _unparsed(reason: str) -> dict[str, Any]:
    return {"status": _STATUS_UNPARSED, "reason": reason, "rows": None}


def _split_cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _is_separator(cells: Sequence[str]) -> bool:
    non_empty = [cell for cell in cells if cell]
    return bool(non_empty) and all(set(cell) <= {"-", ":", " "} for cell in non_empty)


_ZERO_COUNT_PATTERNS = (
    # 中文明确 0 条/笔（含“合计：0 条”）；``0\\s*[笔条]`` 必须带负向后视，
    # 否则 ``共 10 条`` / ``共 100 条`` 的 ``0 条`` 会被误判。
    re.compile(r"(?:共|合计)\s*[:：]?\s*0\s*[条笔]"),
    re.compile(r"(?<![\d])0\s*[笔条]"),
    # 英文行数合计：``total 0 rows`` / ``Total: 0 records``。
    re.compile(
        r"(?:total|合计)\s*[:：]?\s*0\s*(?:rows?|records?|entries|items)\b",
        re.IGNORECASE,
    ),
)


def _is_zero_summary(line: str) -> bool:
    """原文是否明确声明本板块 0 条（不能把 ``共 10 条`` 误判成 0 条）。

    只有带“条/笔”单位的 0 条、或 ``total 0 rows`` 这类行数合计才算明确 0 条。
    金额合计 ``合计：0.00`` / ``Total: 0.00`` 不是行数声明：截断文本里它可能
    只是资金汇总，若当成 explicit_zero 就会伪造空板块（INV-S2-05）。
    """
    return any(pattern.search(line) for pattern in _ZERO_COUNT_PATTERNS)


def _is_total_summary(line: str) -> bool:
    return bool(
        re.search(r"共\s*\d+\s*条", line)
        or re.search(r"(?:total|合计)\s*[:：]?\s*\d+", line, re.IGNORECASE)
    )


def _field_for_cell(cell: str, section: str) -> str | None:
    lowered = cell.strip().lower()
    if not lowered:
        return None
    for field, aliases in _SECTION_FIELDS[section].items():
        if lowered in {alias.lower() for alias in aliases}:
            return field
    return None


def _header_mapping(cells: Sequence[str], section: str) -> dict[str, int] | None:
    """表头 → 字段列号；未知列（汇率/资金账号/说明）忽略但不放弃整表。

    防护仍保留：至少识别一个本板块字段，且 required 字段齐全；否则任意
    表格/自由文本都会被当成成功解析（INV-S2-04）。
    ``cash_flows`` 的 required ``amount`` 可由 ``amount_in``/``amount_out``
    任一列满足，实际发生额由 ``_parse_row`` 合并。
    """
    non_empty = [cell for cell in cells if cell]
    # 表头是文本标签；出现日期/数值单元格说明这是数据行（如
    # ``|2026-11-24|入金|1000.00|...|``）。若不拦截，“入金” 会满足
    # cash_flows 的 amount 别名要求，数据行被当成表头吞掉。
    if any(
        _number_text(cell) is not None or _normalize_date(cell) is not None
        for cell in non_empty
    ):
        return None
    mapping: dict[str, int] = {}
    for index, cell in enumerate(cells):
        if not cell:
            continue
        field = _field_for_cell(cell, section)
        if field is not None:
            mapping.setdefault(field, index)
    if not mapping:
        return None
    required = _REQUIRED_HEADER_FIELDS[section]
    missing = [field for field in required if field not in mapping]
    if (
        section == "cash_flows"
        and "amount" in missing
        and ("amount_in" in mapping or "amount_out" in mapping)
    ):
        missing.remove("amount")
    if missing:
        return None
    return mapping


def _normalize_date(value: str) -> str | None:
    text = value.strip().split(" ")[0]
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            from datetime import datetime

            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _number_text(value: str) -> str | None:
    text = value.strip().replace(",", "")
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not parsed.is_finite():
        return None
    return format(parsed, "f")


def _normalize_direction(value: object) -> str:
    lowered = str(value or "").strip().lower()
    for key, aliases in _DIRECTION_ALIASES.items():
        if lowered in aliases:
            return key
    return "UNKNOWN"


def _normalize_offset(value: object) -> str:
    lowered = str(value or "").strip().lower()
    for key, aliases in _OFFSET_ALIASES.items():
        if lowered in aliases:
            return key
    return "UNKNOWN"


def _fund_key_score(label: str) -> tuple[str, int, int]:
    """资金标签 → ``(规范 key, 别名优先级, 标签紧凑长度)``。

    别名列表按“具体 → 通用”排列（如 margin 先“保证金占用”再“保证金”），
    去空格后匹配（真实单有 ``手 续 费 Commission`` / ``出 入 金``）。
    同一 key 多次命中时用优先级 + 较短标签选主值：保证金取“保证金占用”
    而不是“基础保证金/货币质押保证金占用”，权益取“客户权益”而不是
    “市值权益”，手续费取“手续费”而不是交割/行权手续费。
    """
    lowered = label.strip().lower()
    compact = re.sub(r"\s+", "", lowered)
    if any(hint in lowered or hint in compact for hint in _OPENING_BALANCE_HINTS):
        # 期初结存不映射 balance；未知资金项保留 label、key 留空。
        return "", 0, 0
    for key, aliases in _FUND_ALIASES.items():
        for rank, alias in enumerate(aliases):
            alias_lowered = alias.lower()
            alias_compact = re.sub(r"\s+", "", alias_lowered)
            if alias_lowered in lowered or alias_compact in compact:
                return key, rank, len(compact)
    return "", 0, 0


def _fund_key(label: str) -> str:
    return _fund_key_score(label)[0]


def _parse_funds(segment: _Segment) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """解析资金段；一行可有多个 ``label：value`` 组（真实中信版式）。

    每个冒号右侧必须紧跟数值；期初结存（B/F）不映射 balance，PII 标签
    （资金账号/客户号等）与未知自由文本直接跳过，不落 label/value。
    同一规范 key 多次出现时按别名优先级保留主项（保证金占用 > 基础保证金，
    客户权益 > 市值权益，手续费 > 交割/行权手续费），避免 sections/CSV 取错。
    百分号值（风险度）归一化为比率，保证金额列可解析。
    """
    chosen: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}
    for _index, line in segment.lines:
        for match in _FUND_GROUP_RE.finditer(line):
            label = match.group("label").strip()
            if not label or _contains_pii(label):
                continue
            lowered = label.lower()
            if any(token in lowered for token in _FUND_SKIP_LABELS):
                continue
            key, priority, compact_length = _fund_key_score(label)
            if not key:
                # 未知自由文本资金项不落库：label 和值都可能是 PII（如英文
                # ``Client ID: 123456`` / ``备注: 身份证号``），白名单只保留
                # 能映射到规范 key 的资金项（INV-S2-15）。
                continue
            number = _number_text(match.group("value"))
            if number is None:
                continue
            if match.group("percent"):
                parsed = _decimal_or_none(number)
                if parsed is None:
                    continue
                number = _format_decimal(parsed / Decimal(100))
            score = (priority, compact_length)
            previous = chosen.get(key)
            if previous is None or score < previous[0]:
                chosen[key] = (
                    score,
                    {
                        "key": key,
                        "label": label[:64],
                        "value": number,
                    },
                )
    items = [entry[1] for entry in chosen.values()]
    if not items:
        return (
            {"status": _STATUS_UNPARSED, "reason": REASON_HEADER_UNRECOGNIZED, "items": None},
            [],
        )
    return {"status": "parsed", "reason": None, "items": items}, []


def _parse_table(segment: _Segment) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    section = segment.key
    header_map: dict[str, int] | None = None
    rows: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    data_seen = False
    explicit_zero = False
    for index, line in segment.lines:
        stripped = line.strip()
        if not stripped:
            continue
        if _is_zero_summary(stripped):
            explicit_zero = True
            continue
        if _is_total_summary(stripped):
            continue
        if not stripped.startswith("|"):
            continue
        cells = _split_cells(stripped)
        if not cells:
            continue
        if _is_separator(cells):
            continue
        mapping = _header_mapping(cells, section)
        if mapping is not None:
            if header_map is None:
                header_map = dict(mapping)
            else:
                header_map.update(mapping)
            continue
        if header_map is None:
            continue
        data_seen = True
        row, invalid_fields = _parse_row(cells, header_map, section)
        if row is None:
            warnings.append(
                {
                    "section": section,
                    "line": index,
                    "reason": REASON_ROW_INVALID,
                    "fields": invalid_fields,
                }
            )
            continue
        rows.append(row)
    if header_map is None:
        return _unparsed(REASON_HEADER_UNRECOGNIZED), warnings
    if not data_seen and not explicit_zero:
        return _unparsed(REASON_TEXT_TRUNCATED), warnings
    return {"status": "parsed", "reason": None, "rows": rows}, warnings


def _parse_row(
    cells: Sequence[str], header_map: Mapping[str, int], section: str
) -> tuple[dict[str, Any] | None, list[str]]:
    values: dict[str, Any] = {}
    invalid: list[str] = []
    for field, index in header_map.items():
        raw = cells[index].strip() if index < len(cells) else ""
        if not raw:
            values[field] = None
            continue
        if field == "date":
            normalized = _normalize_date(raw)
            if normalized is None:
                invalid.append(field)
                continue
            values[field] = normalized
        elif field == "direction":
            values[field] = _normalize_direction(raw)
        elif field == "offset":
            values[field] = _normalize_offset(raw)
        elif field in _NUMERIC_FIELDS:
            number = _number_text(raw)
            if number is None:
                invalid.append(field)
                continue
            values[field] = number
        else:
            if _contains_pii(raw):
                values[field] = None
                continue
            values[field] = raw[:128]
    if invalid:
        return None, invalid

    if section == "cash_flows" and "amount" not in header_map:
        # 入金/出金双列：取非空一列为实际发生额；同行都有值时取净额。
        # 符号由 type 列（入金/出金）表达，amount 保持实际发生额口径。
        amount_in = _decimal_or_none(values.get("amount_in"))
        amount_out = _decimal_or_none(values.get("amount_out"))
        if amount_in is None and amount_out is None:
            return None, ["amount"]
        if amount_in is not None and amount_out is not None:
            values["amount"] = _format_decimal(amount_in - amount_out)
        else:
            actual = amount_in if amount_in is not None else amount_out
            if actual is None:
                return None, ["amount"]
            values["amount"] = _format_decimal(actual)

    for field in _REQUIRED_HEADER_FIELDS[section]:
        if values.get(field) in (None, ""):
            return None, [field]
    return {field: values.get(field) for field in _ROW_FIELDS[section]}, []


def _merge_section(
    existing: Mapping[str, Any], incoming: Mapping[str, Any], key: str
) -> dict[str, Any]:
    """同一板块标题重复出现时合并，避免后续空段覆盖已解析内容。

    真实结算单会在明细后再次出现 ``出入金`` 标题（后续为备注自由文本），
    该段无可识别表头；若按“后段覆盖前段”会把已解析的出入金降级成
    ``header_unrecognized``。已解析段优先，两个已解析段按行/资金项追加。
    """
    existing_status = existing.get("status")
    incoming_status = incoming.get("status")
    if existing_status == "parsed" and incoming_status == "parsed":
        if key == "funds":
            items = list(existing.get("items") or []) + list(incoming.get("items") or [])
            return {"status": "parsed", "reason": None, "items": items}
        rows = list(existing.get("rows") or []) + list(incoming.get("rows") or [])
        return {"status": "parsed", "reason": None, "rows": rows}
    if existing_status == "parsed":
        return dict(existing)
    if incoming_status == "parsed":
        return dict(incoming)
    return dict(existing)


def parse_ctp_sections(text: str) -> SectionParseResult:
    """解析 CTP/期货公司标准文本 → 固定 7 板块。

    标题存在但表头/资金项不可识别 → ``unparsed``；表头可识别但无数据行且
    原文没有“共 0 条”→ ``unparsed/text_truncated``；明确 0 条 → ``parsed``
    且 rows/items 为空。任一行数字/日期非法只丢该行并写 ``parse_warnings``，
    板块仍 ``parsed``，不写 0 伪造。
    """
    ensure_raw_limits(text)
    segments, warnings = _split_segments(text)
    sections = empty_sections()
    for segment in segments:
        if segment.key == "funds":
            section, section_warnings = _parse_funds(segment)
        else:
            section, section_warnings = _parse_table(segment)
        existing = sections[segment.key]
        if isinstance(existing, Mapping) and existing.get("status") != "absent":
            section = _merge_section(existing, section, segment.key)
        sections[segment.key] = section
        warnings.extend(section_warnings)
    has_unparsed = any(
        isinstance(sections[key], Mapping) and sections[key].get("status") == _STATUS_UNPARSED
        for key in SECTION_KEYS
    )
    return SectionParseResult(
        sections=sections,
        warnings=tuple(warnings),
        parse_status="partial" if has_unparsed else "parsed",
    )


__all__ = [
    "MAX_RAW_BYTES",
    "MAX_RAW_LINES",
    "PARSE_STATUSES",
    "SECTION_KEYS",
    "SECTIONS_VERSION",
    "SectionParseResult",
    "SettlementDocumentInput",
    "SettlementTooLargeError",
    "build_minimal_sections",
    "empty_sections",
    "ensure_raw_limits",
    "parse_ctp_sections",
    "raw_digest",
    "sections_cash",
    "sections_equity",
    "sections_position_rows",
]
