"""用例值对象：行情 Bar/Tick 与下单指令 OrderCommand。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from ...common.types import ZERO, Price, Quantity
from ..domain.model.order import Offset, PriceType, make_idempotency_key
from ..domain.model.signal import Direction


@dataclass(frozen=True)
class Tick:
    """一笔行情快照（CTP DepthMarketData / 回放源）。

    P1 行情中心扩展（全部可选，回放/回测源不填）：
    - 当日 OHLC / 昨收 / 昨结算 / 均价 / 成交额——分时图与行情头用；
    - bids/asks 五档盘口（买一→买五 / 卖一→卖五，(价格, 挂单量)）——
      五档盘口组件用；CTP 缺失档位以哨兵值表示，映射层已过滤。
    - ``pre_settlement`` 是 F80 涨跌幅的唯一基准（LIVE 只认 CTP 同源值）。
    策略链（BarAggregator / ExecutionService）只读 last_price / volume /
    open_interest / bid_price / ask_price，不受影响。
    """

    symbol: str
    ts: datetime
    last_price: Price
    volume: Quantity = Quantity(ZERO)
    open_interest: Quantity = Quantity(ZERO)
    bid_price: Price | None = None
    ask_price: Price | None = None
    pre_settlement: Price | None = None
    pre_close: Price | None = None
    open_price: Price | None = None
    high_price: Price | None = None
    low_price: Price | None = None
    average_price: Price | None = None
    turnover: Decimal | None = None
    bids: tuple[tuple[Price, Quantity], ...] = ()
    asks: tuple[tuple[Price, Quantity], ...] = ()


@dataclass(frozen=True)
class Bar:
    """一根 K 线（任意周期）。

    ``final`` 三态（F-82 INV-82-1）：
    - ``True``：OHLCV 已定稿（历史/回测构造的默认值，也是实时发布端的终态）；
    - ``False``：forming bar（未定稿，只能更新缓存/展示，不得驱动策略决策）；
    - ``None``：实时 payload 缺失 final 字段（旧发布端/坏消息）——按 fail-closed
      视为非终态，策略不决策并写观测事件。
    默认 True 仅服务回测/历史构造；实时入口必须显式传入。

    ``provisional``（2026-11-16 tick 兜底）：TQ final 未到时由 tick 聚合出的
    1m 末根（及其驱动的大周期）为 ``final=True, provisional=True``——
    只是展示/落盘兜底的"暂定终态"，**策略/下游不得据此决策**；TQ final
    后到同 ts 覆盖后 ``provisional=False``。历史/回测/CTP 路径保持 False。

    ``partial``（2026-11-17 day forming）：day 桶缺窗口首根/不完整时，盘中
    仍发布 ``final=False, partial=True`` 的 forming 供页面实时跳动——open
    可能失真，**不得落盘、不得驱动策略**；final 仍要求首根完整/收盘/
    backfill。只有 day forming 会置 True，其余周期/历史路径保持 False。

    adj（路 A 后复权，INV-ADJ-1/2）：该 bar 的 OHLC 是否为**后复权价**
    （RollBook.adjust_bars 产物，用于指标计算）。真实价 bar 保持 False；
    撮合/平旧价/权益侧遇到 adj=True 必须 fail-fast（设计 §1 Q2），
    复权价永不进入撮合、账本与 roll_cost/basis。
    """

    symbol: str
    interval_minutes: int
    ts: datetime
    open: Price
    high: Price
    low: Price
    close: Price
    volume: Quantity
    open_interest: Quantity = Quantity(ZERO)
    contract: str = ""  # 来源合约（多合约拼接数据；实时/min1 为空）——
    # 有默认值故置于无默认字段之后（dataclass 要求）
    final: bool | None = True
    provisional: bool = False
    partial: bool = False
    adj: bool = False
    # adj bar 相对真实价的累计复权因子（ratio 口径：adj = raw × adj_factor）。
    # difference/none 与真实价 bar 恒为 1。sizing 侧把 adj 空间算出的
    # 止损距离按当根 bar 的 adj_factor 折算回真实点数（P1-1/ratio 默认）。
    adj_factor: Decimal = Decimal("1")

    def __post_init__(self) -> None:
        if self.interval_minutes <= 0:
            raise ValueError("interval_minutes 必须为正")
        if Decimal(self.high) < Decimal(self.low):
            raise ValueError("high 不能小于 low")


@dataclass(frozen=True)
class OrderCommand:
    """通过风控终检后的可执行指令（带幂等键）。"""

    instance_id: str
    contract: str
    symbol: str
    direction: Direction
    offset: Offset
    quantity: Quantity
    price_type: PriceType
    limit_price: Price | None = None
    signal_id: str | None = None
    account_id: int | None = None
    stop_loss_price: Price | None = None
    take_profit_price: Price | None = None
    trailing_mode: str = "NONE"
    trail_distance: Decimal | None = None
    # 追单轮次标识：ExecutionService 每轮生成唯一值，使多轮订单拥有独立
    # order_id/幂等键（P0-2：同 key 会让后一轮覆盖前一轮的订单对象）。
    round_id: str | None = None
    # CTP-D（设计 §8.2）：保护单触发所用行情来源（ctp/tq_fallback）。普通
    # 开仓/平仓保持 None；tq_fallback 必须同时 reduce_only=True。
    quote_source: str | None = None
    # 显式只减仓标记：TQ 回退触发时为 True，禁止任何非减仓动作。
    reduce_only: bool = False

    @property
    def idempotency_key(self) -> str:
        signal_id = self.signal_id or ""
        return make_idempotency_key(
            self.instance_id, signal_id, self.direction, self.offset, self.contract, self.round_id
        )
