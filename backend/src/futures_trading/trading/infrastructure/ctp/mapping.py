"""CTP 适配器：域模型 ↔ CTP 结构体映射（纯函数，可单测）。

M2-a 只做映射与骨架；真连 SimNow 联调在 M2-b（账号就绪后）。
openctp 库懒加载：未安装时本模块仍可 import（字符串注解 + TYPE_CHECKING）。

P1 扩展：ctp_depth_to_tick 补五档盘口 + 当日 OHLC/昨收/均价（行情中心）；
tick_to_payload 输出 JSON 安全 dict（Redis 总线 / 快照键通用）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from futures_trading.common.order_contract import Direction, Offset, PriceType

from ....common.market_data_dto import Tick
from ....common.order_dto import OrderCommand
from ....common.types import ZERO, Price, Quantity
from ...domain.model.order import OrderStatus

if TYPE_CHECKING:  # pragma: no cover - 仅为类型注解
    pass

# CTP 对缺失数值用超大哨兵（double 最大值级）——过滤阈值
_SENTINEL = Decimal("1e15")


def _opt_price(field: dict[str, Any], key: str) -> Price | None:
    """取可选价格字段；None/空/哨兵值 → None。"""
    raw = field.get(key)
    if raw in (None, ""):
        return None
    try:
        value = Decimal(str(raw))
    except (ArithmeticError, ValueError):
        return None
    if value <= ZERO or value >= _SENTINEL:
        return None
    return Price(value)


def _opt_decimal(field: dict[str, Any], key: str) -> Decimal | None:
    raw = field.get(key)
    if raw in (None, ""):
        return None
    try:
        return Decimal(str(raw))
    except (ArithmeticError, ValueError):
        return None


def _depth_levels(field: dict[str, Any], price_key: str, volume_key: str) -> tuple[tuple[Price, Quantity], ...]:
    """五档盘口：BidPrice1..5 / AskPrice1..5（缺失档跳过，不占位）。"""
    levels: list[tuple[Price, Quantity]] = []
    for index in range(1, 6):
        price = _opt_price(field, f"{price_key}{index}")
        if price is None:
            continue
        volume_raw = field.get(f"{volume_key}{index}")
        try:
            volume = Quantity(Decimal(str(volume_raw or 0)))
        except (ArithmeticError, ValueError):
            volume = Quantity(ZERO)
        levels.append((price, volume))
    return tuple(levels)


# ---------------------------------------------------------------- 枚举映射
def direction_to_ctp(direction: Direction) -> str:
    """域方向 → CTP 买卖方向字符（'0'=买 '1'=卖，与 ctp 库 DirectionType 一致）。"""
    return "0" if direction is Direction.LONG else "1"


def offset_to_ctp(offset: Offset) -> str:
    """域开平 → CTP 开平标志字符。

    CTP CombOffsetFlag：'0'=开仓 '1'=平昨 '3'=平今（SHFE 专用）。
    SHFE 平仓不区分今昔会被拒（"持仓不足"）——signal_pipeline 按持仓
    今昨构成拆分报单，故这里支持三种平仓。
    """
    if offset is Offset.OPEN:
        return "0"
    if offset is Offset.CLOSE_TODAY:
        return "3"
    return "1"  # CLOSE / CLOSE_YESTERDAY


def price_type_to_ctp(price_type: PriceType) -> str:
    """域价格类型 → CTP 报单价格类型字符。

    CTP 编码反直觉（ThostFtdcUserApiDataType.h）：'1'=任意价(市价) '2'=限价。
    曾错填 LIMIT→'1'（发成市价单）→ SHFE 错误码 79「不被支持的报单类型」
    → 订单 a→5 被撤（夜盘联调 21:19 实锤）。勿改回。
    """
    return "2" if price_type is PriceType.LIMIT else "1"


def ctp_to_order_status(
    ctp_status: str,
    ctp_order_submit_status: str = "0",
    *,
    pending_cancel: bool = False,
    authoritative: bool = False,
) -> OrderStatus:
    """CTP 订单状态字符 → 域订单状态。

    ctp_status（OrderStatus 字段）：
      '0'=全部成交 '1'=部分成交还在队列 '2'=未成交还在队列
      '3'=未成交不在队列 '4'=撤单 '5'=未知
    ctp_order_submit_status（OrderSubmitStatus）：
      '0'=已经提交 '1'=撤单已提交 '2'=修改已提交 '3'=已经接受 '4'=报单已经被拒绝 '5'=刚提交

    （M2）：'3'/'5' 是过渡回报（TTS 7x24 会先于成交回报出现），
    不能直接映射成 CANCELLED；真正撤单以 '4' 为准。

    SimNow 7x24 撤单终态是 OrderStatus=5（不是 4）：
    - ``pending_cancel=True``（本系统已发撤单请求）时 5 → CANCELLED；
    - ``authoritative=True``（柜台 ReqQryOrder **快照**，不是实时回报）
      且 OrderSubmitStatus='3'（已接受）时，5 → CANCELLED。快照是柜台
      当前状态，不会像实时回报那样出现“先 5 后成交”的过渡。
    - 实时回报未发撤单、或 OrderStatus=3（过渡态）时仍保持 SUBMITTED。
    """
    if ctp_order_submit_status == "4":
        return OrderStatus.REJECTED
    if ctp_status == "5" and (pending_cancel or (authoritative and ctp_order_submit_status == "3")):
        return OrderStatus.CANCELLED
    return {
        "0": OrderStatus.FILLED,
        "1": OrderStatus.PARTIAL,
        "2": OrderStatus.SUBMITTED,
        "3": OrderStatus.SUBMITTED,
        "4": OrderStatus.CANCELLED,
        "5": OrderStatus.SUBMITTED,
        "a": OrderStatus.PENDING,
    }.get(ctp_status, OrderStatus.PENDING)


# 柜台 OnRtnOrder 拒单时 StatusMsg 可能为空。拒单必须留下可读、
# 可区分的占位原因（后续 OnRspOrderInsert/OnErrRtnOrderInsert 带真实
# ErrorID/ErrorMsg 到达时替换），否则 orders.reject_reason 为 NULL，
# 审计与 API 展示无法解释拒单。仅用于拒单，不污染正常撤单终态。
REJECT_REASON_FALLBACK_PREFIX = "CTP 拒单（柜台未提供原因"
_CTP_TEXT_MAX_LEN = 300
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_ctp_text(value: Any, *, max_len: int = _CTP_TEXT_MAX_LEN) -> str:
    """柜台原始文本 → 单行可读原因：去 ANSI/控制字符、折叠空白、限长。

    原始 ErrorMsg/StatusMsg 可能含换行、制表、终端控制序列或超长堆栈；
    统一清洗后再进入 orders/risk_events/audit_log 与前端 msg。
    """
    text = str(value or "")
    text = _ANSI_ESCAPE_RE.sub(" ", text)
    text = _CONTROL_RE.sub(" ", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def reject_reason_from_ctp(payload: Mapping[str, Any]) -> str:
    """报单/快照字段 → 可读拒单原因（优先 StatusMsg，空则带状态码占位）。"""
    message = sanitize_ctp_text(payload.get("StatusMsg"))
    if message:
        return message
    details = [
        f"{name}={value}"
        for name in ("OrderStatus", "OrderSubmitStatus")
        if (value := str(payload.get(name) or "").strip())
    ]
    suffix = f"；{'，'.join(details)}" if details else ""
    return f"{REJECT_REASON_FALLBACK_PREFIX}{suffix}）"


def is_placeholder_reject_reason(reason: Any) -> bool:
    """是否为空/占位拒单原因（可被真实错误回报替换）。"""
    text = str(reason or "").strip()
    return not text or text.startswith(REJECT_REASON_FALLBACK_PREFIX)


def ctp_error_reason(label: str, error_id: Any, error_msg: Any) -> str:
    """CTP 错误回调 → 非空原因（ErrorID/ErrorMsg 任一缺失也可读）。"""
    message = sanitize_ctp_text(error_msg)
    code = sanitize_ctp_text(error_id, max_len=64) if error_id not in (None, "") else ""
    head = f"{sanitize_ctp_text(label, max_len=64)} {code}" if code else sanitize_ctp_text(label, max_len=64)
    return sanitize_ctp_text(f"{head}: {message}" if message else f"{head}（柜台未提供错误信息）")


# ---------------------------------------------------------------- 报单映射
def command_to_ctp_input(command: OrderCommand) -> dict[str, Any]:
    """OrderCommand → CTP InputOrder 字段字典（适配器填 InstrumentID/OrderRef 等后使用）。

    纯映射：不含任何连接状态。单测直接覆盖。
    """
    return {
        "Direction": direction_to_ctp(command.direction),
        "CombOffsetFlag": offset_to_ctp(command.offset),
        "CombHedgeFlag": "1",  # 投机
        "LimitPrice": float(command.limit_price) if command.limit_price is not None else 0.0,
        "OrderPriceType": price_type_to_ctp(command.price_type),
        "VolumeTotalOriginal": int(Decimal(command.quantity)),
        "TimeCondition": "3",  # 当日有效
        "VolumeCondition": "1",  # 任何数量
        "ContingentCondition": "1",  # 立即
        "ForceCloseReason": "0",  # 非强平
        "MinVolume": 1,
        "IsAutoSuspend": 0,
    }


# ---------------------------------------------------------------- 回报映射
COMMISSION_SOURCE_CTP = "ctp"
COMMISSION_SOURCE_CTP_ZERO = "ctp_zero"
COMMISSION_SOURCE_MISSING = "missing"
COMMISSION_SOURCE_INVALID = "invalid"


def _commission_from_trade(trade_field: dict[str, Any]) -> tuple[Decimal, str]:
    """CTP 成交手续费 → (金额, 来源标记)。

    运行态确认 ``CThostFtdcTradeField`` **没有 Commission 属性**，
    因此正常成交回报/查询快照都会走“缺失”分支：金额落 0（schema NOT NULL），
    来源标记 ``missing`` 随 trade.fill 透传，由 FillWriter 告警；逐笔手续费
    不可得，汇总口径走结算单/资金流水。其余分支只做防御（上游显式提供
    Commission 时仍区分 0/非法），不代表真实 CTP 能提供逐笔手续费。
    """
    if "Commission" not in trade_field:
        return ZERO, COMMISSION_SOURCE_MISSING
    raw = trade_field.get("Commission")
    if raw is None or str(raw).strip() == "":
        return ZERO, COMMISSION_SOURCE_MISSING
    try:
        value = Decimal(str(raw))
    except (ArithmeticError, ValueError):
        return ZERO, COMMISSION_SOURCE_INVALID
    if value == ZERO:
        return ZERO, COMMISSION_SOURCE_CTP_ZERO
    return value, COMMISSION_SOURCE_CTP


def ctp_trade_to_fill(trade_field: dict[str, Any]) -> dict[str, Any]:
    """CTP TradeField（属性字典）→ 成交记录（与 trade_gateway 落库格式一致）。"""
    raw_offset = str(trade_field.get("OffsetFlag", "0"))
    commission, commission_source = _commission_from_trade(trade_field)
    return {
        "contract": str(trade_field.get("InstrumentID", "")),
        "direction": "LONG" if str(trade_field.get("Direction", "0")) == "0" else "SHORT",
        # 保留 SHFE 平今/平昨语义：0=开，1=平，3=平今，4=平昨。
        "offset": {"0": "OPEN", "3": "CLOSE_TODAY", "4": "CLOSE_YESTERDAY"}.get(raw_offset, "CLOSE"),
        "quantity": Decimal(str(trade_field.get("Volume", 0))),
        "price": Decimal(str(trade_field.get("Price", 0))),
        "commission": commission,
        # ctp / ctp_zero / missing / invalid；落库 schema 不变，
        # 来源仅随 payload/日志透传，供 FillWriter 告警与对账追溯。
        "commission_source": commission_source,
        "trade_id": str(trade_field.get("TradeID", "")),
        "trade_date": str(trade_field.get("TradeDate", "")),
        "order_ref": str(trade_field.get("OrderRef", "")),
        "ts": str(trade_field.get("TradeTime", "")),
    }


def ctp_depth_to_tick(field: dict[str, Any], symbol: str) -> Tick:
    """CTP DepthMarketData（属性字典）→ 域 Tick（P1：含五档 + 当日 OHLC/昨收）。"""
    ts_str = str(field.get("UpdateTime") or "") + "." + str(field.get("UpdateMillisec") or "0").zfill(3)
    try:
        ts = datetime.strptime(ts_str, "%H:%M:%S.%f").replace(
            year=datetime.now().year, month=datetime.now().month, day=datetime.now().day
        )
    except ValueError:
        ts = datetime.now()
    last_price = _opt_price(field, "LastPrice")
    return Tick(
        symbol=symbol,
        ts=ts,
        last_price=last_price if last_price is not None else Price(ZERO),
        volume=Quantity(Decimal(str(field.get("Volume", 0) or 0))),
        open_interest=Quantity(Decimal(str(field.get("OpenInterest", 0) or 0))),
        bid_price=_opt_price(field, "BidPrice1"),
        ask_price=_opt_price(field, "AskPrice1"),
        pre_settlement=_opt_price(field, "PreSettlementPrice"),
        pre_close=_opt_price(field, "PreClosePrice"),
        open_price=_opt_price(field, "OpenPrice"),
        high_price=_opt_price(field, "HighestPrice"),
        low_price=_opt_price(field, "LowestPrice"),
        average_price=_opt_price(field, "AveragePrice"),
        turnover=_opt_decimal(field, "Turnover"),
        bids=_depth_levels(field, "BidPrice", "BidVolume"),
        asks=_depth_levels(field, "AskPrice", "AskVolume"),
    )


def tick_to_payload(tick: Tick) -> dict[str, Any]:
    """Tick → JSON 安全 dict（Redis 总线 / 快照键通用；Decimal→str）。

    前端消费约定：last/bid1/ask1/pre_settlement/pre_close/open/high/low/avg/turnover
    为标量字符串；bids/asks 为 [[price, volume], ...] 买一→买五 / 卖一→卖五。
    ``pre_settlement`` 必须与 last 同源（INV-80-4/7），不得由调用方补。
    """

    def _p(value: Decimal | None) -> str | None:
        return None if value is None else str(value)

    return {
        "symbol": tick.symbol,
        "ts": tick.ts.isoformat(),
        "last": str(tick.last_price),
        "volume": str(tick.volume),
        "open_interest": str(tick.open_interest),
        "bid1": _p(tick.bid_price),
        "ask1": _p(tick.ask_price),
        "pre_settlement": _p(tick.pre_settlement),
        "pre_close": _p(tick.pre_close),
        "open": _p(tick.open_price),
        "high": _p(tick.high_price),
        "low": _p(tick.low_price),
        "avg": _p(tick.average_price),
        "turnover": _p(tick.turnover),
        "bids": [[str(price), str(volume)] for price, volume in tick.bids],
        "asks": [[str(price), str(volume)] for price, volume in tick.asks],
    }


__all__ = [
    "COMMISSION_SOURCE_CTP",
    "COMMISSION_SOURCE_CTP_ZERO",
    "COMMISSION_SOURCE_INVALID",
    "COMMISSION_SOURCE_MISSING",
    "direction_to_ctp",
    "offset_to_ctp",
    "price_type_to_ctp",
    "ctp_to_order_status",
    "command_to_ctp_input",
    "ctp_trade_to_fill",
    "ctp_depth_to_tick",
    "tick_to_payload",
]
